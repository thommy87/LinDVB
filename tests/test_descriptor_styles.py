"""Programme symbols in the viewer's country's style and age ratings in the
broadcaster's country's way (lindvb.descriptors.styles)."""

from types import SimpleNamespace as NS

from lindvb.descriptors import arib, dvb
from lindvb.descriptors import features as pf
from lindvb.descriptors import ratings as rt
from lindvb.descriptors import styles as ss
from lindvb.descriptors import xmltv as dx
from lindvb.epg import Event
from lindvb.epgmerge import DETAIL_FIELDS
from lindvb.epgsources import parse_eit_raw
from tests.test_epgsources import START, _eit, _short



def _badge(style, feature):
    m = ss.mark(style, feature)
    return m.text if m is not None else None

def test_style_follows_settings_locale_country_then_reception():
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
    # a region with a style wins over the reception; one without goes on
    assert ss.resolve("auto", {"LANG": "en_GB.UTF-8"}, {"atsc"}) == "gbr"
    assert ss.resolve("auto", {"LANG": "de_DE.UTF-8"}, {"atsc"}) == "usa"
    # the receiving country set in LinDVB comes before the reception: an
    # Arabic desktop in Japan gets Japan's marks, ISDB-T in Brazil Brazil's
    sa = {"LANG": "ar_SA.UTF-8"}
    assert ss.resolve("auto", sa, ["isdb-t"], "JPN") == "jpn"
    assert ss.resolve("auto", sa, ["isdb-t"], "BRA") == "bra"
    assert ss.resolve("auto", sa, ["isdb-t"]) == "bra"
    assert ss.resolve("auto", sa, [], "DEU") == "lindvb"
    assert ss.resolve("auto", {"LANG": "ja_JP.UTF-8"}, [], "BRA") == "jpn"     # region first
    # the HbbTV country counts once it was chosen (else it repeats the
    # desktop's); else the DVB-I list's country
    assert ss.receiving_country({"hbbtv_country": "JPN", "hbbtv_country_set": True}) == "JPN"
    assert ss.receiving_country({"hbbtv_country": "JPN"}) == ""
    assert ss.receiving_country({"dvbi_country": "ita"}) == "ITA"
    assert ss.receiving_country({"dvbi_country": "ZZZ"}) == ""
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
    assert [_badge("gbr", f) for f in (pf.SUBTITLES, pf.SIGN, pf.DESCRIPTION)] == \
        ["S", "SL", "AD"]
    assert _badge("esp", pf.ORIGINAL) == "Dual"
    assert _badge("fra", pf.ORIGINAL) == "VM"
    assert _badge("ita", pf.SUBTITLES) == "777"
    assert _badge("bra", pf.SIGN) == "LSB"
    assert (_badge("usa", pf.SUBTITLES), _badge("usa", pf.ORIGINAL)) == ("CC", "SAP")
    assert [_badge("jpn", f) for f in (pf.SUBTITLES, pf.SIGN, pf.DESCRIPTION, pf.ORIGINAL,
                                         pf.STEREO, pf.SURROUND, pf.HD)] == \
        ["字", "手", "解", "二", "S", "SS", "HV"]
    for style in ss.codes():
        for f in (pf.MONO, pf.CLEAR_SPEECH, pf.NARROW):
            assert _badge(style, f) is None
    # black and white: only US listings write it, as "(B&W)"
    assert [st for st in ss.codes() if _badge(st, pf.BW)] == ["usa"]
    assert _badge("lindvb", pf.SUBTITLES) is None
    assert _badge("auto", pf.SUBTITLES) is None
    # every style has a name for the preferences
    assert all(ss.name(c) for c in ss.codes())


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
    assert rt.rating_badge("DEU", 12) == ("FSK 12", "")
    assert [rt.rating_badge("FRA", a)[0] for a in (6, 10, 12, 16, 18)] == ["", "-10", "-12", "-16", "-18"]
    assert [rt.rating_badge("ESP", a)[0] for a in (4, 7, 13, 16, 18)] == ["TP", "+7", "+12", "+16", "+18"]
    assert [rt.rating_badge("ITA", a)[0] for a in (4, 6, 14, 18)] == ["T", "6+", "VM14", "VM18"]
    assert [rt.rating_badge("GBR", a)[0] for a in (4, 8, 12, 15, 18)] == ["U", "PG", "12", "15", "18"]
    assert [rt.rating_badge("IRL", a)[0] for a in (4, 12, 16)] == ["GA", "PS", "MA"]
    assert [rt.rating_badge("BRA", a) for a in (4, 10, 18)] == \
        [("L", "#0b9444"), ("10", "#1f7ec2"), ("18", "#1d1815")]
    assert [rt.rating_badge("USA", a)[0] for a in (4, 7, 10, 14, 17)] == \
        ["TV-G", "TV-Y7", "TV-PG", "TV-14", "TV-MA"]
    assert [rt.rating_badge("JPN", a)[0] for a in (4, 12, 15, 18)] == ["", "PG12", "R15+", "R18+"]
    assert rt.rating_badge("NLD", 12) == ("12+", "")
    assert rt.rating_badge("DEU", 0) == ("", "")
    # the broadcast's own name wins
    assert rt.rating_badge("USA", 14, "TV-14-LV") == ("TV-14-LV", "")


def test_rating_of_an_event():
    """The broadcaster's rating, the viewer's country first; else the
    minimum age of a DVB-I guide in the channel's country."""
    ev = NS(ratings=[["FRA", 12, ""], ["DEU", 16, ""]], min_age=0)
    assert rt.event_rating(ev, "DEU") == ("FSK 16", "")
    assert rt.event_rating(ev, "GBR") == ("-12", "")
    assert rt.event_rating(NS(ratings=[], min_age=12), "ESP") == ("+12", "")
    assert rt.event_rating(NS(ratings=[], min_age=12), "") == ("FSK 12", "")
    assert rt.event_rating(NS(ratings=[], min_age=0), "DEU") == ("", "")
    assert rt.event_rating(NS(), "DEU") == ("", "")
    # ATSC: the content advisory's own name
    assert rt.event_rating(NS(ratings=[["USA", 14, "TV-14-LV"]], min_age=14), "DEU") == \
        ("TV-14-LV", "")


def test_dvb_parental_rating_in_the_eit():
    rating = bytes([0x55, 8]) + b"FRA" + bytes([9]) + b"DEU" + bytes([0x00])
    sec = _eit(28106, 1101, [(7, START, 5400, [_short("fra", "Film", ""), rating])])
    ev, = parse_eit_raw(sec)[1]
    # 9 = 12 years; 0 (undefined) says nothing
    assert ev.ratings == [["FRA", 12, ""]]
    assert dvb.parental_rating(b"GBR\x10") == []             # broadcaster code
    # the ratings are kept with the guide and borrowed between sources
    assert Event(**{**ev.__dict__}).ratings == [["FRA", 12, ""]]
    assert "ratings" in DETAIL_FIELDS


def _arib_audio(ctype, multilingual=False, lang="jpn"):
    """An ARIB audio component descriptor (0xC4), AAC."""
    body = bytes([0xF0 | 0x2, ctype, 0x10, 0x0F, 0xFF,
                  (0x80 if multilingual else 0) | 0x40 | 0x2F]) + lang.encode()
    if multilingual:
        body += b"eng"
    return bytes([0xC4, len(body)]) + body


def test_isdb_descriptors():
    """ARIB STD-B10: video types, audio components and captions."""
    assert arib.eit_features(0x50, bytes([0x01, 0xB3, 0, 0x6A, 0x70, 0x6E])) == {pf.HD}   # 1080i 16:9
    assert arib.eit_features(0x50, bytes([0x05, 0x01, 0])) == {pf.NARROW}                 # 480i 4:3
    assert arib.eit_features(0x50, bytes([0x05, 0xC3, 0])) == {pf.HD}                     # 720p
    assert arib.eit_features(0x50, bytes([0x01, 0x03, 0])) == set()                       # 480i 16:9
    a = lambda ct, ml=False: arib.eit_features(0xC4, _arib_audio(ct, ml)[2:])            # noqa: E731
    assert a(0x01) == {pf.MONO}
    assert a(0x02, True) == {pf.ORIGINAL}              # dual mono, bilingual (二)
    assert a(0x03) == {pf.STEREO}
    assert a(0x09) == {pf.SURROUND}                    # 3/2+LFE
    assert a(0x0C) == {pf.SURROUND_71}
    assert a(0x23) == {pf.STEREO, pf.DESCRIPTION}      # for the visually impaired (解)
    assert a(0x43) == {pf.STEREO, pf.CLEAR_SPEECH}     # for the hearing impaired
    assert arib.eit_features(0xC7, bytes([0x00, 0x08, 0x01])) == {pf.SUBTITLES}  # captions (字)
    assert arib.eit_features(0xC7, bytes([0x00, 0x0C, 0x01])) == set()          # data broadcast


def test_isdb_eit():
    """The ARIB descriptors count only in an ISDB EIT; in DVB 0xC4 and 0xC7
    are private and 0x50 has DVB's types."""
    descs = [_short("jpn", "News", ""), bytes([0x50, 3, 0x01, 0xB3, 0]), _arib_audio(0x02, True),
             bytes([0xC7, 3, 0x00, 0x08, 0x01])]
    sec = _eit(1024, 32736, [(1, START, 1800, descs)])
    ev, = parse_eit_raw(sec, descriptors="arib")[1]
    assert set(ev.features) == {pf.HD, pf.ORIGINAL, pf.SUBTITLES}
    ev, = parse_eit_raw(sec)[1]
    assert set(ev.features) & {pf.ORIGINAL, pf.SUBTITLES} == set()


def test_uk_and_ireland_text_badges():
    """Neutral text badges whatever source gave the rating: the country's
    own names stay, ages are told in the country's way."""
    assert rt.rating_badge("GBR", 0, "15") == ("15", "")
    assert rt.rating_badge("GBR", 0, "pg") == ("PG", "")
    assert rt.rating_badge("GBR", 0, "12A") == ("12A", "")
    assert rt.rating_badge("GBR", 0, "16+") == ("15", "")          # unknown scale: by age
    assert rt.rating_badge("IRL", 0, "PS") == ("PS", "")            # RTÉ
    assert rt.rating_badge("IRL", 0, "15A") == ("15A", "")          # IFCO
    assert rt.rating_badge("IRL", 0, "16") == ("16", "")
    assert rt.rating_badge("IRL", 0, "18+") == ("MA", "")
    assert rt.rating_badge("IRL", 12) == ("PS", "")                 # DVB age
    assert [rt.label_age(t) for t in ("U", "PG", "12A", "15A", "R18", "12+", "?")] == \
        [0, 8, 12, 15, 18, 12, 0]
    # US ratings, also with their content letters (ATSC content advisory)
    assert [rt.label_age(t) for t in ("TV-Y7", "TV-PG", "TV-14-LV", "TV-MA-LSV", "PG-13", "R",
                                      "NC-17", "X")] == [7, 10, 14, 17, 13, 17, 17, 18]


def test_xmltv_ratings():
    import xml.etree.ElementTree as ET
    p = ET.fromstring('<programme><rating system="BBFC"><value>15</value></rating>'
                      '<rating><value>PG</value></rating>'
                      '<rating system="VCHIP"><value>TV-14</value></rating>'
                      '<rating system="IFCO"><value>12A</value></rating></programme>')
    assert dx.ratings(p) == [["GBR", 15, "15"], ["", 8, "PG"], ["USA", 14, "TV-14"],
                             ["IRL", 12, "12A"]]
    # without a system: the channel's country tells how it is shown
    ev = NS(ratings=[["", 8, "PG"]], min_age=0)
    assert rt.event_rating(ev, "GBR") == ("PG", "")
    assert rt.event_rating(NS(ratings=[["", 12, "12"]]), "IRL") == ("PS", "")
    assert rt.event_rating(NS(ratings=[["", 12, "12"]]), "DEU") == ("12", "")    # as given
    # read with the guide
    from lindvb.epg import read_xmltv
    data = (b'<tv><programme start="20300101201500 +0000" stop="20300101220000 +0000" '
            b'channel="bbc1"><title>Film</title><rating system="BBFC"><value>18</value>'
            b'</rating></programme></tv>')
    (_cid, ev), = read_xmltv(data)[1]
    assert ev.ratings == [["GBR", 18, "18"]]
