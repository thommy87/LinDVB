# SPDX-License-Identifier: GPL-2.0-or-later
"""Dialog to match IPTV channels to XMLTV guide channels."""

from gi.repository import Gtk

from .. import xmltvmatch
from .common import fill, make_column_view, rebind, scrolled, selected
from ..i18n import _

NONE_LABEL = "— no guide —"


class XMLTVMatchWindow(Gtk.Window):
    def __init__(self, app, parent):
        super().__init__(title=_("Match IPTV Channels to XMLTV"), transient_for=parent,
                         default_width=980, default_height=640)
        self.app = app
        from .. import xmltvsources
        self.guide = xmltvmatch.load_channels()
        own = xmltvsources.own_guides(xmltvsources.load_channels(),
                                      list(app.settings.get("xmltv_sources") or []),
                                      list(app.settings.get("iptv_sources") or []))
        self.matcher = xmltvmatch.Matcher(self.guide, own)
        self.chans = [c for c in app.db.channels if c.is_iptv]
        # pending choices: channel key -> [xmltv_id, manual, how]
        self.pending = {c.key: [c.xmltv_id, c.xmltv_manual,
                                "manual" if c.xmltv_manual else ("auto" if c.xmltv_id else "")]
                        for c in self.chans}

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=12,
                      margin_end=12, margin_top=12, margin_bottom=12)
        if not self.guide:
            box.append(Gtk.Label(
                label=_("No XMLTV guide loaded yet. Add an XMLTV source in the EPG settings and "
                      "download the guide first; matching starts automatically after the download."),
                wrap=True, xalign=0))
            dl = Gtk.Button(label=_("Download XMLTV guide now"), halign=Gtk.Align.START)
            dl.connect("clicked", lambda *_: (self.app.update_xmltv(), self.close()))
            box.append(dl)
            self.set_child(box)
            return

        top = Gtk.Box(spacing=8)
        self.search = Gtk.SearchEntry(placeholder_text=_("Filter channels"), hexpand=True)
        self.search.connect("search-changed", lambda *_: self.refresh())
        self.only_open = Gtk.CheckButton(label=_("Only channels without guide"))
        self.only_open.connect("toggled", lambda *_: self.refresh())
        top.append(self.search)
        top.append(self.only_open)
        box.append(top)

        cols = [(_("Channel"), lambda c: c.name, True),
                ("tvg-id / tvg-name", lambda c: " / ".join(x for x in (c.tvg_id, c.tvg_name) if x), True),
                ("XMLTV channel", self._label, True),
                (_("Match"), lambda c: self.pending[c.key][2], False)]
        self.view, self.store, self.sel = make_column_view(cols)
        self.sel.connect("notify::selected-item", lambda *_: self._load(selected(self.sel)))
        box.append(scrolled(self.view))

        # the guide channels: a list of its own with a filter field, not a
        # drop-down. With tens of thousands of guide channels the drop-down's
        # popup closed while typing or scrolling and showed nothing.
        edit = Gtk.Box(spacing=8)
        edit.append(Gtk.Label(label=_("Guide channel:"), valign=Gtk.Align.START, margin_top=6))
        self._ids = [""] + sorted(self.guide, key=lambda i: self.matcher.label(i).lower())
        self._labels = {i: self.matcher.label(i) for i in self._ids[1:]}
        self._labels[""] = NONE_LABEL
        self._lower = {i: t.lower() for i, t in self._labels.items()}
        self._wanted = ""
        pick = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.choice_search = Gtk.SearchEntry(placeholder_text=_("Search guide channels"),
                                             hexpand=True)
        self.choice_search.connect("search-changed", lambda *_: self._filter_choices())
        pick.append(self.choice_search)
        self._choice_filter = Gtk.CustomFilter.new(self._choice_visible)
        self._choice_model = Gtk.FilterListModel.new(Gtk.StringList.new(self._ids),
                                                     self._choice_filter)
        self.choice = Gtk.SingleSelection.new(self._choice_model)
        self.choice.set_autoselect(False)
        self.choice.set_can_unselect(True)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", lambda _f, item: item.set_child(
            Gtk.Label(xalign=0, ellipsize=3)))
        factory.connect("bind", lambda _f, item: item.get_child().set_text(
            self._labels.get(item.get_item().get_string(), "")))
        self.choice_view = Gtk.ListView(model=self.choice, factory=factory)
        self.choice_view.connect("activate", lambda *_: self.on_assign())
        sw = Gtk.ScrolledWindow(child=self.choice_view, min_content_height=150,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
        pick.append(sw)
        edit.append(pick)
        apply = Gtk.Button(label=_("Assign"), valign=Gtk.Align.START)
        apply.connect("clicked", lambda *_: self.on_assign())
        suggest = Gtk.Button(label=_("Suggest"), valign=Gtk.Align.START)
        suggest.connect("clicked", lambda *_: self.on_suggest())
        edit.append(suggest)
        edit.append(apply)
        box.append(edit)

        self.summary = Gtk.Label(xalign=0, css_classes=["dim-label"])
        bar = Gtk.Box(spacing=6)
        auto = Gtk.Button(label=_("Auto-match all"))
        auto.set_tooltip_text(_("Match every channel that was not assigned by hand"))
        auto.connect("clicked", lambda *_: self.on_auto())
        reset = Gtk.Button(label=_("Reset to automatic"))
        reset.set_tooltip_text(_("Let the automatic matching decide for the selected channel again"))
        reset.connect("clicked", lambda *_: self.on_reset())
        bar.append(auto)
        bar.append(reset)
        bar.append(self.summary)
        self.summary.set_hexpand(True)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda *_: self.close())
        save = Gtk.Button(label=_("Save"), css_classes=["suggested-action"])
        save.connect("clicked", lambda *_: self.on_save())
        bar.append(cancel)
        bar.append(save)
        box.append(bar)
        self.set_child(box)
        self.refresh()

    # -- view ----------------------------------------------------------------------
    def _label(self, c):
        cid = self.pending[c.key][0]
        return self.matcher.label(cid) if cid else ""

    def refresh(self):
        text = self.search.get_text().lower()
        only = self.only_open.get_active()
        items = [c for c in self.chans
                 if (not text or text in c.name.lower()) and (not only or not self.pending[c.key][0])]
        fill(self.store, items)
        self._update_summary()

    def _update_summary(self):
        done = sum(1 for v in self.pending.values() if v[0])
        self.summary.set_text(_("{done} of {v1} channels have a guide channel").format(done=done, v1=len(self.pending)))

    def _changed(self, c):
        for i in range(self.store.get_n_items()):
            if self.store.get_item(i).data is c:
                rebind(self.store, i)
                self.sel.set_selected(i)
                break
        self._update_summary()

    def _load(self, c):
        if c is None:
            return
        self._select_choice(self.pending[c.key][0])

    # -- the guide channel list --------------------------------------------------
    def _choice_visible(self, item):
        text = self._filter_text
        cid = item.get_string()
        return not text or cid == self._wanted or text in self._lower.get(cid, "")

    _filter_text = ""

    def _filter_choices(self):
        self._filter_text = self.choice_search.get_text().strip().lower()
        self._choice_filter.changed(Gtk.FilterChange.DIFFERENT)

    def _select_choice(self, cid):
        """Show and select guide channel *cid* ("" none), whatever the filter."""
        self._wanted = cid if cid in self._labels else ""
        self._filter_choices()          # the wanted one is always in the list
        for i in range(self._choice_model.get_n_items()):
            if self._choice_model.get_item(i).get_string() == self._wanted:
                self.choice.set_selected(i)
                if hasattr(self.choice_view, "scroll_to"):     # GTK 4.12
                    self.choice_view.scroll_to(i, Gtk.ListScrollFlags.NONE, None)
                return
        self.choice.set_selected(Gtk.INVALID_LIST_POSITION)

    # -- actions -------------------------------------------------------------------
    def on_assign(self):
        c = selected(self.sel)
        if c is None:
            return
        item = self.choice.get_selected_item()
        if item is None:
            return
        cid = item.get_string()
        self.pending[c.key] = [cid, True, "manual"]
        self._changed(c)

    def on_suggest(self):
        c = selected(self.sel)
        if c is None:
            return
        cid, how, score = self.matcher.match(c.name, c.tvg_id, c.tvg_name, c.root)
        self._select_choice(cid or "")
        if not cid:
            self.summary.set_text(_("No suggestion for {name}").format(name=c.name))

    def on_reset(self):
        c = selected(self.sel)
        if c is None:
            return
        cid, how, score = self.matcher.match(c.name, c.tvg_id, c.tvg_name, c.root)
        self.pending[c.key] = [cid or "", False, self._how(how, score)]
        self._changed(c)
        self._load(c)

    def on_auto(self):
        for c in self.chans:
            if self.pending[c.key][1]:
                continue
            cid, how, score = self.matcher.match(c.name, c.tvg_id, c.tvg_name, c.root)
            self.pending[c.key] = [cid or "", False, self._how(how, score)]
        self.refresh()

    @staticmethod
    def _how(how, score):
        if not how:
            return ""
        return f"{how} {int(score * 100)}%" if how == "fuzzy" else how

    def on_save(self):
        for c in self.chans:
            cid, manual, _how = self.pending[c.key]
            c.xmltv_id, c.xmltv_manual = cid, manual
        self.app.db.save()
        self.app.epg.notify()
        self.close()
