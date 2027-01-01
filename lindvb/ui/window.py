# SPDX-License-Identifier: GPL-2.0-or-later
"""Main window: channel list, video area with OSD, transport controls, menus."""

import functools
import threading
import os
import random
import time
from dataclasses import replace
from pathlib import Path

from gi.repository import Gdk, Gio, GLib, GObject, Gst, Gtk, Pango

from .. import (channelcontext, chansort, debuglog, dvbi, iptvsources, listfilter, logothumbs,
               satip, sourcestate, streamquality)
from ..descriptors import features, ratings, styles
from .. import updatecheck, xds
from ..channels import import_file, is_lindvb_json, parse_lindvb_json, short_text
from ..config import APP_NAME, CACHE_DIR, old_snap_folder
from ..epg import Event, details_line, programme_details
from ..media_info import (aspect_label, audio_badges, audio_summary, is_audio_description, is_hdr,
                           osd_languages, source_label, system_label, video_class)
from ..player import EQ_BANDS, Player
from ..library import Positions, delete_info
from ..recordings import find_recordings, sort_recordings
from ..signalq import Meter as QualityMeter, NONE as Q_NONE, stat_fraction
from ..visuals import DEFAULT_STYLE, STYLES
from .common import Row, feature_sign, hm, message, rating_label
from .stepmenu import Section, StepMenu
from .theme import (APPEARANCE, OSD_WIDTH, PORTAL, apply_accent, apply_display, apply_theme,
                    resolve_accent)
from .nowplaying import HandsLayer, NowPlayingOverlay, overlay_enabled
from .visualizer import VisualizerArea
from ..i18n import _, strftime as ui_strftime

NO_LOCK_SECONDS = 8          # DVB-I failover after this long without a signal lock
OPEN_FILES_INTERVAL = 30     # debug mode: seconds between two looks at the open files


def _summary(items, chosen, none):
    """What a filter step shows: *none*, the one entry ticked, or the first
    of them and how many more ("Satellite +2")."""
    labels = [label for key, label in items if key in chosen]
    if not labels:
        return none
    return labels[0] if len(labels) == 1 else f"{labels[0]} +{len(labels) - 1}"


def _tuning_sig(c):
    return (c.delsys, c.url, c.frequency, c.polarity, c.sid)


def _instance_kind(c):
    if c.is_iptv:
        return "the internet stream"
    if c.is_sat:
        return "satellite"
    return "cable" if c.delsys.startswith("dvb-c") else "antenna"


def _broadcast_subtitles_label(c):
    """The subtitle menu entry that plays the broadcast instance *c*."""
    if c.is_sat:
        return _("Subtitles via satellite")
    return _("Subtitles via cable") if c.delsys.startswith("dvb-c") else \
        _("Subtitles via antenna")


def _short(text, n=90):
    text = (text or "").strip()
    if text.startswith(_("Playback error: ")):
        text = text[len(_("Playback error: ")):]
    text = text.split(". ")[0].rstrip(".")
    return text if len(text) <= n else text[:n - 1] + "…"

# The channel list shows either TV or radio channels; the favourites lists mix both.
RECEPTIONS = (("all", _("All")), ("fta", _("Free to air")), ("enc", _("Encrypted")))
MODES = ("tv", "radio")
STATUS_MAX = 500                 # characters at most of a status bar message
# The list tabs: TV channels, radio stations, and the recordings on disk.
TABS = MODES + ("favourites", "recordings")
ZOOM = [(_("Fit"), Gtk.ContentFit.CONTAIN), (_("Fill (crop)"), Gtk.ContentFit.COVER),
        (_("Stretch"), Gtk.ContentFit.FILL)]
SLEEP_MINUTES = [15, 30, 45, 60, 90, 120, 180]
AUDIO_DELAY_STEP = 100      # ms per key press / menu click


def _menu_label(text):
    """Menu labels treat "_" as a mnemonic; folder names keep theirs."""
    return text.replace("_", "__")


def _vis_item(label, vis_id):
    item = Gio.MenuItem.new(_menu_label(label), None)
    item.set_action_and_target_value("win.vis", GLib.Variant.new_string(vis_id))
    return item


def _space_is_free(focus):
    """True when Space may mean play / pause: nothing that types text has the
    focus, and no open menu or popover (whose items Space picks) holds it."""
    if isinstance(focus, Gtk.Editable) or \
            isinstance(focus, Gtk.TextView) and focus.get_editable():
        return False
    w = focus
    while w is not None:
        if isinstance(w, Gtk.Popover):
            return False
        w = w.get_parent()
    return True


def _osd_mark(style, feature):
    """The OSD's sign for a programme feature: the mark of the viewer's
    style (S, AD, 字 ...) or LinDVB's symbol."""
    sign = feature_sign(style, feature, ["lv-osd-icon"], 18)
    sign.set_tooltip_text(_(features.LABELS[feature]))
    return sign


class _ChannelRow(Row):
    """A channel in the list, with its place in the chosen sort order. GTK
    sorts by that number itself, which is much faster than asking Python for
    every comparison."""
    rank = GObject.Property(type=int, default=0)


class MainWindow(Gtk.ApplicationWindow):
    mpris = None

    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME, default_width=1200, default_height=720)
        self.app = app
        self.settings = app.settings
        self.current = None          # current Channel
        self.previous = None         # last channel (for "Last Channel")
        self.capture = None
        self.number_buffer = ""
        self.playlist, self.playlist_pos = [], -1
        self.playlist_random = self.playlist_repeat = False
        self.sleep_source = None
        self._osd_timeout = None
        self._hide_source = None     # auto-hide of the controls in full screen
        self._seek_source = None     # debounced seek while dragging the seek bar
        self._seek_target = None
        self._fs_layout = False      # full screen layout applied (controls float)
        self.stopped = None          # channel switched off with Stop (Play resumes it)
        self._tuned = None           # the channel or DVB-I instance actually playing
        self._tried = set()          # DVB-I instances tried since the last channel change
        self._direct_fallback = False  # the internet channel plays without timeshift
        self._failed_capture = None    # the capture that failed before it delivered
        self._broadcast_subs = (None, None)  # (channel, instance): subtitles via broadcast
        self._subs_wanted = None     # switch subtitles on once the tracks come (channel key)
        self._video_check = None     # looks at the picture size once the channel plays
        self._channels_due = None    # saves the channels a little later (learnt picture)
        self._nolock_since = None
        self.quality = QualityMeter()  # the OSD's signal quality bar
        self.mode = self.settings.get("mode") if self.settings.get("mode") in MODES else "tv"
        self._mode_sync = False      # set while the TV/Radio buttons follow the code
        # list tab shown: "tv", "radio", "favourites" or "recordings"
        self.tab = "favourites" if self.settings.get("list_tab") == "favourites" else self.mode
        # recording library: where each file was left, preview pictures
        self.mpris = None
        if self.settings.get("mpris", True):
            try:
                from ..mpris import MprisServer
                self.mpris = MprisServer(app, self)
            except Exception:       # noqa: BLE001 - no session bus: no media keys
                self.mpris = None
        # remote controls: rc-core receivers, lircd and the bound keys (lindvb.remote)
        from ..remote import RemoteDispatcher
        self.remote = RemoteDispatcher(self, self.settings)
        self.positions = Positions()
        self._positions_dirty = False
        self._resume_at = None
        self.thumbnailer = None
        GLib.timeout_add_seconds(2, self._track_position)
        GLib.timeout_add_seconds(30, self._save_positions)
        self._open_files_logged = ""
        GLib.timeout_add_seconds(OPEN_FILES_INTERVAL, self._log_open_files)
        self._vis_id = None          # visualisation style currently drawn

        # dark (the default), light, or the desktop's scheme (Preferences › Appearance)
        self.add_css_class("lindvb")
        apply_theme(self.settings)
        self._watch_color_scheme()
        # LinDVB's own symbolic icons (e.g. the visualisation sine wave)
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
            str(Path(__file__).resolve().parent.parent / "icons"))
        # the LinDVB logo as window icon (it also ships in icons/…/apps)
        Gtk.Window.set_default_icon_name("lindvb")
        self.set_icon_name("lindvb")
        apply_accent(self.settings)
        apply_display(self.settings)

        # channel list: logos made in the background and kept on disk, the
        # rows showing them, the logo path per channel, DVB-I channels off air
        self._logos = logothumbs.Loader(CACHE_DIR / "list-logos",
                                        Gdk.Texture.new_from_filename, self._on_logo_ready)
        self._row_icons = {}
        self._scroll_tick = 0        # bringing the selected row into view (_scroll_to_selected)
        self._scroll_map = 0
        self._row_labels = {}
        self._row_badges = {}        # star / lock image of each row on screen -> channel
        self._logo_paths = {}
        self._off_air = set()
        # id(channel) -> why no tuner can receive it now
        # (lindvb.tuner.TunerManager.why_unreachable)
        self._locked = {}
        self._reach_state = None     # what _locked was worked out from
        self._live_from = None       # (capture, byte) the live view starts at on a shared capture
        self._fstate = None
        self._build_actions()
        self._build_ui()
        self.player = Player(self.picture, self.settings)
        # streams GStreamer could not stop (lindvb.pipestop): from the third
        # one, ask for a restart instead of letting them pile up unnoticed
        from .. import pipestop
        pipestop.on_too_many.append(lambda n: GLib.idle_add(lambda: self.set_status(
            _("GStreamer hangs ({n} streams could not be stopped). Please start "
              "LinDVB again.").format(n=n)) and False))
        self.player.effects = self.app.plugins          # plugin audio and video effects
        self.player.connect("error", lambda _p, m: self._on_play_error(_("Playback error: {m}").format(m=m)))
        self.player.connect("vis-error", self._on_vis_error)
        self.player.connect("hw-fallback", lambda _p, name: self.set_status(
            _("{name} video decoding failed, playing with the next decoder").format(name=name)))
        self.player.connect("tracks", lambda _p: (self._rebuild_track_menus(),
                                                  self._update_visualizer(),
                                                  self._update_teletext(),
                                                  self._wanted_subtitles_on()))
        self.player.connect("state", lambda _p, _s: self._update_visualizer())
        self.player.connect("notice", lambda _p, text: self.set_status(text))
        self.vis.analysis = self.player.analysis
        self.player.connect("metadata", self._on_metadata)
        self.player.connect("subtitle-text", self._on_subtitle_text)
        self.player.connect("caption-text", self._on_caption_text)
        # DVB-I pop-up channels come and go with their availability windows
        GLib.timeout_add_seconds(60, self._availability_tick)
        # the song on air on stations whose programme API names it (lindvb.stationapis)
        self._song_poll = {"key": None, "next": 0.0, "busy": False, "cover": ("", b"")}
        GLib.timeout_add_seconds(5, self._song_api_tick)
        self._update_teletext()
        self.player.connect("eos", self._on_eos)
        self.player.connect("state", lambda _p, s: self._update_transport())
        # quality bar in the OSD for internet channels: the stream's health
        self.player.connect("buffering", self._on_stream_buffering)
        self.player.connect("reconnecting", self._on_player_reconnecting)
        self.player.connect("reconnected", self._on_player_reconnected)
        self.player.connect("state", self._on_stream_state)
        self.player.connect("state", self._on_playing_video)
        # no screen saver while something plays (Preferences › Playback)
        from ..powerinhibit import PowerGuard
        self._inhibit = PowerGuard(self.app, _("Playing TV or radio"), screen=True, window=self)
        self.player.connect("state", lambda _p, st: self.update_inhibit(st == "playing"))
        # many messages on "error" leave the picture running (a reception
        # hiccup, a plugin's visualiser): ask the pipeline a moment later
        # instead of dropping the lock for good
        self.player.connect("error", lambda _p, _m: GLib.timeout_add(
            1500, lambda: (self.update_inhibit(), False)[1]))
        self.player.connect("error", lambda _p, _m: self._on_stream_failed())
        self.app.tuners.connect("preempt-live", self._on_preempt)
        self.app.timers.connect("message", lambda _t, m: self.set_status(m))
        self.app.timers.connect("changed", lambda _t: self._update_transport())
        self.app.timers.connect("changed", lambda _t: self._update_locks())
        self.app.epg.listeners.append(self._on_epg)
        self.reload_channels()
        GLib.timeout_add(1000, self._tick)
        GLib.timeout_add_seconds(3, self._locks_tick)    # a tuner plugged in or out
        self.connect("close-request", self._on_close)
        self.connect("notify::fullscreened", self._on_fullscreened)

    # ------------------------------------------------------------------ actions
    def _build_actions(self):
        acts = {
            "open-file": self.on_open_file, "open-url": self.on_open_url,
            "import": self.on_import, "export": self.on_export,
            "export-epg": self.on_export_epg,
            "epg": lambda: self.app.show_epg(), "timers": lambda: self.app.show_timers(),
            "scan": lambda: self.app.show_scan(), "prefs": lambda: self.app.show_prefs(),
            "editor": lambda: self.app.show_editor(), "stats": lambda: self.app.show_stats(),
            "favourites": lambda: self.app.show_favourites(),
            "analysis": lambda: self.app.show_analysis(),
            "spectrum": lambda: self.app.show_spectrum(),
            "alignment": lambda: self.app.show_alignment(),
            "reception-log": lambda: self.app.show_reception_log(),
            "teletext": self.on_teletext, "record": self.on_record,
            "teletext-hbbtv": self.on_teletext_hbbtv,
            "teletext-classic": self.on_teletext_classic,
            "hbbtv": lambda: self.hbbtv.red_button(),
            "record-options": self.on_record_options,
            "fullscreen": self.request_fullscreen_toggle, "toggle-list": self.toggle_list,
            "pause": self.player_pause, "live": lambda: self.player.go_live(),
            "back10": lambda: self.player.jump(-10), "fwd10": lambda: self.player.jump(10),
            "back60": lambda: self.player.jump(-60), "fwd60": lambda: self.player.jump(60),
            "ch-next": lambda: self.zap_relative(1), "ch-prev": lambda: self.zap_relative(-1),
            "fav-next": lambda: self.zap_relative(1, favs=True),
            "fav-prev": lambda: self.zap_relative(-1, favs=True),
            "last-channel": self.zap_last, "stop": self.stop_playback,
            "mute": self.toggle_mute, "vol-up": lambda: self.change_volume(0.05),
            "vol-down": lambda: self.change_volume(-0.05),
            "screenshot": self.on_screenshot, "osd": lambda: self.show_osd(),
            "picture": self.on_picture_settings, "equalizer": self.on_equalizer,
            "about": self.on_about, "report-problem": self.show_problem_report,
            "keep-timeshift": self.on_keep_timeshift,
            "playlist-next": lambda: self.playlist_step(1),
            "playlist-prev": lambda: self.playlist_step(-1),
            "sleep-off": self.sleep_cancel, "sleep-programme": self.sleep_after_programme,
            "rebuild": self.rebuild_playback, "xmltv": lambda: self.app.update_xmltv(),
            "xmltv-match": lambda: self.app.show_xmltv_match(),
            "dvbi-setup": lambda: self.app.show_dvbi_setup(),
            "web-epg": self.on_web_search,
            "plugins": lambda: self.app.show_plugins(),
            "cam-menu": lambda: self.app.show_cam_menu(),
            "prev-item": lambda: self.step_item(-1), "next-item": lambda: self.step_item(1),
            "audio-later": lambda: self.shift_audio(AUDIO_DELAY_STEP),
            "audio-earlier": lambda: self.shift_audio(-AUDIO_DELAY_STEP),
            "audio-delay-reset": lambda: self.shift_audio(None),
            "toggle-mode": lambda: self.set_mode(self.mode if self.tab not in MODES else
                                                 "tv" if self.tab == "radio" else "radio"),
            "mode-tv": lambda: self.set_mode("tv"), "mode-radio": lambda: self.set_mode("radio"),
            "mode-favourites": lambda: self.set_mode("favourites"),
            "mode-recordings": lambda: self.set_mode("recordings"),
            "rec-refresh": self.reload_recordings, "rec-folder": self.open_recording_folder,
            "vis-next": self.cycle_visualizer,
            "pip": self.pip_selected, "pip-swap": self.pip_swap, "pip-close": self.pip_close,
            "mosaic": self.show_mosaic, "shortcuts": self.show_shortcuts,
        }
        for name, fn in acts.items():
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            self.add_action(a)
        for m in SLEEP_MINUTES:
            a = Gio.SimpleAction.new(f"sleep-{m}", None)
            a.connect("activate", lambda _a, _p, m=m: self.sleep_in(m * 60))
            self.add_action(a)
        # stateful, so the menus mark the current track with a radio dot in
        # a column of its own: every label starts at the same place
        a = Gio.SimpleAction.new_stateful("audio-track", GLib.VariantType.new("i"),
                                          GLib.Variant.new_int32(-2))
        a.connect("activate", lambda _a, p: self.player.select_audio(p.get_int32()))
        self.add_action(a)
        a = Gio.SimpleAction.new_stateful("subtitle", GLib.VariantType.new("i"),
                                          GLib.Variant.new_int32(-2))
        a.connect("activate", lambda _a, p: (self.player.select_subtitle(p.get_int32()),
                                             self._rebuild_track_menus()))
        self.add_action(a)
        a = Gio.SimpleAction.new("broadcast-subtitles", None)
        a.connect("activate", lambda _a, _p: self._play_broadcast_subtitles())
        self.add_action(a)
        # the picture quality of the HLS/DASH channel that plays, per channel
        a = Gio.SimpleAction.new_stateful("stream-quality", GLib.VariantType.new("s"),
                                          GLib.Variant.new_string("-"))
        a.connect("activate", lambda _a, p: self.set_stream_quality(p.get_string()))
        self.add_action(a)
        a = Gio.SimpleAction.new("rendition", GLib.VariantType.new("s"))
        a.connect("activate", lambda _a, p: self._play_rendition(*p.get_string().split("\t", 1)))
        self.add_action(a)
        a = Gio.SimpleAction.new("zoom", GLib.VariantType.new("i"))
        a.connect("activate", lambda _a, p: self.picture.set_content_fit(ZOOM[p.get_int32()][1]))
        self.add_action(a)
        a = Gio.SimpleAction.new("winsize", GLib.VariantType.new("i"))
        a.connect("activate", lambda _a, p: self.window_size(p.get_int32()))
        self.add_action(a)
        a = Gio.SimpleAction.new("rate", GLib.VariantType.new("d"))
        a.connect("activate", lambda _a, p: self.player.set_rate(p.get_double()))
        self.add_action(a)
        # radio visualisations: built-in styles and those plugins registered
        self.visualizers = {s.id: (_(s.label), "draw", s) for s in STYLES}
        # a plugin's choices (e.g. preset folders) get ids "plugin:name|choice"
        self._vis_choices = {}
        choice_fns = getattr(self.app.plugins, "visualizer_choices", {})
        for _plugin, name, kind, factory in self.app.plugins.visualizers:
            vid = f"plugin:{name}"
            self.visualizers[vid] = (name, kind, factory)
            if name not in choice_fns:
                continue
            try:
                choices = [str(c) for c in choice_fns[name]()]
            except Exception as e:
                print(f"{name}: no choices ({e})")
                choices = []
            self._vis_choices[vid] = choices
            for c in choices:
                self.visualizers[f"{vid}|{c}"] = (f"{name}: {c}", kind, functools.partial(factory, c))
        if self.settings.get("visualizer") == "plugin:GOOM" and "plugin:GOOM" not in self.visualizers:
            self.settings["visualizer"] = "goomhd"      # the plain GOOM add-on was taken out
        if self.settings.get("visualizer") not in self.visualizers:
            self.settings["visualizer"] = DEFAULT_STYLE
        a = Gio.SimpleAction.new_stateful("vis", GLib.VariantType.new("s"),
                                          GLib.Variant.new_string(self.settings["visualizer"]))
        a.connect("activate", lambda _a, p: self.set_visualizer(p.get_string()))
        self.add_action(a)
        a = Gio.SimpleAction.new("plugin-action", GLib.VariantType.new("i"))
        a.connect("activate", lambda _a, p: self._run_plugin_action(p.get_int32()))
        self.add_action(a)
        # plugin playback effects (PluginAPI.add_audio_filter / add_video_filter):
        # one check item each, "win.effect-audio-0" ...
        for kind in ("audio", "video"):
            for i, (_plugin, name, _f) in enumerate(self.app.plugins.effects(kind)):
                a = Gio.SimpleAction.new_stateful(
                    f"effect-{kind}-{i}", None,
                    GLib.Variant.new_boolean(self.app.plugins.effect_enabled(kind, name)))
                a.connect("activate", self._toggle_effect, kind, name)
                self.add_action(a)
        for name, init, fn in (("video-off", False, lambda v: self.player.disable_video(v)),
                               ("pl-random", False, lambda v: setattr(self, "playlist_random", v)),
                               ("pl-repeat", False, lambda v: setattr(self, "playlist_repeat", v))):
            a = Gio.SimpleAction.new_stateful(name, None, GLib.Variant.new_boolean(init))

            def toggle(act, _p, fn=fn):
                v = not act.get_state().get_boolean()
                act.set_state(GLib.Variant.new_boolean(v))
                fn(v)
            a.connect("activate", toggle)
            self.add_action(a)

        accels = {
            "win.open-file": ["<Ctrl>o"], "win.open-url": ["<Ctrl>u"], "win.epg": ["<Ctrl>e"],
            "win.timers": ["<Ctrl>t"], "win.scan": ["<Ctrl><Shift>s"], "win.prefs": ["<Ctrl>comma"],
            "win.record": ["<Ctrl>r"], "win.fullscreen": ["F11"], "win.toggle-list": ["F9"],
            "win.teletext": ["<Ctrl><Shift>t"], "win.screenshot": ["<Ctrl><Shift>p"],
            "win.ch-next": ["Page_Up"], "win.ch-prev": ["Page_Down"],
            "win.last-channel": ["<Ctrl>BackSpace"], "win.editor": ["<Ctrl><Shift>e"],
            "win.toggle-mode": ["<Ctrl>m"], "win.mode-favourites": ["<Ctrl>d"],
            "win.shortcuts": ["<Ctrl>question"],
        }
        for k, v in accels.items():
            self.app.set_accels_for_action(k, v)

    def _toggle_effect(self, action, _param, kind, name):
        """Switch a plugin playback effect on or off; the playing pipeline is
        built again with it."""
        on = not action.get_state().get_boolean()
        action.set_state(GLib.Variant.new_boolean(on))
        self.app.plugins.set_effect_enabled(kind, name, on)
        try:
            self.settings.save()
        except OSError:
            pass
        self.player.restart()

    def _run_plugin_action(self, index):
        try:
            _plugin, _label, cb = self.app.plugins.menu_actions[index]
            cb(self.app)
        except Exception as e:
            self.set_status(_("Plugin action failed: {e}").format(e=e))

    def _effects_menu(self, kind):
        """The plugin effects of ``kind`` as check items, or None if there are none."""
        effects = self.app.plugins.effects(kind)
        if not effects:
            return None
        menu = Gio.Menu()
        for i, (_plugin, name, _f) in enumerate(effects):
            menu.append(_menu_label(name), f"win.effect-{kind}-{i}")
        return menu

    def _menu(self):
        m = Gio.Menu()
        file = Gio.Menu()
        file.append(_("Open Media File…"), "win.open-file")
        file.append(_("Open URL…"), "win.open-url")
        file.append(_("Import Channel List…"), "win.import")
        file.append(_("Export Channel List…"), "win.export")
        m.append_section(None, file)
        # programme guide and the channel's interactive service, second group
        guide = Gio.Menu()
        guide.append(_("Programme Guide (EPG)"), "win.epg")
        guide.append(_("Update Internet EPG (XMLTV)"), "win.xmltv")
        guide.append(_("Export Programme Guide (XMLTV)…"), "win.export-epg")
        guide.append(_("HbbTV (red button)"), "win.hbbtv")
        m.append_section(None, guide)
        tv = Gio.Menu()
        tv.append(_("Switch TV / Radio"), "win.toggle-mode")
        tv.append(_("Recordings"), "win.mode-recordings")
        tv.append(_("Timer Recordings"), "win.timers")
        tv.append(_("Favourites Lists…"), "win.favourites")
        tv.append(_("Record with Options…"), "win.record-options")
        tv.append(_("Recording and Device Statistics"), "win.stats")
        tv.append(_("Channel Analysis…"), "win.analysis")
        diag = Gio.Menu()
        diag.append(_("Spectrum…"), "win.spectrum")
        diag.append(_("Dish Alignment Aid…"), "win.alignment")
        diag.append(_("Reception Log…"), "win.reception-log")
        tv.append_submenu(_("Signal Diagnostics"), diag)
        tv.append(_("Teletext"), "win.teletext")
        tv.append(_("CAM Menu (CI Module)…"), "win.cam-menu")
        # channel search, channel editor and DVB-I live in the preferences
        # (Tuner and Channels, Internet); their shortcuts still work
        m.append_section(None, tv)

        play = Gio.Menu()
        self.audio_menu = Gio.Menu()
        self.sub_menu = Gio.Menu()
        play.append_submenu(_("Audio Track"), self.audio_menu)
        play.append_submenu(_("Subtitles"), self.sub_menu)
        # HLS/DASH channels: the picture variant; radio stations with several
        # streams: the bitrate (lindvb.streamquality)
        self.stream_quality_menu = Gio.Menu()
        play.append_submenu(_("Stream Quality"), self.stream_quality_menu)
        rate = Gio.Menu()
        for r in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            rate.append(f"{r:g}×", f"win.rate({r})")
        play.append_submenu(_("Play Rate"), rate)
        jump = Gio.Menu()
        jump.append(_("Back 10 s"), "win.back10")
        jump.append(_("Forward 10 s"), "win.fwd10")
        jump.append(_("Back 1 min"), "win.back60")
        jump.append(_("Forward 1 min"), "win.fwd60")
        jump.append(_("Back to Live"), "win.live")
        play.append_submenu(_("Jump"), jump)
        pl = Gio.Menu()
        pl.append(_("Next"), "win.playlist-next")
        pl.append(_("Previous"), "win.playlist-prev")
        pl.append(_("Random Order"), "win.pl-random")
        pl.append(_("Endless Playback"), "win.pl-repeat")
        play.append_submenu(_("Playlist"), pl)
        play.append(_("Keep Timeshift as Recording"), "win.keep-timeshift")
        play.append(_("Rebuild Playback"), "win.rebuild")
        play.append(_("Video Off (audio only)"), "win.video-off")
        pip = Gio.Menu()
        pip.append(_("Show Selected Channel"), "win.pip")
        pip.append(_("Swap Pictures"), "win.pip-swap")
        pip.append(_("Close"), "win.pip-close")
        play.append_submenu(_("Picture in Picture"), pip)
        play.append(_("Channel Mosaic…"), "win.mosaic")
        sleep = Gio.Menu()
        for mins in SLEEP_MINUTES:
            sleep.append(_("Stop in {mins} min").format(mins=mins), f"win.sleep-{mins}")
        sleep.append(_("Stop after current programme"), "win.sleep-programme")
        sleep.append(_("Cancel"), "win.sleep-off")
        play.append_submenu(_("Sleep Timer"), sleep)
        delay = Gio.Menu()
        delay.append(_("Sound Later (+{AUDIO_DELAY_STEP} ms, K)").format(AUDIO_DELAY_STEP=AUDIO_DELAY_STEP), "win.audio-later")
        delay.append(_("Sound Earlier (−{AUDIO_DELAY_STEP} ms, J)").format(AUDIO_DELAY_STEP=AUDIO_DELAY_STEP), "win.audio-earlier")
        delay.append(_("Reset"), "win.audio-delay-reset")
        play.append_submenu(_("Audio Delay (this channel)"), delay)
        effects = self._effects_menu("audio")
        if effects is not None:
            play.append_submenu(_("Audio Effects"), effects)

        view = Gio.Menu()
        view.append(_("Full Screen"), "win.fullscreen")
        view.append(_("Show/Hide Channel List"), "win.toggle-list")
        zoom = Gio.Menu()
        for i, (name, _f) in enumerate(ZOOM):
            zoom.append(name, f"win.zoom({i})")
        view.append_submenu(_("Aspect / Zoom"), zoom)
        ws = Gio.Menu()
        for p in (50, 75, 100, 200):
            ws.append(f"{p}%", f"win.winsize({p})")
        view.append_submenu(_("Window Size"), ws)
        view.append(_("Picture Settings…"), "win.picture")
        view.append(_("Equalizer…"), "win.equalizer")
        effects = self._effects_menu("video")
        if effects is not None:
            view.append_submenu(_("Video Effects"), effects)
        # shared with the visualisation button in the control bar
        self.vis_menu = vis = Gio.Menu()
        for vid, (label, _kind, _f) in self.visualizers.items():
            if "|" in vid:
                continue
            if self._vis_choices.get(vid):
                vis.append_submenu(_menu_label(label), self._vis_choice_menu(vid))
            else:
                vis.append_item(_vis_item(label, vid))
        view.append_submenu(_("Radio Visualisation"), vis)
        view.append(_("Screenshot"), "win.screenshot")
        # the playback (audio track … audio delay) and view (full screen …
        # screenshot) sections are only in the gear menu of the control bar,
        # not in the main menu; their shortcuts are application accels and
        # work without a menu entry.
        self.settings_menu = Gio.Menu()
        self.settings_menu.append_section(None, play)
        self.settings_menu.append_section(None, view)
        end = Gio.Menu()
        end.append(_("Preferences"), "win.prefs")
        end.append(_("Keyboard Shortcuts"), "win.shortcuts")
        end.append(_("Plugins…"), "win.plugins")
        for i, (_plugin, label, _cb) in enumerate(self.app.plugins.menu_actions):
            end.append(label, f"win.plugin-action({i})")
        end.append(_("Report a Problem…"), "win.report-problem")
        end.append(_("About LinDVB"), "win.about")
        m.append_section(None, end)
        return m

    # ------------------------------------------------------------------ layout
    def _build_ui(self):
        menu_model = self._menu()

        # slim header: channel list toggle, title/now playing, guide and main menu
        hb = Gtk.HeaderBar()
        self.set_titlebar(hb)
        self.list_btn = Gtk.ToggleButton(icon_name="sidebar-show-symbolic", active=True,
                                         tooltip_text=_("Show/hide channel list (F9)"))
        self.list_btn.connect("toggled", lambda b: self.sidebar.set_visible(b.get_active()))
        hb.pack_start(self.list_btn)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.title_label = Gtk.Label(label=APP_NAME, css_classes=["title"],
                                     ellipsize=Pango.EllipsizeMode.END)
        self.subtitle_label = Gtk.Label(css_classes=["subtitle"], ellipsize=Pango.EllipsizeMode.END,
                                        visible=False)
        title_box.append(self.title_label)
        title_box.append(self.subtitle_label)
        hb.set_title_widget(title_box)
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu_model,
                              tooltip_text=_("Main menu (F10)"))
        menu.set_primary(True)
        hb.pack_end(menu)
        hb.pack_end(Gtk.Button(icon_name="x-office-calendar-symbolic", action_name="win.epg",
                               tooltip_text=_("Programme guide (Ctrl+E)")))
        self._ttx_menu = None
        self.ttx_btn = Gtk.Button(icon_name="lindvb-teletext-symbolic", action_name="win.teletext",
                                  tooltip_text=_("Teletext (Ctrl+Shift+T)"))
        # held down (or right click): choose between the HbbTV and the classic teletext
        hold = Gtk.GestureLongPress(delay_factor=2.0)
        hold.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)    # before the button's own click
        hold.connect("pressed", self._teletext_choice)
        self.ttx_btn.add_controller(hold)
        right = Gtk.GestureClick(button=3)
        right.connect("pressed", lambda g, _n, x, y: self._teletext_choice(g, x, y))
        self.ttx_btn.add_controller(right)
        hb.pack_end(self.ttx_btn)
        # HbbTV: like the red button of a remote control
        # like the TXT button: always there, greyed out when the channel has none
        self.hbbtv_btn = Gtk.Button(label=_("HbbTV"), action_name="win.hbbtv",
                                    css_classes=["lv-hbbtv"],
                                    tooltip_text=_("HbbTV: not available on this channel"))
        self.lookup_action("hbbtv").set_enabled(False)
        hb.pack_end(self.hbbtv_btn)

        # sidebar
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["lv-sidebar"])
        side.set_size_request(260, -1)
        head = Gtk.Box(spacing=8, margin_start=10, margin_end=10, margin_top=12)
        # TV / Radio / Favourites / Recordings tabs: the list shows one kind at
        # a time; the buttons show a symbol, the tooltip says what it is
        seg = Gtk.Box(css_classes=["linked", "lv-mode"], hexpand=True, homogeneous=True)
        self.mode_btns = {}
        group = None
        for mode, label, icon, tip in (
                ("tv", "TV", "lindvb-tv-symbolic", _("Show TV channels (Ctrl+M switches)")),
                ("radio", _("Radio"), "lindvb-radio-symbolic",
                 _("Show radio stations (Ctrl+M switches)")),
                ("favourites", _("Favourites"), "starred-symbolic",
                 _("Show your favourites lists (Ctrl+D)")),
                ("recordings", _("Recordings"), "lindvb-cassette-symbolic",
                 _("Show your recordings (double-click plays one)"))):
            b = Gtk.ToggleButton(icon_name=icon, active=mode == self.tab, hexpand=True,
                                 tooltip_text=tip)
            b.update_property([Gtk.AccessibleProperty.LABEL], [label])
            if group is None:
                group = b
            else:
                b.set_group(group)
            b.connect("toggled", self._on_mode_toggled, mode)
            self.mode_btns[mode] = b
            seg.append(b)
        head.append(seg)
        side.append(head)
        srow = Gtk.Box(spacing=8, margin_start=10, margin_end=10)
        self.search = Gtk.SearchEntry(placeholder_text=_("Search name or number"), hexpand=True)
        self.search.connect("search-changed", lambda _e: self._refilter())
        self.search.connect("activate", lambda _e: self._activate_first())
        srow.append(self.search)
        self.count_label = Gtk.Label(xalign=1, css_classes=["lv-count"])
        srow.append(self.count_label)
        side.append(srow)
        # the channel page (filters + list) and the recordings page share the search
        self.side_stack = Gtk.Stack(vexpand=True,
                                    transition_type=Gtk.StackTransitionType.CROSSFADE)
        chan_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        # the filter in four linked steps (lindvb.listfilter): source and area
        # above, filter and sort order below; the choices of TV and radio
        # come back at the next start
        self._list_fav = None        # favourites list the store holds (None: all channels)
        self._fav_pos = {}           # id(channel) -> place in that list (1, 2, ...)
        self._infos = {}             # id(channel) -> listfilter.Info, cleared on reload
        self._catalogues = {}        # mode -> (channels, Infos, Catalogue), cleared on reload
        self._lstate = listfilter.load(self.settings, self.mode)
        self.steps = [StepMenu(n, name, self._on_step) for n, name in enumerate(
            (_("Source"), _("Area"), _("Filter"), _("Sort by")), 1)]
        same_width = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        rows = []
        for pair in (self.steps[:2], self.steps[2:]):
            row = Gtk.Box(spacing=8, margin_start=10, margin_end=10)
            steps = Gtk.Box(spacing=8, homogeneous=True, hexpand=True)
            for step in pair:
                steps.append(step)
            row.append(steps)
            chan_page.append(row)
            rows.append(row)
        self.filter_row, self.sort_row = rows
        reset = Gtk.Button(icon_name="edit-clear-all-symbolic", css_classes=["flat"],
                           tooltip_text=_("Reset the filter and the search"))
        reset.update_property([Gtk.AccessibleProperty.LABEL],
                              [_("Reset the filter and the search")])
        reset.connect("clicked", lambda *_: self.reset_list_filter())
        self.sort_row.append(reset)
        spacer = Gtk.Box()           # the steps above as wide as the ones below
        self.filter_row.append(spacer)
        same_width.add_widget(reset)
        same_width.add_widget(spacer)
        # the favourites tab: which list (when there are several) and a button
        # to edit it in the channel editor; no other filters
        self.fav_row = Gtk.Box(spacing=8, margin_start=10, margin_end=10, visible=False)
        self._fav_sync = False
        self.fav_dd = Gtk.DropDown.new_from_strings([""])
        self.fav_dd.set_hexpand(True)
        self.fav_dd.set_tooltip_text(_("Favourites list"))
        self.fav_dd.update_property([Gtk.AccessibleProperty.LABEL], [_("Favourites list")])
        self.fav_dd.connect("notify::selected", lambda *_: self._on_fav_list())
        self.fav_row.append(self.fav_dd)
        self.fav_hint = Gtk.Label(label=_("No favourites list yet. Use the star of a channel "
                                          "to make one."), wrap=True, xalign=0, hexpand=True,
                                  css_classes=["dim-label"])
        self.fav_row.append(self.fav_hint)
        fav_edit = Gtk.Button(icon_name="document-edit-symbolic", css_classes=["flat"],
                              tooltip_text=_("Edit this favourites list"))
        fav_edit.update_property([Gtk.AccessibleProperty.LABEL], [_("Edit this favourites list")])
        fav_edit.connect("clicked", lambda *_: self.app.show_editor(fav_list=self._list_fav))
        self.fav_row.append(fav_edit)
        chan_page.append(self.fav_row)

        self.store = Gio.ListStore(item_type=Row)
        self.filter = Gtk.CustomFilter.new(self._filter_func)
        self._filter_model = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.filtered = Gtk.SortListModel(model=self._filter_model)
        self.selection = Gtk.SingleSelection(model=self.filtered, autoselect=False)
        fac = Gtk.SignalListItemFactory()
        fac.connect("setup", self._row_setup)
        fac.connect("bind", self._row_bind)
        fac.connect("unbind", self._row_unbind)
        self.listview = Gtk.ListView(model=self.selection, factory=fac)
        self.listview.set_single_click_activate(False)
        self.listview.connect("activate", lambda _l, pos: self.zap(self.filtered.get_item(pos).data))
        click = Gtk.GestureClick(button=3)
        click.connect("pressed", self._list_context)
        self.listview.add_controller(click)
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.listview)
        chan_page.append(sw)
        self.side_stack.add_named(chan_page, "channels")
        self.side_stack.add_named(self._build_recordings_page(), "recordings")
        self.side_stack.set_visible_child_name(
            "recordings" if self.tab == "recordings" else "channels")
        side.append(self.side_stack)
        self.sidebar = side

        # video + overlays (OSD, number entry, teletext subtitles)
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, hexpand=True, vexpand=True)
        self.picture.add_css_class("video")
        self.overlay = overlay = Gtk.Overlay()
        overlay.set_child(self.picture)
        # radio / audio-only: drawn visualisation over the (empty) picture
        self.vis = VisualizerArea(None, gpu=self.settings.get("visualizer_gpu", True))
        self.vis.set_visible(False)
        overlay.add_overlay(self.vis)
        # station logo, cover, song and clock over the visualisation
        self.nowplaying = NowPlayingOverlay(self.settings)
        self.nowplaying.set_visible(False)
        overlay.add_overlay(self.nowplaying)
        # the hands of a clock visualisation, in front of the overlay
        self.hands_layer = HandsLayer()
        self.hands_layer.set_visible(False)
        overlay.add_overlay(self.hands_layer)
        self.osd = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                           valign=Gtk.Align.END, halign=Gtk.Align.START,
                           margin_start=24, margin_end=24, margin_bottom=24,
                           width_request=self._osd_width())
        self.osd.add_css_class("osd")
        top = Gtk.Box(spacing=10)
        self.osd_num = Gtk.Label(css_classes=["lv-osd-num"], valign=Gtk.Align.CENTER)
        # max_width_chars: a long text is cut at the OSD's width instead of
        # widening the OSD (an ellipsized label asks for its whole text)
        self.osd_title = Gtk.Label(xalign=0, css_classes=["title"], hexpand=True,
                                   ellipsize=Pango.EllipsizeMode.END, max_width_chars=1)
        # the lock of an encrypted channel, as in the channel list
        self.osd_lock = Gtk.Image(icon_name="channel-secure-symbolic", pixel_size=18,
                                  css_classes=["lv-osd-icon"], valign=Gtk.Align.CENTER,
                                  tooltip_text=_("Encrypted"), visible=False)
        self.osd_clock = Gtk.Label(css_classes=["lv-osd-time"])
        for w in (self.osd_num, self.osd_title, self.osd_lock, self.osd_clock):
            top.append(w)
        self.osd_now = Gtk.Label(xalign=0, css_classes=["lv-osd-now"], ellipsize=Pango.EllipsizeMode.END,
                                 max_width_chars=1)
        # progress of the programme on air and the minutes it has left
        prog_row = Gtk.Box(spacing=8)
        self.osd_prog = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self.osd_left = Gtk.Label(css_classes=["lv-osd-time", "lv-osd-left"])
        prog_row.append(self.osd_prog)
        prog_row.append(self.osd_left)
        self.osd_prog_row = prog_row
        # genre, country, year of the programme on air
        self.osd_meta = Gtk.Label(xalign=0, css_classes=["lv-osd-meta"],
                                  ellipsize=Pango.EllipsizeMode.END, max_width_chars=1)
        self.osd_next = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["lv-osd-next"],
                                  max_width_chars=1)
        # technical row: where the channel comes from and the picture (left),
        # the sound on offer, languages and subtitles (right)
        self.osd_tech = tech = Gtk.Box(spacing=10, css_classes=["lv-osd-tech"])
        self.osd_video = Gtk.Box(spacing=5, valign=Gtk.Align.CENTER, hexpand=True)
        self.osd_tags = Gtk.Box(spacing=5, valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        tech.append(self.osd_video)
        tech.append(self.osd_tags)
        # quality of service: empty without signal, red / orange / yellow / green
        self.osd_quality = Gtk.ProgressBar(css_classes=["lv-osd-quality"])
        for w in (self.osd_quality, top, self.osd_now, prog_row, self.osd_meta, self.osd_next, tech):
            self.osd.append(w)
        self.osd.set_visible(False)
        overlay.add_overlay(self.osd)
        self.numlabel = Gtk.Label(css_classes=["osd-num"], halign=Gtk.Align.END,
                                  valign=Gtk.Align.START, margin_top=20, margin_end=20)
        self.numlabel.set_visible(False)
        overlay.add_overlay(self.numlabel)
        self.sublabel = Gtk.Label(css_classes=["ttxsub"], halign=Gtk.Align.CENTER,
                                  valign=Gtk.Align.END, margin_bottom=36, justify=Gtk.Justification.CENTER,
                                  wrap=True, can_target=False)
        self.sublabel.set_visible(False)
        overlay.add_overlay(self.sublabel)
        # DVB-I: banner of a channel that is not on air (IT-4, pop-up channels)
        self.oos = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER, can_target=False)
        self.oos_image = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN,
                                     width_request=480, height_request=270)
        self.oos_label = Gtk.Label(css_classes=["title-2"], wrap=True,
                                   justify=Gtk.Justification.CENTER)
        self.oos.append(self.oos_image)
        self.oos.append(self.oos_label)
        self.oos.set_visible(False)
        overlay.add_overlay(self.oos)
        # LinDVB logo, faint in the middle of the empty picture while nothing plays
        self.idle_logo = Gtk.Image(icon_name="lindvb", pixel_size=160, opacity=0.18,
                                   halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                                   can_target=False, css_classes=["lv-idle-logo"])
        overlay.add_overlay(self.idle_logo)
        from .pip import PipOverlay
        self.pip = PipOverlay(self)
        overlay.add_overlay(self.pip)
        from .hbbtv import HbbTV
        self.hbbtv = HbbTV(self)
        self.hbbtv.on_state = self._on_hbbtv_state
        overlay.connect("get-child-position", self._place_overlay_child)
        dbl = Gtk.GestureClick()
        dbl.connect("pressed", lambda g, n, *_: self.request_fullscreen_toggle()
                    if n == 2 else self.show_osd())
        self.picture.add_controller(dbl)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda _c, _dx, dy: (self.change_volume(-0.05 * dy), True)[1])
        self.picture.add_controller(scroll)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_pointer_motion)
        overlay.add_controller(motion)

        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, css_classes=["lv-paned"])
        self.paned.set_start_child(side)
        self.paned.set_end_child(overlay)
        self.paned.set_position(300)
        self.paned.set_shrink_start_child(False)
        self.paned.set_resize_start_child(False)

        # bottom control bar (floats over the picture in full screen)
        self.controls = self._build_controls()
        self.controls_revealer = Gtk.Revealer(child=self.controls, reveal_child=True,
                                              transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                              transition_duration=200)

        # status strip
        self.statusbar = Gtk.Box(spacing=16, css_classes=["statusbar"])
        self.status = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.signal_label = Gtk.Label(css_classes=["lv-signal"])
        self.ts_label = Gtk.Label()
        # running recordings: “● REC 3sat HD” (+N more), a click lists them all
        self.rec_label = Gtk.Label(css_classes=["rec"], max_width_chars=22,
                                   ellipsize=Pango.EllipsizeMode.END)
        self.rec_status = Gtk.Button(child=self.rec_label, css_classes=["flat", "lv-rec-status"],
                                     visible=False, valign=Gtk.Align.CENTER)
        self.rec_popover = Gtk.Popover(position=Gtk.PositionType.TOP,
                                       css_classes=["lv-rec-list"])
        self.rec_popover.set_parent(self.rec_status)
        self.rec_status.connect("clicked", lambda _b: self._show_rec_list())
        for w in (self.status, self.ts_label, self.rec_status, self.signal_label):
            self.statusbar.append(w)
        # a newer release (lindvb.updatecheck): a quiet link until clicked or closed
        self.update_box = Gtk.Box(spacing=2, visible=False)
        self.update_btn = Gtk.Button(css_classes=["flat", "lv-update"])
        self.update_btn.connect("clicked", lambda _b: self._open_update())
        close = Gtk.Button(icon_name="window-close-symbolic", css_classes=["flat"],
                           tooltip_text=_("Hide this notice until the next version"))
        close.connect("clicked", lambda _b: self._hide_update())
        self.update_box.append(self.update_btn)
        self.update_box.append(close)
        self.statusbar.insert_child_after(self.update_box, self.status)
        self._update = None

        self.main_box = box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.paned)
        box.append(self.controls_revealer)
        box.append(self.statusbar)
        self.set_child(box)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        # A running HbbTV application gets its keys ahead of the focused
        # widget: after a click on the HbbTV or teletext button, Enter would
        # press that button again (ending the teletext, or starting the
        # launcher bar) and the arrows would move the focus in the header bar.
        app_keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        app_keys.connect("key-pressed", self._on_app_key)
        self.add_controller(app_keys)
        # Space is play / pause only. A focused button, toggle or list row
        # would otherwise take it as "activate" before the handler above
        # sees it (e.g. a clicked "previous channel" button zapping on), so
        # Space is caught in the capture phase, ahead of the focused widget.
        space = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        space.connect("key-pressed", self._on_space)
        self.add_controller(space)

    def _build_controls(self):
        bar = Gtk.Box(spacing=8, css_classes=["lv-controls"], valign=Gtk.Align.CENTER)

        def btn(icon, action, tip, *classes):
            return Gtk.Button(icon_name=icon, action_name=action, tooltip_text=tip,
                              css_classes=list(classes), valign=Gtk.Align.CENTER)

        def menubtn(icon, model, tip):
            mb = Gtk.MenuButton(icon_name=icon, menu_model=model, tooltip_text=tip,
                                valign=Gtk.Align.CENTER, direction=Gtk.ArrowType.UP)
            return mb

        def sep():
            return Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-sep"])

        # transport
        self.prev_btn = btn("media-skip-backward-symbolic", "win.prev-item", _("Previous channel (Page Down)"))
        self.pause_btn = btn("media-playback-pause-symbolic", "win.pause",
                             _("Pause / timeshift (Space)"), "lv-play")
        self.stop_btn = btn("media-playback-stop-symbolic", "win.stop", _("Stop (switch the channel off)"))
        self.next_btn = btn("media-skip-forward-symbolic", "win.next-item", _("Next channel (Page Up)"))
        self.rec_btn = Gtk.ToggleButton(icon_name="media-record-symbolic", valign=Gtk.Align.CENTER,
                                        tooltip_text=_("Record current channel (Ctrl+R)"),
                                        css_classes=["lv-rec"])
        self.rec_btn.connect("clicked", lambda b: self.on_record() if b.get_active() !=
                             self._is_recording() else None)
        rec_menu = Gio.Menu()
        rec_menu.append(_("Record with Options…"), "win.record-options")
        self.rec_more = Gtk.MenuButton(menu_model=rec_menu, valign=Gtk.Align.CENTER,
                                       direction=Gtk.ArrowType.UP, css_classes=["lv-rec-more"],
                                       tooltip_text=_("Choose format and tracks for this recording"))
        rec_box = Gtk.Box(css_classes=["linked"], valign=Gtk.Align.CENTER)
        rec_box.append(self.rec_btn)
        rec_box.append(self.rec_more)
        for w in (self.prev_btn, self.pause_btn, self.stop_btn, self.next_btn, rec_box):
            bar.append(w)

        # seek bar: file position, or the timeshift buffer for live TV
        self.pos_label = Gtk.Label(label="--:--", css_classes=["lv-time"], xalign=1)
        self.seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.seek.set_draw_value(False)
        self.seek.set_hexpand(True)
        self.seek.set_sensitive(False)
        self.seek.add_css_class("lv-seek")
        self.seek.set_tooltip_text(_("Seek"))
        self.seek.connect("change-value", self._on_seek_changed)
        self.dur_label = Gtk.Label(label="--:--", css_classes=["lv-time"], xalign=0)
        self.live_btn = Gtk.Button(label=_("LIVE"), action_name="win.live", valign=Gtk.Align.CENTER,
                                   tooltip_text=_("Back to live (L)"), css_classes=["lv-live"], visible=False)
        for w in (self.pos_label, self.seek, self.dur_label, self.live_btn):
            bar.append(w)
        bar.append(sep())

        # volume
        self.mute_btn = Gtk.ToggleButton(icon_name="audio-volume-high-symbolic", tooltip_text=_("Mute (M)"),
                                         valign=Gtk.Align.CENTER)
        self.mute_btn.connect("toggled", lambda b: self._set_mute(b.get_active()))
        self.vol = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1.5, 0.05)
        self.vol.set_size_request(96, -1)
        self.vol.set_draw_value(False)
        self.vol.add_css_class("lv-volume")
        self.vol.set_tooltip_text(_("Volume"))
        self.vol.set_value(self.settings["volume"])
        self.vol.connect("value-changed", lambda s: self._set_volume(s.get_value()))
        bar.append(self.mute_btn)
        bar.append(self.vol)
        bar.append(sep())

        # tracks, settings, full screen
        bar.append(menubtn("audio-x-generic-symbolic", self.audio_menu, _("Audio track")))
        self.sub_btn = menubtn("media-view-subtitles-symbolic", self.sub_menu, _("Subtitles"))
        self.sub_btn.set_sensitive(False)        # until something with subtitles plays
        bar.append(self.sub_btn)
        bar.append(menubtn("emblem-system-symbolic", self.settings_menu, _("Playback and picture settings")))
        # radio visualisation picker: only usable while radio / audio is playing
        self.vis_btn = menubtn("lindvb-sine-wave-symbolic", self.vis_menu, "")
        self._set_vis_button(False)
        bar.append(self.vis_btn)
        self.fs_btn = btn("view-fullscreen-symbolic", "win.fullscreen", _("Full screen (F)"))
        bar.append(self.fs_btn)
        self._update_volume_icon()
        return bar

    # ------------------------------------------------------------------ channel list
    def _row_setup(self, _f, li):
        b = Gtk.Box(spacing=10)
        num = Gtk.Label(width_chars=4, xalign=1, css_classes=["lv-num"])
        # every row is as high as a row with a logo, whether its logo is
        # there, on its way, or missing (a symbol instead): a long list whose
        # rows change height while it scrolls makes the ListView misjudge
        # where it is, and the rows shake in place instead of scrolling
        icon = Gtk.Image(css_classes=["lv-chan-icon"], width_request=32, height_request=32)
        lbl = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END,
                        has_tooltip=True)
        # the tooltip (with the programme on air) is made only when it is shown
        lbl.connect("query-tooltip", self._row_tooltip)
        extra = Gtk.Image(css_classes=["lv-badge"])
        for w in (num, icon, lbl, extra):
            b.append(w)
        # in a favourites list the channels can be dragged into another order
        b.chan = None
        drag = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        drag.connect("prepare", self._row_drag_prepare, b)
        b.add_controller(drag)
        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        drop.connect("drop", self._row_drop, b)
        b.add_controller(drop)
        li.set_child(b)

    def _row_bind(self, _f, li):
        c = li.get_item().data
        li.get_child().chan = c
        num, icon, lbl, extra = list(_children(li.get_child()))
        pos = self._fav_pos.get(id(c)) if self._list_fav is not None else None
        num.set_text(str(pos) if pos else c.vchannel or str(c.number))
        path = self._list_logo(c)
        self._row_icons[icon] = (c, path)
        logo = None
        if path:
            _known, logo = self._logos.get(path)     # not ready yet: comes in later
        self._set_row_icon(icon, c, logo)
        self._row_labels[lbl] = c
        lbl.set_text(c.name)
        self._row_badges[extra] = c
        self._set_row_badge(extra, c)
        self._set_row_locked(li.get_child(), c)

    def _row_unbind(self, _f, li):
        li.get_child().chan = None
        _num, icon, lbl, extra = list(_children(li.get_child()))
        self._row_icons.pop(icon, None)
        self._row_labels.pop(lbl, None)
        self._row_badges.pop(extra, None)

    @staticmethod
    def _set_row_badge(extra, c):
        """The star of a favourite, else the lock of an encrypted channel."""
        extra.set_from_icon_name("starred-symbolic" if c.favourite else
                                 "channel-secure-symbolic" if c.encrypted else None)
        if c.favourite:
            extra.add_css_class("lv-fav")
        else:
            extra.remove_css_class("lv-fav")

    def _set_row_locked(self, box, c):
        """A channel no tuner can receive now is shown dimmed."""
        if id(c) in self._locked:
            box.add_css_class("lv-locked")
        else:
            box.remove_css_class("lv-locked")

    @staticmethod
    def _unreachable_text(c, why):
        if why == "busy":
            return _("{name} cannot be received now: every tuner is busy on another "
                     "frequency").format(name=c.name)
        return _("{name} cannot be received now: no suitable tuner is connected").format(
            name=c.name)

    def _why_unreachable(self, c, profiles=None, scanned=None):
        """TunerManager.why_unreachable, but a DVB-I channel is within reach
        when one of its other instances is (_try_failover switches to it).
        *scanned*: the channels to look for these in (default all)."""
        tuners = self.app.tuners
        why = tuners.why_unreachable(c, profiles)
        if why and c.dvbi_id and self.settings.get("dvbi_failover", True) and \
                any(not tuners.why_unreachable(alt, profiles)
                    for alt in self._instances_of(c, scanned)):
            return ""
        return why

    def _update_locks(self, force=False):
        """Dim the channels no tuner can receive now: none is connected for
        them, or recordings keep them busy on other transponders. *force*: the
        channels changed; else nothing is done while the tuners' state stays."""
        try:
            profiles = self.app.tuners.connected_profiles()
            state = self.app.tuners.reach_state(profiles)
            if state == self._reach_state and not force:
                return
            chans = self.app.db.channels
            locked = {}
            for c in chans:
                why = self.app.tuners.why_unreachable(c, profiles)
                if why:
                    locked[id(c)] = why
            # DVB-I: another instance may be in reach; looking for it only
            # among the channels in reach keeps this fast with a long list
            near = [c for c in chans if id(c) not in locked]
            for c in chans:
                if c.dvbi_id and id(c) in locked and \
                        not self._why_unreachable(c, profiles, near):
                    del locked[id(c)]
        except Exception as e:      # noqa: BLE001 - never in the way of the list
            debuglog.write("Tuner", f"unreachable channels not known: {e}")
            return
        self._reach_state = state
        self._locked = locked
        for lbl, c in list(self._row_labels.items()):
            box = lbl.get_parent()
            if box is not None:
                self._set_row_locked(box, c)

    def _locks_tick(self):
        self._update_locks()
        return True

    def _set_row_icon(self, icon, c, logo):
        if logo is not None:
            icon.set_from_paintable(logo)
            icon.set_pixel_size(32)
        else:
            icon.set_pixel_size(-1)
            icon.set_from_icon_name(chansort.source_icon(c))

    def _on_logo_ready(self, path, tex):
        """A logo came in from the background: show it in the rows that want it."""
        for icon, (c, p) in self._row_icons.items():
            if p == path:
                self._set_row_icon(icon, c, tex)

    def _row_tooltip(self, lbl, _x, _y, _kb, tooltip):
        c = self._row_labels.get(lbl)
        if c is None:
            return False
        now, _unused = self.app.epg.now_next(c.epg_key)
        tooltip.set_text(f"{c.root} / {c.category}" +
                         (_("\nNow: {title}").format(title=now.title) if now else "") +
                         ("\n" + self._unreachable_text(c, self._locked[id(c)])
                          if id(c) in self._locked else ""))
        return True

    def _list_logo(self, c):
        """_channel_logo, remembered per channel for the list (the picon folder
        is looked at again after half a minute, or when the list is reloaded)."""
        stamp = (self.settings.get("logo_dir") or "", c.logo, int(time.monotonic()) // 30)
        hit = self._logo_paths.get(id(c))
        if hit is not None and hit[0] == stamp:
            return hit[1]
        path = self._channel_logo(c)
        self._logo_paths[id(c)] = (stamp, path)
        return path

    def _channel_logo(self, c):
        """The channel's logo file: a picon or logo from the logo folder, else
        the DVB-I logo, else ""."""
        from .. import picons
        from .nowplaying import DEFAULT_LOGO_DIR
        folders = [self.settings.get("logo_dir") or str(DEFAULT_LOGO_DIR), str(DEFAULT_LOGO_DIR)]
        return picons.find(c, dict.fromkeys(folders)) or c.logo or ""

    def _filter_state(self):
        """What the list is filtered by; the filter steps None when they show
        all. A favourites list is only searched: TV and radio together, no
        other filters."""
        raw = self.search.get_text().strip()
        fav = self._list_fav is not None
        st = None if fav or self._lstate == listfilter.State() else self._lstate
        return raw, raw.lower(), fav, self.mode == "radio", st

    def _info(self, c):
        """What *c* brings to the filter steps, worked out once per channel."""
        i = self._infos.get(id(c))
        if i is None:
            i = self._infos[id(c)] = listfilter.info(c)
        return i

    def _filter_func(self, item):
        # _refilter reads the widgets once for the whole list, GTK asking for
        # single new rows reads them here
        raw, q, fav, radio, st = self._fstate or self._filter_state()
        c = item.data
        if not c.visible or c.dvbi_periods and id(c) in self._off_air:
            # DVB-I: hidden services and pop-up channels off air (IT-4), still
            # tunable by number
            return bool(raw) and raw.isdigit() and str(c.number) == raw
        if not fav and c.radio != radio:
            return False             # (a favourites list: the store holds just its channels)
        if st is not None:
            if not listfilter.matches(self._info(c), st):
                return False
            if st.value and not chansort.in_group(c, st.sort, st.value):
                return False
        if q:
            # a favourites list is numbered 1, 2, 3 ...
            number = self._fav_pos.get(id(c), "") if fav else c.number
            return listfilter.search_matches(q, number, c.name, c.vchannel)
        return True

    def reload_channels(self):
        self.app.favs.sync()
        self.app.epg.relink()
        self._logo_paths.clear()
        self._off_air = self._channels_off_air()
        self._infos.clear()
        self._catalogues.clear()
        self._lstate = listfilter.load(self.settings, self.mode)   # (a group renamed)
        self._update_locks(force=True)
        self._fill_store()
        self._show_filters()
        self._apply_sort()
        self._refilter()
        if self.current is not None:
            self._select_in_list(self.current)

    def _sort(self):
        """The sort order chosen; a favourites list keeps its own order."""
        return "number" if self._list_fav is not None else self._lstate.sort

    def _rank_rows(self, srt):
        """Number the rows in the order of *srt* for the sorter."""
        rows = [self.store.get_item(i) for i in range(self.store.get_n_items())]
        rows.sort(key=lambda r: chansort.sort_key(r.data, srt), reverse=srt == "za")
        for i, r in enumerate(rows):
            r.rank = i

    def _apply_sort(self):
        """Sort the list in the order chosen."""
        srt = self._sort()
        sorter = None
        if srt != "number":
            self._rank_rows(srt)
            # a new sorter each time: GTK keeps the numbers of a sorter it knows
            sorter = Gtk.NumericSorter.new(
                Gtk.PropertyExpression.new(_ChannelRow.__gtype__, None, "rank"))
        self.filtered.set_sorter(sorter)

    # -- the four filter steps (lindvb.listfilter)
    def _set_list_mode(self, mode):
        """TV or radio: the list's mode, with the filter choices kept for it."""
        self.mode = mode
        self.settings["mode"] = mode
        self._lstate = listfilter.load(self.settings, mode)

    def _mode_catalogue(self):
        """The channels of the list mode, their Infos and what they offer to
        the steps, gathered once per mode until the list is reloaded."""
        hit = self._catalogues.get(self.mode)
        if hit is None:
            radio = self.mode == "radio"
            chans = [c for c in self.app.db.channels if c.radio == radio]
            infos = [self._info(c) for c in chans]
            hit = self._catalogues[self.mode] = (chans, infos,
                                                 listfilter.catalogue(chans, infos, radio))
        return hit

    def _update_steps(self):
        """Offer in each step what suits the choices before it, drop the
        choices no longer offered, and keep the choices in the settings."""
        if self.tab == "favourites":
            return
        chans, infos, cat = self._mode_catalogue()
        st = listfilter.fit(self._lstate, cat)
        values = []
        if st.sort in chansort.GROUPED:
            values = chansort.values([c for c, i in zip(chans, infos)
                                      if listfilter.matches(i, st)], st.sort)
        if st.value not in values:
            st = replace(st, value="")
        self._lstate = st
        listfilter.save(self.settings, self.mode, st)
        self._show_steps(cat, st, values)

    def _show_steps(self, cat, st, values):
        """The entries, choices and summaries of the four steps; a step with
        nothing to choose is hidden (the row of steps 1 and 2 when both are)."""
        s1, s2, s3, s4 = self.steps
        srcs = cat.sources
        s1.set_sections([Section("sources", "", tuple(srcs))], {"sources": st.sources})
        s1.set_summary(_summary(srcs, st.sources, _("All sources")))
        s1.set_visible(len(srcs) > 1)
        areas = listfilter.areas(cat, st.sources)
        s2.set_sections([Section(f"areas:{n}", head if len(areas) > 1 else "", tuple(items))
                         for n, (head, items) in enumerate(areas)],
                        {f"areas:{n}": st.areas for n in range(len(areas))})
        s2.set_summary(_summary([(k, listfilter.label(cat, k)) for _h, items in areas
                                 for k, *_rest in items], st.areas, _("All areas")))
        s2.set_visible(bool(areas))
        self.filter_row.set_visible(s1.get_visible() or s2.get_visible())
        o = listfilter.offer(cat, st.sources)
        sections = []
        if o.reception:
            sections.append(Section("reception", _("Reception"), RECEPTIONS, radio=True))
        if o.qualities:
            sections.append(Section("qualities", _("Picture quality"),
                                    tuple((q, q) for q in o.qualities)))
        if o.tags:
            sections.append(Section("tags", _("Tags"), tuple((t, t) for t in o.tags)))
        s3.set_sections(sections, {"reception": st.reception, "qualities": st.qualities,
                                   "tags": st.tags})
        shown = ([dict(RECEPTIONS)[st.reception]] if st.reception != "all" else []) + \
            [q for q in listfilter.QUALITIES if q in st.qualities] + sorted(st.tags)
        s3.set_summary(", ".join(shown) or _("All channels"))
        s3.set_visible(not o.empty)
        sorts = listfilter.sorts(cat, st.sources)
        sections = [Section("sort", "", tuple(sorts), radio=True)]
        if values:
            sections.append(Section("value", dict(sorts)[st.sort],
                                    (("", _("All")),) + tuple((v, v) for v in values),
                                    radio=True))
        s4.set_sections(sections, {"sort": st.sort, "value": st.value})
        s4.set_summary(st.value or dict(sorts)[st.sort])

    def _on_step(self, section, value):
        """The user changed a section of a step: the steps after it follow,
        then the list is filtered once."""
        st = self._lstate
        if section.sid.startswith("areas:"):
            st = replace(st, areas=(st.areas - {item[0] for item in section.items}) | value)
        elif section.sid == "sort":
            st = replace(st, sort=value, value="")
        else:
            st = replace(st, **{section.sid: value})
        self._set_list_state(st)

    def _set_list_state(self, st):
        sort = self._lstate.sort
        self._lstate = st
        self._update_steps()
        if self._lstate.sort != sort:
            self._apply_sort()
        self._refilter()

    def reset_list_filter(self):
        """All channels of the mode again: the four steps and the search reset."""
        self.search.set_text("")
        self._set_list_state(listfilter.State())

    # -- the filter and the favourites lists
    def current_fav_list(self):
        """The favourites list shown, else the one used last (or None)."""
        favs = self.app.favs
        i = self._list_fav
        if i is None:
            i = self.settings.get("fav_last", 0)
        return i if favs.valid(i) else (0 if len(favs) else None)

    def _rebuild_fav_lists(self):
        """The favourites tab's list dropdown, shown when there are several
        lists; the list used last stays chosen."""
        names = self.app.favs.names()
        self._fav_sync = True
        self.fav_dd.set_model(Gtk.StringList.new(["★ " + n for n in names]))
        i = self.current_fav_list()
        if i is not None:
            self.fav_dd.set_selected(i)
        self._fav_sync = False
        self.fav_dd.set_visible(len(names) > 1)
        self.fav_hint.set_visible(not names)

    def _fill_store(self):
        """All channels, or in the favourites tab the channels of the list
        chosen in the list's own order."""
        i = None
        if self.tab == "favourites":
            favs, i = self.app.favs, self.settings.get("fav_last", 0)
            i = i if favs.valid(i) else (0 if len(favs) else None)
        if i is not None:
            chans = self.app.favs.channels(i)
            self._list_fav = i
            self._fav_pos = {id(c): n for n, c in enumerate(chans, 1)}
        else:
            chans = [] if self.tab == "favourites" else self.app.db.channels
            self._list_fav = None
            self._fav_pos = {}
        self._fstate = self._filter_state()      # read once for all the new rows
        try:
            self.store.splice(0, self.store.get_n_items(), [_ChannelRow(c) for c in chans])
        finally:
            self._fstate = None

    def _show_list(self, keep=None):
        """Fill, sort and filter the list again and keep the channel watched
        (or *keep*, when it is still in the list) selected."""
        self._fill_store()
        self._apply_sort()
        self._refilter()
        if keep is not None and self._select_in_list(keep):
            return
        if self.current is not None:
            self._select_in_list(self.current)

    def _on_fav_list(self):
        if self._fav_sync:
            return
        i = self.fav_dd.get_selected()
        if self.app.favs.valid(i):
            self.settings["fav_last"] = i
            self._show_list()

    def favourites_changed(self, keep_list=False):
        """Favourites lists or their channels changed: list dropdown, list and stars.

        *keep_list*: only which channels are in which list changed (a star
        set or taken away from the list). The list of all channels then
        stays as it is, with its selection, focus and scroll position, and
        only the stars of the rows on screen change; a favourites list shown
        is filled again, keeping the selected channel selected."""
        self._rebuild_fav_lists()
        if keep_list and self.tab != "favourites" and self._list_fav is None:
            for extra, c in self._row_badges.items():
                self._set_row_badge(extra, c)
            return
        keep = None
        if keep_list:
            pos = self.selection.get_selected()
            if pos < self.filtered.get_n_items():
                keep = self.filtered.get_item(pos).data
        self._show_list(keep)

    def _refilter(self):
        self._fstate = self._filter_state()
        try:
            self.filter.changed(Gtk.FilterChange.DIFFERENT)
        finally:
            self._fstate = None
        if self.tab == "recordings":
            self.rec_filter.changed(Gtk.FilterChange.DIFFERENT)
            n, total = self.rec_filtered.get_n_items(), self.rec_store.get_n_items()
            self.count_label.set_text(_("{n} of {total}").format(n=n, total=total))
            self.count_label.set_tooltip_text(_("{n} of {total} recordings shown").format(n=n, total=total))
            return
        radio = self.mode == "radio"
        fav = self._list_fav is not None
        if fav:
            total = self.store.get_n_items()
        else:
            total = sum(1 for c in self.app.db.channels if c.radio == radio)
        n = self.filtered.get_n_items()
        self.count_label.set_text(_("{n} of {total}").format(n=n, total=total))
        if fav:
            tip = _("{n} of {total} favourites shown")
        elif radio:
            tip = _("{n} of {total} radio stations shown")
        else:
            tip = _("{n} of {total} TV channels shown")
        self.count_label.set_tooltip_text(tip.format(n=n, total=total))

    def _activate_first(self):
        if self.tab == "recordings":
            if self.rec_filtered.get_n_items():
                self.play_recording(self.rec_filtered.get_item(0).data)
            return
        n = self.filtered.get_n_items()
        if not n:
            return
        q = self.search.get_text().strip()
        if q.isdigit():
            # digits also find names ("3sat"): Enter still tunes the channel
            # with that number when it is in the list
            fav = self._list_fav is not None
            for i in range(n):
                c = self.filtered.get_item(i).data
                num = self._fav_pos.get(id(c), "") if fav else c.number
                if str(num) == q:
                    self.zap(c)
                    return
        self.zap(self.filtered.get_item(0).data)

    def _list_context(self, gesture, _n, x, y):
        pos = self.selection.get_selected()
        if pos == Gtk.INVALID_LIST_POSITION:
            return
        c = self.filtered.get_item(pos).data
        pop = Gtk.PopoverMenu.new_from_model(self._channel_menu(c))
        pop.set_parent(self.listview)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        pop.popup()

    def _channel_menu(self, c):
        favs = self.app.favs
        shown = self._list_fav
        for name, fn in (("ctx-fav-new", lambda: self.new_fav_list(c)),
                         ("ctx-fav-manage", lambda: self.app.show_favourites()),
                         ("ctx-fav-up", lambda: self.move_favourite(c, -1)),
                         ("ctx-fav-down", lambda: self.move_favourite(c, 1)),
                         ("ctx-fav-top", lambda: self.move_favourite(c, "top")),
                         ("ctx-fav-bottom", lambda: self.move_favourite(c, "bottom")),
                         ("ctx-play", lambda: self.zap(c)),
                         ("ctx-rec", lambda: self.app.timers.record_now(c)),
                         ("ctx-edit", lambda: self.app.show_editor(c)),
                         ("ctx-epg", lambda: self.app.show_epg(c)),
                         ("ctx-pip", lambda: self.pip.show_channel(c)),
                         ("ctx-analysis", lambda: self.app.show_analysis(c))):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            self.add_action(a)
        a = Gio.SimpleAction.new("ctx-fav", GLib.VariantType.new("i"))
        a.connect("activate", lambda _a, p: self.toggle_favourite(c, p.get_int32()))
        self.add_action(a)

        def fav_item(label, i):
            item = Gio.MenuItem.new(_menu_label(label), None)
            item.set_action_and_target_value("win.ctx-fav", GLib.Variant.new_int32(i))
            return item

        m = Gio.Menu()
        m.append(_("Watch"), "win.ctx-play")
        names = favs.names()
        if shown is not None:
            # the favourites list shown: remove and sort
            m.append_item(fav_item(_("Remove from “{name}”").format(name=names[shown]), shown))
            order = Gio.Menu()
            order.append(_("Move up"), "win.ctx-fav-up")
            order.append(_("Move down"), "win.ctx-fav-down")
            order.append(_("Move to the top"), "win.ctx-fav-top")
            order.append(_("Move to the bottom"), "win.ctx-fav-bottom")
            m.append_submenu(_("Order in this list"), order)
        elif len(names) == 1:
            m.append_item(fav_item(_("Remove from Favourites") if favs.contains(0, c)
                                   else _("Add to Favourites"), 0))
        lists = Gio.Menu()
        for i, name in enumerate(names):
            lists.append_item(fav_item(("✓ " if favs.contains(i, c) else "    ") + name, i))
        more = Gio.Menu()
        more.append(_("New list…"), "win.ctx-fav-new")
        more.append(_("Manage favourites lists…"), "win.ctx-fav-manage")
        lists.append_section(None, more)
        m.append_submenu(_("Favourites lists"), lists)
        m.append(_("Record"), "win.ctx-rec")
        m.append(_("Programme Guide"), "win.ctx-epg")
        m.append(_("Edit…"), "win.ctx-edit")
        if c.plays_url:
            m.append(_("Show as Picture in Picture"), "win.ctx-pip")
        m.append(_("Channel Analysis…"), "win.ctx-analysis")
        return m

    # ------------------------------------------------------------------ picture in picture
    def pip_selected(self):
        pos = self.selection.get_selected()
        c = self.filtered.get_item(pos).data if pos != Gtk.INVALID_LIST_POSITION else None
        if c is None or (self.current is not None and c.key == self.current.key):
            c = self.previous
        if c is None:
            self.set_status(_("Select a channel in the list first"))
            return
        self.pip.show_channel(c)

    def pip_swap(self):
        """The small picture becomes the main one and the other way round."""
        small = self.pip.channel
        if small is None:
            return
        main = self.current
        self.zap(small)
        if main is not None and self.pip.show_channel(main):
            return
        self.pip.close()

    def _on_hbbtv_state(self, has_app, running):
        self.lookup_action("hbbtv").set_enabled(bool(has_app or running))
        self.hbbtv_btn.set_tooltip_text(
            _("Close the interactive service (Esc)") if running else
            _("Interactive service of the channel (red button, F5)") if has_app else
            _("HbbTV: not available on this channel"))
        self._update_teletext()

    def _place_overlay_child(self, overlay, widget, rect):
        """Picture in picture: a quarter of the video width in the bottom right corner.
        HbbTV: the 16:9 area of the video."""
        if widget is self.hbbtv.view and widget is not None:
            return self.hbbtv.place(overlay, rect)
        if widget is not self.pip:
            return False
        w, h = overlay.get_width(), overlay.get_height()
        pw = max(160, int(w * 0.28))
        ph = pw * 9 // 16
        rect.x, rect.y = max(0, w - pw - 18), max(0, h - ph - 18)
        rect.width, rect.height = pw, ph
        return True

    def pip_close(self):
        self.pip.close()

    def show_mosaic(self):
        from .pip import MosaicWindow
        chans = [self.filtered.get_item(i).data for i in range(self.filtered.get_n_items())]
        if not any(c.is_iptv for c in chans):
            chans = [c for c in self.app.db.channels if c.is_iptv]
        MosaicWindow(self.app, self, chans).present()

    def toggle_favourite(self, c, i=None):
        """Put *c* into favourites list *i* (default: the list shown or used
        last) or take it out."""
        favs = self.app.favs
        if i is None:
            i = self.current_fav_list()
        if i is None:
            i = favs.ensure_one()
        favs.toggle(i, c)
        self.app.favourites_changed(keep_list=True)

    def new_fav_list(self, c=None):
        """Ask for a name, make the list and put *c* into it."""
        from .favourites import ask_name

        def done(name):
            i = self.app.favs.create(name)
            if c is not None:
                self.app.favs.add(i, c)
            self.app.favourites_changed(keep_list=True)
        ask_name(self, _("New Favourites List"), _("New list"), done)

    def move_favourite(self, c, step, target=None, after=None):
        """Sort the favourites list shown: *step* -1/+1, "top", "bottom", or
        to the place of *target*."""
        i = self._list_fav
        favs = self.app.favs
        if i is None:
            return
        if target is not None:
            moved = favs.move_to(i, c, target, after)
        elif step in ("top", "bottom"):
            moved = favs.move_to_end(i, c, top=step == "top")
        else:
            moved = favs.move(i, c, step)
        if moved:
            self.app.favourites_changed(keep_list=True)

    def _row_drag_prepare(self, _src, _x, _y, box):
        """Drag a channel of a favourites list (sorted by number = list order)."""
        c = box.chan
        if c is None or self._list_fav is None or self._sort() != "number":
            return None
        return Gdk.ContentProvider.new_for_value(c.key)

    def _row_drop(self, _target, value, _x, y, box):
        target = box.chan
        if target is None or self._list_fav is None or not isinstance(value, str):
            return False
        src = next((c for c in self.app.favs.channels(self._list_fav) if c.key == value), None)
        if src is None or src is target:
            return False
        self.move_favourite(src, 0, target=target, after=y > box.get_height() / 2)
        return True

    # ------------------------------------------------------------------ recordings tab
    def _build_recordings_page(self):
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        bar = Gtk.Box(spacing=6, margin_start=10, margin_end=10)
        self.rec_folder_label = Gtk.Label(xalign=0, css_classes=["lv-count"], margin_start=10,
                                          margin_end=10, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.rec_sort_keys = ["newest", "oldest", "title", "channel", "size"]
        self.rec_sort = Gtk.DropDown.new_from_strings(
            [_("Newest first"), _("Oldest first"), _("By title"), _("By channel"),
             _("Largest first")])
        self.rec_sort.set_tooltip_text(_("Sort the recordings"))
        how = self.settings.get("rec_sort", "newest")
        self.rec_sort.set_selected(self.rec_sort_keys.index(how)
                                   if how in self.rec_sort_keys else 0)
        self.rec_sort.connect("notify::selected", lambda *_a: self._on_rec_sort())
        self.rec_sort.set_hexpand(True)
        bar.append(self.rec_sort)
        bar.append(Gtk.Button(icon_name="folder-open-symbolic", action_name="win.rec-folder",
                              tooltip_text=_("Open the recording folder"), css_classes=["flat"]))
        bar.append(Gtk.Button(icon_name="view-refresh-symbolic", action_name="win.rec-refresh",
                              tooltip_text=_("Look for new recordings"), css_classes=["flat"]))
        page.append(bar)
        page.append(self.rec_folder_label)

        self.rec_store = Gio.ListStore(item_type=Row)
        self.rec_filter = Gtk.CustomFilter.new(self._rec_filter_func)
        self.rec_filtered = Gtk.FilterListModel(model=self.rec_store, filter=self.rec_filter)
        self.rec_selection = Gtk.SingleSelection(model=self.rec_filtered, autoselect=False)
        fac = Gtk.SignalListItemFactory()
        fac.connect("setup", self._rec_row_setup)
        fac.connect("bind", self._rec_row_bind)
        self.rec_view = Gtk.ListView(model=self.rec_selection, factory=fac)
        self.rec_view.connect("activate", lambda _l, pos: self.play_recording(
            self.rec_filtered.get_item(pos).data))
        click = Gtk.GestureClick(button=3)
        click.connect("pressed", self._rec_context)
        self.rec_view.add_controller(click)
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.rec_view)
        self.rec_empty = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                   css_classes=["lv-count"], margin_start=20, margin_end=20,
                                   valign=Gtk.Align.START, margin_top=24)
        stack = self.rec_stack = Gtk.Stack(vexpand=True)
        stack.add_named(sw, "list")
        stack.add_named(self.rec_empty, "empty")
        page.append(stack)
        self.app.timers.connect("changed", lambda _t: self.tab == "recordings"
                                and self.reload_recordings())
        return page

    def _recording_folders(self):
        """The recording folder from the preferences plus any folder a timer uses."""
        folders = [self.settings.get("recording_dir", "")]
        old = old_snap_folder("Videos")   # where the snap recorded before
        if old is not None and old.is_dir():
            folders.append(str(old))
        folders += [t.folder for t in self.app.timers.timers if t.folder]
        return list(dict.fromkeys(str(Path(f).expanduser()) for f in folders if f))

    def _active_recording_paths(self):
        paths = set()
        for rec, _cap in list(self.app.timers.active.values()):
            try:
                paths.add(str(Path(rec.path).resolve()))
            except (OSError, AttributeError):
                pass
        return paths

    def reload_recordings(self):
        folders = self._recording_folders()
        recs = sort_recordings(find_recordings(folders), self.settings.get("rec_sort", "newest"))
        self._recording_now = self._active_recording_paths()
        self.rec_store.remove_all()
        self.rec_store.splice(0, 0, [Row(r) for r in recs])
        main = folders[0] if folders else ""
        self.rec_folder_label.set_text(main)
        self.rec_folder_label.set_tooltip_text("\n".join(folders))
        self.rec_empty.set_text(_("No recordings yet.\n\nRecordings are saved in\n{main}").format(main=main)
                                if main else _("No recording folder set in the preferences."))
        self.rec_stack.set_visible_child_name("list" if recs else "empty")
        self._refilter()

    def _on_rec_sort(self):
        self.settings["rec_sort"] = self.rec_sort_keys[self.rec_sort.get_selected()]
        self.reload_recordings()

    def _rec_filter_func(self, item):
        q = self.search.get_text().strip().lower()
        return not q or q in item.data.search_text()

    def _rec_row_setup(self, _f, li):
        b = Gtk.Box(spacing=10)
        # a fixed 80x45 slot: the preview picture, or a file-type icon
        thumb = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.START, width_request=80,
                        height_request=45)
        thumb.append(Gtk.Image(css_classes=["lv-chan-icon"], pixel_size=24, width_request=80))
        area = Gtk.DrawingArea(content_width=80, content_height=45, css_classes=["lv-rec-thumb"])
        area.set_draw_func(_draw_thumb)
        thumb.append(area)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, spacing=1)
        title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        sub = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["lv-count"])
        info = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, css_classes=["lv-count"])
        watched = Gtk.ProgressBar(css_classes=["lv-rec-progress"], margin_top=2, width_request=40)
        for w in (title, sub, info, watched):
            text.append(w)
        badge = Gtk.Image(icon_name="media-record-symbolic", css_classes=["rec"],
                          tooltip_text=_("Recording in progress"))
        for w in (thumb, text, badge):
            b.append(w)
        li.set_child(b)

    def _rec_row_bind(self, _f, li):
        r = li.get_item().data
        thumb, text, badge = list(_children(li.get_child()))
        title, sub, info, watched = list(_children(text))
        icon, picture = list(_children(thumb))
        icon.set_from_icon_name("audio-x-generic-symbolic" if r.is_audio
                                else "video-x-generic-symbolic")
        png = None if r.is_audio else self._thumbnail(r)
        pix = _thumb_pixbuf(png) if png is not None else None
        picture.pixbuf = pix
        picture.queue_draw()
        picture.set_visible(pix is not None)
        icon.set_visible(pix is None)
        title.set_text(r.title)
        sub.set_text(r.subtitle)
        sub.set_visible(bool(r.subtitle))
        info.set_text(r.details())
        progress = self.positions.progress(r.path)
        watched.set_fraction(progress)
        watched.set_visible(progress > 0)
        watched.set_tooltip_text(_("Watched") if self.positions.watched(r.path) else
                                 _("Watched up to {pos}").format(
                                     pos=_mmss(self.positions.get(r.path)["pos"]))
                                 if progress > 0 else None)
        tip = [str(r.path)]
        if r.description:
            tip.insert(0, r.description[:600])
        li.get_child().set_tooltip_text("\n\n".join(tip))
        try:
            running = str(r.path.resolve()) in getattr(self, "_recording_now", ())
        except OSError:
            running = False
        badge.set_visible(running)

    def _thumbnail(self, r):
        if self.thumbnailer is None:
            try:
                from ..thumbnails import Thumbnailer
                self.thumbnailer = Thumbnailer()
            except (ImportError, ValueError):
                self.thumbnailer = False
        if not self.thumbnailer:
            return None
        return self.thumbnailer.request(r.path, r.mtime, self._thumbnail_ready)

    def _thumbnail_ready(self, path, _png):
        # rebind the row of that recording
        for i in range(self.rec_store.get_n_items()):
            row = self.rec_store.get_item(i)
            if row.data.path == path:
                self.rec_store.splice(i, 1, [Row(row.data)])     # rebinds the row
                break
        return False

    def play_recording(self, r, from_start=False):
        if not r.path.exists():
            self.set_status(_("Recording not found: {path}").format(path=r.path))
            self.reload_recordings()
            return
        resume = None if from_start else self.positions.resume_at(r.path)
        self.play_files([str(r.path)])
        if resume:
            self._resume_at = (str(r.path), resume)
            self.set_status(_("Continuing at {pos}").format(pos=_mmss(resume)))

    def _track_position(self):
        """Remember how far the playing file got (every few seconds)."""
        if not (0 <= self.playlist_pos < len(self.playlist)) or self.current is not None:
            return True
        item = self.playlist[self.playlist_pos]
        pos = self.player.position()
        if pos is None:
            return True
        if self._resume_at and self._resume_at[0] == item:
            if pos[0] < self._resume_at[1] - 5:
                self.player.seek_to(self._resume_at[1])
            self._resume_at = None
            return True
        self.positions.update(item, pos[0], pos[1])
        self._positions_dirty = True
        return True

    def _save_positions(self):
        if self._positions_dirty:
            self.positions.save()
            self._positions_dirty = False
        return True

    def _set_watched(self, r, watched):
        p = self.positions.get(r.path)
        dur = (p or {}).get("dur") or r.duration or 1
        if watched:
            self.positions.update(r.path, dur, dur)
        else:
            self.positions.forget(r.path)
        self.positions.save()
        self.reload_recordings()

    def _show_recording_details(self, r):
        lines = [r.subtitle, r.details(), r.info.get("genre", ""), "", r.description,
                 "", str(r.path)]
        message(self, r.title, "\n".join(x for x in lines if x is not None).strip())

    def open_recording_folder(self, path=None):
        folder = Path(path) if path else Path(self.settings.get("recording_dir", "")).expanduser()
        if not folder.is_dir():
            self.set_status(_("Folder not found: {folder}").format(folder=folder))
            return
        try:
            Gio.AppInfo.launch_default_for_uri(folder.as_uri(), None)
        except GLib.Error as e:
            self.set_status(_("Cannot open {folder}: {message}").format(folder=folder, message=e.message))

    def _rec_context(self, _gesture, _n, x, y):
        pos = self.rec_selection.get_selected()
        if pos == Gtk.INVALID_LIST_POSITION:
            return
        r = self.rec_filtered.get_item(pos).data
        for name, fn in (("rec-ctx-play", lambda: self.play_recording(r)),
                         ("rec-ctx-restart", lambda: self.play_recording(r, from_start=True)),
                         ("rec-ctx-details", lambda: self._show_recording_details(r)),
                         ("rec-ctx-watched", lambda: self._set_watched(r, True)),
                         ("rec-ctx-unwatched", lambda: self._set_watched(r, False)),
                         ("rec-ctx-folder", lambda: self.open_recording_folder(r.path.parent)),
                         ("rec-ctx-delete", lambda: self._confirm_delete_recording(r))):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            self.add_action(a)
        m = Gio.Menu()
        m.append(_("Play"), "win.rec-ctx-play")
        if self.positions.resume_at(r.path):
            m.append(_("Play from the Beginning"), "win.rec-ctx-restart")
        m.append(_("Details…"), "win.rec-ctx-details")
        if self.positions.watched(r.path):
            m.append(_("Mark as Unwatched"), "win.rec-ctx-unwatched")
        else:
            m.append(_("Mark as Watched"), "win.rec-ctx-watched")
        m.append(_("Show in Folder"), "win.rec-ctx-folder")
        m.append(_("Delete…"), "win.rec-ctx-delete")
        pop = Gtk.PopoverMenu.new_from_model(m)
        pop.set_parent(self.rec_view)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        pop.popup()

    def _confirm_delete_recording(self, r):
        try:
            running = str(r.path.resolve()) in self._active_recording_paths()
        except OSError:
            running = False
        if running:
            self.set_status(_("Stop the recording before deleting it"))
            return
        dlg = Gtk.AlertDialog(message=_("Delete “{title}”?").format(title=r.title),
                              detail=_("{path}\n\nThe file is removed from the disk.").format(path=r.path),
                              buttons=[_("Cancel"), _("Delete")], cancel_button=0, default_button=0)

        def done(d, res):
            try:
                if d.choose_finish(res) != 1:
                    return
            except GLib.Error:
                return
            if 0 <= self.playlist_pos < len(self.playlist) and \
                    Path(self.playlist[self.playlist_pos]) == r.path:
                self.stop_playback()
            try:
                r.path.unlink()
                delete_info(r.path)
                self.positions.forget(r.path)
                self.positions.save()
                self.set_status(_("Deleted {name}").format(name=r.path.name))
            except OSError as e:
                self.set_status(_("Cannot delete {name}: {strerror}").format(name=r.path.name, strerror=e.strerror))
            self.reload_recordings()

        dlg.choose(self, None, done)

    # ------------------------------------------------------------------ zapping
    def zap(self, c):
        if c is None:
            return
        if self._out_of_reach(c):
            return
        if self.current and self.current.key != c.key:
            self.previous = self.current
        if self._switch_on_transponder(c):
            return
        self._release_capture()
        self.current = c
        self.stopped = None
        self.playlist = []
        self.set_title(f"{c.name} – {APP_NAME}")
        self._show_picture(True)
        self.player.audio_delay_ms = self.settings.get("audio_delays", {}).get(c.key, 0)
        self.player.stream_quality = streamquality.choice_for(self.settings, c.key,
                                                              radio=bool(c.radio))
        self.player.radio = bool(c.radio)
        self._tuned = c
        self._tried = {_tuning_sig(c)}
        self._subs_wanted = None
        self.oos.set_visible(False)
        off_air = bool(c.dvbi_periods) and not dvbi.available(c.dvbi_periods)
        if off_air:
            self._show_off_air(c)
        else:
            try:
                self._start_stream(c)
            except RuntimeError as e:
                if not self._try_failover(str(e)):
                    self.set_status(str(e))
                    self._update_teletext()
                    return
        self._update_teletext()
        self._remember(c)
        if self.tab in MODES and (self.mode == "radio") != c.radio:
            self.set_mode("radio" if c.radio else "tv", tune=False)
        elif self.tab not in MODES:
            self._set_list_mode("radio" if c.radio else "tv")
        self._select_in_list(c)
        if not off_air:
            self.set_status(_("Tuning {name}…").format(name=c.name))
        secs = int(self.settings.get("epg_info_seconds", self.settings["osd_seconds"]))
        if secs > 0:
            self.show_osd(secs)
        self._update_transport()
        self._update_visualizer()

    def _out_of_reach(self, c):
        """True (with a note) when no tuner can receive *c* now: the picture on
        screen stays instead of going dark. With nothing on screen the channel
        is tried as usual, which selects it and shows the error."""
        if self.current is None or self.stopped is not None or c.key == self.current.key:
            return False
        if c.dvbi_periods and not dvbi.available(c.dvbi_periods):
            return False                     # off air: its banner needs no tuner
        try:
            why = self._why_unreachable(c)
        except Exception as e:      # noqa: BLE001 - the tuner choice says it then
            debuglog.write("Tuner", f"reachable not known for {c.name}: {e}")
            return False
        if not why:
            return False
        self.set_status(self._unreachable_text(c, why))
        self._update_locks()
        return True

    def _switch_on_transponder(self, c):
        """Zap within the transponder of the live tuner without retuning:
        the capture keeps running, only the service changes."""
        cap = self.capture
        if cap is None or c.is_iptv or c.dvbi_periods or self.stopped is not None or \
                not hasattr(cap, "can_switch_to") or not cap.can_switch_to(c):
            return False
        cap.switch_service(c)
        self.current = c
        self.playlist = []
        self.set_title(f"{c.name} – {APP_NAME}")
        self._show_picture(True)
        self.player.audio_delay_ms = self.settings.get("audio_delays", {}).get(c.key, 0)
        self.player.stream_quality = streamquality.choice_for(self.settings, c.key,
                                                              radio=bool(c.radio))
        self.player.radio = bool(c.radio)
        self._tuned = c
        self._tried = {_tuning_sig(c)}
        self.oos.set_visible(False)
        self.quality.reset("dvb")
        self._update_quality_bar()
        self.hbbtv.channel_changed(c, cap)
        self.app.plugins.emit("channel-tuned", c, cap)
        self.player.play_capture(cap, c.sid, offset=None)
        self._update_teletext()
        self._remember(c)
        if self.tab in MODES and (self.mode == "radio") != c.radio:
            self.set_mode("radio" if c.radio else "tv", tune=False)
        elif self.tab not in MODES:
            self._set_list_mode("radio" if c.radio else "tv")
        self._select_in_list(c)
        secs = int(self.settings.get("epg_info_seconds", self.settings["osd_seconds"]))
        if secs > 0:
            self.show_osd(secs)
        self._update_transport()
        self._update_visualizer()
        return True

    def _watch_color_scheme(self):
        """Follow the desktop's light / dark switch while "system" is chosen."""
        def changed(*_a):
            if self.settings.get("theme", "dark") == "system":
                apply_theme(self.settings)
        try:
            src = Gio.SettingsSchemaSource.get_default()
            if src is not None and src.lookup("org.gnome.desktop.interface", True):
                self._gnome_iface = Gio.Settings.new("org.gnome.desktop.interface")
                self._gnome_iface.connect("changed::color-scheme", changed)
                self._gnome_iface.connect("changed::gtk-theme", changed)
        except Exception:          # noqa: BLE001 - no GNOME settings
            pass
        try:
            # KDE Plasma and other desktops tell it through the desktop portal
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._portal_watch = bus.signal_subscribe(
                PORTAL[0], PORTAL[2], "SettingChanged", PORTAL[1], APPEARANCE[0],
                Gio.DBusSignalFlags.NONE, changed)
        except Exception:          # noqa: BLE001 - no session bus
            pass

    def first_in_list(self):
        """The first channel of the channel list as shown (TV or radio, filter,
        group and order), or None when the list is empty."""
        if self.filtered.get_n_items():
            return self.filtered.get_item(0).data
        return None

    def _remember(self, c):
        """Last channel overall (tuned at start) and per kind (for the TV/Radio switch)."""
        self.settings["last_channel"] = c.key
        self.settings["last_radio_channel" if c.radio else "last_tv_channel"] = c.key
        try:
            self.settings.save()
        except OSError:
            pass

    # ------------------------------------------------------------------ TV / radio
    def _on_mode_toggled(self, btn, mode):
        if btn.get_active() and not self._mode_sync:
            self.set_mode(mode)

    def set_mode(self, mode, tune=True):
        """Show TV or radio channels; with ``tune`` also switch to the last
        channel watched (or listened to) in that mode. ``"recordings"`` shows
        the recordings instead and leaves playback alone."""
        if mode not in TABS:
            return
        self.tab = mode
        self._mode_sync = True
        self.mode_btns[mode].set_active(True)
        self._mode_sync = False
        self.search.set_placeholder_text(_("Search recordings") if mode == "recordings"
                                         else _("Search name or number"))
        if self.search.get_text():   # a search belongs to the tab it was typed in
            self.search.set_text("")
        if mode == "recordings":
            self.side_stack.set_visible_child_name("recordings")
            self.reload_recordings()
            return
        self.side_stack.set_visible_child_name("channels")
        self.settings["list_tab"] = "favourites" if mode == "favourites" else ""
        refill = mode == "favourites" or self._list_fav is not None
        if mode != "favourites":
            self._set_list_mode(mode)
        self._show_filters()
        if refill:                   # the store changes between a favourites list and all
            self._show_list()
        else:
            self._apply_sort()
            self._refilter()
        if not tune or (self.current is not None and self.current.radio == (mode == "radio")):
            return
        radio = mode == "radio"
        target = self.app.db.by_key(self.settings.get(f"last_{mode}_channel") or "")
        if target is None or target.radio != radio:
            target = next((c for c in self.app.db.channels if c.radio == radio), None)
        if target is None:
            self.set_status(_("No radio stations in the channel list") if radio
                            else _("No TV channels in the channel list"))
            return
        self.zap(target)

    def _show_filters(self):
        """The filter rows for TV and radio, the list choice for the favourites."""
        fav = self.tab == "favourites"
        self.sort_row.set_visible(not fav)
        self.fav_row.set_visible(fav)
        if fav:
            self.filter_row.set_visible(False)
            self._rebuild_fav_lists()
        else:
            self._update_steps()

    def _select_in_list(self, c):
        """Select *c* and bring it into view; False when it is not in the list."""
        for i in range(self.filtered.get_n_items()):
            if self.filtered.get_item(i).data.key == c.key:
                self.selection.set_selected(i)
                self._scroll_to_selected()
                return True
        return False

    def _scroll_to_selected(self):
        """Bring the selected row into view, once the list is on screen with its size.

        A ListView told to scroll before it has been laid out (at the start,
        while the list is hidden in full screen or behind the recordings)
        stays at the top and shows only its first row until it is scrolled
        by hand (GTK 4.14). So the scroll waits for a frame in which the list
        is mapped and has a height, and then goes to the row selected by then."""
        if self._scroll_tick or self._scroll_map:
            return                   # already waiting
        if self.listview.get_mapped():
            self._scroll_tick = self.listview.add_tick_callback(self._scroll_list_tick)
        else:
            self._scroll_map = self.listview.connect("map", self._scroll_list_mapped)

    def _scroll_list_mapped(self, lv):
        lv.disconnect(self._scroll_map)
        self._scroll_map = 0
        if self._scroll_tick == 0:
            self._scroll_tick = lv.add_tick_callback(self._scroll_list_tick)

    def _scroll_list_tick(self, lv, _clock):
        if not lv.get_mapped():      # hidden again: wait for it to come back
            self._scroll_tick = 0
            self._scroll_map = lv.connect("map", self._scroll_list_mapped)
            return GLib.SOURCE_REMOVE
        if lv.get_height() <= 0:
            return GLib.SOURCE_CONTINUE              # not laid out yet
        self._scroll_tick = 0
        pos = self.selection.get_selected()
        if pos >= self.filtered.get_n_items():          # (none: GTK_INVALID_LIST_POSITION)
            return GLib.SOURCE_REMOVE
        if hasattr(lv, "scroll_to"):                 # GTK >= 4.12
            lv.scroll_to(pos, Gtk.ListScrollFlags.NONE, None)
        else:
            lv.activate_action("list.scroll-to-item", GLib.Variant("u", pos))
        return GLib.SOURCE_REMOVE

    def step_item(self, step):
        """Previous/next button: playlist entry when a playlist runs, else channel."""
        if len(self.playlist) > 1:
            self.playlist_step(step)
        else:
            self.zap_relative(step)

    def set_title(self, title):
        super().set_title(title)
        name = title.removesuffix(f" – {APP_NAME}") if title else APP_NAME
        self.title_label.set_text(name or APP_NAME)
        if name == APP_NAME:
            self.subtitle_label.set_visible(False)

    def _update_heading(self):
        """Header subtitle: the programme on air on the current channel."""
        now = None
        if self.current:
            now, _ = self.app.epg.now_next(self.current.epg_key)
        self.subtitle_label.set_text(f"{hm(now.start)}–{hm(now.end)}  {now.title}" if now else "")
        self.subtitle_label.set_visible(bool(now))

    def _log_open_files(self):
        """Debug mode, every OPEN_FILES_INTERVAL s: the open files when their
        count changed, with the video decoder and deinterlacer in use (graphics
        buffers piled up while watching, until no file could be opened)."""
        summary = debuglog.open_files_summary()
        alive = debuglog.alive_summary()
        p = getattr(self, "player", None)
        video = getattr(p, "video", None)
        if summary and video is not None and getattr(video, "sink", None) is not None:
            from ..player import held_contexts
            held = held_contexts(video.sink)
            if held:
                alive = "; ".join(x for x in (alive, "video output holds " + ", ".join(held)) if x)
        key = (summary.partition(":")[0], alive)
        if summary and key != self._open_files_logged:
            self._open_files_logged = key
            dec = getattr(p, "video_decoder", None)
            debuglog.write("Diag", f"{summary}; video decoder {dec[0] if dec else '-'}, "
                                   f"deinterlacer {getattr(p, 'video_deinterlacer', None) or '-'}"
                                   + (f"; {alive}" if alive else ""))
        return True

    def _start_stream(self, c):
        """Play channel *c* (a list channel, or another instance of it)."""
        debuglog.write("Channel", "switch to " + debuglog.describe_channel(c))
        debuglog.write("Channel", "; ".join(p for p in (debuglog.open_files_summary(),
                                                         debuglog.alive_summary()) if p))
        self._nolock_since = None
        # DVB-I services without a stream (an HbbTV application) have nothing to measure
        # Tvheadend: the server measures the signal, LinDVB gets the stream only
        self.quality.reset("dvb" if not c.is_iptv else
                           "iptv" if (c.via_url or c.buffered) and c.url else None)
        self._direct_fallback = False
        self._update_quality_bar()
        if c.via_url or (c.is_iptv and not c.url):
            if c.url:
                self.player.play_uri(streamquality.play_url(c, self.settings), live=True)
            else:
                self.player.stop()          # DVB-I: an HbbTV application is the service
            self.hbbtv.channel_changed(c, None)
            # plugins and the user's scripts; no capture for a stream played directly
            self.app.plugins.emit("channel-tuned", c, None)
        else:
            if c.buffered:
                self._probe_renditions(c)
            self.capture = self.app.tuners.acquire(c, "live")
            self._live_from = self._live_start(self.capture)
            self.capture.connect("stats", self._on_stats)
            self.capture.connect("error", self._on_capture_error)
            self.capture.connect("connection", self._on_connection)
            self.capture.connect("eit", self.app.on_eit)
            self.capture.connect("provider-epg", self.app.on_provider_epg)
            self.capture.connect("tsid", self.app.on_tsid)
            self.capture.connect("service-type", self._on_service_type)
            self.capture.connect("nit", self.app.on_nit)
            self.capture.connect("ait-pid", self.app.on_ait_pid)
            self.capture.connect("stream-pids", self.app.on_stream_pids)
            self.capture.connect("alt-pids", self.app.on_alt_pids)
            self.capture.connect("scrambled", self._on_scrambled)
            # HbbTV follows the AIT of the channel the tuner was tuned for; a
            # channel that only shares its transponder starts without signalling.
            # A channel that only shares the transponder (a recording tuned
            # it) gets a view of its own signalling on the same capture.
            cap = self.capture
            if hasattr(cap, "watch_scrambling"):
                cap.watch_scrambling(c)     # the channel that plays, not the one tuned
            own = cap if cap.channel.key == c.key else \
                getattr(cap, "service_view", lambda _c: None)(c)
            self.hbbtv.channel_changed(c, own)
            self.app.plugins.emit("channel-tuned", c, self.capture)
            GLib.timeout_add(700, self._start_live, self.capture)
        if debuglog.enabled():
            self._log_channel_context(c)

    def _log_channel_context(self, c):
        """Shadow mode of the channel context (lindvb.channelcontext): what it
        knows about the channel just tuned, into the debug log."""
        try:
            ctx = channelcontext.ChannelContext(c, self.capture, self.settings,
                                                self.app.db.channels, self.app.tuners.profiles())
            debuglog.write("Channel", "context: " + ctx.describe())
        except (OSError, RuntimeError, AttributeError, TypeError, ValueError) as e:
            debuglog.write("Channel", f"context: not available ({e})")

    def _timeshift_off_text(self):
        """Why the live view cannot pause or jump back."""
        if self.current and getattr(self.capture, "scrambled", False):
            return _("{name} is encrypted and not descrambled: timeshift is off").format(
                name=self.current.name)
        return _("Timeshift is off (Preferences › Playback)")

    def _on_scrambled(self, cap, scrambled):
        """The tracks of the channel that plays stay scrambled (nothing
        descrambles them): no timeshift over a buffer without a picture."""
        if cap is not self.capture:
            return
        if scrambled:
            if self.player.paused and self.player.capture is cap:
                self.player.go_live()       # it could not be resumed any more
            self.set_status(self._timeshift_off_text())
        elif self.current:
            self.set_status(self.current.name)

    def _on_capture_error(self, cap, msg):
        """An internet channel that never delivered into the timeshift buffer
        (a format it cannot take) is played directly instead, once. A refused
        stream (403 after resolving the address) is not: the server refuses
        the direct path just the same (lindvb.sourcestate)."""
        c = self._tuned
        state = getattr(cap, "source_state", lambda: None)()
        # refused (403): the direct path is refused just the same; the next
        # instance or a clear message instead (lindvb.sourcestate)
        refused = state is not None and state[0] == sourcestate.REFUSED
        direct = cap is self.capture and c is not None and c.buffered and not cap.received and \
            not self._direct_fallback and self.stopped is None and not refused
        if debuglog.enabled():
            self._shadow_source_state(cap, c, direct)
        if direct:
            self._direct_fallback = True
            self._release_capture()
            self.quality.reset("iptv")
            self._update_quality_bar()
            self.player.play_uri(streamquality.play_url(c, self.settings), live=True)
            self.hbbtv.channel_changed(c, None)
            self.set_status(_("{name}: playing the stream directly, without timeshift ({reason})")
                            .format(name=c.name, reason=_short(msg)))
            return
        if cap is self.capture and state is not None and not cap.received:
            # an internet stream that failed before anything came (refused,
            # 403): its buffer stays empty, so the live view must not start on
            # it, nor its note cover the reason (debug log of 13.12.: "play
            # adapter 3000 ... from byte 0" after every refused stream)
            self._failed_capture = cap
        self._on_play_error(msg)

    def _shadow_source_state(self, cap, c, direct):
        """Shadow mode of the state model (lindvb.sourcestate): what it would
        do about the failed capture *cap* of channel *c*, next to what the
        code does (*direct*: play the stream directly), into the debug log."""
        state = getattr(cap, "source_state", lambda: None)()
        if state is None or c is None or cap is not self.capture or not state[2]:
            return                   # a tuner, or not the reader's error
        event, resolved, gave_up = state
        left = sum(1 for alt in self._failover_alternatives()
                   if _tuning_sig(alt) not in self._tried)
        situation = sourcestate.Situation(
            event, received=bool(cap.received), gave_up=gave_up, buffered=bool(c.buffered),
            resolved=resolved, instances_left=left, direct_tried=self._direct_fallback)
        today = sourcestate.DIRECT if direct else \
            sourcestate.NEXT_INSTANCE if left else sourcestate.MESSAGE
        line = sourcestate.shadow_line(c.name, situation, today)
        debuglog.write("State", line or f"{c.name}: {event} – the state model agrees ({today})")

    def _on_connection(self, cap, kind, msg):
        """The stream of an internet or Tvheadend channel broke and is opened again."""
        if cap is not self.capture:
            return
        if kind == "reconnecting":
            if self.quality.kind == "iptv":
                self.quality.stream_failed()
                self._update_quality_bar()
            self.set_status(msg)
        else:
            if self.quality.kind == "iptv":
                self.quality.stream_playing()
                self._update_quality_bar()
            self.set_status(msg)

    def _on_player_reconnecting(self, _p, seconds, reason):
        if self.quality.kind == "iptv":
            self.quality.stream_failed()
            self._update_quality_bar()
        self.set_status(_("Connection lost ({reason}) – connecting again in {s} s").format(
            reason=_short(reason), s=seconds))

    def _on_player_reconnected(self, _p):
        self.set_status(_("Connected again"))

    def _on_play_error(self, msg):
        if not self._try_failover(msg):
            self.set_status(msg)

    def _failover_alternatives(self):
        """The other instances of the DVB-I channel on air to fail over to
        (IT-10), tried or not; [] when failover does not apply."""
        c = self.current
        if c is None or not c.dvbi_id or not self.settings.get("dvbi_failover", True) or \
                self.stopped is not None:
            return []
        return self._instances_of(c)

    def _instances_of(self, c, scanned=None):
        """The other instances of DVB-I channel *c*, in priority order."""
        return dvbi.alternatives(c, self.app.db.channels if scanned is None else scanned,
                                 sat_direct=self.settings.get("dvbi_sat_direct", True),
                                 prefer_broadcast=self.settings.get("dvbi_prefer_broadcast", False))

    def _try_failover(self, reason):
        """IT-10: when the instance of a DVB-I channel in use fails, switch
        to the next one in priority order. Each instance is tried once per
        channel change, so a failing pair does not alternate."""
        c = self.current
        for alt in self._failover_alternatives():
            sig = _tuning_sig(alt)
            if sig in self._tried:
                continue
            self._tried.add(sig)
            self._tuned_before_iptv = bool(self._tuned and self._tuned.is_iptv)
            self._release_capture()
            self._tuned = alt
            try:
                self._start_stream(alt)
            except RuntimeError as e:
                reason = str(e)
                continue
            kind = _instance_kind(alt)
            if alt.is_iptv and self._tuned_before_iptv:
                kind = "another internet stream"
            self.set_status(_("{name}: {v1} – switched to {kind}").format(name=c.name, v1=_short(reason), kind=kind))
            self._update_teletext()
            return True
        return False

    def _channels_off_air(self):
        """ids of the DVB-I channels outside their availability right now (IT-4)."""
        return {id(c) for c in self.app.db.channels
                if c.dvbi_periods and not dvbi.available(c.dvbi_periods)}

    def _availability_tick(self):
        if any(c.dvbi_periods for c in self.app.db.channels):
            off = self._channels_off_air()
            if off != self._off_air:         # filter again only when something changed
                self._off_air = off
                self._refilter()
            c = self.current
            if c is not None and c.dvbi_periods and self.oos.get_visible() and \
                    dvbi.available(c.dvbi_periods):
                self.zap(c)                  # the channel went on air
        return True

    def _show_off_air(self, c):
        """IT-4: a pop-up channel outside its availability: banner, no tuning."""
        self.oos_label.set_text(_("{name} is not on air at the moment").format(name=c.name))
        self.oos_image.set_paintable(None)
        self.oos.set_visible(True)
        self.set_status(_("{name} is not on air at the moment").format(name=c.name))
        url = c.dvbi_oos_logo
        if not url:
            return
        folder = CACHE_DIR / "dvbi" / "banners"
        path = dvbi.logo_file(str(folder), url)

        def show():
            if self.current is c and Path(path).exists():
                self.oos_image.set_filename(path)
            return False

        if Path(path).exists():
            show()
            return

        def work():
            try:
                folder.mkdir(parents=True, exist_ok=True)
                data = dvbi.fetch(url).data
                with open(path, "wb") as f:
                    f.write(data)
            except (OSError, dvbi.DVBIError):
                return
            GLib.idle_add(show)

        import threading
        threading.Thread(target=work, daemon=True).start()

    def _start_live(self, cap):
        if cap is self.capture and cap is not self._failed_capture:
            # Tvheadend sends one service: let the demuxer take it, whatever its id
            sid = 0 if self._tuned.tvh_server or self._tuned.buffered else self._tuned.sid
            start = getattr(self, "_live_from", None)
            self.player.play_capture(cap, sid, offset=start[1] if start and start[0] is cap
                                     else 0)
            note = getattr(getattr(cap, "plan", None), "note", "")
            if note and self.current:
                self.set_status(f"{self.current.name}: {note}")
        return False

    @staticmethod
    def _live_start(cap):
        """(capture, byte) where the live view starts on *cap*: a capture that
        already ran for a recording (or another user) holds the buffer from
        the start of that recording, so live TV starts at its end, not at
        its beginning; a new capture from its first byte."""
        store = getattr(cap, "store", None)
        if store is None or not (set(cap.users) - {"live"}):
            return None
        try:
            _start, end = store.bounds()
        except (OSError, AttributeError, TypeError, ValueError):
            return None
        return (cap, end)

    def _release_capture(self):
        self.player.stop()
        if self.capture:
            if self._tuned is not None and hasattr(self.capture, "drop_service_view"):
                self.capture.drop_service_view(self._tuned.key)
            self.app.tuners.release(self.capture, "live")
            self.capture = None
        self._update_teletext()

    def _on_preempt(self, _tm):
        self.player.stop()
        self.capture = None
        self.hbbtv.stopped()
        self._update_teletext()
        self.set_status(_("Live TV stopped: tuner needed for a timer recording"))

    def zap_relative(self, step, favs=False):
        n = self.filtered.get_n_items()
        items = [self.filtered.get_item(i).data for i in range(n)]
        if favs:
            i = self.current_fav_list()
            items = self.app.favs.channels(i) if i is not None else []
        items = [c for c in items if c.selectable]      # DVB-I LCN flag
        if not items:
            return
        here = self.current or self.stopped
        try:
            i = next(i for i, c in enumerate(items) if here and c.key == here.key)
        except StopIteration:
            i = -1 if step > 0 else 0
        c = items[(i + step) % len(items)]
        self.zap(c)

    def zap_last(self):
        if self.previous:
            self.zap(self.previous)

    def zap_number(self, num):
        if self._list_fav is not None and self.tab != "recordings":
            # a favourites list is shown: its own numbers 1, 2, 3 ...
            chans = self.app.favs.channels(self._list_fav)
            if 0 < num <= len(chans) and chans[num - 1].selectable:
                self.zap(chans[num - 1])
            return
        # numbers count per source (antenna, cable, satellite): the same
        # number on the source of the channel on now comes first
        from ..channels import number_group
        here = number_group(self.current) if self.current else None
        hits = [c for c in self.app.db.channels if c.number == num and c.selectable]
        if hits:
            self.zap(next((c for c in hits if number_group(c) == here), hits[0]))

    def _osd_width(self):
        try:
            scale = max(50, min(300, int(self.settings.get("osd_scale", 100))))
        except (TypeError, ValueError):
            scale = 100
        return round(OSD_WIDTH * scale / 100)

    def apply_display_settings(self):
        """OSD size and subtitle font after the preferences changed."""
        apply_display(self.settings)
        self.osd.set_size_request(self._osd_width(), -1)
        self.player.apply_subtitle_font()

    def update_inhibit(self, playing=None):
        """Keep the screen saver and standby off while playing, if the
        preferences say so (lindvb.powerinhibit)."""
        if playing is None:
            pb = self.player.playbin
            playing = pb is not None and not self.player.paused and \
                pb.get_state(0)[1] == Gst.State.PLAYING
        self._inhibit.set(playing and bool(self.settings.get("inhibit_screensaver", True)))

    def stop_playback(self):
        """Switch the channel (or file) off completely; Play brings it back."""
        self._track_position()
        self._save_positions()
        if self.current is not None or self.playlist:
            self.app.plugins.emit("playback-stopped", self.current)
        if self.current:
            self.stopped = self.current
        self._release_capture()
        self.hbbtv.stopped()
        self.current = None
        self.set_title(APP_NAME)
        self._show_picture(False)            # no frozen last frame
        self.oos.set_visible(False)
        self._hide_osd()
        self.sublabel.set_visible(False)
        self._update_subtitle_button(False)
        self.signal_label.set_text("")
        self.quality.reset(None)
        self._update_quality_bar()
        self.set_status(_("Stopped"))
        self._update_transport()
        self._update_visualizer()

    def _show_picture(self, on):
        """Show the video picture, or hide it and show the faint logo instead."""
        self.picture.set_opacity(1 if on else 0)
        self.idle_logo.set_visible(not on)

    def shift_audio(self, step):
        """Move the sound against the picture; remembered per channel."""
        ms = 0 if step is None else self.player.audio_delay_ms + step
        ms = max(-10000, min(10000, ms))
        self.player.set_audio_delay(ms)
        if self.current:
            delays = self.settings.setdefault("audio_delays", {})
            if ms:
                delays[self.current.key] = ms
            else:
                delays.pop(self.current.key, None)
        if ms > 0:
            self.flash(_("Sound {ms} ms later").format(ms=ms))
        elif ms < 0:
            self.flash(_("Sound {v0} ms earlier").format(v0=-ms))
        else:
            self.flash(_("Audio delay off"))

    def rebuild_playback(self):
        if self.current:
            self.zap(self.current)

    # ------------------------------------------------------------------ files / urls / playlist
    def play_catchup(self, channel, event):
        """A programme from the provider's archive (lindvb.catchup), played
        like a file: from its start, with the seek bar."""
        from .. import catchup
        url = catchup.url(channel, event.start, event.end)
        if not url:
            self.set_status(_("{name} has no catch-up").format(name=channel.name))
            return
        self.stop_playback()
        self.stopped = None
        self._show_picture(True)
        self.player.audio_delay_ms = self.settings.get("audio_delays", {}).get(channel.key, 0)
        self.player.radio = bool(channel.radio)
        self.playlist, self.playlist_pos = [url], 0
        self.player.stream_quality = streamquality.choice_for(self.settings, channel.key)
        self.player.play_uri(url)
        self.set_title(f"{event.title} – {channel.name} – {APP_NAME}")
        self.set_status(_("Catch-up: {title} ({name}, {time})").format(
            title=event.title, name=channel.name,
            time=ui_strftime("%a %H:%M", time.localtime(event.start))))

    def play_files(self, paths):
        self.stop_playback()
        self.stopped = None
        self._show_picture(True)
        self.player.radio = False
        self.player.audio_delay_ms = 0
        self.playlist, self.playlist_pos = list(paths), -1
        self.playlist_step(1)

    def playlist_step(self, step):
        if not self.playlist:
            return
        if self.playlist_random:
            self.playlist_pos = random.randrange(len(self.playlist))
        else:
            self.playlist_pos += step
        if not 0 <= self.playlist_pos < len(self.playlist):
            if not self.playlist_repeat:
                self.player.stop()
                return
            self.playlist_pos %= len(self.playlist)
        item = self.playlist[self.playlist_pos]
        self.player.stream_quality = streamquality.profile(self.settings)
        self.player.play_uri(item)
        self.set_title(f"{Path(item).name} – {APP_NAME}")
        self._update_visualizer()
        self.set_status(_("Playing {item}").format(item=item))

    def _on_eos(self, _p):
        if 0 <= self.playlist_pos < len(self.playlist) and self.current is None:
            item = self.playlist[self.playlist_pos]
            p = self.positions.get(item)
            if p:
                self.positions.update(item, p["dur"], p["dur"])     # watched to the end
                self._positions_dirty = True
        if self.playlist:
            self.playlist_step(1)

    def on_open_file(self):
        dlg = Gtk.FileDialog(title=_("Open media files"))
        dlg.open_multiple(self, None, self._opened_files)

    def _opened_files(self, dlg, res):
        try:
            files = dlg.open_multiple_finish(res)
        except GLib.Error:
            return
        paths = [files.get_item(i).get_path() for i in range(files.get_n_items())]
        lists = [p for p in paths if p.lower().endswith((".m3u", ".m3u8", ".pls"))]
        self.play_files([p for p in paths if p not in lists] + _read_playlists(lists))

    def on_open_url(self):
        win = Gtk.Window(title=_("Open URL"), transient_for=self, modal=True, default_width=500)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12,
                      margin_bottom=12, margin_start=12, margin_end=12)
        entry = Gtk.Entry(placeholder_text=_("http://…, rtp://…, udp://…, rtsp://…"))
        def go(*_):
            url = entry.get_text().strip()
            if url:
                self.stop_playback()
                self.stopped = None
                self._show_picture(True)
                self.player.radio = False
                self.player.audio_delay_ms = 0
                self.playlist = [url]
                self.playlist_pos = 0
                self.player.stream_quality = streamquality.profile(self.settings)
                self.player.play_uri(url)
                self.set_title(f"{url} – {APP_NAME}")
            win.close()
        entry.connect("activate", go)
        b = Gtk.Button(label=_("Open"), css_classes=["suggested-action"], halign=Gtk.Align.END)
        b.connect("clicked", go)
        box.append(entry)
        box.append(b)
        win.set_child(box)
        win.present()

    def open_any(self, arg):
        if "://" in arg:
            self._show_picture(True)
            self.player.radio = False
            self.player.stream_quality = streamquality.profile(self.settings)
            self.player.play_uri(arg)
        else:
            self.play_files([arg])

    # ------------------------------------------------------------------ import / export
    def on_import(self):
        dlg = Gtk.FileDialog(title=_("Import channel list (LinDVB .json, dvbv5, VDR, lamedb, M3U, "
                                     "CSV, DVBViewer .ini)"))
        dlg.open_multiple(self, None, self._import_done)

    def _import_done(self, dlg, res):
        try:
            files = dlg.open_multiple_finish(res)
        except GLib.Error:
            return
        self.import_files([files.get_item(i).get_path() for i in range(files.get_n_items())])

    def import_files(self, paths, parent=None):
        """Merge the channel lists in *paths* into the channel list; returns
        the status text."""
        total_a = total_u = 0
        fav_lists = []
        iptv_lists = False
        for path in paths:
            try:
                # a plugin's importer (PluginAPI.add_importer) for its own format
                loader = self.app.plugins.importer_for(path)
                try:
                    chans = loader(path) if loader else import_file(path)
                except (OSError, ValueError):
                    raise
                except Exception as e:      # noqa: BLE001 - a broken plugin must not stop the import
                    raise ValueError(f"{type(e).__name__}: {e}") from e
                own = False
                # LinDVB's own channel file also brings its favourites lists
                if str(path).lower().endswith(".json"):
                    text = Path(path).read_text(encoding="utf-8", errors="replace")
                    if is_lindvb_json(text):
                        own = True
                        fav_lists += parse_lindvb_json(text)[1]
                if not own and not loader and iptvsources.is_iptv_list(chans):
                    # an M3U playlist (or another list of internet streams) is
                    # remembered like one imported in Preferences ▸ Internet, so
                    # it shows in "Your lists" and can be updated and removed
                    sources, a, u, _gone = iptvsources.apply_list(
                        self.app.db, list(self.app.settings.get("iptv_sources") or []),
                        "file", os.path.abspath(path), chans)
                    self.app.settings["iptv_sources"] = sources
                    iptv_lists = True
                else:
                    a, u = self.app.db.merge(chans)
            except (OSError, ValueError) as e:
                message(parent or self, _("Could not import {name}").format(name=Path(path).name),
                        str(e))
                continue
            total_a += a
            total_u += u
        self.app.db.save()
        if iptv_lists:
            try:
                self.app.settings.save()
            except OSError:
                pass
            from .iptv import fetch_logos
            fetch_logos(self.app)
        if fav_lists and self.app.favs.merge_lists(fav_lists):
            self.app.favourites_changed()
        self.reload_channels()
        text = _("Imported {total_a} new and {total_u} updated channels").format(
            total_a=total_a, total_u=total_u)
        self.set_status(text)
        return text

    def on_export(self):
        """The export window: which channels, which format, how many fit."""
        from .export import ExportWindow
        shown = None
        if self.tab != "recordings":
            shown = [self.filtered.get_item(i).data for i in range(self.filtered.get_n_items())]
        ExportWindow(self.app, self, shown).present()

    def on_export_epg(self):
        dlg = Gtk.FileDialog(title=_("Export the programme guide (XMLTV)"),
                             initial_name="lindvb-guide.xml")
        dlg.save(self, None, self._export_epg_done)

    def _export_epg_done(self, dlg, res):
        try:
            path = dlg.save_finish(res).get_path()
        except GLib.Error:
            return
        from ..epg import write_xmltv
        data = write_xmltv(self.app.epg, self.app.db.channels)
        try:
            Path(path).write_bytes(data)
            self.set_status(_("Exported to {path}").format(path=path))
        except OSError as e:
            self.set_status(_("Cannot write {path}: {error}").format(path=path, error=e.strerror))

    # ------------------------------------------------------------------ recording
    def _is_recording(self):
        return bool(self.current and self.app.timers.is_recording(self.current))

    def on_record(self):
        if not self.current:
            self.set_status(_("Nothing to record"))
            self.rec_btn.set_active(False)
            return
        keys = self.app.timers.recordings_of(self.current)
        if keys:
            # running (by hand or by a timer): stop it, after asking
            self.rec_btn.set_active(True)
            self._confirm_stop_recordings(keys)
            return
        title = ""
        now, _unused = self.app.epg.now_next(self.current.epg_key)
        if now:
            title = now.title
        self.app.timers.record_now(self.current, self.capture, title)
        self._update_transport()

    def _recording_line(self, rec, timer):
        """“ZIB · since 09:00 (4 min) · timer until 09:30” for one recording."""
        started = getattr(rec, "started", time.time())
        mins = max(0, int(time.time() - started) // 60)
        parts = []
        title = getattr(rec, "title", "")
        ch = getattr(rec, "channel", None)
        if title and title != getattr(ch, "name", None):
            parts.append(title)
        parts.append(_("since {time} ({n} min)").format(
            time=time.strftime("%H:%M", time.localtime(started)), n=mins))
        if timer is not None:
            parts.append(_("timer until {time}").format(
                time=time.strftime("%H:%M", time.localtime(timer.rec_end))))
        return " · ".join(parts)

    def _update_rec_status(self):
        """“● REC 3sat HD”, or “● REC 3sat HD +2” with more recordings running."""
        items = self.app.timers.running()
        self.rec_status.set_visible(bool(items))
        if not items:
            if self.rec_popover.get_visible():
                self.rec_popover.popdown()
            return
        names = [getattr(getattr(r, "channel", None), "name", "") or "?" for _k, r, _t in items]
        if len(items) == 1:
            self.rec_label.set_text(_("● REC {name}").format(name=names[0]))
        else:
            self.rec_label.set_text(_("● REC {name} +{n}").format(name=names[0],
                                                                  n=len(items) - 1))
        self.rec_status.set_tooltip_text("\n".join(
            f"{n} · {self._recording_line(r, t)}" for n, (_k, r, t) in zip(names, items)))
        if self.rec_popover.get_visible():
            self._fill_rec_list(items)

    def _show_rec_list(self):
        self._fill_rec_list(self.app.timers.running())
        self.rec_popover.popup()

    def _fill_rec_list(self, items):
        """One row per running recording: channel, programme, switch to, stop."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for key, rec, timer in items:
            ch = getattr(rec, "channel", None)
            row = Gtk.Box(spacing=8, css_classes=["lv-rec-row"])
            row.append(Gtk.Label(label="●", css_classes=["rec"], valign=Gtk.Align.CENTER))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            text.append(Gtk.Label(label=getattr(ch, "name", "") or "?", xalign=0,
                                  css_classes=["heading"], ellipsize=Pango.EllipsizeMode.END,
                                  max_width_chars=28))
            text.append(Gtk.Label(label=self._recording_line(rec, timer), xalign=0,
                                  css_classes=["dim-label", "caption"],
                                  ellipsize=Pango.EllipsizeMode.END, max_width_chars=40))
            row.append(text)
            go = Gtk.Button(icon_name="media-playback-start-symbolic", css_classes=["flat"],
                            valign=Gtk.Align.CENTER, tooltip_text=_("Switch to this channel"),
                            sensitive=ch is not None)
            go.connect("clicked", lambda _b, c=ch: (self.rec_popover.popdown(),
                                                     self.zap(c) if c is not None else None))
            stop = Gtk.Button(icon_name="media-playback-stop-symbolic", css_classes=["flat"],
                              valign=Gtk.Align.CENTER, tooltip_text=_("Stop this recording"))
            stop.connect("clicked", lambda _b, k=key: self._confirm_stop_key(k))
            row.append(go)
            row.append(stop)
            box.append(row)
        self.rec_popover.set_child(box)

    def _confirm_stop_key(self, key):
        self.rec_popover.popdown()
        if key in self.app.timers.active:
            self._confirm_stop_recordings([key])

    def _confirm_stop_recordings(self, keys, parent=None):
        """Ask before stopping the recording(s) of the channel on screen (or
        of the programme chosen in the guide, *parent*)."""
        tm = self.app.timers
        items = [i for i in tm.running() if i[0] in keys]
        if not items:
            return
        _key, rec, timer = items[0]
        name = getattr(getattr(rec, "channel", None), "name", "") or \
            getattr(self.current, "name", "") or "?"
        detail = "\n".join(self._recording_line(r, t) for _k, r, t in items)
        if any(t is not None for _k, _r, t in items):
            detail += "\n\n" + _("The timer is stopped early; the file recorded so far is kept.")
        dlg = Gtk.AlertDialog(message=_("Stop recording “{name}”?").format(name=name),
                              detail=detail, buttons=[_("Cancel"), _("Stop Recording")],
                              cancel_button=0, default_button=0)

        def done(d, res):
            try:
                stop = d.choose_finish(res) == 1
            except GLib.Error:
                stop = False
            if stop:
                for k in keys:
                    tm.stop_recording(k)
            self._update_transport()

        dlg.choose(parent or self, None, done)

    def on_record_options(self):
        """Choose format and tracks for one manual recording, then start it."""
        if not self.current:
            self.set_status(_("Nothing to record"))
            return
        if self._is_recording():
            self.set_status(_("This channel is already being recorded"))
            return
        channel = self.current

        def start(options):
            if self.current is not channel or self._is_recording():
                return
            now, _unused = self.app.epg.now_next(channel.epg_key)
            self.app.timers.record_now(channel, self.capture, now.title if now else "",
                                       options=options)
            self._update_transport()

        from .timers import RecordOptionsWindow
        RecordOptionsWindow(self.app, self, channel, start).present()

    def on_keep_timeshift(self):
        """Save the whole timeshift buffer, then continue recording live."""
        if self.current and self.capture and not getattr(self.capture, "timeshift", True):
            self.set_status(self._timeshift_off_text())
            return
        if self.current and self.capture:
            start, _end = self.capture.store.bounds()
            self.app.timers.record_now(self.current, self.capture, _("Timeshift"), start_offset=start)

    # ------------------------------------------------------------------ teletext
    def _update_teletext(self):
        """Enable the teletext button/action only when the live channel has teletext."""
        if not hasattr(self, "player"):
            return
        has, decoder = self._classic_teletext()
        hbb = getattr(self, "hbbtv", None)
        if hbb is not None and hbb.has_teletext_app:
            # HbbTV's digital teletext takes the TXT key (TS 102 796 7.2.3.2)
            self.lookup_action("teletext").set_enabled(True)
            tip = _("Teletext of the channel's interactive service (Ctrl+Shift+T)")
            if has and decoder:
                tip += "\n" + _("Press and hold to choose the classic teletext")
            self.ttx_btn.set_tooltip_text(tip)
            return
        self.lookup_action("teletext").set_enabled(has and decoder)
        self.ttx_btn.set_tooltip_text(
            _("Teletext (Ctrl+Shift+T)") if has and decoder else
            _("Teletext: decoder missing (gst-plugins-bad with libzvbi)") if has else
            _("Teletext: not available on this channel"))

    def _classic_teletext(self):
        """(the live channel broadcasts teletext, its decoder is there)"""
        c = self.current
        has = bool(self.capture and c and (c.teletext_pid or self.player.has_teletext()))
        return has, Gst.ElementFactory.find("teletextdec") is not None

    def _teletext_choice(self, gesture, _x, _y):
        """The teletext button is held down: a menu with the HbbTV and the
        classic teletext, where the channel has both. Otherwise the gesture is
        let go, and the button works as for a short click."""
        if not (self.hbbtv.has_teletext_app and all(self._classic_teletext())):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)       # no click on release
        m = Gio.Menu()
        m.append(_("Teletext") + " (HbbTV)", "win.teletext-hbbtv")
        m.append(_("Classic teletext"), "win.teletext-classic")
        if self._ttx_menu is not None:
            self._ttx_menu.unparent()
        self._ttx_menu = Gtk.PopoverMenu.new_from_model(m)
        self._ttx_menu.set_parent(self.ttx_btn)
        self._ttx_menu.popup()

    def on_teletext(self):
        if self.hbbtv.teletext_button():
            return
        self._show_classic_teletext()

    def on_teletext_hbbtv(self):
        self.hbbtv.open_teletext_app()

    def on_teletext_classic(self):
        self.hbbtv.close_teletext_app()         # not both over each other
        self._show_classic_teletext()

    def _show_classic_teletext(self):
        if not self.capture:
            self.set_status(_("Teletext needs a DVB channel"))
            return
        self.app.show_teletext(self.capture, self.current)

    # ------------------------------------------------------------------ audio / video
    def player_pause(self):
        if not self.player.playbin and self.stopped:
            self.zap(self.stopped)          # Play after Stop: switch the channel back on
            return
        if not self.player.can_timeshift():
            self.set_status(self._timeshift_off_text())
            return
        self.player.toggle_pause()

    def _set_volume(self, v):
        self.player.volume = v
        self.settings["volume"] = v
        self._update_volume_icon()

    def _set_mute(self, m):
        self.player.mute = m
        self._update_volume_icon()

    def _update_volume_icon(self):
        v = self.vol.get_value()
        level = "muted" if self.mute_btn.get_active() or v <= 0 else \
            "low" if v < 0.4 else "medium" if v < 0.8 else "high"
        self.mute_btn.set_icon_name(f"audio-volume-{level}-symbolic")

    def toggle_mute(self):
        self.mute_btn.set_active(not self.mute_btn.get_active())

    def change_volume(self, d):
        self.vol.set_value(self.vol.get_value() + d)
        self.flash(_("Volume {v0}%").format(v0=int(self.vol.get_value() * 100)))

    def _on_subtitle_text(self, _player, text):
        self.sublabel.set_text(text)
        self.sublabel.set_visible(bool(text))

    def _on_caption_text(self, player, text):
        """Closed captions are shown like every other subtitle: centred in
        the subtitle label, without the spaces that place CEA-608 rows."""
        rows = [row.strip() for row in text.split("\n")] if text else []
        self._on_subtitle_text(player, "\n".join(row for row in rows if row))

    def _rebuild_track_menus(self):
        self.audio_menu.remove_all()
        tracks, cur = self.player.audio_tracks()
        for i, t in enumerate(tracks):
            self.audio_menu.append(t, f"win.audio-track({i})")
        self.lookup_action("audio-track").set_state(GLib.Variant.new_int32(cur))
        self.sub_menu.remove_all()
        subs, cur = self.player.subtitle_tracks()
        self.sub_menu.append(_("Off"), "win.subtitle(-1)")
        for i, t in enumerate(subs):
            self.sub_menu.append(t, f"win.subtitle({i})")
        # -2 matches no entry: without subtitle tracks "Off" carries no dot
        self.lookup_action("subtitle").set_state(
            GLib.Variant.new_int32(max(cur, -1) if subs else -2))
        # HLS renditions the timeshift buffer cannot hold (WebVTT subtitles)
        # or does not hold: picking one plays the channel directly
        extra_subs, extra_audio = self._missing_renditions()
        for menu, kind, names in ((self.sub_menu, "SUBTITLES", extra_subs),
                                  (self.audio_menu, "AUDIO", extra_audio)):
            if not names:
                continue
            sec = Gio.Menu()
            for name in names:
                label = _("{name} (without timeshift)").format(name=name) \
                    if self.capture is not None else name
                item = Gio.MenuItem.new(label, None)
                item.set_action_and_target_value("win.rendition",
                                                 GLib.Variant.new_string(f"{kind}\t{name}"))
                sec.append_item(item)
            menu.append_section(None, sec)
        self._rebuild_quality_menu()
        broadcast = self._add_broadcast_subtitles()
        self._update_subtitle_button(bool(subs or extra_subs or broadcast))
        self._update_osd_tags()

    def _stream_variants(self):
        """The variants the channel that plays offers (HLS/DASH pictures, or
        the sound of a radio station's streams), [] when it has none to
        choose from."""
        c = self.current
        if self._radio_streams_used(c):
            from .. import radiodns
            return streamquality.radio_streams(radiodns.station_streams(c.spi_id))
        url = c.url if c is not None and c.url else self.player.uri
        return self.player.variants.get(url) or [] if url else []

    @staticmethod
    def _radio_streams_used(c):
        """A radio station whose streams RadioDNS lists (not HLS/DASH, which
        offer their bitrates inside the stream)."""
        from ..ipstream import stream_kind
        return bool(c is not None and c.radio and c.spi_id and c.url and
                    stream_kind(c.url) != "adaptive")

    def _rebuild_quality_menu(self):
        """Stream Quality: the profile of the preferences, automatic, and the
        variants the channel offers (best first)."""
        menu = self.stream_quality_menu
        menu.remove_all()
        found = self._stream_variants()
        c = self.current
        if c is None or len(streamquality.menu_entries(found)) < 2:
            # nothing to choose: an entry without an action is greyed out
            menu.append(_("Not offered by this channel"), "win.stream-quality-none")
            self.lookup_action("stream-quality").set_state(GLib.Variant.new_string("-"))
            return
        top = Gio.Menu()
        if c.radio:
            prof = streamquality.radio_profile_label(streamquality.radio_profile(self.settings))
        else:
            prof = streamquality.profile_label(streamquality.profile(self.settings))
        top.append(_("Preferences: {profile}").format(profile=prof), "win.stream-quality('')")
        top.append(_("Automatic (the station's own stream)") if self._radio_streams_used(c)
                   else _("Automatic (follows the connection)"), "win.stream-quality('auto')")
        menu.append_section(None, top)
        sec = Gio.Menu()
        for choice, v in streamquality.menu_entries(found):
            sec.append(streamquality.label(v), f"win.stream-quality('{choice}')")
        menu.append_section(None, sec)
        own = (self.settings.get(streamquality.CHANNEL_SETTING) or {}).get(c.key, "")
        if own not in ("", "auto") and own not in {ch for ch, _v in streamquality.menu_entries(found)}:
            own = ""            # a variant the channel no longer offers
        self.lookup_action("stream-quality").set_state(GLib.Variant.new_string(own))

    def set_stream_quality(self, choice):
        """Remember *choice* for the channel that plays ("" = the profile of
        the preferences) and open it again with that quality."""
        c = self.current
        if c is None or not (choice == "" or streamquality.valid(choice)):
            return
        own = self.settings.setdefault(streamquality.CHANNEL_SETTING, {})
        if own.get(c.key, "") == choice:
            return
        if choice:
            own[c.key] = choice
        else:
            own.pop(c.key, None)
        self.settings.save()
        found = self._stream_variants()
        now = streamquality.choice_for(self.settings, c.key, radio=bool(c.radio))
        v = streamquality.pick(found, now) if now != "auto" else None
        what = _("Sound quality: {q}") if c.radio else _("Picture quality: {q}")
        self.flash(what.format(q=streamquality.label(v) if v is not None else _("automatic")))
        debuglog.write("Channel", f"{c.name}: stream quality {choice or 'from the preferences'}")
        self.zap(c)

    def _update_subtitle_button(self, offered):
        """The subtitle button is greyed out while what plays has none."""
        b = getattr(self, "sub_btn", None)
        if b is not None:
            b.set_sensitive(offered)
            b.set_tooltip_text(_("Subtitles") if offered else _("No subtitles"))

    def _add_broadcast_subtitles(self):
        """The subtitle menu entry for the broadcast instance, when there is
        one. True when it was added."""
        alt = self._broadcast_subtitle_instance()
        if alt is not None:
            sec = Gio.Menu()
            sec.append(_broadcast_subtitles_label(alt), "win.broadcast-subtitles")
            self.sub_menu.append_section(None, sec)
        return alt is not None

    def _broadcast_subtitle_instance(self):
        """While the internet instance of a DVB-I channel plays: its
        satellite, cable or antenna instance with subtitles that a tuner can
        receive (lindvb.channelcontext), or None. Worked out once per instance."""
        c, tuned = self.current, self._tuned
        if c is None or tuned is None or not c.dvbi_id or not tuned.is_iptv or \
                self.stopped is not None:
            return None
        key = (c.key, _tuning_sig(tuned))
        if self._broadcast_subs[0] != key:
            try:
                ctx = channelcontext.ChannelContext(tuned, self.capture, self.settings,
                                                    self.app.db.channels,
                                                    self.app.tuners.profiles())
                alt = ctx.broadcast_subtitles()
            except (OSError, RuntimeError, AttributeError, TypeError, ValueError):
                alt = None
            self._broadcast_subs = (key, alt)
        return self._broadcast_subs[1]

    def _play_broadcast_subtitles(self):
        """Switch the DVB-I channel on air to its broadcast instance for the
        subtitles (concept, decided on 23.11.2026), and switch them on there."""
        c, alt = self.current, self._broadcast_subtitle_instance()
        if c is None or alt is None:
            return
        debuglog.write("Channel", f"{c.name}: subtitles via the broadcast instance "
                                  + debuglog.describe_channel(alt))
        prev = self._tuned
        self._tried.add(_tuning_sig(alt))
        self._release_capture()
        self._tuned = alt
        try:
            self._start_stream(alt)
        except RuntimeError as e:
            # no tuner free, say: the internet stream plays on
            self._tuned = prev
            try:
                self._start_stream(prev)
            except RuntimeError as again:
                debuglog.write("Channel", f"{c.name}: back to the internet stream failed: {again}")
            self.set_status(f"{c.name}: {_short(str(e))}")
            self._update_teletext()
            return
        self._subs_wanted = c.key
        self.set_status(f"{c.name}: {_broadcast_subtitles_label(alt)}")
        self._update_teletext()

    def _wanted_subtitles_on(self):
        """The broadcast instance was picked for its subtitles: the first
        subtitle track goes on as soon as there is one."""
        c = self.current
        if self._subs_wanted is None or c is None or self._subs_wanted != c.key:
            self._subs_wanted = None
            return
        subs, cur = self.player.subtitle_tracks()
        if not subs:
            return
        self._subs_wanted = None
        if cur < 0:
            GLib.idle_add(self._show_first_subtitles, c.key)

    def _show_first_subtitles(self, key):
        if self.current is not None and self.current.key == key:
            self.player.select_subtitle(0)
            self._rebuild_track_menus()
        return False

    def _missing_renditions(self):
        """([subtitle names], [audio names]) of the HLS renditions of the
        channel that what plays does not carry: the timeshift buffer (no
        WebVTT, unless the capture writes their cues into it), or playbin
        (no renditions at all)."""
        c = self._tuned
        # a file or recording plays: the channel's renditions are not its own
        # (picking one jumped to live TV)
        if self.current is None:
            return [], []
        if c is None or not c.url or not (
                (self.capture is not None and c.buffered) or
                (self.capture is None and self.player.uri and not self.player._pb3)):
            return [], []
        media = self.player.renditions.get(c.url, [])
        held = set(self.player.buffer_subtitles())        # in the buffer after all (stage H)
        subs = [m["name"] for m in media if m.get("type") == "SUBTITLES" and m.get("name")
                and m["name"] not in held]
        titles = {t.title for t in self.player.audio_track_info()[0]}
        audio = [m["name"] for m in media if m.get("type") == "AUDIO" and m.get("uri")
                 and m.get("name") and m["name"] not in titles]
        # a playlist with the variant twice (two CDNs, 3sat) lists every
        # rendition once per copy: each name once, in playlist order
        return list(dict.fromkeys(subs)), list(dict.fromkeys(audio))

    def _probe_renditions(self, c):
        """Buffered HLS channel: read its master playlist for the renditions
        (names of the audio renditions, subtitles the buffer cannot hold,
        caption names). A DASH channel (DVB-I): its audio adaptation sets,
        with their labels and roles (audio description, clear speech)."""
        from ..ipstream import stream_kind
        url = c.url
        if not url or stream_kind(url) != "adaptive" or (
                url in self.player.renditions and url in self.player.variants):
            return

        def work():
            from ..ipstream import fetch_manifest
            from ..streaminfo import parse_dash_audio, parse_hls
            try:
                text, _final, _z = fetch_manifest(url)
                if text.lstrip().startswith("#EXTM3U"):
                    media = parse_hls(text).get("media", [])
                else:
                    media = parse_dash_audio(text)
                found = streamquality.variants(text)
            except (OSError, ValueError):
                return
            GLib.idle_add(done, media, found)

        def done(media, found):
            from ..streaminfo import dash_audio_log_lines
            for line in dash_audio_log_lines(media):
                debuglog.write("Stream", f"{c.name}: {line}")
            self.player.renditions[url] = media
            self.player.variants[url] = found
            self._rebuild_track_menus()
            return False
        threading.Thread(target=work, daemon=True).start()

    def _play_rendition(self, kind, name):
        """Play the channel in the timeshift buffer directly, with this HLS
        audio or subtitle rendition (the buffer cannot carry it)."""
        c = self._tuned
        if c is None or not c.url:
            return
        debuglog.write("Channel", f"{c.name}: {kind.lower()} '{name}' without timeshift")
        buffered = self.capture is not None
        self._direct_fallback = True
        self._release_capture()
        self.quality.reset("iptv")
        self._update_quality_bar()
        self.player.play_rendition(c.url, kind, name)
        self.hbbtv.channel_changed(c, None)
        if buffered:
            self.set_status(_("{name}: playing the stream directly, without timeshift ({reason})")
                            .format(name=c.name, reason=name))

    def _update_osd_tags(self):
        """The OSD's technical row: source, resolution, picture format (and
        HDR) on the left; sound formats (current first), languages, audio
        description and subtitles on the right."""
        for box in (self.osd_video, self.osd_tags):
            for w in list(_children(box)):
                box.remove(w)
        c = self.current
        if not c:
            self.osd_tech.set_visible(False)
            return
        satip_cap = bool(self.capture is not None and satip.is_satip(getattr(self.capture, "tuner", None)))
        src = source_label(c, satip=satip_cap)
        if src:
            tip = system_label(c) if src == "SAT>IP" else None
            tag = Gtk.Box(spacing=4, css_classes=["lv-osd-src"], tooltip_text=tip)
            tag.append(Gtk.Image(icon_name=chansort.SATIP_ICON if satip_cap
                                 else chansort.source_icon(c), pixel_size=14))
            tag.append(Gtk.Label(label=src))
            self.osd_video.append(tag)
        sized = False
        if self.player.playbin and not c.radio:
            info = self.player.video_info()
            w, h = info.get("width"), info.get("height")
            vc = video_class(w, h, info.get("interlace-mode"))
            if vc:
                res = Gtk.Box(spacing=4, css_classes=["lv-osd-res"], valign=Gtk.Align.CENTER,
                              tooltip_text=f"{w}×{h}")
                res.append(Gtk.Label(label=vc[0], css_classes=["lv-osd-res-class"]))
                res.append(Gtk.Label(label=vc[1], css_classes=["lv-osd-res-lines"]))
                self.osd_video.append(res)
                sized = True
            ar = aspect_label(w, h, info.get("par"))
            if ar:
                self.osd_video.append(Gtk.Label(label=ar, css_classes=["lv-osd-tag", "lv-osd-ar"]))
            if is_hdr(info.get("colorimetry")):
                self.osd_video.append(Gtk.Label(label="HDR", css_classes=["lv-osd-hdr"]))
            now = self.app.epg.now_next(c.epg_key)[0]
            if now is not None and now.bw:
                self.osd_video.append(Gtk.Image(icon_name="lindvb-black-white-symbolic", pixel_size=18,
                                                css_classes=["lv-osd-icon"],
                                                tooltip_text=_("Black and white")))
        if self.player.playbin:
            tracks, cur = self.player.audio_track_info()
            badges, langs = audio_badges(tracks, cur)
            for icon, layout, codec, current in badges:
                b = Gtk.Box(spacing=3, css_classes=["lv-osd-audio"], valign=Gtk.Align.CENTER,
                            tooltip_text=", ".join(p for p in (layout, codec) if p))
                b.add_css_class("lv-current" if current else "lv-off")
                if icon:
                    b.append(Gtk.Image(icon_name=icon, pixel_size=18))
                if layout and layout not in ("Mono", "Stereo"):
                    b.append(Gtk.Label(label=layout, css_classes=["lv-osd-layout"]))
                if codec:
                    b.append(Gtk.Label(label=codec, css_classes=["lv-osd-codec"]))
                self.osd_tags.append(b)
            now = self.app.epg.now_next(c.epg_key)[0]
            sound = features.on_air(now, tracks)
            langs = osd_languages(langs, features.ORIGINAL in sound)
            if langs:
                _layouts, names = audio_summary(tracks, cur)
                self.osd_tags.append(Gtk.Label(label=" · ".join(langs), css_classes=["lv-osd-tag"],
                                               tooltip_text=" / ".join(names) or None))
            style = styles.app_style(self.settings, self.app.db.channels)
            for f in (features.ORIGINAL, features.CLEAR_SPEECH):
                if f in sound:
                    self.osd_tags.append(_osd_mark(style, f))
            # audio description and subtitles as the guide names them for the
            # programme on now, where it does: a channel keeps their streams
            # on air all day
            offered = features.offered(
                now, any(is_audio_description(t) for t in tracks), self.player.has_subtitles(),
                now is None or features.writes_subtitles(self.app.epg.for_key(c.epg_key)))
            if features.DESCRIPTION in offered:
                self.osd_tags.append(_osd_mark(style, features.DESCRIPTION))
            # closed captions (CEA-608/708 in the video) have the CC symbol,
            # the other subtitles (DVB, teletext, text streams) the ear; one
            # CC for both where the style writes subtitles as CC
            signs = styles.subtitle_signs(style, features.SUBTITLES in offered,
                                          self.player.has_closed_captions())
            if "subtitles" in signs:
                self.osd_tags.append(_osd_mark(style, features.SUBTITLES))
            if "captions" in signs:
                self.osd_tags.append(Gtk.Image(icon_name="lindvb-closed-captions-symbolic",
                                               pixel_size=18, css_classes=["lv-osd-icon"],
                                               tooltip_text=_("Closed captions")))
        # the age rating of the programme on now, as its broadcaster's country writes it
        now = self.app.epg.now_next(c.epg_key)[0]
        if now is not None:
            from ..hbbtv import country_for
            rating, colour = ratings.event_rating(now, country_for(self.settings, c))
            if rating:
                self.osd_tags.append(rating_label(rating, colour, ["lv-osd-tag"]))
            # a warning about the content (UK guidance), "G" as on Freeview
            if getattr(now, "advisory", ""):
                self.osd_tags.append(Gtk.Label(label="G", css_classes=["lv-osd-tag"],
                                               tooltip_text=now.advisory))
        self.osd_tech.set_visible(bool(list(_children(self.osd_video)) or list(_children(self.osd_tags))))
        # the picture size is known once the first frame is decoded: look again
        if self.osd.get_visible() and not getattr(self, "_osd_tech_retry", None) and \
                self.player.playbin and not c.radio and not sized:
            def again():
                self._osd_tech_retry = None
                if self.osd.get_visible():
                    self._update_osd_tags()
                return False
            self._osd_tech_retry = GLib.timeout_add(1500, again)

    def on_screenshot(self):
        d = Path(self.settings["screenshot_dir"]).expanduser()
        d.mkdir(parents=True, exist_ok=True)
        name = (self.current.name if self.current else "video").replace("/", "_")
        path = d / f"{name}_{time.strftime('%Y%m%d_%H%M%S')}.png"
        self.set_status(_("Screenshot saved: {path}").format(path=path) if self.player.screenshot(str(path))
                        else _("Screenshot failed"))

    def on_picture_settings(self):
        win = Gtk.Window(title=_("Picture Settings"), transient_for=self, default_width=380)
        grid = Gtk.Grid(row_spacing=6, column_spacing=12, margin_top=12, margin_bottom=12,
                        margin_start=12, margin_end=12)
        specs = [("brightness", -1, 1, 0.0), ("contrast", 0, 2, 1.0),
                 ("saturation", 0, 2, 1.0), ("hue", -1, 1, 0.0)]
        scales = {}
        for r, (k, lo, hi, default) in enumerate(specs):
            s = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, 0.02)
            s.set_value(self.player.balance[k])
            s.set_hexpand(True)
            s.connect("value-changed", lambda s, k=k: self.player.set_balance(**{k: s.get_value()}))
            grid.attach(Gtk.Label(label=k.capitalize(), xalign=0), 0, r, 1, 1)
            grid.attach(s, 1, r, 1, 1)
            scales[k] = (s, default)
        reset = Gtk.Button(label=_("Restore Defaults"))
        reset.connect("clicked", lambda _b: [s.set_value(d) for s, d in scales.values()])
        grid.attach(reset, 1, len(specs), 1, 1)
        win.set_child(grid)
        win.present()

    def on_equalizer(self):
        win = Gtk.Window(title=_("Equalizer"), transient_for=self, default_height=300)
        box = Gtk.Box(spacing=6, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        for i, name in enumerate(EQ_BANDS):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            s = Gtk.Scale.new_with_range(Gtk.Orientation.VERTICAL, -24, 12, 1)
            s.set_inverted(True)
            s.set_vexpand(True)
            s.set_value(self.player.eq_gains[i])
            s.connect("value-changed", lambda s, i=i: self.player.set_eq(i, s.get_value()))
            col.append(s)
            col.append(Gtk.Label(label=name, css_classes=["caption"]))
            box.append(col)
        win.set_child(box)
        win.present()

    def window_size(self, pct):
        size = self.player.video_size() or (720, 576)
        side = self.sidebar.get_width() if self.sidebar.get_visible() else 0
        self.unfullscreen()
        self.set_default_size(int(size[0] * pct / 100) + side, int(size[1] * pct / 100) + 120)

    def request_fullscreen_toggle(self):
        """Full screen on or off once the current click or key press is
        handled: it moves the controls (with the button pressed) to another
        parent, which crashed inside the event (segmentation fault in
        _dock_controls, hang.log of 13.12.)."""
        def run():
            self.toggle_fullscreen()
            return False
        GLib.idle_add(run)

    def toggle_fullscreen(self):
        if self._fs_layout:
            self.unfullscreen()
        else:
            self.fullscreen()
        self._apply_fullscreen_layout(not self._fs_layout)

    def _on_fullscreened(self, *_):
        # follow full screen changes made by the window manager as well
        if self.is_fullscreen() != self._fs_layout:
            self._apply_fullscreen_layout(self.is_fullscreen())

    def _apply_fullscreen_layout(self, on):
        self._fs_layout = on
        self.sidebar.set_visible(not on and self.list_btn.get_active())
        self.statusbar.set_visible(not on)
        self._dock_controls(floating=on)

    def _dock_controls(self, floating):
        """Controls sit under the picture in a window and float over it in full screen."""
        rev = self.controls_revealer
        if floating == (rev.get_parent() is self.overlay):
            return
        rev.get_parent().remove(rev) if floating else self.overlay.remove_overlay(rev)
        if floating:
            rev.set_valign(Gtk.Align.END)
            rev.add_css_class("lv-floating")
            self.overlay.add_overlay(rev)
            self.osd.set_margin_bottom(110)
            self.sublabel.set_margin_bottom(120)
            self._schedule_hide()
        else:
            rev.remove_css_class("lv-floating")
            self.main_box.insert_child_after(rev, self.paned)
            self.osd.set_margin_bottom(24)
            self.sublabel.set_margin_bottom(36)
            self._show_controls()
        self.fs_btn.set_icon_name("view-restore-symbolic" if floating else "view-fullscreen-symbolic")
        self.fs_btn.set_tooltip_text(_("Leave full screen (F)") if floating else _("Full screen (F)"))

    def _on_pointer_motion(self, _ctl, x, y):
        if getattr(self, "_last_xy", None) == (int(x), int(y)):
            return
        self._last_xy = (int(x), int(y))
        if self.controls_revealer.get_parent() is self.overlay:
            self._show_controls()
            self._schedule_hide()

    def _show_controls(self):
        self.controls_revealer.set_reveal_child(True)
        self.set_cursor(None)

    def _schedule_hide(self):
        if self._hide_source:
            GLib.source_remove(self._hide_source)
        self._hide_source = GLib.timeout_add(2500, self._auto_hide)

    def _auto_hide(self):
        self._hide_source = None
        floating = self.controls_revealer.get_parent() is self.overlay
        hovered = self.controls.get_state_flags() & Gtk.StateFlags.PRELIGHT
        if floating and not self.player.paused and not hovered:
            self.controls_revealer.set_reveal_child(False)
            self.set_cursor_from_name("none")
        elif floating:
            self._schedule_hide()
        return False

    def toggle_list(self):
        self.list_btn.set_active(not self.list_btn.get_active())

    # ------------------------------------------------------------------ radio visualisation
    def set_visualizer(self, vis_id):
        if vis_id not in self.visualizers:
            vis_id = DEFAULT_STYLE
        self.settings["visualizer"] = vis_id
        self.lookup_action("vis").set_state(GLib.Variant.new_string(vis_id))
        self._update_visualizer()
        self.flash(self.visualizers[vis_id][0])

    def _on_vis_error(self, _player, message):
        """A GStreamer visualiser failed: the sound plays on, Goom HD takes over."""
        failed = self.visualizers.get(self.settings.get("visualizer"), ("?",))[0]
        fallback = "goomhd" if "goomhd" in self.visualizers else DEFAULT_STYLE
        self.set_visualizer(fallback)
        self.set_status(_("{name} could not start ({m}), showing {other} instead").format(
            name=failed, m=message, other=self.visualizers[fallback][0]))

    def _vis_choice_menu(self, vid):
        """The submenu of a visualiser with choices: all of them, then each top
        folder (with its subfolders in a further submenu)."""
        choices = self._vis_choices[vid]
        menu, top, folders = Gio.Menu(), Gio.Menu(), Gio.Menu()
        top.append_item(_vis_item(_("All presets (shuffled)"), vid))
        menu.append_section(None, top)
        for c in (c for c in choices if "/" not in c):
            subs = [s for s in choices if s.startswith(c + "/")]
            if not subs:
                folders.append_item(_vis_item(_(c), f"{vid}|{c}"))
                continue
            sub, inner = Gio.Menu(), Gio.Menu()
            sub.append_item(_vis_item(_("All of {name}").format(name=_(c)), f"{vid}|{c}"))
            for s in subs:
                inner.append_item(_vis_item(s.split("/", 1)[1], f"{vid}|{s}"))
            sub.append_section(None, inner)
            folders.append_submenu(_menu_label(_(c)), sub)
        menu.append_section(None, folders)
        return menu

    def cycle_visualizer(self):
        ids = [i for i in self.visualizers if "|" not in i]
        cur = self.settings.get("visualizer", "").split("|")[0]
        i = ids.index(cur) if cur in ids else -1
        self.set_visualizer(ids[(i + 1) % len(ids)])

    def _update_visualizer(self):
        """Show the visualisation for radio channels and audio-only files."""
        if self.current is not None:
            audio_only = self.current.radio and self.player.playbin is not None
            name = self.current.name
        else:
            audio_only = self.player.is_audio_only()
            name = self.get_title().removesuffix(f" – {APP_NAME}") if audio_only else ""
        self._update_nowplaying(audio_only, name)
        vis_id = self.settings.get("visualizer", DEFAULT_STYLE)
        _label, kind, factory = self.visualizers.get(vis_id) or self.visualizers[DEFAULT_STYLE]
        # a GStreamer visualiser renders into the picture; the drawn ones overlay it
        self.player.set_visualizer(factory if kind == "element" else None)
        drawn = audio_only and kind == "draw"
        if drawn:
            self.vis.set_accent(resolve_accent(self.settings))
        if drawn and vis_id != self._vis_id:
            try:
                self.vis.set_style(factory())
            except Exception as e:
                self.set_status(_("Visualisation failed: {e}").format(e=e))
                self.vis.set_style(None)
            self._vis_id = vis_id
        self.nowplaying.set_style(self.vis.style if drawn else None)
        self._sync_style_time()
        if (self.settings.get("vis_show_song") or self.settings.get("vis_show_logo")) \
                and not (drawn and getattr(self.vis.style, "keeps_caption", False)):
            name = ""                   # the overlay names the station already
        self.vis.set_caption(name)
        self.vis.set_visible(drawn)
        self.player.analyze = drawn
        self._set_vis_button(audio_only)

    def _set_vis_button(self, enabled):
        """The visualisation button is greyed out unless radio or audio is playing."""
        btn = getattr(self, "vis_btn", None)
        if btn is None:
            return
        if not enabled:
            btn.popdown()
        btn.set_sensitive(enabled)
        btn.set_tooltip_text(_("Radio visualisation") if enabled
                             else _("Radio visualisation (only for radio and audio)"))

    def _update_nowplaying(self, audio_only=None, name=None):
        """Logo, cover, song and clock over the visualisation (Preferences ›
        OSD and Visualisations)."""
        if audio_only is None:
            audio_only = self.vis.get_visible() or (
                self.player.playbin is not None and
                (self.current.radio if self.current else self.player.is_audio_only()))
        np = self.nowplaying
        show = bool(audio_only) and overlay_enabled(self.settings)
        if show:
            programme = ""
            if self.current is not None:
                now, _ = self.app.epg.now_next(self.current.epg_key)
                programme = now.title if now else ""
            if name is None:
                name = self.current.name if self.current else np.station
            np.channel = self.current is not None
            np.set_accent(resolve_accent(self.settings))
            np.set_station(self.player.metadata.get("organization") or name
                           if self.current is None else name, programme,
                           logo=self._channel_logo(self.current) if self.current is not None else "")
            np.tick()
        np.set_visible(show)
        self._sync_style_time()

    def _sync_style_time(self):
        """A clock style draws the digital time itself, while the overlay
        would show it, and its hands above the overlay."""
        style = getattr(self.vis, "style", None)
        if style is not None and getattr(style, "draws_time", False):
            style.show_time = bool(self.nowplaying.get_visible() and self.settings.get("vis_show_clock"))
        # a clock's hands go in front of the overlay while the overlay shows
        front = bool(style is not None and hasattr(style, "draw_front")
                     and self.nowplaying.style is style and self.nowplaying.get_visible())
        if style is not None and hasattr(style, "draw_front"):
            style.hands_in_front = front
        self.hands_layer.set_style(style if front else None)
        self.hands_layer.set_visible(front)

    def _song_api_tick(self):
        self._poll_song()
        return True                      # a timer for as long as the window lives

    def _poll_song(self):
        """Ask a broadcaster's API for the song on air while one of its
        stations plays (lindvb.stationapis), unless the stream names its
        songs itself: again when the song ends, else every 30 seconds."""
        from .. import radiodns, stationapis
        poll = self._song_poll
        ch = self.current
        token = self.player._token
        # the stream's own song tags come first: then the API is not asked
        if ch is None or not ch.radio or self.player.playbin is None \
                or not self.settings.get("radiodns", True) \
                or getattr(self.player, "own_titles", False):
            poll["key"] = None
            return
        idents = poll.setdefault("idents", {})
        ident = idents.get(ch.key)
        pid, _sid = stationapis.station_of(ident or "")
        if ident == "" or pid in (self.settings.get("radio_apis_off") or []):
            poll["key"] = None           # no API names this station's songs
            return
        key = (ch.key, token)
        if poll["busy"] or (key == poll["key"] and time.time() < poll["next"]):
            return
        poll["key"], poll["busy"] = key, True
        off = list(self.settings.get("radio_apis_off") or [])

        def work():
            found = ident
            if found is None:            # first time: which API, if any
                try:
                    found = stationapis.song_station(ch, radiodns.load_cache())
                except Exception:
                    found = ""
                idents[ch.key] = found
            song = {}
            if found and stationapis.station_of(found)[0] not in off:
                song = stationapis.now_playing(found)
            url, data = poll["cover"]
            if song.get("cover") and song["cover"] != url:
                try:
                    data = stationapis.fetch(song["cover"], timeout=10)
                    poll["cover"] = (song["cover"], data)
                except Exception:  # no cover then; the overlay may look one up
                    data = b""
            GLib.idle_add(done, song, data if song.get("cover") else b"")

        def done(song, cover):
            poll["busy"] = False
            end = song.get("end") or 0
            poll["next"] = min(end + 2, time.time() + 120) if end > time.time() else time.time() + 30
            if song.get("title"):
                new = {"title": song["title"], "artist": song["artist"]}
                if cover:
                    new["image"] = cover
                self.player._update_metadata(new, token, source="api")
            return False
        threading.Thread(target=work, daemon=True).start()

    def _on_metadata(self, _player, meta):
        self.nowplaying.set_metadata(meta)
        song = self.nowplaying.song
        self.vis.set_song(" – ".join(p for p in (song["artist"], song["title"]) if p))
        self._mpris_update()
        if self.nowplaying.get_visible() and self.current is None:
            self._update_nowplaying()

    # ------------------------------------------------------------------ sleep timer
    def sleep_in(self, seconds):
        self.sleep_cancel()
        self.sleep_source = GLib.timeout_add_seconds(int(seconds), self._sleep_fire)
        self.set_status(_("Playback stops at {v0}").format(v0=hm(time.time() + seconds)))

    def sleep_after_programme(self):
        if self.current:
            now, _unused = self.app.epg.now_next(self.current.epg_key)
            if now:
                self.sleep_in(max(1, now.end - time.time()))
                return
        self.set_status(_("No programme information for the sleep timer"))

    def sleep_cancel(self):
        if self.sleep_source:
            GLib.source_remove(self.sleep_source)
            self.sleep_source = None

    def _sleep_fire(self):
        self.sleep_source = None
        self.stop_playback()
        self.set_status(_("Sleep timer: playback stopped"))
        return False

    # ------------------------------------------------------------------ OSD / status
    def show_osd(self, seconds=None, refresh=False):
        """Show the OSD for *seconds* (the preferences' OSD time by default).
        *refresh*: only fill the OSD that is up again, without giving it
        more time."""
        c = self.current
        if not c:
            return
        if not refresh:
            self._osd_secs = seconds
        now, nxt = self._now_next_xds(*self.app.epg.now_next(c.epg_key))
        self.osd_num.set_text(c.vchannel or str(c.number))
        self.osd_title.set_text(c.name)
        self.osd_lock.set_visible(bool(c.encrypted))
        self.osd_clock.set_text(hm(now.start) + "–" + hm(now.end) if now and now.duration
                                else hm(time.time()))
        self._update_heading()
        meta = details_line(now) if now else ""
        self.osd_meta.set_text(meta)
        self.osd_meta.set_visible(bool(meta))
        self.osd.set_visible(True)
        self._update_osd_tags()
        self.quality.tick()
        self._update_quality_bar()
        if now:
            sub = now.subtitle if now.subtitle and not programme_details(now)[3] else ""
            # a synopsis sent as the subtitle (XMLTV, older guide data) stays out of the title line
            sub = sub if len(sub) <= 80 and "\n" not in sub else ""
            self.osd_now.set_text(" ".join((now.title + (f" – {sub}" if sub else "")).split()))
            self.osd_prog.set_fraction(min(1, max(0, (time.time() - now.start) / max(1, now.duration))))
            left = max(0, int(round((now.end - time.time()) / 60)))
            self.osd_left.set_text(_("{n} min left").format(n=left))
            self.osd_prog_row.set_visible(bool(now.duration))   # XDS may tell no length
        else:
            self.osd_now.set_text(_("No programme information"))
            self.osd_prog_row.set_visible(False)
        self.osd_next.set_text(_("Next: {v0}  {title}").format(v0=hm(nxt.start), title=" ".join(nxt.title.split())) if nxt else "")
        self.osd_next.set_visible(bool(nxt))
        if refresh and self._osd_timeout:
            return
        if self._osd_timeout:
            GLib.source_remove(self._osd_timeout)
        self._osd_timeout = GLib.timeout_add_seconds(seconds or self.settings["osd_seconds"],
                                                     self._hide_osd)

    def _now_next_xds(self, now, nxt):
        """Without a guide, the programme as XDS in the captions tells it
        (US channels, lindvb.xds)."""
        dec = self.player.xds
        if now is not None or dec is None:
            return now, nxt
        info = dec.snapshot()
        now = xds.event(info)
        if now is not None and nxt is None and info.next_title and now.duration:
            nxt = Event(start=now.end, duration=0, title=info.next_title)
        return now, nxt

    def _hide_osd(self):
        self.osd.set_visible(False)
        self._osd_timeout = None
        return False

    def flash(self, text):
        self.numlabel.set_text(text)
        self.numlabel.set_visible(True)
        GLib.timeout_add(1200, lambda: self.numlabel.set_visible(False) or False)

    def set_status(self, text):
        # a message with a stream's address in it: an address of a list read
        # wrongly can be a whole line of a web page, too wide for any window
        text = short_text(text, STATUS_MAX)
        if text:
            debuglog.write("Status", text)
        self.status.set_text(text)

    def _update_quality_bar(self):
        """Fill and colour the OSD's quality strip from the meter."""
        bar = self.osd_quality
        kind = self.quality.kind
        bar.set_visible(kind is not None)
        if kind is None:
            return
        q, level = self.quality.quality, self.quality.level
        bar.set_fraction(q)
        for lv in ("bad", "poor", "fair", "good"):
            bar.remove_css_class("lv-q-" + lv)
        if level != Q_NONE:
            bar.add_css_class("lv-q-" + level)
        pct = int(round(q * 100))
        if level == Q_NONE:
            bar.set_tooltip_text(_("No signal"))
        elif kind == "dvb":
            bar.set_tooltip_text(_("Signal quality {v0}%").format(v0=pct))
        else:
            bar.set_tooltip_text(_("Stream quality {v0}%").format(v0=pct))

    def _on_stream_buffering(self, _p, pct):
        if self.quality.kind == "iptv":
            self.quality.feed_buffering(pct)
            self._update_quality_bar()

    def _on_stream_state(self, _p, state):
        if self.quality.kind == "iptv" and state == "playing":
            self.quality.stream_playing()
            self._update_quality_bar()

    def _on_playing_video(self, _p, state):
        """A channel plays: a few seconds on, when its first pictures are
        decoded, its picture size tells its quality (UHD, HD, SD) better
        than its service type or name do."""
        if self._video_check:
            GLib.source_remove(self._video_check)
            self._video_check = None
        if state == "playing":
            self._video_check = GLib.timeout_add_seconds(3, self._check_video)

    def _check_video(self):
        self._video_check = None
        c = self.current
        if c is None or self.playlist or not self.player.playbin:
            return False
        info = self.player.video_info()
        if chansort.learn_video(c, info.get("width"), info.get("height")):
            self._channel_learnt(c)
        return False

    def _on_service_type(self, cap, stype):
        """The SDT told the service type of the channel playing (the capture's
        channel is the DVB-I instance of a DVB-I channel)."""
        c = self.current
        if c is not None and any(cap.channel is x for x in (c, self._tuned)):
            c.service_type = stype
            self._channel_learnt(c)

    def _channel_learnt(self, c):
        """*c* told more about itself: the filter sees it from its next
        change, the channels are saved a little later (not on every zap)."""
        self._infos.pop(id(c), None)
        self._catalogues.clear()
        if not self._channels_due:
            self._channels_due = GLib.timeout_add_seconds(30, self._save_channels)

    def _save_channels(self):
        if self._channels_due:
            GLib.source_remove(self._channels_due)
        self._channels_due = None
        self.app.db.save()
        return False

    def _on_stream_failed(self):
        if self.quality.kind == "iptv":
            self.quality.stream_failed()
            self._update_quality_bar()

    def _on_stats(self, cap, st):
        if cap is self.capture and self.quality.kind == "dvb":
            self.quality.feed_stats(st)
            self._update_quality_bar()
            monitor = getattr(self.app, "reception", None)
            if monitor is not None:
                monitor.feed(cap, st, self)
        parts = []
        if "lock" in st and cap is self.capture:
            # no lock for a while: the antenna/cable/satellite instance fails
            if st["lock"]:
                self._nolock_since = None
            elif self._nolock_since is None:
                self._nolock_since = time.monotonic()
            elif time.monotonic() - self._nolock_since > NO_LOCK_SECONDS:
                self._nolock_since = None
                GLib.idle_add(lambda: self._try_failover("no signal") and False)
        if "lock" in st:
            parts.append("LOCK" if st["lock"] else "no lock")
        # as the quality meter reads them (lindvb.signalq.stat_fraction): drivers
        # that give dvbsrc the SNR in 0.1 dB steps (M88DS3103, TerraTec Cinergy
        # S2) showed "SNR 0 %" with 12 dB (120 of 65535; Alex, 29.12.2026)
        if "signal" in st:
            parts.append(_("Signal {v0}%").format(v0=round(stat_fraction(st, "signal") * 100)))
        if "snr" in st:
            parts.append(f"SNR {round(stat_fraction(st, 'snr') * 100)}%")
        if st.get("unc"):
            parts.append(f"UNC {st['unc']}")
        self.signal_label.set_text("  ".join(parts))

    def _on_epg(self):
        self._update_heading()
        if self.nowplaying.get_visible():
            self._update_nowplaying()
        if self.osd.get_visible():
            # new guide data (the DVB guide comes in every few seconds): fill
            # the OSD again, but leave its time to disappear as it is
            self.show_osd(getattr(self, "_osd_secs", None), refresh=True)

    def mpris_status(self):
        if not self.player.playbin:
            return "Stopped"
        return "Paused" if self.player.paused else "Playing"

    def _mpris_update(self):
        """Channel / file, programme or song, logo for the desktop's media controls."""
        if self.mpris is None:
            return
        meta = self.player.metadata or {}
        state = {"title": "", "artist": "", "album": "", "art": "", "length": 0}
        if self.current is not None:
            now, _unused = self.app.epg.now_next(self.current.epg_key)
            state["title"] = self.current.name
            state["artist"] = meta.get("title") and " – ".join(
                x for x in (meta.get("artist"), meta.get("title")) if x) or (now.title if now else "")
            logo = self._channel_logo(self.current)
            state["art"] = Path(logo).as_uri() if logo and Path(logo).is_absolute() else ""
        elif 0 <= self.playlist_pos < len(self.playlist):
            item = self.playlist[self.playlist_pos]
            state["title"] = meta.get("title") or Path(item).stem
            state["artist"] = meta.get("artist", "")
            state["album"] = meta.get("album", "")
            pos = self.player.position()
            state["length"] = pos[1] if pos else 0
        self.mpris.update(**state)

    def _update_transport(self):
        self._mpris_update()
        idle = self.player.paused or not self.player.playbin
        self.pause_btn.set_icon_name("media-playback-start-symbolic" if idle
                                     else "media-playback-pause-symbolic")
        rec = self._is_recording()
        if self.rec_btn.get_active() != rec:
            self.rec_btn.set_active(rec)
        self.rec_btn.set_tooltip_text(_("Stop recording (Ctrl+R)") if rec
                                      else _("Record current channel (Ctrl+R)"))
        self._update_rec_status()
        if self.controls_revealer.get_parent() is self.overlay and self.player.paused:
            self._show_controls()

    def _tick(self):
        if self.nowplaying.get_visible():
            self.nowplaying.tick()
        if self.capture and self.player.capture and not self.player.can_timeshift():
            self.ts_label.set_text(_("Live"))
            if self.status.get_text().startswith(_("Tuning {name}…").split("{")[0]) and self.capture.store.bounds()[1] > 0:
                self.set_status(self.current.name)
            self._show_seek(None, None)
        elif self.capture and self.player.capture:
            d = self.player.timeshift_delay()
            self.ts_label.set_text(_("Timeshift −{v0}:{v1:02d}").format(v0=int(d) // 60, v1=int(d) % 60) if d > 3 else _("Live"))
            if self.status.get_text().startswith(_("Tuning {name}…").split("{")[0]) and self.capture.store.bounds()[1] > 0:
                self.set_status(self.current.name)
            start, end = self.capture.store.bounds()
            buffered = max(1.0, (end - start) / self.capture.byte_rate())
            d = min(d, buffered)
            self._show_seek(buffered - d, buffered, live=True, behind=d)
        else:
            pos = self.player.position()
            self.ts_label.set_text("")
            if pos:
                self._show_seek(pos[0], pos[1])
            else:
                self._show_seek(None, None)
        return True

    # ------------------------------------------------------------------ seek bar
    def _show_seek(self, value, upper, live=False, behind=0.0):
        self.live_btn.set_visible(live)
        self.dur_label.set_visible(not live)
        if value is None:
            self.seek.set_sensitive(False)
            self.seek.set_range(0, 1)
            self.seek.set_value(0)
            self.pos_label.set_text("--:--")
            self.dur_label.set_text("--:--")
            return
        self.seek.set_sensitive(True)
        if live:
            # what is on screen, as time of day; LIVE lights up at the live edge
            self.pos_label.set_text(time.strftime("%H:%M:%S", time.localtime(time.time() - behind)))
            if behind > 3:
                self.live_btn.remove_css_class("lv-at-live")
                self.live_btn.set_label(f"−{_mmss(behind)}")
            else:
                self.live_btn.add_css_class("lv-at-live")
                self.live_btn.set_label(_("LIVE"))
        else:
            self.pos_label.set_text(_mmss(value))
            self.dur_label.set_text(_mmss(upper))
        if self._seek_source is None:            # don't fight the user while dragging
            self.seek.set_range(0, max(1.0, upper))
            self.seek.set_value(value)

    def _on_seek_changed(self, _scale, _scroll, value):
        self._seek_target = value
        if self._seek_source:
            GLib.source_remove(self._seek_source)
        self._seek_source = GLib.timeout_add(250, self._commit_seek)
        return False

    def _commit_seek(self):
        self._seek_source = None
        v = self._seek_target
        if v is None:
            return False
        if self.capture and self.player.capture:
            start, end = self.capture.store.bounds()
            buffered = max(1.0, (end - start) / self.capture.byte_rate())
            shown = buffered - min(self.player.timeshift_delay(), buffered)
            self.player.jump(v - shown)
        else:
            self.player.seek_to(v)
        return False

    def on_web_search(self):
        if self.current:
            now, _ = self.app.epg.now_next(self.current.epg_key)
            if now:
                self.app.web_search(now.title, self)

    # ------------------------------------------------------------------ keys
    def _on_key(self, _ctl, keyval, code, state):
        focus = self.get_focus()
        if isinstance(focus, (Gtk.Text, Gtk.Entry, Gtk.SearchEntry)) or \
                state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if self.remote.keyboard(code):      # a remote button bound to an action
            return True
        return self.handle_key_name(Gdk.keyval_name(keyval) or "")

    def handle_key_name(self, name):
        """The main window's own keys by GDK name (keyboard and remote controls)."""
        if not self.hbbtv.app_running and self.hbbtv.handle_key(name):    # red: start the app
            return True
        if name.isdigit() or name.startswith("KP_") and name[3:].isdigit():
            self.number_buffer += name[-1]
            self.flash(self.number_buffer)
            buf = self.number_buffer
            GLib.timeout_add(1500, lambda: self._number_commit(buf))
            return True
        acts = {"space": "pause", "f": "fullscreen", "Escape": None, "m": "mute",
                "e": "epg", "r": "record", "t": "teletext", "l": "live", "o": "osd",
                "Left": "back10", "Right": "fwd10", "Up": "ch-prev", "Down": "ch-next",
                "plus": "vol-up", "KP_Add": "vol-up", "minus": "vol-down",
                "KP_Subtract": "vol-down", "BackSpace": "last-channel", "s": "screenshot",
                "i": "osd", "n": "playlist-next", "p": "playlist-prev",
                "j": "audio-earlier", "k": "audio-later",
                "v": "vis-next"}
        if name == "Escape" and self._fs_layout:
            self.request_fullscreen_toggle()
            return True
        if name in ("Up", "Down", "Left", "Right") and self.listview.get_focus_child():
            return False
        act = acts.get(name)
        if act:
            self.activate_action(f"win.{act}", None)
            return True
        return False

    def _on_app_key(self, _ctl, keyval, code, state):
        """Capture phase: the keys a running HbbTV application asked for."""
        if not self.hbbtv.app_running or keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space):
            return False                             # Space: _on_space
        if self.remote.duplicate(code):              # the receiver's device had it
            return True
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK) or \
                not _space_is_free(self.get_focus()):
            return False                             # typing, a menu, a shortcut
        return self.hbbtv.handle_key(Gdk.keyval_name(keyval) or "")

    def _on_space(self, _ctl, keyval, code, state):
        if keyval not in (Gdk.KEY_space, Gdk.KEY_KP_Space) or state & (
                Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
                | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.SUPER_MASK):
            return False
        if not _space_is_free(self.get_focus()):
            return False
        if self.remote.duplicate(code):
            return True
        if self.hbbtv.handle_key("space"):           # keys the HbbTV app asked for
            return True
        self.activate_action("win.pause", None)
        return True

    def next_audio_track(self):
        """Remote control: the next audio track, named on screen."""
        tracks, cur = self.player.audio_tracks()
        if len(tracks) > 1:
            i = (cur + 1) % len(tracks)
            self.player.select_audio(i)
            self.flash(tracks[i])
            self._rebuild_track_menus()

    def next_subtitle(self):
        """Remote control: the next subtitles, after the last one off again."""
        subs, cur = self.player.subtitle_tracks()
        if not subs:
            return
        i = cur + 1 if cur + 1 < len(subs) else -1
        self.player.select_subtitle(i)
        self.flash(subs[i] if i >= 0 else _("Subtitles off"))
        self._rebuild_track_menus()

    def _number_commit(self, buf):
        if self.number_buffer == buf:
            self.number_buffer = ""
            self.zap_number(int(buf))
        return False

    # ------------------------------------------------------------------ misc
    def show_problem_report(self):
        from .problemreport import show
        show(self.app, self)

    def show_shortcuts(self):
        from .shortcuts import ShortcutsWindow
        self.app.present_one(ShortcutsWindow, lambda: ShortcutsWindow(self))

    # ------------------------------------------------------------- updates
    def start_update_check(self):
        """Look for a newer release in the background (issue #206)."""
        def newer(version, page):
            GLib.idle_add(self._show_update, version, page)
        updatecheck.check(self.settings, newer)

    def _show_update(self, version, page):
        self._update = (version, page)
        if version != self.settings.get("update_hidden", ""):
            self.update_btn.set_label(_("LinDVB {version} is available").format(version=version))
            self.update_btn.set_tooltip_text(page)
            self.update_box.set_visible(True)
            debuglog.log(f"update: {version} is available ({page})")
        return False

    def _open_update(self):
        if self._update:
            try:
                Gio.AppInfo.launch_default_for_uri(self._update[1], None)
            except GLib.Error as e:
                self.set_status(str(e))
        self._hide_update()

    def _hide_update(self):
        if self._update:
            self.settings["update_hidden"] = self._update[0]
        self.update_box.set_visible(False)

    def on_about(self):
        from .. import COPYRIGHT, DISCUSSIONS, FEEDBACK_MAIL, ISSUES, WEBSITE, __version__
        from ..credits import CREDITS
        info = updatecheck.install()
        package = updatecheck.describe(info)
        version = f"{__version__} ({package})" if package else __version__
        dlg = Gtk.AboutDialog(transient_for=self, program_name=APP_NAME, version=version,
                              comments=_("Watch and record DVB-S/S2, DVB-C, DVB-T/T2, ATSC and "
                                         "internet TV with the Linux DVB API and GStreamer."),
                              copyright=COPYRIGHT, website=WEBSITE, authors=["thommy87"],
                              license_type=Gtk.License.GPL_2_0, logo_icon_name="lindvb")
        # "Name <mail>" and "Name https://…" turn into clickable links
        dlg.add_credit_section(_("Feedback"), [f"{FEEDBACK_MAIL} <{FEEDBACK_MAIL}>"] + [
            f"{url.split('://', 1)[1]} {url}" for url in (ISSUES, DISCUSSIONS)])
        updates = self._update_lines(info)
        if updates:
            dlg.add_credit_section(_("Updates"), updates)
        for title, people in CREDITS:
            dlg.add_credit_section(_(title), list(people))
        _add_release_notes(dlg)
        dlg.present()

    def _update_lines(self, info):
        """What the About dialog says about updates."""
        if info["package"] in ("snap", "flathub", "aur"):
            return [_("Updated by the package manager")]
        if not info["checks"]:
            return []
        found = self._update or updatecheck.known(self.settings)
        if found:
            # "Name https://..." turns into a link
            return [f"{_('LinDVB {version} is available').format(version=found[0])} {found[1]}"]
        if not self.settings.get("update_check", True):
            return [_("The check for new versions is off (Preferences > General)")]
        at = self.settings.get("update_checked_at", 0)
        if at:
            return [_("Up to date (checked {date})").format(date=time.strftime("%x %H:%M",
                                                                                time.localtime(at)))]
        return []

    def _on_close(self, *_):
        if self._channels_due:
            self._save_channels()
        self.pip.close()
        self.remote.close()
        self._track_position()
        self._save_positions()
        self.settings.save()
        self._release_capture()
        return False


def _add_release_notes(dlg):
    """A "Release notes" page in the About dialog, next to About and Credits:
    the English notes of every release, newest first."""
    from ..releasenotes import releases, to_markup
    notes = releases()
    stack = next((w for w in _descendants(dlg) if isinstance(w, Gtk.Stack)), None)
    if not notes or stack is None:
        return
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                  margin_top=12, margin_bottom=12, margin_start=18, margin_end=18)
    for version, md in notes:
        title = Gtk.Label(label=f"LinDVB {version}", xalign=0, margin_top=12 if version != notes[0][0] else 0)
        title.add_css_class("title-3")
        body = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
                         use_markup=True)
        body.set_markup(to_markup(md))
        box.append(title)
        box.append(body)
    # framed like the Credits page, and tall enough to read a release at a glance
    scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True, hexpand=True,
                                  min_content_height=320, min_content_width=520, child=box)
    scroller.add_css_class("frame")
    scroller.add_css_class("view")
    stack.add_titled(scroller, "release-notes", _("Release notes"))


def _descendants(w):
    for c in _children(w):
        yield c
        yield from _descendants(c)


def _thumb_pixbuf(png, width=80, height=45):
    """A recording preview at list size."""
    try:
        from gi.repository import GdkPixbuf
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(png), width * 2, height * 2, False)
    except GLib.Error:
        return None


def _draw_thumb(area, cr, w, h):
    pix = getattr(area, "pixbuf", None)
    if pix is None:
        return
    cr.scale(w / pix.get_width(), h / pix.get_height())
    Gdk.cairo_set_source_pixbuf(cr, pix, 0, 0)
    cr.paint()


def _children(w):
    c = w.get_first_child()
    while c:
        yield c
        c = c.get_next_sibling()


def _mmss(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _read_playlists(paths):
    out = []
    for p in paths:
        for line in Path(p).read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("File") and "=" in line:
                line = line.split("=", 1)[1]
            if line and not line.startswith(("#", "[")) and "=" not in line[:8]:
                out.append(line if "://" in line or line.startswith("/") else str(Path(p).parent / line))
    return out
