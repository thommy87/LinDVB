# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine's layouts (Europe, US, Japan) with the marks of
lindvb.descriptors.styles."""

import time
import types

import pytest

from lindvb.descriptors import features as pf
from lindvb.epg import Event

gi = pytest.importorskip("gi")
gb = pytest.importorskip("lindvb.ui.guidebook")
from lindvb.ui import guidebook_jp as jp  # noqa: E402
from lindvb.ui import guidebook_us as us  # noqa: E402


def at(h, m=0):
    return int(time.mktime((2026, 12, 12, h, m, 0, 0, 0, -1)))


def _ch(i, name="WLDV", vch="2"):
    return types.SimpleNamespace(name=name, key=f"k{i}", number=i + 1, vchannel=vch)


def test_default_layout_follows_the_symbol_style(monkeypatch):
    """The layout of the viewer's symbol style (lindvb.descriptors.styles):
    the US grid, the Japanese page, else the European magazine."""
    def chans(*systems):
        return [types.SimpleNamespace(delsys=d) for d in systems]
    assert gb.default_style({"symbol_style": "usa"}, []) == "us"
    assert gb.default_style({"symbol_style": "jpn"}, []) == "japan"
    assert gb.default_style({"symbol_style": "gbr"}, chans("atsc")) == "europe"
    # a locale without a region: the reception decides
    for var in ("LC_ALL", "LC_MESSAGES", "LANGUAGE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LANG", "C.UTF-8")
    assert gb.default_style({}, chans("dvb-s2", "dvb-t2")) == "europe"
    assert gb.default_style({}, chans("atsc", "atsc", "dvb-t")) == "us"
    assert gb.default_style({}, chans("isdb-s", "isdb-s")) == "japan"
    assert gb.default_style({}, chans("isdb-t")) == "europe"         # Brazil's marks
    monkeypatch.setenv("LANG", "ja_JP.UTF-8")
    assert gb.default_style({}, chans("isdb-t")) == "japan"
    assert gb.page_sizes("us") == us.PAGE_SIZES and gb.page_sizes("europe") == gb.PAGE_SIZES


def _us_channels():
    movie = Event(at(20), 7200, "The House on the Cliff", genre="Movie", categories=["Movie"],
                  star_rating="8.1/10", year=1993, ratings=[["USA", 10, "TV-PG"]],
                  features=[pf.SUBTITLES, pf.STEREO], image="https://img/x.jpg",
                  description="A storm.")
    return [(_ch(0), [Event(at(18), 1800, "Local News", features=[pf.SUBTITLES]),
                      Event(at(18, 30), 5400, "Quiz Kings", repeat=True), movie]),
            (_ch(1, "KTRX", "4"), [Event(at(17), 7200, "College Football", genre="Sports"),
                                   Event(at(20, 30), 3600, "Grand Prix", premiere=True,
                                         live=True, image="https://img/y.jpg")])]


def test_us_grid_pick_and_movies():
    day0 = gb.day_bounds(at(12))[0]
    chans = _us_channels()
    assert us.stars(chans[0][1][2]) == "★★★"
    assert us.ampm(at(20), True) == "8 PM" and us.ampm(at(18, 30)) == "6:30"
    assert us.tonights_pick(chans, day0)[1].title == "The House on the Cliff"
    chans[0][1][2].star_rating = ""
    assert us.tonights_pick(chans, day0)[1].title == "Grand Prix"          # new, with picture
    chans[0][1][2].star_rating = "8.1/10"
    page = us.layout_page(gb.text_context(), 1600, chans, day0, 8, now=at(19),
                          selected=("k0", at(18)), image=lambda u: None)
    assert page.paper == us.PAPER
    kinds = {i.kind for i in page.items}
    assert {"numplate", "roundmark", "circlemark", "boxmark", "hatch", "frame", "invmark"} <= kinds
    titles = [h.event.title for h in page.hits]
    assert titles.count("The House on the Cliff") == 3          # grid, pick, movies tonight
    assert "College Football" in titles                          # started before the grid
    assert page.images == [("https://img/x.jpg", False)]
    hit = next(h for h in page.hits if h.event.title == "Quiz Kings")
    assert page.hit(hit.x + 3, hit.y + 3).event.title == "Quiz Kings"
    # the morning has nothing of it
    late = us.layout_page(gb.text_context(), 900, chans, day0, 8, now=at(19), window=0)
    assert not late.hits


def test_japanese_page_blocks_and_marks():
    day0 = gb.day_bounds(at(12))[0]
    evs = [Event(at(19), 1800, "ニュース[字]"),
           Event(at(19, 30), 6300, "\U0001F21Fドラマ　崖の上の家\U0001F211", "第1話",
                 features=[pf.DESCRIPTION]),
           Event(at(21, 15), 2700, "音楽の夕べ", repeat=True, features=[pf.STEREO])]
    assert [m.text for m in jp.jp_marks(evs[1])] == ["字", "解", "新"]
    assert [m.text for m in jp.jp_marks(evs[2])] == ["S", "再"]
    chans = [(_ch(i, "東和総合", ""), evs) for i in range(5)]
    page = jp.layout_page(gb.text_context(), 1400, chans, day0, 5, now=at(10))
    assert page.paper == jp.PAPER
    assert len(page.hits) == 15
    a, b = (next(h for h in page.hits if h.event is e and h.channel.key == "k0") for e in evs[:2])
    assert b.h == pytest.approx(a.h * 3.5)                       # as high as it lasts
    assert b.y == pytest.approx(a.y + a.h)
    texts = [i.data.get_text() for i in page.items if i.kind == "text"]
    assert "ドラマ　崖の上の家" in texts and "ニュース" in texts
    assert {"invmark", "boxmark", "numplate"} <= {i.kind for i in page.items}
    assert page.anchor > 0                                       # opens at now
    other = jp.layout_page(gb.text_context(), 1400, chans, day0, 5, now=at(10) + 3 * 86400)
    assert other.anchor > page.anchor                            # another day: the evening


@pytest.mark.parametrize("style", ["europe", "us", "japan"])
def test_magazine_switches_its_style(style):
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    from windowsmoke import headless_app
    from lindvb.channels import Channel
    from lindvb.ui.epg import EPGWindow
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    for key in [gb.STYLE_KEY] + list(gb._SIZE_KEYS.values()):
        app.settings.pop(key, None)
    ch = Channel(name="WLDV", delsys="atsc", frequency=533000000, sid=1)
    app.db.channels.append(ch)
    evening = gb.day_bounds(time.time())[0] + 15 * 3600            # 20.00
    app.epg.add_many(ch.epg_key, [Event(evening, 3600, "Harbor Patrol[字]", repeat=True)], "eit")
    win = EPGWindow(app, None)
    try:
        mag = win.magazine
        assert mag.style == "us"                                  # ATSC channels
        mag.style_dd.set_selected([k for k, _n in gb.STYLES].index(style))
        mag._on_resize(None, 1300, 800)
        assert mag.style == style and app.settings.get(gb.STYLE_KEY, "us") == style
        assert mag.window_dd.get_visible() == (style == "us")
        assert mag.per_page == gb.page_sizes(style)[0]
        mag.size_dd.set_selected(1)
        assert app.settings[gb._SIZE_KEYS[style]] == gb.page_sizes(style)[1]
        hit = next(h for h in mag._page.hits if h.event.title.startswith("Harbor Patrol"))
        mag._on_click(None, 1, hit.x + 2, hit.y + 2)
        assert win.selected_event[1].title.startswith("Harbor Patrol")
    finally:
        win.destroy()
