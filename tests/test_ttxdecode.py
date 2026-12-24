# SPDX-License-Identifier: GPL-2.0-or-later
"""Teletext pages: the text decoder and the teletext window (0.x showed
teletextdec's text output, all rows on one line and bytes of garbage)."""

import os
import shutil
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(__file__))

import ttxkit as tk  # noqa: E402
from lindvb.ttxdecode import TeletextDecoder, UNHAM, _HAM84  # noqa: E402

INDEX = {
    1: [tk.DOUBLE_HEIGHT, tk.YELLOW, "Ereignis- und Dokumentationskanal"],
    3: [tk.WHITE, "Nachrichten ......... 123"],
    4: [tk.CYAN, "Wetter .............. 171"],
    5: [tk.MOSAIC_RED, "\x7f\x7f\x7f\x7f", tk.WHITE, "Grüße aus Köln"],
    24: [tk.RED, "Aktuell", tk.GREEN, "Sport", tk.YELLOW, "Wetter", tk.CYAN, "Index"],
}


def _decoder(*pages):
    d = TeletextDecoder()
    for units in pages:
        d.feed(tk.pes(units))
    return d


def test_hamming_corrects_one_bit():
    for value, word in enumerate(_HAM84):
        assert UNHAM[word] == value
        for bit in range(8):
            assert UNHAM[word ^ (1 << bit)] == value
    assert UNHAM[_HAM84[0] ^ 0x03] == -1                   # two bits: unusable


def test_page_rows_and_national_characters():
    d = _decoder(tk.page_units(0x100, INDEX, fastext=[0x123, 0x200, 0x171, None, None, 0x100]))
    p = d.page(100)
    rows = p.text_rows()
    assert rows[0][1:4] == "100" and "LinDVB Text" in rows[0]
    assert rows[1].strip() == "Ereignis- und Dokumentationskanal"
    assert rows[2] == ""                                  # under the double height row
    assert rows[3].strip() == "Nachrichten ......... 123"
    assert rows[5].strip() == "Grüße aus Köln"            # mosaics become spaces
    assert p.text().splitlines()[3].strip() == "Nachrichten ......... 123"
    assert p.links == [123, 200, 171, None, None, 100]


def test_other_magazine_links():
    d = _decoder(tk.page_units(0x100, {1: "x"}, fastext=[0x456, 0x899]))
    assert d.page(100).links[:2] == [456, 899]


def test_numbers_on_the_page_can_be_clicked():
    p = _decoder(tk.page_units(0x100, INDEX)).page(100)
    row = p.text_rows()[3]
    col = row.index("123")
    assert [p.number_at(c, 3) for c in (col, col + 1, col + 2)] == [123] * 3
    assert p.number_at(col - 2, 3) is None
    assert p.number_at(0, 30) is None


def test_subpages_and_erase():
    d = _decoder(tk.page_units(0x101, {2: "eins"}, subcode=1),
                 tk.page_units(0x101, {2: "zwei"}, subcode=2))
    assert d.subpages(101) == [1, 2]
    assert d.page(101).text().splitlines()[2] == "zwei"
    assert d.page(101, 1).text().splitlines()[2] == "eins"
    d.feed(tk.pes(tk.page_units(0x101, {3: "neu"}, subcode=1)))
    assert d.page(101).text().splitlines()[1:] == ["", "", "neu"]    # erased first


def test_rows_go_to_the_page_of_their_magazine():
    """Pages of magazines 1 and 2 sent interleaved (parallel mode)."""
    units = [tk.header(0x100), tk.header(0x200), tk.row(0x100, 1, "eins"),
             tk.row(0x200, 1, "zwei")]
    d = _decoder(units)
    assert d.page(100).text().splitlines()[1] == "eins"
    assert d.page(200).text().splitlines()[1] == "zwei"


def test_time_filling_header_ends_the_page():
    units = [tk.header(0x100), tk.row(0x100, 1, "eins"), tk.header(0x1FF),
             tk.row(0x100, 2, "verirrt")]
    d = _decoder(units)
    assert d.page(100).text().splitlines()[1:] == ["eins"]
    assert d.numbers() == [100]


def test_step_and_find():
    d = _decoder(tk.page_units(0x100, INDEX), tk.page_units(0x123, {2: "Tor für Köln"}),
                 tk.page_units(0x171, {2: "Sonne"}))
    assert d.step(100, 1) == 123 and d.step(123, 1) == 171 and d.step(171, 1) == 172
    assert d.step(123, -1) == 100 and d.step(100, -1) == 100
    assert d.find("köln", 100) == 123
    assert d.find("KÖLN", 123) == 100                     # wraps around
    assert d.find("Regen", 100) is None


def test_parity_error_keeps_the_old_character():
    d = _decoder(tk.page_units(0x100, {1: "Hallo"}))
    bad = bytearray(tk.row(0x100, 1, "Hxllo"))
    bad[4 + 2 + 1] ^= 0x01                                # the 'x' (bit reversed)
    d.feed(tk.pes([tk.header(0x100, erase=False), bytes(bad)]))
    assert d.page(100).text().splitlines()[1] == "Hallo"


# -- the window --------------------------------------------------------------------

def _pages():
    return [tk.pes(tk.page_units(0x100, INDEX, fastext=[0x123, 0x171, None, None])),
            tk.pes(tk.page_units(0x123, {2: [tk.YELLOW, "Nachrichten"], 4: "Seite 123"})),
            tk.pes(tk.page_units(0x171, {2: "Wetter"}))] * 4


@pytest.fixture
def window(tmp_path):
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst, Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    Gst.init(None)
    for e in ("tsdemux", "mpegtsmux", "appsink"):
        if Gst.ElementFactory.find(e) is None:
            pytest.skip(f"{e} missing")
    from lindvb.tuner import SegmentStore
    from lindvb.ui.teletext import TeletextWindow
    ts = tk.make_ts(tmp_path / "ttx.ts", _pages())
    store = SegmentStore(tmp_path / "buf")
    shutil.copy(ts, store.path(0))
    store.finished = True
    wanted = []
    capture = types.SimpleNamespace(store=store, byte_rate=lambda: 10_000_000,
                                    want_teletext=wanted.append)
    channel = types.SimpleNamespace(name="Test", sid=1)
    win = TeletextWindow(None, None, capture, channel)
    win.present()
    yield win, wanted
    win.close()
    assert wanted == [True, False]


def _wait(cond, timeout=15):
    from gi.repository import GLib
    ctx = GLib.MainContext.default()
    end = time.monotonic() + timeout
    while time.monotonic() < end and not cond():
        ctx.iteration(False)
        time.sleep(0.01)
    return cond()


def test_window_shows_the_page_and_follows_links(window):
    win, _wanted = window
    assert _wait(lambda: win.decoder.page(100) is not None)
    assert "Nachrichten ......... 123" in win.page_text()
    if win.zvbi:                       # the page as libzvbi draws it: 40 x 25 cells
        assert _wait(lambda: win.view.texture is not None)
        assert (win.view.texture.get_width(), win.view.texture.get_height()) == (480, 250)       # without the side panel column
    else:
        assert "Nachrichten" in win.text.get_buffer().props.text
    assert _wait(lambda: [b.target for b in win.fastext] == [123, 171, None, None])

    row = win.decoder.page(100).text_rows()[3]
    win._cell_clicked(row.index("123") + 1, 3)
    assert win.page == 123 and win.history == [100]
    assert _wait(lambda: "Seite 123" in win.page_text())
    if win.zvbi:
        assert _wait(lambda: win._shown == 123)

    win.fastext[1].emit("clicked")                         # page 123 has no links
    assert win.page == 123
    win.find_e.set_text("Wetter")
    win.find()
    assert win.page == 171
    win.goto(win.history.pop(), False)
    assert win.page == 123
