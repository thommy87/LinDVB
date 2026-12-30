"""Matching M3U channels to XMLTV guide channels."""

from lindvb.channels import ChannelDB, parse_m3u, write_m3u
from lindvb.xmltvmatch import Matcher, auto_match, normalize

GUIDE = {
    "DasErste.de": ["Das Erste"],
    "ZDF.de": ["ZDF"],
    "ProSieben.de": ["ProSieben"],
    "RTL.de": ["RTL Television", "RTL"],
    "Sat1.de": ["SAT.1"],
    "kabel1.de": ["Kabel Eins"],
    "E4.uk": ["E4"],
    "E4+1.uk": ["E4 +1"],
    "Arte.fr": ["ARTE"],
}

M3U = """#EXTM3U
#EXTINF:-1 tvg-id="zdf.de" group-title="DE",ZDF HD
http://x/zdf
#EXTINF:-1 group-title="DE",DE: Das Erste HD (1080p)
http://x/ard
#EXTINF:-1 tvg-name="Pro Sieben FHD",Pro7
http://x/pro7
#EXTINF:-1,|DE| SAT 1 HEVC
http://x/sat1
#EXTINF:-1,RTL
http://x/rtl
#EXTINF:-1,Kabel 1 HD
http://x/k1
#EXTINF:-1,E4 +1 HD
http://x/e41
#EXTINF:-1,Arté
http://x/arte
#EXTINF:-1,Totally Unknown Channel
http://x/unknown
"""


def test_normalize():
    assert normalize("DE: Das Erste HD (1080p)") == normalize("Das Erste") == "daserste"
    assert normalize("|DE| SAT 1 HEVC") == normalize("SAT.1") == "sat1"
    assert normalize("E4 +1") != normalize("E4")
    assert normalize("Arté") == "arte"


def test_matcher_methods():
    m = Matcher(GUIDE)
    assert m.match("ZDF HD", tvg_id="zdf.de") == ("ZDF.de", "tvg-id", 1.0)
    assert m.match("DE: Das Erste HD (1080p)")[:2] == ("DasErste.de", "name")
    assert m.match("RTL")[0] == "RTL.de"
    assert m.match("Pro7", tvg_name="Pro Sieben FHD")[0] == "ProSieben.de"
    assert m.match("E4 +1 HD")[0] == "E4+1.uk"
    assert m.match("E4 HD")[0] == "E4.uk"
    assert m.match("Totally Unknown Channel")[0] is None


def test_auto_match_keeps_manual_choices():
    chans = parse_m3u(M3U)
    assert chans[0].tvg_id == "zdf.de" and chans[2].tvg_name == "Pro Sieben FHD"
    chans[5].xmltv_id, chans[5].xmltv_manual = "kabel1.de", True
    chans[3].xmltv_manual = True                    # "no guide" chosen by hand
    matched, unmatched = auto_match(chans, GUIDE)
    ids = {c.name: c.xmltv_id for c in chans}
    assert ids["ZDF HD"] == "ZDF.de" and ids["DE: Das Erste HD (1080p)"] == "DasErste.de"
    assert ids["Pro7"] == "ProSieben.de" and ids["Arté"] == "Arte.fr"
    assert ids["Kabel 1 HD"] == "kabel1.de" and ids["|DE| SAT 1 HEVC"] == ""
    assert ids["Totally Unknown Channel"] == ""
    assert chans[0].epg_key == "xmltv:ZDF.de"
    assert chans[-1].epg_key == "iptv:totally unknown channel"
    assert (matched, unmatched) == (6, 1)      # the two manual ones are skipped


def test_reimport_keeps_match_and_export_writes_tvg_id(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelDB, "path", tmp_path / "channels.json")
    db = ChannelDB()
    db.merge(parse_m3u(M3U))
    auto_match(db.channels, GUIDE)
    db.merge(parse_m3u(M3U))                        # import the playlist again
    assert db.channels[1].xmltv_id == "DasErste.de"
    out = write_m3u(db.channels)
    assert 'tvg-id="DasErste.de"' in out and 'tvg-name="Pro Sieben FHD"' in out


# -- stricter fuzzy matching, country codes, number words, the list's own guide ----

REGIONAL = {
    "SRFernsehen.de": ["SR Fernsehen"],
    "BRFernsehenSued.de": ["DE: BR Fernsehen Süd"],
    "ZDF.de": ["DE ZDF"],
    "kabel2.de": ["Kabel 2"],
    "ServusTV.at": ["AT: ServusTV"],
    "ServusTV.de": ["DE: ServusTV"],
    "AlJazeera.qa": ["Al Jazeera"],
    "SAUDIAONE": ["SAUDIAONE"],
}


def test_one_different_short_word_is_another_channel():
    m = Matcher(REGIONAL)
    assert m.match("BR Fernsehen")[0] is None              # not SR Fernsehen
    assert m.match("BR Fernsehen Nord")[0] is None         # not ... Süd
    assert m.match("Kabel 1")[0] is None                   # not Kabel 2
    assert m.match("SR Fernsehen HD")[:2] == ("SRFernsehen.de", "name")
    # a typo in a long word is still found
    assert m.match("SR Fernsehn")[:2] == ("SRFernsehen.de", "fuzzy")
    assert m.match("BR Fernsehen Sud")[0] == "BRFernsehenSued.de"


def test_country_codes_without_separator():
    m = Matcher(REGIONAL)
    assert m.match("ZDF")[0] == "ZDF.de"
    assert m.match("ZDF DE")[0] == "ZDF.de"
    assert m.match("Al Jazeera HD")[0] == "AlJazeera.qa"      # "AL" is not Albania here
    # the same name in two countries: the one the playlist names
    assert m.match("DE: ServusTV")[0] == "ServusTV.de"
    assert m.match("AT ServusTV")[0] == "ServusTV.at"
    assert normalize("DE ZDF") == "dezdf"                       # names stay as they were


def test_number_words():
    m = Matcher({"kabeleins.de": ["Kabel Eins"], "one.de": ["ONE"]})
    assert m.match("Kabel 1 HD")[0] == "kabeleins.de"
    assert m.match("1")[0] is None                              # "ONE" alone stays a name


def test_own_guide_first_and_looser():
    own = {"Saudi IPTV": {"SAUDIAONE"}}
    m = Matcher(REGIONAL, own)
    assert m.match("Saudia 1", root="Saudi IPTV")[:2] == ("SAUDIAONE", "own guide")
    assert m.match("Saudia 1")[0] is None                      # not for other lists
    # the own guide wins over the same name elsewhere
    m = Matcher({"a.de": ["Sport"], "b": ["SPORT"]}, {"L": {"b"}})
    assert m.match("Sport", root="L")[0] == "b"
    assert m.match("Sport")[0] == "a.de"
    # letters compared as a whole within the own guide only
    m = Matcher({"x": ["Rotana Cinemaa"]}, {"L": {"x"}})
    assert m.match("Rotana Cinema KSA", root="L")[0] == "x"


def test_matching_in_its_own_process(tmp_path, monkeypatch):
    """match_apart() gives what match_all() gives, and falls back to it."""
    from lindvb import epgreader, xmltvmatch
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(xmltvmatch, "NOMATCH_CACHE", tmp_path / "none.json")
    infos = [("a", "Das Erste HD", "", "", "", ""), ("b", "Nowhere TV", "", "", "", "")]
    guide = {"DasErste.de": ["Das Erste"], "zdf.de": ["ZDF"]}
    want = xmltvmatch.match_all(infos, guide)
    assert want[0]["a"] == "DasErste.de" and want[1:] == (1, 1)
    calls = []
    monkeypatch.setattr(xmltvmatch, "match_all", lambda *a, **k: calls.append(1) or want)
    assert xmltvmatch.match_apart(infos, guide) == want and not calls
    monkeypatch.setattr(epgreader, "command", lambda _m: (["/bin/false"], {"PYTHONPATH": "/"}))
    assert xmltvmatch.match_apart(infos, guide) == want and calls
