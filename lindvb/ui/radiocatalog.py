# SPDX-License-Identifier: GPL-2.0-or-later
"""Preferences › Internet › Radio › Station lists: choose ready-made
playlists of internet radio stations by country or genre (lindvb.radiocatalog)
and import them all at once."""

import threading

from gi.repository import GLib, Gtk

from .. import radiocatalog
from ..i18n import _


class CatalogWindow(Gtk.Window):
    """A window with a choice of country or genre and the playlists of the
    one chosen, each with a tick. The ticks stay when the choice changes;
    "Import" hands the playlists ticked to *done* ([Playlist, …]). Playlists
    imported already (their address in *have*) are ticked and cannot be
    unticked here (Remove in the list of lists). *playlists* (from
    radiocatalog.parse) skips the download of the index (tests)."""

    def __init__(self, parent, have, done, playlists=None):
        super().__init__(title=_("Radio Station Lists"), transient_for=parent, modal=True,
                         default_width=420, default_height=520)
        self.set_destroy_with_parent(True)
        self.have, self.done = set(have), done
        self.playlists = {k: [] for k in radiocatalog.KINDS}
        self.chosen = {}                # url -> Playlist
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=14,
                      margin_end=14, margin_top=14, margin_bottom=14)
        top = Gtk.Box(spacing=6)
        self.kind = Gtk.DropDown.new_from_strings([_("By country"), _("By genre")])
        self.kind.update_property([Gtk.AccessibleProperty.LABEL], [_("Station lists")])
        self.kind.connect("notify::selected", lambda *_a: self._fill())
        self.search = Gtk.SearchEntry(placeholder_text=_("Search"), hexpand=True)
        self.search.connect("search-changed", lambda *_a: self._fill())
        top.append(self.kind)
        top.append(self.search)
        box.append(top)
        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=["boxed-list"])
        self.rows.set_placeholder(Gtk.Label(label=_("No station lists"), margin_top=12,
                                            margin_bottom=12, css_classes=["dim-label"]))
        sw = Gtk.ScrolledWindow(child=self.rows, vexpand=True,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
        box.append(sw)
        self.status = Gtk.Label(xalign=0, wrap=True, css_classes=["lv-hint"])
        box.append(self.status)
        # credit to the author of the lists, his name a link to their page
        link = '<a href="{}">{}</a>'.format(GLib.markup_escape_text(radiocatalog.HOMEPAGE),
                                            GLib.markup_escape_text(radiocatalog.AUTHOR))
        self.credit = Gtk.Label(
            label=GLib.markup_escape_text(_("Station lists (by {author})")).format(author=link),
            use_markup=True, xalign=0, wrap=True, css_classes=["lv-hint"])
        self.credit.set_tooltip_text(radiocatalog.HOMEPAGE)
        box.append(self.credit)
        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda *_a: self.close())
        self.ok = Gtk.Button(label=_("Import"), css_classes=["suggested-action"],
                             sensitive=False)
        self.ok.connect("clicked", lambda *_a: self._accept())
        buttons.append(cancel)
        buttons.append(self.ok)
        box.append(buttons)
        self.set_child(box)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", lambda _c, kv, _k, _s: (self.close(), True)[1]
                     if kv == 0xff1b else False)            # Escape
        self.add_controller(keys)
        if playlists is None:
            self._load()
        else:
            self._loaded(playlists, "")

    def _load(self):
        self.status.set_text(_("Loading the station lists…"))

        def work():
            try:
                GLib.idle_add(self._loaded, radiocatalog.load(), "")
            except (OSError, ValueError) as e:
                GLib.idle_add(self._loaded, None, str(e))
        threading.Thread(target=work, daemon=True).start()

    def _loaded(self, playlists, error):
        if playlists is None:
            self.status.set_text(_("The station lists could not be loaded: {error}").format(
                error=error))
            return False
        self.playlists = playlists
        self._fill()
        self._chosen_changed()
        return False

    def _kind(self):
        return radiocatalog.KINDS[min(self.kind.get_selected(), len(radiocatalog.KINDS) - 1)]

    def _fill(self):
        self.rows.remove_all()
        words = self.search.get_text().casefold().split()
        for p in self.playlists.get(self._kind(), []):
            label = p.label
            if words and not all(w in f"{label} {p.name}".casefold() for w in words):
                continue
            had = p.url in self.have
            check = Gtk.CheckButton(label=label, active=had or p.url in self.chosen,
                                    sensitive=not had, hexpand=True)
            if had:
                check.set_tooltip_text(_("Already in your lists"))
            check.connect("toggled", self._toggled, p)
            row = Gtk.Box(spacing=8, margin_start=6, margin_end=6, margin_top=2,
                          margin_bottom=2)
            row.append(check)
            if p.stations:
                row.append(Gtk.Label(label=_("{n} stations").format(n=p.stations),
                                     css_classes=["dim-label"]))
            self.rows.append(row)

    def _toggled(self, check, p):
        if check.get_active():
            self.chosen[p.url] = p
        else:
            self.chosen.pop(p.url, None)
        self._chosen_changed()

    def _chosen_changed(self):
        n = len(self.chosen)
        self.ok.set_sensitive(n > 0)
        self.status.set_text(_("Lists chosen: {n}").format(n=n) if n else "")

    def _accept(self):
        chosen = list(self.chosen.values())
        if chosen:
            self.close()
            self.done(chosen)
