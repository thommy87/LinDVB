# SPDX-License-Identifier: GPL-2.0-or-later
"""Recording containers, extra streams and file naming (pure logic, no GTK/GStreamer).

A timer records TV channels into one of TV_FORMATS and radio channels into one
of RADIO_FORMATS. Next to video and audio it can keep extra streams. Not every
container can hold every extra stream, so the formats on offer depend on the
extras that are ticked:

  * Teletext and EPG data only exist as MPEG-TS streams: they force TS.
  * Subtitles are kept in TS, or in MKV as a text track converted from the
    teletext subtitle page (DVB bitmap subtitles stay TS-only).

The audio tracks are chosen separately (AUDIO_MODES): all of them, the ones in
the preferred language, or only the first. TS, MPG and MKV keep several tracks
(tracks a container cannot carry, such as AC-3 in MPG, are left out); MP4 and
the native radio audio file keep one, the preferred language when it is on air.

Internet streams (IPTV, HLS, DASH) carry no teletext, subtitle or EPG data
streams, so their extras are greyed out and every format is on offer. HLS and
DASH streams are recorded with one audio track (see choose_streams).
"""

import re
import time
from datetime import datetime

from .i18n import N_, _
from .ca import TS_PACKET, TS_SYNC, parse_pmt, ts_payload_offset, ts_pid

TV_FORMATS = ["TS", "MPG", "MP4", "MKV"]
RADIO_FORMATS = ["Audio", "TS"]          # "Audio": the native MP2 / MP3 / AAC / AC-3 stream

FORMAT_LABELS = {
    "TS": _("MPEG-TS (.ts)"),
    "MPG": _("MPEG-PS (.mpg)"),
    "MP4": "MP4 (.mp4)",
    "MKV": _("Matroska (.mkv)"),
    "Audio": "MP2 / MP3 / AAC / AC3",
}

TS_SYNC_BYTE = bytes([TS_SYNC])

EXTENSIONS = {"TS": ".ts", "MPG": ".mpg", "MP4": ".mp4", "MKV": ".mkv", "Audio": ".mp2"}

# Extra streams, in the order the timer dialog shows them.
EXTRAS = ("teletext", "subtitles", "epg_data", "all_streams")
EXTRA_LABELS = {
    "teletext": _("Teletext (TS)"),
    "subtitles": _("Subtitles (TS / MKV)"),
    "epg_data": _("EPG data (TS)"),
    "all_streams": _("All streams of the channel (TS)"),
}
# extras ticked when nothing says otherwise ("all streams" is opt-in)
EXTRA_DEFAULTS = {"teletext": True, "subtitles": True, "epg_data": True, "all_streams": False}

# Which extra streams each container can hold.
CAN_HOLD = {
    "TS": set(EXTRAS),
    "MPG": set(),
    "MP4": set(),
    "MKV": {"subtitles"},
    "Audio": set(),
}

# Which audio tracks to record.
AUDIO_MODES = ["all", "language", "first"]
AUDIO_MODE_LABELS = {
    "all": _("All audio tracks"),
    "language": _("Preferred language only"),
    "first": _("First audio track only"),
}
# Containers that keep a single audio track.
SINGLE_AUDIO = {"MP4", "Audio"}

# stored in timers.json; translated where they are shown
TIMER_ACTIONS = [N_("Record"), N_("Tune only"), N_("Record and tune")]
AFTER_ACTIONS = [N_("None"), N_("Standby"), N_("Hibernate"), N_("Power off"), N_("Quit LinDVB")]

PLACEHOLDERS = [
    ("%date", "Date (MM-DD)"),
    ("%year", "Year"),
    ("%month", "Month"),
    ("%day", "Day of month"),
    ("%weekday", "Weekday (Mon, Tue, ...)"),
    ("%time", "Start time (HH-MM)"),
    ("%end", "End time (HH-MM)"),
    ("%station", "Channel name"),
    ("%name", "Programme name"),
    ("%event", "Programme name (same as %name)"),
    ("/", "Sub-folder separator"),
]


def usable_extras(extras, iptv=False):
    """The ticked extra streams a channel can deliver (none for internet streams)."""
    return [] if iptv else [e for e in extras if e in EXTRAS]


def allowed_formats(extras, radio=False, iptv=False):
    """Formats that can hold every ticked extra stream, in display order."""
    wanted = set(usable_extras(extras, iptv))
    formats = RADIO_FORMATS if radio else TV_FORMATS
    return [f for f in formats if wanted <= CAN_HOLD[f]]


def effective_format(fmt, extras, radio=False, iptv=False):
    """The chosen format, or TS when it cannot hold the ticked extras."""
    allowed = allowed_formats(extras, radio, iptv)
    return fmt if fmt in allowed else "TS"


def unavailable_reason(fmt, extras, radio=False, iptv=False):
    """Why *fmt* is greyed out, or "" when it can be chosen."""
    if fmt in allowed_formats(extras, radio, iptv):
        return ""
    missing = [EXTRA_LABELS[e].split(" (")[0].lower()
               for e in usable_extras(extras, iptv) if e not in CAN_HOLD[fmt]]
    return f"{FORMAT_LABELS[fmt].split(' (')[0]} cannot hold {' and '.join(missing)}."


IPTV_EXTRAS_NOTE = _("Internet streams have no teletext, subtitle or EPG data streams.")


def audio_mode_from_legacy(all_audio):
    """Timers and settings of older versions only had an "all audio tracks" switch."""
    return "all" if all_audio else "first"


def audio_note(fmt, mode, iptv=False):
    """A short note on how many audio tracks the chosen container keeps."""
    if iptv and mode != "first":
        return _(("HLS and DASH internet streams are recorded with one audio track "
                "(the preferred language when it is offered)."))
    if fmt == "MP4" and mode != "first":
        return _("MP4 keeps one audio track (the preferred language when it is on air).")
    if fmt == "Audio" and mode != "first":
        return _("The audio file keeps one track (the preferred language when it is on air).")
    return ""


def keep_pids(channel, extras, fmt, audio_mode="all"):
    """PIDs to keep from the captured transport stream, or None for all.

    None means the stream layout is unknown (no PMT PID), so nothing is dropped.
    The audio PIDs come from the channel list: all of them or the first. The
    preferred language is chosen later from the PMT (see choose_from_pmt).
    """
    if not channel.pmt_pid:
        return None
    extras = set(extras)
    keep = {0x00, 0x01, 0x10, 0x11, 0x14, channel.pmt_pid}      # PAT CAT NIT SDT TDT PMT
    if fmt == "TS":
        # the track catalog of an HLS channel (lindvb.catalogbuffer): the
        # recording, played later, still names its sound tracks
        from .catalogbuffer import CATALOG_PID
        keep.add(CATALOG_PID)
    if "epg_data" in extras and fmt == "TS":
        keep.add(0x12)                                          # EIT
    for pid in (channel.pcr_pid, channel.video_pid):
        if pid:
            keep.add(pid)
    audio = list(channel.audio_pids)
    many = audio_mode != "first" and fmt not in SINGLE_AUDIO
    keep.update(audio if many else audio[:1])
    if channel.teletext_pid and ("teletext" in extras or "subtitles" in extras):
        keep.add(channel.teletext_pid)        # teletext also carries subtitle pages
    if "subtitles" in extras:
        keep.update(channel.subtitle_pids)
    if fmt == "TS" and getattr(channel, "ait_pid", 0):
        keep.add(channel.ait_pid)             # HbbTV signalling, for playback and tests
    return keep


# -- audio tracks from the PMT ----------------------------------------------------

ISO_639_DESCRIPTOR = 0x0A
# stream_type values that are always audio (ISO 13818-1, ATSC A/53).
AUDIO_STREAM_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x87}
# Descriptors that make a private stream (stream_type 0x06) audio: AC-3, DTS, AAC, E-AC-3.
AUDIO_DESCRIPTORS = {0x6A, 0x7B, 0x7C, 0x7A}
# ISO 639 audio_type: 2 = hearing impaired, 3 = audio description for the blind.
SPECIAL_AUDIO_TYPES = {0x02, 0x03}
# extension descriptor, its supplementary_audio_descriptor tag
EXTENSION_DESCRIPTOR = 0x7F
SUPPLEMENTARY_AUDIO = 0x06


def _descriptors(loop):
    i = 0
    while i + 2 <= len(loop):
        tag, length = loop[i], loop[i + 1]
        yield tag, loop[i + 2:i + 2 + length]
        i += 2 + length


def pmt_all_pids(section):
    """Every PID the PMT names: PCR, elementary streams (audio, video,
    subtitles, teletext, HbbTV data and carousels) and their ECMs."""
    pmt = parse_pmt(section)
    pids = {pid for _t, pid, _ca, _info in pmt.streams}
    pids.update(pmt.ca_pids)
    if 0 < pmt.pcr_pid < 0x1FFF:
        pids.add(pmt.pcr_pid)
    return pids


def single_program_pat(tsid, version, program, pmt_pid):
    """A PAT section naming only *program* (a cleaned PAT for one channel)."""
    from .epgsources import mpeg_crc
    body = bytes([(tsid >> 8) & 0xFF, tsid & 0xFF, 0xC1 | ((version & 0x1F) << 1), 0, 0,
                  (program >> 8) & 0xFF, program & 0xFF,
                  0xE0 | ((pmt_pid >> 8) & 0x1F), pmt_pid & 0xFF])
    length = len(body) + 4
    sec = bytes([0x00, 0xB0 | ((length >> 8) & 0x0F), length & 0xFF]) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


class PatCleaner:
    """Rewrites the PAT (PID 0) of a transport stream so it names one
    program only. Packets of other PIDs pass unchanged."""

    def __init__(self, program, pmt_pid):
        self.program, self.pmt_pid = program, pmt_pid
        self._cc = 0

    def packet(self, pkt):
        """The cleaned PAT packet for PAT packet *pkt*, or None to drop it
        (a continuation of a PAT section)."""
        if not pkt[1] & 0x40:
            return None
        off = ts_payload_offset(pkt)
        if off is None or off >= TS_PACKET:
            return None
        sec = bytes(pkt[off + 1 + pkt[off]:])
        if len(sec) < 8 or sec[0] != 0x00:
            return None
        tsid, version = (sec[3] << 8) | sec[4], (sec[5] >> 1) & 0x1F
        payload = b"\x00" + single_program_pat(tsid, version, self.program, self.pmt_pid)
        head = bytes([TS_SYNC, 0x40, 0x00, 0x10 | self._cc])
        self._cc = (self._cc + 1) & 0x0F
        return head + payload + b"\xff" * (TS_PACKET - 4 - len(payload))


EIT_PID = 0x12
# EIT tables of the transport stream being recorded: present/following
# (0x4E) and schedule (0x50-0x5F). Those of other transport streams (0x4F,
# 0x60-0x6F) name other channels only.
EIT_ACTUAL = frozenset([0x4E] + list(range(0x50, 0x60)))


class EitCleaner:
    """Keeps the EIT sections (PID 0x12) of one service.

    PID 0x12 carries the guide of every channel of the transponder and often
    of other transponders too (about 0.7 Mbit/s on ZDF's): a recording of one
    channel needs only its own events. The sections are put together from
    the packets, those of *service_id* in the actual transport stream are
    packed into new packets (with their own continuity counter), the rest is
    left out. A section broken by a lost packet is dropped."""

    def __init__(self, service_id):
        self.service_id = service_id
        self._buf = None             # bytes of the section being put together
        self._last_cc = None
        self._cc = 0
        self.kept = self.dropped = 0  # sections, for the log

    def packets(self, pkt):
        """The new packets (bytes, a multiple of 188) for EIT packet *pkt*."""
        cc = pkt[3] & 0x0F
        lost = self._last_cc is not None and cc != (self._last_cc + 1) & 0x0F
        if self._last_cc is not None and cc == self._last_cc:
            return b""               # a duplicate packet
        self._last_cc = cc
        if lost:
            self._buf = None
        off = ts_payload_offset(pkt)
        if off is None or off >= TS_PACKET:
            return b""
        payload = bytes(pkt[off:])
        out = []
        if pkt[1] & 0x40:
            ptr = payload[0]
            if self._buf is not None:
                self._collect(payload[1:1 + ptr], out)
            self._buf = b""
            self._collect(payload[1 + ptr:], out)
        elif self._buf is not None:
            self._collect(payload, out)
        return b"".join(out)

    def _collect(self, data, out):
        """Add *data* to the section being put together, and pass on every
        section it completes (more than one may start in a packet)."""
        buf = self._buf + data
        while len(buf) >= 3:
            if buf[0] == 0xFF:       # stuffing: no further section in this packet
                buf = None
                break
            end = 3 + (((buf[1] & 0x0F) << 8) | buf[2])
            if len(buf) < end:
                break
            self._section(buf[:end], out)
            buf = buf[end:]
        self._buf = buf if buf else (b"" if buf is not None else None)

    def _section(self, sec, out):
        from .epgsources import mpeg_crc
        if len(sec) < 18 or sec[0] not in EIT_ACTUAL or \
                ((sec[3] << 8) | sec[4]) != self.service_id:
            self.dropped += 1
            return
        if mpeg_crc(sec[:-4]) != int.from_bytes(sec[-4:], "big"):
            self.dropped += 1
            return
        self.kept += 1
        data = b"\x00" + sec            # pointer_field: the section starts right away
        first = True
        while data:
            chunk, data = data[:TS_PACKET - 4], data[TS_PACKET - 4:]
            head = bytes([TS_SYNC, (0x40 if first else 0x00) | (EIT_PID >> 8), EIT_PID & 0xFF,
                          0x10 | self._cc])
            self._cc = (self._cc + 1) & 0x0F
            out.append(head + chunk + b"\xff" * (TS_PACKET - 4 - len(chunk)))
            first = False


def pmt_audio_tracks(section):
    """Audio tracks of a PMT section as (pid, language, special) in PMT order.

    *language* is the ISO 639 code ("" when not announced), *special* is True for
    audio description and hearing-impaired tracks.

    Stage D: the tracks come from the track catalog (lindvb.trackcatalog), so
    the recording picks its tracks as the sound menu names them; an audio
    description told only by the supplementary audio descriptor (UK, Nordic
    countries) counts as special too. Should the catalog fail on a PMT, the
    PMT's own descriptors decide as before.
    """
    from . import trackcatalog
    try:
        return [(int(t.origin[6:], 16), t.language,
                 bool(t.roles & {trackcatalog.DESCRIPTION, trackcatalog.HARD_OF_HEARING}))
                for t in trackcatalog.from_pmt(section)
                if t.kind == trackcatalog.AUDIO and t.origin.startswith("pid:0x")]
    except (ValueError, IndexError, KeyError, TypeError):
        return pmt_audio_tracks_plain(section)


def pmt_audio_tracks_plain(section):
    """pmt_audio_tracks from the PMT's descriptors alone, without the track
    catalog: the way recordings chose their tracks before stage D, and what
    they fall back on."""
    tracks = []
    for stream_type, pid, _ca, info in parse_pmt(section).streams:
        tags = dict(_descriptors(info))
        if stream_type not in AUDIO_STREAM_TYPES and not (
                stream_type == 0x06 and AUDIO_DESCRIPTORS & tags.keys()):
            continue
        lang, special = "", False
        body = tags.get(ISO_639_DESCRIPTOR, b"")
        if len(body) >= 4:
            lang = bytes(body[:3]).decode("latin-1", "replace").strip("\x00 ").lower()
            special = body[3] in SPECIAL_AUDIO_TYPES
        tracks.append((pid, lang, special))
    return tracks


def pmt_described_pids(section):
    """PIDs of the PMT's audio description tracks: ISO 639 audio type
    "visual impaired commentary", or a supplementary audio descriptor (EN 300
    468 6.4.11) with the editorial classification audio description or
    spoken subtitles."""
    pids = set()
    for _stream_type, pid, _ca, info in parse_pmt(section).streams:
        for tag, body in _descriptors(info):
            if tag == ISO_639_DESCRIPTOR and len(body) >= 4 and body[3] == 0x03:
                pids.add(pid)
            elif tag == EXTENSION_DESCRIPTOR and len(body) >= 2 and \
                    body[0] == SUPPLEMENTARY_AUDIO and ((body[1] >> 2) & 0x1F) in (1, 3):
                pids.add(pid)
    return pids


def choose_audio(tracks, mode, language="", single=False):
    """The audio PIDs to record from *tracks* (see pmt_audio_tracks).

    "all" keeps every track, "language" the tracks in the preferred language
    (without audio description), "first" only the first. A single-track
    container gets the first preferred-language track. Without a match the
    first track is used.
    """
    from .epgsources import norm_lang
    if not tracks:
        return []
    if mode == "all" and not single:
        return [pid for pid, _lang, _special in tracks]
    want = norm_lang(language)
    if mode != "first" and want:
        match = [pid for pid, lang, special in tracks if norm_lang(lang) == want and not special]
        if match:
            return match[:1] if single else match
    return [tracks[0][0]]


def choose_from_pmt(section, pids, channel_audio, mode, language="", single=False,
                    captured=None):
    """*pids* with the channel list's audio PIDs replaced by the ones chosen
    from the PMT. Returns *pids* unchanged when the PMT names no audio track.

    *captured* are the audio PIDs the tuner delivers (None: all of them, when the
    whole transponder is captured); other tracks of the PMT are not offered.
    """
    try:
        tracks = pmt_audio_tracks(section)
    except ValueError:
        return pids
    if captured is not None:
        tracks = [t for t in tracks if t[0] in set(captured)]
    audio = choose_audio(tracks, mode, language, single)
    if not audio:
        return pids
    return (set(pids) - set(channel_audio)) | set(audio)


LATM_AAC = 0x11            # stream_type of AAC in LATM/LOAS (DVB-T2 in several countries)


def pmt_latm_pids(section):
    """PIDs of the PMT's AAC tracks in LATM/LOAS. GStreamer has no parser that
    turns them into the raw AAC MP4 and MKV hold, so only TS keeps them."""
    try:
        return {pid for stream_type, pid, _ca, _info in parse_pmt(section).streams
                if stream_type == LATM_AAC}
    except (ValueError, IndexError):
        return set()


def avoid_latm(section, pids, single=False):
    """*pids* for an MP4 / MKV recording: LATM tracks, which these containers
    cannot hold, are swapped for the first other audio track of the PMT, so
    the recording keeps a sound. Without another track the PIDs stay as they
    are (the recording then has no sound, see lindvb.remux)."""
    latm = pmt_latm_pids(section)
    if not latm or pids is None or not (set(pids) & latm):
        return pids
    try:
        tracks = [pid for pid, _lang, _special in pmt_audio_tracks(section)]
    except ValueError:
        return pids
    kept = set(pids) - latm
    if not set(tracks) & kept:
        other = [pid for pid in tracks if pid not in latm]
        if not other:
            return pids
        kept.add(other[0])
    return kept


def choose_streams(streams, mode, language="", single=False):
    """Streams to record from an internet stream's collection (HLS / DASH).

    *streams* are (stream_id, kind, language, default) with kind "video",
    "audio" or anything else (subtitles and data are not recorded). One video
    stream is kept (the default one, else the first); the audio streams are
    chosen like DVB audio tracks (see choose_audio), the default one counting
    as the first track.
    """
    video = [s for s in streams if s[1] == "video"]
    video.sort(key=lambda s: not s[3])
    audio = [s for s in streams if s[1] == "audio"]
    audio.sort(key=lambda s: not s[3])           # stable: the default track first
    picked = choose_audio([(sid, lang, False) for sid, _k, lang, _d in audio],
                          mode, language, single)
    return [s[0] for s in video[:1]] + picked


def needs_pmt(audio_mode, fmt, language):
    """True when the audio tracks can only be chosen once the PMT is known."""
    return bool(language) and (audio_mode == "language" or
                               (audio_mode == "all" and fmt in SINGLE_AUDIO))


def _safe(s):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", s).strip(" .") or "_"


def expand_scheme(scheme, station, name, start, end=None):
    """Expand the naming scheme to a relative path without extension.

    "/" in the scheme starts a sub-folder; every part is made file-system safe.
    """
    dt = datetime.fromtimestamp(start)
    de = datetime.fromtimestamp(end if end is not None else start)
    name = name or "Recording"
    rep = {"%year": dt.strftime("%Y"), "%month": dt.strftime("%m"), "%day": dt.strftime("%d"),
           "%weekday": dt.strftime("%a"), "%date": dt.strftime("%m-%d"),
           "%time": dt.strftime("%H-%M"), "%end": de.strftime("%H-%M"),
           "%station": station, "%name": name, "%event": name}
    parts = []
    for part in (scheme or "%station_%date_%time_%name").split("/"):
        for k in sorted(rep, key=len, reverse=True):
            part = part.replace(k, rep[k].replace("/", "_"))
        if part.strip():
            parts.append(_safe(part))
    return "/".join(parts) or "Recording"


class PidFilter:
    """Keeps only the wanted PIDs of a transport stream and finds the PMT on the way.

    Data may arrive in pieces that do not end on a packet boundary; the rest is
    kept for the next call.

    With *choose*, the PIDs are only settled once the PMT is seen:
    ``choose(pmt_section)`` returns the PID set to keep. Until then the packets
    are held (at most *hold_limit* bytes, then the given *pids* are used).
    """

    def __init__(self, pids=None, pmt_pid=0, choose=None, hold_limit=4 << 20, pat=None,
                 eit=None):
        self.pat = pat               # a PatCleaner, or None to keep the PAT as it is
        self.eit = eit               # an EitCleaner, or None to keep the EIT as it is
        self.pids = pids
        self.pmt_pid = pmt_pid
        self.pmt = None              # first complete PMT section seen
        self.choose = choose if pmt_pid else None
        self.hold_limit = hold_limit
        self._held = []
        self._held_bytes = 0
        self._rest = b""

    def _settle(self):
        """Fix the PID set (from the PMT, if it came) and release held packets."""
        if self.pmt is not None:
            try:
                self.pids = self.choose(self.pmt)
            except Exception:          # noqa: BLE001 - a broken PMT keeps the given PIDs
                pass
        self.choose = None
        held, self._held, self._held_bytes = self._held, [], 0
        return [p for p in held if self.pids is None or ts_pid(p) in self.pids]

    def feed(self, data):
        data = self._rest + data
        if self.pat is None and self.eit is None and self.choose is None and self.pids is None and \
                (self.pmt is not None or not self.pmt_pid):
            n = len(data) - len(data) % TS_PACKET
            self._rest = data[n:]
            return data[:n]
        out = []
        mv = memoryview(data)
        i, size = 0, len(data)
        while i + TS_PACKET <= size:
            if data[i] != TS_SYNC:                     # resync on a lost packet boundary
                j = data.find(TS_SYNC_BYTE, i + 1)
                if j < 0:
                    i = size
                    break
                i = j
                continue
            pkt = mv[i:i + TS_PACKET]
            pid = ts_pid(pkt)
            i += TS_PACKET
            if self.pmt is None and pid == self.pmt_pid and pkt[1] & 0x40:
                self._grab_pmt(bytes(pkt))
            if pid == 0 and self.pat is not None:
                pkt = self.pat.packet(pkt)
                if pkt is None:
                    continue
            if pid == EIT_PID and self.eit is not None and (self.pids is None or pid in self.pids):
                pkt = self.eit.packets(pkt)       # none, one or more packets
                if not pkt:
                    continue
            if self.choose is not None:
                self._held.append(bytes(pkt))
                self._held_bytes += len(pkt)
                if self.pmt is not None or self._held_bytes >= self.hold_limit:
                    out.extend(self._settle())
                continue
            if self.pids is None or pid in self.pids:
                out.append(pkt)
        self._rest = data[i:]
        return b"".join(out)

    def flush(self):
        """Packets still held when the stream ends before the PMT came."""
        return b"".join(self._settle()) if self.choose is not None else b""

    def _grab_pmt(self, pkt):
        off = ts_payload_offset(pkt)
        if off is None or off >= TS_PACKET:
            return
        sec = pkt[off + 1 + pkt[off]:]
        if len(sec) >= 3 and sec[0] == 0x02:
            length = ((sec[1] & 0x0F) << 8) | sec[2]
            if 3 + length <= len(sec):
                self.pmt = sec[:3 + length]


class SettledStart:
    """The first seconds of a remuxed recording, held until the streams
    of the transport stream stop changing.

    The buffer of an internet stream that is only just starting (a timer's
    own stream) begins with a PMT that names the picture only: the sound of
    a DASH or HLS stream joins a moment later and the PMT grows. The muxer
    of an MP4 / MKV / MPG recording takes no new stream after its first
    data, so the recording kept the streams of the first PMT only (no sound
    in 3sat HD over DASH). Here the data waits until the streams the PMTs
    name have stayed the same for *settle* seconds (at most *limit_s*
    seconds or *limit_bytes*); when they change, what came before the PAT
    in front of the new PMT goes. ``feed`` returns the data to pass on, or
    None while it is held."""

    def __init__(self, settle=2.0, limit_s=6.0, limit_bytes=4 << 20, clock=time.monotonic):
        self.clock = clock
        self.settle = settle
        self.deadline = clock() + limit_s
        self.limit_bytes = limit_bytes
        self.done = False
        self.cuts = 0                  # times the start was thrown away
        self.dropped = 0               # bytes thrown away
        self._changed = None           # when the streams last changed
        self._pmt_pids = set()
        self._streams = {}             # PMT PID -> [(stream type, PID)]
        self._held = []                # packets
        self._last_pat = None          # index in _held of the latest PAT

    def feed(self, data):
        if self.done:
            return data
        n = len(data) - len(data) % TS_PACKET
        for i in range(0, n, TS_PACKET):
            pkt = data[i:i + TS_PACKET]
            if pkt[0] == TS_SYNC and pkt[1] & 0x40:
                pid = ts_pid(pkt)
                if pid == 0:
                    self._last_pat = len(self._held)
                    self._pat(pkt)
                elif pid in self._pmt_pids:
                    self._pmt(pid, pkt)
            self._held.append(bytes(pkt))
        if n < len(data):              # the filter hands on whole packets
            self._held.append(bytes(data[n:]))
        now = self.clock()
        if (self._changed is not None and now - self._changed >= self.settle) or \
                now >= self.deadline or len(self._held) * TS_PACKET >= self.limit_bytes:
            return self.release()
        return None

    def release(self):
        """Everything held; from now on the data passes straight on."""
        self.done = True
        held, self._held = self._held, []
        return b"".join(held)

    @staticmethod
    def _section(pkt):
        off = ts_payload_offset(pkt)
        if off is None or off >= TS_PACKET:
            return b""
        return bytes(pkt[off + 1 + pkt[off]:])

    def _pat(self, pkt):
        sec = self._section(pkt)
        if len(sec) < 12 or sec[0] != 0x00:
            return
        end = min(len(sec), 3 + (((sec[1] & 0x0F) << 8) | sec[2])) - 4
        for i in range(8, end - 3, 4):
            if (sec[i] << 8) | sec[i + 1]:             # program 0 names the NIT
                self._pmt_pids.add(((sec[i + 2] & 0x1F) << 8) | sec[i + 3])

    def _pmt(self, pid, pkt):
        try:
            streams = [(t, p) for t, p, _ca, _info in parse_pmt(self._section(pkt)).streams]
        except ValueError:
            return
        old = self._streams.get(pid)
        if streams == old:
            return
        if old is not None:
            cut = self._last_pat if self._last_pat is not None else len(self._held)
            self.dropped += sum(map(len, self._held[:cut]))
            del self._held[:cut]
            self._last_pat = 0 if self._last_pat is not None else None
            self.cuts += 1
        self._streams[pid] = streams
        self._changed = self.clock()


def audio_extension(caps_name, mpegversion=0, layer=0):
    """File extension for a native audio stream described by its caps."""
    if caps_name == "audio/x-ac3":
        return ".ac3"
    if caps_name == "audio/x-eac3":
        return ".eac3"
    if caps_name == "audio/mpeg":
        if mpegversion == 1:
            return ".mp3" if layer == 3 else ".mp2"
        return ".aac"
    return ".audio"
