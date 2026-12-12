# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine's styles (Europe, US, Japan) and the marks they
print: closed captions, sound, rating label, live, premiere and repeat from
the ATSC EIT, DVB-I and XMLTV, and the ARIB marks of Japanese titles."""

import struct
import time
import types

import pytest

from lindvb import atsc
from lindvb import contentguide as cg
from lindvb import progfeatures as pf
from lindvb.epg import Event, read_xmltv, write_xmltv


def _desc(tag, body):
    return bytes([tag, len(body)]) + bytes(body)


def test_atsc_event_descriptors():
    text = b"\x01eng\x01\x00\x00\x05TV-PG"          # a multiple string "TV-PG"
    advisory_text = [1, 1, 1, 0, 3, len(text)] + list(text)
    descriptors = (_desc(atsc.CAPTION_SERVICE, [0xC1, 0x65, 0x6E, 0x67, 0x00, 0x00, 0x00]) +
                   _desc(atsc.AC3_AUDIO, [0x08, 0x40, (5 << 5) | (2 << 1)]) +
                   _desc(atsc.CONTENT_ADVISORY, advisory_text) +
                   _desc(atsc.GENRE, [0xE3, 0x22, 0x6E, 0x3C]))
    e = atsc.event_details(Event(0, 60, "x"), descriptors)
    assert pf.SUBTITLES in e.features and pf.STEREO in e.features
    assert e.rating_label == "TV-PG"
    assert e.repeat and not e.premiere and not e.live
    assert e.genre == "Movie" and e.categories == ["Movie", "Drama"]
    # without a text the label comes from the US region's values
    values = [1, 1, 2, 0, 4, 7, 3, 0]                 # TV-14 and PG
    e = atsc.event_details(Event(0, 60, "x"), _desc(atsc.CONTENT_ADVISORY, values) +
                           _desc(atsc.GENRE, [0xE2, 0x59, 0x66]) +
                           _desc(atsc.AC3_AUDIO, [0x08, 0x40, 7 << 1]))
    assert (e.rating_label, e.min_age) == ("TV-14", 14)
    assert e.live and e.premiere and not e.categories
    assert pf.SURROUND in e.features
    # broken descriptors cost nothing
    atsc.event_details(Event(0, 60, "x"), _desc(atsc.CONTENT_ADVISORY, [5, 1]) + b"\x86")


def test_atsc_eit_reads_the_descriptors():
    g = atsc.AtscGuide()
    g.sources[3] = (1, 2)
    title = b"\x01eng\x01\x00\x00\x04News"
    desc = _desc(atsc.CAPTION_SERVICE, [0xC1, 0x65, 0x6E, 0x67, 0, 0, 0])
    ev = (struct.pack(">H", 0xC000 | 7) + struct.pack(">I", 1_000_000_000) +
          (0xC00000 | 1800).to_bytes(3, "big") + bytes([len(title)]) + title +
          struct.pack(">H", 0xF000 | len(desc)) + desc)
    body = bytes([0xCB, 0, 0, 0, 3, 0xC1, 0, 0, 0, 1]) + ev
    section = body[:1] + (0xF000 | (len(body) - 3 + 4)).to_bytes(2, "big") + body[3:] + b"\0" * 4
    out = g.feed_bytes(section)
    assert out and pf.SUBTITLES in out[0][1][0].features


TVA = b"""<TVAMain xmlns="urn:tva:metadata:2024"><ProgramDescription><ProgramLocationTable>
<Schedule serviceIDRef="s"><ScheduleEvent><Program crid="crid://a"/>
<PublishedStartTime>2026-12-12T19:00:00Z</PublishedStartTime><PublishedDuration>PT1H</PublishedDuration>
<Live value="true"/><Repeat/><LastShowing value="false"/></ScheduleEvent>
<ScheduleEvent><Program crid="crid://b"/>
<PublishedStartTime>2026-12-12T20:00:00Z</PublishedStartTime><PublishedDuration>PT1H</PublishedDuration>
<FirstShowing value="true"/><LastShowing value="true"/></ScheduleEvent>
</Schedule></ProgramLocationTable></ProgramDescription></TVAMain>"""


def test_dvbi_schedule_flags():
    _p, items = cg.parse_tva(TVA)
    a, b = (i.event for i in items)
    assert (a.live, a.repeat, a.premiere, a.final) == (True, True, False, False)
    assert (b.live, b.repeat, b.premiere, b.final) == (False, False, True, True)


XMLTV = b"""<tv><programme start="20261212200000 -0500" stop="20261212210000 -0500" channel="a">
<title>Harbor Patrol</title><new/><last-chance/><subtitles type="teletext"/>
<rating system="MPAA"><value>PG</value></rating>
<rating system="VCHIP"><value>TV-PG</value></rating></programme></tv>"""


def test_xmltv_rating_label_and_last_chance():
    _ch, items = read_xmltv(XMLTV)
    ev = items[0][1]
    assert (ev.rating_label, ev.premiere, ev.final) == ("TV-PG", True, True)
    ch = types.SimpleNamespace(epg_key="k", name="A", number=1, xmltv_id="a")
    store = types.SimpleNamespace(for_key=lambda key, since=None: [ev])
    data = write_xmltv(store, [ch], since=0)
    _ch, back = read_xmltv(data)
    assert (back[0][1].rating_label, back[0][1].final) == ("TV-PG", True)


def test_arib_marks_in_titles():
    assert pf.title_marks("ドラマ[字][再]") == ("ドラマ", ["字", "再"])
    assert pf.title_marks("\U0001F21FNHKニュース7\U0001F211") == ("NHKニュース7", ["新", "字"])
    assert pf.title_marks("映画「X」【字】【解】") == ("映画「X」", ["字", "解"])
    assert pf.title_marks("Tatort (Wdh.)") == ("Tatort", ["再"])
    assert pf.title_marks("News (S)") == ("News (S)", [])          # no Japanese mark
    ev = Event(0, 60, "ドラマ\U0001F211\U0001F214[S]\U0001F221")
    assert pf.event_features(ev) == [pf.STEREO, pf.ORIGINAL, pf.SUBTITLES]
    assert pf.event_flags(ev) == {"final"}
    assert pf.event_flags(Event(0, 60, "x", premiere=True, live=True)) == {"new", "live"}


# -- the styles ----------------------------------------------------------------------

gi = pytest.importorskip("gi")
gb = pytest.importorskip("lindvb.ui.guidebook")
from lindvb.ui import guidebook_jp as jp  # noqa: E402
from lindvb.ui import guidebook_us as us  # noqa: E402


def at(h, m=0):
    return int(time.mktime((2026, 12, 12, h, m, 0, 0, 0, -1)))


def _ch(i, name="WLDV", vch="2"):
    return types.SimpleNamespace(name=name, key=f"k{i}", number=i + 1, vchannel=vch)


def test_default_style_follows_the_channels():
    def chans(*systems):
        return [types.SimpleNamespace(delsys=d) for d in systems]
    assert gb.default_style({}, chans("dvb-s2", "dvb-t2")) == "europe"
    assert gb.default_style({}, chans("atsc", "atsc", "dvb-t")) == "us"
    assert gb.default_style({}, chans("isdb-t", "isdb-t")) == "japan"
    assert gb.default_style({"hbbtv_country": "BRA"}, chans("isdb-t")) == "europe"
    assert gb.default_style({"hbbtv_country": "JPN"}, chans("dvb-s2")) == "japan"
    assert gb.page_sizes("us") == us.PAGE_SIZES and gb.page_sizes("europe") == gb.PAGE_SIZES


def _us_channels():
    movie = Event(at(20), 7200, "The House on the Cliff", genre="Movie", categories=["Movie"],
                  star_rating="8.1/10", year=1993, rating_label="TV-PG",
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
    assert jp.jp_marks(evs[1]) == ["字", "解", "新"]
    assert jp.jp_marks(evs[2]) == ["S", "再"]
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
