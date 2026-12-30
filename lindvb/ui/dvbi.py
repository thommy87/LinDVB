# SPDX-License-Identifier: GPL-2.0-or-later
"""DVB-I settings: the country, its privacy notice where the profile asks for one, the service
list from the registry, postcode and region (see lindvb.dvbi and
lindvb.dvbi_countries)."""

import threading
import time
import urllib.parse

from gi.repository import GLib, Gtk

from .. import channels, dvbi, dvbi_lists, listfilter
from .. import dvbi_countries as countries
from .common import message
from ..i18n import _

# Country names, consent and region labels live in lindvb.dvbi_countries in
# English; these markers keep them in the translation catalogue.
_N_ = (_("Germany"), _("Italy"), _("New Zealand"), _("Postcode"), _("CAP"), _("Region"),
       _("Regione"), _("Freeview region"))


def _check(label, active=False):
    """A check button whose label wraps, so long texts do not widen the page."""
    btn = Gtk.CheckButton(active=active)
    btn.set_child(Gtk.Label(label=label, xalign=0, wrap=True))
    return btn


def _renew(box):
    """Put an empty copy of ``box`` in its place and return it.

    Removing and adding children of a box that stays in place can leave GTK with
    the box's old height (seen on Wayland after a country change): a long
    wrapped text then runs over the widgets below it. A new box is measured
    from scratch."""
    new = Gtk.Box(orientation=box.get_orientation(), spacing=box.get_spacing())
    parent = box.get_parent()
    parent.insert_child_after(new, box)
    parent.remove(box)
    return new


class DVBIPanel(Gtk.Box):
    """The DVB-I section of Preferences › Internet. Its settings apply at once,
    the Save button of the preferences is not needed for them."""

    def __init__(self, app):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                         css_classes=["lv-group"])
        self.app = app
        self.s = app.settings
        # "" until a country is chosen; self.country is then Germany's profile
        # (what the rest of LinDVB uses), but nothing below the list shows
        self.country_code = (self.s.get("dvbi_country") or "").upper()
        self.country = countries.get(self.country_code)
        self.offers = []
        self.region_ids = []
        self.consent_checks = {}
        self._consent_guard = False
        self.ack = None
        self.postcode = self.nationwide = self.area_dd = None
        self._started = False
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=10,
                      margin_bottom=10)
        self.append(box)
        self.box = box

        self.hint(box, _("DVB-I gets the channel list of your region from the internet: "
                         "numbering, names and logos, and for each channel the ways to receive "
                         "it. LinDVB uses the antenna, cable or satellite channels from your "
                         "channel search where it can and the internet stream otherwise."))

        # the country decides registry, consents and how the region is found:
        # all countries with DVB, those without a DVB-I profile greyed out
        self.title(box, _("Country"))
        row = Gtk.Box(spacing=12)
        row.append(Gtk.Label(label=_("Country"), xalign=0))
        # "Choose…" heads the list until a country is chosen
        self.country_rows = ([] if self.country_code else [("", _("Choose…"), True)]) + \
            countries.country_choices()
        self._country_ok = {n: ok for _c, n, ok in self.country_rows}
        self._country_guard = False
        self.country_dd = Gtk.DropDown.new_from_strings([n for _c, n, _ok in self.country_rows])
        # the expression first: setting it puts the default factory back
        self.country_dd.set_enable_search(True)
        self.country_dd.set_expression(
            Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", lambda _f, item: item.set_child(Gtk.Label(xalign=0)))
        factory.connect("bind", self._bind_country)
        self.country_dd.set_factory(factory)
        self._select_country(self.country_code)
        self.country_dd.connect("notify::selected", lambda *_: self._country_changed())
        row.append(self.country_dd)
        box.append(row)
        self.choose_lbl = self.hint(box, _("Choose your country to set up DVB-I."))
        self.profile_lbl = self.hint(box, "")
        self.country_status = self.hint(box, "")
        self.country_status.set_visible(False)

        # everything else comes from the country's profile and shows once
        # a country is chosen
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.append(body)
        self.body = box = body

        # country part 1: privacy notice and consents (IT-17: before any request)
        self.privacy_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.append(self.privacy_box)

        self.title(box, _("Options"))
        self.guide = _check(label=_("Load the programme guide (EPG) of the DVB-I channels"),
                            active=bool(self.s.get("dvbi_guide", True)))
        self.guide.connect("toggled", lambda b: self._guide_toggled(b.get_active()))
        box.append(self.guide)
        failover = _check(
            label=_("Switch to another reception path (internet, antenna, cable, satellite) "
                    "when one fails"), active=bool(self.s.get("dvbi_failover", True)))
        failover.connect("toggled", lambda b: self._set("dvbi_failover", b.get_active()))
        box.append(failover)
        sat = _check(
            label=_("Tune satellite channels from the list without a channel search "
                    "(needs satellite channels in your list)"),
            active=bool(self.s.get("dvbi_sat_direct", True)))
        sat.connect("toggled", lambda b: self._set("dvbi_sat_direct", b.get_active()))
        box.append(sat)
        self.prefer = _check(
            label=_("Prefer antenna, cable and satellite to the internet stream when a channel "
                    "has both"))
        self.prefer.connect("toggled", lambda b: self._set("dvbi_prefer_broadcast",
                                                          b.get_active()))
        box.append(self.prefer)
        # UHD Book 7.5 / 7.5.1.5: the viewer may switch the automatic update
        # off, with a warning
        self.auto = _check(label=_("Update the channel list automatically (daily)"),
                           active=bool(self.s.get("dvbi_auto_update", True)))
        self.auto.connect("toggled", lambda b: self._auto_toggled(b.get_active()))
        box.append(self.auto)
        self.auto_warn = self.hint(box, _("Warning! With this switched off, LinDVB can no "
                                          "longer keep your channel list up to date with the "
                                          "channels on air."))
        self.auto_warn.set_margin_start(28)
        self.auto_warn.set_visible(not self.auto.get_active())

        # IT-7/IT-8: lists from the national registry, default list first
        self.title(box, _("Service list"))
        row = Gtk.Box(spacing=8)
        self.load_btn = Gtk.Button(label=_("Load Lists from Registry"))
        self.load_btn.connect("clicked", lambda *_: self._load_registry())
        row.append(self.load_btn)
        self.spinner = Gtk.Spinner()
        row.append(self.spinner)
        box.append(row)
        self.lists = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE,
                                 css_classes=["boxed-list"])
        self.lists.connect("row-selected", lambda *_: self._sensitive())
        box.append(self.lists)
        self.current_lbl = self.hint(box, "")
        # the group name of the DVB-I channels in the channel list
        nrow = Gtk.Box(spacing=8)
        nrow.append(Gtk.Label(label=_("Name in the channel list"), xalign=0))
        self.label_entry = Gtk.Entry(hexpand=True, text=self.s.get("dvbi_list_label", ""))
        self.label_entry.set_tooltip_text(_("Shown as the source in the channel list filter. "
                                            "Empty: the name the list gives itself."))
        self.label_entry.connect("activate", lambda *_: self._label_edited())
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self._label_edited())
        self.label_entry.add_controller(focus)
        nrow.append(self.label_entry)
        box.append(nrow)
        self._show_label_hint()
        exp = Gtk.Expander(label=_("Registry address"))
        ebox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6)
        self.registry_entry = Gtk.Entry(hexpand=True)
        self.registry_entry.connect("activate", lambda *_: self._registry_edited())
        ebox.append(self.registry_entry)
        self.hint(ebox, _("Asked in this order, separated by spaces. Press Enter to keep a "
                          "change; empty brings back the country's registries."))
        # a service list without a registry (any country, e.g. one a broadcaster
        # or a community publishes)
        ebox.append(Gtk.Label(label=_("Service list address"), xalign=0, margin_top=8))
        lrow = Gtk.Box(spacing=8)
        self.list_entry = Gtk.Entry(hexpand=True, placeholder_text="https://…/servicelist.xml")
        self.list_entry.connect("activate", lambda *_: self._use_list_url())
        lrow.append(self.list_entry)
        use = Gtk.Button(label=_("Use This List"))
        use.connect("clicked", lambda *_: self._use_list_url())
        lrow.append(use)
        ebox.append(lrow)
        self.hint(ebox, _("Loads this service list directly, without asking a registry."))
        exp.set_child(ebox)
        self.registry_exp = exp
        box.append(exp)

        # country part 2: postcode and fixed region list (IT-5)
        self.title(box, _("Region"))
        self.region_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self.region_box)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.region_lbl = Gtk.Label(label=_("Region in the list"), xalign=0)
        self.region_dd = Gtk.DropDown.new_from_strings([])
        grid.attach(self.region_lbl, 0, 0, 1, 1)
        grid.attach(self.region_dd, 1, 0, 2, 1)
        # subscription packages of the list (UHD Book 7.5.1.2, IP2)
        self.package_lbl = Gtk.Label(label=_("Package"), xalign=0)
        self.package_dd = Gtk.DropDown.new_from_strings([])
        self.package_dd.connect("notify::selected", lambda *_: self._package_changed())
        self.package_names = []
        grid.attach(self.package_lbl, 0, 1, 1, 1)
        grid.attach(self.package_dd, 1, 1, 2, 1)
        box.append(grid)
        self.notes_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.append(self.notes_box)

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, margin_top=6)
        box.append(self.status)

        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=8)
        self.remove_btn = Gtk.Button(label=_("Remove DVB-I Channels"))
        self.remove_btn.connect("clicked", lambda *_: self._remove())
        self.update_btn = Gtk.Button(label=_("Update Now"))
        self.update_btn.set_tooltip_text(_("Load the chosen list again (it is also checked daily)"))
        self.update_btn.connect("clicked", lambda *_: self._update())
        self.install_btn = Gtk.Button(label=_("Install Channel List"),
                                      css_classes=["suggested-action"])
        self.install_btn.connect("clicked", lambda *_: self._install())
        for b in (self.remove_btn, self.update_btn, self.install_btn):
            buttons.append(b)
        box.append(buttons)
        self._build_own_lists(self.box)
        self._build_country()

    # ------------------------------------------------------------------ added lists
    def _build_own_lists(self, box):
        """Lists the viewer adds beside the country's list (list blocks): always
        shown, also before a country is chosen."""
        self.title(box, _("More lists"))
        self.hint(box, _("Lists you add come after the country's list. Their channels are "
                         "numbered from 1000, 2000 and so on; a channel that is already in an "
                         "earlier list appears once. LinDVB contacts the address you enter; "
                         "that server sees your IP address."))
        self.own_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(self.own_box)
        row = Gtk.Box(spacing=8)
        self.own_entry = Gtk.Entry(hexpand=True,
                                   placeholder_text=_("Address of a service list or registry"))
        self.own_entry.connect("activate", lambda *_: self._add_own())
        row.append(self.own_entry)
        # the country the list is for, when the list does not say
        self.own_countries = [("", _("Country unknown"))] + \
            [(c, n) for c, n, _ok in countries.country_choices() if c != countries.OTHER.code]
        self.own_country_dd = Gtk.DropDown.new_from_strings([n for _c, n in self.own_countries])
        self.own_country_dd.set_enable_search(True)
        self.own_country_dd.set_expression(
            Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        self.own_country_dd.set_tooltip_text(_("The country the list is for, when the list "
                                               "does not say"))
        row.append(self.own_country_dd)
        self.own_add_btn = Gtk.Button(label=_("Add List"))
        self.own_add_btn.connect("clicked", lambda *_: self._add_own())
        row.append(self.own_add_btn)
        box.append(row)
        self.own_status = self.hint(box, "")
        self._show_own_lists()

    def _own_country_default(self):
        codes = [c for c, _n in self.own_countries]
        code = self.country_code if self.country_code in codes else ""
        self.own_country_dd.set_selected(codes.index(code))

    def _show_own_lists(self):
        self.own_box = _renew(self.own_box)
        chans = self.app.db.dvbi_channels()
        for b in dvbi.own_lists(self.s):
            n = sum(1 for c in chans if c.dvbi_block == b["id"])
            row = Gtk.Box(spacing=8)
            text = b.get("label") or b.get("auto_label") or b.get("name") or b["url"]
            info = [countries.country_name(b["country"]) if b.get("country")
                    else _("country unknown"),
                    _("{n} channels").format(n=n),
                    _("numbers from {first}").format(first=dvbi.LCN_BLOCK * int(b.get("slot") or 1))]
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            col.append(Gtk.Label(label=text, xalign=0, wrap=True))
            col.append(Gtk.Label(label=" · ".join(info), xalign=0, css_classes=["lv-hint"]))
            row.append(col)
            upd = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text=_("Update Now"))
            upd.connect("clicked", lambda *_a, i=b["id"]: self._update_own(i))
            rem = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                             tooltip_text=_("Remove this list and its channels"))
            rem.connect("clicked", lambda *_a, i=b["id"]: self._ask_remove_own(i))
            row.append(upd)
            row.append(rem)
            self.own_box.append(row)
        self.own_add_btn.set_sensitive(len(dvbi.own_lists(self.s)) < dvbi.MAX_OWN_LISTS)
        self._own_country_default()

    def _add_own(self):
        url = self.own_entry.get_text().strip()
        if not url:
            return
        if "://" not in url:
            url = "https://" + url
        if not url.startswith(("http://", "https://")):
            self.own_status.set_text(_("Please enter a web address (https://…)."))
            return
        country = self.own_countries[self.own_country_dd.get_selected()][0]
        self.own_add_btn.set_sensitive(False)
        self.own_status.set_text(_("Loading {address}…").format(address=url))

        def work():
            try:
                offers, sl = dvbi.probe_address(url)
                GLib.idle_add(self._own_probed, url, country, offers, sl, "")
            except dvbi.DVBIError as e:
                GLib.idle_add(self._own_probed, url, country, None, None, str(e))
        threading.Thread(target=work, daemon=True).start()

    def _own_probed(self, url, country, offers, sl, error):
        self.own_add_btn.set_sensitive(len(dvbi.own_lists(self.s)) < dvbi.MAX_OWN_LISTS)
        if error:
            self.own_status.set_text(_("{address} could not be loaded: {error}").format(
                address=url, error=error))
            return False
        if offers is not None:
            if not offers:
                self.own_status.set_text(_("The registry offers no service list."))
            else:
                self._choose_offer(offers, country)
            return False
        self._add_block(url, sl.name if sl is not None else "", country)
        return False

    def _choose_offer(self, offers, country):
        """A registry (central list): pick one of its lists."""
        win = Gtk.Window(title=_("Choose a List"), transient_for=self.get_root(), modal=True,
                         default_width=480, default_height=360, destroy_with_parent=True)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        for o in offers:
            lab = o.name + (f" — {o.provider}" if o.provider and o.provider != o.name else "")
            lb.append(Gtk.Label(label=lab, xalign=0, wrap=True, margin_start=8, margin_end=8,
                                margin_top=6, margin_bottom=6))
        lb.select_row(lb.get_row_at_index(0))
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(lb)
        outer.append(sw)
        bar = Gtk.ActionBar()
        add = Gtk.Button(label=_("Add List"), css_classes=["suggested-action"])
        cancel = Gtk.Button(label=_("Cancel"))
        bar.pack_end(add)
        bar.pack_end(cancel)
        outer.append(bar)
        win.set_child(outer)

        def chosen(*_a):
            row = lb.get_selected_row()
            win.close()
            if row is not None:
                o = offers[row.get_index()]
                # the registry names the list's country (TargetCountry)
                self._add_block(o.url, o.name, o.countries[0] if len(o.countries) == 1
                                else country)
        add.connect("clicked", chosen)
        lb.connect("row-activated", chosen)
        cancel.connect("clicked", lambda *_a: win.close())
        win.present()
        return win

    def _add_block(self, url, name, country):
        block = dvbi.add_own_list(self.s, url, name, country)
        if block is None:
            self.own_status.set_text(_("This list is already in use."))
            return None
        self.s.save()
        self.own_entry.set_text("")
        self._show_own_lists()
        self._update_own(block["id"])
        return block

    def _update_own(self, block_id):
        if self.app.update_dvbi(force=True, block=block_id, done=self._own_done):
            self.own_status.set_text(_("Loading the service list…"))
        else:
            self.own_status.set_text(_("Another list is loading. Please try again in a "
                                       "moment."))

    def _own_done(self, res, msg):
        self.own_status.set_text(msg)
        self._show_own_lists()
        self._sensitive()

    def _ask_remove_own(self, block_id):
        b = dvbi.own_list(self.s, block_id)
        if b is None:
            return
        n = sum(1 for c in self.app.db.dvbi_channels() if c.dvbi_block == block_id)
        name = b.get("label") or b.get("auto_label") or b.get("name") or b["url"]
        dlg = Gtk.AlertDialog(
            message=_("Remove the list “{name}” and its {n} channels?").format(name=name, n=n),
            detail=_("Favourites keep the channels and show them again when the list is "
                     "added again."),
            buttons=[_("Remove"), _("Cancel")], cancel_button=1, default_button=1)

        def chosen(d, result):
            try:
                if d.choose_finish(result) == 0:
                    self._remove_own(block_id)
            except GLib.Error:
                pass
        dlg.choose(self.get_root(), None, chosen)

    def _remove_own(self, block_id):
        """A list is always removed as a whole, with its channels."""
        removed = self.app.db.remove_dvbi_block(block_id)
        dvbi.reload_lists_after(self.s, block_id)
        dvbi.remove_own_list(self.s, block_id)
        self.s.save()
        self.app.db.save()
        if self.app.window:
            self.app.window.reload_channels()
        self._show_own_lists()
        self.own_status.set_text(_("{removed} DVB-I channels removed").format(removed=removed))
        self._sensitive()
        if dvbi.own_lists(self.s) and hasattr(self.app, "dvbi_next"):
            self.app.dvbi_next()           # the later lists load again

    # ------------------------------------------------------------------ widgets
    @staticmethod
    def title(box, text):
        box.append(Gtk.Label(label=text, xalign=0, css_classes=["heading"], margin_top=6))

    @staticmethod
    def hint(box, text):
        lbl = Gtk.Label(label=text, xalign=0, wrap=True, css_classes=["lv-hint"])
        box.append(lbl)
        return lbl

    def _bind_country(self, _factory, item):
        # by name: while searching, the positions are those of the matches
        name = item.get_item().get_string()
        ok = self._country_ok.get(name, True)
        lbl = item.get_child()
        lbl.set_text(name if ok else _("{country} (not available)").format(country=name))
        if ok:
            lbl.remove_css_class("dim-label")
        else:
            lbl.add_css_class("dim-label")

    def _select_country(self, code):
        """Show *code* in the country list without acting on it."""
        codes = [c for c, _n, _ok in self.country_rows]
        self._country_guard = True
        self.country_dd.set_selected(codes.index(code) if code in codes else 0)
        self._country_guard = False

    def _drop_choose_row(self):
        if self.country_rows and not self.country_rows[0][0]:
            self.country_rows = self.country_rows[1:]
            self._country_guard = True
            self.country_dd.get_model().remove(0)
            self._country_guard = False
            self._select_country(self.country_code)
        return False

    def _build_country(self):
        """(Re)build what depends on the country: notice, consents, postcode,
        region list, notes, registry and the list in use."""
        c, s = self.country, self.s
        chosen = bool(self.country_code)
        self.body.set_visible(chosen)
        self.choose_lbl.set_visible(not chosen)
        self.profile_lbl.set_visible(chosen)
        self.profile_lbl.set_text(_("Settings follow: {profile}").format(profile=c.profile))

        # only what the country's profile asks for (Germany: IT-17)
        self.privacy_box = _renew(self.privacy_box)
        self.privacy_box.set_visible(bool(c.privacy_notice or c.consents))
        if c.privacy_notice or c.consents:
            self.title(self.privacy_box, _("Privacy"))
        self.consent_checks = {}
        for consent in c.consents:
            chk = _check(label=_(consent.title),
                         active=countries.consent_given(s, c, consent.key))
            chk.connect("toggled", lambda b, k=consent.key: self._consent_toggled(k, b))
            self.privacy_box.append(chk)
            if consent.key == "privacy" and c.privacy_notice:
                # the notice opens in its own window, to be read to the end
                show = Gtk.Button(label=_("Show Privacy Notice…"), halign=Gtk.Align.START,
                                  margin_start=28)
                show.connect("clicked", lambda *_: self._show_privacy_notice())
                self.privacy_box.append(show)
            if consent.text:
                lbl = self.hint(self.privacy_box, _(consent.text))
                lbl.set_margin_start(28)
            self.consent_checks[consent.key] = chk
        self.ack = self.consent_checks.get("privacy")

        self.region_box = _renew(self.region_box)
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        self.region_box.append(grid)
        y = 0
        self.area_dd = None
        if c.areas:
            self.hint(self.region_box, _("Your region selects the regional channels and "
                                         "their numbering."))
            self.region_box.reorder_child_after(self.region_box.get_last_child(), None)
            grid.attach(Gtk.Label(label=_(c.area_label), xalign=0), 0, y, 1, 1)
            names = [_("Choose…")] + [a.name for a in c.areas]
            self.area_dd = Gtk.DropDown.new_from_strings(names)
            ids = [a.id for a in c.areas]
            cur = s.get("dvbi_area", "")
            self.area_dd.set_selected(ids.index(cur) + 1 if cur in ids else 0)
            self.area_dd.connect("notify::selected", lambda *_: self._area_changed())
            grid.attach(self.area_dd, 1, y, 2, 1)
            y += 1
        pc_hint = (_("Optional. Your {label} is sent to the service list server only.")
                   if c.areas else
                   _("Your postcode selects the regional channels and their numbering. It is "
                     "sent to the service list server only.")).format(label=_(c.postcode_label))
        grid.attach(Gtk.Label(label=_(c.postcode_label), xalign=0), 0, y, 1, 1)
        self.postcode = Gtk.Entry(text=s.get("dvbi_postcode", ""), max_length=c.postcode_digits,
                                  width_chars=8, input_purpose=Gtk.InputPurpose.DIGITS,
                                  placeholder_text=_("e.g. {example}").format(
                                      example=c.postcode_example))
        self.postcode.connect("changed", lambda *_: self._postcode_changed())
        grid.attach(self.postcode, 1, y, 1, 1)
        self.nationwide = _check(label=_("No postcode: nationwide list"))
        self.nationwide.set_active(bool(s.get("dvbi_list_url")) and not s.get("dvbi_postcode")
                                   and not c.areas)
        self.nationwide.connect("toggled", lambda *_: self._sensitive())
        self.nationwide.set_visible(not c.areas)
        grid.attach(self.nationwide, 2, y, 1, 1)
        self.hint(self.region_box, pc_hint)

        self.notes_box = _renew(self.notes_box)
        for note in c.notes:
            self.hint(self.notes_box, _(note))

        self.prefer.set_active(bool(s.get("dvbi_prefer_broadcast", c.prefer_broadcast)))
        self.registry_entry.set_text(" ".join(countries.registries_for(c, s)))
        self.list_entry.set_text("")
        if not countries.registries_for(c, s):
            self.registry_exp.set_expanded(True)
        self._clear_lists()
        current = s.get("dvbi_list_name") or s.get("dvbi_list_url")
        self.current_lbl.set_text(_("In use: {current}").format(current=current) if current
                                  else _("No DVB-I list is in use yet."))
        self._show_regions([])
        self._show_packages([])
        self._sensitive()

    def _show_packages(self, names):
        self.package_names = []
        self.package_dd.set_model(Gtk.StringList.new([_("Free channels only")] + list(names)))
        cur = self.s.get("dvbi_package", "")
        self.package_dd.set_selected(list(names).index(cur) + 1 if cur in names else 0)
        self.package_names = list(names)
        self.package_lbl.set_visible(bool(names))
        self.package_dd.set_visible(bool(names))

    def _package_changed(self):
        if not self.package_names and self.package_dd.get_selected() == 0:
            return                       # the model is being filled
        i = self.package_dd.get_selected()
        new = self.package_names[i - 1] if 0 < i <= len(self.package_names) else ""
        if new != self.s.get("dvbi_package", ""):
            self.s["dvbi_package"] = new
            self.s.save()
            self.status.set_text(_("Press Install again to use the channel numbers of this "
                                   "package."))

    def _auto_toggled(self, on):
        self._set("dvbi_auto_update", on)
        self.auto_warn.set_visible(not on)

    # ------------------------------------------------------------------ country
    def _country_changed(self):
        if self._country_guard:
            return
        i = self.country_dd.get_selected()
        if not 0 <= i < len(self.country_rows):
            return
        code, name, ok = self.country_rows[i]
        if code == self.country_code:
            return
        if not code:                                    # "Choose…"
            self._select_country(self.country_code)
            return
        if not ok:
            self._select_country(self.country_code)     # back to the country in use
            self._country_note(_("LinDVB has no DVB-I profile for {country} yet.").format(
                country=name))
            return
        self._country_note("")
        chans = [c for c in self.app.db.dvbi_channels() if not c.dvbi_block]
        # the installed list may already be the new country's (0.22 kept it
        # when the country was changed)
        if chans and countries.installed_country(self.s, chans) != code:
            self._confirm_switch(code, len(chans))
        else:
            self._switch_to(code)

    def _country_note(self, text):
        self.country_status.set_text(text)
        self.country_status.set_visible(bool(text))

    def _confirm_switch(self, code, n):
        """The list of the country in use is installed: remove it and switch,
        or stay (the country list goes back)."""
        new = countries.country_name(code)
        old = countries.installed_country(
            self.s, [c for c in self.app.db.dvbi_channels() if not c.dvbi_block])
        if not old:
            text = _("Your own DVB-I list is installed ({n} channels). Remove it and switch to "
                     "{country}?").format(n=n, country=new)
        else:
            text = _("The list for {old} is installed ({n} channels). Remove it and switch to "
                     "{country}?").format(old=countries.country_name(old), n=n, country=new)
        dlg = Gtk.AlertDialog(message=text, detail=_(
            "The settings of each country are kept and come back when you choose it again."),
            buttons=[_("Switch"), _("Cancel")], cancel_button=1, default_button=1)

        def chosen(d, result):
            try:
                i = d.choose_finish(result)
            except GLib.Error:
                i = 1
            self._switch_answer(code, i == 0)
        dlg.choose(self.get_root(), None, chosen)

    def _switch_answer(self, code, switch):
        if not switch:
            self._select_country(self.country_code)
            return
        removed = self.app.db.remove_dvbi_block("")
        dvbi.reload_lists_after(self.s, "")
        self.app.db.save()
        if self.app.window:
            self.app.window.reload_channels()
        self._switch_to(code)
        self.status.set_text(_("{removed} DVB-I channels removed").format(removed=removed))

    def _switch_to(self, code):
        self.country = countries.switch_country(self.s, code)
        self.country_code = self.country.code
        dvbi.use_country(code)
        self.s.save()
        if self.country_rows and not self.country_rows[0][0]:
            # a country is chosen: "Choose…" goes (after this signal)
            GLib.idle_add(self._drop_choose_row)
        self._select_country(self.country_code)
        self._build_country()
        self._own_country_default()
        self.status.set_text("")
        if self._ack_ok():
            self._load_registry()

    def _consent_toggled(self, key, btn):
        if self._consent_guard:
            return
        if key == "privacy" and btn.get_active() and self.country.privacy_notice:
            # ticked only by Agree in the notice window
            self._consent_guard = True
            btn.set_active(False)
            self._consent_guard = False
            self._show_privacy_notice()
            return
        countries.set_consent(self.s, self.country, key, btn.get_active(), time.time())
        self.s.save()
        self._sensitive()

    def _show_privacy_notice(self):
        """The privacy notice in its own window; Agree, at the bottom, is
        available once the text has been scrolled to the end."""
        country = self.country
        win = Gtk.Window(title=_("Privacy Notice"), transient_for=self.get_root(), modal=True,
                         default_width=560, default_height=440, destroy_with_parent=True)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        text = Gtk.Label(label=_(country.privacy_notice), xalign=0, yalign=0, wrap=True,
                         margin_start=20, margin_end=20, margin_top=16,
                         margin_bottom=16)
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(text)
        outer.append(sw)
        bar = Gtk.ActionBar()
        hint = Gtk.Label(label=_("Please read the privacy notice to the end."), xalign=0,
                         wrap=True, css_classes=["lv-hint"])
        bar.pack_start(hint)
        agree = Gtk.Button(label=_("Agree"), css_classes=["suggested-action"], sensitive=False)
        cancel = Gtk.Button(label=_("Cancel"))
        bar.pack_end(agree)
        bar.pack_end(cancel)
        outer.append(bar)
        win.set_child(outer)

        adj = sw.get_vadjustment()

        def check_end(*_a):
            # also when the whole text fits without scrolling
            at_end = adj.get_value() + adj.get_page_size() >= adj.get_upper() - 2
            if at_end:
                agree.set_sensitive(True)
                hint.set_visible(False)
        for sig in ("value-changed", "changed"):
            adj.connect(sig, check_end)

        def on_agree(*_a):
            win.close()
            chk = self.consent_checks.get("privacy")
            if country is not self.country or chk is None:
                return                         # the country changed meanwhile
            if not chk.get_active():
                self._consent_guard = True
                chk.set_active(True)
                self._consent_guard = False
            countries.set_consent(self.s, country, "privacy", True, time.time())
            self.s.save()
            self._sensitive()
        agree.connect("clicked", on_agree)
        cancel.connect("clicked", lambda *_a: win.close())
        win.present()
        return win

    def _area_changed(self):
        i = self.area_dd.get_selected()
        new = self.country.areas[i - 1].id if i > 0 else ""
        if new != self.s.get("dvbi_area", ""):
            self.s["dvbi_area"] = new
            self.s["dvbi_region"] = ""        # the list's region is chosen again
            self.s.save()
        self._sensitive()

    def _postcode_changed(self):
        """Suggest the fixed region from the postcode while it is still open."""
        pc = self.postcode.get_text().strip()
        if self.area_dd is not None and self.area_dd.get_selected() == 0 and \
                countries.valid_postcode(self.country, pc):
            a = countries.area_for_postcode(self.country, pc)
            if a is not None:
                self.area_dd.set_selected(self.country.areas.index(a) + 1)
        self._sensitive()

    def _registry_edited(self):
        urls = [u for u in self.registry_entry.get_text().split()
                if u.startswith(("http://", "https://"))]
        defaults = countries.registries_for(self.country)
        self.s["dvbi_registries"] = list(self.country.registries) \
            if not urls or urls == defaults else urls
        self.s.save()
        self.registry_entry.set_text(" ".join(countries.registries_for(self.country, self.s)))
        if self._ack_ok():
            self._load_registry()

    def _use_list_url(self):
        url = self.list_entry.get_text().strip()
        if not url:
            return
        if "://" not in url:
            url = "https://" + url
        if not url.startswith(("http://", "https://")):
            self.status.set_text(_("Please enter a web address (https://…)."))
            return
        if not self._ack_ok():
            self.status.set_text(_("Please confirm the privacy notice first."))
            return
        s = self.s
        if url != s.get("dvbi_list_url"):
            self._forget_label()
        s["dvbi_list_url"] = url
        s["dvbi_list_name"] = urllib.parse.urlsplit(url).netloc or url
        s["dvbi_list_manual"] = True
        s["dvbi_last_modified"] = s["dvbi_etag"] = s["dvbi_region"] = ""
        s["dvbi_privacy_ack"] = True
        s.save()
        self.lists.unselect_all()
        self._run(force=True, region=None)

    def start(self):
        """Called when the Internet page is shown: ask the registry only then,
        not each time the preferences open."""
        if not self._started:
            self._started = True
            if self.country_code and self._ack_ok():
                self._load_registry()

    # ------------------------------------------------------------------ state
    def _selected_offer(self):
        row = self.lists.get_selected_row()
        if row is not None and 0 <= row.get_index() < len(self.offers):
            return self.offers[row.get_index()]
        return None

    def _region_ok(self):
        """A postcode, a region from the fixed list, or the nationwide list."""
        pc = self.postcode.get_text().strip()
        if pc:
            return countries.valid_postcode(self.country, pc)
        if self.area_dd is not None:
            return self.area_dd.get_selected() > 0
        return self.nationwide.get_active()

    def _ack_ok(self):
        """The confirmation the profile asks for is given (or none is asked)."""
        return self.ack is None or self.ack.get_active()

    def _sensitive(self):
        ok = self._ack_ok()
        self.load_btn.set_sensitive(ok)
        self.postcode.set_sensitive(ok and not self.nationwide.get_active())
        if self.area_dd is not None:
            self.area_dd.set_sensitive(ok)
        has_list = self._selected_offer() is not None or bool(self.s.get("dvbi_list_url"))
        busy = self.app._dvbi_busy
        self.install_btn.set_sensitive(ok and has_list and self._region_ok() and not busy)
        configured = bool(self.s.get("dvbi_list_url"))
        self.update_btn.set_sensitive(ok and configured and not busy)
        self.remove_btn.set_sensitive(
            any(not c.dvbi_block for c in self.app.db.dvbi_channels()) or configured)

    def _show_regions(self, regions, selected=""):
        self.region_ids = [r.id for r in regions]
        self.region_dd.set_model(Gtk.StringList.new([r.name for r in regions]))
        if selected in self.region_ids:
            self.region_dd.set_selected(self.region_ids.index(selected))
        visible = len(regions) > 1
        self.region_lbl.set_visible(visible)
        self.region_dd.set_visible(visible)

    def _busy(self, on, text=""):
        if on:
            self.spinner.start()
        else:
            self.spinner.stop()
        if text:
            self.status.set_text(text)
        self._sensitive()

    def _clear_lists(self):
        self.offers = []
        while (row := self.lists.get_row_at_index(0)) is not None:
            self.lists.remove(row)

    # ------------------------------------------------------------------ registry
    def _load_registry(self):
        self.s["dvbi_privacy_ack"] = True
        self.load_btn.set_sensitive(False)
        self._busy(True, _("Asking the service list registry…"))
        code = self.country.code

        def work_registries():
            dvbi_lists.refresh()               # dvbi-lists.json, at most once a day
            return countries.registries_for(self.country, self.s)
        registries = countries.registries_for(self.country, self.s)
        if not registries:                     # "Other": nothing entered yet
            self.registry_exp.set_expanded(True)
            self._busy(False, _("Enter the address of a registry or of a service list."))
            if dvbi.known_offerings(code):     # the test lists LinDVB knows
                self._registry_done(code, [], "", "")
                self.status.set_text(_("Enter the address of a registry or of a service list."))
            return

        def work():
            try:
                offers, used = dvbi.query_registry(work_registries(), country=code)
                GLib.idle_add(self._registry_done, code, offers, used, "")
            except dvbi.DVBIError as e:
                GLib.idle_add(self._registry_done, code, [], "", str(e))
        threading.Thread(target=work, daemon=True).start()

    def _registry_done(self, code, offers, used, error):
        self._busy(False)
        if code != self.country.code:          # the country changed meanwhile
            return False
        self.load_btn.set_sensitive(self._ack_ok())
        known = dvbi.known_offerings(code)
        if error and not known:
            self.status.set_text(_("The registry could not be reached: {error}").format(error=error))
            return False
        # the lists LinDVB knows come after the registry's (or alone when
        # the registry could not be reached)
        offers = dvbi.merge_offerings(offers, known)
        self._clear_lists()
        self.offers = offers
        current = self.s.get("dvbi_list_url")
        select = None
        for i, o in enumerate(offers):
            r = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_start=8,
                        margin_end=8, margin_top=6, margin_bottom=6)
            head = Gtk.Box(spacing=8)
            head.append(Gtk.Label(label=o.name, xalign=0, hexpand=True,
                                  css_classes=["heading"] if o.default else []))
            tags = []
            if o.default:
                tags.append(_("Default"))
            if o.official:
                tags.append("✓ official")          # IT-8: mark checked lists
            if tags:
                head.append(Gtk.Label(label=" · ".join(tags), css_classes=["lv-hint"]))
            r.append(head)
            sub = o.provider
            if o.delivery:
                sub += (" — " if sub else "") + ", ".join(d.upper() for d in o.delivery)
            if sub:
                r.append(Gtk.Label(label=sub, xalign=0, css_classes=["lv-hint"]))
            if o.note:
                warn = o.note == countries.access_note(o.url)
                r.append(Gtk.Label(label=("⚠ " if warn else "") + _(o.note), xalign=0,
                                   wrap=True, css_classes=["lv-hint"]))
            self.lists.append(r)
            if o.url == current or (select is None and not current and i == 0):
                select = i
        if select is not None:
            self.lists.select_row(self.lists.get_row_at_index(select))
        n_known = sum(1 for o in offers if o.known)
        if error:
            text = _("The registry could not be reached: {error}").format(error=error)
        elif len(offers) > n_known:
            text = _("{v0} service lists from {netloc}").format(
                v0=len(offers) - n_known, netloc=urllib.parse.urlsplit(used).netloc)
        else:
            text = _("The registry offers no service list for {country}.").format(
                country=_(self.country.name))
        if n_known:
            text += "\n" + _("{n} more lists that LinDVB knows.").format(n=n_known)
        self.status.set_text(text)
        self._sensitive()
        return False

    # ------------------------------------------------------------------ install
    def _install(self, nationwide=None):
        if nationwide is not None:
            if nationwide:
                self.postcode.set_text("")
            if not self.country.areas:         # else the region from the fixed list
                self.nationwide.set_active(nationwide)
        offer = self._selected_offer()
        postcode = "" if self.nationwide.get_active() else self.postcode.get_text().strip()
        if postcode and not countries.valid_postcode(self.country, postcode):
            message(self.get_root(), _("Please enter a postcode with {n} digits").format(
                n=self.country.postcode_digits))
            return
        region = None
        if self.region_dd.get_visible() and self.region_ids:
            region = self.region_ids[self.region_dd.get_selected()]
        s = self.s
        changed = offer is not None and offer.url != s.get("dvbi_list_url") or \
            postcode != s.get("dvbi_postcode", "")
        if offer is not None:
            if offer.url != s.get("dvbi_list_url"):
                self._forget_label()
            s["dvbi_list_url"], s["dvbi_list_name"] = offer.url, offer.name
            s["dvbi_list_manual"] = False
        if changed:
            # a new list or postcode: the first request goes without the
            # caching headers (IT-18), the region is chosen again
            s["dvbi_last_modified"] = s["dvbi_etag"] = ""
            s["dvbi_region"] = ""
            region = None
        s["dvbi_postcode"] = postcode
        s["dvbi_privacy_ack"] = True
        s.save()
        self._run(force=True, region=region)

    def _update(self):
        self._run(force=True, region=None)

    def _run(self, force, region):
        if self.app.update_dvbi(force=force, region=region, done=self._done):
            self._busy(True, _("Loading the service list…"))

    def _done(self, res, msg):
        self._busy(False, msg)
        self._show_label_hint()
        self.current_lbl.set_text(_("In use: {v0}").format(
            v0=self.s.get('dvbi_list_name') or self.s.get('dvbi_list_url')))
        if res.error_code:
            self._ask_after_error(res.error_code)
            return
        if res.service_list is not None:
            cands = res.regions if len(res.regions) > 1 else []
            if cands:
                self.status.set_text(msg + _("\nChoose your region and press Install again."))
            self._show_regions(cands, res.region)
            self._show_packages(res.packages)

    def _ask_after_error(self, code):
        """IT-5: tell the user and offer to try again or the nationwide list."""
        if code == dvbi.ACCESS_REFUSED:
            note = countries.access_note(self.s.get("dvbi_list_url", ""))
            message(self.get_root(), _("The server of the service list refuses access (HTTP 403)."),
                    (_(note) + "\n\n" if note else "") +
                    _("It only serves receivers it knows. The last channel list stays in use; "
                      "choose another list."))
            return
        if code == "ERROR_INVALID_POSTCODE":
            text, first = _("The service list does not know this postcode."), _("Enter Again")
        else:
            text, first = _("The service list server answered {code}.").format(code=code), \
                _("Try Again")
        dlg = Gtk.AlertDialog(message=text, detail=_("You can try again or use the nationwide "
                              "list without a postcode."),
                              buttons=[first, _("Nationwide List"), _("Cancel")],
                              cancel_button=2, default_button=0)

        def chosen(d, result):
            try:
                i = d.choose_finish(result)
            except GLib.Error:
                return
            if i == 0:
                if code == "ERROR_INVALID_POSTCODE":
                    self.postcode.grab_focus()
                else:
                    self._install()
            elif i == 1:
                self._install(nationwide=True)
        dlg.choose(self.get_root(), None, chosen)

    def _show_label_hint(self):
        auto = self.s.get("dvbi_list_auto_label", "")
        self.label_entry.set_placeholder_text(auto or _("The name the list gives itself"))

    def _forget_label(self):
        """Another list: its own name, not the one set for the last list."""
        self.s["dvbi_list_label"] = self.s["dvbi_list_auto_label"] = ""
        self.label_entry.set_text("")
        self._show_label_hint()

    def _label_edited(self):
        """Keep the name and rename the DVB-I channels already in the list."""
        text = self.label_entry.get_text().strip()
        if text == (self.s.get("dvbi_list_label") or ""):
            return
        self.s["dvbi_list_label"] = text
        new = text or self.s.get("dvbi_list_auto_label", "")
        db = self.app.db
        old = {c.root for c in db.channels if c.dvbi_id}
        if new:
            for c in db.channels:
                if c.dvbi_id:
                    c.root = new
            listfilter.rename_group(self.s, "dvbi", old, new)   # the filter stays on the list
            db.save()
            if self.app.window:
                self.app.window.reload_channels()
        self.s.save()

    def _set(self, key, value):
        self.s[key] = value
        self.s.save()

    def _guide_toggled(self, on):
        self.s["dvbi_guide"] = on
        self.s.save()
        channels.DVBI_GUIDE_FIRST = on      # XMLTV again for these channels when off
        self.app.epg.notify()
        if on and self.s.get("dvbi_privacy_ack") and self.app.db.dvbi_channels():
            self.app.update_dvbi_guide()

    def _remove(self):
        """The country's list goes; the lists added beside it stay."""
        removed = self.app.db.remove_dvbi_block("")
        dvbi.reload_lists_after(self.s, "")
        for k in ("dvbi_list_url", "dvbi_list_name", "dvbi_region", "dvbi_last_modified",
                  "dvbi_etag", "dvbi_list_auto_label"):
            self.s[k] = ""
        self.s["dvbi_last_check"] = 0
        self.s.save()
        self.app.db.save()
        if self.app.window:
            self.app.window.reload_channels()
        self.current_lbl.set_text(_("No DVB-I list is in use."))
        self.status.set_text(_("{removed} DVB-I channels removed").format(removed=removed))
        self._show_own_lists()
        self._sensitive()
        if dvbi.own_lists(self.s) and hasattr(self.app, "dvbi_next"):
            self.app.dvbi_next()           # what the added lists shared with it comes back
