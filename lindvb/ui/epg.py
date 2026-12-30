# SPDX-License-Identifier: GPL-2.0-or-later
"""Programme guide window: what's on now, per channel, timeline and search."""

import hashlib
import os
import re
import threading
import time

from gi.repository import Gdk, Gio, GLib, GObject, Gtk, Pango

from ..config import CACHE_DIR
from ..descriptors import features, ratings, styles
from ..hbbtv import country_for
from ..contentguide import AUDIO_DESCRIPTION, SIGN_LANGUAGE, SUBTITLES, access_icons, badges, image_url
from ..guidejobs import run_slices
from .common import (Row, day, dropdown, feature_sign, fill, hm, make_column_view, rating_label,
                     scrolled, selected)
from . import guidebook
from ..i18n import _, strftime as ui_strftime

ROW_H = 34
FIRST_SLICE = 0.1       # seconds a refresh may take at once ...
SLICE = 0.015           # ... and the slices it goes on in on the main loop
PASS_PAUSE = 4          # new guide data: rest this many times as long as it took
IMAGE_DIR = CACHE_DIR / "dvbi" / "images"
# Now/next filter (DTVP IT-16: let viewers find programmes with these features)
ACCESS_FILTERS = [(_("All programmes"), None), (_("With audio description"), AUDIO_DESCRIPTION),
                  (_("With subtitles"), SUBTITLES)]


def _title(e):
    b = badges(e)
    return f"{e.title}  {b}" if b else e.title


def _title_icons(e):
    """Symbols after the title (audio description: the crossed-out eye)."""
    return [(name, _(a)) for name, a in access_icons(e)]
PX_PER_MIN = 4
NAME_W = 150
# Start widths of the list columns; the user's own widths are saved per view.
COL_WIDTHS = {"now": [180, 60, 60, 380, 160],
              "channel": [110, 60, 80, 320, 260],
              "search": [180, 110, 60, 420]}
WIDTHS_KEY = "epg_column_widths"
PANE_KEY = "epg_details_divider"


MAGAZINE_SIZE_KEY = "epg_magazine_window"


class EPGWindow(Gtk.Window):
    def __init__(self, app, parent, channel=None):
        super().__init__(title=_("Programme Guide"), transient_for=parent,
                         default_width=1000, default_height=720)
        self.app = app
        self.parent = parent
        self.selected_event = None      # (channel, event)
        self._image_url = ""
        self.chans = [c for c in app.db.channels]
        # Channel to focus in every view: the one asked for, else the one playing.
        focus = channel or getattr(app.window, "current", None)
        self.focus_key = focus.key if focus else None
        self._initial = True
        self._pass = 0                  # refresh() goes on in this main loop source
        self._pass_wait = 0             # the next refresh() waits for its time
        self._pass_took = 0.0
        self._pass_end = 0.0
        self._again = False             # the guide changed while refresh() ran
        self._timeline_rows = []
        self._t0 = (int(time.time()) // 1800) * 1800
        self._normal_size = None        # the size before the magazine made it bigger
        self._big_size = None

        saved = app.settings.get(WIDTHS_KEY)
        self._saved_widths = saved if isinstance(saved, dict) else {}
        self._synced_key = None         # Now/Next channel last shown on "Per Channel"
        nb = Gtk.Notebook()
        nb.append_page(self._now_page(), Gtk.Label(label=_("Now / Next")))
        nb.append_page(self._channel_page(focus), Gtk.Label(label=_("Per Channel")))
        nb.append_page(self._timeline_page(), Gtk.Label(label=_("TV Guide")))
        # the programme magazine: its details open on a click, below
        self.magazine = guidebook.MagazineView(
            app, self.chans, self.focus_key, self._magazine_select,
            lambda _c, _e: self.on_record_button())
        self.magazine_page = nb.append_page(self.magazine.widget,
                                            Gtk.Label(label=_("Programme Magazine")))
        nb.append_page(self._search_page(), Gtk.Label(label=_("Search")))
        self.nb = nb
        if channel:
            nb.set_current_page(1)
            self._synced_key = channel.key
        nb.connect("switch-page", self._on_switch_page)

        _install_css()
        self.insert_action_group("epg", self._actions())
        # the guide on top, the details below; the divider stays where the
        # user put it (the details keep room for a few lines of text)
        pos = app.settings.get(PANE_KEY)
        paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL,
                          position=pos if isinstance(pos, int) and pos > 100 else 380,
                          shrink_end_child=False)
        self.paned = paned
        paned.set_start_child(nb)
        lower = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                        margin_start=10, margin_end=10, margin_top=8, margin_bottom=8)
        lower.append(self._action_bar())
        lower.append(Gtk.Separator())
        lower.append(self._details_area())
        paned.set_end_child(lower)
        self.lower = lower
        self.set_child(paned)
        self.refresh()
        self._initial = False
        self._select(selected(self.ch_sel if channel else self.now_sel))
        app.epg.listeners.append(self._guide_changed)
        timers = getattr(app, "timers", None)
        self._timers_hid = timers.connect("changed", self._on_timers_changed) \
            if isinstance(timers, GObject.Object) else None
        self.connect("close-request", self._on_close)
        self.connect("destroy", self._unwatch_timers)

    def _unwatch_timers(self, *_):
        if self._timers_hid is not None:
            self.app.timers.disconnect(self._timers_hid)
            self._timers_hid = None

    def show_channel(self, channel):
        """The guide of *channel* on "Per Channel": the guide asked for again
        from a channel's menu while it is open."""
        idx = next((i for i, c in enumerate(self.chans) if c.key == channel.key), None)
        if idx is None:
            return
        self.focus_key = channel.key
        self.nb.set_current_page(1)
        self._synced_key = channel.key
        if idx != self.ch_dd.get_selected():
            self.ch_dd.set_selected(idx)

    def _on_close(self, *_):
        self.app.epg.listeners.remove(self._guide_changed)
        self._pass_stop()
        self.magazine.close()
        self._unwatch_timers()
        self._save_widths()
        pos = self.paned.get_position()
        if pos > 100 and pos != self.app.settings.get(PANE_KEY):
            self.app.settings[PANE_KEY] = pos
            self.app.settings.save()
        return False

    def _widths(self, name):
        """Saved column widths of a list view, else the defaults."""
        default = COL_WIDTHS[name]
        saved = self._saved_widths.get(name)
        if isinstance(saved, list) and len(saved) == len(default) \
                and all(isinstance(w, int) and w > 0 for w in saved):
            return saved
        return default

    def _save_widths(self):
        """Remember the column widths the user set for the next time."""
        widths = {}
        for name, view in (("now", self.now_view), ("channel", self.ch_view),
                           ("search", self.s_view)):
            cols = view.get_columns()
            ws = [cols.get_item(i).get_fixed_width() for i in range(cols.get_n_items())]
            if all(w > 0 for w in ws):
                widths[name] = ws
        if widths and widths != self._saved_widths:
            self.app.settings[WIDTHS_KEY] = widths
            self.app.settings.save()

    def _on_switch_page(self, _nb, _page, num):
        """Show the channel focused on "Now / Next" on "Per Channel" too; the
        magazine shows its details only once a programme is clicked."""
        on_magazine = num == getattr(self, "magazine_page", -1)
        self._magazine_size(on_magazine)
        self.close_details.set_visible(on_magazine)
        self.lower.set_visible(not on_magazine or self.magazine.selected is not None)
        if num != 1:
            return
        row = selected(self.now_sel)
        if not row or row[0].key == self._synced_key:
            return              # keep a channel the user picked here meanwhile
        self._synced_key = row[0].key
        idx = next((i for i, c in enumerate(self.chans) if c.key == row[0].key), None)
        if idx is not None and idx != self.ch_dd.get_selected():
            self.ch_dd.set_selected(idx)
        else:
            self._select(selected(self.ch_sel))

    def _magazine_size(self, on_magazine):
        """The magazine opens the window to a bigger frame (a page of a
        printed magazine needs room); the other tabs go back to the size the
        window had. The magazine's own size is kept once the user changes it."""
        if self.is_maximized() or self.is_fullscreen():
            return
        w, h = self.get_width() or self.get_default_size()[0], \
            self.get_height() or self.get_default_size()[1]
        if on_magazine and self._normal_size is None:
            self._normal_size = (w, h)
            self.set_default_size(*self._magazine_frame())
        elif not on_magazine and self._normal_size is not None:
            if (w, h) not in (tuple(self._big_size or ()), self._normal_size):
                # the user gave the magazine a size of its own
                self.app.settings[MAGAZINE_SIZE_KEY] = [w, h]
                try:
                    self.app.settings.save()
                except (OSError, AttributeError):
                    pass
            self.set_default_size(*self._normal_size)
            self._normal_size = None

    def _magazine_frame(self):
        """The magazine's size: the one the user left it at, else most of
        the screen (at most 1600 x 1050)."""
        saved = self.app.settings.get(MAGAZINE_SIZE_KEY)
        area = None
        try:
            surface = self.get_surface()
            mon = self.get_display().get_monitor_at_surface(surface) if surface else None
            area = mon.get_geometry() if mon is not None else None
        except (AttributeError, TypeError):
            area = None
        max_w, max_h = (int(area.width * 0.94), int(area.height * 0.9)) if area else (1600, 1050)
        if isinstance(saved, (list, tuple)) and len(saved) == 2:
            size = (min(int(saved[0]), max_w), min(int(saved[1]), max_h))
        else:
            size = (min(1600, max_w), min(1050, max_h))
        size = (max(size[0], self.get_width()), max(size[1], self.get_height()))
        self._big_size = size
        return size

    # -- details --------------------------------------------------------------
    def _actions(self):
        """Window actions behind the Record and More menus."""
        group = Gio.SimpleActionGroup()
        for name, fn in (("watch-start", self.on_watch_from_start),
                         ("record-options", self.on_record_options),
                         ("series", self.on_series), ("cancel-series", self.on_cancel_series),
                         ("web", self.on_web)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda _a, _p, fn=fn: fn())
            group.add_action(a)
        self.start_action = group.lookup_action("watch-start")
        self.start_action.set_enabled(False)
        self.cancel_series_action = group.lookup_action("cancel-series")
        self.cancel_series_action.set_enabled(False)
        return group

    def _action_bar(self):
        """The main actions as buttons, the rarer ones in menus."""
        bar = Gtk.Box(spacing=6)
        watch = _icon_button(_("Watch"), "media-playback-start-symbolic")
        watch.add_css_class("suggested-action")
        watch.connect("clicked", lambda _b: self.on_watch())
        bar.append(watch)
        # Record with a menu for the timer options and series recordings
        rec = Gtk.Box(css_classes=["linked"])
        rec_btn = _icon_button(_("Record"), "media-record-symbolic")
        rec_btn.connect("clicked", lambda _b: self.on_record_button())
        self.rec_btn = rec_btn
        rec_menu = Gio.Menu()
        rec_menu.append(_("Record with Options…"), "epg.record-options")
        rec_menu.append(_("Record Series"), "epg.series")
        rec_menu.append(_("Cancel Series Recording…"), "epg.cancel-series")
        rec.append(rec_btn)
        rec.append(Gtk.MenuButton(icon_name="pan-down-symbolic", menu_model=rec_menu,
                                  tooltip_text=_("More options")))
        bar.append(rec)
        self.remind_btn = _icon_button(_("Remind Me"), "alarm-symbolic")
        self.remind_btn.connect("clicked", lambda _b: self.on_remind())
        bar.append(self.remind_btn)
        bar.append(Gtk.Box(hexpand=True))
        export = Gtk.Button(icon_name="document-save-symbolic",
                            tooltip_text=_("Export the guide as XMLTV"))
        export.connect("clicked", lambda _b: self.app.window.on_export_epg())
        bar.append(export)
        more = Gio.Menu()
        more.append(_("Watch from the Start"), "epg.watch-start")
        more.append(_("Search Web"), "epg.web")
        bar.append(Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=more,
                                  tooltip_text=_("More options")))
        # the programme magazine hides its details again
        self.close_details = Gtk.Button(icon_name="window-close-symbolic", visible=False,
                                        tooltip_text=_("Hide the details"),
                                        css_classes=["flat", "circular"])
        self.close_details.connect("clicked", lambda _b: self._hide_magazine_details())
        bar.append(self.close_details)
        return bar

    def _magazine_select(self, channel, event):
        self.lower.set_visible(True)
        self._select((channel, event))

    def _hide_magazine_details(self):
        self.lower.set_visible(False)
        self.magazine.clear_selection()

    def _details_area(self):
        """Picture, title, subheading, facts as chips and the description."""
        # programme image from the DVB-I content guide
        self.image = _Thumb(can_shrink=True, content_fit=Gtk.ContentFit.COVER,
                            visible=False, valign=Gtk.Align.START,
                            overflow=Gtk.Overflow.HIDDEN, css_classes=["epg-thumb"])
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        head = Gtk.Box(spacing=8)
        self.title_lbl = Gtk.Label(xalign=0, wrap=True, selectable=True,
                                   wrap_mode=Pango.WrapMode.WORD_CHAR, css_classes=["epg-title"])
        self.episode_lbl = Gtk.Label(xalign=0, valign=Gtk.Align.BASELINE,
                                     css_classes=["epg-title", "dim-label"])
        self.title_lbl.set_valign(Gtk.Align.BASELINE)
        head.append(self.title_lbl)
        head.append(self.episode_lbl)
        text.append(head)
        self.sub_lbl = Gtk.Label(xalign=0, wrap=True, selectable=True,
                                 wrap_mode=Pango.WrapMode.WORD_CHAR,
                                 css_classes=["epg-sub", "dim-label"])
        text.append(self.sub_lbl)
        self.chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6,
                                 row_spacing=6, homogeneous=False, max_children_per_line=12,
                                 margin_top=8, valign=Gtk.Align.START)
        text.append(self.chips)
        # the whole description, scrolling on its own below the heading
        self.desc_lbl = Gtk.Label(xalign=0, yalign=0, wrap=True, selectable=True,
                                  wrap_mode=Pango.WrapMode.WORD_CHAR, valign=Gtk.Align.START,
                                  css_classes=["epg-desc"], margin_end=12)
        self.desc_sw = Gtk.ScrolledWindow(hexpand=True, vexpand=True, margin_top=10,
                                          hscrollbar_policy=Gtk.PolicyType.NEVER,
                                          overlay_scrolling=False)
        self.desc_sw.set_child(self.desc_lbl)
        grid = Gtk.Grid(column_spacing=16)
        grid.attach(self.image, 0, 0, 1, 2)
        grid.attach(text, 1, 0, 1, 1)
        grid.attach(self.desc_sw, 1, 1, 1, 1)
        grid.set_size_request(-1, 200)
        return grid

    # -- pages ------------------------------------------------------------------
    def _now_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        top = Gtk.Box(spacing=6, margin_start=6, margin_top=6)
        self.at_dd = dropdown([_("Now"), _("Next"), "20:15", "22:00"])
        self.at_dd.connect("notify::selected", lambda *_: self.refresh())
        # all channels or one favourites list (the one shown in the channel
        # list, else the one used last)
        favs = self.app.favs
        self.only_fav = dropdown([_("All channels")] + ["★ " + n for n in favs.names()])
        self.only_fav.set_tooltip_text(_("Only the channels of a favourites list"))
        win = self.app.window
        i = win.current_fav_list() if win is not None and hasattr(win, "current_fav_list") \
            else None
        if i is not None and getattr(win, "_list_fav", None) is not None:
            self.only_fav.set_selected(i + 1)
        self.only_fav.connect("notify::selected", lambda *_: self.refresh())
        self.access_dd = dropdown([label for label, _a in ACCESS_FILTERS])
        self.access_dd.set_tooltip_text(_("Accessibility features (DVB-I programme guide)"))
        self.access_dd.connect("notify::selected", lambda *_: self.refresh())
        top.append(Gtk.Label(label=_("Show:")))
        top.append(self.at_dd)
        top.append(self.only_fav)
        top.append(self.access_dd)
        box.append(top)
        cols = [(_("Channel"), lambda r: r[0].name, False), (_("Start"), lambda r: hm(r[1].start), False),
                (_("End"), lambda r: hm(r[1].end), False),
                (_("Title"), lambda r: _title(r[1]), True, lambda r: _title_icons(r[1])),
                (_("Genre"), lambda r: r[1].genre, False)]
        self.now_view, self.now_store, self.now_sel = make_column_view(
            cols, lambda r: self.app.window.zap(r[0]), self._widths("now"))
        self.now_sel.connect("notify::selected-item", lambda s, _p: self._select(selected(s)))
        box.append(scrolled(self.now_view))
        return box

    def _channel_page(self, channel):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        names = [c.name for c in self.chans]
        self.ch_dd = Gtk.DropDown.new_from_strings(names or ["(no channels)"])
        self.ch_dd.set_enable_search(True)
        self.ch_dd.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        if channel:
            idx = next((i for i, c in enumerate(self.chans) if c.key == channel.key), 0)
            self.ch_dd.set_selected(idx)
        self.ch_dd.connect("notify::selected", lambda *_: self.refresh())
        self.ch_dd.set_margin_start(6)
        self.ch_dd.set_margin_top(6)
        self.ch_dd.set_halign(Gtk.Align.START)
        box.append(self.ch_dd)
        cols = [(_("Day"), lambda r: day(r[1].start), False), (_("Start"), lambda r: hm(r[1].start), False),
                (_("Duration"), lambda r: f"{r[1].duration // 60} min", False),
                (_("Title"), lambda r: _title(r[1]), True, lambda r: _title_icons(r[1])),
                (_("Subheading"), lambda r: r[1].subtitle, True)]
        self.ch_view, self.ch_store, self.ch_sel = make_column_view(
            cols, lambda r: self.on_record(), self._widths("channel"))
        self.ch_sel.connect("notify::selected-item", lambda s, _p: self._select(selected(s)))
        box.append(scrolled(self.ch_view))
        return box

    def _timeline_page(self):
        # self.tl has the size of the whole guide, takes the clicks and draws
        # nothing; self.tl_draw behind it is as big as the window's part of it
        # and draws just that. One area for all channels gave GTK a picture
        # 100,000 pixels high: a second for each redraw, gigabytes of memory
        # or an abort in its OpenGL renderer.
        self.tl = Gtk.DrawingArea()
        self.tl_draw = Gtk.DrawingArea(vexpand=True, hexpand=True)
        self.tl_draw.set_draw_func(self._draw_timeline)
        click = Gtk.GestureClick()
        click.connect("pressed", self._timeline_click)
        self.tl.add_controller(click)
        sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        sw.set_child(self.tl)
        self.tl_sw = sw
        for adj in (sw.get_hadjustment(), sw.get_vadjustment()):
            adj.connect("value-changed", lambda *_: self.tl_draw.queue_draw())
        page = Gtk.Overlay(vexpand=True, hexpand=True)
        page.set_child(self.tl_draw)
        page.add_overlay(sw)
        return page

    def _search_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        top = Gtk.Box(spacing=6, margin_start=6, margin_top=6)
        self.q = Gtk.SearchEntry(placeholder_text=_("Title or description"), hexpand=True)
        self.q.connect("activate", lambda *_: self.do_search())
        self.q_desc = Gtk.CheckButton(label=_("Include description"), active=True)
        self.q_case = Gtk.CheckButton(label=_("Case sensitive"))
        go = Gtk.Button(label=_("Search"))
        go.connect("clicked", lambda *_: self.do_search())
        for w in (self.q, self.q_desc, self.q_case, go):
            top.append(w)
        box.append(top)
        cols = [(_("Channel"), lambda r: r[0].name, False), (_("Day"), lambda r: day(r[1].start), False),
                (_("Start"), lambda r: hm(r[1].start), False),
                (_("Title"), lambda r: _title(r[1]), True, lambda r: _title_icons(r[1]))]
        self.s_view, self.s_store, self.s_sel = make_column_view(
            cols, lambda r: self.on_record(), self._widths("search"))
        self.s_sel.connect("notify::selected-item", lambda s, _p: self._select(selected(s)))
        box.append(scrolled(self.s_view))
        return box

    # -- data -------------------------------------------------------------------
    def _visible_channels(self):
        i = self.only_fav.get_selected() - 1
        if self.app.favs.valid(i):
            keys = {c.key for c in self.chans}
            return [c for c in self.app.favs.channels(i) if c.key in keys]
        return self.chans

    def refresh(self):
        """Fill every page again. The page of one channel comes at once; the
        whole channel list (Now / Next, the TV guide) is worked through in
        slices on the main loop: merging the guide of 13,000 channels took 7
        to 9 s, and the window did not answer meanwhile (hang.log of 30.12.).
        A small list is done before this returns."""
        self._fill_channel()
        self.magazine.refresh()
        self._pass_stop()
        self._again = False
        first = self._initial and not self._timeline_rows
        if first:
            self.now_store.remove_all()
        state = {"rows": [], "timeline": [], "first": first, "shown": 0,
                 "start": time.monotonic(), "drawn": time.monotonic()}
        steps = self._collect(state["rows"], state["timeline"])
        if not run_slices(steps, FIRST_SLICE, time.monotonic):
            self._pass_done(state)
            return
        self._pass = GLib.idle_add(self._pass_step, steps, state)

    def _collect(self, rows, timeline):
        """One channel per step: its programme for Now / Next goes into
        *rows*, its guide into *timeline*."""
        epg = self.app.epg
        sel = self.at_dd.get_selected()
        want = ACCESS_FILTERS[self.access_dd.get_selected()][1]
        now = time.time()
        t = None
        if sel > 1:
            hh, mm = (20, 15) if sel == 2 else (22, 0)
            lt = time.localtime(now)
            t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
        for c in self._visible_channels():
            if t is None:
                ev = epg.now_next(c.epg_key)[sel]
            else:
                ev = epg.at(c.epg_key, t)
            if ev and (want is None or want in (ev.access or [])):
                rows.append((c, ev))
            evs = epg.for_key(c.epg_key)
            if evs:
                timeline.append((c, evs))
            yield

    def _pass_step(self, steps, state):
        more = run_slices(steps, SLICE, time.monotonic)
        if not more:
            self._pass = 0
            self._pass_done(state)
            return False
        if state["first"] and time.monotonic() - state["drawn"] > 0.3:
            self._show_more(state)           # an empty window fills as it goes
        return True

    def _show_more(self, state):
        new = state["rows"][state["shown"]:]
        details = self.selected_event
        self.now_store.splice(self.now_store.get_n_items(), 0, [Row(r) for r in new])
        if details is not None and self.selected_event is not details:
            self._select(details)            # the first row chose itself
        state["shown"] += len(new)
        state["drawn"] = time.monotonic()

    def _pass_done(self, state):
        self._pass_took = time.monotonic() - state["start"]
        self._pass_end = time.monotonic()
        rows, first = state["rows"], state["first"]
        details = self.selected_event
        if first and rows and details is rows[0]:
            details = None                   # nobody chose it: it came first
        if state["shown"]:
            self._show_more(state)
            chosen = self.now_sel.get_selected() not in (0, Gtk.INVALID_LIST_POSITION)
        else:
            keep = None if first else selected(self.now_sel)
            now_key = keep[0].key if keep else self.focus_key
            fill(self.now_store, rows)
            chosen = False
        if not chosen:                       # else the user picked a row meanwhile
            if state["shown"]:
                now_key = self.focus_key
            self._focus_row(self.now_view, self.now_sel, rows,
                            lambda r: r[0].key == now_key)
        if details is not None:              # filling the list chose another row
            self._select(details)
        self._timeline_rows = state["timeline"]
        self._t0 = (int(time.time()) // 1800) * 1800
        self.tl.set_content_width(NAME_W + 24 * 60 * PX_PER_MIN)
        self.tl.set_content_height(max(1, len(self._timeline_rows)) * ROW_H + 24)
        self.tl_draw.queue_draw()
        if first:
            self._focus_timeline()
        if self._again:                      # the guide changed meanwhile
            self._again = False
            self._guide_changed()

    def _pass_stop(self):
        if self._pass:
            GLib.source_remove(self._pass)
            self._pass = 0
        if self._pass_wait:
            GLib.source_remove(self._pass_wait)
            self._pass_wait = 0

    def _guide_changed(self):
        """New guide data (the DVB guide comes in every few seconds): fill the
        pages again, but with a big channel list only now and then."""
        if self._pass:
            self._again = True
            return
        if self._pass_wait:
            return
        rest = self._pass_end + PASS_PAUSE * self._pass_took - time.monotonic()
        if rest <= 0.1:
            self.refresh()
            return

        def later():
            self._pass_wait = 0
            self.refresh()
            return False
        self._pass_wait = GLib.timeout_add(int(rest * 1000), later)

    def _fill_channel(self):
        """The page "Per Channel"."""
        if not self.chans:
            return
        keep = None if self._initial else selected(self.ch_sel)
        now = time.time()
        c = self.chans[self.ch_dd.get_selected()]
        evs = [(c, e) for e in self.app.epg.for_key(c.epg_key)]
        fill(self.ch_store, evs)
        if keep and keep[0].key == c.key:
            match = lambda r: r[1].start == keep[1].start
        else:
            match = lambda r: r[1].end > now
        self._focus_row(self.ch_view, self.ch_sel, evs, match)

    def _focus_row(self, view, sel, rows, match):
        """Select and scroll to the first row matching, else the first row."""
        if not rows:
            return
        i = next((i for i, r in enumerate(rows) if match(r)), 0)
        sel.set_selected(i)
        if hasattr(view, "scroll_to"):          # GTK >= 4.12
            GLib.idle_add(lambda: (view.scroll_to(i, None, Gtk.ListScrollFlags.NONE, None), False)[1])

    def _focus_timeline(self):
        r = next((i for i, (c, _e) in enumerate(self._timeline_rows) if c.key == self.focus_key), None)
        if r is None:
            return
        adj = self.tl_sw.get_vadjustment()
        y = 24 + r * ROW_H

        def apply(*_):
            page = adj.get_page_size()
            if page <= 0:
                return
            adj.set_value(max(0, min(y - page / 3, adj.get_upper() - page)))
            adj.disconnect(hid)
        hid = adj.connect("changed", apply)

    def do_search(self):
        text = self.q.get_text().strip()
        if not text:
            return
        by_key = {}
        for c in self.chans:
            by_key.setdefault(c.epg_key, c)
        res = [(by_key[k], e) for k, e in self.app.epg.search(text, self.q_desc.get_active(),
                                                              self.q_case.get_active()) if k in by_key]
        fill(self.s_store, sorted(res, key=lambda r: r[1].start))

    def _select(self, row):
        if not row:
            return
        self.selected_event = row
        self._update_remind_button()
        self._update_rec_button()
        c, e = row
        # without the marks a guide put into the title ("[字]", "(Wdh.)"):
        # the symbols below show them
        title, episode = _split_episode(features.title_marks(e.title)[0] or e.title)
        self.title_lbl.set_text(title)
        self.episode_lbl.set_text(episode)
        self.episode_lbl.set_visible(bool(episode))
        self.sub_lbl.set_text(e.subtitle or "")
        self.sub_lbl.set_visible(bool(e.subtitle))
        self.chips.remove_all()
        facts = [f"{day(e.start)}  {hm(e.start)}–{hm(e.end)}", f"{e.duration // 60} min"]
        facts += _more_facts(e)
        facts += [_(a) for a in e.access or []
                  if a not in (AUDIO_DESCRIPTION, SUBTITLES, SIGN_LANGUAGE)]
        for i, fact in enumerate([c.name] + facts):
            css = ["epg-chip"] + (["epg-chip-accent"] if i == 0 else [])
            self.chips.append(Gtk.Label(label=fact, halign=Gtk.Align.START, css_classes=css))
            if i == 0:
                self._rec_chip(c, e)
        # the age rating, the way the broadcaster's country writes it
        rating, colour = ratings.event_rating(e, country_for(self.app.settings, c))
        if rating:
            self.chips.append(rating_label(rating, colour, ["epg-chip"]))
        # what the programme offers (black and white, 5.1, original language,
        # clear speech, audio description, subtitles ...), with its symbol or
        # the mark of the style the viewer knows (lindvb.descriptors.styles)
        style = styles.app_style(self.app.settings, self.chans)
        for f in features.event_features(e):
            label = _(features.LABELS[f])
            chip = Gtk.Box(spacing=5, halign=Gtk.Align.START, css_classes=["epg-chip"],
                           tooltip_text=label)
            sign = feature_sign(style, f)
            if sign is not None:
                chip.append(sign)
            chip.append(Gtk.Label(label=label))
            self.chips.append(chip)
        # a warning about the content (UK guidance) comes first
        advisory = getattr(e, "advisory", "")
        desc = "\n\n".join(x for x in (f"⚠ {advisory}" if advisory else "",
                                        e.description or "", _credits(e)) if x)
        self.desc_lbl.set_text(desc)
        self.desc_lbl.set_visible(bool(desc))
        self.desc_sw.get_vadjustment().set_value(0)
        self._show_image(e.image, bool(e.programme_id))

    def _rec_chip(self, c, e):
        """"● Rec" when a timer records the programme."""
        timers = getattr(self.app, "timers", None)
        t = timers.timer_for(c.key, e.start, e.end) if timers is not None else None
        if t is None:
            return
        chip = Gtk.Box(spacing=5, halign=Gtk.Align.START, css_classes=["epg-chip", "epg-rec"],
                       tooltip_text=_(t.status))
        if t.series:
            chip.append(_series_rec_symbol())
        else:
            chip.append(Gtk.Label(label="●", css_classes=["epg-rec-dot"]))
        chip.append(Gtk.Label(label="Rec"))
        self.chips.append(chip)

    def _on_timers_changed(self, *_):
        if self.selected_event:
            self._select(self.selected_event)

    def _show_image(self, url, dvbi=True):
        """Programme image (DVB-I: IT-6, 640 px wide; XMLTV: as linked),
        downloaded once into the cache."""
        self._image_url = url
        if not url:
            self.image.set_visible(False)
            return
        url = image_url(url) if dvbi else url
        path = str(IMAGE_DIR / (hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()[:20] + ".img"))
        if os.path.exists(path):
            self._set_image(path, self._image_url)
            return
        self.image.set_visible(False)
        want = self._image_url

        def work():
            from ..dvbi import DVBIError, fetch
            try:
                data = fetch(url).data
                os.makedirs(IMAGE_DIR, exist_ok=True)
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
            except (DVBIError, OSError):
                return
            GLib.idle_add(self._set_image, path, want)
        threading.Thread(target=work, daemon=True).start()

    def _set_image(self, path, want):
        if want != self._image_url:
            return False
        try:
            self.image.set_paintable(Gdk.Texture.new_from_filename(path))
            self.image.set_visible(True)
        except GLib.Error:
            self.image.set_visible(False)
        return False

    # -- timeline drawing -------------------------------------------------------
    def _draw_timeline(self, _area, cr, w, h):
        fg = self.get_color()
        left = self.tl_sw.get_hadjustment().get_value()
        top = self.tl_sw.get_vadjustment().get_value()
        cr.rectangle(0, 0, w, h)
        cr.clip()
        cr.translate(-left, -top)
        h = min(h + top, 24 + len(self._timeline_rows) * ROW_H)
        r0 = max(0, int((top - 24) // ROW_H))
        rows = self._timeline_rows[r0:int((h - 24) // ROW_H) + 1]
        cr.set_font_size(12)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.8)
        for i in range(0, 24 * 2):
            x = NAME_W + i * 30 * PX_PER_MIN
            cr.move_to(x + 3, 15)
            cr.show_text(hm(self._t0 + i * 1800))
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.15)
            cr.rectangle(x, 20, 1, h)
            cr.fill()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.8)
        nowx = NAME_W + (time.time() - self._t0) / 60 * PX_PER_MIN
        for r, (c, evs) in enumerate(rows, r0):
            y = 24 + r * ROW_H
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.9)
            cr.move_to(4, y + 21)
            cr.show_text(c.name[:20])
            for e in evs:
                x0 = NAME_W + (e.start - self._t0) / 60 * PX_PER_MIN
                x1 = NAME_W + (e.end - self._t0) / 60 * PX_PER_MIN
                if x1 < max(NAME_W, left):
                    continue
                if x0 > left + w:
                    break
                x0 = max(x0, NAME_W)
                sel = self.selected_event and self.selected_event[1] is e
                cr.set_source_rgba(0.21, 0.52, 0.89, 0.85 if sel else 0.35 if e.is_now() else 0.18)
                cr.rectangle(x0 + 1, y + 2, max(1, x1 - x0 - 2), ROW_H - 4)
                cr.fill()
                cr.save()
                cr.rectangle(x0 + 1, y, max(1, x1 - x0 - 6), ROW_H)
                cr.clip()
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 1)
                cr.move_to(x0 + 5, y + 21)
                cr.show_text(e.title)
                cr.restore()
        cr.set_source_rgba(0.88, 0.1, 0.14, 0.9)
        cr.rectangle(nowx, 20, 2, h)
        cr.fill()

    def _timeline_click(self, gesture, n, x, y):
        r = int((y - 24) // ROW_H)
        if not 0 <= r < len(self._timeline_rows) or x < NAME_W:
            return
        c, evs = self._timeline_rows[r]
        t = self._t0 + (x - NAME_W) / PX_PER_MIN * 60
        ev = next((e for e in evs if e.start <= t < e.end), None)
        if ev:
            self._select((c, ev))
            self.tl_draw.queue_draw()
            if n == 2:
                self.on_record()

    # -- actions ----------------------------------------------------------------
    def on_watch(self):
        if self.selected_event:
            c, e = self.selected_event
            from .. import catchup
            if e.end <= time.time() and catchup.available(c, e.start, e.end):
                self.app.window.play_catchup(c, e)       # over: from the archive
            else:
                self.app.window.zap(c)

    def on_watch_from_start(self):
        """Catch-up: the programme from its start, from the provider's archive."""
        if self.selected_event:
            c, e = self.selected_event
            from .. import catchup
            if catchup.available(c, e.start, e.end):
                self.app.window.play_catchup(c, e)

    def _rec_state(self):
        """What the Record button does for the chosen programme: ("record",
        None, []), ("cancel", timer, []) for a planned timer or ("stop", timer
        or None, keys) while it is being recorded (by a timer or by hand)."""
        tm = getattr(self.app, "timers", None)
        if not self.selected_event or tm is None:
            return "record", None, []
        c, e = self.selected_event
        t = tm.timer_for(c.key, e.start, e.end)
        if t is not None:
            return ("stop", t, [t.id]) if t.id in tm.active else ("cancel", t, [])
        if e.start <= time.time() < e.end:
            keys = [k for k in tm.recordings_of(c) if k == "manual:" + c.key]
            if keys:
                return "stop", None, keys
        return "record", None, []

    def _update_rec_button(self):
        state, t, _keys = self._rec_state()
        if state == "stop":
            label, icon = _("Stop Recording"), "media-playback-stop-symbolic"
            tip = _("Stop the running recording")
        elif state == "cancel" and t.series:
            label, icon = _("Skip This Episode"), "edit-delete-symbolic"
            tip = _("Only this episode is not recorded; the series recording stays.")
        elif state == "cancel":
            label, icon = _("Cancel Recording"), "edit-delete-symbolic"
            tip = _("Remove the timer for this programme")
        else:
            label, icon, tip = _("Record"), "media-record-symbolic", None
        self.rec_btn.label.set_text(label)
        self.rec_btn.icon.set_from_icon_name(icon)
        self.rec_btn.set_tooltip_text(tip)
        tm = getattr(self.app, "timers", None)
        self.cancel_series_action.set_enabled(
            t is not None and t.series and tm.rule_of(t) is not None)

    def on_record_button(self):
        """Record, or take it back: cancel the timer, stop the recording."""
        state, t, keys = self._rec_state()
        if state == "record":
            self.on_record()
        elif state == "cancel":
            c, e = self.selected_event
            self.app.timers.cancel(t)
            msg = _("Episode will not be recorded: {title}") if t.series else \
                _("Recording cancelled: {title}")
            self._status(msg.format(title=e.title))
        else:
            win = getattr(self.app, "window", None)
            if win is not None:
                win._confirm_stop_recordings(keys, parent=self)

    def on_record(self):
        """Set a timer (double click): a programme already planned keeps its own."""
        if self.selected_event:
            c, e = self.selected_event
            if self._rec_state()[0] != "record":
                self._status(_("Recording already planned: {title}").format(title=e.title))
                return
            self.app.timers.add_from_event(c, e)

    def on_cancel_series(self):
        """End the whole series recording of the chosen programme, after asking."""
        _state, t, _keys = self._rec_state()
        tm = self.app.timers
        rule = tm.rule_of(t) if t is not None and t.series else None
        if rule is None:
            return
        dlg = Gtk.AlertDialog(
            message=_("Cancel the series recording “{title}”?").format(title=rule.title),
            detail=_("All planned episodes are removed. A recording that is running now "
                     "keeps going."),
            buttons=[_("Cancel"), _("Remove Series")], cancel_button=0, default_button=0)

        def done(d, res):
            try:
                ok = d.choose_finish(res) == 1
            except GLib.Error:
                ok = False
            if ok and rule in tm.rules:
                tm.remove_rule(rule)
                self._status(_("Series recording cancelled: {title}").format(title=rule.title))

        dlg.choose(self, None, done)

    def _status(self, text):
        win = getattr(self.app, "window", None)
        if win is not None:
            win.set_status(text)

    def on_record_options(self):
        """A timer for the programme, opened in the timer window to change the
        lead and follow time, formats and tracks before it records."""
        if self.selected_event:
            c, e = self.selected_event
            t = self.app.timers.add_from_event(c, e, edit=False)
            self.app.show_timers(t)

    def on_series(self):
        if self.selected_event:
            c, e = self.selected_event
            self.app.timers.add_series(e.title, c.key, getattr(e, "series_id", ""))
            self.app.window.set_status(_("Series recording: {title}").format(title=e.title))

    def on_remind(self):
        if not self.selected_event:
            return
        c, e = self.selected_event
        rem = self.app.reminders
        if rem.has(c.key, e.start):
            rem.remove(c.key, e.start)
            self.app.window.set_status(_("Reminder removed: {title}").format(title=e.title))
        elif e.start <= time.time():
            self.app.window.set_status(_("{title} has already started").format(title=e.title))
        else:
            rem.add(c, e)
            self.app.window.set_status(_("Reminder set: {title}, {time}").format(
                title=e.title, time=ui_strftime("%a %H:%M", time.localtime(e.start))))
        self._update_remind_button()

    def _update_remind_button(self):
        sel = self.selected_event
        from .. import catchup
        self.start_action.set_enabled(bool(sel and catchup.available(sel[0], sel[1].start,
                                                                      sel[1].end)))
        on = bool(sel and self.app.reminders.has(sel[0].key, sel[1].start))
        self.remind_btn.label.set_text(_("Remove Reminder") if on else _("Remind Me"))

    def on_web(self):
        if self.selected_event:
            self.app.web_search(self.selected_event[1].title, self)


REC_RED = (0xE5 / 255, 0x48 / 255, 0x4D / 255)


def _series_rec_symbol(size=16):
    """Series recording: two arrows round a square, each pointing at the end
    of the other, with the red recording dot in the middle."""
    area = Gtk.DrawingArea(content_width=size, content_height=size,
                           valign=Gtk.Align.CENTER, css_classes=["epg-rec-series"])

    def draw(widget, cr, w, h):
        k = min(w, h) / 16
        cr.translate((w - 16 * k) / 2, (h - 16 * k) / 2)
        cr.scale(k, k)
        if hasattr(widget, "get_color"):
            fg = widget.get_color()
        else:
            fg = widget.get_style_context().get_color()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, fg.alpha)
        cr.set_line_width(1.6)
        # upper arrow: up the left side, along the top, head to the right
        cr.move_to(3, 9.5)
        cr.line_to(3, 4)
        cr.line_to(11, 4)
        cr.stroke()
        cr.move_to(10.5, 1.5)
        cr.line_to(14, 4)
        cr.line_to(10.5, 6.5)
        cr.close_path()
        cr.fill()
        # lower arrow: down the right side, along the bottom, head to the left
        cr.move_to(13, 6.5)
        cr.line_to(13, 12)
        cr.line_to(5, 12)
        cr.stroke()
        cr.move_to(5.5, 9.5)
        cr.line_to(2, 12)
        cr.line_to(5.5, 14.5)
        cr.close_path()
        cr.fill()
        # the recording dot
        cr.set_source_rgb(*REC_RED)
        cr.arc(8, 8, 2.2, 0, 6.2832)
        cr.fill()

    area.set_draw_func(draw)
    return area


def _more_facts(e):
    """Genres, origin, episode, rating and repeat of a programme as chips."""
    from ..epg import programme_details
    genre, country, year, _used = programme_details(e)
    out = []
    cats = list(e.categories or [])
    for g in [e.genre] + cats if e.genre else cats:
        if g and g not in out:
            out.append(g)
    origin = " ".join(x for x in (country, str(year) if year else "") if x)
    if origin:
        out.append(origin)
    if e.episode:
        out.append(e.episode)
    rating = guidebook.star_rating(e)
    if rating:
        out.append(f"{rating[0]} {rating[1]}")
    if e.repeat:
        out.append(_("Repeat broadcast"))
    if e.premiere:
        out.append(_("Premiere"))
    return out


def _credits(e):
    """"Director: …" / "Cast: A (role), B" lines from the guide's credits."""
    roles = [("director", _("Director")), ("writer", _("Writer")),
             ("presenter", _("Presenter")), ("commentator", _("Commentator")),
             ("actor", _("Cast")), ("guest", _("Guests")), ("composer", _("Music")),
             ("producer", _("Producer"))]
    lines = []
    for role, label in roles:
        names = [c[1] + (f" ({c[2]})" if len(c) > 2 and c[2] else "")
                 for c in e.credits or [] if c[0] == role]
        if names:
            lines.append(f"{label}: {', '.join(names)}")
    return "\n".join(lines)


def _split_episode(title):
    """"Panda, Gorilla & Co. (315)" -> ("Panda, Gorilla & Co.", "(315)")."""
    m = re.match(r"^(.*\S)\s+(\(\d+\))$", title or "")
    return (m.group(1), m.group(2)) if m else (title or "", "")


class _Thumb(Gtk.Picture):
    """The programme picture at a fixed 16:9 size, however large the image."""
    W, H = 200, 112

    def do_measure(self, orientation, _for_size):
        n = self.W if orientation == Gtk.Orientation.HORIZONTAL else self.H
        return n, n, -1, -1


def _icon_button(label, icon):
    b = Gtk.Button()
    box = Gtk.Box(spacing=6)
    b.icon = Gtk.Image(icon_name=icon)
    box.append(b.icon)
    b.label = Gtk.Label(label=label)
    box.append(b.label)
    b.set_child(box)
    return b


CSS = """
.epg-title { font-size: 1.4em; font-weight: bold; }
.epg-sub { font-size: 1.05em; }
.epg-chip { padding: 2px 10px; border-radius: 999px; background: alpha(currentColor, 0.10);
  font-size: 0.92em; }
.epg-chip-accent { background: alpha(@theme_selected_bg_color, 0.45); }
.epg-rec-dot { color: #E5484D; }
.epg-thumb { border-radius: 8px; }
"""
_css_done = False


def _install_css():
    global _css_done
    if _css_done:
        return
    prov = Gtk.CssProvider()
    if hasattr(prov, "load_from_string"):
        prov.load_from_string(CSS)
    else:
        prov.load_from_data(CSS.encode())
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _css_done = True
