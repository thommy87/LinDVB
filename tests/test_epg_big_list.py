# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme guide with thousands of channels: the window keeps answering
(it worked through the whole list at once, 7 to 9 s, hang.log of 30.12.) and
the TV guide draws only the part on screen."""

import textwrap

import pytest

pytest.importorskip("gi")

import windowsmoke  # noqa: E402  (needs gi)

SCRIPT = textwrap.dedent("""
    import time
    from gi.repository import GLib
    from lindvb.channels import Channel
    from lindvb.epg import Event
    from lindvb.ui import epg as ui
    app = windowsmoke.headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    app.db.channels = [Channel(f"Channel {i}", delsys="iptv", url=f"http://x/{i}",
                               xmltv_id=f"c{i}") for i in range(3000)]
    now = int(time.time())
    for i in range(3000):
        app.epg.events[f"xmltv:c{i}"] = {"xmltv": {
            now - 600 + j * 1800: Event(now - 600 + j * 1800, 1800, f"P {i} {j}")
            for j in range(3)}}
    ui.FIRST_SLICE = 0.0                  # go on in slices even on a fast computer
    ctx = GLib.MainContext.default()

    def finish(win):
        steps = 0
        while win._pass:
            ctx.iteration(True)
            steps += 1
        return steps
    win = ui.EPGWindow(app, None, app.db.channels[5])
    assert win.ch_store.get_n_items() == 3    # the channel asked for is there at once
    assert win._pass and not win._timeline_rows
    app.epg.notify()                          # new guide data meanwhile
    assert win._again
    finish(win)
    assert len(win._timeline_rows) == win.now_store.get_n_items() == 3000
    assert win.now_store.get_item(2999).data[1].title == "P 2999 0"
    assert win.selected_event[0].name == "Channel 5"
    win._pass_stop()
    win._pass_took, win._pass_end = 10.0, time.monotonic()
    app.epg.notify()                          # the next pass has to wait its time
    assert win._pass_wait and not win._pass
    win.refresh()
    finish(win)
    assert win.now_store.get_n_items() == 3000

    # the timeline: scrolled down, only rows on screen are drawn
    import cairo
    drawn = []
    class Cr:
        def __init__(self, cr): self._cr = cr
        def show_text(self, t): drawn.append(t)
        def __getattr__(self, n): return getattr(self._cr, n)
    v = types.SimpleNamespace(get_value=lambda: 24 + 1000 * ui.ROW_H)
    h = types.SimpleNamespace(get_value=lambda: 0)
    win.tl_sw = types.SimpleNamespace(get_vadjustment=lambda: v, get_hadjustment=lambda: h)
    win._draw_timeline(None, Cr(cairo.Context(cairo.ImageSurface(0, 800, 340))), 800, 340)
    names = [t for t in drawn if t.startswith("Channel")]
    assert names[0] == "Channel 1000" and 10 <= len(names) <= 12, names
    win.refresh()
    win._on_close()
    assert not win._pass and win._guide_changed not in app.epg.listeners

    # a slow computer: the empty list fills as it goes, the details stay on
    # the channel asked for, or go to the one in focus
    more = ui.EPGWindow._show_more
    shown = []
    ui.EPGWindow._show_more = lambda w, st: (shown.append(1), more(w, st))[1]
    clock = [0.0]
    def slow():
        clock[0] += 0.4
        return clock[0]
    real, ui.time = ui.time, types.SimpleNamespace(**{**vars(time), "monotonic": slow})
    app.db.channels = app.db.channels[:20]
    for channel, playing, name in ((app.db.channels[5], None, "Channel 5"),
                                   (None, app.db.channels[7], "Channel 7")):
        app.window = types.SimpleNamespace(current=playing)
        win = ui.EPGWindow(app, None, channel)
        finish(win)
        assert len(shown) > 3 and win.now_store.get_n_items() == 20, shown
        assert win.selected_event[0].name == name, win.selected_event[0].name
        win._on_close()
    print("OK")
""")


def test_a_big_channel_list_does_not_stop_the_window(tmp_path):
    windowsmoke.run_script(SCRIPT, tmp_path)


def test_a_look_at_all_channels_keeps_every_merged_guide():
    from lindvb.epg import Event, EPGStore
    store = EPGStore(persist=False)
    for i in range(6000):
        store.add_many(f"xmltv:{i}", [Event(10 ** 10, 60, "x")])
    first = [store.merged(f"xmltv:{i}") for i in range(6000)]
    assert all(store.merged(f"xmltv:{i}") is evs for i, evs in enumerate(first))
