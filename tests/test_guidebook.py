# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine (a day of four or six channels laid out like a
printed listings magazine) and the guide details it shows: every genre,
credits, episode, repeat, picture, age and the critics' rating from XMLTV,
DVB-I and the EIT's extended event items."""

import time
import types

import pytest

from lindvb import contentguide as cg
from lindvb.descriptors import features as pf
from lindvb.epg import Event, read_xmltv, write_xmltv
from lindvb.epgsources import _apply_items, _extended_items

XMLTV = b"""<tv><programme start="20261212201500 +0100" stop="20261212221500 +0100" channel="a">
<title>Das Haus am Kliff</title>
<credits><director>Peter Lowell</director><actor role="Ada">Margaret Hale</actor>
<actor>Tom Ashby</actor><presenter>Karin Moll</presenter></credits>
<date>1993</date><category lang="de">Spielfilm</category><category lang="de">Drama</category>
<category lang="en">Movie</category><icon src="https://img.example/kliff.jpg"/>
<country>GB</country><episode-num system="xmltv_ns">1.4.</episode-num><previously-shown/>
<rating system="FSK"><value>FSK 12</value></rating>
<star-rating system="TV Spielfilm"><value>3/5</value></star-rating>
<star-rating system="IMDb"><value>7,2/10</value></star-rating></programme></tv>"""


def test_xmltv_details_are_all_read():
    _ch, items = read_xmltv(XMLTV, "de")
    ev = items[0][1]
    assert ev.genre == "Spielfilm" and ev.categories == ["Spielfilm", "Drama"]
    assert ev.credits == [["director", "Peter Lowell", ""], ["actor", "Margaret Hale", "Ada"],
                          ["actor", "Tom Ashby", ""], ["presenter", "Karin Moll", ""]]
    assert (ev.year, ev.country, ev.episode) == (1993, "GB", "S2 E5")
    assert ev.repeat and not ev.premiere
    assert ev.min_age == 12
    assert ev.star_rating == "7.2/10"           # the IMDb rating comes first
    assert ev.image == "https://img.example/kliff.jpg"


def test_xmltv_export_keeps_the_details():
    _ch, items = read_xmltv(XMLTV, "de")
    ev = items[0][1]
    ch = types.SimpleNamespace(epg_key="k", name="Das Erste", number=1, xmltv_id="a")
    store = types.SimpleNamespace(for_key=lambda key, since=None: [ev])
    _ch2, again = read_xmltv(write_xmltv(store, [ch], since=0), "de")
    back = again[0][1]
    for f in ("categories", "credits", "year", "country", "repeat", "min_age", "star_rating",
              "image", "episode"):
        assert getattr(back, f) == getattr(ev, f), f


def test_xmltv_without_details_stays_plain():
    _ch, items = read_xmltv(b'<tv><programme start="20261212201500 +0000" '
                            b'stop="20261212211500 +0000" channel="a"><title>X</title>'
                            b'<episode-num system="onscreen">Folge 12</episode-num>'
                            b'</programme></tv>')
    ev = items[0][1]
    assert (ev.categories, ev.credits, ev.star_rating, ev.min_age, ev.image) == ([], [], "", 0, "")
    assert ev.episode == "Folge 12" and not ev.repeat


def _item(desc, text):
    d, t = desc.encode("latin-1"), text.encode("latin-1")
    return bytes([len(d)]) + d + bytes([len(t)]) + t


def test_eit_extended_items_give_credits_year_and_country():
    data = (_item("Regie", "Peter Lowell") + _item("Darsteller", "Margaret Hale, Tom Ashby")
            + _item("Produktionsjahr", "1993") + _item("Produktionsland", "GB"))
    items = _extended_items(data)
    assert items[0] == ("Regie", "Peter Lowell")
    ev = Event(0, 60, "Film")
    _apply_items(ev, items)
    assert ev.credits == [["director", "Peter Lowell", ""], ["actor", "Margaret Hale", ""],
                          ["actor", "Tom Ashby", ""]]
    assert (ev.year, ev.country) == (1993, "GB")


TVA = b"""<TVAMain xmlns="urn:tva:metadata:2024" xml:lang="de"><ProgramDescription>
 <ProgramInformationTable><ProgramInformation programId="crid://x/film">
  <BasicDescription><Title>Der Film</Title>
   <Genre href="urn:dvb:metadata:cs:ContentSubject:2019:1"/>
   <Genre href="urn:dvb:metadata:cs:ContentSubject:2019:6"/>
   <CreditsList>
    <CreditsItem role="urn:tva:metadata:cs:TVARoleCS:2011:DIRECTOR">
     <PersonName><GivenName>Peter</GivenName><FamilyName>Lowell</FamilyName></PersonName></CreditsItem>
    <CreditsItem role="urn:tva:metadata:cs:TVARoleCS:2011:ACTOR">
     <PersonName><GivenName>Margaret</GivenName><FamilyName>Hale</FamilyName></PersonName>
     <Character><GivenName>Ada</GivenName></Character></CreditsItem>
   </CreditsList>
   <ProductionDate><TimePoint>1993</TimePoint></ProductionDate>
   <ProductionLocation>gb</ProductionLocation>
  </BasicDescription></ProgramInformation></ProgramInformationTable>
 <ProgramLocationTable><Schedule serviceIDRef="x">
  <ScheduleEvent><Program crid="crid://x/film"/>
   <PublishedStartTime>2026-11-02T20:15:00Z</PublishedStartTime>
   <PublishedDuration>PT1H30M</PublishedDuration></ScheduleEvent>
 </Schedule></ProgramLocationTable></ProgramDescription></TVAMain>"""


def test_dvbi_programme_details():
    _progs, items = cg.parse_tva(TVA)
    ev = items[0].event
    assert ev.categories == ["Movie/Drama", "Music/Ballet/Dance"]
    assert ev.credits == [["director", "Peter Lowell", ""], ["actor", "Margaret Hale", "Ada"]]
    assert (ev.year, ev.country) == (1993, "gb")


# -- the magazine --------------------------------------------------------------

gi = pytest.importorskip("gi")
gb = pytest.importorskip("lindvb.ui.guidebook")


def test_plaques_and_rating():
    assert gb.plaque(Event(0, 60, "x", genre="Movie/Drama")) == "MOVIE"
    assert gb.plaque(Event(0, 60, "x", genre="Movie/Drama", episode="S1 E2")) == "SERIES"
    assert gb.plaque(Event(0, 60, "x", categories=["Krimiserie"])) == "SERIES"
    assert gb.plaque(Event(0, 60, "x", genre="Sports")) == "SPORT"
    assert gb.plaque(Event(0, 60, "x", genre="Music/Ballet/Dance")) == "MUSIC"
    assert gb.plaque(Event(0, 60, "x")) == ""
    assert gb.star_rating(Event(0, 60, "x", star_rating="4.5/10"))[0] == "★"
    assert gb.star_rating(Event(0, 60, "x", star_rating="4.5/10"))[1] in ("4.5/10", "4,5/10")
    assert gb.star_rating(Event(0, 60, "x")) is None
    assert gb.clock(time.mktime((2026, 12, 12, 20, 15, 0, 0, 0, -1))) == "20.15"
    assert gb.code(Event(0, 60, "x", event_id=4510289)) == "4-510-289"


def _day(t0):
    def at(h, m):
        return int(time.mktime((2026, 12, 12, h, m, 0, 0, 0, -1)))
    return [Event(at(18, 0), 3600, "Länderreise", genre="Education/Science"),
            Event(at(19, 0), 4500, "Wetter"),
            Event(at(20, 15), 6300, "Das Haus am Kliff", "Drama", "Cornwall um 1920.",
                  genre="Movie/Drama", event_id=7151685, star_rating="8.2/10",
                  features=[pf.HD, pf.ORIGINAL], bw=True, min_age=12, image="https://img/x.jpg",
                  credits=[["actor", "Margaret Hale", ""], ["director", "Peter Lowell", ""]]),
            Event(at(22, 0), 1800, "Tagesthemen")]


def _channels(n):
    return [(types.SimpleNamespace(name=f"Sender {i}", key=f"k{i}", number=i + 1, vchannel=""),
             _day(0)) for i in range(n)]


def _page(per, **kw):
    day0 = gb.day_bounds(time.mktime((2026, 12, 12, 12, 0, 0, 0, 0, -1)))[0]
    return gb.layout_page(gb.text_context(), 1400, _channels(per), day0, per,
                          now=day0, title="Samstag", **kw), day0


def test_day_and_main_programme():
    day0, end = gb.day_bounds(time.mktime((2026, 12, 13, 2, 0, 0, 0, 0, -1)))
    assert time.localtime(day0)[:4] == (2026, 12, 12, 5) and end - day0 == 86400
    evs = _day(0)
    assert gb.prime_event(evs, day0).title == "Das Haus am Kliff"
    assert gb.prime_event(evs[:2], day0) is None


def test_four_channels_get_the_2015_box_with_picture():
    page, _day0 = _page(4)
    boxes = [i for i in page.items if i.kind == "timebox"]
    assert len(boxes) == 4
    assert [i.data for i in page.items if i.kind == "picture"] == ["https://img/x.jpg"] * 4
    assert page.images[0] == ("https://img/x.jpg", False)
    kinds = {i.kind for i in page.items}
    assert {"plaque", "icon", "boxmark", "textmark", "plate"} <= kinds
    # a click on the box opens its programme, one on its number records it
    box = boxes[0]
    hit = page.hit(box.x + box.w + 10, box.y + 5)
    assert hit.event.title == "Das Haus am Kliff" and hit.what == "select"
    rec = [h for h in page.hits if h.what == "record"]
    assert rec and all(h.event.event_id for h in rec)


def test_six_channels_keep_the_list_with_a_framed_2015():
    page, _day0 = _page(6)
    assert len([i for i in page.items if i.kind == "timebox"]) == 6
    assert not [i for i in page.items if i.kind == "picture"]
    assert len({h.channel.key for h in page.hits}) == 6


def test_selection_is_marked_and_logos_take_the_plate():
    plain, day0 = _page(4)
    marked, _d = _page(4, selected=("k0", _day(0)[2].start), logo=lambda c: (100, 50))
    assert len(marked.items) == len(plain.items) + 1
    assert all(i.data[0] == "logo" for i in marked.items if i.kind == "plate")


def test_the_page_draws_in_its_own_colours():
    cairo = pytest.importorskip("cairo")
    page, _day0 = _page(4)
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, int(page.width), int(page.height))
    cr = cairo.Context(surf)
    gb.draw_page(cr, page, image_surface=lambda url: None)
    data = surf.get_data()
    stride = surf.get_stride()
    b, g, r = data[stride * 2 + 2 * 4:stride * 2 + 2 * 4 + 3]         # the paper's corner
    assert (r, g, b) == tuple(round(c * 255) for c in gb.PAPER)
    red = [i for i in page.items if i.kind == "rect" and i.colour == gb.RED][0]
    off = stride * int(red.y + 3) + int(red.x + 3) * 4
    b, g, r = data[off:off + 3]
    assert (r, g, b) == tuple(round(c * 255) for c in gb.RED)


def test_magazine_tab_opens_its_details_on_a_click():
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
    ch = Channel(name="Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h", sid=1)
    app.db.channels.append(ch)
    now = time.time()
    ev = Event(int(now) + 600, 5400, "Das Haus am Kliff", genre="Movie/Drama",
               categories=["Spielfilm"], credits=[["director", "Peter Lowell", ""]],
               star_rating="7.2/10", repeat=True, country="GB", year=1993)
    app.epg.add_many(ch.epg_key, [ev], "eit")
    win = EPGWindow(app, None)
    try:
        mag = win.magazine
        win.nb.set_current_page(win.magazine_page)
        assert not win.lower.get_visible() and win.close_details.get_visible()
        mag._on_resize(None, 1200, 800)
        hit = next(h for h in mag._page.hits if h.event.title == "Das Haus am Kliff"
                   and mag._page.hit(h.x + 2, h.y + 2) is h)
        mag._on_click(None, 1, hit.x + 2, hit.y + 2)
        assert win.lower.get_visible()
        assert win.selected_event[1].title == "Das Haus am Kliff"
        assert "Director: Peter Lowell" in win.desc_lbl.get_text()
        win._hide_magazine_details()
        assert not win.lower.get_visible() and mag.selected is None
        win.nb.set_current_page(0)
        assert win.lower.get_visible() and not win.close_details.get_visible()
    finally:
        win.destroy()


def test_genre_plaques_fit_the_time_column_in_every_language():
    """A plaque under a programme's time stays inside the time column (40
    pixels in a narrow column): translations are short, a word a little too
    long is set smaller, never cut."""
    from gi.repository import Pango
    from lindvb import i18n
    gb.register_fonts()
    tx = gb._Text(gb.text_context(), 1)
    width = gb._time_w(150, 1)
    try:
        for po in sorted(i18n.PO_DIR.glob("*.po")):
            i18n.setup(po.stem)
            for name, _rx in gb.PLAQUES:
                kind, w, _h, lay = gb._plaque_block(tx, i18n._(name), 11, max_w=width)
                assert w <= width, (po.stem, name, w)
                assert not lay.is_ellipsized(), (po.stem, name, i18n._(name))
        # a word far too long is cut rather than sticking out
        kind, w, _h, lay = gb._plaque_block(tx, "DIVERTISSEMENT", 11, max_w=width)
        assert w <= width and lay.get_ellipsize() == Pango.EllipsizeMode.END
    finally:
        i18n.setup("en")
