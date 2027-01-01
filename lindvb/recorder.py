# SPDX-License-Identifier: GPL-2.0-or-later
"""Recordings, timer recordings and series recording rules."""

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from gi.repository import Gio, GLib, GObject

from .config import CONFIG_DIR
from .i18n import N_, WEEKDAYS_SHORT, _
from .recformat import (AFTER_ACTIONS, AUDIO_MODES, EXTENSIONS, EXTRA_DEFAULTS,  # noqa: F401
                        EXTRAS, SINGLE_AUDIO, TIMER_ACTIONS, EitCleaner, PatCleaner, PidFilter,
                        SettledStart,
                        audio_mode_from_legacy, pmt_all_pids, pmt_latm_pids,
                        avoid_latm, choose_from_pmt, effective_format, expand_scheme, keep_pids, needs_pmt,
                        usable_extras)
from .cuebuffer import strip_cue_packets
from .tuner import SegmentReader
# systemd-logind methods; D-Bus works natively and inside the Flatpak sandbox.
AFTER_COMMANDS = {"Standby": "Suspend", "Hibernate": "Hibernate", "Power off": "PowerOff"}
# stored in timers as indices; the names are translated where they are shown
WEEKDAYS = list(WEEKDAYS_SHORT)
HOLD_LIMIT = 4 << 20     # MKV: data held at most until the subtitles are known
CUE_WAIT = 5.0           # s an MKV recording waits for the buffer to name its subtitles


def safe(s):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", s).strip(" .") or "_"


def file_name(scheme, station, event, start, ext=".ts", end=None):
    """Expand the naming scheme placeholders (see recformat.PLACEHOLDERS)."""
    return expand_scheme(scheme, station, event, start, end) + ext


def power_action(method):
    """Ask systemd-logind to suspend, hibernate or power off."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        bus.call(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
            method, GLib.Variant("(b)", (True,)), None, Gio.DBusCallFlags.NONE, -1, None, None, None)
    except GLib.Error as e:
        print(f"LinDVB: {method} failed: {e.message}")


@dataclass
class Timer:
    channel_key: str
    channel_name: str
    title: str
    start: int
    end: int
    days: list = field(default_factory=list)      # weekday indices for repeating timers
    after: str = "None"
    enabled: bool = True
    status: str = "Scheduled"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    series: bool = False
    # start/end are the programme times; recording runs from start - lead to
    # end + follow (minutes). Timers saved by older versions have the margins
    # already inside start/end and lead = follow = 0.
    lead: int = 0
    follow: int = 0
    action: str = "Record"
    name_scheme: str = ""          # empty: the scheme from the preferences
    folder: str = ""               # empty: the recording folder from the preferences
    tv_format: str = "TS"
    radio_format: str = "TS"
    teletext: bool = True
    subtitles: bool = True
    epg_data: bool = True
    audio_mode: str = "all"        # see recformat.AUDIO_MODES
    all_streams: bool = False      # every stream of the PMT, cleaned PAT (TS)
    # True: formats, audio tracks and extra streams come from the preferences
    # when the recording starts (new timers); False: the values above
    general: bool = False
    # VPS/PDC: the end follows the broadcaster's running status (lindvb.vps);
    # event_id is the EPG event the timer was made from (0: none)
    vps: bool = False
    event_id: int = 0
    # the broadcast's CRIDs of the programme and its series (lindvb.epg.Event),
    # when the timer was made from such a programme
    episode_id: str = ""
    series_id: str = ""

    @property
    def rec_start(self):
        return self.start - self.lead * 60

    @property
    def rec_end(self):
        return self.end + self.follow * 60

    @property
    def extras(self):
        return [e for e in EXTRAS if getattr(self, e)]

    @property
    def records(self):
        return self.action in ("Record", "Record and tune")

    @property
    def tunes(self):
        return self.action in ("Tune only", "Record and tune")

    def next_occurrence(self, now=None):
        """Move a repeating timer to its next day once it has run."""
        now = now or time.time()
        dur = self.end - self.start
        while self.rec_end < now and self.days:
            self.start += 86400
            while datetime.fromtimestamp(self.start).weekday() not in self.days:
                self.start += 86400
            self.end = self.start + dur
            self.status = N_("Scheduled")
            self.event_id = 0


def _same_station(a, b):
    """Two channel entries for the same station (same key or same EPG source)."""
    if a is b:
        return True
    try:
        if a.key == b.key:
            return True
        ea, eb = a.epg_key, b.epg_key
    except AttributeError:
        return False
    return bool(ea) and ea == eb and bool(getattr(a, "radio", False)) == \
        bool(getattr(b, "radio", False))


@dataclass
class SeriesRule:
    title: str
    channel_key: str = ""       # empty: any channel
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    # recording options of the whole series (tv_format, …); empty: the preferences
    options: dict = field(default_factory=dict)
    # the series CRID the broadcast gave (lindvb.epg.Event.series_id): the
    # rule then follows the series, whatever its episodes are called
    series_id: str = ""

    def matches(self, timer):
        if not timer.series or (self.channel_key and self.channel_key != timer.channel_key):
            return False
        if self.series_id and timer.series_id:
            return timer.series_id == self.series_id
        return timer.title.lower() == self.title.lower()

    def wants(self, event):
        """The rule records the programme *event* (lindvb.epg.Event)."""
        if self.series_id and getattr(event, "series_id", ""):
            return event.series_id == self.series_id
        return event.title.lower() == self.title.lower()


class Recording:
    """An active recording.

    DVB: reads the capture's segments, keeps the wanted PIDs and either writes
    them as TS or remuxes them (MPG / MP4 / MKV / native audio). Internet TV:
    remuxes the stream from its URL.
    """

    def __init__(self, path, capture=None, url=None, start_offset=None, fmt="TS",
                 channel=None, extras=tuple(e for e in EXTRAS if EXTRA_DEFAULTS[e]), audio_mode="all", language="",
                 full_capture=False):
        path = Path(path)
        from . import debuglog
        debuglog.write("Recording", f"start {fmt} {path} from "
                                    f"{'adapter %s' % capture.adapter if capture is not None else url}"
                                    f", extras {sorted(extras)}, audio {audio_mode}")
        path.parent.mkdir(parents=True, exist_ok=True)
        self.fmt = fmt
        self.extras = set(extras)
        self.audio_mode = audio_mode if audio_mode in AUDIO_MODES else "all"
        self.path = path if fmt == "Audio" else path.with_name(path.name + EXTENSIONS[fmt])
        self.capture = capture
        self.started = time.time()
        self.running = True
        self._bytes = 0
        self.remux = None
        self._buffer_subtitles(capture, fmt)
        if capture is not None:
            if start_offset is None:
                _, start_offset = capture.store.bounds()
            self.reader = SegmentReader(capture.store, start_offset)
            pids = keep_pids(channel, self.extras, fmt, self.audio_mode) \
                if channel is not None else None
            self.want_sub_page = bool(fmt == "MKV" and "subtitles" in self.extras and
                                      channel is not None and channel.teletext_pid)
            choose = None
            if pids is not None and needs_pmt(self.audio_mode, fmt, language):
                single = fmt in SINGLE_AUDIO
                captured = None if full_capture else list(channel.audio_pids)
                choose = (lambda pmt: choose_from_pmt(pmt, pids, channel.audio_pids,
                                                      self.audio_mode, language, single,
                                                      captured))
            pat = None
            if pids is not None and fmt == "TS" and "all_streams" in self.extras:
                # every stream of the PMT (data, carousels, new tracks) and a
                # PAT that names this channel only
                base = set(pids)
                choose = (lambda pmt: base | pmt_all_pids(pmt))
                pat = PatCleaner(channel.sid, channel.pmt_pid) if channel.sid else None
            if pids is not None and fmt in ("MP4", "MKV", "MPG"):
                # AAC in LATM: these containers cannot hold it (see avoid_latm)
                inner = choose
                single = fmt in SINGLE_AUDIO
                choose = (lambda pmt: avoid_latm(pmt, inner(pmt) if inner else set(pids),
                                                 single))
            want_pmt = self.want_sub_page or choose is not None
            # the guide of this channel only, not of the whole transponder
            eit = EitCleaner(channel.sid) if pids is not None and fmt == "TS" and \
                "epg_data" in self.extras and channel.sid else None
            self.filter = PidFilter(pids, channel.pmt_pid if want_pmt and channel else 0, choose,
                                    pat=pat, eit=eit)
            self.settle = None
            if fmt != "TS":
                # The PID filter has already picked the audio tracks.
                self.remux = self._remuxer(program=channel.sid if channel else 0,
                                           all_audio=fmt not in SINGLE_AUDIO,
                                           kept_pids=lambda: self.filter.pids,
                                           latm_pids=lambda: pmt_latm_pids(self.filter.pmt)
                                           if self.filter.pmt else set())
                self.remux.start()
                # the muxer takes the streams of the first PMT only
                self.settle = SettledStart()
            self.thread = threading.Thread(target=self._copy, daemon=True)
            self.thread.start()
        else:
            # Internet TV: HLS / DASH streams are chosen by language from the
            # stream list; other streams have no PMT to go by, so "language"
            # keeps the first track there.
            self.remux = self._remuxer(url=url, all_audio=self.audio_mode == "all" and
                                       fmt not in SINGLE_AUDIO,
                                       audio_mode=self.audio_mode, language=language)
            self.remux.start()

    def _remuxer(self, url=None, program=0, all_audio=True, **kw):
        from .remux import Remuxer
        return Remuxer(self.fmt, self.path, url=url, program=program, all_audio=all_audio,
                       on_done=self._remux_done, **kw)

    def _remux_done(self, remux):
        self.path = Path(remux.path)
        from . import debuglog
        if remux.gate is not None:
            debuglog.write("Recording", remux.gate.report())
        if self._cue_finder is not None:
            debuglog.write("Recording", f"subtitles from the buffer: {remux.cue_report()}")

    def _buffer_subtitles(self, capture, fmt):
        """The subtitle cues in the buffer of an HLS channel (stage H): TS
        gets .srt files beside it, MKV a text track for each rendition."""
        self.subs = None               # TS (lindvb.recsubs.TsSubtitles)
        self._cue_finder = None        # MKV: the cues in the bytes read
        self._cue_found = []
        self._cue_until = None         # MKV: the data waits until then for the renditions
        # TS: the cue packets stay out of the file (the .srt files have them)
        self._cue_strip = bool(fmt == "TS" and getattr(capture, "subtitles", False))
        if "subtitles" not in self.extras or not getattr(capture, "writes_cues", False):
            return
        if fmt == "TS":
            from .recsubs import TsSubtitles
            self.subs = TsSubtitles(self.path, lambda: capture.cue_pids)
        elif fmt == "MKV":
            from .cuebuffer import CueFinder
            self._cue_finder = CueFinder()
            self._cue_until = time.monotonic() + CUE_WAIT

    @property
    def bytes(self):
        if self.remux is None:
            return self._bytes
        try:
            return Path(self.remux.path).stat().st_size
        except OSError:
            return 0

    def _subtitle_page(self):
        from .teletext import DEFAULT_SUBTITLE_PAGES, subtitle_pages_from_pmt
        try:
            _prog, pages = subtitle_pages_from_pmt(self.filter.pmt)
        except Exception:      # noqa: BLE001 - a broken PMT only costs the subtitles
            pages = []
        return pages[0].page if pages else DEFAULT_SUBTITLE_PAGES[0]

    def _holding(self):
        return bool(self.want_sub_page and not self.remux.subtitle_page) or \
            self._cue_until is not None

    def _hold(self, held, end=False):
        """MKV: True while the data waits (up to HOLD_LIMIT) for the PMT to
        name the teletext subtitle page, or for the buffer's reader to name
        its subtitle renditions: the muxer takes no track after the data.
        At the *end* of the recording nothing waits any more."""
        full = end or sum(map(len, held)) >= HOLD_LIMIT
        if self.want_sub_page and not self.remux.subtitle_page:
            if self.filter.pmt is None and not full:
                return True
            self.remux.subtitle_page = self._subtitle_page()
        if self._cue_until is not None:
            pids = self.capture.cue_pids
            if not pids and self.capture.writes_cues and not full and \
                    time.monotonic() < self._cue_until:
                return True
            self._cue_until = None
            langs = self.capture.cue_languages
            if not self.remux.cue_tracks([(pid, name, langs.get(name, ""))
                                          for name, pid in pids.items()]):
                self._cue_finder, self._cue_found = None, []
        return False

    def _cues_to_remux(self):
        if self._cue_found and self._cue_until is None:
            for cue in self._cue_found:
                self.remux.cue(*cue)
            self._cue_found = []

    def _copy(self):
        out = open(self.path, "wb") if self.remux is None else None
        held = []          # MKV subtitles: hold data until they are known (_hold)
        try:
            while self.running:
                read = self.reader.read()
                if read is None:
                    break
                if not read:
                    time.sleep(0.1)
                    continue
                data = self.filter.feed(read)
                if out is not None:
                    if self._cue_strip:
                        data = strip_cue_packets(data)
                    out.write(data)
                    self._bytes += len(data)
                    if self.subs is not None:
                        self.subs.feed(read, data)
                    continue
                if self._cue_finder is not None:
                    self._cue_found += self._cue_finder.feed(read)
                if self.settle is not None:
                    data = self._settled(data)
                    if data is None:
                        continue
                if self._holding():
                    held.append(data)
                    if self._hold(held):
                        continue
                    data, held = b"".join(held), []
                self._cues_to_remux()
                self.remux.push(data)
        finally:
            if self.settle is not None and not self.settle.done:
                held.insert(0, self.settle.release())
            rest = self.filter.flush()
            eit = getattr(self.filter, "eit", None)
            if eit is not None:
                from . import debuglog
                debuglog.write("Recording", f"guide data: {eit.kept} sections of this channel "
                                            f"kept, {eit.dropped} of other channels left out")
            if rest and out is not None:
                out.write(rest)
                self._bytes += len(rest)
            elif rest:
                held.append(rest)
            if out is not None:
                out.close()
            if self.subs is not None:
                self._srt_done()
            if self.remux is not None:
                if held and self._holding():
                    # a short recording read at once (from the buffer) ends
                    # before its start settled: its tracks still go in
                    self._hold(held, end=True)
                    self._cues_to_remux()
                if held:
                    self.remux.push(b"".join(held))
                GLib.idle_add(self.remux.stop)
            self.reader.close()

    def _settled(self, data):
        """*data* once the streams are settled (SettledStart), else None."""
        data = self.settle.feed(data)
        if self.settle.done:
            if self.settle.cuts:
                from . import debuglog
                debuglog.write("Recording", f"the streams changed at the start "
                                            f"{self.settle.cuts}x: {self.settle.dropped} bytes "
                                            f"before them left out")
            self.settle = None
        return data

    def _srt_done(self):
        from . import debuglog, library
        files = self.subs.close()
        debuglog.write("Recording", f"subtitles from the buffer: {self.subs.report()}")
        if files:
            library.add_subtitle_files(self.path, files)

    def stop(self):
        from . import debuglog
        debuglog.write("Recording", "stop")
        self.running = False
        if self.remux is not None and self.capture is None:
            self.remux.stop()


class TimerManager(GObject.Object):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_LAST, None, ()),
        "message": (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }
    path = CONFIG_DIR / "timers.json"

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.timers: list[Timer] = []
        self.rules: list[SeriesRule] = []
        self.active = {}           # timer id or "manual:<key>" -> (Recording, capture)
        # no standby while something records (lindvb.powerinhibit)
        from .powerinhibit import PowerGuard
        self._sleep_guard = PowerGuard(app, _("Recording TV or radio"))
        self._vps = {}             # timer id -> lindvb.vps.VpsTracker of its recording
        self.load()
        GLib.timeout_add_seconds(5, self._tick)

    # -- persistence ----------------------------------------------------------
    def load(self):
        try:
            d = json.loads(self.path.read_text())
            names = {f.name for f in fields(Timer)}
            for t in d.get("timers", []):
                if "audio_mode" not in t and "all_audio" in t:
                    t["audio_mode"] = audio_mode_from_legacy(t["all_audio"])
            self.timers = [Timer(**{k: v for k, v in t.items() if k in names})
                           for t in d.get("timers", [])]
            self.rules = [SeriesRule(**r) for r in d.get("rules", [])]
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"timers": [asdict(t) for t in self.timers],
                                         "rules": [asdict(r) for r in self.rules]}, indent=1))
        self.emit("changed")

    # -- timers ---------------------------------------------------------------
    def defaults(self):
        """Recording options for new timers and manual recordings (preferences)."""
        s = self.app.settings
        mode = s.get("rec_audio_mode", "all")
        return {"tv_format": s.get("rec_tv_format", "TS"),
                "radio_format": s.get("rec_radio_format", "TS"),
                "audio_mode": mode if mode in AUDIO_MODES else "all",
                **{e: bool(s.get("rec_" + e, EXTRA_DEFAULTS[e])) for e in EXTRAS}}

    def new_timer(self, channel, title, start, end, **kw):
        """A Timer with the default recording options from the preferences."""
        kw.setdefault("vps", bool(self.app.settings.get("timer_vps", False)))
        return Timer(channel.key, channel.name, title, int(start), int(end),
                     **{**self.defaults(), "general": True, **kw})

    def options_of(self, timer):
        """The recording options a timer records with (dict)."""
        if timer.general:
            return self.defaults()
        return {"tv_format": timer.tv_format, "radio_format": timer.radio_format,
                "audio_mode": timer.audio_mode, **{e: getattr(timer, e) for e in EXTRAS}}

    def rule_of(self, timer):
        return next((r for r in self.rules if r.matches(timer)), None)

    def set_series_options(self, timer, options):
        """Use *options* (None: the preferences) for the whole series of
        *timer*: its rule and every scheduled timer of it."""
        rule = self.rule_of(timer)
        if rule is not None:
            rule.options = dict(options or {})
        for t in self.timers:
            if t.id in self.active or not (rule.matches(t) if rule else t.id == timer.id):
                continue
            t.general = options is None
            for k, v in (options or {}).items():
                setattr(t, k, v)

    def add(self, timer, with_margins=True):
        s = self.app.settings
        if with_margins:
            timer.lead = s["lead_minutes"]
            timer.follow = s["follow_minutes"]
        self.timers.append(timer)
        self.timers.sort(key=lambda t: t.rec_start)
        self.save()
        return timer

    def add_from_event(self, channel, ev, series=False, edit=True):
        skipped = None if series else self._covering(
            channel.key, ev.start, ev.end, lambda t: not t.enabled and t.series and
            t.status == "Scheduled")
        if skipped is not None:
            # a series episode skipped before: record it again
            skipped.enabled = True
            self.save()
            self.emit("message", f"Timer set: {ev.title}")
            return skipped
        t = self.add(self.new_timer(channel, ev.title, ev.start, ev.end, series=series,
                                    event_id=getattr(ev, "event_id", 0) or 0,
                                    episode_id=getattr(ev, "episode_id", ""),
                                    series_id=getattr(ev, "series_id", "")))
        self.emit("message", f"Timer set: {ev.title}")
        if edit and not series and self.app.settings.get("timer_edit_after_create") \
                and hasattr(self.app, "show_timers"):
            GLib.idle_add(lambda: (self.app.show_timers(t), False)[1])
        return t

    def timer_for(self, channel_key, start, end):
        """The enabled timer that records the programme *start*..*end* on the
        channel, if any: it must cover at least half of the programme, so the
        lead and follow time of a neighbouring timer do not count."""
        return self._covering(channel_key, start, end, lambda t: t.enabled and
                              t.status in ("Scheduled", "Recording"))

    def _covering(self, channel_key, start, end, want):
        need = max(1, (end - start) / 2)
        for t in self.timers:
            if t.channel_key != channel_key or not t.records or not want(t):
                continue
            if min(t.end, end) - max(t.start, start) >= need:
                return t
        return None

    def cancel(self, timer):
        """Take back a planned timer (from the programme guide). An episode of a
        series recording stays in the list, switched off: the series rule
        would otherwise set it again, and the rest of the series goes on."""
        if timer.series and self.rule_of(timer) is not None:
            timer.enabled = False
            self.save()
        else:
            self.remove(timer)

    def remove(self, timer):
        if timer.id in self.active:
            self._stop(timer.id)
        self.timers = [t for t in self.timers if t.id != timer.id]
        self.save()

    def add_series(self, title, channel_key="", series_id=""):
        self.rules.append(SeriesRule(title, channel_key, series_id=series_id))
        self.apply_series()
        self.save()

    def remove_rule(self, rule):
        """Delete a series rule and the timers it created. A recording of the
        series that is running now keeps going and stays in the list."""
        self.rules = [r for r in self.rules if r.id != rule.id]
        def running(t):
            return t.id in self.active or t.status in ("Recording", "Tuned")
        # a timer another rule still covers (same title) belongs to that one
        self.timers = [t for t in self.timers
                       if not rule.matches(t) or running(t) or self.rule_of(t)]
        self.save()

    def apply_series(self):
        """Create timers for EPG events matching a series rule."""
        known = {(t.channel_key, t.title, t.start) for t in self.timers}
        # a programme with a CRID is recorded once, not again when repeated
        episodes = {(t.channel_key, t.episode_id) for t in self.timers if t.episode_id}
        lead = self.app.settings["lead_minutes"] * 60
        for rule in self.rules:
            for ch in self.app.db.channels:
                if rule.channel_key and ch.key != rule.channel_key:
                    continue
                key = ch.epg_key
                for ev in self.app.epg.for_key(key):
                    # Older timers have the lead time inside their start.
                    if rule.wants(ev) and \
                            (ch.key, ev.title, ev.start) not in known and \
                            (ch.key, ev.title, ev.start - lead) not in known and \
                            not (ev.episode_id and (ch.key, ev.episode_id) in episodes):
                        opts = dict(rule.options, general=False) if rule.options else {}
                        self.add(self.new_timer(ch, ev.title, ev.start, ev.end, series=True,
                                                event_id=ev.event_id or 0,
                                                episode_id=ev.episode_id,
                                                series_id=ev.series_id, **opts))
                        known.add((ch.key, ev.title, ev.start))
                        if ev.episode_id:
                            episodes.add((ch.key, ev.episode_id))

    # -- manual recording -----------------------------------------------------
    def record_now(self, channel, capture=None, title="", start_offset=None, options=None):
        """Start or stop a manual recording. *options* (a dict with tv_format,
        radio_format, audio_mode and the extras) replaces the defaults for this
        one recording."""
        key = "manual:" + channel.key
        if key in self.active:
            self._stop(key)
            self.emit("message", "Recording stopped")
            return False
        opts = Timer("", "", "", 0, 0, **{**self.defaults(), **(options or {})})
        self._start(key, channel, title or channel.name, capture, start_offset, options=opts)
        return True

    def is_recording(self, channel):
        return bool(self.recordings_of(channel))

    def timer_of(self, key):
        """The timer behind an active recording key (None: manual recording)."""
        return next((t for t in self.timers if t.id == key), None)

    def running(self):
        """The active recordings, oldest first: (key, Recording, Timer or None)."""
        items = [(k, rec, self.timer_of(k)) for k, (rec, _cap) in self.active.items()]
        return sorted(items, key=lambda i: getattr(i[1], "started", 0))

    def recordings_of(self, channel):
        """Keys of the active recordings of *channel*, manual or by timer.

        The recording's own channel decides, not only the timer's channel key:
        the same station can sit in several lists (an IPTV entry from a second
        playlist, a DVB-I service) and an Internet stream's key follows its
        address, so the key alone can miss a running timer recording.
        """
        if channel is None:
            return []
        keys = []
        for key, (rec, _cap) in self.active.items():
            rch = getattr(rec, "channel", None)
            timer = self.timer_of(key)
            if key == "manual:" + channel.key or \
                    (timer is not None and timer.channel_key == channel.key) or \
                    (rch is not None and _same_station(rch, channel)):
                keys.append(key)
        return keys

    def stop_recording(self, key):
        """Stop one active recording; a timer is done (or moves to its next day)."""
        if key not in self.active:
            return
        self._stop(key)
        timer = self.timer_of(key)
        if timer is not None:
            timer.status = N_("Done")
            if timer.days:
                timer.next_occurrence(time.time() + timer.rec_end - timer.rec_start)
            self.save()
        self.emit("message", "Recording stopped")

    def stop_after(self, channel, seconds):
        """Schedule the end of a manual recording (sleep-recording)."""
        key = "manual:" + channel.key
        if key in self.active:
            GLib.timeout_add_seconds(int(seconds), lambda: (self._stop(key), False)[1])

    def _start(self, key, channel, title, capture=None, start_offset=None, timer=None,
               options=None):
        s = self.app.settings
        opts = timer or options or Timer("", "", "", 0, 0, **self.defaults())
        if opts.general:
            opts = Timer("", "", "", 0, 0, **{**self.defaults(), "name_scheme": opts.name_scheme,
                                              "folder": opts.folder})
        audio = {"audio_mode": opts.audio_mode, "language": s.get("rec_audio_language", "")}
        full = bool(s.get("full_transponder")) or not channel.pmt_pid \
            or (not channel.via_url and not channel.has_stream_pids())
        extras = usable_extras(opts.extras, channel.via_url)
        fmt = effective_format(opts.radio_format if channel.radio else opts.tv_format,
                               extras, channel.radio, channel.via_url)
        if fmt != "TS":
            from .remux import available
            if not available(fmt):
                self.emit("message", f"{fmt} needs more GStreamer plugins, recording as TS")
                fmt = "TS"
        start = time.time()
        end = timer.rec_end if timer is not None else None
        name = expand_scheme(opts.name_scheme or s["name_scheme"], channel.name, title, start, end)
        path = Path(opts.folder or s["recording_dir"]).expanduser() / name
        if channel.is_iptv and not channel.url:
            self.emit("message", "Recording failed: this channel is an HbbTV application "
                                 "without a stream of its own")
            return None
        try:
            if channel.via_url:
                rec, cap = Recording(path, url=channel.url, fmt=fmt, channel=channel,
                                     extras=extras, **audio), None
            else:
                cap = capture or self.app.tuners.acquire(channel, key)
                cap.users.add(key)
                rec = Recording(path, capture=cap, start_offset=start_offset, fmt=fmt,
                                channel=channel, extras=extras, full_capture=full, **audio)
        except (RuntimeError, OSError) as e:
            self.emit("message", f"Recording failed: {e}")
            return None
        self.active[key] = (rec, cap)
        self._sleep_guard.set(True)
        self._write_info(rec, channel, title, start, fmt, timer=timer)
        rec.channel, rec.title = channel, title
        self._plugin_event("recording-started", rec)
        self.emit("message", f"Recording: {path.name}")
        self.emit("changed")
        return rec

    def _write_info(self, rec, channel, title, start, fmt, timer=None):
        """Programme details beside the recording for the Recordings tab:
        the programme the recording is named after, else the one that runs
        (a timer, which starts with lead time before its programme: the one
        that runs a quarter of an hour later)."""
        from .library import write_info
        event = None
        epg = getattr(self.app, "epg", None)
        if epg is not None and getattr(channel, "epg_key", None):
            try:
                now, nxt = epg.now_next(channel.epg_key)
            except Exception:       # noqa: BLE001 - details are optional
                now = nxt = None
            event = next((ev for ev in (now, nxt) if ev is not None and ev.title and
                          ev.title.lower() in (title or "").lower()), None)
            # a manual recording of the programme that runs ("Blackbox
            # Konklave" at 18:20 got the details of the one at 18:30)
            at = start + 15 * 60 if timer is not None else start
            for ev in (now, nxt) if event is None else ():
                if ev is not None and ev.start <= at < ev.start + ev.duration:
                    event = ev
                    break
        write_info(rec.path, channel.name, title, event, start, fmt=fmt)

    def _stop(self, key):
        self._vps.pop(key, None)
        rec, cap = self.active.pop(key, (None, None))
        self._sleep_guard.set(bool(self.active))
        if rec:
            rec.stop()
            from .library import write_info
            write_info(rec.path, end=time.time())
            self._plugin_event("recording-stopped", rec)
        if cap:
            self.app.tuners.release(cap, key)
        self.emit("changed")

    def _plugin_event(self, event, rec):
        plugins = getattr(self.app, "plugins", None)
        if plugins is not None:
            plugins.emit(event, getattr(rec, "channel", None),
                         {"title": getattr(rec, "title", ""), "file": str(rec.path)})

    def stop_all(self):
        for key in list(self.active):
            self._stop(key)

    # -- scheduler ------------------------------------------------------------
    def _tick(self):
        now = time.time()
        changed = False
        for t in list(self.timers):
            if not t.enabled:
                continue
            if t.id in self.active or t.status == "Tuned":
                if self._ends(t, now):
                    self._finish(t, now)
                    changed = True
                    self._after(t)
            elif t.rec_start <= now < t.rec_end and t.status == "Scheduled":
                ch = self.app.db.by_key(t.channel_key)
                if ch is None:
                    t.status = N_("Channel missing")
                else:
                    if t.tunes and getattr(self.app, "window", None) is not None:
                        self.app.window.zap(ch)
                    if not t.records:
                        t.status = N_("Tuned")
                    elif self._start(t.id, ch, t.title, timer=t) or \
                            self._start_over_overtime(t, ch, now):
                        t.status = N_("Recording")
                    else:
                        t.status = N_("Failed")
                changed = True
            elif now >= t.rec_end and t.status == "Scheduled":
                t.status = N_("Missed")
                t.next_occurrence(now)
                changed = True
        if changed:
            self.save()
        return True

    def _start_over_overtime(self, t, ch, now):
        """No tuner was free for timer *t*: end the recordings that run past
        their own end (VPS/PDC), one by one, until it can start."""
        if not ch.takes_capture:
            return None
        for late in list(self.timers):
            if late.vps and late.id in self.active and now >= late.rec_end:
                self._finish(late, now)
                rec = self._start(t.id, ch, t.title, timer=t)
                if rec:
                    return rec
        return None

    def _finish(self, t, now):
        """End the recording of *t*; a repeating timer moves to its next day."""
        self._stop(t.id)
        t.status = N_("Done")
        if t.days:
            # VPS/PDC can end it before its own end
            t.next_occurrence(max(now, t.rec_end + 1))

    def _ends(self, t, now):
        """True when the recording of timer *t* is to stop now: at its end,
        or by the broadcaster's signal (VPS/PDC) for a timer with ``vps``."""
        go_on = self._vps_says(t, now) if t.vps and t.id in self.active else None
        if go_on is None:
            return now >= t.rec_end
        return not go_on

    def _vps_says(self, t, now):
        """lindvb.vps.VpsTracker.update for the recording of *t*: True go
        on, False stop, None no signal (the timer's end applies)."""
        from .vps import VpsTracker
        _rec, cap = self.active[t.id]
        ch = self.app.db.by_key(t.channel_key) if getattr(self.app, "db", None) else None
        pf_src = getattr(cap, "pf", None)
        sid = getattr(ch, "sid", 0) or getattr(getattr(cap, "channel", None), "sid", 0)
        if pf_src is None or not sid:
            return None
        tracker = self._vps.get(t.id)
        if tracker is None:
            tracker = self._vps[t.id] = VpsTracker(t.start, t.end, t.title, t.event_id,
                                                    t.rec_end)
        before = tracker.state
        go_on = tracker.update(pf_src.get(sid), now)
        if tracker.state != before:
            from . import debuglog
            debuglog.write("Recording", f"VPS/PDC {t.title}: {tracker.state}")
        return go_on

    def _after(self, t):
        """The action after recording, once no other recording is running."""
        if self.active or t.after == "None":
            return
        self.emit("message", _("After recording: {action}").format(action=_(t.after)))
        if t.after in AFTER_COMMANDS:
            power_action(AFTER_COMMANDS[t.after])
        elif t.after == "Quit LinDVB":
            GLib.timeout_add_seconds(3, lambda: (self.app.quit(), False)[1])

    def next_wakeup(self):
        """Earliest future timer start (for rtcwake)."""
        future = [t.rec_start for t in self.timers if t.enabled and t.rec_start > time.time()]
        return min(future) if future else None
