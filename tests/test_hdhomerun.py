"""HDHomeRun: tuner profiles, stream URLs, the control protocol (discovery,
tuner status), and the channel search and capture against a small fake
device on localhost."""

import http.server
import json
import socket
import socketserver
import struct
import threading
import time

import pytest

from lindvb import hdhomerun, satip, tunerprofiles as tp
from lindvb.channels import Channel

from test_satip import _pcr_packet
from test_unicable import _packet, _section, _service


def _wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


# -- a transport stream of one frequency ---------------------------------------------

PAT = _section(0x00, 1101, bytes([0, 0, 0xE0, 0x10, 0, 28, 0xE1, 0x00]))
SDT = _section(0x42, 1101, _service(28, b"Das Erste", b"ARD"), extra=bytes([0, 1, 0xFF]))
PMT = _section(0x02, 28, bytes([0xE1, 0x01, 0xF0, 0x00,
                                0x1B, 0xE1, 0x01, 0xF0, 0x00,
                                0x03, 0xE1, 0x02, 0xF0, 0x00]))
DVB_TS = _packet(0, PAT) + _packet(0x11, SDT) + _packet(0x100, PMT)


def _atsc_ts():
    # major/minor packed as in the VCT: 4 reserved bits, 10 bits major, 10 bits minor
    nums = (0xF << 20) | (7 << 10) | 1
    entry = "WABC".encode("utf-16-be").ljust(14, b"\0") + nums.to_bytes(3, "big") + \
        bytes([0x04]) + b"\0\0\0\0" + struct.pack(">HHHHH", 1101, 28, 0, 1, 0xFC00)
    vct = _section(0xC8, 1101, bytes([0, 1]) + entry + b"\xfc\x00")
    return _packet(0, PAT) + _packet(0x1FFB, vct) + _packet(0x100, PMT)


# -- a fake device -------------------------------------------------------------------

class FakeDevice:
    """HTTP: /discover.json and /tuner<n>/ch<Hz>; answers 503 with an
    X-HDHomeRun-Error for the tuners in *busy* and the frequencies in *dead*."""

    def __init__(self, ts=DVB_TS, busy=(), dead=()):
        dev = self
        self.ts, self.busy, self.dead = ts, set(busy), set(dead)
        self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                dev.requests.append(self.path)
                if self.path == "/discover.json":
                    body = json.dumps({"FriendlyName": "HDHomeRun CONNECT QUATRO",
                                       "ModelNumber": "HDHR5-4DT", "DeviceID": "1053ABCD",
                                       "TunerCount": 4}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                parts = self.path.strip("/").split("/")
                if len(parts) != 2 or not parts[1].startswith("ch"):
                    self.send_error(404)
                    return
                tuner, freq = parts[0], int(parts[1][2:])
                code = "804" if tuner in dev.busy else "807" if freq in dev.dead else ""
                if code:
                    self.send_response(503)
                    self.send_header("X-HDHomeRun-Error", f"{code} Error")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mpeg")
                self.end_headers()
                try:
                    for i in range(200):
                        self.wfile.write((dev.ts + _pcr_packet(0x101, i * 0.02)) * 20)
                        time.sleep(0.02)
                except OSError:
                    pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def device():
    d = FakeDevice()
    yield d
    d.close()


def _profile(port, tuner=0, tuners=4):
    return {"type": "hdhomerun", "host": "127.0.0.1", "port": port, "tuner": tuner,
            "tuners": tuners}


# -- devices and profiles ------------------------------------------------------------

def test_model_systems():
    assert hdhomerun.model_systems("HDHR5-4DT") == ["dvb-t", "dvb-t2"]
    assert hdhomerun.model_systems("HDHR4-2DT") == ["dvb-t", "dvb-t2"]
    assert hdhomerun.model_systems("HDHR5-4DC") == ["dvb-c-a"]
    assert hdhomerun.model_systems("HDHR3-EU") == ["dvb-t", "dvb-c-a"]
    assert hdhomerun.model_systems("HDHR5-4US") == ["atsc", "dvb-c-b"]
    assert hdhomerun.model_systems("HDFX-4K") == ["atsc", "dvb-c-b"]
    assert hdhomerun.model_systems("") == [] and hdhomerun.model_systems("HDHR9-X") == []
    # the user's choice wins over the model
    assert hdhomerun.device_systems({"model": "HDHR5-4DT", "systems": ["dvb-c-a"]}) == ["dvb-c-a"]


def test_profiles_and_merge():
    s = {"hdhomerun_devices": [{"id": 1, "host": "10.0.0.5", "name": "Quatro",
                                "model": "HDHR5-4DT", "tuners": 4}],
         "satip_servers": [{"id": 1, "host": "10.0.0.6", "caps": "DVBS2-2"}]}
    profs = hdhomerun.device_profiles(s)
    assert [p["adapter"] for p in profs] == [5008, 5009, 5010, 5011]
    assert [p["tuner"] for p in profs] == [0, 1, 2, 3]
    assert profs[0]["name"] == "HDHomeRun Quatro (10.0.0.5) #1"
    assert profs[0]["systems"] == ["dvb-t", "dvb-t2"]
    assert all(tp.is_network(p) for p in profs)
    # the user's choices stay, tuners of removed devices go
    saved = [dict(profs[1], enabled=False, priority=3, label="Dach"),
             {"type": "hdhomerun", "adapter": 5100}]
    merged = hdhomerun.merge_profiles(saved, s)
    assert [(p["adapter"], p["enabled"]) for p in merged][:1] == [(5009, False)]
    assert merged[0]["label"] == "Dach" and len(merged) == 4
    # configured_profiles brings SAT>IP and HDHomeRun tuners together
    all_ = tp.configured_profiles(s, detect=lambda: [])
    assert sorted(p["type"] for p in all_) == ["hdhomerun"] * 4 + ["satip"] * 2
    # the network tuners are no hardware tuners
    assert tp.hardware_tuners(dict(s, tuners=all_), []) == ([], [])
    assert not tp.is_placeholder(dict(profs[0], present=False))


def test_stream_url_and_errors():
    p = _profile(5004, tuner=2)
    assert hdhomerun.stream_url(p, 474000) == "http://127.0.0.1:5004/tuner2/ch474000000"
    assert hdhomerun.stream_url(dict(p, host="fe80::1"), 474000).startswith("http://[fe80::1]:")
    with pytest.raises(hdhomerun.HDHomeRunError):
        hdhomerun.stream_url(p, 11494000, "dvb-s2")
    with pytest.raises(hdhomerun.HDHomeRunError):
        hdhomerun.stream_url(p, 0)
    assert hdhomerun.error_text("805 All Tuners In Use") == "all tuners are in use"
    assert hdhomerun.error_text("999", "HTTP 503") == "HTTP 503"


def test_parse_status():
    st = hdhomerun.parse_status("ch=auto:474000000 lock=t8qam64 ss=83 snq=90 seq=100 "
                                "bps=19392712 pps=0")
    assert st == {"signal": 83 * 65535 // 100, "lock": True, "snr": 90 * 65535 // 100}
    assert hdhomerun.parse_status("ch=none lock=none ss=0 snq=0 seq=0 bps=0 pps=0") == \
        {"signal": 0, "lock": False, "snr": 0}
    assert hdhomerun.parse_status("") == {}


# -- the control protocol ------------------------------------------------------------

def test_packet_round_trip_and_crc():
    long_value = b"x" * 300                            # a two-byte tag length
    raw = hdhomerun.packet(0x0004, [(3, b"/tuner0/status\0"), (4, long_value)])
    ptype, tags = hdhomerun.parse_packet(raw)
    assert ptype == 4 and tags == [(3, b"/tuner0/status\0"), (4, long_value)]
    broken = raw[:-1] + bytes([raw[-1] ^ 1])
    with pytest.raises(hdhomerun.HDHomeRunError):
        hdhomerun.parse_packet(broken)
    # the request of libhdhomerun: tuner type and the wildcard id
    ptype, tags = hdhomerun.parse_packet(hdhomerun.discover_request())
    assert ptype == 2 and tags == [(1, b"\0\0\0\1"), (2, b"\xff\xff\xff\xff")]


def _reply(device_id=0x1053ABCD, tuners=4, base="http://127.0.0.1:80"):
    return hdhomerun.packet(hdhomerun.TYPE_DISCOVER_RPY, [
        (hdhomerun.TAG_DEVICE_TYPE, struct.pack(">I", 1)),
        (hdhomerun.TAG_DEVICE_ID, struct.pack(">I", device_id)),
        (hdhomerun.TAG_TUNER_COUNT, bytes([tuners])),
        (hdhomerun.TAG_BASE_URL, base.encode())])


def test_discover_reply():
    assert hdhomerun.parse_discover_reply(_reply()) == {
        "device_id": "1053ABCD", "tuners": 4, "base_url": "http://127.0.0.1:80",
        "tuner_device": True}
    assert hdhomerun.parse_discover_reply(b"garbage") is None


def test_discover_on_localhost():
    """The broadcast, answered by a fake device on a UDP port of localhost."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    srv.settimeout(3)

    def answer():
        try:
            data, addr = srv.recvfrom(2048)
        except OSError:
            return
        if hdhomerun.parse_packet(data)[0] == hdhomerun.TYPE_DISCOVER_REQ:
            srv.sendto(_reply(tuners=2), addr)
    threading.Thread(target=answer, daemon=True).start()
    info = {"FriendlyName": "HDHomeRun DUO", "ModelNumber": "HDHR4-2DT",
            "DeviceID": "1053ABCD", "TunerCount": 2}
    try:
        found = hdhomerun.discover(timeout=1.0, address=srv.getsockname(),
                                   fetch=lambda url: json.dumps(info))
    finally:
        srv.close()
    assert found == [{"host": "127.0.0.1", "port": 5004, "name": "HDHomeRun DUO",
                      "device_id": "1053ABCD", "model": "HDHR4-2DT", "tuners": 2,
                      "systems": []}]


def test_fetch_device(device):
    dev = hdhomerun.fetch_device(f"http://127.0.0.1:{device.port}/")
    assert (dev["name"], dev["model"], dev["tuners"], dev["host"]) == \
        ("HDHomeRun CONNECT QUATRO", "HDHR5-4DT", 4, "127.0.0.1")
    assert "/discover.json" in device.requests
    with pytest.raises(hdhomerun.HDHomeRunError):
        hdhomerun.fetch_device("127.0.0.1:1")
    with pytest.raises(hdhomerun.HDHomeRunError):
        hdhomerun.fetch_device("")


def test_get_over_tcp():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _a = srv.accept()
        with conn:
            _t, tags = hdhomerun.parse_packet(conn.recv(4096))
            name = tags[0][1].rstrip(b"\0")
            value = b"ch=auto:474000000 lock=t8qam64 ss=80 snq=70 seq=100" \
                if name == b"/tuner1/status" else None
            out = [(hdhomerun.TAG_GETSET_NAME, tags[0][1])]
            out.append((hdhomerun.TAG_GETSET_VALUE, value + b"\0") if value else
                       (hdhomerun.TAG_ERROR_MESSAGE, b"ERROR: unknown getset variable\0"))
            conn.sendall(hdhomerun.packet(hdhomerun.TYPE_GETSET_RPY, out))
    threading.Thread(target=serve, daemon=True).start()
    try:
        assert hdhomerun.get("127.0.0.1", "/tuner1/status", port=port).startswith("ch=auto")
    finally:
        srv.close()


def test_status_poller_gives_up_without_control_port():
    calls = []

    def getter(host, name):
        calls.append(name)
        raise OSError("refused")
    poll = hdhomerun.StatusPoller("127.0.0.1", 1, lambda st: None, interval=0.01, getter=getter)
    poll.start()
    assert _wait(lambda: not poll._thread.is_alive())
    assert calls == ["/tuner1/status"] * 5


# -- channel search ------------------------------------------------------------------

def test_scan_finds_the_services(device):
    lines, reports, handed = [], [], []
    tps = [satip.ScanTp(Channel("T", delsys="dvb-t2", frequency=474000, bandwidth_hz=8000000))]
    chans = hdhomerun.scan(_profile(device.port), tps, root="DVB-T2", log=lines.append,
                           on_status=reports.append, on_channels=handed.append,
                           getter=lambda h, n: "ch=auto lock=t8qam64 ss=80 snq=70 seq=100")
    assert [(c.name, c.sid, c.tsid, c.delsys, c.frequency, c.video_pid, c.bandwidth_hz)
            for c in chans] == [("Das Erste", 28, 1101, "dvb-t2", 474000, 0x101, 8000000)]
    assert "/tuner0/ch474000000" in device.requests
    assert lines[-1] == "  1 services"
    assert lines[-2].startswith("Service Das Erste, provider ")
    assert handed == [chans]


def test_scan_uses_a_free_tuner_and_reports_no_signal():
    d = FakeDevice(busy={"tuner0"}, dead={538000000})
    try:
        lines = []
        tps = [satip.ScanTp(Channel("a", delsys="dvb-c-a", frequency=330000)),
               satip.ScanTp(Channel("b", delsys="dvb-c-a", frequency=538000))]
        chans = hdhomerun.scan(_profile(d.port, tuners=2), tps, log=lines.append)
        assert len(chans) == 1
        assert "/tuner1/ch330000000" in d.requests
        assert "  no signal on this frequency" in lines
    finally:
        d.close()


def test_scan_names_atsc_channels_from_the_vct():
    d = FakeDevice(ts=_atsc_ts())
    try:
        tps = [satip.ScanTp(Channel("x", delsys="atsc", frequency=503000))]
        start = time.monotonic()
        chans = hdhomerun.scan(_profile(d.port), tps, log=lambda _t: None)
        # done when PAT, VCT and PMTs are in: ATSC has no SDT to wait for
        assert time.monotonic() - start < 4
        assert [(c.name, c.vchannel, c.sid) for c in chans] == [("WABC", "7.1", 28)]
    finally:
        d.close()


LNB = {"lnb_lof1": 9750000, "lnb_lof2": 10600000, "lnb_slof": 11700000,
       "full_transponder": False}


# -- capture -------------------------------------------------------------------------

def test_capture_records_from_an_hdhomerun_tuner(device, tmp_path, monkeypatch):
    """The tuner's Capture: the frequency's stream into the timeshift segments,
    the tuner status as "stats", the whole stream so no PID filter."""
    Gst = pytest.importorskip("gi.repository.Gst")
    from gi.repository import GLib
    from lindvb import tuner
    Gst.init(None)
    monkeypatch.setattr(hdhomerun, "get",
                        lambda host, name, **kw: "ch=auto lock=t8qam64 ss=90 snq=80 seq=100")
    settings = {"timeshift_dir": str(tmp_path), "timeshift_max_mb": 256, **LNB,
                "hbbtv_enabled": False,
                "hdhomerun_devices": [{"id": 1, "host": "127.0.0.1", "port": device.port,
                                       "model": "HDHR5-4DT", "tuners": 2}]}
    prof = hdhomerun.device_profiles(settings)[1]
    ch = Channel("Das Erste", delsys="dvb-t2", frequency=474000, sid=28, pmt_pid=0x100)
    cap = tuner.Capture(ch, prof["adapter"], 0, settings, tuner=prof)
    stats, errors = [], []
    cap.connect("stats", lambda _c, st: stats.append(st))
    cap.connect("error", lambda _c, e: errors.append(e))
    cap.start()
    loop = GLib.MainLoop()
    end = time.monotonic() + 4

    def check():
        if (stats and cap.store.bounds()[1] > 0) or time.monotonic() > end:
            loop.quit()
            return False
        return True
    GLib.timeout_add(50, check)
    loop.run()
    try:
        assert not errors
        assert stats and stats[-1]["lock"]
        assert cap.store.bounds()[1] > 0
        assert cap.source_label == "HDHomeRun 127.0.0.1 tuner1"
        assert "/tuner1/ch474000000" in device.requests
        assert cap.pid_filter == "8192"
        cap.add_pid(0x200)                       # nothing to set: the whole stream comes
        assert cap.set_full_ts(True) is False
    finally:
        cap.destroy()


def test_capture_reports_a_refused_stream(tmp_path):
    pytest.importorskip("gi.repository.Gst")
    from gi.repository import GLib, Gst
    from lindvb import tuner
    Gst.init(None)
    d = FakeDevice(busy={"tuner0"})
    try:
        settings = {"timeshift_dir": str(tmp_path), "timeshift_max_mb": 256, **LNB,
                    "hbbtv_enabled": False, "stream_reconnect": False,
                    "hdhomerun_devices": [{"id": 1, "host": "127.0.0.1", "port": d.port,
                                           "tuners": 1}]}
        prof = hdhomerun.device_profiles(settings)[0]
        ch = Channel("X", delsys="dvb-t", frequency=474000, sid=28)
        cap = tuner.Capture(ch, prof["adapter"], 0, settings, tuner=prof)
        errors = []
        cap.connect("error", lambda _c, e: errors.append(e))
        cap.start()
        loop = GLib.MainLoop()
        end = time.monotonic() + 4
        GLib.timeout_add(50, lambda: (loop.quit(), False)[1]
                         if errors or time.monotonic() > end else True)
        loop.run()
        cap.destroy()
        assert errors and "the tuner is in use" in errors[0]
    finally:
        d.close()
