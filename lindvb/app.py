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
from .epg import EPGStore, apply_timezone, read_xmltv  # noqa: E402
from .plugins import PluginManager  # noqa: E402
from .recorder import TimerManager  # noqa: E402
from .tuner import TunerManager  # noqa: E402
from . import i18n  # noqa: E402
from .i18n import _  # noqa: E402


GUIDE_INTERVAL = 6 * 3600         # DVB-I content guide refresh
PLUGIN_EPG_DELAY = 25             # s after the start: the plugins' guide sources


class LinDVBApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_OPEN |
                         Gio.ApplicationFlags.NON_UNIQUE)
        self.window = None
        self.add_main_option("import", ord("i"), GLib.OptionFlags.NONE, GLib.OptionArg.FILENAME_ARRAY,
                             _("Import a channel list (dvbv5, VDR, lamedb, M3U, CSV, DVBViewer .ini)"), "FILE")
        self.add_main_option("channel", ord("c"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             _("Start with this channel (name or number)"), "NAME")
        self._start_channel = None
        self._epg_dirty = False
        self._plugins_checked = False

    def do_handle_local_options(self, options):
        opts = options.end().unpack()
        Gst.init(None)
        self.settings = Settings()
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
        # the licence of a Widevine-protected channel, looked up by its address
        from . import widevine
        widevine.set_lookup(self._drm_license)
        from . import dvbi_countries
        if dvbi_countries.label_old_channels(self.settings, self.db.channels):
            self.db.save()
        for path in opts.get("import", []):
            path = path.decode() if isinstance(path, bytes) else path
            if not os.path.isabs(path) and os.environ.get("LINDVB_ORIG_CWD"):
                path = os.path.join(os.environ["LINDVB_ORIG_CWD"], path)   # AppImage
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
            print(f"{path}: {added} added, {updated} updated")
            self.db.save()
        from .favourites import FavouriteLists
        from .listfilter import migrate
        migrate(self.settings, self.db.channels)
        self.favs = FavouriteLists(self.db)
        self._start_channel = opts.get("channel")
        return -1

    def _drm_license(self, url):
        """The Widevine licence spec of the channel playing *url* (lindvb.widevine)."""
        for c in list(self.db.channels):
            if c.url == url and c.drm_license:
                return c.drm_license
        return ""

    def do_startup(self):
        Gtk.Application.do_startup(self)
        apply_timezone(self.settings)
        self.epg = EPGStore(persist=self.settings.get("epg_save", True))
        self.epg.linker = self._epg_links
        self.apply_epg_priority()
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
        # radio stations: their RadioDNS guide at the start and every few hours
        self._radiodns_busy = False
        self.radiodns_new = []      # working servers not on the community list (to share)
        GLib.timeout_add_seconds(30, self._radiodns_check)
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

    def do_activate(self):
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
        if self._start_channel:
            s = self._start_channel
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
        self.plugins.emit("shutdown")
        from . import en50221
        en50221.close_all()
        if self.window:
            self.window.settings.save()
        self.timers.stop_all()
        for session in list(self.analysis_sessions):
            session.stop()
        self.reception.shutdown()
        self.tuners.shutdown()
        self.epg.save()
        Gtk.Application.do_shutdown(self)

    # -- EPG -------------------------------------------------------------------
    def on_eit(self, _cap, key, events):
        for ev in events:
            self.epg.add(key, ev, "eit")
        self._epg_dirty = True

    def on_provider_epg(self, _cap, key, events):
        for ev in events:
            self.epg.add(key, ev, "provider")
        self._epg_dirty = True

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
        """Channel lists without transport stream ids (older scans) learn it from
        the PAT, so the DVB guide (keyed by tsid:sid) finds its channels."""
        if cap.channel.tvh_server:
            # a Tvheadend stream: the capture kept the service's ids on the
            # channel; its broadcast guide now links to the server's guide
            self.db.save()
            self.epg.relink()
            self._epg_dirty = True
            return
        mux = cap.channel.mux_key
        changed = False
        for c in self.db.channels:
            if not c.tsid and not c.is_iptv and c.mux_key == mux:
                c.tsid = tsid
                changed = True
        if changed:
            self.db.save()
            self._epg_dirty = True

    def on_ait_pid(self, cap, pid):
        """HbbTV: remember the AIT PID from the PMT, so the next tuning to the
        channel filters it from the start."""
        key = cap.channel.key
        for c in self.db.channels:
            if c.key == key and c.ait_pid != pid:
                c.ait_pid = pid
                self.db.save()
                break

    def _flush_epg(self):
        if self._epg_dirty:
            self._epg_dirty = False
            self.epg.notify()
        return True

    def update_xmltv(self, locations=None, done=None):
        """Load the internet guides (Preferences ▸ EPG ▸ XMLTV sources) in the
        background: all of them and the Tvheadend guides, or only those at
        *locations*. *done(message)* runs on the main thread afterwards."""
        from . import tvheadend, xmltvsources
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
        if self.window is not None:
            self.window.set_status(_("Downloading XMLTV guide…"))
        language = self.settings.get("epg_language", "")

        def work():
            results = []
            for src in srcs:
                try:
                    channels, items = read_xmltv(xmltvsources.fetch(src), language)
                    results.append((src, channels, items, ""))
                except Exception as e:  # network, file and XML errors are reported to the user
                    results.append((src, {}, [], str(e) or type(e).__name__))
            GLib.idle_add(self._apply_xmltv, results, done)
        threading.Thread(target=work, daemon=True).start()
        return True

    def _apply_xmltv(self, results, done=None):
        from . import xmltvmatch, xmltvsources
        by_source = xmltvsources.load_channels()
        sources = list(self.settings.get("xmltv_sources") or [])
        total, errors = 0, []
        for src, channels, items, error in results:
            loc = src.get("location", "")
            if not xmltvsources.find(sources, loc):
                continue                    # removed while it was loading
            if error:
                errors.append(f"{src.get('name', loc)}: {error}")
                sources = xmltvsources.touch(sources, loc, 0, 0, error=error)
                continue
            for cid, ev in items:
                self.epg.add("xmltv:" + cid, ev, "xmltv")
            by_source[loc] = channels
            sources = xmltvsources.touch(sources, loc, len(channels), len(items))
            total += len(items)
        self.settings["xmltv_sources"] = sources
        try:
            self.settings.save()
            xmltvsources.save_channels(by_source)
        except OSError:
            pass
        guide = xmltvsources.all_channels(by_source, sources)
        xmltvmatch.save_channels(guide)
        matched, unmatched = xmltvmatch.auto_match(self.db.channels, guide)
        self.db.save()
        self.epg.relink()
        self.epg.notify()
        self.epg.save()
        msg = _("XMLTV: {n} programmes loaded, {matched} IPTV channels matched").format(
            n=total, matched=matched)
        if unmatched:
            msg += _(", {unmatched} without guide (Preferences ▸ EPG ▸ Match IPTV Channels)").format(unmatched=unmatched)
        if errors:
            msg += " (" + "; ".join(errors) + ")"
        if self.window is not None:
            self.window.set_status(msg)
        if done:
            done(msg)
        return False

    def remove_xmltv_source(self, location):
        """Forget the guide at *location*, with the programmes only it had."""
        from . import xmltvmatch, xmltvsources
        by_source = xmltvsources.load_channels()
        sources = list(self.settings.get("xmltv_sources") or [])
        gone = xmltvsources.orphaned(by_source, sources, location)
        for cid in gone:
            self.epg.drop("xmltv:" + cid, "xmltv")
        by_source.pop(location, None)
        sources = xmltvsources.forget(sources, location)
        self.settings["xmltv_sources"] = sources
        try:
            self.settings.save()
            xmltvsources.save_channels(by_source)
        except OSError:
            pass
        guide = xmltvsources.all_channels(by_source, sources)
        xmltvmatch.save_channels(guide)
        # IPTV channels matched to a guide channel that is gone lose the match,
        # unless the user chose it by hand
        ids = set(guide)
        for c in self.db.channels:
            if c.is_iptv and c.xmltv_id in gone and c.xmltv_id not in ids and \
                    not c.xmltv_manual and not c.tvh_server:
                c.xmltv_id = ""
        if guide:
            xmltvmatch.auto_match(self.db.channels, guide)
        self.db.save()
        self.epg.relink()
        self.epg.notify()
        self.epg.save()
        return len(gone)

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
        self._tvh_busy = False
        total, errors = 0, []
        for base, channels, items, error in results:
            if error:
                errors.append(error)
                continue
            for cid, ev in items:
                self.epg.add("xmltv:" + cid, ev, "xmltv")
            tvheadend.match_guide(self.db.channels, base, channels)
            total += len(items)
        self.db.save()
        self.epg.notify()
        self.epg.save()
        msg = _("Tvheadend: {n} programmes loaded").format(n=total)
        if errors:
            msg += " (" + "; ".join(errors) + ")"
        if self.window is not None:
            self.window.set_status(msg)
        if done:
            done(msg)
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
        for key, ev in items:
            self.epg.add(key, ev, "plugin")
        if items:
            self._epg_dirty = True
        return False

    # -- RadioDNS ----------------------------------------------------------------
    def _radiodns_check(self):
        import time
        if time.time() - float(self.settings.get("radiodns_last") or 0) >= GUIDE_INTERVAL:
            self.update_radiodns()
        GLib.timeout_add_seconds(3600, self._radiodns_check)
        return False

    def update_radiodns(self, done=None):
        """Match the radio channels to RadioDNS SPI stations and load their
        programme (today and tomorrow) in the background."""
        import time
        from . import radiodns
        if self._radiodns_busy or not self.settings.get("radiodns", True):
            return False
        radios = [c for c in self.db.channels if c.radio]
        if not radios:
            return False
        self._radiodns_busy = True
        self.settings["radiodns_last"] = time.time()
        servers = list(self.settings.get("radiodns_hosts") or [])
        use_list = bool(self.settings.get("radiodns_community", True))
        apis_off = list(self.settings.get("radio_apis_off") or [])

        def work():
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
        self._radiodns_busy = False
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
        count = 0
        for ident, events in guides.items():
            # a broadcaster's own API ranks after RadioDNS (epgmerge.LAST)
            src = "api" if ident.startswith(stationapis.HOST + "/") else "spi"
            for ev in events:
                self.epg.add("spi:" + ident, ev, src)
            count += len(events)
        if changed:
            self.db.save()
        if logos_changed and self.window is not None:
            self.window.reload_channels()
        if self.window is not None:      # stations may have changed: look again
            self.window._song_poll.get("idents", {}).clear()
        if own_logos and self.window is not None:
            from .ui.iptv import fetch_logos
            fetch_logos(self)
        self.epg.relink()
        self.epg.notify()
        self.epg.save()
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
        return False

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
        import time
        if not self.dvbi_next():
            if time.time() - float(self.settings.get("dvbi_guide_last") or 0) >= GUIDE_INTERVAL:
                self.update_dvbi_guide()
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
        import time
        from concurrent.futures import ThreadPoolExecutor
        from . import contentguide
        if self._guide_busy or not self.settings.get("dvbi_guide", True) or \
                not self.settings.get("dvbi_privacy_ack"):
            return False
        sources = contentguide.sources_for(self.db.channels)
        if not sources:
            return False
        self._guide_busy = True
        self.settings["dvbi_guide_last"] = time.time()

        def work():
            # now/next of all channels first, so the list shows them quickly
            with ThreadPoolExecutor(4) as pool:
                first = list(pool.map(lambda s: contentguide.load_guide(s, days=False), sources))
            GLib.idle_add(add, sources, first, False)
            with ThreadPoolExecutor(4) as pool:
                full = list(pool.map(lambda s: contentguide.load_guide(s, details=False), sources))
            GLib.idle_add(add, sources, full, True)

        def add(srcs, results, last):
            count, with_guide, failed = 0, 0, 0
            for src, (events, errors) in zip(srcs, results):
                for ev in events:
                    self.epg.add(src.key, ev, "dvbi")
                count += len(events)
                with_guide += bool(events)
                failed += bool(errors and not events)
            self.epg.notify()
            if last:
                self._guide_busy = False
                self.epg.save()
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
    def show_epg(self, channel=None):
        from .ui.epg import EPGWindow
        EPGWindow(self, self.window, channel).present()

    def show_timers(self, timer=None):
        from .ui.timers import TimersWindow
        win = TimersWindow(self, self.window)
        if timer is not None:
            win.select(timer)
        win.present()

    def show_scan(self):
        from .ui.scan import ScanWindow
        ScanWindow(self, self.window).present()

    def show_tune(self):
        from .ui.tune import TuneWindow
        TuneWindow(self, self.window).present()

    def show_xmltv_match(self):
        from .ui.xmltvmatch import XMLTVMatchWindow
        XMLTVMatchWindow(self, self.window).present()

    def show_prefs(self, page=None):
        """Open the preferences, on *page* ("tuner", "internet", "epg", ...) if given."""
        from .ui.dialogs import PrefsWindow
        PrefsWindow(self, self.window, page).present()

    def show_editor(self, channel=None, fav_list=None):
        """The channel editor; *fav_list* picks the favourites list it shows."""
        from .ui.dialogs import EditorWindow
        EditorWindow(self, self.window, channel, fav_list).present()

    def show_favourites(self):
        """The window to create, rename, delete and reorder favourites lists."""
        from .ui.favourites import FavouritesWindow
        FavouritesWindow(self, self.window).present()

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
        StatsWindow(self, self.window).present()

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
        PluginsWindow(self, self.window).present()

    def show_teletext(self, capture, channel):
        from .ui.dialogs import TeletextWindow
        TeletextWindow(self, self.window, capture, channel).present()


def main():
    if "--self-check" in sys.argv[1:]:   # CI package test, see selfcheck.py
        from . import selfcheck
        return selfcheck.run()
    if "--va-test" in sys.argv[1:]:      # graphics buffers without LinDVB, see vatest.py
        from . import vatest
        return vatest.run()
    from . import fdlimit, fonts, watchdog
    from .config import CACHE_DIR
    fonts.register()                # Jost and Josefin Sans for the visualisations
    fdlimit.raise_limit()           # safety net for buffers held below LinDVB, see fdlimit
    watchdog.start(CACHE_DIR / "hang.log")
    return LinDVBApp().run(sys.argv)
