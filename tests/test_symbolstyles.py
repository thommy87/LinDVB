"""Programme symbols in the viewer's country's style and age ratings in the
broadcaster's country's way (lindvb.symbolstyles)."""

import struct
from types import SimpleNamespace as NS

from lindvb import atsc
from lindvb import progfeatures as pf
from lindvb import symbolstyles as ss
from lindvb.epg import Event
from lindvb.epgmerge import DETAIL_FIELDS
from lindvb.epgsources import parse_eit_raw
from tests.test_atsc import mstring, section, tvct
from tests.test_epgsources import START, _eit, _short


def test_style_follows_settings_then_locale_then_reception():
    gb = {"LANG": "en_GB.UTF-8"}
    # the preferences win
    assert ss.resolve("jpn", gb) == "jpn"
    assert ss.resolve("lindvb", gb) == "lindvb"
    # then the region, not the language: en_GB and en_US differ, pt_BR and pt_PT too
    assert ss.resolve("auto", gb) == "gbr"
    assert ss.resolve("auto", {"LANG": "en_US.UTF-8"}) == "usa"
    assert ss.resolve("auto", {"LANG": "en_IE.UTF-8"}) == "gbr"
    assert ss.resolve("auto", {"LANG": "pt_BR.UTF-8"}) == "bra"
    assert ss.resolve("auto", {"LANG": "pt_PT.UTF-8"}) == "lindvb"
    assert ss.resolve("auto", {"LC_ALL": "ja_JP.UTF-8", "LANG": "de_DE.UTF-8"}) == "jpn"
    assert ss.resolve("auto", {"LANG": "de_DE.UTF-8"}) == "lindvb"
    # a region wins over the reception
    assert ss.resolve("auto", {"LANG": "de_DE.UTF-8"}, {"atsc"}) == "lindvb"
    # no region: the reception tells
    assert ss.resolve("auto", {"LANG": "C.UTF-8"}, {"atsc"}) == "usa"
    assert ss.resolve("auto", {}, {"isdb-t", "dvb-t2"}) == "bra"
    assert ss.resolve("auto", {"LANG": "en"}, {"dvb-s2"}) == "lindvb"
    assert ss.resolve("nonsense", {}) == "lindvb"
    # app_style reads the setting and the channel list
    assert ss.app_style({"symbol_style": "fra"}, []) == "fra"


def test_locale_region():
    assert ss.locale_region({"LANG": "de_AT.UTF-8"}) == "AT"
    assert ss.locale_region({"LANG": "sr_RS@latin"}) == "RS"
    assert ss.locale_region({"LC_ALL": "C", "LANG": "fr_FR.UTF-8"}) == "FR"
    assert ss.locale_region({"LANGUAGE": "es_ES:en"}) == "ES"
    assert ss.locale_region({"LANG": "C.UTF-8"}) == ""
    assert ss.locale_region({}) == ""


def test_country_marks():
    """Where a country has a mark of its own, it replaces LinDVB's symbol;
    elsewhere (black and white, mono, clear speech) the symbol stays."""
    assert [ss.badge("gbr", f) for f in (pf.SUBTITLES, pf.SIGN, pf.DESCRIPTION)] == \
        ["S", "SL", "AD"]
    assert ss.badge("esp", pf.ORIGINAL) == "Dual"
    assert ss.badge("fra", pf.ORIGINAL) == "VM"
    assert ss.badge("ita", pf.SUBTITLES) == "777"
    assert ss.badge("bra", pf.SIGN) == "LSB"
    assert (ss.badge("usa", pf.SUBTITLES), ss.badge("usa", pf.ORIGINAL)) == ("CC", "SAP")
    assert [ss.badge("jpn", f) for f in (pf.SUBTITLES, pf.SIGN, pf.DESCRIPTION, pf.ORIGINAL,
                                         pf.STEREO, pf.SURROUND, pf.HD)] == \
        ["字", "手", "解", "二", "S", "SS", "HV"]
    for style in ss.STYLES:
        for f in (pf.BW, pf.MONO, pf.CLEAR_SPEECH, pf.NARROW):
            assert ss.badge(style, f) is None
    assert ss.badge("lindvb", pf.SUBTITLES) is None
    assert ss.badge("auto", pf.SUBTITLES) is None
    # every style has a name for the preferences
    assert set(ss.STYLE_NAMES) == set(ss.STYLES)


def test_one_cc_for_subtitles_and_captions():
    """USA and Brazil write subtitles as CC: one CC, not two, when the
    video also carries closed captions; other styles keep both signs."""
    for style in ("usa", "bra"):
        assert ss.subtitle_signs(style, True, True) == ["subtitles"]
        assert ss.subtitle_signs(style, False, True) == ["subtitles"]
        assert ss.subtitle_signs(style, True, False) == ["subtitles"]
        assert ss.subtitle_signs(style, False, False) == []
    for style in ("lindvb", "gbr", "jpn"):
        assert ss.subtitle_signs(style, True, True) == ["subtitles", "captions"]
        assert ss.subtitle_signs(style, False, True) == ["captions"]


def test_age_ratings_in_each_countrys_way():
    assert ss.rating_badge("DEU", 12) == ("FSK 12", "")
    assert [ss.rating_badge("FRA", a)[0] for a in (6, 10, 12, 16, 18)] == ["", "-10", "-12", "-16", "-18"]
    assert [ss.rating_badge("ESP", a)[0] for a in (4, 7, 13, 16, 18)] == ["TP", "+7", "+12", "+16", "+18"]
    assert [ss.rating_badge("ITA", a)[0] for a in (4, 6, 14, 18)] == ["T", "6+", "VM14", "VM18"]
    assert [ss.rating_badge("GBR", a)[0] for a in (4, 8, 12, 15, 18)] == ["U", "PG", "12", "15", "18"]
    assert [ss.rating_badge("IRL", a)[0] for a in (4, 12, 16)] == ["GA", "PS", "MA"]
    assert [ss.rating_badge("BRA", a) for a in (4, 10, 18)] == \
        [("L", "#0b9444"), ("10", "#1f7ec2"), ("18", "#1d1815")]
    assert [ss.rating_badge("USA", a)[0] for a in (4, 7, 10, 14, 17)] == \
        ["TV-G", "TV-Y7", "TV-PG", "TV-14", "TV-MA"]
    assert [ss.rating_badge("JPN", a)[0] for a in (4, 12, 15, 18)] == ["", "PG12", "R15+", "R18+"]
    assert ss.rating_badge("NLD", 12) == ("12+", "")
    assert ss.rating_badge("DEU", 0) == ("", "")
    # the broadcast's own name wins
    assert ss.rating_badge("USA", 14, "TV-14-LV") == ("TV-14-LV", "")


def test_rating_of_an_event():
    """The broadcaster's rating, the viewer's country first; else the
    minimum age of a DVB-I guide in the channel's country."""
    ev = NS(ratings=[["FRA", 12, ""], ["DEU", 16, ""]], min_age=0)
    assert ss.event_rating(ev, "DEU") == ("FSK 16", "")
    assert ss.event_rating(ev, "GBR") == ("-12", "")
    assert ss.event_rating(NS(ratings=[], min_age=12), "ESP") == ("+12", "")
    assert ss.event_rating(NS(ratings=[], min_age=12), "") == ("FSK 12", "")
    assert ss.event_rating(NS(ratings=[], min_age=0), "DEU") == ("", "")
    assert ss.event_rating(NS(), "DEU") == ("", "")


def test_dvb_parental_rating_in_the_eit():
    rating = bytes([0x55, 8]) + b"FRA" + bytes([9]) + b"DEU" + bytes([0x00])
    sec = _eit(28106, 1101, [(7, START, 5400, [_short("fra", "Film", ""), rating])])
    ev, = parse_eit_raw(sec)[1]
    # 9 = 12 years; 0 (undefined) says nothing
    assert ev.ratings == [["FRA", 12, ""]]
    assert ss.dvb_parental_rating(b"GBR\x10") == []             # broadcaster code
    # the ratings are kept with the guide and borrowed between sources
    assert Event(**{**ev.__dict__}).ratings == [["FRA", 12, ""]]
    assert "ratings" in DETAIL_FIELDS


def _advisory(dims, text=""):
    """A content_advisory_descriptor for rating region 1 (USA)."""
    body = bytes([0xC0 | 1, 1, len(dims)])
    for d, v in dims:
        body += bytes([d, 0xF0 | v])
    desc = mstring(text) if text else b""
    body += bytes([len(desc)]) + desc
    return bytes([0x87, len(body)]) + body


def _eit_with(source_id, event_id, gps, title, descriptors):
    t = mstring(title)
    body = bytes([0, 1]) + struct.pack(">HI", 0xC000 | event_id, gps)
    body += ((0x3 << 22) | (1 << 20) | 1800).to_bytes(3, "big")
    body += bytes([len(t)]) + t + struct.pack(">H", 0xF000 | len(descriptors)) + descriptors
    return section(0xCB, source_id, body)


def test_atsc_content_advisory():
    # TV-14 with language and violence; TV-Y7 with fantasy violence
    assert ss.atsc_content_advisory(_advisory([(0, 4), (2, 1), (4, 1)])[2:]) == \
        [("USA", 14, "TV-14-LV")]
    assert ss.atsc_content_advisory(_advisory([(5, 2), (6, 1)])[2:]) == [("USA", 7, "TV-Y7-FV")]
    assert ss.atsc_content_advisory(_advisory([(0, 5)], "TV-MA")[2:]) == [("USA", 17, "TV-MA")]
    # in the PSIP guide
    guide = atsc.AtscGuide("eng")
    guide.feed_bytes(tvct(0x0815, [("KABC", 7, 1, 3, 3)]))
    (_key, (ev,)), = guide.feed_bytes(_eit_with(3, 42, 1_500_000_000, "Movie",
                                                _advisory([(0, 3)])))
    assert ev.ratings == [["USA", 10, "TV-PG"]]
    # a broken descriptor costs nothing
    (_key, (ev,)), = guide.feed_bytes(_eit_with(3, 43, 1_500_001_800, "News",
                                                bytes([0x87, 2, 0xC1, 1])))
    assert ev.ratings == []
