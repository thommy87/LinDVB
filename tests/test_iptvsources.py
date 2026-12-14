"""IPTV lists: HLS detection, tvg-logo, Xtream, update and remove (no GTK)."""
import pytest

from lindvb import iptvsources
from lindvb.channels import (Channel, ChannelDB, SavedLiveManifestError, download_name,
                             import_data, is_dash_manifest)

M3U = b"""#EXTM3U
#EXTINF:-1 tvg-id="a" tvg-logo="http://x/a.png" group-title="News",A
http://s/a.m3u8
#EXTINF:-1,B
http://s/b.m3u8
"""
HLS = b"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=800000
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000
high/index.m3u8
"""


def test_tvg_logo_and_single_hls_stream(tmp_path):
    a, b = import_data(M3U, "list.m3u")
    assert a.logo_url == "http://x/a.png" and b.logo_url == ""
    (one,) = import_data(HLS, "master.m3u8", source="https://cdn/live/master.m3u8")
    assert one.url == "https://cdn/live/master.m3u8" and one.name == "master"
    f = tmp_path / "news.m3u8"
    f.write_bytes(HLS)
    (local,) = import_data(HLS, str(f), source=str(f))
    assert local.url == "file://" + str(f)
    with pytest.raises(ValueError):
        import_data(HLS, "master.m3u8")


def test_xtream_url_and_display():
    url = iptvsources.xtream_url("tv.example:8080/", "me", "s3cret")
    assert url == "http://tv.example:8080/get.php?username=me&password=s3cret&type=m3u_plus&output=ts"
    assert iptvsources.display_location({"kind": "xtream", "location": url}) == \
        "tv.example:8080 (me)"


def test_update_keeps_favourites_and_drops_vanished(monkeypatch):
    db = ChannelDB.__new__(ChannelDB)
    db.channels = []
    db.merge(import_data(M3U, "list.m3u"))
    dvb = Channel(name="ZDF", frequency=11953000, sid=1, root="list")
    db.channels.append(dvb)
    db.channels[0].favourite = True
    new = [c for c in import_data(M3U, "list.m3u") if c.name == "A"]
    added, updated, gone = iptvsources.replace(db, "list", new)
    assert (added, updated, gone) == (0, 1, 1)
    assert [c.name for c in db.channels] == ["A", "ZDF"] and db.channels[0].favourite
    assert iptvsources.remove(db, "list") == 1 and db.channels == [dvb]
    srcs = iptvsources.remember([], "url", "http://l", "list", 2, now=5)
    srcs = iptvsources.remember(srcs, "url", "http://l", "list", 3, now=9)
    assert srcs == [{"kind": "url", "location": "http://l", "root": "list", "count": 3, "date": 9}]
    assert iptvsources.forget(srcs, "http://l") == []


PLUS = ('﻿#EXTM3U x-tvg-url="http://h/xmltv.php"\r\n'
        '#EXTINF:-1 tvg-id="ard.de" tvg-name="DE: Das Erste, HD" tvg-logo="" '
        'group-title="DE | Vollprogramm",DE: Das Erste, HD\r\n'
        'http://h:80/u/p/1.ts|User-Agent=VLC\r\n'
        '#EXTINF:-1 tvg-name="Film" group-title="Filme",Film\r\n'
        'http://h:80/movie/u/p/2.mkv\r\n'
        '#EXTINF:-1,Radio\r\n#EXTGRP:Radio\r\nhttp://h:80/u/p/3.ts\r\n').encode("utf-8")


def test_m3u_plus_with_bom_from_get_php():
    """Xtream m3u_plus lists come as "get.php" and often start with a BOM."""
    url = iptvsources.xtream_url("h:80", "u", "p", "m3u8")
    assert url.endswith("type=m3u_plus&output=m3u8")
    chans = import_data(PLUS, "get.php", source=url)
    assert [c.name for c in chans] == ["DE: Das Erste, HD", "Film", "Radio"]
    assert chans[0].url == "http://h:80/u/p/1.ts" and chans[0].tvg_id == "ard.de"
    assert chans[0].category == "DE | Vollprogramm" and chans[2].category == "Radio"
    assert [c.name for c in iptvsources.live_only(chans)] == ["DE: Das Erste, HD", "Radio"]


@pytest.mark.parametrize("name", ["tv.m3uplus", "tv.m3u8plus", "tv.m3u_plus", "TV.M3U8_PLUS"])
def test_m3u_plus_file_names(name):
    raw = b'#EXTINF:-1 group-title="A",One\nhttp://s/1\n'      # no #EXTM3U header
    (one,) = import_data(raw, name)
    assert one.name == "One" and one.root.lower() == "tv"


def test_list_names_and_rename():
    xt = iptvsources.xtream_url("tv.example:8080", "me", "pw")
    assert iptvsources.default_name("xtream", xt, "get") == "tv.example:8080 (me)"
    assert iptvsources.default_name("url", "https://cdn.example/live/index.m3u8",
                                    "index") == "cdn.example"
    assert iptvsources.default_name("url", "https://x/de.m3u", "de") == "de"
    srcs = iptvsources.remember([], "url", "http://a/index.m3u", "a", 1, now=1)
    assert iptvsources.unique_name(srcs, "a", "http://b/index.m3u") == "a 2"
    assert iptvsources.unique_name(srcs, "a", "http://a/index.m3u") == "a"
    db = ChannelDB.__new__(ChannelDB)
    db.channels = []
    db.merge([Channel(name="A", delsys="iptv", url="http://s/a", root="a")])
    srcs, used = iptvsources.rename(db, srcs, "http://a/index.m3u", " My TV ")
    assert used == "My TV" and srcs[0]["root"] == "My TV" and db.channels[0].root == "My TV"


def test_list_imported_from_the_main_window_is_remembered():
    """An M3U file chosen with File ▸ Import Channel List shows in "Your lists"."""
    db = ChannelDB.__new__(ChannelDB)
    db.channels = []
    chans = import_data(M3U, "/home/me/German IPTV.m3u")
    assert iptvsources.is_iptv_list(chans)
    assert not iptvsources.is_iptv_list([Channel(name="ZDF", frequency=11953000, sid=1)])
    assert not iptvsources.is_iptv_list(chans + [Channel(name="ZDF", frequency=1, sid=1)])
    assert not iptvsources.is_iptv_list([])
    srcs, a, u, gone = iptvsources.apply_list(db, [], "file", "/home/me/German IPTV.m3u",
                                              chans, now=7)
    assert (a, u, gone) == (2, 0, 0)
    assert srcs == [{"kind": "file", "location": "/home/me/German IPTV.m3u",
                     "root": "German IPTV", "count": 2, "date": 7}]
    assert len(iptvsources.own_channels(db.channels, "German IPTV")) == 2
    # the same file again keeps its entry and name
    again = import_data(M3U, "/home/me/German IPTV.m3u")
    srcs, a, u, gone = iptvsources.apply_list(db, srcs, "file", "/home/me/German IPTV.m3u",
                                              again, update=True, now=8)
    assert (a, u, gone) == (0, 2, 0) and len(srcs) == 1 and srcs[0]["date"] == 8


MPD = b"""<?xml version="1.0" encoding="UTF-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic" profiles="urn:mpeg:dash:profile:isoff-live:2011">
  <ProgramInformation><Title>3sat &amp; more</Title></ProgramInformation>
  <Period id="1"><AdaptationSet mimeType="video/mp4"/></Period>
</MPD>
"""
MPD_BARE = b"""\xef\xbb\xbf<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">
  <Period/></MPD>"""


def test_dash_manifest_is_one_channel(tmp_path):
    """An MPEG-DASH manifest (.mpd), from a web address or a file, is one channel."""
    url = "http://zdf-dash-18.akamaized.net/dash/live/2016511/dach/manifest.mpd"
    (one,) = import_data(MPD, download_name(url), source=url)
    assert one.url == url and one.is_iptv and one.name == "3sat & more"
    # no title and a file name that says nothing: the server names it
    (bare,) = import_data(MPD_BARE, "manifest.mpd", source=url)
    assert bare.name == "zdf-dash-18.akamaized.net"
    (named,) = import_data(MPD_BARE, "daserste.mpd", source="http://h/daserste.mpd")
    assert named.name == "daserste"
    f = tmp_path / "kika.mpd"
    static = MPD_BARE.replace(b'type="dynamic"', b'type="static"')
    f.write_bytes(static)
    (local,) = import_data(static, str(f), source=str(f))
    assert local.url == "file://" + str(f) and local.name == "kika"
    # detected by its content too (an address without .mpd)
    (q,) = import_data(MPD, "get", source="https://h/get?format=dash")
    assert q.url == "https://h/get?format=dash"
    with pytest.raises(ValueError):
        import_data(MPD, "manifest.mpd")
    assert not is_dash_manifest("#EXTM3U\n") and not is_dash_manifest("<html><body>MPD</body>")


def test_saved_live_dash_manifest(tmp_path):
    """A live (dynamic) DASH manifest saved to a file runs out of segments:
    it is imported with the address it names (<Location>), or refused."""
    f = tmp_path / "dash-master.mpd"
    f.write_bytes(MPD_BARE)
    with pytest.raises(SavedLiveManifestError):
        import_data(MPD_BARE, str(f), source=str(f))
    url = "https://lsvs-srf1-d.akamaized.net/out/v1/srf1/cmaf-dash-widevine-l3/dash-master.mpd"
    located = MPD.replace(b"<Period", b"<Location>" + url.encode() + b"</Location>\n  <Period")
    f.write_bytes(located)
    (one,) = import_data(located, str(f), source=str(f))
    assert one.url == url and one.name == "3sat & more"
    # from a web address the manifest is live anyway
    (web,) = import_data(MPD_BARE, "dash-master.mpd", source=url)
    assert web.url == url
