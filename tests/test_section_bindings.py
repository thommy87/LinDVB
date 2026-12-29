"""EIT / PAT sections from GStreamer and dvbsrc's signal figures (the DVB-C crash).

A Digital Devices DVB-C card (Sony CXD2837ER) made LinDVB abort right after
tuning with "free(): double free detected in tcache 2": reading the genre of
an EIT event with GstMpegtsDescriptor.parse_dvb_content() from Python frees
its items twice. The sections are now read from their raw bytes.
"""

import os
import subprocess
import sys
import textwrap
import time
import types
from pathlib import Path

import pytest

from lindvb import directtune, feasync, festats
from lindvb.epg import parse_eit_section
from lindvb.epgsources import mpeg_crc
from tests.test_epgsources import START, _eit, _short

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gst", "1.0")
    gi.require_version("GstMpegts", "1.0")
    from gi.repository import Gst, GstMpegts
    Gst.init(None)
    GstMpegts.initialize()
except (ImportError, ValueError):
    pytest.skip("GStreamer's MPEG-TS library (GstMpegts) is missing", allow_module_level=True)

from lindvb import tuner  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONTENT = bytes([0x54, 6, 0x10, 0x00, 0x23, 0x00, 0xB1, 0x00])   # movie, show, b/w
EXTENDED = bytes([0x4E, 15, 0x00]) + b"deu" + bytes([0, 9]) + b"Ein Krimi"


def _section(raw, pid=0x12):
    return GstMpegts.Section.new(pid, raw)


def _das_erste_eit():
    return _eit(28106, 1101, [(7, START, 5400, [_short("deu", "Tatort", "Der Fall"),
                                                EXTENDED, CONTENT])], table_id=0x4E)


def test_eit_section_with_genre():
    key, events = parse_eit_section(_section(_das_erste_eit()), GstMpegts, "deu")
    assert key == "1101:28106"
    ev, = events
    assert (ev.title, ev.subtitle, ev.start, ev.duration) == ("Tatort", "Der Fall", START, 5400)
    assert ev.description == "Ein Krimi"
    assert ev.genre and ev.bw


def test_other_sections_are_not_eit():
    pat = _pat(1101, [(0, 0x10), (28106, 0x100)])
    assert parse_eit_section(_section(pat, 0), GstMpegts) is None


def test_eit_sections_do_not_corrupt_the_heap():
    """Many EIT sections with genres, in a process of its own: before the fix
    glibc aborted it (double free) within the first few sections."""
    script = textwrap.dedent(f"""
        import sys
        sys.path[:0] = [{str(ROOT)!r}]
        import gi
        gi.require_version("Gst", "1.0"); gi.require_version("GstMpegts", "1.0")
        from gi.repository import Gst, GstMpegts
        Gst.init(None); GstMpegts.initialize()
        from lindvb.epg import parse_eit_section
        from tests.test_section_bindings import _das_erste_eit
        raw = _das_erste_eit()
        for _ in range(500):
            key, events = parse_eit_section(GstMpegts.Section.new(0x12, raw), GstMpegts, "")
            assert events[0].genre
        print("ok")
    """)
    env = dict(os.environ, PYTHONMALLOC="malloc", MALLOC_CHECK_="3", MALLOC_PERTURB_="165")
    res = subprocess.run([sys.executable, "-c", script], env=env, cwd=ROOT,
                         capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "ok" in res.stdout, res.stderr[-2000:]


def _pat(tsid, programs):
    loop = b"".join(bytes([n >> 8, n & 0xFF, 0xE0 | (pid >> 8), pid & 0xFF])
                    for n, pid in programs)
    length = 5 + len(loop) + 4
    sec = bytes([0x00, 0xB0 | (length >> 8), length & 0xFF, tsid >> 8, tsid & 0xFF,
                 0xC1, 0, 0]) + loop
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def test_pat_programs():
    raw = _pat(1101, [(0, 0x10), (28106, 0x100), (28107, 0x1FFF)])
    assert tuner.pat_programs(raw) == [(0, 0x10), (28106, 0x100), (28107, 0x1FFF)]
    assert tuner.pat_programs(_section(raw, 0).get_data().get_data()) == \
        tuner.pat_programs(raw)
    assert tuner.pat_programs(b"\x42" + raw[1:]) == []
    assert tuner.pat_programs(raw[:6]) == []


# -- dvbsrc's dvb-frontend-stats messages ---------------------------------------

def _stats(lock, signal=0x7FFF0000, snr=-5):
    """A message as dvbsrc posts it; without v3 statistics the figures are garbage."""
    return Gst.Structure.new_from_string(
        f"dvb-frontend-stats, status=(int){0x1F if lock else 0x03}, signal=(int){signal}, "
        f"snr=(int){snr}, ber=(int)-1, unc=(int)987654, lock=(boolean){str(lock).lower()}")


class FakeFrontend:
    def __init__(self, v3=True, available=True):
        self.v3, self.available, self.closed = v3, available, False

    def v3_refused(self):
        if self.v3 is True:
            return set()
        return {"signal", "snr", "ber", "unc"} if self.v3 is False else set(self.v3)

    def read(self):
        return {"signal_dbm": -37.0, "cnr_db": 38.0, "post_errors": 0, "post_total": 10 ** 6,
                "post_ber": 0.0, "block_errors": 0, "status": {"lock": True}}

    def close(self):
        self.closed = True

    def poller(self, interval, read=None):
        return feasync.Poller(read or self.read, interval, close=self.close)


def _capture(monkeypatch, fe, clock):
    monkeypatch.setattr(festats, "Frontend", lambda _a, _f: fe)
    monkeypatch.setattr(tuner.time, "monotonic", lambda: clock[0])
    cap = types.SimpleNamespace(adapter=0, frontend=0, _stats_at=0.0, _stats_lock=None,
                                _v5_fe=None, _v3_refused=set())
    cap._v5_stats = types.MethodType(tuner.Capture._v5_stats, cap)

    def stats(s):
        """The figures once the frontend thread has read the v5 statistics
        (the first message starts it and gets dvbsrc's own figures)."""
        st = tuner.Capture._frontend_stats(cap, s)
        poller = cap._v5_fe
        if poller:
            deadline = time.time() + 5
            while poller.updated is None and poller.active and time.time() < deadline:
                time.sleep(0.01)
            clock[0] += tuner.STATS_INTERVAL
            st = tuner.Capture._frontend_stats(cap, s)
        return st
    return stats, cap


def test_stats_without_v3_come_from_the_v5_statistics(monkeypatch):
    fe = FakeFrontend(v3=False)
    clock = [100.0]
    stats, cap = _capture(monkeypatch, fe, clock)
    st = stats(_stats(True))
    assert st["lock"] is True and st["status"] == 0x1F
    assert st == dict(st, **directtune.dvb_stats(fe.read()), status=0x1F)
    assert st["unc"] == 0 and 0 < st["signal"] <= 65535 and st["snr"] == 65535
    assert cap._v5_fe.active
    cap._v5_fe.stop()                                 # the thread closes the frontend
    assert cap._v5_fe.ended.wait(5) and fe.closed


def test_stats_with_v3_and_no_frontend_stay_as_dvbsrc_reports_them(monkeypatch):
    fe = FakeFrontend(v3=True, available=False)
    clock = [100.0]
    stats, cap = _capture(monkeypatch, fe, clock)
    st = stats(_stats(True, signal=40000, snr=30000))
    assert (st["signal"], st["snr"], st["unc"]) == (40000, 30000, 987654)
    assert fe.closed and cap._v5_fe is False


def test_signal_and_snr_come_from_v5_where_the_driver_names_the_scale(monkeypatch):
    """The Cinergy S2 (M88DS3103) answers the v3 SNR in 0.1 dB steps (120 for
    12 dB: "SNR 0 %") and refuses the uncorrected blocks; its v5 statistics
    give the CNR in dB and the signal in dBm."""
    fe = FakeFrontend(v3={"unc"})
    clock = [100.0]
    stats, cap = _capture(monkeypatch, fe, clock)
    st = stats(_stats(True, signal=40000, snr=120))
    v5 = directtune.dvb_stats(fe.read())
    assert st["signal"] == v5["signal"] and st["snr"] == v5["snr"] == 65535
    assert st["unc"] == v5["unc"] == 0                # refused in v3
    assert st["ber"] == -1                            # v3 answered, v5 has no BER figure
    assert set(st["scaled"]) == {"signal", "snr"}
    assert cap._v5_fe.active and cap._v3_refused == {"unc"}
    cap._v5_fe.stop()


def test_v3_figures_stay_when_v5_has_none(monkeypatch):
    fe = FakeFrontend(v3=True)
    fe.read = lambda: {"status": {"lock": True}}      # an old driver: no v5 statistics
    clock = [100.0]
    stats, _cap = _capture(monkeypatch, fe, clock)
    st = stats(_stats(True, signal=40000, snr=120))
    assert (st["signal"], st["snr"]) == (40000, 120) and not st["scaled"]


def test_v3_refused_names_each_figure(monkeypatch):
    fe = festats.Frontend(0, 0, root="/nonexistent")
    assert fe.v3_refused() == set()                   # no device: nothing to say
    fe.fd = 99

    def ioctl(_fd, req, _buf):
        if req in (festats.FE_READ_SNR, festats.FE_READ_UNCORRECTED_BLOCKS):
            raise OSError(524, "Unknown error 524")
        if req == festats.FE_READ_BER:
            raise OSError(5, "EIO")                   # a passing hiccup
        return 0
    monkeypatch.setattr(festats.fcntl, "ioctl", ioctl)
    assert fe.v3_refused() == {"snr", "unc"}
    fe.fd = None


def test_stats_storm_is_throttled(monkeypatch):
    """dvbsrc posts dozens of messages within milliseconds while tuning."""
    clock = [100.0]
    _settled, cap = _capture(monkeypatch, FakeFrontend(v3=False), clock)

    def stats(s):
        return tuner.Capture._frontend_stats(cap, s)
    assert stats(_stats(False)) is not None
    passed = 0
    for _ in range(30):
        clock[0] += 0.001
        passed += stats(_stats(False)) is not None
    assert passed == 0
    clock[0] += 0.001
    assert stats(_stats(True))["lock"] is True          # the lock comes: at once
    clock[0] += tuner.STATS_INTERVAL
    assert stats(_stats(True)) is not None
    cap._v5_fe.stop()


def test_v3_stats_supported(monkeypatch):
    fe = festats.Frontend(0, 0, root="/nonexistent")
    assert fe.v3_stats_supported()                       # no device: nothing to say
    fe.fd = 99

    def refuse(errno):
        def ioctl(_fd, _req, _buf):
            raise OSError(errno, os.strerror(errno))
        return ioctl
    monkeypatch.setattr(festats.fcntl, "ioctl", refuse(524))
    assert not fe.v3_stats_supported()
    monkeypatch.setattr(festats.fcntl, "ioctl", refuse(5))   # EIO: a passing hiccup
    assert fe.v3_stats_supported()
    monkeypatch.setattr(festats.fcntl, "ioctl", lambda *_a: 0)
    assert fe.v3_stats_supported()
    fe.fd = None


def _ext(num, last, lang, text):
    body = bytes([(num << 4) | last]) + lang.encode() + bytes([0, len(text)]) + text
    return bytes([0x4E, len(body)]) + body


def test_description_split_over_extended_descriptors():
    """Broadcasters cut the text anywhere, also right next to a space: the
    pieces are joined as sent (as GStreamer's parser did before)."""
    sec = _eit(1, 2, [(1, START, 600, [_short("deu", "Film", ""),
                                       _ext(1, 2, "deu", b"\x05und zwei \xfc"),
                                       _ext(0, 2, "deu", b"\x05Teil eins "),
                                       _ext(2, 2, "deu", b"nd drei  ")])])
    ev, = parse_eit_section(_section(sec), GstMpegts, "deu")[1]
    assert ev.description == "Teil eins und zwei ünd drei"


def test_undefined_start_time_is_skipped():
    sec = bytearray(_eit(1, 2, [(1, START, 600, [_short("deu", "NVOD", "")])]))
    sec[16:21] = b"\xff" * 5                 # start_time of the first event
    sec[-4:] = mpeg_crc(bytes(sec[:-4])).to_bytes(4, "big")
    assert parse_eit_section(_section(bytes(sec)), GstMpegts)[1] == []


def test_capture_collects_repeated_eit_of_a_busy_carousel(tmp_path, monkeypatch):
    """DVB-C with the full schedule of the network on PID 0x12: the sections
    of several TS packets repeat. tsparse skips the first packet of a section
    it has seen and reads the following packets' payload (event texts) as new
    sections, so the tuned transport stream's guide never came together and
    keys like 25970:... ("er") appeared. The capture reassembles the EIT itself."""
    from lindvb import timeshift
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    from tests.test_epgsources import _long_eit, _packetize
    pf = _long_eit(10301, 10002, 0x4E, 2)
    sched = _long_eit(10301, 10002, 0x50, 3)
    other = _long_eit(20001, 10005, 0x6E, 2)
    later = _long_eit(10302, 10002, 0x50, 3)
    ts = tmp_path / "eit.ts"
    ts.write_bytes(_packetize([pf, sched, other] * 3 + [pf, later, other]))
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    monkeypatch.setenv("LINDVB_TEST_TS", str(ts))
    settings = dict(DEFAULTS, timeshift_dir=str(tmp_path / "ts"), timeshift_mode="off")
    ch = Channel("Das Erste HD", delsys="dvb-c", frequency=386000, sid=10301, tsid=10002,
                 onid=61441, pmt_pid=0x100)
    cap = tuner.Capture(ch, 0, 0, settings)
    from gi.repository import GLib
    keys = []
    cap.connect("eit", lambda _c, key, evs: keys.append((key, len(evs))))
    loop = GLib.MainLoop()
    bus = cap.pipeline.get_bus()
    bus.connect("message::eos", lambda *_a: GLib.idle_add(loop.quit))
    GLib.timeout_add(10000, loop.quit)
    cap.start()
    loop.run()
    cap.destroy()
    # the main loop gets the sections in batches, a service's events together
    got = {}
    for key, n in keys:
        got[key] = got.get(key, 0) + n
    assert got == {"10002:10301": 5, "10005:20001": 2, "10002:10302": 3}
