# SPDX-License-Identifier: GPL-2.0-or-later
"""The right side of the channel search window (lindvb.ui.scan).

Before a search it says what will be searched. While searching it shows a
ring with the progress of the whole search, tiles with the TV, radio, new and
encrypted channels found, the signal of the frequency being searched and one
cell per frequency of the current satellite (or cable / terrestrial list),
coloured by what was found there (lindvb.scanprogress). At the end it shows a
summary per satellite or list.
"""

import math

from gi.repository import Gdk, Gtk

from ..i18n import _
from ..scanprogress import CURRENT, FOUND, LOCK, NONE
from .theme import resolve_accent  # noqa: F401 - the window takes the accent from here

CSS = """
.lv-scan .lv-scan-side { background: @lv_surface; border-right: 1px solid alpha(@lv_line, 0.06); }
.lv-scan .lv-scan-main { background: @lv_bg; }
.lv-scan .lv-card { background: @lv_surface; border: 1px solid alpha(@lv_line, 0.06);
  border-radius: 12px; padding: 12px 14px; }
.lv-scan .lv-card textview, .lv-scan .lv-card text { background: transparent; }
.lv-scan .lv-card-title { font-size: 0.78em; font-weight: 700; letter-spacing: 1px;
  color: @lv_text_dim; }
.lv-scan .lv-dim { color: @lv_text_dim; }
.lv-scan .lv-big { font-size: 1.9em; font-weight: 700; font-feature-settings: "tnum"; }
.lv-scan .lv-big.lv-accent { color: @lv_accent; }
.lv-scan .lv-title-big { font-size: 1.5em; font-weight: 700; }
.lv-scan .lv-mono { font-family: monospace; font-size: 0.9em; }
.lv-scan .lv-chip { font-size: 0.8em; font-weight: 600; padding: 2px 8px; border-radius: 6px;
  background: alpha(@lv_line, 0.08); color: @lv_text_dim; }
.lv-scan .lv-chip.lv-g { background: alpha(#3FBF5F, 0.16); color: #3FBF5F; }
.lv-scan .lv-chip.lv-r { background: alpha(#E5484D, 0.18); color: #E5484D; }
.lv-scan .lv-done-icon { font-size: 30px; min-width: 64px; min-height: 64px; border-radius: 32px;
  background: alpha(#3FBF5F, 0.16); color: #3FBF5F; }
.lv-scan .lv-done-icon.lv-warn { background: alpha(#F5891F, 0.16); color: #F5891F; }
.lv-scan .lv-no-signal { color: #E5484D; }
.lv-scan .lv-row-sep { border-top: 1px solid alpha(@lv_line, 0.06); }
.lv-scan separator.lv-grid-sep { margin: 6px 0 4px 0; background: alpha(@lv_line, 0.08);
  min-height: 1px; }
.lv-scan .lv-set-title { font-size: 0.78em; font-weight: 700; letter-spacing: 1px;
  color: @lv_text_dim; margin: 14px 4px 6px 4px; }
.lv-scan .lv-set-card { background: @lv_surface_2; border: 1px solid alpha(@lv_line, 0.06);
  border-radius: 12px; }
.lv-scan .lv-set-row { padding: 9px 12px; border-top: 1px solid alpha(@lv_line, 0.06); }
.lv-scan .lv-set-row:first-child { border-top: none; }
.lv-scan .lv-set-icon { min-width: 28px; min-height: 28px; border-radius: 8px;
  background: alpha(@lv_accent, 0.14); color: @lv_accent; }
.lv-scan .lv-set-sub { color: @lv_text_dim; font-size: 0.88em; }
.lv-scan .lv-set-note { color: @lv_text_dim; font-size: 0.88em; margin: 6px 4px 0 4px; }
.lv-scan button.lv-link { color: @lv_accent; padding: 0 4px; min-height: 0; font-weight: 600;
  background: none; box-shadow: none; }
.lv-scan button.lv-link:hover { text-decoration: underline; }
.lv-scan expander.lv-set-more > title { padding: 2px 0; }
.lv-scan button.lv-stop { background: alpha(#E5484D, 0.16); color: #FF6B61; }
.lv-scan button.lv-stop:disabled { background: alpha(@lv_line, 0.05); color: alpha(@lv_text_dim, 0.5); }
"""
_css_done = False

# cell colours: found (accent, brighter for more channels), lock without
# channels, no signal, the one being searched, still to search
NO_SIGNAL = (0.898, 0.282, 0.302)


def install_css():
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


def _rgb(hexcolour):
    c = hexcolour.lstrip("#")
    return tuple(int(c[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _fg(widget):
    """The text colour of *widget* (r, g, b): light in the dark scheme, dark in the light one."""
    try:
        c = widget.get_color()
    except AttributeError:                       # GTK < 4.10
        c = widget.get_style_context().get_color()
    return c.red, c.green, c.blue


def label(text="", css=(), xalign=0.0, **kw):
    return Gtk.Label(label=text, xalign=xalign, css_classes=list(css), **kw)


def card(child=None, **kw):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, css_classes=["lv-card"], **kw)
    if child is not None:
        box.append(child)
    return box


def duration_text(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return _("{s} s").format(s=seconds)
    return _("{m} min {s} s").format(m=seconds // 60, s=seconds % 60)


# -- the settings on the left: groups of rows, as in a preferences dialog ---------------

def compact_dropdown(dd, chars=18):
    """*dd* with its choice shortened (…) to fit the row; the list shows the whole names."""
    def setup(_f, item):
        item.set_child(Gtk.Label(xalign=0, ellipsize=3, width_chars=6, max_width_chars=chars))

    def bind(_f, item):
        obj = item.get_item()
        item.get_child().set_text(obj.get_string() if hasattr(obj, "get_string") else str(obj))
        item.get_child().set_tooltip_text(item.get_child().get_text())
    button = Gtk.SignalListItemFactory()
    button.connect("setup", setup)
    button.connect("bind", bind)

    def setup_list(_f, item):
        item.set_child(Gtk.Label(xalign=0))

    def bind_list(_f, item):
        obj = item.get_item()
        item.get_child().set_text(obj.get_string() if hasattr(obj, "get_string") else str(obj))
    full = Gtk.SignalListItemFactory()
    full.connect("setup", setup_list)
    full.connect("bind", bind_list)
    dd.set_factory(button)
    dd.set_list_factory(full)
    return dd


def settings_group(title, action=None):
    """(group, card): a title, optionally with a link button on the right, over a card of rows."""
    group = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    head = Gtk.Box()
    head.append(label(title.upper(), ["lv-set-title"], hexpand=True))
    if action is not None:
        action.set_valign(Gtk.Align.END)
        action.set_margin_bottom(4)
        head.append(action)
    group.append(head)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-set-card"])
    group.append(box)
    return group, box


def settings_row(card_box, title, control=None, sub=None, icon=None, below=False):
    """A row of *card_box*: *title* (a text or a label) with *sub* under it, *control*
    on the right (or under the text when *below*). Returns the row."""
    row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["lv-set-row"])
    line = Gtk.Box(spacing=10)
    if icon:
        line.append(Gtk.Image(icon_name=icon, css_classes=["lv-set-icon"], valign=Gtk.Align.CENTER))
    texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
    title_w = label(title) if isinstance(title, str) else title
    title_w.set_xalign(0)
    texts.append(title_w)
    if sub is not None:
        sub.add_css_class("lv-set-sub")
        sub.set_xalign(0)
        texts.append(sub)
    line.append(texts)
    if control is not None and not below:
        control.set_valign(Gtk.Align.CENTER)
        control.set_hexpand(False)
        line.append(control)
    row.append(line)
    if control is not None and below:
        control.set_hexpand(True)
        row.append(control)
    card_box.append(row)
    return row


def follow_visible(source, target):
    """*target* is shown and hidden with *source* (the engine shows and hides the labels)."""
    from gi.repository import GObject
    source.bind_property("visible", target, "visible", GObject.BindingFlags.SYNC_CREATE)


class ProgressRing(Gtk.DrawingArea):
    """The progress of the whole search: percentage, below it searched / all frequencies."""

    def __init__(self, accent, size=132):
        super().__init__(content_width=size, content_height=size, valign=Gtk.Align.CENTER)
        self.accent = _rgb(accent)
        self.fraction, self.text, self.sub = 0.0, "0 %", ""
        self.set_draw_func(self._draw)

    def set_value(self, fraction, sub):
        self.fraction = max(0.0, min(1.0, fraction))
        self.text = f"{int(self.fraction * 100)} %"
        self.sub = sub
        self.queue_draw()

    def _draw(self, _a, cr, w, h):
        from gi.repository import Pango, PangoCairo
        fg = _fg(self)
        cx, cy, r = w / 2, h / 2, min(w, h) / 2 - 8
        cr.set_line_width(11)
        cr.set_source_rgba(*fg, 0.10)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        if self.fraction > 0:
            cr.set_source_rgb(*self.accent)
            cr.set_line_cap(1)
            cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + 2 * math.pi * self.fraction)
            cr.stroke()
        for text, size, alpha, dy, bold in ((self.text, 19, 1.0, -7, True),
                                            (self.sub, 9, 0.62, 17, False)):
            layout = PangoCairo.create_layout(cr)
            fd = self.get_pango_context().get_font_description().copy()
            fd.set_size(int(size * Pango.SCALE))
            fd.set_weight(Pango.Weight.BOLD if bold else Pango.Weight.NORMAL)
            layout.set_font_description(fd)
            layout.set_text(text, -1)
            tw, th = layout.get_pixel_size()
            cr.set_source_rgba(*fg, alpha)
            cr.move_to(cx - tw / 2, cy + dy - th / 2)
            PangoCairo.show_layout(cr, layout)


class CellGrid(Gtk.DrawingArea):
    """One cell per frequency of a satellite or list (lindvb.scanprogress.Section)."""

    COLUMNS = 21
    GAP = 4

    def __init__(self, accent):
        super().__init__(hexpand=True, content_height=60, has_tooltip=True)
        self.accent = _rgb(accent)
        self.section = None
        self.set_draw_func(self._draw)
        self.connect("query-tooltip", self._tooltip)

    def show_section(self, section):
        self.section = section
        self._resize(self.get_width())
        self.queue_draw()

    def _geometry(self, width, height=0):
        size = self.section.size if self.section else 0
        cols = self.COLUMNS
        cell = max(8.0, (width - self.GAP * (cols - 1)) / cols) if width > 0 else 20.0
        rows = max(1, math.ceil(size / cols))
        if height > 0:              # until the new height is allocated: all cells still fit
            cell = min(cell, max(4.0, (height - self.GAP * (rows - 1)) / rows))
        return cols, cell, rows

    def _resize(self, width):
        _c, cell, rows = self._geometry(width or 600)
        height = int(rows * cell + (rows - 1) * self.GAP)
        if height != self.get_content_height():
            self.set_content_height(height)

    def do_size_allocate(self, width, height, baseline):    # noqa: D102 - keeps the cells square
        Gtk.DrawingArea.do_size_allocate(self, width, height, baseline)
        self._resize(width)

    def _colour(self, cr, cell, fg):
        if cell is None:
            cr.set_source_rgba(*fg, 0.04)
        elif cell.state == FOUND:
            n = len(cell.services)
            cr.set_source_rgba(*self.accent, min(1.0, 0.35 + n / 18) if n else 0.6)
        elif cell.state == LOCK:
            cr.set_source_rgba(*fg, 0.16)
        elif cell.state == NONE:
            cr.set_source_rgba(*NO_SIGNAL, 0.6)
        elif cell.state == CURRENT:
            cr.set_source_rgba(*fg, 0.95)
        else:
            cr.set_source_rgba(*fg, 0.04)

    def _draw(self, _a, cr, w, h):
        if self.section is None:
            return
        fg = _fg(self)
        cols, cell, _rows = self._geometry(w, h)
        cells = self.section.cells
        for i in range(self.section.size):
            x = (i % cols) * (cell + self.GAP)
            y = (i // cols) * (cell + self.GAP)
            c = cells[i] if i < len(cells) else None
            r = min(4.0, cell / 4)
            cr.new_sub_path()
            cr.arc(x + cell - r, y + r, r, -math.pi / 2, 0)
            cr.arc(x + cell - r, y + cell - r, r, 0, math.pi / 2)
            cr.arc(x + r, y + cell - r, r, math.pi / 2, math.pi)
            cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
            cr.close_path()
            self._colour(cr, c, fg)
            cr.fill_preserve() if c is not None and c.state == CURRENT else cr.fill()
            if c is not None and c.state == CURRENT:
                cr.set_source_rgb(*self.accent)
                cr.set_line_width(2)
                cr.stroke()

    def _tooltip(self, _w, x, y, _kb, tip):
        if self.section is None:
            return False
        cols, cell, _rows = self._geometry(self.get_width(), self.get_height())
        i = int(y // (cell + self.GAP)) * cols + int(x // (cell + self.GAP))
        if not 0 <= i < len(self.section.cells):
            return False
        c = self.section.cells[i]
        text = c.label
        if c.state == FOUND:
            names = ", ".join(n for n, _r in c.services[:8])
            more = len(c.services) - 8
            text += "\n" + (names + (f" … (+{more})" if more > 0 else "") if names else
                            _("Channels found"))
        elif c.state == LOCK:
            text += "\n" + _("Lock, no channels")
        elif c.state == NONE:
            text += "\n" + _("No signal")
        tip.set_text(text)
        return True


class Tile(Gtk.Box):
    """A number with its name below: TV channels, radio channels, new, encrypted."""

    def __init__(self, icon, title, accent=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                         css_classes=["lv-card"])
        self.value = label("0", ["lv-big"] + (["lv-accent"] if accent else []))
        row = Gtk.Box(spacing=6)
        row.append(Gtk.Image(icon_name=icon, css_classes=["lv-dim"]))
        row.append(label(title, ["lv-dim"]))
        self.append(self.value)
        self.append(row)

    def set_value(self, n):
        self.value.set_text(str(n))


def legend_item(rgba_css, text):
    box = Gtk.Box(spacing=5)
    swatch = Gtk.DrawingArea(content_width=10, content_height=10, valign=Gtk.Align.CENTER)

    def draw(_a, cr, w, h):
        rgb, alpha = rgba_css(swatch)
        cr.set_source_rgba(*rgb, alpha)
        cr.rectangle(0, 0, w, h)
        cr.fill()
    swatch.set_draw_func(draw)
    box.append(swatch)
    box.append(label(text, ["lv-dim"]))
    return box


class ReadyView(Gtk.Box):
    """Before a search: what will be searched."""

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                         valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
                         margin_start=40, margin_end=40)
        self.append(Gtk.Image(icon_name="edit-find-symbolic", pixel_size=48, css_classes=["lv-dim"]))
        self.append(label(_("Ready for the channel search"), ["lv-title-big"], xalign=0.5))
        self.info = label("", ["lv-dim"], xalign=0.5, wrap=True, max_width_chars=60,
                          justify=Gtk.Justification.CENTER)
        self.append(self.info)
        self.append(label(_("Choose the tuner and what to search on the left, then start "
                            "the search."), ["lv-dim"], xalign=0.5, wrap=True,
                          max_width_chars=60, justify=Gtk.Justification.CENTER))


class RunView(Gtk.Box):
    """While searching: ring, tiles, signal, cells and the newest frequencies."""

    def __init__(self, accent, meter):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                         margin_start=18, margin_end=18, margin_top=16, margin_bottom=16)
        top = Gtk.Box(spacing=16)
        self.ring = ProgressRing(accent)
        top.append(self.ring)
        tiles = Gtk.Grid(column_spacing=10, row_spacing=10, hexpand=True, column_homogeneous=True)
        self.tv = Tile("video-display-symbolic", _("TV channels"))
        self.radio = Tile("audio-x-generic-symbolic", _("Radio channels"))
        self.new = Tile("starred-symbolic", _("New"), accent=True)
        self.encrypted = Tile("channel-secure-symbolic", _("Encrypted"))
        for i, t in enumerate((self.tv, self.radio, self.new, self.encrypted)):
            tiles.attach(t, i % 2, i // 2, 1, 1)
        top.append(tiles)
        self.append(top)

        self.section_title = label("", ["lv-card-title"])
        self.append(self.section_title)
        grid_card = card()
        head = Gtk.Box(spacing=18)
        self.freq = label("", ["lv-title-big"], xalign=0, valign=Gtk.Align.CENTER,
                          width_chars=14)
        head.append(self.freq)
        head.append(meter)
        grid_card.append(head)
        grid_card.append(Gtk.Separator(css_classes=["lv-grid-sep"]))
        self.grid = CellGrid(accent)
        grid_card.append(self.grid)
        legend = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4,
                             column_spacing=14, homogeneous=False)
        acc = _rgb(accent)
        for fn, text in ((lambda w: (acc, 0.9), _("Channels found (brighter: more)")),
                         (lambda w: (_fg(w), 0.16), _("Lock, no channels")),
                         (lambda w: (NO_SIGNAL, 0.6), _("No signal")),
                         (lambda w: (_fg(w), 0.95), _("Searching now"))):
            legend.append(legend_item(fn, text))
        grid_card.append(legend)
        self.append(grid_card)

        self.append(label(_("LIVE"), ["lv-card-title"]))
        self.live = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.append(card(self.live))


    def update(self, prog, counts, sub_title):
        """*prog*: the ScanProgress; *counts*: (tv, radio, new, encrypted)."""
        self.ring.set_value(prog.fraction, f"{prog.searched} / {prog.total}")
        for tile, n in zip((self.tv, self.radio, self.new, self.encrypted), counts):
            tile.set_value(n)
        s = prog.current
        self.section_title.set_text(sub_title.upper())
        self.grid.show_section(s)
        cur = s.cells[-1] if s and s.cells and s.cells[-1].state == CURRENT else None
        self.freq.set_text(cur.label if cur else "")
        child = self.live.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.live.remove(child)
            child = nxt
        recent = prog.recent(5)
        if not recent:
            self.live.append(label(_("Waiting for the first frequency…"), ["lv-dim"]))
        for c in recent:
            row = Gtk.Box(spacing=12)
            row.append(label(c.label, ["lv-mono", "lv-dim"], width_chars=16))
            if c.state == NONE:
                lab = label(_("No signal"), ["lv-mono", "lv-no-signal"])
            elif c.services:
                names = " · ".join(n + (" ♪" if r else "") for n, r in c.services[:6])
                if len(c.services) > 6:
                    names += f" … (+{len(c.services) - 6})"
                lab = label(names, ["lv-mono"], ellipsize=3, hexpand=True)
            else:
                lab = label(_("Lock, no channels"), ["lv-mono", "lv-dim"])
            row.append(lab)
            self.live.append(row)


class LogPanel(Gtk.Box):
    """The log of dvbv5-scan and of LinDVB's own searches: hidden until asked for,
    with a button that copies it, e.g. for a problem report."""

    def __init__(self, log):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         margin_start=18, margin_end=18, margin_bottom=12)
        self.log = log
        head = Gtk.Box(spacing=8)
        self.toggle = Gtk.ToggleButton(label=_("Technical log"), css_classes=["flat"])
        head.append(self.toggle)
        head.append(Gtk.Box(hexpand=True))
        self.copy = Gtk.Button(tooltip_text=_("Copy the log"), css_classes=["flat"])
        self.copy.set_child(_icon_label("edit-copy-symbolic", _("Copy")))
        self.copy.connect("clicked", lambda *_a: self.copy_log())
        head.append(self.copy)
        self.append(head)
        sw = Gtk.ScrolledWindow(min_content_height=200, child=log)
        self.body = card(sw)
        self.body.set_visible(False)
        self.append(self.body)
        self.toggle.connect("toggled", lambda b: self.body.set_visible(b.get_active()))
        self._update_toggle()
        self.toggle.connect("toggled", lambda *_a: self._update_toggle())

    def _update_toggle(self):
        arrow = "pan-down-symbolic" if self.toggle.get_active() else "pan-end-symbolic"
        self.toggle.set_child(_icon_label(arrow, _("Technical log")))

    def text(self):
        buf = self.log.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    def copy_log(self):
        self.get_clipboard().set(self.text())
        self.copy.set_child(_icon_label("object-select-symbolic", _("Copied")))

        def back():
            self.copy.set_child(_icon_label("edit-copy-symbolic", _("Copy")))
            return False
        from gi.repository import GLib
        GLib.timeout_add(1500, back)


def _icon_label(icon, text):
    box = Gtk.Box(spacing=6)
    box.append(Gtk.Image(icon_name=icon))
    box.append(Gtk.Label(label=text))
    return box


class SummaryView(Gtk.Box):
    """After the search: totals and one row per satellite or list."""

    def __init__(self, on_again, on_list):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         margin_start=24, margin_end=24, margin_top=28, margin_bottom=20)
        self.icon = label("✓", ["lv-done-icon"], xalign=0.5, halign=Gtk.Align.CENTER)
        self.append(self.icon)
        self.title = label("", ["lv-title-big"], xalign=0.5)
        self.sub = label("", ["lv-dim"], xalign=0.5, wrap=True, justify=Gtk.Justification.CENTER)
        self.append(self.title)
        self.append(self.sub)
        tiles = Gtk.Box(spacing=10, homogeneous=True, margin_top=10)
        self.tv = Tile("video-display-symbolic", _("TV channels"))
        self.radio = Tile("audio-x-generic-symbolic", _("Radio channels"))
        self.added = Tile("starred-symbolic", _("Newly added"), accent=True)
        self.updated = Tile("view-refresh-symbolic", _("Updated"))
        for t in (self.tv, self.radio, self.added, self.updated):
            tiles.append(t)
        self.append(tiles)
        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-card"])
        self.append(self.rows)
        buttons = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER, margin_top=8)
        again = Gtk.Button(label=_("New search"))
        again.connect("clicked", lambda *_a: on_again())
        to_list = Gtk.Button(label=_("Show in the channel editor"), css_classes=["suggested-action"])
        to_list.connect("clicked", lambda *_a: on_list())
        buttons.append(again)
        buttons.append(to_list)
        self.append(buttons)

    def show(self, sections, totals, seconds, sat, hint=""):
        """*sections*: [(name, searched, with signal, tv, radio)];
        *totals*: (tv, radio, added, updated)."""
        tv, radio, added, updated = totals
        found = tv + radio
        self.icon.set_text("✓" if found else "!")
        if found:
            self.icon.remove_css_class("lv-warn")
        else:
            self.icon.add_css_class("lv-warn")
        self.title.set_text(_("Search finished") if found else _("No channels found"))
        searched = sum(s[1] for s in sections)
        if sat:
            sub = _("{n} transponders on {k} satellites in {time}").format(
                n=searched, k=len(sections), time=duration_text(seconds))
        else:
            sub = _("{n} frequencies in {time}").format(n=searched, time=duration_text(seconds))
        self.sub.set_text(sub + (f"\n\n{hint}" if hint else ""))
        for t, n in zip((self.tv, self.radio, self.added, self.updated), totals):
            t.set_value(n)
        child = self.rows.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.rows.remove(child)
            child = nxt
        rows = []
        for name, n, signal, s_tv, s_radio in sections:
            what = _("{n} transponders, {k} with signal") if sat else \
                _("{n} frequencies, {k} with signal")
            rows.append(("network-wireless-symbolic" if sat else "network-wired-symbolic",
                         name or (_("Satellite") if sat else _("Frequencies")),
                         what.format(n=n, k=signal),
                         _("{tv} TV · {radio} radio").format(tv=s_tv, radio=s_radio)))
        silent = sum(s[1] - s[2] for s in sections)
        if silent:
            rows.append(("dialog-warning-symbolic",
                         (_("{n} transponders without signal") if sat else
                          _("{n} frequencies without signal")).format(n=silent),
                         _("Mostly frequencies of the list that are no longer in use"), ""))
        for i, (icon, title, sub, right) in enumerate(rows):
            row = Gtk.Box(spacing=12, margin_top=10, margin_bottom=10)
            if i:
                sep = Gtk.Separator(css_classes=["lv-row-sep"])
                self.rows.append(sep)
            row.append(Gtk.Image(icon_name=icon, pixel_size=20, valign=Gtk.Align.CENTER))
            texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            texts.append(label(title))
            texts.append(label(sub, ["lv-dim"]))
            row.append(texts)
            row.append(label(right))
            self.rows.append(row)
        self.rows.set_visible(bool(rows))
