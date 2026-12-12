"""Internet guides (XMLTV sources): the list, migration, channels per source (no GTK)."""
import gzip

from lindvb import xmltvsources
from lindvb.epg import EPGStore, Event, read_xmltv

GUIDE = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="cnn.us"><display-name>CNN</display-name></channel>
  <programme start="20300101120000 +0000" stop="20300101130000 +0000" channel="cnn.us">
    <title>News</title>
  </programme>
</tv>
"""


def test_names():
    assert xmltvsources.default_name("url", "https://free-epg.de/api/epg/us.xml.gz") == \
        "us (free-epg.de)"
    assert xmltvsources.default_name("url", "http://iptv.example/epg.xml") == "iptv.example"
    assert xmltvsources.default_name("file", "/home/me/German IPTV.xml") == "German IPTV"
    assert xmltvsources.normalize_url(" free-epg.de/x.xml ") == "https://free-epg.de/x.xml"


def test_add_touch_rename_forget():
    srcs, e = xmltvsources.add([], "url", "https://a/us.xml.gz")
    assert e["name"] == "us (a)" and e["date"] == 0
    same, e2 = xmltvsources.add(srcs, "url", "https://a/us.xml.gz")
    assert same == srcs and e2 is e
    srcs, e3 = xmltvsources.add(srcs, "url", "https://a/us.xml.gz?x=1")
    assert e3["name"] == "us (a) 2"
    srcs = xmltvsources.touch(srcs, "https://a/us.xml.gz", 3, 40, now=5)
    assert srcs[0]["programmes"] == 40 and srcs[0]["date"] == 5
    srcs = xmltvsources.touch(srcs, "https://a/us.xml.gz", 0, 0, error="timeout")
    assert srcs[0]["programmes"] == 40 and srcs[0]["error"] == "timeout"
    srcs, used = xmltvsources.rename(srcs, "https://a/us.xml.gz", "US")
    assert used == "US" and srcs[0]["name"] == "US"
    assert [s["location"] for s in xmltvsources.forget(srcs, "https://a/us.xml.gz")] == \
        ["https://a/us.xml.gz?x=1"]


def test_migrate_the_old_single_address():
    saved = {"xmltv_url": "https://free-epg.de/api/epg/de.xml.gz"}
    xmltvsources.migrate(saved)
    assert "xmltv_url" not in saved
    assert [s["location"] for s in saved["xmltv_sources"]] == \
        ["https://free-epg.de/api/epg/de.xml.gz"]
    empty = {"xmltv_url": ""}
    xmltvsources.migrate(empty)
    assert empty == {}


def test_fetch_file_and_channels_per_source(tmp_path):
    f = tmp_path / "us.xml.gz"
    f.write_bytes(gzip.compress(GUIDE))
    chans, items = read_xmltv(xmltvsources.fetch({"kind": "file", "location": str(f)}))
    assert chans == {"cnn.us": ["CNN"]} and len(items) == 1

    cache = tmp_path / "cache.json"
    by = {"a": {"cnn.us": ["CNN"], "bbc.uk": ["BBC One"]}, "b": {"cnn.us": ["CNN US"]}}
    xmltvsources.save_channels(by, cache)
    assert xmltvsources.load_channels(cache) == by
    srcs = [{"location": "a"}, {"location": "b"}]
    assert xmltvsources.all_channels(by, srcs) == {"cnn.us": ["CNN", "CNN US"],
                                                   "bbc.uk": ["BBC One"]}
    assert xmltvsources.orphaned(by, srcs, "a") == ["bbc.uk"]
    assert xmltvsources.orphaned(by, srcs, "b") == []


def test_store_drops_a_source():
    store = EPGStore(persist=False)
    store.add("xmltv:bbc.uk", Event(1900000000, 60, "News"), "xmltv")
    store.add("xmltv:bbc.uk", Event(1900000000, 60, "Nachrichten"), "eit")
    store.drop("xmltv:bbc.uk", "xmltv")
    assert list(store.events["xmltv:bbc.uk"]) == ["eit"]
    store.drop("xmltv:bbc.uk", "eit")
    assert "xmltv:bbc.uk" not in store.events
    store.drop("missing", "xmltv")


def test_removal_keeps_the_channels_of_the_other_sources():
    by_source = {"a": {"cnn.us": ["CNN"], "bbc1.uk": ["BBC One"]},
                 "b": {"cnn.us": ["CNN"], "zdf.de": ["ZDF"]}}
    sources = [{"location": "a"}, {"location": "b"}]
    left, guide, gone = xmltvsources.removal(by_source, sources, "a")
    assert gone == ["bbc1.uk"]
    assert left == {"b": by_source["b"]} and "a" in by_source
    assert guide == {"cnn.us": ["CNN"], "zdf.de": ["ZDF"]}
    # the list may already be without it
    assert xmltvsources.removal(by_source, sources[1:], "a") == (left, guide, gone)


def test_rematch_only_the_channels_that_lost_their_guide():
    from lindvb import xmltvmatch
    infos = [("k1", "BBC One HD", "", "", "bbc1.uk"),       # lost its guide
             ("k2", "CNN", "", "", "cnn.us"),               # keeps it
             ("k3", "Some Channel", "", "", ""),            # had none
             ("k4", "Das Erste", "", "", "old.de")]         # lost, finds another
    guide = {"cnn.us": ["CNN"], "DasErste.de": ["Das Erste"]}
    assert xmltvmatch.rematch(infos, guide, ["bbc1.uk", "old.de"]) == \
        {"k1": "", "k4": "DasErste.de"}
    assert xmltvmatch.rematch(infos, guide, []) == {}
    assert xmltvmatch.rematch(infos, {}, ["bbc1.uk"]) == {"k1": ""}


def test_linked_lists_and_own_guides():
    iptv = [{"kind": "url", "location": "https://prov.example/get.php?u=1", "root": "Prov"},
            {"kind": "url", "location": "https://other.example/list.m3u", "root": "Other",
             "guides": ["https://epg.example/guide.xml.gz"]},
            {"kind": "tvheadend", "location": "http://tvh:9981", "root": "TVH"}]
    same_server = {"location": "https://www.prov.example/xmltv.php?u=1"}
    named = {"location": "https://epg.example/guide.xml.gz/"}
    foreign = {"location": "https://free-epg.de/us.xml.gz"}
    assert xmltvsources.linked_lists(same_server, iptv) == {"Prov"}
    assert xmltvsources.linked_lists(named, iptv) == {"Other"}
    assert xmltvsources.linked_lists(foreign, iptv) == set()
    # chosen by hand, or none
    srcs = xmltvsources.set_list([foreign, same_server], foreign["location"], "Other")
    assert xmltvsources.linked_lists(srcs[0], iptv) == {"Other"}
    srcs = xmltvsources.set_list(srcs, same_server["location"], xmltvsources.NO_LIST)
    assert xmltvsources.linked_lists(srcs[1], iptv) == set()
    by_source = {foreign["location"]: {"a": ["A"]}, same_server["location"]: {"b": ["B"]}}
    assert xmltvsources.own_guides(by_source, srcs, iptv) == {"Other": {"a"}}


def test_playlist_names_its_guide():
    from lindvb import iptvsources
    from lindvb.channels import ChannelDB, parse_m3u
    chans = parse_m3u('#EXTM3U url-tvg="https://e/a.xml.gz, https://e/b.xml"\n'
                      '#EXTINF:-1,ZDF\nhttp://x/zdf\n')
    assert chans.guides == ["https://e/a.xml.gz", "https://e/b.xml"]
    db = ChannelDB.__new__(ChannelDB)
    db.channels, db.manual_order = [], False
    sources, *_counts = iptvsources.apply_list(db, [], "url", "https://e/list.m3u", chans)
    assert sources[0]["guides"] == ["https://e/a.xml.gz", "https://e/b.xml"]
    # an update without the header keeps them
    again, *_counts = iptvsources.apply_list(db, sources, "url", "https://e/list.m3u",
                                            parse_m3u("#EXTINF:-1,ZDF\nhttp://x/zdf\n"),
                                            update=True)
    assert again[0]["guides"] == sources[0]["guides"]
