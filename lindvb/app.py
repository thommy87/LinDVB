# SPDX-License-Identifier: GPL-2.0-or-later
"""LinDVB application object: owns settings, channels, EPG, tuners and timers."""

import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from . import compat

compat.require_gi()   # GTK 4 (>= compat.MIN_GTK) and GStreamer, or exit with a hint
from gi.repository import Gio, GLib, Gst, Gtk  # noqa: E402

from . import channels as channels_mod  # noqa: E402
from .channels import ChannelDB, import_file  # noqa: E402
from .config import APP_ID, Settings  # noqa: E402
from .epg import EPGStore, apply_timezone, hold_gc, lower_priority, read_xmltv, release_gc  # noqa: E402
from . import guidejobs  # noqa: E402
from .plugins import PluginManager  # noqa: E402
from .recorder import TimerManager  # noqa: E402
from .tuner import TunerManager  # noqa: E402
from . import i18n  # noqa: E402
from .i18n import _  # noqa: E402


from .guidejobs import GUIDE_INTERVAL  # noqa: E402  (DVB-I content guide refresh)
PLUGIN_EPG_DELAY = 25             # s after the start: the plugins' guide sources
SLOW_SHUTDOWN_STEP = 0.5          # s: a shutdown step this slow goes into the debug log


def option_path(value):
    """A file name of a FILENAME_ARRAY command line option as a str: GLib
    hands it over as a list of byte values ending in NUL ("lindvb --import
    list.m3u" stopped with a TypeError)."""
    if isinstance(value, (list, tuple)):
        value = bytes(value)
    if isinstance(value, bytes):
        value = os.fsdecode(value.rstrip(b"\0"))
    return value


class LinDVBApp(Gtk.Application):
    """LinDVB runs once per user session: starting it again (from the menu, a
    file manager, "lindvb --channel ZDF" or "lindvb --import list.m3u") hands
    the command line to the running LinDVB, which brings its window to the
    front. Where the session bus does not let LinDVB own its name (a sandbox
    without the permission), it runs on its own as before."""

    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN |
                         Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.window = None
        self.add_main_option("import", ord("i"), GLib.OptionFlags.NONE, GLib.OptionArg.FILENAME_ARRAY,
                             _("Import a channel list (dvbv5, VDR, lamedb, M3U, CSV, DVBViewer .ini)"), "FILE")
        self.add_main_option("channel", ord("c"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             _("Start with this channel (name or number)"), "NAME")
        self.add_main_option(GLib.OPTION_REMAINING, 0, GLib.OptionFlags.NONE, GLib.OptionArg.FILENAME_ARRAY,
                             _("Files or addresses to play"), "FILE")
        self._epg_dirty = False
        self._plugins_checked = False
        self._teletext_window = None

    def do_handle_local_options(self, _options):
        # registering here decides whether this process is LinDVB or only
        # passes its command line on; do_startup (channel list, plugins,
        # tuners) runs in the first case only
        try:
            self.register(None)
        except GLib.Error as e:
            sys.stderr.write(f"LinDVB: no single instance ({e.message}), starting on its own\n")
            self.set_flags(self.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
            self.register(None)
        return -1

    def _load(self):
        """Settings, plugins and the channel list: the first thing the running
        LinDVB does (do_startup)."""
        Gst.init(None)
        self.settings = Settings()
        from . import network
        network.apply(self.settings, startup=True)     # before anything goes online
        from . import debuglog
        debuglog.configure(self.settings)
        i18n.setup(self.settings.get("language", ""))
        if i18n.is_rtl():
            Gtk.Widget.set_default_direction(Gtk.TextDirection.RTL)
        channels_mod.DVBI_GUIDE_FIRST = bool(self.settings.get("dvbi_guide", True))
        channels_mod.IPTV_TIMESHIFT = bool(self.settings.get("iptv_timeshift", True))
        from . import tvheadend
        tvheadend.configure(self.settings)
        from . import dvbi
        dvbi.use_country(self.settings.get("dvbi_country"))
        self.plugins = PluginManager(self.settings)
        self.plugins.load_all()
        self.db = ChannelDB()
        self.db.manual_order = bool(self.settings.get("channel_order_manual"))
        # what the broadcast networks say about their channel lists (NIT)
        from . import netinfo
        self.networks = netinfo.Store()
        self._networks_due = 0
        # the licence of a Widevine-protected channel, looked up by its address
        from . import widevine
        widevine.set_lookup(self._drm_license)
        from . import dvbi_countries
        if dvbi_countries.label_old_channels(self.settings, self.db.channels):
            self.db.save()
        from .favourites import FavouriteLists
        from .listfilter import migrate
        migrate(self.settings, self.db.channels)
        self.favs = FavouriteLists(self.db)

    def _import_lists(self, paths, cwd, out=print):
        """Import the channel lists named on the command line ("lindvb --import
        FILE"), *cwd* being the directory of the command line."""
        for path in paths:
            path = option_path(path)
            if not os.path.isabs(path) and cwd:
                path = os.path.join(cwd, path)
            loader = self.plugins.importer_for(path)
            channels = loader(path) if loader else import_file(path)
            from . import iptvsources
            if not loader and not path.lower().endswith(".json") and \
                    iptvsources.is_iptv_list(channels):
                # remembered like a list imported in Preferences ▸ Internet
                self.settings["iptv_sources"], added, updated, _gone = iptvsources.apply_list(
                    self.db, list(self.settings.get("iptv_sources") or []), "file",
                    os.path.abspath(path), channels)
                self.settings.save()
            else:
                added, updated = self.db.merge(channels)
            out(f"{path}: {added} added, {updated} updated\n")
            self.db.save()
        if paths:
            self.favs.sync()
            if self.window is not None:
                self.window.reload_channels()

    def _drm_license(self, url):
        """The Widevine licence spec of the channel playing *url* (lindvb.widevine)."""
        for c in list(self.db.channels):
            if c.url == url and c.drm_license:
                return c.drm_license
        return ""

    def do_startup(self):
        self._load()
        Gtk.Application.do_startup(self)
        apply_timezone(self.settings)
        # the stored guide is read in the background: with 500,000 programmes
        # reading it held the start for 9 s (hang.log of 13.12.)
        self.epg = EPGStore(persist=self.settings.get("epg_save", True), defer_load=True)
        self.epg.linker = self._epg_links
        self.epg.main_call = GLib.idle_add
        self.apply_epg_priority()
        self.epg.load_async(GLib.idle_add, self._epg_loaded)
        # critics' ratings from TMDB, TheTVDB and OMDb for the programme
        # magazine, looked up in the background (lindvb.onlineratings)
        from .onlineratings import OnlineRatings
        self.ratings = OnlineRatings(self.settings, main_call=GLib.idle_add)
        self.tuners = TunerManager(self.settings, ca_factory=self.plugins.make_ca_provider,
                                   plugins=self.plugins)
        self.timers = TimerManager(self)
        # channel analysis: open measurements, reception log and weak signal warnings
        from .analysis import ReceptionMonitor
        self.analysis_sessions = []
        self.reception = ReceptionMonitor(self)
        self.plugins.bind_app(self)
        self.plugins.emit("startup")
        self._cam_window = None
        if self.settings.get("ca_provider") == "ci":
            self._watch_cam()
        GLib.timeout_add_seconds(3, self._flush_epg)
        GLib.timeout_add_seconds(300, lambda: (self.timers.apply_series(), True)[1])
        # DVB-I: check the service list for updates (IT-18: at least daily)
        self._dvbi_busy = False
        self._guide_busy = False
        GLib.timeout_add_seconds(15, self._dvbi_check)
        # Tvheadend servers: their channel list when due and the guide at the
        # start, the guide again every few hours
        self._tvh_busy = False
        GLib.timeout_add_seconds(20, lambda: (self.refresh_tvheadend_lists(
            done=self.update_tvheadend_guide), False)[1])
        GLib.timeout_add_seconds(GUIDE_INTERVAL, lambda: (self.update_tvheadend_guide(), True)[1])
        # radio stations: their RadioDNS guide, the DVB-I content guide and the
        # XMLTV sources: in the background a while after the start, one after
        # the other (lindvb.guidejobs)
        self._radiodns_busy = False
        self._xmltv_busy = False
        self._xmltv_remove_lock = threading.Lock()
        self.radiodns_new = []      # working servers not on the community list (to share)
        self._bg_tried = {}         # guide job -> when it last started in this run
        self._bg_running = None
        self._bg_timer = 0
        self._bg_started = time.monotonic()
        self._bg_schedule(guidejobs.START_DELAY)
        # guide sources of plugins (PluginAPI.add_epg_source): soon after the
        # start, then each at its own interval
        for source in self.plugins.epg_sources:
            GLib.timeout_add_seconds(PLUGIN_EPG_DELAY, self._plugin_epg, source, True)
        # programme reminders from the guide
        from .reminders import ReminderStore
        self.reminders = ReminderStore()
        watch = Gio.SimpleAction.new("watch-channel", GLib.VariantType.new("s"))
        watch.connect("activate", lambda _a, key: self._watch_key(key.get_string()))
        self.add_action(watch)
        GLib.timeout_add_seconds(15, self._check_reminders)

    def _watch_key(self, key):
        self.do_activate()
        c = self.db.by_key(key)
        if c is not None:
            self.window.zap(c)

    def _check_reminders(self):
        lead = int(self.settings.get("reminder_minutes", 2)) * 60
        for r in self.reminders.due(lead):
            when = time.strftime("%H:%M", time.localtime(r.start))
            n = Gio.Notification.new(r.title)
            n.set_body(_("{channel} at {time}").format(channel=r.channel_name, time=when))
            n.set_priority(Gio.NotificationPriority.HIGH)
            n.add_button_with_target(_("Watch"), "app.watch-channel", GLib.Variant("s", r.channel_key))
            n.set_default_action_and_target("app.watch-channel", GLib.Variant("s", r.channel_key))
            self.send_notification("reminder-" + r.key, n)
            if self.window is not None:
                self.window.set_status(_("Reminder: {title} on {channel} at {time}").format(
                    title=r.title, channel=r.channel_name, time=when))
            self.plugins.emit("reminder", r)
        return True

    def _report_missing_plugins(self):
        report = compat.plugin_report(compat.missing_plugins())
        if report:
            sys.stderr.write("LinDVB: {}\n{}\n".format(*report))
            from .ui.common import message
            message(self.window, *report)

    def do_command_line(self, cmdline):
        """The command line of this or of a second start of LinDVB, which only
        passes it on (do_handle_local_options)."""
        opts = cmdline.get_options_dict().end().unpack()
        # the AppImage starts LinDVB in its own directory and keeps the
        # caller's in LINDVB_ORIG_CWD
        cwd = cmdline.getenv("LINDVB_ORIG_CWD") or cmdline.get_cwd()
        out = getattr(cmdline, "print_literal", None) or (lambda text: print(text, end=""))
        try:
            self._import_lists(opts.get("import", []), cwd, out)
        except Exception as e:   # noqa: BLE001  (a broken list must not stop the running LinDVB)
            out(f"LinDVB: {e}\n")
        files = []
        for arg in opts.get(GLib.OPTION_REMAINING, []):
            arg = option_path(arg)
            if "://" not in arg and not os.path.isabs(arg) and cwd:
                arg = os.path.join(cwd, arg)
            files.append(Gio.File.new_for_commandline_arg(arg))
        if files:
            self.open(files, "")
        else:
            self.activate_with(opts.get("channel"))
        return 0

    def do_activate(self):
        self.activate_with(None)

    def activate_with(self, start_channel):
        """Show the window; at the start, or with *start_channel* ("lindvb
        --channel NAME"), tune to a channel."""
        from .ui.window import MainWindow
        if not self.window:
            self.window = MainWindow(self)
        self.window.present()
        first_start = not self._plugins_checked
        if first_start:
            self._plugins_checked = True
            self._report_missing_plugins()
            # a newer release? In the background, a while after the start
            GLib.timeout_add_seconds(10, lambda: (self.window.start_update_check(), False)[1])
        target = None
        if start_channel:
            s = start_channel
            target = next((c for c in self.db.channels if c.name.lower() == s.lower() or
                           str(c.number) == s), None)
        elif first_start:
            # Preferences › Channels › At start: the last channel, the first of
            # the list or a chosen one; only at the start, not when LinDVB is
            # started again while it runs
            from .channels import startup_channel
            target = startup_channel(self.settings, self.db, self.window.first_in_list())
        if target:
            self.window.zap(target)

    def do_open(self, files, n, hint):
        self.do_activate()
        uris = [f.get_path() or f.get_uri() for f in files]
        self.window.play_files(uris)

    def do_shutdown(self):
        from . import debuglog
        debuglog.log("shutting down")
        from . import watchdog
        watchdog.closing()
        from . import hlsguard
        hlsguard.closing()               # a hang from here on is no hlsdemux2 crash
        from gi.repository import Gdk
        from . import en50221
        # writing a big guide takes seconds: without its windows the desktop
        # does not say meanwhile that LinDVB stopped responding
        for win in self.get_windows():
            win.set_visible(False)
        display = Gdk.Display.get_default()
        if display is not None:
            display.flush()

        def step(what, fn, *args):
            # the debug log names a slow step: LinDVB took more than 8 s to
            # close and the watchdog reported a hang (issue 205)
            t0 = time.monotonic()
            fn(*args)
            took = time.monotonic() - t0
            if took >= SLOW_SHUTDOWN_STEP:
                debuglog.log(f"shutdown: {what} took {took:.1f} s")
        step("plugins", self.plugins.emit, "shutdown")
        step("CI modules", en50221.close_all)
        if self.window:
            step("settings", self.window.settings.save)
            step("players", self._stop_players)
        step("timers", self.timers.stop_all)
        for session in list(self.analysis_sessions):
            step("analysis", session.stop)
        step("reception log", self.reception.shutdown)
        step("tuners", self.tuners.shutdown)
        step("ratings", self.ratings.stop)
        step("guide", self.epg.save)
        Gtk.Application.do_shutdown(self)

    def _stop_players(self):
        """Stop every pipeline that shows a picture. One that still draws while
        the process exits crashed in the OpenGL driver (gtk4paintablesink)."""
        from .ui.pip import MosaicWindow
        for win in self.get_windows():
            if isinstance(win, MosaicWindow):
                win.stop()
        self.window.pip.player.stop()
        self.window.player.stop()

    # -- EPG -------------------------------------------------------------------
    def on_eit(self, _cap, key, events):
        self.epg.add_many(key, events, "eit")
        self._epg_dirty = True

    def on_provider_epg(self, _cap, key, events):
        self.epg.add_many(key, events, "provider")
        self._epg_dirty = True

    def run_sliced(self, steps, finish=None, budget=0.008):
        """Work through the iterator *steps* on the main loop in slices of
        *budget* seconds, so the window stays responsive while a big guide
        goes into the store; *finish()* runs afterwards."""
        steps = iter(steps)

        def run():
            if guidejobs.run_slices(steps, budget, time.monotonic):
                return True
            if finish:
                finish()
            return False
        GLib.idle_add(run)

    # -- guides from the internet in the background (lindvb.guidejobs) ------------
    def _bg_schedule(self, delay):
        if self._bg_timer:
            GLib.source_remove(self._bg_timer)
        self._bg_timer = GLib.timeout_add_seconds(max(1, int(delay)),
                                                  lambda: (self._bg_tick(), False)[1])

    def _bg_kick(self):
        """A guide became due (e.g. new DVB-I channels): soon, but not before
        the start delay."""
        if self._bg_running is None:
            left = guidejobs.START_DELAY - (time.monotonic() - self._bg_started)
            self._bg_schedule(max(left, 5))

    def _bg_tick(self):
        self._bg_timer = 0
        if self._bg_running is not None:
            return
        from . import contentguide
        jobs = guidejobs.due_jobs(
            self.settings, time.time(), self._bg_tried,
            dvbi=bool(contentguide.sources_for(self.db.channels)),
            radio=any(c.radio for c in self.db.channels))
        for job in jobs:
            self._bg_tried[job] = time.time()
            kind, loc = job
            if kind == "dvbi":
                started = self.update_dvbi_guide(done=lambda *_a: self._bg_done())
            elif kind == "radiodns":
                started = self.update_radiodns(done=lambda *_a: self._bg_done())
            else:
                started = self.update_xmltv(locations=[loc], done=lambda *_a: self._bg_done(),
                                            quiet=True)
            if started:
                self._bg_running = job
                return
        self._bg_schedule(guidejobs.CHECK)

    def _bg_done(self):
        self._bg_running = None
        self._bg_schedule(guidejobs.GAP)

    def _epg_links(self):
        """Store key -> all guide keys of the channel (see Channel.epg_links);
        also maps the per-channel source orders onto the store keys."""
        from .epgmerge import normalize_order
        by_channel = self.settings.get("epg_priority_channels") or {}
        links, orders = {}, {}
        for c in self.db.channels:
            keys = c.epg_links
            if len(keys) > 1:
                have = links.setdefault(keys[0], [])
                have += [k for k in keys[1:] if k not in have]
            if c.key in by_channel:
                orders[keys[0]] = normalize_order(by_channel[c.key])
        self.epg.channel_orders = orders
        return links

    def apply_epg_priority(self):
        """Hand the source priority of the settings to the EPG store."""
        s = self.settings
        self.epg.set_priority(s.get("epg_priority_mode", "auto"), s.get("epg_priority_order"))
        self.epg.relink()

    def on_tsid(self, cap, tsid):
        """Channel lists without transport stream ids (older scans), or with the
        wrong one dvbv5-scan wrote (its network's first transponder's), learn
        it from the PAT, so the DVB guide (keyed by tsid:sid) and the picons
        find their channels."""
        if cap.channel.tvh_server:
            # a Tvheadend stream: the capture kept the service's ids on the
            # channel; its broadcast guide now links to the server's guide
            self.db.save()
            self.epg.relink()
            self._epg_dirty = True
            return
        mux, root = cap.channel.mux_key, cap.channel.root
        changed = 0
        for c in self.db.channels:
            # the same frequency on another satellite is another transponder
            if c.tsid != tsid and not c.is_iptv and c.mux_key == mux and c.root == root:
                c.tsid = tsid
                changed += 1
        if changed:
            from . import debuglog
            debuglog.write("Channel", f"transport stream id {tsid} from the PAT for "
                                      f"{changed} channels of {mux}")
            self.db.save()
            self.epg.relink()
            self._epg_dirty = True

    def on_nit(self, cap, data):
        """A NIT section of the stream playing: a new network or version
        renumbers the channels a little later (sections come in bursts)."""
        if not self.networks.feed(data):
            return
        if not self._networks_due:
            self._networks_due = GLib.timeout_add_seconds(3, self._networks_learnt)

    def _networks_learnt(self):
        self._networks_due = 0
        self.networks.save()
        if self.apply_networks() is not None:
            window = getattr(self, "window", None)
            if window is not None:
                window.reload_channels()
        return False

    def apply_networks(self, quality=None):
        """Give the broadcast channels the numbers their networks send
        (lindvb.netinfo). Returns the conflicts when a number changed, else
        None; the list is saved and renumbered then (not reloaded)."""
        from . import netinfo
        before = [(c.lcn, c.visible, c.selectable) for c in self.db.channels]
        conflicts = netinfo.apply(self.db.channels, self.networks.info, self.settings, quality)
        if before == [(c.lcn, c.visible, c.selectable) for c in self.db.channels]:
            return None
        self.db.renumber()
        self.db.save()
        return conflicts

    def on_ait_pid(self, cap, pid):
        """HbbTV: remember the AIT PID from the PMT, so the next tuning to the
        channel filters it from the start."""
        key = cap.channel.key
        for c in self.db.channels:
            if c.key == key and c.ait_pid != pid:
                c.ait_pid = pid
                self.db.save()
                break

    def on_stream_pids(self, cap, fields):
        """Keep the stream PIDs a capture learnt from the PMT of a channel the
        list knew only by its PMT PID (Capture "stream-pids")."""
        key = cap.channel.key
        for c in self.db.channels:
            if c.key == key:
                # the capture may hold this very Channel, already filled in
                for name, value in fields.items():
                    setattr(c, name, list(value) if isinstance(value, list) else value)
                self.db.save()
                from . import debuglog
                debuglog.write("Channels", f"{c.name}: stream PIDs from the PMT kept "
                                           f"(video {c.video_pid}, audio {c.audio_pids})")
                break

    def on_alt_pids(self, cap, pids):
        """Keep the PIDs a PMT of the channel moved its streams to (Capture
        "alt-pids"), so the next tuning filters them from the start."""
        key = cap.channel.key
        for c in self.db.channels:
            if c.key == key:
                c.alt_pids = list(pids)
                self.db.save()
                from . import debuglog
                debuglog.write("Channels", f"{c.name}: also filters {pids} "
                                           "(its PMT moves its streams there)")
                break

    def _epg_loaded(self):
        """The stored guide is in the store (and frozen for the garbage
        collector, epg.release_gc): show it."""
        self.epg.relink()
        self.epg.notify()

    def _flush_epg(self):
        if self._epg_dirty:
            self._epg_dirty = False
            self.epg.notify()
        return True

    def update_xmltv(self, locations=None, done=None, quiet=False):
        """Load the internet guides (Preferences ▸ EPG ▸ XMLTV sources) in the
        background: all of them and the Tvheadend guides, or only those at
        *locations*. One source after the other: download, reading and the
        channel matching in a thread with a low priority, the programmes go
        into the guide in small slices, and each source is stored when it is
        done (LinDVB ended in between keeps those). *done(message)* runs on
        the main thread afterwards. *quiet*: no status while loading (the
        background updates)."""
        from . import tvheadend, xmltvmatch, xmltvsources
        srcs = list(self.settings.get("xmltv_sources") or [])
        if locations is None:
            if tvheadend.servers(self.settings):
                self.update_tvheadend_guide()
                if not srcs:
                    return False
        else:
            srcs = [s for s in srcs if s.get("location") in locations]
        if not srcs:
            if locations is None and self.window is not None:
                self.window.set_status(_("Add an XMLTV source in the preferences first "
                                         "(EPG ▸ Internet EPG)"))
            return False
        if self._xmltv_busy:
            if not quiet and self.window is not None:
                self.window.set_status(_("The XMLTV guide is already being loaded…"))
            return False
        self._xmltv_busy = True
        hold_gc()
        if self.window is not None and not quiet:
            self.window.set_status(_("Downloading XMLTV guide…"))
        language = self.settings.get("epg_language", "")
        summary = {"total": 0, "matched": None, "unmatched": 0, "errors": []}

        def start(i):
            if i >= len(srcs):
                return finish_all()
            src = srcs[i]
            infos = xmltvmatch.channel_infos(self.db.channels)
            sources = list(self.settings.get("xmltv_sources") or [])
            iptv = list(self.settings.get("iptv_sources") or [])
            if len(srcs) > 1 and not quiet and self.window is not None:
                self.window.set_status(_("Downloading XMLTV guide…") + f" ({i + 1}/{len(srcs)})")

            def work():
                lower_priority()
                loc = src.get("location", "")
                try:
                    channels, items = read_xmltv(xmltvsources.fetch(src), language, gentle=True)
                    grouped = {}
                    for cid, ev in items:
                        grouped.setdefault(cid, []).append(ev)
                    by_source = xmltvsources.load_channels()
                    by_source[loc] = channels
                    guide = xmltvsources.all_channels(by_source, sources)
                    own = xmltvsources.own_guides(by_source, sources, iptv)
                    matches = xmltvmatch.match_apart(infos, guide, own=own)
                    res = (channels, grouped, len(items), by_source, guide, matches, "")
                except Exception as e:  # network, file and XML errors are reported to the user
                    res = ({}, {}, 0, None, None, None, str(e) or type(e).__name__)
                GLib.idle_add(apply, i, src, res)
            threading.Thread(target=work, daemon=True, name="xmltv").start()

        def apply(i, src, res):
            try:
                store(i, src, res)
            except Exception as e:  # noqa: BLE001 - the next sources must still load
                summary["errors"].append(f"{src.get('name', '')}: {e}")
                start(i + 1)
            return False

        def store(i, src, res):
            channels, grouped, count, by_source, guide, matches, error = res
            loc = src.get("location", "")
            if not xmltvsources.find(self.settings.get("xmltv_sources") or [], loc):
                start(i + 1)                # removed while it was loading
                return
            if error:
                summary["errors"].append(f"{src.get('name', loc)}: {error}")
                self._xmltv_store(xmltvsources.touch(
                    list(self.settings.get("xmltv_sources") or []), loc, 0, 0, error=error))
                start(i + 1)
                return

            def steps():
                for cid, evs in grouped.items():
                    self.epg.add_many("xmltv:" + cid, evs, "xmltv")
                    yield

            def stored():
                try:
                    if xmltvsources.find(self.settings.get("xmltv_sources") or [], loc):
                        keep()
                except Exception as e:  # noqa: BLE001 - the next sources must still load
                    summary["errors"].append(f"{src.get('name', loc)}: {e}")
                start(i + 1)

            def keep():
                # only the sources still listed: one removed while this one
                # loaded must not come back into the guide channels
                now = list(self.settings.get("xmltv_sources") or [])
                locs = {s.get("location") for s in now}
                kept = {k: v for k, v in by_source.items() if k in locs}
                self._xmltv_store(xmltvsources.touch(now, loc, len(channels), count),
                                  kept, xmltvsources.all_channels(kept, now))
                new, matched, unmatched = matches
                changed = False
                for c in self.db.channels:
                    cid = new.get(c.key)
                    if cid is not None and c.is_iptv and not c.xmltv_manual and \
                            not c.tvh_server and c.xmltv_id != cid:
                        c.xmltv_id, changed = cid, True
                if changed:
                    self.db.save()
                summary["total"] += count
                summary["matched"], summary["unmatched"] = matched, unmatched
                self.epg.relink()
                self.epg.notify()
                self.epg.save_async()
            self.run_sliced(steps(), stored)
            return False

        def finish_all():
            self._xmltv_busy = False
            release_gc()
            msg = _("XMLTV: {n} programmes loaded, {matched} IPTV channels matched").format(
                n=summary["total"], matched=summary["matched"] or 0)
            if summary["unmatched"]:
                msg += _(", {unmatched} without guide (Preferences ▸ EPG ▸ Match IPTV Channels)").format(
                    unmatched=summary["unmatched"])
            if summary["errors"]:
                msg += " (" + "; ".join(summary["errors"]) + ")"
            if self.window is not None and (not quiet or summary["errors"] or summary["total"]):
                self.window.set_status(msg)
            if done:
                done(msg)

        start(0)
        return True

    def _save_settings(self):
        try:
            self.settings.save()
        except OSError:
            pass

    def _xmltv_store(self, sources, by_source=None, guide=None):
        """Remember the state of the XMLTV sources (and the guide channels)."""
        from . import xmltvmatch, xmltvsources
        self.settings["xmltv_sources"] = sources
        try:
            self.settings.save()
            if by_source is not None:
                xmltvsources.save_channels(by_source)
            if guide is not None:
                xmltvmatch.save_channels(guide)
        except OSError:
            pass

    def rematch_xmltv(self, done=None):
        """Match the IPTV channels to the guide channels again (the link of
        a guide to an IPTV list changed), in a thread with a low priority.
        *done(matched, unmatched)* runs on the main thread afterwards."""
        from . import xmltvmatch, xmltvsources
        infos = xmltvmatch.channel_infos(self.db.channels)
        sources = list(self.settings.get("xmltv_sources") or [])
        iptv = list(self.settings.get("iptv_sources") or [])

        def work():
            lower_priority()
            res = ({}, 0, 0)
            try:
                by_source = xmltvsources.load_channels()
                guide = xmltvsources.all_channels(by_source, sources)
                own = xmltvsources.own_guides(by_source, sources, iptv)
                res = xmltvmatch.match_all(infos, guide, own=own)
            finally:
                GLib.idle_add(apply, res)

        def apply(res):
            new, matched, unmatched = res
            changed = False
            for c in self.db.channels:
                cid = new.get(c.key)
                if cid is not None and c.is_iptv and not c.xmltv_manual and \
                        not c.tvh_server and c.xmltv_id != cid:
                    c.xmltv_id, changed = cid, True
            if changed:
                self.db.save()
                self.epg.relink()
                self.epg.notify()
            if done:
                done(matched, unmatched)
            return False

        threading.Thread(target=work, daemon=True, name="xmltv-match").start()

    def remove_xmltv_source(self, location, done=None):
        """Forget the guide at *location*, with the programmes only it had.
        The source leaves the list at once; reading the guide channels of
        the other sources, writing them and matching the IPTV channels that
        lose their guide run in a thread with a low priority, and the
        programmes leave the guide in small slices, so the window stays
        responsive (with thousands of IPTV channels this took minutes on
        the main loop). *done(count)* runs on the main thread afterwards
        with the number of guide channels that went."""
        from . import xmltvmatch, xmltvsources
        self.settings["xmltv_sources"] = xmltvsources.forget(
            list(self.settings.get("xmltv_sources") or []), location)
        self._save_settings()
        infos = xmltvmatch.channel_infos(self.db.channels)
        iptv = list(self.settings.get("iptv_sources") or [])

        def work():
            lower_priority()
            gone, new = [], {}
            try:
                with self._xmltv_remove_lock:   # removals one after the other
                    # the list as it is now: another source may have gone meanwhile
                    sources = list(self.settings.get("xmltv_sources") or [])
                    by_source, guide, gone = xmltvsources.removal(
                        xmltvsources.load_channels(), sources, location)
                    try:
                        xmltvsources.save_channels(by_source)
                        xmltvmatch.save_channels(guide)
                    except OSError:
                        pass
                    own = xmltvsources.own_guides(by_source, sources, iptv)
                    new = xmltvmatch.rematch(infos, guide, gone, own)
            finally:
                GLib.idle_add(apply, gone, new)

        def apply(gone, new):
            def steps():
                for cid in gone:
                    self.epg.drop("xmltv:" + cid, "xmltv")
                    yield
            self.run_sliced(steps(), lambda: finish(gone, new))
            return False

        def finish(gone, new):
            lost = set(gone)
            changed = False
            for c in self.db.channels:
                # IPTV channels matched to a guide channel that is gone get
                # another one or none, unless the user chose it by hand
                if c.key in new and c.xmltv_id in lost and c.is_iptv and \
                        not c.xmltv_manual and not c.tvh_server:
                    c.xmltv_id, changed = new[c.key], True
            if changed:
                self.db.save()
            self.epg.relink()
            self.epg.notify()
            self.epg.save_async()
            if done:
                done(len(gone))

        threading.Thread(target=work, daemon=True, name="xmltv-remove").start()

    # -- Tvheadend ---------------------------------------------------------------
    def refresh_tvheadend_lists(self, done=None):
        """Fetch the channel lists of the Tvheadend servers that are due (see
        tvheadend.lists_due) in the background; *done()* runs afterwards on
        the main thread, also when nothing was due."""
        from . import __version__, tvheadend
        due = tvheadend.lists_due(self.settings, __version__)
        if not due:
            if done:
                done()
            return

        def work():
            results, failed = [], False
            for src in due:
                try:
                    results.append((src, tvheadend.load_channels(
                        src.get("location", ""), src.get("user", ""),
                        src.get("password", ""), src.get("root", ""))))
                except tvheadend.TvheadendError:
                    failed = True        # offline: tried again at the next start
            GLib.idle_add(self._apply_tvheadend_lists, results, failed, done)
        threading.Thread(target=work, daemon=True).start()

    def _apply_tvheadend_lists(self, results, failed, done):
        from . import __version__, tvheadend
        if results:
            self.settings["iptv_sources"] = tvheadend.apply_lists(
                self.db, list(self.settings.get("iptv_sources") or []), results)
            self.db.save()
            if self.window is not None:
                self.window.reload_channels()
        if not failed:
            self.settings["tvh_lists_version"] = __version__
        try:
            self.settings.save()
        except OSError:
            pass
        if done:
            done()
        return False

    def update_tvheadend_guide(self, done=None):
        """Load the XMLTV guide of every Tvheadend server in the background.
        *done(message)* runs on the main thread when all are loaded."""
        from . import tvheadend
        srcs = tvheadend.servers(self.settings)
        if not srcs or self._tvh_busy:
            return False
        self._tvh_busy = True
        language = self.settings.get("epg_language", "")

        def work():
            lower_priority()
            results = []
            for src in srcs:
                base = src.get("location", "")
                try:
                    channels, items = tvheadend.load_guide(
                        base, src.get("user", ""), src.get("password", ""), language)
                    results.append((base, channels, items, ""))
                except Exception as e:  # network and XML errors are reported to the user
                    results.append((base, {}, [], str(e)))
            GLib.idle_add(self._apply_tvheadend_guide, results, done)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _apply_tvheadend_guide(self, results, done=None):
        from . import tvheadend
        total, errors = 0, []
        grouped = {}
        for base, channels, items, error in results:
            if error:
                errors.append(error)
                continue
            for cid, ev in items:
                grouped.setdefault(cid, []).append(ev)
            tvheadend.match_guide(self.db.channels, base, channels)
            total += len(items)

        def steps():
            for cid, evs in grouped.items():
                self.epg.add_many("xmltv:" + cid, evs, "xmltv")
                yield

        def finish():
            self._tvh_busy = False
            self.db.save()
            self.epg.notify()
            self.epg.save_async()
            msg = _("Tvheadend: {n} programmes loaded").format(n=total)
            if errors:
                msg += " (" + "; ".join(errors) + ")"
            if self.window is not None:
                self.window.set_status(msg)
            if done:
                done(msg)
        self.run_sliced(steps(), finish)
        return False

    # -- plugin guide sources -----------------------------------------------------
    def _plugin_epg(self, source, first=False):
        """Fetch one plugin EPG source in the background; the programmes go into
        the guide as the source "plugin"."""
        channels = list(self.db.channels)

        def work():
            items = self.plugins.fetch_epg(source, channels)
            GLib.idle_add(self._apply_plugin_epg, items)
        threading.Thread(target=work, daemon=True, name=f"plugin-epg-{source[1]}").start()
        if first:
            GLib.timeout_add_seconds(source[3], self._plugin_epg, source)
            return False
        return True                     # again after the interval

    def _apply_plugin_epg(self, items):
        grouped = {}
        for key, ev in items:
            grouped.setdefault(key, []).append(ev)
        for key, evs in grouped.items():
            self.epg.add_many(key, evs, "plugin")
        if items:
            self._epg_dirty = True
        return False

    # -- RadioDNS ----------------------------------------------------------------
    def update_radiodns(self, done=None):
        """Match the radio channels to RadioDNS SPI stations and load their
        programme (today and tomorrow) in the background."""
        from . import radiodns
        if self._radiodns_busy or not self.settings.get("radiodns", True):
            return False
        radios = [c for c in self.db.channels if c.radio]
        if not radios:
            return False
        self._radiodns_busy = True
        hold_gc()
        servers = list(self.settings.get("radiodns_hosts") or [])
        use_list = bool(self.settings.get("radiodns_community", True))
        apis_off = list(self.settings.get("radio_apis_off") or [])

        def work():
            lower_priority()
            cache = radiodns.load_cache()
            try:
                # the community list from the repository; switched off, the
                # copy LinDVB ships with only says which servers are known
                listed = (radiodns.community_servers(cache) if use_list
                          else radiodns.bundled_servers())
                result = radiodns.update(radios, cache, servers,
                                         community=listed if use_list else (), known=listed)
                # stations without RadioDNS whose broadcaster has a programme
                # API of its own (lindvb.stationapis), shown as RadioDNS guides
                from . import stationapis
                matched, guides, logos, errors, new = result
                rest = [c for c in radios if c.key not in matched]
                more, more_guides, more_logos, more_errors = stationapis.update(
                    rest, cache, off=apis_off)
                result = ({**matched, **more}, {**guides, **more_guides}, {**logos, **more_logos},
                          errors + more_errors, new)
            except Exception as e:  # DNS, network and XML errors end in the status bar
                result = ({}, {}, {}, [str(e) or type(e).__name__], [])
            try:
                radiodns.save_cache(cache)
            except OSError:
                pass
            GLib.idle_add(self._apply_radiodns, result, done)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _apply_radiodns(self, result, done=None):
        from . import radiodns, stationapis
        matched, guides, logos, errors, new = result
        shared = set(self.settings.get("radiodns_shared") or [])
        self.radiodns_new = [e for e in new if e not in shared]
        changed = logos_changed = own_logos = False
        own = str(radiodns.LOGO_DIR)
        for c in self.db.channels:
            s = matched.get(c.key) if c.radio else None
            if s is None:
                continue
            if c.spi_id != s.ident:
                c.spi_id, changed = s.ident, True
            # the station's logo, unless the channel has one of its own: a
            # picon in the logo folder, or the logo its playlist names
            # (tvg-logo, downloaded by fetch_logos)
            logo = logos.get(s.ident, "")
            if c.logo_url:
                if c.logo.startswith(own):          # ours from before: make way
                    c.logo, changed, logos_changed, own_logos = "", True, True, True
            elif logo and c.logo != logo and (not c.logo or c.logo.startswith(own)
                                              or not os.path.exists(c.logo)):
                c.logo, changed, logos_changed = logo, True, True
        count = sum(len(events) for events in guides.values())

        def steps():
            for ident, events in guides.items():
                # a broadcaster's own API ranks after RadioDNS (epgmerge.LAST)
                src = "api" if ident.startswith(stationapis.HOST + "/") else "spi"
                self.epg.add_many("spi:" + ident, events, src)
                yield
        self.run_sliced(steps(), lambda: self._radiodns_stored(result, count, done))
        if changed:
            self.db.save()
        if logos_changed and self.window is not None:
            self.window.reload_channels()
        if self.window is not None:      # stations may have changed: look again
            self.window._song_poll.get("idents", {}).clear()
        if own_logos and self.window is not None:
            from .ui.iptv import fetch_logos
            fetch_logos(self)
        return False

    def _radiodns_stored(self, result, count, done=None):
        """The RadioDNS programmes are in the guide: store it, report."""
        _matched, guides, _logos, errors, _new = result
        self._radiodns_busy = False
        release_gc()
        if guides or not errors:
            # loaded: the next time in GUIDE_INTERVAL; an error (offline) or
            # LinDVB ended before this: again soon (lindvb.guidejobs)
            self.settings["radiodns_last"] = time.time()
            self._save_settings()
        self.epg.relink()
        self.epg.notify()
        self.epg.save_async()
        msg = _("RadioDNS: {n} programmes for {m} radio stations").format(
            n=count, m=sum(bool(e) for e in guides.values()))
        if errors and not guides:
            msg += " (" + "; ".join(errors[:3]) + ")"
        if self.radiodns_new:
            msg += " · " + _("New RadioDNS servers for the community list: {n} "
                             "(Preferences, EPG)").format(n=len(self.radiodns_new))
        if self.window is not None and (count or errors or self.radiodns_new):
            self.window.set_status(msg)
        if done:
            done(msg)

    def share_radiodns(self, parent=None, done=None):
        """Offer the new RadioDNS servers for the community list as a prepared
        e-mail to the project (the mail program, or the text to copy); nothing
        is sent by LinDVB itself. Shared servers are not offered again."""
        from . import radiodns
        from . import __version__
        new = list(self.radiodns_new)
        if not new:
            return
        address, subject, text = radiodns.share_mail(new, __version__)
        dlg = Gtk.AlertDialog(
            message=_("Share {n} RadioDNS servers with the community").format(n=len(new)),
            detail=_("Your e-mail program opens with a prepared message to {address}. "
                     "When you send it, the servers are checked and added to the community "
                     "list for everybody. LinDVB sends nothing by itself.\n\n"
                     "Without an e-mail program: copy the text and send it to that address "
                     "with the subject \"{subject}\".\n\n{servers}").format(
                         address=address, subject=subject, servers="\n".join(new)),
            buttons=[_("Cancel"), _("Copy text"), _("Open e-mail")],
            cancel_button=0, default_button=2)

        def answered(d, res):
            try:
                choice = d.choose_finish(res)
            except GLib.Error:
                return
            if choice == 1:
                from gi.repository import Gdk
                display = parent.get_display() if parent is not None else Gdk.Display.get_default()
                display.get_clipboard().set(f"{address}\n{subject}\n\n{text}")
            elif choice == 2:
                Gtk.UriLauncher.new(radiodns.mailto(address, subject, text)).launch(parent, None, None)
            else:
                return
            shared = list(self.settings.get("radiodns_shared") or [])
            self.settings["radiodns_shared"] = list(dict.fromkeys(shared + new))
            self.settings.save()
            self.radiodns_new = [e for e in self.radiodns_new if e not in new]
            if done:
                done()
        dlg.choose(parent, None, answered)

    # -- DVB-I -----------------------------------------------------------------
    def dvbi_updater(self, block=None):
        from . import dvbi
        from .config import CACHE_DIR
        return dvbi.Updater(self.settings, CACHE_DIR / "dvbi", CACHE_DIR / "dvbi" / "logos",
                            block=block)

    def _dvbi_check(self):
        """The DVB-I service lists, daily; their content guide is loaded with
        the other internet guides (lindvb.guidejobs)."""
        self.dvbi_next()
        GLib.timeout_add_seconds(3600, self._dvbi_check)
        return False

    def dvbi_next(self):
        """Update the next DVB-I list whose daily check is due: the country's
        list first, then the added lists one after the other."""
        from . import dvbi
        if self._dvbi_busy:
            return False
        if dvbi.update_due(self.settings):
            return self.update_dvbi(done=lambda *_a: self._dvbi_chain())
        due = dvbi.due_lists(self.settings)
        if due:
            return self.update_dvbi(block=due[0]["id"], done=lambda *_a: self._dvbi_chain())
        return False

    def _dvbi_chain(self):
        GLib.timeout_add_seconds(2, lambda: (self.dvbi_next(), False)[1])

    def update_dvbi_guide(self, done=None):
        """Load the DVB-I content guide of all DVB-I channels in the
        background (IT-6: now/next, today and 7 days ahead)."""
        from concurrent.futures import ThreadPoolExecutor
        from . import contentguide
        if self._guide_busy or not self.settings.get("dvbi_guide", True) or \
                not self.settings.get("dvbi_privacy_ack"):
            return False
        sources = contentguide.sources_for(self.db.channels)
        if not sources:
            return False
        self._guide_busy = True
        hold_gc()

        def load(src, **kw):
            lower_priority()
            return contentguide.load_guide(src, **kw)

        def work():
            # now/next of all channels first, so the list shows them quickly;
            # two servers at a time (it is read and parsed here too)
            with ThreadPoolExecutor(2) as pool:
                first = list(pool.map(lambda s: load(s, days=False), sources))
            GLib.idle_add(add, sources, first, False)
            with ThreadPoolExecutor(2) as pool:
                full = list(pool.map(lambda s: load(s, details=False), sources))
            GLib.idle_add(add, sources, full, True)

        def add(srcs, results, last):
            count = sum(len(events) for events, _errors in results)
            with_guide = sum(bool(events) for events, _errors in results)
            failed = sum(bool(errors and not events) for events, errors in results)

            def steps():
                for src, (events, _errors) in zip(srcs, results):
                    self.epg.add_many(src.key, events, "dvbi")
                    yield
            self.run_sliced(steps(), lambda: added(count, with_guide, failed, last))
            return False

        def added(count, with_guide, failed, last):
            self.epg.notify()
            if last:
                self._guide_busy = False
                release_gc()
                if with_guide or not failed:
                    self.settings["dvbi_guide_last"] = time.time()
                    self._save_settings()
                self.epg.save_async()
                msg = f"DVB-I guide: {count} programmes for {with_guide} channels"
                if failed:
                    msg += f", {failed} guide servers did not answer"
                if self.window:
                    self.window.set_status(msg)
                if done:
                    done(msg)
            return False

        threading.Thread(target=work, daemon=True).start()
        return True

    def update_dvbi(self, force=False, region=None, done=None, block=None):
        """Load the DVB-I service list in the background and update the
        channel list. *block*: the id of an added list (lindvb.dvbi.own_lists),
        None the country's list. *done(result, message)* runs on the main
        thread."""
        from . import dvbi
        own = dvbi.own_list(self.settings, block) if block else None
        if self._dvbi_busy or (own is None if block else not self.settings.get("dvbi_list_url")):
            return False
        self._dvbi_busy = True
        updater = self.dvbi_updater(own)
        scanned = [c for c in self.db.channels if not c.dvbi_id]
        if self.window:
            self.window.set_status(_("DVB-I: loading the service list…"))

        def work():
            try:
                res = updater.run(scanned, force=force, region=region)
            except Exception as e:  # report unexpected errors instead of dying in the thread
                from .dvbi import UpdateResult
                res = UpdateResult(error=str(e))
            GLib.idle_add(finish, res)

        def finish(res):
            self._dvbi_busy = False
            msg = updater.apply(res, self.db)
            self.settings.save()
            if res.changed:
                self.db.save()
                if self.window:
                    self.window.reload_channels()
                GLib.timeout_add_seconds(2, lambda: (self.update_dvbi_guide(), False)[1])
            if self.window:
                self.window.set_status(msg)
            if done:
                done(res, msg)
            return False

        threading.Thread(target=work, daemon=True).start()
        return True

    def show_dvbi_setup(self):
        self.show_prefs("internet")

    def web_search(self, text, parent):
        urls = self.settings["epg_search_urls"]
        if not urls:
            return
        pop = Gtk.Window(title=_("Search the web"), transient_for=parent, modal=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_start=12,
                      margin_end=12, margin_top=12, margin_bottom=12)
        for name, tmpl in urls:
            b = Gtk.Button(label=name)
            uri = tmpl.replace("{q}", urllib.parse.quote(text))
            b.connect("clicked", lambda _b, u=uri: (Gtk.UriLauncher.new(u).launch(parent, None, None),
                                                   pop.close()))
            box.append(b)
        pop.set_child(box)
        pop.present()

    # -- windows ---------------------------------------------------------------
    @staticmethod
    def present_one(cls, make, reuse=None):
        """Each of these windows is open once: bring the open window of *cls*
        to the front, else open one with *make()*. *reuse(window)* hands what
        was asked for (a channel, a page) to the window already open."""
        for w in Gtk.Window.list_toplevels():
            if type(w) is cls:
                if reuse is not None:
                    reuse(w)
                w.present()
                return w
        w = make()
        w.present()
        return w

    def show_epg(self, channel=None):
        from .ui.epg import EPGWindow
        return self.present_one(EPGWindow, lambda: EPGWindow(self, self.window, channel),
                                lambda w: channel is not None and w.show_channel(channel))

    def show_timers(self, timer=None):
        from .ui.timers import TimersWindow
        win = self.present_one(TimersWindow, lambda: TimersWindow(self, self.window))
        if timer is not None:
            win.select(timer)
        return win

    def show_scan(self):
        from .ui.scan import ScanWindow
        return self.present_one(ScanWindow, lambda: ScanWindow(self, self.window))

    def show_tune(self):
        from .ui.tune import TuneWindow
        return self.present_one(TuneWindow, lambda: TuneWindow(self, self.window))

    def show_xmltv_match(self):
        from .ui.xmltvmatch import XMLTVMatchWindow
        return self.present_one(XMLTVMatchWindow, lambda: XMLTVMatchWindow(self, self.window))

    def show_prefs(self, page=None):
        """Open the preferences, on *page* ("tuner", "internet", "epg", ...) if given."""
        from .ui.dialogs import PrefsWindow
        return self.present_one(PrefsWindow, lambda: PrefsWindow(self, self.window, page),
                                lambda w: page and w.show_page(page))

    def show_editor(self, channel=None, fav_list=None, filter_key=None):
        """The channel editor; *fav_list* picks the favourites list it shows,
        *filter_key* the filter of its list (EditorWindow.FILTERS)."""
        from .ui.dialogs import EditorWindow
        return self.present_one(
            EditorWindow, lambda: EditorWindow(self, self.window, channel, fav_list, filter_key),
            lambda w: w.show_request(channel, fav_list, filter_key))

    def show_favourites(self):
        """The window to create, rename, delete and reorder favourites lists."""
        from .ui.favourites import FavouritesWindow
        return self.present_one(FavouritesWindow, lambda: FavouritesWindow(self, self.window))

    def favourites_changed(self, remap=None, keep_list=False):
        """Save the favourites lists and show the change in the channel list.
        *remap* maps old list indexes to new ones (None: deleted) after lists
        were moved or deleted, so the list chosen stays chosen. *keep_list*:
        only the channels of the lists changed, the channel list keeps its
        place (see MainWindow.favourites_changed)."""
        if remap:
            last = self.settings.get("fav_last", 0)
            if last in remap:
                self.settings["fav_last"] = remap[last] or 0
        self.favs.sync()
        try:
            self.favs.save()
        except OSError as e:
            if self.window:
                self.window.set_status(str(e))
        if self.window:
            self.window.favourites_changed(keep_list)

    def show_analysis(self, channel=None):
        """The channel analysis window (right click on a channel)."""
        from .ui.analysis import open_analysis
        channel = channel or (self.window.current if self.window else None)
        if channel is not None:
            open_analysis(self, channel)

    def show_spectrum(self):
        """The spectrum of a free tuner (lindvb.ui.spectrum)."""
        from .ui.spectrum import open_spectrum
        return open_spectrum(self)

    def show_alignment(self, channel=None):
        """The dish alignment aid for the channel on screen (over its analysis)."""
        from .ui.analysis import AlignWindow, open_analysis
        channel = channel or (self.window.current if self.window else None)
        if channel is None:
            if self.window is not None:
                self.window.set_status(_("Tune to a channel of the satellite or transmitter first."))
            return None
        w = AlignWindow(open_analysis(self, channel))
        w.present()
        return w

    def show_reception_log(self, channel_name=None):
        from .ui.receptionlog import open_reception_log
        return open_reception_log(self, channel_name)

    def show_stats(self):
        from .ui.dialogs import StatsWindow
        return self.present_one(StatsWindow, lambda: StatsWindow(self, self.window))

    # -- CI module menu ---------------------------------------------------------
    def _watch_cam(self):
        """Open the CAM menu window when the module asks something by itself
        (a PIN prompt or a message while tuning)."""
        from . import en50221
        app = self

        class Popup(en50221.CIListener):
            def ci_menu(self, stack, menu):
                GLib.idle_add(app._cam_popup, "show_menu", menu)

            def ci_enquiry(self, stack, enquiry):
                GLib.idle_add(app._cam_popup, "show_enquiry", enquiry)

        dev = en50221.shared_device(self.settings)
        dev.listeners.append(Popup())
        dev.open()

    def _cam_popup(self, method, obj):
        if self._cam_window is None and self.window is not None:
            win = self.show_cam_menu()
            getattr(win, method)(obj)
        return False

    def show_cam_menu(self):
        from .ui.cam import CamMenuWindow
        if self._cam_window is None:
            self._cam_window = CamMenuWindow(self, self.window)
            self._cam_window.connect("close-request", self._cam_closed)
        self._cam_window.present()
        return self._cam_window

    def _cam_closed(self, *_):
        self._cam_window = None
        return False

    def show_plugins(self):
        from .ui.dialogs import PluginsWindow
        return self.present_one(PluginsWindow, lambda: PluginsWindow(self, self.window))

    def show_teletext(self, capture, channel):
        from .ui.teletext import TeletextWindow
        win = self._teletext_window
        if win is not None and (win.capture is not capture or win.channel is not channel):
            win.close()             # opened for a channel no longer playing
            win = None
        if win is None:
            win = TeletextWindow(self, self.window, capture, channel)
            win.connect("close-request", self._teletext_closed)
            self._teletext_window = win
        win.present()

    def _teletext_closed(self, win):
        if self._teletext_window is win:
            self._teletext_window = None
        return False


def main():
    if "--self-check" in sys.argv[1:]:   # CI package test, see selfcheck.py
        from . import selfcheck
        return selfcheck.run()
    if "--va-test" in sys.argv[1:]:      # graphics buffers without LinDVB, see vatest.py
        from . import vatest
        return vatest.run()
    from . import fdlimit, fonts, renderer, watchdog
    from .config import CACHE_DIR
    # before the first window: GTK 4.14 draws no icons in virtual machines
    renderer.choose((Gtk.get_major_version(), Gtk.get_minor_version()))
    fonts.register()                # Jost and Josefin Sans for the visualisations
    fdlimit.raise_limit()           # safety net for buffers held below LinDVB, see fdlimit
    # a busy background thread gives the interpreter lock back after 1 ms, not
    # 5: each call of the main loop into GTK or GStreamer waits that long
    sys.setswitchinterval(0.001)
    watchdog.start(CACHE_DIR / "hang.log")
    app = LinDVBApp()
    quit_on_signals(app)
    return app.run(sys.argv)


def quit_on_signals(app, grace=10.0):
    """End LinDVB the normal way on SIGTERM (logout, shutdown, kill) and
    SIGHUP (its terminal closed): do_shutdown stops the captures and removes
    their timeshift buffers, which take up to several gigabytes each and
    stayed on the disk when LinDVB was simply killed. Should the shutdown
    hang (a pipeline that does not stop), a thread removes the buffers after
    *grace* seconds and ends LinDVB. SIGINT (Ctrl+C) is PyGObject's: it quits
    the same way."""
    import signal

    def last_resort(signum):
        time.sleep(grace)
        tuners = getattr(app, "tuners", None)
        for cap in list(getattr(tuners, "captures", {}).values()):
            cap.store.cleanup()
        os._exit(128 + signum)

    def on_signal(signum):
        from . import debuglog
        debuglog.log(f"signal {signum}: quitting")
        if not getattr(app, "_quitting", False):
            app._quitting = True
            threading.Thread(target=last_resort, args=(signum,), daemon=True,
                             name="quit-on-signal").start()
            app.quit()
        return GLib.SOURCE_CONTINUE

    for sig in (signal.SIGTERM, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, on_signal, sig)
