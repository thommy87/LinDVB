# SPDX-License-Identifier: GPL-2.0-or-later
"""The IPTV section of Preferences › Internet: import M3U playlists, MPEG-DASH
manifests and other channel lists with internet streams, from files, from a web address or with
an Xtream Codes login; the imported lists can be updated and removed."""

import os
import threading
import time
import urllib.request

from gi.repository import Gio, GLib, Gtk

from .. import iptvsources, listfilter, tvheadend
from ..channels import SavedLiveManifestError, WebPageError, download_name, import_data, import_file, raw_url
from ..config import CACHE_DIR
from .common import dropdown, fill, make_column_view, message, selected
from .favourites import ask_name
from ..i18n import _

PATTERNS = ("*.m3u", "*.m3u8", "*.m3uplus", "*.m3u8plus", "*.m3u_plus", "*.m3u8_plus",
            "*.mpd", "*.ini", "*.csv", "*.conf")
KINDS = {"file": _("File"), "url": _("Web address"), "xtream": "Xtream Codes",
         "tvheadend": "Tvheadend"}


def _filters():
    store = Gio.ListStore.new(Gtk.FileFilter)
    lists = Gtk.FileFilter(name=_("IPTV channel lists (M3U, MPEG-DASH .mpd, DVBViewer .ini, CSV)"))
    for p in PATTERNS:
        lists.add_pattern(p)
        lists.add_pattern(p.upper())
    store.append(lists)
    every = Gtk.FileFilter(name=_("All files"))
    every.add_pattern("*")
    store.append(every)
    return store


def _download(url):
    url = raw_url(url)                  # the file, not the page that shows it (GitHub …)
    req = urllib.request.Request(url, headers={"User-Agent": "LinDVB"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return import_data(r.read(), download_name(url), source=url)


def _why(error):
    """What the message says about a list that could not be read."""
    if isinstance(error, WebPageError):
        return _("This is a web page, not a channel list. Use the address of the file "
                 "itself (on GitHub the one behind the “Raw” button).")
    if isinstance(error, SavedLiveManifestError):
        from ..dashlive import saved_live_message
        return saved_live_message()
    return str(error)


def fetch_logos(app):
    """tvg-logo: download the logos of the IPTV channels in the background."""
    todo = [c for c in app.db.channels
            if c.is_iptv and not c.dvbi_id and c.logo_url and not c.logo]
    if not todo:
        return
    from .. import dvbi
    folder = os.path.join(str(CACHE_DIR), "iptv-logos")

    def work():
        # logos in a Tvheadend server's image cache need its login
        dvbi.download_logos([c for c in todo if not c.tvh_server], folder)
        tvheadend.download_logos([c for c in todo if c.tvh_server], folder)
        GLib.idle_add(done)

    def done():
        app.db.save()
        if app.window is not None:
            app.window.reload_channels()
        return False

    threading.Thread(target=work, daemon=True).start()


class IPTVPanel(Gtk.Box):
    """The lists of internet TV channels; with *radio* those of internet
    radio stations (iptvsources.is_radio): a station list's entries are
    radio stations even when the playlist does not say so."""

    def __init__(self, app, row, radio=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-group"])
        self.app = app
        self.radio = radio
        self.peers = [self]             # the panels showing the same lists (TV, radio)
        hint = _("Import one or more M3U playlists of internet radio stations. Every entry "
                 "becomes a radio station. Stations that are already in your list are "
                 "updated, the others are added.") if radio else \
            _("Import one or more M3U playlists or other channel lists with internet "
              "streams. Channels that are already in your list are updated, the others "
              "are added.")
        self.append(Gtk.Label(label=hint, xalign=0, wrap=True, css_classes=["lv-hint"],
                              margin_top=8, margin_bottom=4))
        files = Gtk.Button(label=_("Import Files…"))
        files.connect("clicked", lambda *_: self._pick_files())
        row(self, _("From files"), files,
            _("M3U / M3U8, MPEG-DASH (.mpd), DVBViewer .ini, CSV or dvbv5. Several files can "
              "be chosen at once."),
            stacked=True)
        url_box = Gtk.Box(spacing=6, hexpand=True)
        self.url = Gtk.Entry(placeholder_text="https://…/stations.m3u" if radio else
                             "https://…/playlist.m3u", width_chars=28,
                             input_purpose=Gtk.InputPurpose.URL, hexpand=True)
        self.url.connect("activate", lambda *_: self._download())
        self.url_btn = Gtk.Button(label=_("Import"))
        self.url_btn.connect("clicked", lambda *_: self._download())
        url_box.append(self.url)
        url_box.append(self.url_btn)
        row(self, _("From a web address"), url_box,
            _("The address of an M3U playlist, or of a single HLS (.m3u8) or MPEG-DASH (.mpd) "
              "stream."),
            stacked=True)

        self.xt_btn = self.th_btn = self.cat_btn = None
        if radio:
            self.cat_btn = Gtk.Button(label=_("Choose by Country or Genre…"))
            self.cat_btn.connect("clicked", lambda *_: self._catalog())
            row(self, _("Station lists"), self.cat_btn,
                _("Ready-made lists of internet radio stations, one per country and one per "
                  "genre. Several can be chosen at once."), stacked=True)
        else:
            self._build_servers(row)
        self._build_lists()

    def _build_servers(self, row):
        """Xtream Codes and Tvheadend: TV servers, in the TV section only."""
        # Xtream Codes: server, user name and password give the M3U address
        xt = Gtk.Box(spacing=6, hexpand=True)
        self.xt_server = Gtk.Entry(placeholder_text=_("Server"), width_chars=16,
                                   input_purpose=Gtk.InputPurpose.URL, hexpand=True)
        self.xt_user = Gtk.Entry(placeholder_text=_("User name"), width_chars=10)
        self.xt_pass = Gtk.PasswordEntry(placeholder_text=_("Password"), show_peek_icon=True)
        self.xt_pass.set_size_request(110, -1)
        self.xt_output = dropdown(["MPEG-TS", "HLS (m3u8)"])
        self.xt_output.set_tooltip_text(
            _("The stream format the server delivers. Choose HLS when the channels "
              "do not play as MPEG-TS."))
        self.xt_btn = Gtk.Button(label=_("Import"))
        self.xt_btn.connect("clicked", lambda *_: self._xtream())
        for w in (self.xt_server, self.xt_user, self.xt_pass, self.xt_output, self.xt_btn):
            xt.append(w)
        row(self, "Xtream Codes", xt,
            _("The live channels of an Xtream Codes account. The password is kept in the "
              "list's address in the LinDVB settings."), stacked=True)

        # Tvheadend: server, user name and password; channels, groups and guide
        th = Gtk.Box(spacing=6, hexpand=True)
        self.th_server = Gtk.Entry(placeholder_text=_("Server (host:9981)"), width_chars=16,
                                   input_purpose=Gtk.InputPurpose.URL, hexpand=True)
        self.th_server.connect("activate", lambda *_: self._tvheadend())
        self.th_user = Gtk.Entry(placeholder_text=_("User name"), width_chars=10)
        self.th_pass = Gtk.PasswordEntry(placeholder_text=_("Password"), show_peek_icon=True)
        self.th_pass.set_size_request(110, -1)
        self.th_pass.connect("activate", lambda *_: self._tvheadend())
        self.th_btn = Gtk.Button(label=_("Import"))
        self.th_btn.connect("clicked", lambda *_: self._tvheadend())
        for w in (self.th_server, self.th_user, self.th_pass, self.th_btn):
            th.append(w)
        row(self, "Tvheadend", th,
            _("The channels of a Tvheadend server, with its channel tags as groups and its "
              "programme guide. Leave user name and password empty when the server does "
              "not ask for them. The password is kept in the LinDVB settings."),
            stacked=True)

    def _build_lists(self):
        # the imported lists
        self.append(Gtk.Label(label=_("Your lists"), xalign=0, css_classes=["heading"],
                              margin_top=10, margin_bottom=4))
        cols = [(_("Name"), lambda s: s.get("root", ""), False),
                (_("Type"), lambda s: KINDS.get(s.get("kind"), ""), False),
                (_("Source"), iptvsources.display_location, True),
                (_("Channels"), lambda s: str(len(iptvsources.own_channels(
                    self.app.db.channels, s.get("root", "")))), False),
                (_("Updated"), lambda s: time.strftime("%x %H:%M", time.localtime(
                    s.get("date", 0))), False)]
        self.view, self.store, self.sel = make_column_view(cols)
        sw = Gtk.ScrolledWindow(child=self.view, min_content_height=110,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(sw)
        btns = Gtk.Box(spacing=6, margin_top=6)
        self.update_btn = Gtk.Button(label=_("Update"))
        self.update_btn.set_tooltip_text(
            _("Load the list again: favourites, channel numbers and guide matches stay, "
              "channels no longer in the list are removed."))
        self.update_btn.connect("clicked", lambda *_: self._update())
        rename = Gtk.Button(label=_("Rename"))
        rename.set_tooltip_text(_("Give the list its own name (also the name of its "
                                  "channel group)"))
        rename.connect("clicked", lambda *_: self._rename())
        remove = Gtk.Button(label=_("Remove"))
        remove.set_tooltip_text(_("Remove the list and its channels"))
        remove.connect("clicked", lambda *_: self._remove())
        btns.append(self.update_btn)
        btns.append(rename)
        btns.append(remove)
        self.append(btns)

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["lv-hint"],
                                margin_top=4, margin_bottom=8)
        self.append(self.status)
        self._refresh()
        self._count()

    # ------------------------------------------------------------------ helpers
    def _sources(self):
        return list(self.app.settings.get("iptv_sources", []) or [])

    def _set_sources(self, sources):
        self.app.settings["iptv_sources"] = sources
        try:
            self.app.settings.save()
        except OSError:
            pass
        for panel in self.peers:          # a list can move between TV and radio
            panel._refresh()
            if panel is not self:
                panel._count()

    def _refresh(self):
        chans = self.app.db.channels
        fill(self.store, [s for s in self._sources()
                          if iptvsources.is_radio(chans, s) == self.radio])

    def _count(self, text=""):
        n = sum(1 for c in self.app.db.channels
                if c.is_iptv and not c.dvbi_id and c.radio == self.radio)
        count = (_("Internet radio stations in your channel list: {n}") if self.radio else
                 _("IPTV channels in your channel list: {n}")).format(n=n)
        self.status.set_text(f"{text}\n{count}" if text else count)

    def _busy(self, on, text=""):
        for b in (self.url_btn, self.xt_btn, self.th_btn, self.cat_btn, self.update_btn):
            if b is not None:
                b.set_sensitive(not on)
        if text:
            self.status.set_text(text)

    def _apply(self, kind, location, chans, replace=False, **extra):
        """Merge a loaded list, remember it and show the result."""
        a, u, gone = self._merge(kind, location, chans, replace, **extra)
        self._applied(a, u, gone)

    def _merge(self, kind, location, chans, replace=False, **extra):
        """Merge a loaded list and remember it; returns (added, updated, removed)."""
        if self.radio:
            for c in chans:
                c.radio = True
            extra["radio"] = True
        sources, a, u, gone = iptvsources.apply_list(self.app.db, self._sources(), kind,
                                                     location, chans, update=replace, **extra)
        self._set_sources(sources)
        return a, u, gone

    def _applied(self, a, u, gone=0, text=""):
        """Save the channel list and show what the import did."""
        self.app.db.save()
        text = (text + " " if text else "") + _(
            "Imported {total_a} new and {total_u} updated channels").format(total_a=a, total_u=u)
        if gone:
            text += " " + _("{n} removed").format(n=gone)
        if self.app.window is not None:
            self.app.window.reload_channels()
            self.app.window.set_status(text)
        self._count(text)
        self._fetch_logos()

    def _fetch_logos(self):
        fetch_logos(self.app)

    # ------------------------------------------------------------------ files
    def _pick_files(self):
        dlg = Gtk.FileDialog(title=_("Import IPTV channel lists"), filters=_filters())
        dlg.open_multiple(self.get_root(), None, self._files_chosen)

    def _files_chosen(self, dlg, res):
        try:
            files = dlg.open_multiple_finish(res)
        except GLib.Error:
            return
        for i in range(files.get_n_items()):
            self._import_path(files.get_item(i).get_path())

    def _import_path(self, path, replace=False):
        try:
            chans = import_file(path)
        except (OSError, ValueError) as e:
            message(self.get_root(), _("Could not import {name}").format(
                name=os.path.basename(path)), _why(e))
            return
        if not chans:
            message(self.get_root(), _("Could not import {name}").format(
                name=os.path.basename(path)), _("The file has no channels."))
            return
        self._apply("file", path, chans, replace)

    # ------------------------------------------------------------------ download
    def _download(self):
        url = self.url.get_text().strip()
        if not url:
            return
        if "://" not in url:
            url = "https://" + url
        self._load_url("url", raw_url(url))

    def _xtream(self):
        server, user = self.xt_server.get_text().strip(), self.xt_user.get_text().strip()
        if not server or not user:
            return
        output = iptvsources.XTREAM_OUTPUTS[self.xt_output.get_selected()]
        self._load_url("xtream", iptvsources.xtream_url(server, user, self.xt_pass.get_text(),
                                                        output))

    def _tvheadend(self, src=None):
        """Load the channels of a Tvheadend server: the one typed in, or the
        list *src* again (Update)."""
        if src is None:
            try:
                base = tvheadend.base_url(self.th_server.get_text())
            except tvheadend.TvheadendError:
                return
            user, password = self.th_user.get_text().strip(), self.th_pass.get_text()
        else:
            base, user, password = src.get("location", ""), src.get("user", ""), \
                src.get("password", "")
        old = iptvsources.find(self._sources(), base)
        root = old.get("root", "") if old else ""
        self._busy(True, _("Downloading {url}…").format(
            url=tvheadend.display_location({"location": base, "user": user})))

        def work():
            try:
                chans = tvheadend.load_channels(base, user, password, root)
                GLib.idle_add(self._tvh_loaded, base, user, password, chans, "", src)
            except tvheadend.TvheadendError as e:
                GLib.idle_add(self._tvh_loaded, base, user, password, None, str(e), src)
        threading.Thread(target=work, daemon=True).start()

    def _tvh_loaded(self, base, user, password, chans, error, src):
        self._busy(False)
        if error or not chans:
            self._count()
            message(self.get_root(), _("Could not import {name}").format(
                name=tvheadend.display_location({"location": base, "user": user})),
                error or _("The address has no channels."))
            return False
        # the server's login is needed to fetch logos and guide right away
        tvheadend._servers[base] = (user, password)
        self._apply("tvheadend", base, chans, replace=src is not None or
                    iptvsources.find(self._sources(), base) is not None,
                    user=user, password=password)
        tvheadend.configure(self.app.settings)
        if src is None:
            self.th_pass.set_text("")
        self.app.update_tvheadend_guide(
            done=lambda msg: (self._count(msg),
                              self.app.window and self.app.window.reload_channels()))
        return False

    # ------------------------------------------------------------------ station lists
    def _catalog(self):
        from .radiocatalog import CatalogWindow
        have = {s.get("location") for s in self._sources()}
        CatalogWindow(self.get_root(), have, self._load_playlists).present()

    def _load_playlists(self, playlists):
        """Download the station lists *playlists* (radiocatalog.Playlist) one
        after the other, then import them together."""
        self._busy(True, _("Downloading {url}…").format(url=playlists[0].label))

        def work():
            done = []
            for i, p in enumerate(playlists):
                if i:
                    GLib.idle_add(self._busy, True, _("Downloading {url}…").format(
                        url=f"{p.label} ({i + 1}/{len(playlists)})"))
                try:
                    done.append((p, _download(p.url), ""))
                except (OSError, ValueError) as e:
                    done.append((p, None, _why(e)))
            GLib.idle_add(self._playlists_loaded, done)
        threading.Thread(target=work, daemon=True).start()

    def _playlists_loaded(self, done):
        """[(playlist, channels or None, error)]: each list is named after its
        country or genre."""
        self._busy(False)
        total, failed = [0, 0, 0], []
        for p, chans, error in done:
            if not chans:
                failed.append(f"{p.label}: {error or _('The address has no channels.')}")
                continue
            for c in chans:
                c.root = p.label
            for i, n in enumerate(self._merge("url", p.url, chans)):
                total[i] += n
        if len(failed) < len(done):
            self._applied(*total)
        else:
            self._count()
        if failed:
            message(self.get_root(), _("Could not import {name}").format(
                name=", ".join(p.label for p, chans, _e in done if not chans)),
                "\n".join(failed))
        return False

    def _load_url(self, kind, url, replace=False):
        shown = iptvsources.display_location({"kind": kind, "location": url})
        self._busy(True, _("Downloading {url}…").format(url=shown))

        def work():
            try:
                chans = _download(url)
                if chans and kind == "xtream":
                    # which channels the server keeps an archive of (catch-up)
                    from .. import catchup
                    try:
                        catchup.apply_xtream_archive(chans, catchup.load_xtream_archive(url))
                    except (OSError, ValueError):
                        pass
                GLib.idle_add(self._downloaded, kind, url, chans, "", replace)
            except (OSError, ValueError) as e:
                GLib.idle_add(self._downloaded, kind, url, None, _why(e), replace)
        threading.Thread(target=work, daemon=True).start()

    def _downloaded(self, kind, url, chans, error, replace):
        self._busy(False)
        if chans and kind == "xtream":
            chans = iptvsources.live_only(chans)       # no films and series
        if error or not chans:
            self._count()
            shown = iptvsources.display_location({"kind": kind, "location": url})
            message(self.get_root(), _("Could not import {name}").format(name=shown),
                    error or _("The address has no channels."))
            return False
        self._apply(kind, url, chans, replace)
        if kind == "url":
            self.url.set_text("")
        elif kind == "xtream":
            self.xt_pass.set_text("")
        return False

    # ------------------------------------------------------------------ the lists
    def _update(self):
        src = selected(self.sel)
        if not src:
            return
        loc = src.get("location", "")
        if src.get("kind") == "tvheadend":
            self._tvheadend(src)
        elif src.get("kind") == "file":
            if os.path.exists(loc):
                self._import_path(loc, replace=True)
            else:
                self._pick_files()          # the file moved: choose it again
        else:
            self._load_url(src.get("kind", "url"), loc, replace=True)

    def _rename(self):
        src = selected(self.sel)
        if not src:
            return

        def done(name):
            sources, used = iptvsources.rename(self.app.db, self._sources(),
                                               src.get("location"), name)
            listfilter.rename_group(self.app.settings, "iptv", {src.get("root", "")}, used)
            self.app.db.save()
            self._set_sources(sources)
            if self.app.window is not None:
                self.app.window.reload_channels()
            self._count(_("List renamed to {name}").format(name=used))

        ask_name(self.get_root(), _("Rename"), src.get("root", ""), done, label=_("Name"))

    def _remove(self):
        src = selected(self.sel)
        if not src:
            return
        n = iptvsources.remove(self.app.db, src.get("root", ""))
        self.app.db.save()
        self._set_sources(iptvsources.forget(self._sources(), src.get("location")))
        tvheadend.configure(self.app.settings)
        if self.app.window is not None:
            self.app.window.reload_channels()
        self._count(_("{n} channels removed").format(n=n))
