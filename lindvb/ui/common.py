# SPDX-License-Identifier: GPL-2.0-or-later
"""Small GTK 4 helpers shared by the windows."""

import time

from gi.repository import Gdk, Gio, GObject, Gtk

from ..i18n import strftime as ui_strftime

_rating_colours = set()
_rating_provider = None


def rating_label(text, colour="", css=()):
    """A label for an age rating (lindvb.descriptors.ratings.rating_badge): the
    text, on its colour where the country gives one (Brazil's ClassInd)."""
    global _rating_provider
    classes = list(css) + ["lv-rating"]
    if colour:
        name = "lv-rating-" + colour.lstrip("#").lower()
        if name not in _rating_colours and Gdk.Display.get_default() is not None:
            _rating_colours.add(name)
            if _rating_provider is None:
                _rating_provider = Gtk.CssProvider()
                Gtk.StyleContext.add_provider_for_display(
                    Gdk.Display.get_default(), _rating_provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            rules = "".join(f".{n} {{ background: #{n[10:]}; }}\n" for n in sorted(_rating_colours))
            if hasattr(_rating_provider, "load_from_string"):
                _rating_provider.load_from_string(rules)
            else:
                _rating_provider.load_from_data(rules.encode())
        classes += ["lv-rating-coloured", name]
    return Gtk.Label(label=text, halign=Gtk.Align.START, css_classes=classes)


def mark_label(mark, css=()):
    """A label for a programme mark (lindvb.descriptors.styles.Mark), drawn
    in its shape: a frame, a rounded frame, a disc, white on black or plain
    italic text."""
    return Gtk.Label(label=mark.text, valign=Gtk.Align.CENTER,
                     css_classes=list(css) + ["lv-mark", "lv-mark-" + mark.shape])


def feature_sign(style, feature, css=(), pixel_size=16):
    """The sign of a programme feature: the mark of *style* (S, AD, 字 ...),
    else LinDVB's symbol, else None (the feature has neither)."""
    from ..descriptors import features, styles
    m = styles.mark(style, feature)
    if m is not None:
        return mark_label(m, css)
    if feature in features.ICONS:
        return Gtk.Image(icon_name=features.ICONS[feature], pixel_size=pixel_size,
                         css_classes=list(css))
    return None


class Row(GObject.Object):
    """Wraps any Python object so it can live in a Gio.ListStore."""

    def __init__(self, data):
        super().__init__()
        self.data = data


def make_column_view(columns, on_activate=None, widths=None):
    """columns: list of (title, fn(data) -> str, expand[, icons]). Returns (view, store, selection).

    icons: optional fn(data) -> [(icon name, tooltip)], shown as symbols after the text.

    widths: optional fixed start width per column (None = size to content).
    A fixed width keeps the columns from jumping while scrolling, because
    otherwise GTK sizes them to the rows that happen to be visible."""
    store = Gio.ListStore(item_type=Row)
    sel = Gtk.SingleSelection(model=store)
    view = Gtk.ColumnView(model=sel)
    view.set_show_column_separators(True)
    for i, (title, fn, expand, *rest) in enumerate(columns):
        icons = rest[0] if rest else None
        fac = Gtk.SignalListItemFactory()
        if icons:
            def setup(_f, li):
                box = Gtk.Box(spacing=6)
                box.append(Gtk.Label(xalign=0, ellipsize=3))
                box.append(Gtk.Box(spacing=4, valign=Gtk.Align.CENTER))
                li.set_child(box)
            fac.connect("setup", setup)
        else:
            fac.connect("setup", lambda _f, li: li.set_child(Gtk.Label(xalign=0, ellipsize=3)))

        def bind(_f, li, fn=fn, icons=icons):
            data = li.get_item().data
            if not icons:
                li.get_child().set_text(fn(data))
                return
            lbl, marks = li.get_child().get_first_child(), li.get_child().get_last_child()
            lbl.set_text(fn(data))
            while marks.get_first_child():
                marks.remove(marks.get_first_child())
            for name, tip in icons(data):
                marks.append(Gtk.Image(icon_name=name, pixel_size=16, tooltip_text=tip))

        fac.connect("bind", bind)
        col = Gtk.ColumnViewColumn(title=title, factory=fac)
        col.set_expand(expand)
        col.set_resizable(True)
        if widths and i < len(widths) and widths[i]:
            col.set_fixed_width(int(widths[i]))
        view.append_column(col)
    if on_activate:
        view.connect("activate", lambda _v, pos: on_activate(store.get_item(pos).data))
    return view, store, sel


def selected(sel):
    item = sel.get_selected_item()
    return item.data if item else None


def rebind(store, i, sel=None):
    """Show row *i* of *store* again after its object changed. A new wrapper
    for the same object: GTK 4.12 and later do not bind a row again on
    items_changed() when the item stays the same, so the cells kept the old
    text until the row was scrolled or clicked. *sel*: a selection model
    whose selected row *i* stays selected (the other selected rows too)."""
    was = sel is not None and sel.is_selected(i)
    store.splice(i, 1, [Row(store.get_item(i).data)])
    if was:
        sel.select_item(i, False)


class RowsSelection(Gtk.MultiSelection):
    """A MultiSelection (Ctrl / Shift + click, Ctrl+A) that also answers like
    a SingleSelection: get_selected() and get_selected_item() give the first
    selected row, set_selected() selects one row alone."""

    def get_selected(self):
        sel = self.get_selection()
        return sel.get_minimum() if not sel.is_empty() else Gtk.INVALID_LIST_POSITION

    def get_selected_item(self):
        pos = self.get_selected()
        return self.get_item(pos) if pos != Gtk.INVALID_LIST_POSITION else None

    def set_selected(self, pos):
        if pos == Gtk.INVALID_LIST_POSITION:
            self.unselect_all()
        else:
            self.select_item(pos, True)

    def positions(self):
        sel, out = self.get_selection(), []
        ok, it, pos = Gtk.BitsetIter.init_first(sel)
        while ok:
            out.append(pos)
            ok, pos = it.next()
        return out


def fill(store, items):
    store.remove_all()
    store.splice(0, 0, [Row(x) for x in items])


def hm(t):
    return time.strftime("%H:%M", time.localtime(t))


def day(t):
    return ui_strftime("%a %d.%m.", time.localtime(t))


def scrolled(child, h=True):
    sw = Gtk.ScrolledWindow(hexpand=h, vexpand=True)
    sw.set_child(child)
    return sw


def labeled(grid, row, text, widget):
    grid.attach(Gtk.Label(label=text, xalign=0), 0, row, 1, 1)
    grid.attach(widget, 1, row, 1, 1)
    widget.set_hexpand(True)
    return widget


def dropdown(strings, selected_index=0):
    d = Gtk.DropDown.new_from_strings(strings)
    d.set_selected(max(0, selected_index))
    return d


def message(parent, text, detail=""):
    dlg = Gtk.AlertDialog(message=text, detail=detail)
    dlg.show(parent)


def tool_window(parent, title, w=700, h=500):
    win = Gtk.Window(title=title, transient_for=parent, default_width=w, default_height=h)
    win.set_destroy_with_parent(True)
    return win
