# SPDX-License-Identifier: GPL-2.0-or-later
"""Teletext window: pages drawn by libzvbi, text and links from ttxdecode."""

import threading
import time
from pathlib import Path

import gi

gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Gdk, GLib, Graphene, Gsk, Gst, Gtk, Pango  # noqa: E402

from ..i18n import _  # noqa: E402
from ..ttxdecode import COLS, ROWS, TeletextDecoder  # noqa: E402
from ..tuner import SegmentReader  # noqa: E402
from .common import scrolled  # noqa: E402

# Seconds of the buffer read again when a page is chosen: most services send
# all their pages within that time, so the page shows at once.
BACKLOG_SECONDS = 60
ASPECT = 4 / 3                              # a teletext page fills a 4:3 screen
CELL_W = 12                                 # pixels of a character cell in libzvbi
FASTEXT = ("#e01b24", "#2ec27e", "#f6d32d", "#3584e4")   # red, green, yellow, blue


class PageView(Gtk.Widget):
    """A page picture (RGBA from teletextdec) scaled to 4:3 on black."""

    def __init__(self, on_cell):
        super().__init__(hexpand=True, vexpand=True, focusable=True)
        self.texture = None
        self._on_cell = on_cell
        click = Gtk.GestureClick()
        click.connect("released", self._clicked)
        self.add_controller(click)
        self.set_cursor(Gdk.Cursor.new_from_name("pointer"))

    def set_texture(self, texture):
        self.texture = texture
        self.queue_draw()

    def _box(self):
        w, h = self.get_width(), self.get_height()
        bw = min(w, h * ASPECT)
        bh = bw / ASPECT
        return (w - bw) / 2, (h - bh) / 2, bw, bh

    def do_snapshot(self, snap):
        w, h = self.get_width(), self.get_height()
        black = Gdk.RGBA()
        black.parse("black")
        snap.append_color(black, Graphene.Rect().init(0, 0, w, h))
        if self.texture is None:
            return
        x, y, bw, bh = self._box()
        rect = Graphene.Rect().init(x, y, bw, bh)
        # whole pixels per teletext pixel stay crisp; in between, smooth
        sharp = bw >= self.texture.get_width() * 2
        if hasattr(snap, "append_scaled_texture"):
            snap.append_scaled_texture(
                self.texture, Gsk.ScalingFilter.NEAREST if sharp else Gsk.ScalingFilter.LINEAR, rect)
        else:
            snap.append_texture(self.texture, rect)

    def _clicked(self, _g, _n, px, py):
        x, y, bw, bh = self._box()
        if bw <= 0 or not (x <= px < x + bw and y <= py < y + bh):
            return
        self._on_cell(int((px - x) / bw * COLS), int((py - y) / bh * ROWS))


class TeletextWindow(Gtk.Window):
    """Teletext pages decoded with GStreamer's teletextdec (libzvbi, Level 2.5/3.5)."""

    def __init__(self, app, parent, capture, channel):
        super().__init__(title=_("Teletext – {name}").format(name=channel.name), transient_for=parent,
                         default_width=800, default_height=680)
        self.capture = capture
        # teletext goes into the buffer while the window is open, also when
        # the lean profile leaves it out (stage G)
        if hasattr(capture, "want_teletext"):
            capture.want_teletext(True)
        self.channel = channel
        self.page = 100
        self.history = []
        self.decoder = TeletextDecoder()
        self.pipeline = None
        self.feeder = None
        self._shown = None                  # page number the picture belongs to
        self._pending = None                # newest RGBA frame for the idle handler
        self._frame_lock = threading.Lock()
        self._digits = ""
        self._status_timer = None

        top = Gtk.Box(spacing=4, margin_start=6, margin_end=6, margin_top=6)
        self.page_e = Gtk.SpinButton.new_with_range(100, 899, 1)
        self.page_e.set_value(100)
        self.page_e.connect("activate", lambda *_: self.goto(int(self.page_e.get_value())))
        prev = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text=_("Previous page"))
        prev.connect("clicked", lambda *_: self.goto(self.decoder.step(self.page, -1)))
        nxt = Gtk.Button(icon_name="go-next-symbolic", tooltip_text=_("Next page"))
        nxt.connect("clicked", lambda *_: self.goto(self.decoder.step(self.page, 1)))
        back = Gtk.Button(icon_name="edit-undo-symbolic", tooltip_text=_("Back"))
        back.connect("clicked", lambda *_: self.history and self.goto(self.history.pop(), False))
        self.find_e = Gtk.SearchEntry(placeholder_text=_("Search all pages"), hexpand=True)
        self.find_e.connect("activate", lambda *_: self.find())
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=_("Copy page"))
        copy.connect("clicked", lambda *_: self.get_clipboard().set(self.page_text()))
        save = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save page"))
        save.connect("clicked", lambda *_: self.save())
        for w in (prev, self.page_e, nxt, back, self.find_e, copy, save):
            top.append(w)

        self.view = PageView(self._cell_clicked)
        self.text = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(self.view, "picture")
        self.stack.add_named(scrolled(self.text), "text")
        self.status = Gtk.Label(label=_("Waiting for teletext…"), xalign=0, ellipsize=Pango.EllipsizeMode.END,
                                css_classes=["dim-label"], margin_start=8, margin_end=8)

        bottom = Gtk.Box(spacing=4, margin_start=6, margin_end=6, margin_bottom=6,
                         homogeneous=True)
        self.fastext = []
        for colour in FASTEXT:
            b = Gtk.Button(sensitive=False)
            b.set_child(Gtk.Label(use_markup=True))
            b.connect("clicked", self._fastext_clicked)
            b.colour = colour
            b.target = None
            bottom.append(b)
            self.fastext.append(b)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(top)
        box.append(self.stack)
        box.append(self.status)
        box.append(bottom)
        self.set_child(box)

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)

        self.zvbi = Gst.ElementFactory.find("teletextdec") is not None
        if not self.zvbi:
            # without libzvbi the pages still show, as text
            self.stack.set_visible_child_name("text")
        self._show_fastext(None)
        self._build()
        self._status_timer = GLib.timeout_add(1000, self._tick)
        self.connect("close-request", lambda *_: (self._teardown(), False)[1])

    # -- pipeline ---------------------------------------------------------------

    def _build(self):
        self._stop_pipeline()
        p = Gst.Pipeline.new("teletext")
        src = Gst.ElementFactory.make("appsrc")
        src.set_property("caps", Gst.Caps.from_string("video/mpegts,systemstream=(boolean)true,packetsize=(int)188"))
        src.set_property("format", Gst.Format.BYTES)
        src.set_property("block", True)
        demux = Gst.ElementFactory.make("tsdemux")
        demux.set_property("program-number", self.channel.sid)
        tee = Gst.ElementFactory.make("tee")
        tee.set_property("allow-not-linked", True)
        raw = self._appsink("application/x-teletext", self._on_pes)
        elements = [src, demux, tee, raw]
        q_raw = Gst.ElementFactory.make("queue")
        elements.append(q_raw)
        if self.zvbi:
            q_dec = Gst.ElementFactory.make("queue")
            self.dec = Gst.ElementFactory.make("teletextdec")
            self.dec.set_property("page", self.page)
            pic = self._appsink("video/x-raw,format=RGBA", self._on_frame)
            elements += [q_dec, self.dec, pic]
        for e in elements:
            p.add(e)
        src.link(demux)
        tee.link(q_raw)
        q_raw.link(raw)
        if self.zvbi:
            tee.link(q_dec)
            q_dec.link(self.dec)
            self.dec.link(pic)
        demux.connect("pad-added", self._pad_added, tee)
        self.pipeline = p
        first, end = self.capture.store.bounds()
        start = max(first, end - int(self.capture.byte_rate() * BACKLOG_SECONDS))
        from ..player import Feeder
        self.feeder = Feeder(SegmentReader(self.capture.store, start), src)
        p.set_state(Gst.State.PLAYING)
        self.feeder.start()

    @staticmethod
    def _appsink(caps, callback):
        sink = Gst.ElementFactory.make("appsink")
        sink.set_property("caps", Gst.Caps.from_string(caps))
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        sink.connect("new-sample", callback)
        return sink

    @staticmethod
    def _pad_added(_d, pad, tee):
        caps = pad.get_current_caps() or pad.query_caps(None)
        sink = tee.get_static_pad("sink")
        if caps and caps.get_structure(0).get_name() == "application/x-teletext" \
                and not sink.is_linked():
            pad.link(sink)

    def _on_pes(self, sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if ok:
            data = bytes(m.data)
            buf.unmap(m)
            if self.page in self.decoder.feed(data):
                GLib.idle_add(self._page_updated)
        return Gst.FlowReturn.OK

    def _on_frame(self, sink):
        s = sink.emit("pull-sample")
        st = s.get_caps().get_structure(0)
        w, h = st.get_value("width"), st.get_value("height")
        buf = s.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if ok:
            data = bytes(m.data)
            buf.unmap(m)
            if w > CELL_W * COLS:
                # libzvbi draws a 41st column at Level 2.5+ for the side
                # panels; the page itself is the first 40
                cut = CELL_W * COLS * 4
                data = b"".join(data[r * w * 4:r * w * 4 + cut] for r in range(h))
                w = CELL_W * COLS
            with self._frame_lock:
                first = self._pending is None
                self._pending = (self.page, w, h, data)
            if first:                       # one redraw for a run of frames
                GLib.idle_add(self._show_frame)
        return Gst.FlowReturn.OK

    def _show_frame(self):
        with self._frame_lock:
            frame, self._pending = self._pending, None
        if frame is None or frame[0] != self.page:
            return False
        page, w, h, data = frame
        tex = Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(data), w * 4)
        self.view.set_texture(tex)
        self._shown = page
        self._update_status()
        return False

    def _page_updated(self):
        p = self.decoder.page(self.page)
        self._show_fastext(p)
        if not self.zvbi and p is not None:
            self.text.get_buffer().set_text(p.text())
        self._update_status()
        return False

    # -- navigation -------------------------------------------------------------

    def goto(self, page, remember=True):
        page = min(899, max(100, int(page)))
        if remember and page != self.page:
            self.history.append(self.page)
        self.page = page
        self.page_e.set_value(page)
        self._shown = None
        self.view.set_texture(None)
        self._show_fastext(None)
        if not self.zvbi:
            self.text.get_buffer().set_text("")
        # teletextdec only draws a page as it comes in: read the buffer
        # again, so a page sent in the last minute shows right away
        self._build()
        self._page_updated()

    def _cell_clicked(self, col, row):
        p = self.decoder.page(self.page)
        if p is None:
            return
        for c in (col, col - 1, col + 1):   # a little slack around the digits
            n = p.number_at(c, row)
            if n:
                self.goto(n)
                return

    def _fastext_clicked(self, button):
        if button.target:
            self.goto(button.target)

    def _show_fastext(self, p):
        links = p.links if p is not None else [None] * 6
        for b, target in zip(self.fastext, links):
            b.target = target
            b.set_sensitive(bool(target))
            b.get_child().set_markup(
                f'<span foreground="{b.colour}">⬤</span>  {target if target else "–"}')

    def _key(self, _c, keyval, _code, state):
        if isinstance(self.get_focus(), (Gtk.Text, Gtk.Entry, Gtk.SpinButton)):
            return False
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        ch = chr(Gdk.keyval_to_unicode(keyval) or 0)
        if ch.isdigit():
            self._digits += ch
            if len(self._digits) == 3:
                digits, self._digits = self._digits, ""
                if 100 <= int(digits) <= 899:
                    self.goto(int(digits))
            self._update_status()
            return True
        steps = {Gdk.KEY_Left: -1, Gdk.KEY_Page_Down: -1, Gdk.KEY_Right: 1, Gdk.KEY_Page_Up: 1}
        if keyval in steps:
            self.goto(self.decoder.step(self.page, steps[keyval]))
            return True
        if keyval == Gdk.KEY_BackSpace and self.history:
            self.goto(self.history.pop(), False)
            return True
        return False

    def find(self):
        q = self.find_e.get_text().strip()
        n = self.decoder.find(q, self.page)
        if n is None:
            self.status.set_text(_("“{q}” is on none of the pages received so far.").format(q=q))
        elif n != self.page:
            self.goto(n)

    # -- status -----------------------------------------------------------------

    def _update_status(self):
        if self._digits:
            self.status.set_text(_("Page {page}").format(page=self._digits.ljust(3, "-")))
            return
        known = len(self.decoder.numbers())
        if not known:
            self.status.set_text(_("Waiting for teletext…"))
            return
        subs = self.decoder.subpages(self.page)
        p = self.decoder.page(self.page)
        if (self.zvbi and self._shown != self.page) or p is None:
            self.status.set_text(_("Searching page {page}…").format(page=self.page) + "   "
                                 + self.decoder.rolling_header.strip())
            return
        text = _("Page {page}").format(page=self.page)
        if len(subs) > 1 and p.subcode in subs:
            text += "   " + _("Subpage {n}/{total}").format(n=subs.index(p.subcode) + 1,
                                                          total=len(subs))
        text += "   " + _("{n} pages received").format(n=known)
        self.status.set_text(text)

    def _tick(self):
        self._update_status()
        return True

    def page_text(self):
        p = self.decoder.page(self.page)
        return p.text() if p is not None else ""

    def save(self):
        d = Path.home() / "Documents"
        d.mkdir(exist_ok=True)
        p = d / f"teletext_{self.channel.name}_{self.page}_{time.strftime('%Y%m%d_%H%M')}.txt"
        p.write_text(self.page_text())

    def _stop_pipeline(self):
        if self.pipeline:
            self.feeder.stop()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        with self._frame_lock:
            self._pending = None

    def _teardown(self):
        if self._status_timer:
            GLib.source_remove(self._status_timer)
            self._status_timer = None
        if hasattr(self.capture, "want_teletext") and not getattr(self, "_ttx_released", False):
            self._ttx_released = True
            self.capture.want_teletext(False)
        self._stop_pipeline()
