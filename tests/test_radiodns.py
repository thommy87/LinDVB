"""RadioDNS SPI: DNS answers, service lists, programmes and matching (no GTK, no network)."""
import struct
import time
from datetime import date

from lindvb import radiodns
from lindvb.channels import Channel

SI = b"""<?xml version="1.0" encoding="UTF-8"?>
<serviceInformation xmlns="http://www.worlddab.org/schemas/spi/31" xml:lang="de">
  <services>
    <serviceProvider><shortName>BR</shortName></serviceProvider>
    <service>
      <shortName>BAYERN 3</shortName>
      <mediumName>BAYERN 3</mediumName>
      <longName>BAYERN 3</longName>
      <mediaDescription>
        <multimedia type="logo_colour_square" url="https://example.org/b3_32.png" width="32"/>
      </mediaDescription>
      <mediaDescription>
        <multimedia type="logo_unrestricted" url="https://example.org/b3_600.png" width="600" height="600"/>
      </mediaDescription>
      <bearer id="https://dispatcher.rndfnk.com/br/br3/live/mp3/mid" mimeValue="audio/mpeg"/>
      <bearer id="dab:de0.10a5.d313.0"/>
      <bearer id="fm:de0.d313.*"/>
      <radiodns fqdn="debr.radiodns.ard.de" serviceIdentifier="ebu357debr"/>
    </service>
    <service>
      <mediumName>BR Heimat</mediumName>
      <bearer id="https://dispatcher.rndfnk.com/br/brheimat/live/mp3/mid"/>
      <radiodns fqdn="debr.radiodns.ard.de" serviceIdentifier="ebu363debr"/>
    </service>
    <service>
      <mediumName>Ohne RadioDNS</mediumName>
    </service>
  </services>
</serviceInformation>
"""

PI = b"""<?xml version="1.0" encoding="UTF-8" ?>
<epg xmlns="http://www.worlddab.org/schemas/spi/31">
  <schedule>
    <programme id="crid://BR.de/BAYERN+3/1">
      <mediumName><![CDATA[Die Fruehaufd]]></mediumName>
      <longName><![CDATA[Die Fruehaufdreher]]></longName>
      <location>
        <time time="2030-12-01T05:00:00+01:00" duration="PT4H"
              actualTime="2030-12-01T05:00:00+01:00" actualDuration="PT4H5M"/>
      </location>
      <mediaDescription><shortDescription><![CDATA[Kurz]]></shortDescription></mediaDescription>
      <mediaDescription><longDescription><![CDATA[Mit &amp; ohne<br/>Musik]]></longDescription></mediaDescription>
      <genre href="urn:tva:metadata:cs:ContentCS:2002:3.6">Musik</genre>
    </programme>
    <programme id="crid://BR.de/BAYERN+3/2">
      <mediumName>Nachrichten</mediumName>
      <location><time time="2030-12-01T09:05:00+01:00" duration="PT5M"/></location>
    </programme>
    <programme id="broken"><mediumName>Keine Zeit</mediumName></programme>
  </schedule>
</epg>
"""

HOST = "debr.radiodns.ard.de:443"


def test_parse_si():
    found = radiodns.parse_si(SI, HOST)
    assert [s.sid for s in found] == ["ebu357debr", "ebu363debr"]
    b3 = found[0]
    assert b3.names == ["BAYERN 3"] and b3.logo == "https://example.org/b3_600.png"
    assert b3.ident == "debr.radiodns.ard.de:443/debr.radiodns.ard.de/ebu357debr"
    assert radiodns.pi_url(b3, date(2030, 12, 1)) == \
        "https://debr.radiodns.ard.de/radiodns/spi/3.1/id/debr.radiodns.ard.de/ebu357debr/20301201_PI.xml"
    assert radiodns.si_url("spi.example:8080") == "https://spi.example:8080/radiodns/spi/3.1/SI.xml"
    assert radiodns.si_url("spi.example:80") == "http://spi.example/radiodns/spi/3.1/SI.xml"


def test_pick_logo():
    import xml.etree.ElementTree as ET

    def mm(**a):
        return ET.Element("multimedia", {k: str(v) for k, v in a.items()})
    assert radiodns.pick_logo([mm(type="logo_colour_square", url="s32"),
                               mm(type="logo_colour_rectangle", url="r112"),
                               mm(type="logo_unrestricted", url="w", width=1920, height=1080),
                               mm(type="logo_unrestricted", url="s600", width=600, height=600),
                               mm(type="logo_unrestricted", url="s3000", width=3000, height=3000)]) == "s600"
    assert radiodns.pick_logo([mm(type="logo_colour_rectangle", url="r112")]) == "r112"
    assert radiodns.pick_logo([]) == ""
    # ANTENNE BAYERN gives its logos no type
    assert radiodns.pick_logo([mm(url="a32", width=32, height=32), mm(url="a600", width=600, height=600),
                               mm(url="a320", width=320, height=240)]) == "a600"
    assert radiodns.download_logo("data:x") == ""


def test_parse_pi():
    evs = radiodns.parse_pi(PI)
    assert [e.title for e in evs] == ["Die Fruehaufdreher", "Nachrichten"]
    first = evs[0]
    assert first.duration == 4 * 3600 + 5 * 60          # the actual time wins
    assert first.description == "Mit & ohne\nMusik"     # the long description first
    assert first.genre == "Musik" and first.programme_id == "crid://BR.de/BAYERN+3/1"
    assert evs[1].start - first.start == 4 * 3600 + 5 * 60
    assert radiodns._duration("P1DT30S") == 86430 and radiodns._duration("junk") == 0


def test_match_by_stream_and_name():
    found = radiodns.parse_si(SI, HOST)
    by_url = Channel(name="Bayern3 Live", radio=True, delsys="iptv",
                     url="http://DISPATCHER.rndfnk.com/br/br3/live/mp3/mid/?aggregator=x")
    by_name = Channel(name="Bayern 3", radio=True, sid=10402, tsid=1039, onid=1)
    tv = Channel(name="BR Heimat", radio=False, sid=1)
    other = Channel(name="Rock Antenne", radio=True, delsys="iptv", url="https://stream.rockantenne.de/x")
    assert by_url.is_iptv
    m = radiodns.match([by_url, by_name, tv, other], found)
    assert m[by_url.key].sid == "ebu357debr" and m[by_name.key].sid == "ebu357debr"
    assert tv.key not in m and other.key not in m
    # the same station from a second server still matches by name; a name
    # two different stations carry matches neither
    again = radiodns.parse_si(SI, "other.example:80")
    assert radiodns.match([by_name], found + again)[by_name.key].sid == "ebu357debr"
    clash = radiodns.Service("x:80", "radio.example", "s1", ["Bayern 3"])
    assert radiodns.match([by_url, by_name], found + [clash]) == {by_url.key: m[by_url.key]}


def test_channel_keys():
    c = Channel(name="Bayern 3", radio=True, delsys="iptv", url="https://x/y")
    assert c.epg_key == "iptv:bayern 3"
    c.spi_id = "h:443/f/s"
    assert c.epg_key == "spi:h:443/f/s" and c.epg_links == ["spi:h:443/f/s"]
    dvb = Channel(name="Bayern 3", radio=True, sid=1, tsid=2, spi_id="h:443/f/s")
    assert dvb.epg_links == ["2:1", "spi:h:443/f/s"]


def _srv_answer(qid, name, records):
    def enc(n):
        return b"".join(bytes([len(p)]) + p.encode() for p in n.split(".")) + b"\0"
    out = struct.pack(">HHHHHH", qid, 0x8180, 1, len(records), 0, 0) + enc(name) + struct.pack(">HH", 33, 1)
    for prio, weight, port, target in records:
        rdata = struct.pack(">HHH", prio, weight, port) + enc(target)
        out += b"\xc0\x0c" + struct.pack(">HHIH", 33, 1, 600, len(rdata)) + rdata
    return out


def test_dns_srv():
    qid, query = radiodns.dns_query("_radiospi._tcp.debr.radiodns.ard.de")
    assert query[12:13] == b"\x09" and query.endswith(b"\x00\x21\x00\x01")
    data = _srv_answer(qid, "_radiospi._tcp.debr.radiodns.ard.de",
                       [(10, 0, 8080, "b.example"), (0, 100, 443, "debr.radiodns.ard.de")])
    assert radiodns.parse_srv(data, qid) == [(0, 100, 443, "debr.radiodns.ard.de"),
                                             (10, 0, 8080, "b.example")]
    assert radiodns.parse_srv(data, qid + 1 & 0xFFFF) == []        # not our answer
    assert radiodns.spi_host("x.de", lambda n: [(0, 1, 443, "spi.x.de")]) == "spi.x.de:443"
    assert radiodns.spi_host("x.de", lambda n: []) == ""
    assert radiodns.spi_host("x.de", lambda n: [(0, 1, 80, "epg.x.de")] if "epg" in n else []) == \
        "epg.x.de:80"
    import json
    raw = [e["host"] for e in json.loads(radiodns.COMMUNITY_FILE.read_text())["servers"]]
    hosts = radiodns.bundled_servers()
    assert hosts == raw and len(set(hosts)) == len(hosts) > 20     # all valid, none twice
    assert all(h.rsplit(":", 1)[1] in ("80", "443") for h in hosts if ":" in h)


def test_servers_by_name_are_looked_up():
    def lookup(name):
        return [(0, 1, 443, "spi.example.org")] if name == "_radiospi._tcp.rdns.example.org" else []
    cache = {}
    hosts = radiodns.hosts_for([], cache, ["a.example:443", "rdns.example.org", "epg.other.org"],
                               lookup=lookup, now=1000)
    assert hosts == ["a.example:443", "spi.example.org:443", "epg.other.org:80"]
    assert cache["domains"]["rdns.example.org"]["host"] == "spi.example.org:443"


def test_stream_domains():
    assert radiodns.stream_domains("https://stream.rockantenne.de/rockantenne/stream/mp3") == \
        ["stream.rockantenne.de", "rockantenne.de"]
    assert radiodns.stream_domains("http://a.b.example.co.uk/x") == ["a.b.example.co.uk", "example.co.uk", "co.uk"]
    assert radiodns.stream_domains("http://192.168.1.2:8000/x") == []


def test_update_uses_and_fills_the_cache(tmp_path):
    calls = []

    def get(url):
        calls.append(url)
        if url.endswith("SI.xml"):
            if "debr" in url:
                return SI
            raise OSError("404")
        if url.endswith(".png"):
            return b"\x89PNG logo"
        return PI

    lookups = []

    def lookup(name):
        lookups.append(name)
        return []

    radio = Channel(name="BR3", radio=True, delsys="iptv",
                    url="https://dispatcher.rndfnk.com/br/br3/live/mp3/mid")
    cache = {}
    now = int(time.time())
    servers = [HOST, "dead.example:80"]
    matched, guides, logos, errors, new = radiodns.update([radio], cache, servers, get=get,
                                                          lookup=lookup, now=now, logo_dir=tmp_path)
    assert new == [HOST]                     # it answered and is on no community list
    ident = matched[radio.key].ident
    assert list(guides) == [ident] and len(guides[ident]) == 4      # 2 programmes, 2 days
    assert open(logos[ident], "rb").read() == b"\x89PNG logo"
    assert errors == ["dead.example:80: 404"]
    assert lookups == ["_radiospi._tcp.dispatcher.rndfnk.com", "_radioepg._tcp.dispatcher.rndfnk.com",
                       "_radiospi._tcp.rndfnk.com", "_radioepg._tcp.rndfnk.com"]
    si_calls = sum(u.endswith("SI.xml") for u in calls)
    # a second run within a day: the lists and lookups come from the cache
    calls.clear()
    lookups.clear()
    radiodns.update([radio], cache, servers, get=get, lookup=lookup, now=now + 3600, logo_dir=tmp_path)
    assert not lookups
    assert not any(u.endswith(".png") for u in calls)               # the logo is kept a week
    assert sum(u.endswith("SI.xml") for u in calls) == si_calls - 1   # only the failed ones again


def test_valid_host():
    for ok in ("epg.example.com:443", "radiodns.prss.org", "vcy_america.radiodns.metadata.radio",
               "a.b.co.uk:8080"):
        assert radiodns.valid_host(ok), ok
    for bad in ("", "localhost", "localhost:80", "192.168.1.2:80", "10.0.0.1", "x.de:0",
                "x.de:70000", "http://x.de", "x.de/path", "-x.de", "x..de", "x.de:"):
        assert not radiodns.valid_host(bad), bad


def test_community_list_download_cache_and_fallback(tmp_path):
    bundled = tmp_path / "list.json"
    bundled.write_text('{"version": 1, "servers": [{"host": "a.example:443"}, {"host": "127.0.0.1:80"}]}')
    calls = []

    def get(url):
        calls.append(url)
        return b'{"version": 1, "servers": [{"host": "B.example"}, {"host": "c.example:80"}, "junk"]}'

    cache = {}
    T = 1e9
    assert radiodns.community_servers(cache, get, now=T, path=bundled) == ["b.example", "c.example:80"]
    assert calls == [radiodns.COMMUNITY_URL]
    # within a day from the cache
    assert radiodns.community_servers(cache, get, now=T + 1000, path=bundled) == ["b.example", "c.example:80"]
    assert len(calls) == 1

    def offline(url):
        raise OSError("offline")
    # a day later and offline: the last download stays
    assert radiodns.community_servers(cache, offline, now=T + 2 * 86400, path=bundled) == \
        ["b.example", "c.example:80"]
    # never downloaded: the copy LinDVB ships with (the address left out)
    assert radiodns.community_servers({}, offline, now=T, path=bundled) == ["a.example:443"]
    assert radiodns.community_servers({}, lambda u: b"<html>", now=T, path=bundled) == ["a.example:443"]


def test_share_mail():
    import urllib.parse
    address, subject, text = radiodns.share_mail(["epg.example.com:443", "rockantenne.de"], "0.24.0")
    assert address == "lindvb.feedback@gmail.com"
    assert subject == "RadioDNS server: epg.example.com:443 (+1)"
    assert text.startswith("### Servers\n\nepg.example.com:443\nrockantenne.de\n\n(LinDVB 0.24.0")
    url = radiodns.mailto(address, subject, text)
    assert url.startswith("mailto:lindvb.feedback@gmail.com?subject=RadioDNS%20server")
    q = dict(urllib.parse.parse_qsl(url.split("?", 1)[1]))
    assert q == {"subject": subject, "body": text}
    # what the workflow reads from the issue the mailbox script opens
    assert _tool().entries_of(text) == ["epg.example.com:443", "rockantenne.de"]


def test_new_servers_are_offered_unless_listed(tmp_path):
    def get(url):
        if url.endswith("SI.xml"):
            return SI
        return PI if url.endswith("_PI.xml") else b"png"

    def lookup(name):
        return {"_radiospi._tcp.rndfnk.com": [(0, 1, 443, "spi.rndfnk.com")],
                "_radiospi._tcp.listed.example": [(0, 1, 443, "listed-spi.example")]}.get(name, [])

    radio = Channel(name="BR3", radio=True, delsys="iptv",
                    url="https://dispatcher.rndfnk.com/br/br3/live/mp3/mid")
    cache = {}
    *_, new = radiodns.update([radio], cache, ["own.example:80", "listed-spi.example:443"],
                              get=get, lookup=lookup, now=1e9, logo_dir=tmp_path,
                              community=["listed.example", "debr.radiodns.ard.de:443"])
    # the user's own server and the stream's domain; not the community ones,
    # nor a server that an entry of the list names in DNS
    assert new == ["own.example:80", "rndfnk.com"]
    *_, new = radiodns.update([radio], cache, ["own.example:80"], get=get, lookup=lookup,
                              now=1e9, logo_dir=tmp_path, known=["own.example:80", "rndfnk.com"])
    assert new == []


def _tool():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "tools" / "radiodns_servers.py"
    spec = importlib.util.spec_from_file_location("radiodns_servers", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tool_reads_servers_of_an_issue():
    tool = _tool()
    body = ("### Servers\n\nepg.Example.com:443\nhttps://spi.example.org/radiodns/spi/3.1/SI.xml\n"
            "http://old.example.net/x, radiodns.prss.org\nlocalhost:80 10.0.0.1 nodot\n"
            "epg.example.com:443\n\n### Notes\n\nsee github.com")
    assert tool.entries_of(body) == ["epg.example.com:443", "spi.example.org:443",
                                     "old.example.net:80", "radiodns.prss.org"]
    assert tool.entries_of("x.example\n" * 50) == ["x.example"]


def test_tool_add_and_check(tmp_path, monkeypatch):
    from datetime import date, timedelta
    tool = _tool()
    path = tmp_path / "list.json"
    path.write_text('{"version": 1, "servers": [{"host": "old.example:80", "added": "2026-01-01"}]}')
    doc = tool.load(path)
    alive = {"good.example", "old.example"}

    def get(url):
        if urllib_host(url) in alive:
            return SI
        raise OSError("timed out")

    def lookup(name):
        return []

    today = date(2026, 12, 7)
    report, n = tool.run_add(doc, "### Servers\n\ngood.example:443\nbad.example:80\nold.example:80\n",
                             today, issue=12, get=get, lookup=lookup)
    assert n == 1 and "`good.example:443` (2 stations, BAYERN 3)" in report
    assert "`bad.example:80`" in report and "Already on the list" in report
    assert doc["servers"][-1] == {"host": "good.example:443", "name": "BAYERN 3",
                                  "added": "2026-12-07", "issue": 12}
    tool.save(doc, path)
    assert tool.load(path) == doc

    monkeypatch.setattr(tool.time, "sleep", lambda s: None)   # no pause between tries
    alive.discard("old.example")
    tool.run_check(doc, today, get=get, lookup=lookup)
    assert doc["servers"][0]["failed_since"] == "2026-12-07"
    # half of the servers fail: still removed after two weeks
    tool.run_check(doc, today + timedelta(days=14), get=get, lookup=lookup)
    assert [s["host"] for s in doc["servers"]] == ["good.example:443"]
    # all fail at once: the runner's network, nothing removed
    alive.clear()
    doc["servers"][0]["failed_since"] = "2026-01-01"
    report = tool.run_check(doc, today, get=get, lookup=lookup)
    assert len(doc["servers"]) == 1 and "Nothing was removed" in report
    alive.add("good.example")
    report = tool.run_check(doc, today, get=get, lookup=lookup)
    assert "failed_since" not in doc["servers"][0] and "Working again" in report


def urllib_host(url):
    import urllib.parse
    return urllib.parse.urlsplit(url).hostname


BEARERS = b"""<?xml version="1.0" encoding="UTF-8"?>
<serviceInformation xmlns="http://www.worlddab.org/schemas/spi/31">
  <services>
    <service>
      <longName>Bayern 3</longName>
      <bearer id="https://dispatcher.rndfnk.com/br/br3/live/mp3/low" mimeValue="audio/mpeg" bitrate="56" cost="30"/>
      <bearer id="https://dispatcher.rndfnk.com/br/br3/live/mp3/mid" mimeValue="audio/mpeg" bitrate="128" cost="20"/>
      <bearer id="https://dispatcher.rndfnk.com/br/br3/live/aac/mid" mimeValue="audio/aac" bitrate="128" cost="10"/>
      <bearer id="https://dispatcher.rndfnk.com/br/br3/live/aac/high" mimeValue="audio/aac" bitrate="256" cost="40"/>
      <bearer id="https://br.example/br3/master.m3u8" mimeValue="application/vnd.apple.mpegurl" bitrate="320"/>
      <bearer id="dab:de0.10a5.d313.0" bitrate="96"/>
      <radiodns fqdn="debr.radiodns.ard.de" serviceIdentifier="ebu357debr"/>
    </service>
  </services>
</serviceInformation>
"""


def test_bearer_bitrates_become_the_sound_quality_choice():
    """The internet streams of a station's bearers (bitrate, codec, cost):
    one per bitrate, of two the one with the lower cost; HLS and DAB left
    out. The profile is a ceiling, the choice of the station wins."""
    from lindvb import streamquality as sq
    (svc,) = radiodns.parse_si(BEARERS, "spi.example:443")
    assert len(svc.streams) == 5            # http(s) bearers only
    cache = {"si": {"spi.example:443": {"services": [vars(svc)]}}}
    streams = sq.radio_streams(radiodns.station_streams(svc.ident, cache))
    assert [(v["bandwidth"], v["url"].rsplit("/", 2)[-2:]) for v in streams] == [
        (56000, ["mp3", "low"]), (128000, ["aac", "mid"]), (256000, ["aac", "high"])]
    assert [sq.label(v) for v in streams] == ["56 kbit/s MP3", "128 kbit/s AAC", "256 kbit/s AAC"]
    own = "https://dispatcher.rndfnk.com/br/br3/live/mp3/mid"
    chan = type("C", (), {"radio": True, "spi_id": svc.ident, "url": own, "key": "url:" + own})()
    pick = {}
    for profile in ("auto", "low", "mid", "high"):
        settings = {"radio_quality": profile}
        pick[profile] = sq.radio_url(own, streams, sq.choice_for(settings, chan.key, radio=True))
    assert pick == {"auto": own, "low": streams[0]["url"], "mid": streams[1]["url"],
                    "high": streams[2]["url"]}
    settings = {"radio_quality": "high", "stream_qualities": {chan.key: "b56000"}}
    assert sq.radio_url(own, streams, sq.choice_for(settings, chan.key, radio=True)) == \
        streams[0]["url"]
    # no bitrate known, a single stream, or an HLS station: its own address
    assert sq.radio_url(own, streams[:1], "b56000") == own
    assert radiodns.station_streams("other/x/y", cache) == []


def test_old_cache_without_streams_still_loads():
    s = radiodns.Service("h:80", "f", "s", ["N"], ["https://x/y"], "")
    assert s.streams == [] and radiodns.Service(**vars(s)).streams == []
