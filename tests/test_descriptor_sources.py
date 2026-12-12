# SPDX-License-Identifier: GPL-2.0-or-later
"""The source readers of lindvb.descriptors that the programme magazine
brought: closed captions, sound, rating, live, premiere and repeat from the
ATSC EIT, the DVB-I schedule flags, XMLTV ratings and last-chance, and the
ARIB marks of Japanese titles."""

import struct
import types

from lindvb import atsc
from lindvb import contentguide as cg
from lindvb.descriptors import atsc as da
from lindvb.descriptors import features as pf
from lindvb.descriptors import ratings as rt
from lindvb.epg import Event, read_xmltv, write_xmltv


def _desc(tag, body):
    return bytes([tag, len(body)]) + bytes(body)


def test_atsc_event_descriptors():
    text = b"\x01eng\x01\x00\x00\x05TV-PG"          # a multiple string "TV-PG"
    advisory_text = [1, 1, 1, 0, 3, len(text)] + list(text)
    descriptors = (_desc(da.CAPTION_SERVICE, [0xC1, 0x65, 0x6E, 0x67, 0x00, 0x00, 0x00]) +
                   _desc(da.AC3_AUDIO, [0x08, 0x40, (5 << 5) | (2 << 1)]) +
                   _desc(da.CONTENT_ADVISORY, advisory_text) +
                   _desc(da.GENRE, [0xE3, 0x22, 0x6E, 0x3C]))
    e = da.event_details(Event(0, 60, "x"), descriptors)
    assert pf.SUBTITLES in e.features and pf.STEREO in e.features
    assert e.ratings == [["USA", 10, "TV-PG"]]
    assert e.repeat and not e.premiere and not e.live
    assert e.genre == "Movie" and e.categories == ["Movie", "Drama"]
    # without a text the label comes from the US region's values
    values = [1, 1, 2, 0, 4, 7, 3, 0]                 # TV-14 and PG
    e = da.event_details(Event(0, 60, "x"), _desc(da.CONTENT_ADVISORY, values) +
                           _desc(da.GENRE, [0xE2, 0x59, 0x66]) +
                           _desc(da.AC3_AUDIO, [0x08, 0x40, 7 << 1]))
    assert (e.ratings, e.min_age) == ([["USA", 14, "TV-14"]], 14)
    assert e.live and e.premiere and not e.categories
    assert pf.SURROUND in e.features
    # broken descriptors cost nothing
    da.event_details(Event(0, 60, "x"), _desc(da.CONTENT_ADVISORY, [5, 1]) + b"\x86")


def test_atsc_eit_reads_the_descriptors():
    g = atsc.AtscGuide()
    g.sources[3] = (1, 2)
    title = b"\x01eng\x01\x00\x00\x04News"
    desc = _desc(da.CAPTION_SERVICE, [0xC1, 0x65, 0x6E, 0x67, 0, 0, 0])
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


def test_xmltv_us_ratings_and_last_chance():
    _ch, items = read_xmltv(XMLTV)
    ev = items[0][1]
    assert ev.ratings == [["USA", 8, "PG"], ["USA", 10, "TV-PG"]]
    assert (ev.min_age, ev.premiere, ev.final) == (10, True, True)
    assert rt.event_rating(ev, "USA") == ("PG", "")
    ch = types.SimpleNamespace(epg_key="k", name="A", number=1, xmltv_id="a")
    store = types.SimpleNamespace(for_key=lambda key, since=None: [ev])
    data = write_xmltv(store, [ch], since=0)
    assert b'<rating system="VCHIP">' in data and b'<rating system="MPAA">' in data
    _ch, back = read_xmltv(data)
    assert (back[0][1].ratings, back[0][1].final) == (ev.ratings, True)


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
