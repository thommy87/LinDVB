# SPDX-License-Identifier: GPL-2.0-or-later
"""The "Programme guide" page of the preferences: saving, language, info on
channel change, time zone, XMLTV, the MediaHighway / Freesat transponders
(modelled on DVBViewer's EPG options) and, under "Advanced", the priority of
the EPG sources (lindvb.epgmerge)."""

import copy
import os
import time

from gi.repository import Gio, GLib, Gtk

from ..epg import apply_timezone
from ..epgmerge import DEFAULT_ORDER, SOURCE_LABELS, normalize_order
from ..epgsources import DEFAULT_PROVIDER_FREQS, LANGUAGES, PROVIDER_TYPES
from .. import xmltvsources
from .common import dropdown, fill, make_column_view, message, selected
from .favourites import ask_name
from ..i18n import _

POLS = ["h", "v"]
KINDS = list(PROVIDER_TYPES)


def _fmt_offset(minutes):
    sign = "+" if minutes >= 0 else "-"
    m = abs(int(minutes))
    return f"{sign}{m // 60:02d}:{m % 60:02d}"


class EPGPrefs:
    """Builds the EPG settings into a preferences page and saves them.

    *row(group, label, widget, hint)* and *group(page, heading)* are the
    preferences window's own helpers, so the page looks like the others.
    """

    def __init__(self, app, window, page, group, row):
        self.app = app
        self.window = window
        s = app.settings

        g = group(page)
        self.save_sw = row(g, _("Save EPG data"), Gtk.Switch(active=bool(s.get("epg_save", True))),
                           _("Keeps the guide on disk after LinDVB is closed."))
        self.info_spin = row(g, _("Show EPG info on channel change (s)"),
                             Gtk.SpinButton.new_with_range(0, 60, 1), _("0 = do not show it."))
        self.info_spin.set_value(int(s.get("epg_info_seconds", 4)))
        self.remind_spin = row(g, _("Remind before start (min)"),
                               Gtk.SpinButton.new_with_range(0, 60, 1),
                               _("Reminders set in the programme guide notify you this early."))
        self.remind_spin.set_value(int(s.get("reminder_minutes", 2)))
        codes = [c for c, _unused in LANGUAGES]
        cur = s.get("epg_language", "")
        if cur and cur not in codes:
            codes.append(cur)
        self._lang_codes = codes
        self.lang_dd = row(g, _("Preferred language"),
                           dropdown([dict(LANGUAGES).get(c, c) for c in codes],
                                    codes.index(cur) if cur in codes else 0),
                           _("Used when a programme is broadcast in several languages."))

        g = group(page, _("Time zone"))
        auto = bool(s.get("epg_tz_auto", True))
        self.tz_auto = row(g, _("Set time zone automatically"), Gtk.Switch(active=auto),
                           _("Off: use a fixed offset to GMT for the guide, timers and clock."))
        self.tz_spin = row(g, _("Offset to GMT"), Gtk.SpinButton.new_with_range(-12 * 60, 14 * 60, 15))
        self.tz_spin.set_value(int(s.get("epg_tz_offset", 60)))
        self.tz_spin.set_numeric(False)
        self.tz_spin.connect("output", self._tz_output)
        self.tz_spin.connect("input", self._tz_input)
        self.tz_spin.set_sensitive(not auto)
        self.tz_auto.connect("notify::active",
                             lambda sw, _p: self.tz_spin.set_sensitive(not sw.get_active()))

        page.append(Gtk.Label(label=_("Internet EPG (IPTV)"), xalign=0,
                              css_classes=["lv-section-title"], margin_top=4))
        self.xmltv = XMLTVSources(app, row)
        page.append(self.xmltv)
        g = group(page)
        self.radiodns_sw = row(
            g, _("Programme guide of radio stations (RadioDNS)"),
            Gtk.Switch(active=bool(s.get("radiodns", True))),
            _("Loads the programme of internet and DVB radio stations from the stations' own "
              "RadioDNS servers, refreshed every 6 hours. "
              "Matched stations also get the station's logo."))
        self._group, self._row, self._radio_win = group, row, None
        more = Gtk.Button(label=_("More settings…"), valign=Gtk.Align.CENTER)
        more.connect("clicked", lambda _b: self.show_radio_settings())
        row(g, _("RadioDNS servers and broadcaster data"), more,
            _("The community list and your own RadioDNS servers, sharing new servers, and "
              "the programme data some broadcasters publish themselves."))

        page.append(Gtk.Label(label=_("Ratings from the internet"), xalign=0,
                              css_classes=["lv-section-title"], margin_top=4))
        page.append(Gtk.Label(
            label=_("Films and series without a rating in the guide get one from these "
                    "databases, shown in the programme magazine. Each needs your own free "
                    "API key; without a key nothing is sent. They are asked in this order. "
                    "This product uses the TMDB API but is not endorsed or certified by TMDB."),
            xalign=0, wrap=True, css_classes=["lv-hint"]))
        g = group(page)
        self.ratings_sw = row(g, _("Look up ratings"),
                              Gtk.Switch(active=bool(s.get("ratings_online", True))),
                              _("Only the titles, years and episode numbers of films and series are sent."))
        self.rating_keys = {}
        for setting, label, hint in (
                ("rating_tmdb_key", _("TMDB API key"),
                 _("API key or read access token from themoviedb.org (Settings ▸ API).")),
                ("rating_tvdb_key", _("TheTVDB API key"),
                 _("Finds programmes by their title in many languages; the rating then "
                   "comes from TMDB or OMDb, so one of them needs a key too.")),
                ("rating_tvdb_pin", _("TheTVDB subscriber PIN"),
                 _("Only for a user-supported TheTVDB key.")),
                ("rating_omdb_key", _("OMDb API key"),
                 _("IMDb ratings from omdbapi.com (the free key allows 1000 requests a day)."))):
            entry = Gtk.PasswordEntry(show_peek_icon=True, valign=Gtk.Align.CENTER)
            entry.set_text(str(s.get(setting, "") or ""))
            self.rating_keys[setting] = row(g, label, entry, hint)

        page.append(Gtk.Label(label=_("MediaHighway / Freesat frequencies"), xalign=0,
                              css_classes=["lv-section-title"], margin_top=4))
        page.append(Gtk.Label(
            label=_("When a tuned channel is on one of these transponders, LinDVB also reads that "
                  "provider's EPG. Changes apply the next time a channel is tuned."),
            xalign=0, wrap=True, css_classes=["lv-hint"]))
        mh = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["lv-group"])
        add_row = Gtk.Box(spacing=6, margin_top=8)
        self.freq = Gtk.SpinButton.new_with_range(0, 13000, 1)
        self.freq.set_hexpand(True)
        self.freq.set_tooltip_text(_("Frequency (MHz)"))
        self.pol = dropdown([p.upper() for p in POLS])
        self.kind = dropdown([PROVIDER_TYPES[k] for k in KINDS])
        add = Gtk.Button(label=_("Add"))
        add.connect("clicked", lambda *_: self.on_add())
        for w in (self.freq, self.pol, self.kind, add):
            add_row.append(w)
        mh.append(add_row)
        cols = [(_("Frequency (MHz)"), lambda e: str(e[0]), True),
                (_("Polarisation"), lambda e: str(e[1]).upper(), False),
                (_("Type"), lambda e: PROVIDER_TYPES.get(e[2], e[2]), True)]
        self.view, self.store, self.sel = make_column_view(cols)
        sw = Gtk.ScrolledWindow(hexpand=True, min_content_height=130)
        sw.set_child(self.view)
        mh.append(sw)
        btns = Gtk.Box(spacing=6, halign=Gtk.Align.END, margin_bottom=8)
        for label, fn in ((_("Delete"), self.on_delete), (_("Defaults"), self.on_defaults)):
            b = Gtk.Button(label=label)
            b.connect("clicked", lambda _b, fn=fn: fn())
            btns.append(b)
        mh.append(btns)
        page.append(mh)
        self.entries = copy.deepcopy(s.get("epg_provider_freqs", DEFAULT_PROVIDER_FREQS))
        fill(self.store, self.entries)

        self.priority = SourcePriority(app, page, group, row)

    # -- helpers -----------------------------------------------------------------------
    def _tz_output(self, spin):
        spin.set_text(_fmt_offset(spin.get_value()))
        return True

    def _tz_input(self, spin):
        text = spin.get_text().strip()
        try:
            sign = -1 if text.startswith("-") else 1
            h, _, m = text.lstrip("+-").partition(":")
            return True, sign * (int(h or 0) * 60 + int(m or 0))
        except ValueError:
            return False, 0

    def on_add(self):
        freq = int(self.freq.get_value())
        if freq <= 0:
            message(self.window, _("Enter the transponder frequency in MHz."))
            return
        entry = [freq, POLS[self.pol.get_selected()], KINDS[self.kind.get_selected()]]
        if entry not in self.entries:
            self.entries.append(entry)
            fill(self.store, self.entries)

    def on_delete(self):
        e = selected(self.sel)
        if e in self.entries:
            self.entries.remove(e)
            fill(self.store, self.entries)

    def on_defaults(self):
        self.entries = copy.deepcopy(DEFAULT_PROVIDER_FREQS)
        fill(self.store, self.entries)

    # -- "More settings" of the radio guide ---------------------------------------
    def show_radio_settings(self):
        """The window with the RadioDNS servers and the broadcaster APIs; its
        settings are saved with the preferences."""
        if self._radio_win is not None:
            self._update_share()
            self._radio_win.present()
            return
        from .. import stationapis
        s, group, row = self.app.settings, self._group, self._row
        win = Gtk.Window(title=_("Programme guide of radio stations"), modal=True,
                         transient_for=self.window, default_width=620, default_height=640,
                         hide_on_close=True)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=16,
                       margin_bottom=16, margin_start=16, margin_end=16)
        g = group(page, _("RadioDNS"))
        self.radiodns_list_sw = row(
            g, _("Use the community list of RadioDNS servers"),
            Gtk.Switch(active=bool(s.get("radiodns_community", True))),
            _("A public list of working RadioDNS servers in the LinDVB repository on GitHub, "
              "downloaded once a day. Servers are checked every week; dead ones are removed. "
              "Off: only your own servers and those named by the streams' domains."))
        self.radiodns_hosts = Gtk.TextView(monospace=True, hexpand=True,
                                           wrap_mode=Gtk.WrapMode.NONE)
        self.radiodns_hosts.get_buffer().set_text("\n".join(s.get("radiodns_hosts") or []))
        hosts_sw = Gtk.ScrolledWindow(hexpand=True, min_content_height=80,
                                      min_content_width=260)
        hosts_sw.set_child(self.radiodns_hosts)
        row(g, _("Own RadioDNS servers"), hosts_sw,
            _("One per line: a server as host:port (port 80 = http), or the name of a "
              "RadioDNS provider, whose server is looked up in DNS. Internet streams carry no "
              "FM or DAB id to find their station's server by, so these servers are asked as "
              "well as the community list and the one the stream's domain names in DNS."))
        self.share_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self.share_btn.connect("clicked", lambda _b: self.on_share())
        row(g, _("Share with the community"), self.share_btn,
            _("When LinDVB finds a working RadioDNS server that is not on the community list "
              "yet, this prepares an e-mail to the LinDVB project (no account needed). After "
              "you send it, the server is checked and added to the list for everybody. "
              "Nothing is sent by itself."))
        self._update_share()

        g = group(page, _("Programme data of broadcasters"))
        page.insert_child_after(Gtk.Label(
            label=_("Broadcasters without RadioDNS whose own apps publish their programme, the "
                    "song on air and the station logos. Used for the radio stations RadioDNS "
                    "does not know."),
            xalign=0, wrap=True, css_classes=["lv-hint"]), g.get_prev_sibling())
        off = set(s.get("radio_apis_off") or [])
        self.api_checks = {}
        for p in stationapis.providers():
            chk = Gtk.CheckButton(active=p["id"] not in off, valign=Gtk.Align.CENTER)
            self.api_checks[p["id"]] = row(g, p.get("label") or p["id"], chk)

        close = Gtk.Button(label=_("Close"), halign=Gtk.Align.END)
        close.connect("clicked", lambda _b: win.close())
        page.append(close)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(page)
        win.set_child(sw)
        self._radio_win = win
        win.present()

    def _update_share(self):
        if not hasattr(self, "share_btn"):
            return
        new = list(getattr(self.app, "radiodns_new", []) or [])
        self.share_btn.set_label(_("Share ({n})…").format(n=len(new)) if new
                                 else _("No new servers"))
        self.share_btn.set_sensitive(bool(new))
        self.share_btn.set_tooltip_text("\n".join(new) or None)

    def on_share(self):
        self.app.share_radiodns(self.window, self._update_share)

    def save(self, s):
        """Write the page into settings *s* and apply it (the caller saves)."""
        s["epg_save"] = self.save_sw.get_active()
        s["epg_info_seconds"] = int(self.info_spin.get_value())
        s["reminder_minutes"] = int(self.remind_spin.get_value())
        s["epg_language"] = self._lang_codes[self.lang_dd.get_selected()]
        s["epg_tz_auto"] = self.tz_auto.get_active()
        s["epg_tz_offset"] = int(self.tz_spin.get_value())
        s["epg_provider_freqs"] = self.entries
        s["radiodns"] = self.radiodns_sw.get_active()
        s["ratings_online"] = self.ratings_sw.get_active()
        for setting, entry in self.rating_keys.items():
            s[setting] = entry.get_text().strip()
        if self._radio_win is not None:  # "More settings" was opened
            buf = self.radiodns_hosts.get_buffer()
            text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
            hosts = [h.strip() for h in text.replace(",", "\n").replace(";", "\n").split()
                     if h.strip()]
            s["radiodns_hosts"] = list(dict.fromkeys(hosts))
            s["radiodns_community"] = self.radiodns_list_sw.get_active()
            s["radio_apis_off"] = [pid for pid, chk in self.api_checks.items()
                                   if not chk.get_active()]
            self._radio_win.destroy()
            self._radio_win = None
        self.priority.save(s)

    def apply(self, s, before=None):
        """Apply the page after Preferences were saved. *before*: the settings
        as they were; only what changed is done again, because with a big
        guide (hundreds of thousands of programmes) relinking, redrawing and
        storing it, and loading the RadioDNS guide again, held the window
        for seconds at every OK (debug log of 13.12.: "not responding")."""
        def changed(*keys):
            return before is None or any(before.get(k) != s.get(k) for k in keys)
        apply_timezone(s)
        ratings = getattr(self.app, "ratings", None)
        if ratings is not None:
            ratings.configure(s)
        self.app.epg.persist = s["epg_save"]
        if changed("epg_priority_mode", "epg_priority_order", "epg_priority_channels"):
            self.app.apply_epg_priority()
        if changed("epg_save"):
            self.app.epg.save_async()
        if changed(*GUIDE_VIEW_KEYS, "ratings_online", *self.rating_keys):
            self.app.epg.notify()
        if s["radiodns"] and changed(*RADIODNS_KEYS):
            self.app.update_radiodns()


# settings that change what the guide shows (times, order of the sources)
GUIDE_VIEW_KEYS = ("epg_tz_auto", "epg_tz_offset", "epg_language", "epg_priority_mode",
                   "epg_priority_order", "epg_priority_channels")
# settings after which the RadioDNS guide is loaded again
RADIODNS_KEYS = ("radiodns", "radiodns_hosts", "radiodns_community", "radio_apis_off")


XMLTV_KINDS = {"url": _("Web address"), "file": _("File")}
XMLTV_PATTERNS = ("*.xml", "*.xml.gz", "*.xmltv", "*.gz")


def _xmltv_filters():
    store = Gio.ListStore.new(Gtk.FileFilter)
    guides = Gtk.FileFilter(name=_("XMLTV guides (.xml, .xml.gz)"))
    for p in XMLTV_PATTERNS:
        guides.add_pattern(p)
        guides.add_pattern(p.upper())
    store.append(guides)
    every = Gtk.FileFilter(name=_("All files"))
    every.add_pattern("*")
    store.append(every)
    return store


class XMLTVSources(Gtk.Box):
    """"Internet EPG (IPTV)": the XMLTV guides the user added, from web
    addresses and files, like the IPTV lists on the Internet page. Changes
    apply at once (they are not part of the page's Save)."""

    def __init__(self, app, row):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-group"])
        self.app = app
        self.append(Gtk.Label(
            label=_("Internet programme guides (XMLTV) for your IPTV channels, used in addition "
                    "to the broadcast EPG. Many playlists have a guide of their own; add as "
                    "many as you like."),
            xalign=0, wrap=True, css_classes=["lv-hint"], margin_top=8, margin_bottom=4))
        url_box = Gtk.Box(spacing=6, hexpand=True)
        self.url = Gtk.Entry(placeholder_text="https://…/epg.xml.gz", width_chars=28,
                             input_purpose=Gtk.InputPurpose.URL, hexpand=True)
        self.url.connect("activate", lambda *_: self._add_url())
        self.url_btn = Gtk.Button(label=_("Add"))
        self.url_btn.connect("clicked", lambda *_: self._add_url())
        url_box.append(self.url)
        url_box.append(self.url_btn)
        row(self, _("From a web address"), url_box,
            _("The address of an XMLTV guide (.xml or .xml.gz). It is loaded again with "
              "Update or with the menu entry Update Internet EPG (XMLTV)."), stacked=True)
        files = Gtk.Button(label=_("Add Files…"))
        files.connect("clicked", lambda *_: self._pick_files())
        row(self, _("From files"), files,
            _("XMLTV files (.xml or .xml.gz). Several files can be chosen at once."),
            stacked=True)

        self.append(Gtk.Label(label=_("Your guides"), xalign=0, css_classes=["heading"],
                              margin_top=10, margin_bottom=4))
        cols = [(_("Name"), lambda s: s.get("name", ""), False),
                (_("Type"), lambda s: XMLTV_KINDS.get(s.get("kind"), ""), False),
                (_("Source"), lambda s: s.get("location", ""), True),
                (_("Channels"), lambda s: str(s.get("channels", 0)), False),
                (_("Programmes"), lambda s: str(s.get("programmes", 0)), False),
                (_("IPTV list"), self._list_label, False),
                (_("Updated"), self._when, False)]
        self.view, self.store, self.sel = make_column_view(cols)
        sw = Gtk.ScrolledWindow(child=self.view, min_content_height=150,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(sw)
        btns = Gtk.Box(spacing=6, margin_top=6)
        self.update_btn = Gtk.Button(label=_("Update"))
        self.update_btn.set_tooltip_text(_("Load the guide again"))
        self.update_btn.connect("clicked", lambda *_: self._update())
        self.update_all_btn = Gtk.Button(label=_("Update All"))
        self.update_all_btn.connect("clicked", lambda *_: self._update(every=True))
        rename = Gtk.Button(label=_("Rename"))
        rename.connect("clicked", lambda *_: self._rename())
        self.remove_btn = Gtk.Button(label=_("Remove"))
        self.remove_btn.set_tooltip_text(_("Remove the guide and the programmes only it had"))
        self.remove_btn.connect("clicked", lambda *_: self._remove())
        for b in (self.update_btn, self.update_all_btn, rename, self.remove_btn):
            btns.append(b)
        spacer = Gtk.Box(hexpand=True)
        btns.append(spacer)
        match = Gtk.Button(label=_("Match IPTV Channels…"))
        match.set_tooltip_text(_("Check or fix which guide channel belongs to which M3U channel."))
        match.connect("clicked", lambda *_: app.show_xmltv_match())
        btns.append(match)
        self.append(btns)

        # the IPTV list the selected guide belongs to: its channels look there
        # first, more loosely (lindvb.xmltvsources.linked_lists)
        link = Gtk.Box(spacing=6, margin_top=6)
        link.append(Gtk.Label(label=_("Belongs to IPTV list:"), xalign=0))
        self.link = Gtk.DropDown.new_from_strings([])
        self.link.set_hexpand(True)
        self.link.set_tooltip_text(_("A guide from the same provider as an IPTV list names the "
                                     "channels much like the list. Its channels are matched to "
                                     "that list first. Automatic: the list whose playlist names "
                                     "the guide (url-tvg) or that comes from the same server."))
        self._link_values = []
        self._link_labels = None
        self._link_busy = False
        self.link.connect("notify::selected", lambda *_: self._link_changed())
        link.append(self.link)
        self.append(link)
        self.sel.connect("notify::selected-item", lambda *_: self._show_link())

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["lv-hint"],
                                margin_top=4, margin_bottom=8)
        self.append(self.status)
        self._refresh()
        self._show_link()

    # ------------------------------------------------------------------ helpers
    def _iptv_lists(self):
        return [s for s in self.app.settings.get("iptv_sources") or []
                if s.get("kind") != "tvheadend" and s.get("root")]

    def _list_label(self, src):
        roots = sorted(xmltvsources.linked_lists(src, self._iptv_lists()))
        text = ", ".join(roots) or "–"
        return text if src.get("iptv_list") else (_("auto: {lists}").format(lists=text)
                                                  if roots else "–")

    def _show_link(self):
        """The choice of the selected guide in the drop-down."""
        src = selected(self.sel)
        roots = sorted({s["root"] for s in self._iptv_lists()})
        self._link_values = ["", xmltvsources.NO_LIST] + roots
        labels = [_("Automatic"), _("None")] + roots
        choice = src.get("iptv_list", "") if src else ""
        if choice not in self._link_values:
            self._link_values.append(choice)
            labels.append(choice)
        self._link_busy = True
        if labels != self._link_labels:     # a new model only when the lists changed
            self._link_labels = labels
            self.link.set_model(Gtk.StringList.new(labels))
        self.link.set_selected(self._link_values.index(choice))
        self.link.set_sensitive(src is not None)
        self._link_busy = False

    def _link_changed(self):
        src = selected(self.sel)
        i = self.link.get_selected()
        if self._link_busy or not src or not 0 <= i < len(self._link_values):
            return
        value = self._link_values[i]
        if value == src.get("iptv_list", ""):
            return
        # not inside the drop-down's own signal: storing the choice refills
        # the guide list, whose selection then gives the drop-down a new
        # model while it is still handling the click in its popup. That
        # crashed LinDVB (segmentation fault, hang.log of 13.12., six times).
        GLib.idle_add(self._store_link, src.get("location"), value)

    def _store_link(self, loc, value):
        self._set_sources(xmltvsources.set_list(self._sources(), loc, value))
        self._refresh(loc)
        self.status.set_text(_("Matching the IPTV channels again…"))

        def done(matched, unmatched):
            self.status.set_text(_("{matched} IPTV channels matched, {unmatched} without "
                                   "guide").format(matched=matched, unmatched=unmatched))
        self.app.rematch_xmltv(done)
        return False

    @staticmethod
    def _when(s):
        if s.get("error"):
            return _("Failed")
        if not s.get("date"):
            return _("Not loaded yet")
        return time.strftime("%x %H:%M", time.localtime(s.get("date", 0)))

    def _sources(self):
        return list(self.app.settings.get("xmltv_sources") or [])

    def _set_sources(self, sources):
        self.app.settings["xmltv_sources"] = sources
        try:
            self.app.settings.save()
        except OSError:
            pass
        self._refresh()

    def _refresh(self, select=None):
        sources = self._sources()
        fill(self.store, sources)
        locs = [s.get("location") for s in sources]
        if select in locs:
            self.sel.set_selected(locs.index(select))

    def _busy(self, on, text=""):
        for b in (self.url_btn, self.update_btn, self.update_all_btn):
            b.set_sensitive(not on)
        if text:
            self.status.set_text(text)

    def _load(self, locations):
        self._busy(True, _("Downloading XMLTV guide…"))
        sel = selected(self.sel)

        def done(msg):
            self._busy(False)
            self._refresh(sel.get("location") if sel else None)
            self.status.set_text(msg)
        if not self.app.update_xmltv(locations=locations, done=done):
            self._busy(False, "")

    def _add(self, kind, location):
        sources, entry = xmltvsources.add(self._sources(), kind, location)
        self._set_sources(sources)
        self._refresh(location)
        self._load([entry["location"]])

    # ------------------------------------------------------------------ add
    def _add_url(self):
        url = xmltvsources.normalize_url(self.url.get_text())
        if not url:
            return
        self.url.set_text("")
        self._add("url", url)

    def _pick_files(self):
        dlg = Gtk.FileDialog(title=_("Add XMLTV guides"), filters=_xmltv_filters())
        dlg.open_multiple(self.get_root(), None, self._files_chosen)

    def _files_chosen(self, dlg, res):
        try:
            files = dlg.open_multiple_finish(res)
        except GLib.Error:
            return
        paths = [files.get_item(i).get_path() for i in range(files.get_n_items())]
        sources = self._sources()
        for path in paths:
            if path:
                sources, _entry = xmltvsources.add(sources, "file", path)
        self._set_sources(sources)
        self._load([p for p in paths if p])

    # ------------------------------------------------------------------ the list
    def _update(self, every=False):
        if every:
            locs = [s.get("location") for s in self._sources()]
        else:
            src = selected(self.sel)
            if not src:
                return
            if src.get("kind") == "file" and not os.path.exists(src.get("location", "")):
                message(self.get_root(), _("Could not load {name}").format(
                    name=src.get("name", "")), _("The file is no longer there."))
                return
            locs = [src.get("location")]
        if locs:
            self._load(locs)

    def _rename(self):
        src = selected(self.sel)
        if not src:
            return

        def done(name):
            sources, used = xmltvsources.rename(self._sources(), src.get("location"), name)
            self._set_sources(sources)
            self._refresh(src.get("location"))
            self.status.set_text(_("Guide renamed to {name}").format(name=used))

        ask_name(self.get_root(), _("Rename"), src.get("name", ""), done, label=_("Name"))

    def _remove(self):
        src = selected(self.sel)
        if not src:
            return
        name = src.get("name", "")
        self.remove_btn.set_sensitive(False)     # one removal at a time

        def done(_count):
            self.remove_btn.set_sensitive(True)
            self.status.set_text(_("Guide {name} removed").format(name=name))

        self.app.remove_xmltv_source(src.get("location"), done=done)
        self._refresh()
        self.status.set_text(_("Removing guide {name}…").format(name=name))


def _search_dropdown(strings):
    """A drop-down with a search entry, for long lists such as all channels."""
    model = Gtk.StringList.new(strings)
    dd = Gtk.DropDown(model=model)
    dd.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
    dd.set_enable_search(True)
    if hasattr(dd, "set_search_match_mode"):            # GTK 4.12
        dd.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
    return dd, model


class SourcePriority:
    """"Advanced": which EPG source wins, for all channels and per channel."""

    def __init__(self, app, page, group, row):
        s = app.settings
        self.order = normalize_order(s.get("epg_priority_order"))
        self.channels = {k: normalize_order(v)
                         for k, v in (s.get("epg_priority_channels") or {}).items()}
        self.all = [c for c in app.db.channels if not c.radio] + \
            [c for c in app.db.channels if c.radio]
        self.by_key = {}
        for c in self.all:
            self.by_key.setdefault(c.key, c)

        g = group(page, _("Advanced"))
        self.mode_dd = row(g, _("Priority of the EPG sources"),
                           dropdown([_("Automatic (recommended)"), _("Custom order")],
                                    1 if s.get("epg_priority_mode") == "custom" else 0),
                           _("Automatic: now and next come from the broadcast, further ahead "
                             "the most complete source wins, and gaps are filled from the "
                             "other sources. A programme is never shown twice."))
        self.mode_dd.connect("notify::selected", lambda *_: self._refresh())

        page.append(Gtk.Label(label=_("Order of the EPG sources"), xalign=0,
                              css_classes=["lv-section-title"], margin_top=4))
        page.append(Gtk.Label(
            label=_("The source at the top wins when two sources disagree; the others fill "
                    "the gaps. A channel with an order of its own always uses it, for "
                    "example when its broadcast EPG is poor."),
            xalign=0, wrap=True, css_classes=["lv-hint"]))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["lv-group"])

        top = Gtk.Box(spacing=6, margin_top=8)
        top.append(Gtk.Label(label=_("Applies to"), xalign=0))
        self.scope_dd, self.scope_model = _search_dropdown([])
        self.scope_dd.set_hexpand(True)
        self.scope_dd.connect("notify::selected", lambda *_: self._show_order())
        top.append(self.scope_dd)
        self.remove_btn = Gtk.Button(label=_("Remove Channel"))
        self.remove_btn.connect("clicked", lambda *_: self._remove())
        top.append(self.remove_btn)
        box.append(top)

        mid = Gtk.Box(spacing=6)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, hexpand=True,
                                css_classes=["boxed-list"])
        mid.append(self.list)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.START)
        self.up_btn = Gtk.Button(icon_name="go-up-symbolic", tooltip_text=_("Move Up"))
        self.up_btn.connect("clicked", lambda *_: self._move(-1))
        self.down_btn = Gtk.Button(icon_name="go-down-symbolic", tooltip_text=_("Move Down"))
        self.down_btn.connect("clicked", lambda *_: self._move(1))
        self.reset_btn = Gtk.Button(label=_("Defaults"))
        self.reset_btn.connect("clicked", lambda *_: self._reset())
        for b in (self.up_btn, self.down_btn, self.reset_btn):
            side.append(b)
        mid.append(side)
        box.append(mid)

        add = Gtk.Box(spacing=6, margin_bottom=8)
        self.chan_dd, _m = _search_dropdown([self._name(c) for c in self.all])
        self.chan_dd.set_hexpand(True)
        self.chan_dd.set_tooltip_text(_("Channel"))
        add_btn = Gtk.Button(label=_("Own Order for Channel"))
        add_btn.connect("clicked", lambda *_: self._add())
        add_btn.set_sensitive(bool(self.all))
        add.append(self.chan_dd)
        add.append(add_btn)
        box.append(add)
        page.append(box)

        self._scopes = []
        self._fill_scopes()
        self._refresh()

    # -- helpers -----------------------------------------------------------------------
    @staticmethod
    def _name(c):
        return f"{c.number}  {c.name}" if getattr(c, "number", 0) else c.name

    def _fill_scopes(self, select=None):
        keys = sorted((k for k in self.channels if k in self.by_key),
                      key=lambda k: self._name(self.by_key[k]).lower())
        # overrides of channels no longer in the list stay, but are not shown
        self._scopes = [None] + keys
        names = [_("All channels")] + [self._name(self.by_key[k]) for k in keys]
        self.scope_model.splice(0, self.scope_model.get_n_items(), names)
        self.scope_dd.set_selected(self._scopes.index(select) if select in self._scopes else 0)
        self._show_order()

    def _scope(self):
        i = self.scope_dd.get_selected()
        return self._scopes[i] if 0 <= i < len(self._scopes) else None

    def _current(self):
        key = self._scope()
        return self.order if key is None else self.channels[key]

    def _show_order(self, select=0):
        while (child := self.list.get_first_child()) is not None:
            self.list.remove(child)
        for i, src in enumerate(self._current()):
            self.list.append(Gtk.Label(label=f"{i + 1}.  {_(SOURCE_LABELS[src])}", xalign=0,
                                       margin_start=8, margin_end=8, margin_top=6,
                                       margin_bottom=6))
        self.list.select_row(self.list.get_row_at_index(select))
        self._refresh()

    def _refresh(self):
        custom = self.mode_dd.get_selected() == 1 or self._scope() is not None
        for w in (self.list, self.up_btn, self.down_btn, self.reset_btn):
            w.set_sensitive(custom)
        self.remove_btn.set_sensitive(self._scope() is not None)

    def _move(self, step):
        row = self.list.get_selected_row()
        if row is None:
            return
        order = self._current()
        i, j = row.get_index(), row.get_index() + step
        if 0 <= j < len(order):
            order[i], order[j] = order[j], order[i]
            self._show_order(j)

    def _reset(self):
        key = self._scope()
        if key is None:
            self.order = list(DEFAULT_ORDER)
        else:
            self.channels[key] = list(DEFAULT_ORDER)
        self._show_order()

    def _add(self):
        i = self.chan_dd.get_selected()
        if not 0 <= i < len(self.all):
            return
        key = self.all[i].key
        self.channels.setdefault(key, list(self.order))
        self._fill_scopes(key)

    def _remove(self):
        key = self._scope()
        if key is not None:
            self.channels.pop(key, None)
            self._fill_scopes()

    def save(self, s):
        s["epg_priority_mode"] = "custom" if self.mode_dd.get_selected() == 1 else "auto"
        s["epg_priority_order"] = list(self.order)
        s["epg_priority_channels"] = {k: list(v) for k, v in self.channels.items()}
