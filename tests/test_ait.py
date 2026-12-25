"""HbbTV application signalling: PMT entry and AIT sections (TS 102 809)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb import ait  # noqa: E402
from lindvb.epgsources import mpeg_crc  # noqa: E402


def _desc(tag, body):
    return bytes([tag, len(body)]) + body


def _pmt(program=0x6D66, ait_pid=0x0FA1, app_types=(0x0010,)):
    sig = b"".join(bytes([0x80 | (t >> 8), t & 0xFF, 0xE0 | 1]) for t in app_types)
    body = (program.to_bytes(2, "big") + bytes([0xC1, 0x00, 0x00, 0xE0 | 0x01, 0xFF, 0xF0, 0x00])
            + bytes([0x02, 0xE1, 0xFF, 0xF0, 0x00])                       # video, no descriptors
            + bytes([0x05, 0xE0 | (ait_pid >> 8), ait_pid & 0xFF, 0xF0, len(sig) + 2])
            + _desc(0x6F, sig))
    head = bytes([0x02, 0xB0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF])
    sec = head + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def _http(url, label=1):
    sel = bytes([len(url)]) + url.encode() + b"\x00"
    return _desc(0x02, bytes([0x00, 0x03, label]) + sel)


def _app_desc(version=(1, 7, 1), bound=True, priority=1, labels=(1,)):
    prof = bytes([0x00, 0x00, *version])
    flags = (0x80 if bound else 0) | (3 << 5) | 0x1F
    return _desc(0x00, bytes([len(prof)]) + prof + bytes([flags, priority, *labels]))


def _app(org, aid, code, descs):
    return (org.to_bytes(4, "big") + aid.to_bytes(2, "big") + bytes([code])
            + bytes([0xF0 | (len(descs) >> 8), len(descs) & 0xFF]) + descs)


def _ait(apps, common=b"", version=3, number=0, last=0):
    loop = b"".join(apps)
    body = (bytes([0x00, 0x10, 0xC1 | (version << 1), number, last])
            + bytes([0xF0 | (len(common) >> 8), len(common) & 0xFF]) + common
            + bytes([0xF0 | (len(loop) >> 8), len(loop) & 0xFF]) + loop)
    length = len(body) + 4
    sec = bytes([0x74, 0xB0 | (length >> 8), length & 0xFF]) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def _ard_like():
    start = _app(0x13, 0x0001, ait.AUTOSTART,
                 _app_desc(priority=5)
                 + _desc(0x01, b"deu" + bytes([11]) + b"Startleiste")
                 + _http("http://itv.ard.de/hbbtv-ard/")
                 + _desc(0x15, b"startleiste/index.php?sid=28106"))
    text = _app(0x13, 0x0002, ait.PRESENT,
                _app_desc(priority=2)
                + _desc(0x01, b"deu" + bytes([8]) + b"ARD Text")
                + _http("https://ard-text.de/", 1)
                + _desc(0x15, b"/index.html")
                + _desc(0x16, bytes([0x01])))
    return start, text


def _packets(pid, section, cc=0):
    """TS packets carrying one section (pointer field 0)."""
    data = b"\x00" + section
    out = []
    first = True
    while data:
        chunk, data = data[:184], data[184:]
        chunk += b"\xff" * (184 - len(chunk))
        out.append(bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF,
                          0x10 | (cc & 0x0F)]) + chunk)
        cc += 1
        first = False
    return b"".join(out)


def _pat(program, pmt_pid):
    body = bytes([0x00, 0x01, 0xC1, 0x00, 0x00]) + program.to_bytes(2, "big") + \
        bytes([0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF])
    length = len(body) + 4
    sec = bytes([0x00, 0xB0, length]) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def test_pmt_announces_ait():
    assert ait.ait_pids_from_pmt(_pmt()) == (0x6D66, [0x0FA1])
    # an AIT for another application type (e.g. MHP 0x0001) is not HbbTV
    assert ait.ait_pids_from_pmt(_pmt(app_types=(0x0001,))) == (0x6D66, [])


def test_parse_ait():
    a, number, last = ait.parse_ait_section(_ait(_ard_like()))
    assert (a.app_type, a.version, number, last) == (0x0010, 3, 0, 0)
    start, text = a.apps
    assert start.key == (0x13, 1) and start.control_code == ait.AUTOSTART
    assert start.names == {"deu": "Startleiste"}
    assert start.profiles == [(0, (1, 7, 1))] and start.priority == 5
    assert start.service_bound and start.visibility == 3
    assert a.url(start) == "http://itv.ard.de/hbbtv-ard/startleiste/index.php?sid=28106"
    assert a.url(text) == "https://ard-text.de/index.html"
    assert a.autostart() is start
    assert a.teletext() is text


def test_newer_hbbtv_than_terminal_is_skipped():
    app = _app(1, 1, ait.AUTOSTART, _app_desc(version=(1, 8, 1)) + _http("http://x/"))
    a, *_ = ait.parse_ait_section(_ait([app]))
    assert not a.apps[0].supported()
    assert a.autostart() is None


def test_common_transport_and_carousel():
    oc = _desc(0x02, bytes([0x00, 0x01, 2, 0x00, 0x0B]))       # own carousel, tag 0x0B
    app = _app(7, 9, ait.AUTOSTART, _app_desc(labels=(2,)) + _desc(0x15, b"index.html"))
    a, *_ = ait.parse_ait_section(_ait([app], common=oc))
    assert a.url(a.apps[0]) == "dvb://current.b/index.html"


def test_collector_waits_for_all_sections():
    start, text = _ard_like()
    col = ait.AitCollector()
    assert col.feed(_ait([start], number=0, last=1)) is None
    whole = col.feed(_ait([text], number=1, last=1))
    assert [x.key for x in whole.apps] == [(0x13, 1), (0x13, 2)]
    assert col.feed(_ait([start], number=0, last=1)) is None     # same version again
    assert col.feed(_ait([start], version=4)).version == 4


def test_monitor_finds_ait_through_pat_and_pmt():
    got, pids = [], []
    mon = ait.AitMonitor(0x6D66, on_ait=got.append, on_pids=pids.append)
    ts = _packets(0, _pat(0x6D66, 0x0100)) + _packets(0x0100, _pmt()) + \
        _packets(0x0FA1, _ait(_ard_like()))
    mon.feed_buffer(b"\x00\x12" + ts)                # not aligned on a packet start
    assert pids == [[0x0FA1]]
    assert len(got) == 1 and got[0].autostart().key == (0x13, 1)


def test_dvb_text():
    assert ait.dvb_text(b"\x15Gr\xc3\xbc\xc3\x9fe") == "Grüße"
    assert ait.dvb_text(b"ZDF") == "ZDF"


def test_monitor_reports_video_pts():
    from lindvb.ait import AitMonitor
    from lindvb.ca import SectionAssembler  # noqa: F401
    mon = AitMonitor(0x6DCA, pmt_pid=0x100)
    got = []
    mon.on_pts = lambda pts, at: got.append(pts)
    # PMT with one H.264 stream on PID 0x200
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools", "hbbtv-test-ts.py")
    spec = importlib.util.spec_from_file_location("t", path)
    t = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(t)
    pmt = t.section(0x02, 0x6DCA, bytes([0xE2, 0x00, 0xF0, 0x00]) + t.es(0x1B, 0x200, b""))
    data, _ = t.packets(0x100, pmt, 0)
    mon.feed_buffer(data)
    assert mon.video_pid == 0x200
    pts = 0x1_2345_6789
    b = [0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, ((pts >> 14) & 0xFE) | 1, (pts >> 7) & 0xFF,
         ((pts << 1) & 0xFE) | 1]
    pes = bytes([0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5]) + bytes(b)
    mon.feed_packet(bytes([0x47, 0x42, 0x00, 0x10]) + pes + b"\xff" * (184 - len(pes)))
    assert got == [pts]


XML_AIT = b"""<?xml version="1.0" encoding="UTF-8"?>
<mhp:ServiceDiscovery xmlns:mhp="urn:dvb:mhp:2009"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
 <mhp:ApplicationDiscovery DomainName="ard.de"><mhp:ApplicationList>
  <mhp:Application>
   <mhp:appName Language="deu">ARD Startleiste</mhp:appName>
   <mhp:applicationIdentifier><mhp:orgId>19</mhp:orgId><mhp:appId>10</mhp:appId></mhp:applicationIdentifier>
   <mhp:applicationDescriptor>
    <mhp:type><mhp:OtherApp>application/vnd.hbbtv.xhtml+xml</mhp:OtherApp></mhp:type>
    <mhp:controlCode>AUTOSTART</mhp:controlCode>
    <mhp:visibility>VISIBLE_ALL</mhp:visibility>
    <mhp:serviceBound>false</mhp:serviceBound>
    <mhp:priority>1</mhp:priority>
    <mhp:version>01</mhp:version>
    <mhp:mhpVersion><mhp:profile>0</mhp:profile><mhp:versionMajor>1</mhp:versionMajor>
     <mhp:versionMinor>3</mhp:versionMinor><mhp:versionMicro>1</mhp:versionMicro></mhp:mhpVersion>
   </mhp:applicationDescriptor>
   <mhp:applicationTransport xsi:type="mhp:HTTPTransportType">
    <mhp:URLBase>https://hbbtv.ard.de/</mhp:URLBase></mhp:applicationTransport>
   <mhp:applicationLocation>start/index.html?ch=1</mhp:applicationLocation>
  </mhp:Application>
  <mhp:Application>
   <mhp:applicationIdentifier><mhp:orgId>19</mhp:orgId><mhp:appId>11</mhp:appId></mhp:applicationIdentifier>
   <mhp:applicationDescriptor>
    <mhp:type><mhp:OtherApp>application/vnd.hbbtv.xhtml+xml</mhp:OtherApp></mhp:type>
    <mhp:controlCode>PRESENT</mhp:controlCode>
   </mhp:applicationDescriptor>
   <mhp:applicationUsageDescriptor><mhp:ApplicationUsage>urn:dvb:mhp:2009:digitalText</mhp:ApplicationUsage></mhp:applicationUsageDescriptor>
   <mhp:applicationTransport xsi:type="mhp:HTTPTransportType">
    <mhp:URLBase>https://text.ard.de</mhp:URLBase></mhp:applicationTransport>
   <mhp:applicationLocation>index.html</mhp:applicationLocation>
  </mhp:Application>
  <mhp:Application>
   <mhp:applicationIdentifier><mhp:orgId>19</mhp:orgId><mhp:appId>12</mhp:appId></mhp:applicationIdentifier>
   <mhp:applicationDescriptor>
    <mhp:type><mhp:OtherApp>application/x-something-else</mhp:OtherApp></mhp:type>
    <mhp:controlCode>AUTOSTART</mhp:controlCode>
   </mhp:applicationDescriptor>
   <mhp:applicationTransport xsi:type="mhp:HTTPTransportType">
    <mhp:URLBase>https://other/</mhp:URLBase></mhp:applicationTransport>
  </mhp:Application>
 </mhp:ApplicationList></mhp:ApplicationDiscovery>
</mhp:ServiceDiscovery>"""


def test_xml_ait():
    a = ait.parse_xml_ait(XML_AIT)
    assert [x.key for x in a.apps] == [(19, 10), (19, 11)]
    start = a.autostart()
    assert start.key == (19, 10) and not start.service_bound and start.name() == "ARD Startleiste"
    assert a.url(start) == "https://hbbtv.ard.de/start/index.html?ch=1"
    assert start.profiles == [(0, (1, 3, 1))]
    tt = a.teletext()
    assert tt.key == (19, 11) and a.url(tt) == "https://text.ard.de/index.html"
    assert ait.parse_xml_ait(b"<nonsense") is None
    assert ait.parse_xml_ait(b"<x/>") is None


def test_ait_for_url():
    one, two = ait.ait_for_url("https://x/a.html"), ait.ait_for_url("https://x/b.html")
    assert one.url(one.autostart()) == "https://x/a.html"
    assert one.apps[0].key != two.apps[0].key
    assert ait.ait_for_url("https://x/a.html").apps[0].key == one.apps[0].key


def _video_packets(pid, pictures, seconds, probe):
    """Feed *probe* one PES per picture of *pictures* (bytes), spread over *seconds*."""
    n = len(pictures)
    for i, pic in enumerate(pictures):
        pts = bytes([0x21, 0, 1, 0, 1 + 2 * (i % 100)])       # a different PTS each time
        pes = bytes([0, 0, 1, 0xE0, 0, 0, 0x80, 0x80, 5]) + pts + pic
        at = seconds * i / max(1, n - 1)
        first = True
        while pes:
            chunk, pes = pes[:184], pes[184:]
            chunk += b"\xff" * (184 - len(chunk))
            probe.video(bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10]) + chunk, at)
            first = False


def _probe(streams):
    p = ait.PictureProbe()
    p.pmt(streams, at=0.0)
    return p


def test_still_picture_repeated_slide():
    """An IP channel sends its slide twice a second: a still picture, even
    at a bit rate a real channel could have."""
    p = _probe([(0x02, 0x100, [], b""), (0x03, 0x101, [], b"")])
    _video_packets(0x100, [os.urandom(40_000) for _ in range(8)], 3.5, p)
    assert p.verdict(now=4.0) == ait.PICTURE_STILL


def test_moving_picture():
    p = _probe([(0x1B, 0x100, [], b""), (0x03, 0x101, [], b"")])
    _video_packets(0x100, [os.urandom(5_000) for _ in range(90)], 3.5, p)
    assert p.verdict(now=4.0) == ait.PICTURE_MOVING


def test_picture_undecided_before_the_window():
    p = _probe([(0x1B, 0x100, [], b"")])
    _video_packets(0x100, [os.urandom(5_000) for _ in range(20)], 1.0, p)
    assert p.verdict(now=1.0) is None


def test_very_low_video_rate_is_still():
    p = _probe([(0x1B, 0x100, [], b"")])
    _video_packets(0x100, [os.urandom(2_000) for _ in range(5)], 4.0, p)   # ~20 kbit/s
    assert p.verdict(now=4.0) == ait.PICTURE_STILL


def test_still_flag_in_pmt():
    mpeg2 = _desc(0x02, bytes([0x01]))                     # still_picture_flag
    assert _probe([(0x02, 0x100, [], mpeg2)]).verdict(now=0.1) == ait.PICTURE_STILL
    avc = _desc(0x28, bytes([0x64, 0x00, 0x28, 0x80]))     # AVC_still_present
    assert _probe([(0x1B, 0x100, [], avc)]).verdict(now=0.1) == ait.PICTURE_STILL
    assert _probe([(0x1B, 0x100, [], _desc(0x28, bytes([0x64, 0, 0x28, 0x3F])))]) \
        .verdict(now=0.1) is None


def test_no_picture_no_sound_but_radio_is_not_an_ip_channel():
    assert _probe([(0x05, 0x0FA1, [], b"")]).verdict(now=0.1) == ait.PICTURE_NONE
    assert _probe([(0x03, 0x101, [], b""), (0x05, 0x0FA1, [], b"")]).verdict(now=9) is None
    aac = _desc(0x7C, bytes([0x58]))
    assert _probe([(0x06, 0x101, [], aac)]).verdict(now=9) is None


def test_video_that_never_comes():
    p = _probe([(0x1B, 0x100, [], b""), (0x03, 0x101, [], b"")])
    assert p.verdict(now=2.0) is None
    assert p.verdict(now=7.0) == ait.PICTURE_NONE


def test_monitor_probes_its_video():
    mon = ait.AitMonitor(0x6D66, pmt_pid=0x0100)
    mon.feed_buffer(_packets(0x0100, _pmt()))
    assert mon.video_pid == 0x01FF and mon.picture.known
