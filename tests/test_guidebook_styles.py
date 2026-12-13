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
    # the whole day (5.00 to 5.00) scrolls sideways; six hours fit the screen
    assert page.width > 1600 * 3
    assert page.x_of(day0) == 0
    assert page.x_of(at(11)) == pytest.approx(page.x_of(at(8)) * 2)
    assert page.anchor_x == pytest.approx(page.x_of(at(18, 30)))          # now: 19.00
    other = us.layout_page(gb.text_context(), 1600, chans, day0, 8, now=at(10) + 86400,
                           window=0)
    assert other.anchor_x == pytest.approx(other.x_of(at(6)))              # the morning
    # the channel column and the sidebar stay in place and catch the clicks
    cell = next(h for h in page.hits if not h.sticky and h.event.title == "Quiz Kings")
    scroll = page.x_of(at(18))
    assert page.hit(cell.x + 5, cell.y + 5, scroll).event.title == "Quiz Kings"
    pick_box = next(h for h in page.hits if h.sticky)
    assert page.hit(pick_box.x + scroll + 5, pick_box.y + 5, scroll).sticky
    column = next(i for i in page.items if i.kind == "numplate")
    assert column.sticky
    assert page.hit(column.x + scroll + 2, column.y + 2, scroll) is None
    # the day as a scrollbar right under the grid
    bx, by, bw, bh, span = page.hbar
    grid = [i for i in page.items if i.kind == "frame" and i.sticky and i.x < bx][-1]
    assert grid.y + grid.h < by < grid.y + grid.h + 30 and by + bh < page.height
    tx, tw = page.hbar_thumb(0)
    assert tx == pytest.approx(bx) and tw == pytest.approx(bw / 4)      # 6 of 24 hours
    assert page.hbar_thumb(page.width - page.width_seen)[0] + tw == pytest.approx(bx + bw)
    assert page.hbar_scroll(bx + bw / 2, 0) == pytest.approx(page.x_of(at(17)))   # noon + 5
    assert page.hbar_scroll(bx + bw * 2, 0) == pytest.approx(page.width - page.width_seen)
    assert page.on_hbar(bx + 5 + scroll, by + 2, scroll)
    assert not page.on_hbar(bx + 5, by - 20)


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


def test_off_air_is_never_the_pick():
    day0 = gb.day_bounds(at(12))[0]
    pause = Event(at(21), 9 * 3600, "Sendepause", image="img:kika")
    show = Event(at(20), 3600, "Quiz Kings", image="img:quiz")
    chans = [(_ch(0), [pause]), (_ch(1), [show])]
    assert us.tonights_pick(chans, day0)[1] is show
    assert us.tonights_pick([(_ch(0), [pause])], day0) is None
    long_ = Event(at(20), 7 * 3600, "Nachtprogramm", image="img:x")
    assert us.tonights_pick([(_ch(0), [long_])], day0) is None
    for title in ("Sendepause", "Sendeschluss", "Off Air", "Testbild", "放送休止",
                  "Fine delle trasmissioni"):
        assert pf.off_air(Event(at(1), 60, title)), title
    assert not pf.off_air(Event(at(1), 60, "Die Pause des Jahres"))
    assert gb.prime_event([Event(at(20, 15), 9 * 3600, "Sendepause")], day0) is None


def test_japanese_rows_grow_for_short_programmes_and_heads_stay_on_top():
    day0 = gb.day_bounds(at(12))[0]
    evs = [Event(at(2, 30) + 86400, 25 * 60, "観察記録"),
           Event(at(2, 55) + 86400, 5 * 60, "DRIVING SCHOOL"),
           Event(at(3) + 86400, 30 * 60, "ショッピング")]
    plain = [Event(at(2) + 86400, 7200, "深夜映画")]
    chans = [(_ch(0, "東和総合", ""), evs), (_ch(1, "中央", ""), plain)]
    page = jp.layout_page(gb.text_context(), 1400, chans, day0, 5, now=at(10))
    short = next(h for h in page.hits if h.event is evs[1])
    long_ = next(h for h in page.hits if h.event is evs[2])
    probe = gb._Text(gb.text_context(), 1400 / 1600, jp.FAMILY)
    line = probe.size(probe.layout("Xg", 13.5))[1]
    assert short.h >= line                                       # room for its title
    assert long_.h == pytest.approx(30 * jp.PX_PER_MIN * 1400 / 1600)   # others unchanged
    film = next(h for h in page.hits if h.event is plain[0])
    assert film.y + film.h == pytest.approx(long_.y + long_.h + 30 * jp.PX_PER_MIN * 1400 / 1600)
    head = [i for i in page.items if i.top]
    assert head and page.pin_y is not None
    assert page.top_shift(0) == 0 and page.top_shift(page.pin_y + 500) == 500
    # a click on the head that moved down does not reach the programme below it
    scroll = short.y                          # the head now starts at its top
    assert page.hit(short.x + 2, short.y + 2, 0, scroll) is None
    assert page.hit(short.x + 2, short.y + 2) is short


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


def test_us_cells_keep_their_text_inside():
    day0 = gb.day_bounds(at(12))[0]
    c = _ch(0)
    evs = [Event(at(18), 3420, "Sportschau", "Fußball-Bundesliga"),
           Event(at(18, 57), 180, "Lotto am Samstag", "Gewinnzahlen der 50. Ausspielung"),
           Event(at(19), 900, "Tagesschau", categories=["News/Current affairs"]),
           Event(at(19, 10), 3600, "Überlappend"),                 # overlaps in the guide
           Event(at(20), 3600, "BR24", categories=["Social/Political/Economics"])]
    page = us.layout_page(gb.text_context(), 1400, [(c, evs)], day0, 8, now=at(10))
    texts = [i for i in page.items if i.kind == "text" and i.w > 0]
    assert texts and all(i.h > 0 for i in texts)                 # clipped to their cell
    shown = [i.data.get_text() for i in texts]
    assert not any("Lotto" in t for t in shown)                   # 3 minutes: no room
    assert not any("Social/Political" in t for t in shown)        # no EIT genre class
    cells = {h.event.title: h for h in page.hits if h.event in evs}
    assert cells["Tagesschau"].x + cells["Tagesschau"].w <= cells["Überlappend"].x + 0.01
    assert "Lotto am Samstag" in cells                            # still opens on a click


def test_texture_becomes_a_surface():
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GdkPixbuf
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 4)
    pb.fill(0xFF0000FF)
    tex = Gdk.Texture.new_for_pixbuf(pb)
    surf = gb.texture_surface(tex)
    assert surf.get_width() == 8 and bytes(surf.get_data()[:4]) == b"\x00\x00\xff\xff"


def test_details_line_is_not_repeated():
    ev = Event(0, 60, "Der wunderbare Wiplala", "Spielfilm Niederlande 2014",
               genre="Movie/Drama", categories=["Movie/Drama", "Spielfilm"])
    assert gb._detail_markup(ev, True) == "Spielfilm Niederlande 2014"
    ev = Event(0, 60, "X", "Teil 2", genre="Movie/Drama", categories=["Movie/Drama", "Thriller"],
               country="USA", year=1995)
    assert gb._detail_markup(ev, True) == "Teil 2 · Thriller, USA 1995"


def test_the_guide_keeps_what_ran_today(tmp_path, monkeypatch):
    from lindvb import epg
    now = at(18)
    monkeypatch.setattr(epg.time, "time", lambda: now)
    assert epg.day_start(now) == at(5)
    assert epg.day_start(at(3)) == at(5) - 86400
    path = tmp_path / "epg.json"
    monkeypatch.setattr(epg.EPGStore, "path", path)
    store = epg.EPGStore()
    store.add_many("k", [Event(at(4), 1800, "Gestern"), Event(at(6), 1800, "Morgens"),
                         Event(at(20), 1800, "Abends")], "eit")
    store._write(store._snapshot())
    again = epg.EPGStore()
    again.load()
    assert [e.title for e in again.for_key("k", at(5))] == ["Morgens", "Abends"]


def test_magazine_tab_makes_the_window_bigger():
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    from windowsmoke import headless_app
    from lindvb.ui.epg import MAGAZINE_SIZE_KEY, EPGWindow
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    app.settings.pop(MAGAZINE_SIZE_KEY, None)
    win = EPGWindow(app, None)
    try:
        win.present()
        ctx = GLib.MainContext.default()
        for _i in range(20):
            ctx.iteration(False)
        normal = win.get_default_size()
        win.nb.set_current_page(win.magazine_page)
        big = win.get_default_size()
        assert big[0] > normal[0] and big[1] > normal[1]
        win.nb.set_current_page(0)
        assert tuple(win.get_default_size()) == tuple(normal)
    finally:
        win.destroy()
