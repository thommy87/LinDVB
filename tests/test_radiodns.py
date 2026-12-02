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
    from lindvb.config import DEFAULTS
    hosts = DEFAULTS["radiodns_hosts"]
    assert len(set(hosts)) == len(hosts)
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
    matched, guides, logos, errors = radiodns.update([radio], cache, servers, get=get, lookup=lookup,
                                                     now=now, logo_dir=tmp_path)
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
