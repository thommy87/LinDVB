"""Channel analysis: stream parsers, link budget, loudness, logs and the TS analyser."""

import json
import math
import os
import struct

import pytest

from lindvb import esparse, festats, linkbudget, loudness, sitree, streaminfo
from lindvb.analysis import ca_lines, caption_lines, service_layers, signal_sample, transponder_shares
from lindvb.channels import Channel
from lindvb.receptionlog import ReceptionLog
from lindvb.tsanalysis import NULL_PID, TsAnalyzer, pid_owners


# ---------------------------------------------------------------- a small TS writer

def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def section(tid, ext, body, version=0):
    length = 5 + len(body) + 4
    head = bytes([tid, 0xB0 | (length >> 8), length & 0xFF, ext >> 8, ext & 0xFF,
                  0xC1 | (version << 1), 0, 0])
    sec = head + body
    return sec + struct.pack(">I", crc32_mpeg(sec))


class Muxer:
    def __init__(self):
        self.cc = {}

    def packets(self, pid, payload, pusi=True, pcr=None, scrambled=0):
        out = []
        first = True
        while payload or first:
            cc = self.cc.get(pid, 0)
            self.cc[pid] = (cc + 1) & 15
            af = b""
            if pcr is not None and first:
                base = pcr
                af = bytes([7, 0x10]) + struct.pack(">IH", base >> 1, ((base & 1) << 15) | 0x7E00)
            room = 184 - len(af)
            chunk, payload = payload[:room], payload[room:]
            if len(chunk) < room:
                pad = room - len(chunk)
                if af:
                    af = bytes([af[0] + pad]) + af[1:] + b"\xff" * pad
                elif pad == 1:
                    af = b"\x00"
                else:
                    af = bytes([pad - 1, 0]) + b"\xff" * (pad - 2)
            afc = 0x30 if af else 0x10
            head = bytes([0x47, (0x40 if (pusi and first) else 0) | (pid >> 8), pid & 0xFF,
                          (scrambled << 6) | afc | cc])
            pkt = head + af + chunk
            assert len(pkt) == 188, len(pkt)
            out.append(pkt)
            first = False
        return b"".join(out)

    def psi(self, pid, sec):
        return self.packets(pid, b"\x00" + sec)


def pes(stream_id, pts, data):
    p = (0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE),
         (pts >> 7) & 0xFF, 0x01 | ((pts << 1) & 0xFE))
    head = bytes([0x80, 0x80, 5]) + bytes(p)
    length = len(head) + len(data)
    return b"\x00\x00\x01" + bytes([stream_id]) + struct.pack(">H", length) + head + data


MPA_FRAME = bytes.fromhex("fffd9404") + bytes(476)        # 160 kbit/s, 48 kHz, stereo


def build_ts(seconds=2.0, cc_error=False):
    m = Muxer()
    pat = section(0x00, 0x0001, struct.pack(">HH", 0x0101, 0xE000 | 0x100))
    lang = bytes([0x0A, 4]) + b"deu" + b"\x00"
    pmt_body = struct.pack(">HH", 0xE000 | 0x101, 0xF000) + \
        bytes([0x03]) + struct.pack(">HH", 0xE000 | 0x101, 0xF000 | len(lang)) + lang
    pmt = section(0x02, 0x0101, pmt_body)
    sdt_body = struct.pack(">HB", 1, 0xFF)
    name, prov = b"Testkanal", b"LinDVB"
    desc = bytes([0x48, 3 + len(prov) + len(name), 0x01, len(prov)]) + prov + bytes([len(name)]) + name
    sdt_body += struct.pack(">HBH", 0x0101, 0xFC, 0x8000 | len(desc)) + desc
    sdt = section(0x42, 0x0001, sdt_body)
    out = []
    frames = int(seconds / 0.024)
    for i in range(frames):
        if i % 4 == 0:
            out.append(m.psi(0, pat))
            out.append(m.psi(0x100, pmt))
            out.append(m.psi(0x11, sdt))
        pts = 90000 + i * 2160
        out.append(m.packets(0x101, pes(0xC0, pts, MPA_FRAME), pcr=pts * 300 // 300 * 300 // 300))
        if cc_error and i == frames // 2:
            m.cc[0x101] = (m.cc[0x101] + 5) & 15
        out.append(m.packets(NULL_PID, b"\xff" * 184, pusi=False))
    return b"".join(out), frames


# ---------------------------------------------------------------- elementary streams

def test_h264_sps():
    sps = bytes.fromhex("67640028acd940780227e5c04400000300040000030" "0c83c60c658")
    info = esparse.parse_h264_sps(sps)
    assert (info["width"], info["height"]) == (1920, 1080)
    assert info["profile"] == "High" and info["level"] == "4.0"
    assert info["chroma"] == "4:2:0" and not info["interlaced"]
    assert info["fps"] == 25.0


def test_audio_headers():
    ac3 = esparse.parse_audio(bytes.fromhex("0b7700001c40e100") + bytes(20))
    assert ac3["short"] == "AC-3" and ac3["nominal_bps"] == 384000
    assert ac3["layout"] == "5.1" and ac3["dialnorm"] == -31
    mpa = esparse.parse_audio(MPA_FRAME)
    assert mpa["short"] == "MP2" and mpa["nominal_bps"] == 160000 and mpa["rate"] == 48000
    aac = esparse.parse_audio(bytes.fromhex("fff150802e7ffc") + bytes(10))
    assert aac["short"] == "AAC" and aac["rate"] == 44100 and aac["channels"] == 2
    assert esparse.parse_audio(b"\x00" * 16) is None or not esparse.parse_audio(b"\x00" * 16)


def test_pes_header_reads_pts():
    sid, pts, off = esparse.pes_header(pes(0xC0, 123456, b"abc"))
    assert sid == 0xC0 and pts == 123456


# ---------------------------------------------------------------- link budget

def test_link_budget():
    assert linkbudget.normalise_fec("FEC_2_3") == "2/3"
    assert linkbudget.normalise_modulation("QAM_256") == "qam-256"
    need = linkbudget.required_cn("dvb-s2", "8psk", "2/3")
    assert 6 < need < 7.5
    assert linkbudget.margin(10, "dvb-s2", "8psk", "2/3") == pytest.approx(10 - need)
    cap = linkbudget.capacity_bps("dvb-s2", "8psk", "2/3", 22000000, pilot="on")
    assert 41e6 < cap < 44e6
    cap_t = linkbudget.capacity_bps("dvb-t", "qam64", "2/3", bandwidth_hz=8000000, guard="1/4")
    assert cap_t == pytest.approx(19.91e6, rel=0.01)
    assert linkbudget.required_cn("dvb-s2", "auto", "auto") is None


def test_signal_sample_margin():
    ch = Channel(name="X", delsys="dvb-s2", frequency=11494000, polarity="h", symbol_rate=22000,
                 modulation="8psk", fec="2/3")
    s = signal_sample({"lock": True, "signal": 50000, "snr": 40000, "unc": 3},
                      {"cnr_db": 11.0, "signal_dbm": -42.0}, {}, ch)
    assert s["lock"] and s["cnr_db"] == 11.0 and s["level_dbm"] == -42.0
    assert s["margin"] == pytest.approx(11.0 - linkbudget.required_cn("dvb-s2", "8psk", "2/3"))
    assert 0 < s["quality"] <= 1


# ---------------------------------------------------------------- loudness

def test_loudness_of_a_steady_tone():
    m = loudness.LoudnessMeter()
    for _ in range(100):              # 10 s of 0.1 s blocks
        m.feed([0.125, 0.125])
    assert m.momentary == pytest.approx(-6.71, abs=0.01)
    assert m.integrated == pytest.approx(-6.71, abs=0.01)
    assert m.loudness_range == pytest.approx(0.0, abs=0.01)


def test_k_weighting_is_unity_at_mid_frequencies():
    b, a = loudness.k_weighting(48000)
    w = 2 * math.pi * 1000 / 48000
    z = complex(math.cos(w), math.sin(w))
    gain = abs(sum(c * z ** -i for i, c in enumerate(b)) / sum(c * z ** -i for i, c in enumerate(a)))
    assert 20 * math.log10(gain) == pytest.approx(0.7, abs=0.4)


def test_loudness_jump_is_noticed():
    m = loudness.LoudnessMeter()
    for _ in range(1050):              # the reference needs 100 s of programme
        m.feed([0.002, 0.002])
    assert not m.jumps
    for _ in range(60):
        m.feed([0.1, 0.1])
    assert m.jumps and m.jumps[-1][1] > 6


# ---------------------------------------------------------------- internet streams

def test_hls_master_and_media():
    master = streaminfo.parse_hls(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1280000,RESOLUTION=1280x720,"
        "CODECS=\"avc1.4d401f,mp4a.40.2\",FRAME-RATE=50\nhd.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=640000,RESOLUTION=640x360\nsd.m3u8\n",
        "https://x.org/live/m.m3u8")
    assert master["kind"] == "master"
    assert [v["height"] for v in master["variants"]] == [360, 720]
    assert master["variants"][1]["uri"] == "https://x.org/live/hd.m3u8"
    media = streaminfo.parse_hls("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:3.84,\na.ts\n"
                                 "#EXTINF:4.0,\nb.ts\n")
    assert media["kind"] == "media" and media["segments"] == 2 and media["live"]
    assert media["avg_segment"] == pytest.approx(3.92)


PBS_MASTER = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=5313616,CODECS="avc1.640028,mp4a.40.2",RESOLUTION=1920x1080,'
    'SUBTITLES="subs"\nkviedt2-hls_1080p.m3u8\n'
    '#EXT-X-MEDIA:TYPE=SUBTITLES,NAME="English",DEFAULT=YES,LANGUAGE="eng",GROUP-ID="subs",'
    'URI="kviedt2-hls_captions.m3u8"\n')


def test_compressed_playlist_is_unpacked():
    """PBS (Amazon S3 / CloudFront) sends its playlists gzip-compressed to
    every client: the probe unpacks them, also when only the start was read."""
    import gzip
    import zlib
    body = gzip.compress(PBS_MASTER.encode())
    assert streaminfo.is_compressed(body, "gzip") and streaminfo.is_compressed(body)
    assert streaminfo.decode_body(body, "gzip").decode() == PBS_MASTER
    assert streaminfo.decode_body(body).decode() == PBS_MASTER          # magic bytes alone
    assert streaminfo.decode_body(body[:-12], "gzip").decode().startswith("#EXTM3U")
    assert streaminfo.decode_body(zlib.compress(b"#EXTM3U"), "deflate") == b"#EXTM3U"
    assert streaminfo.decode_body(b"#EXTM3U", "") == b"#EXTM3U"
    assert not streaminfo.is_compressed(b"#EXTM3U")


def test_data_master_makes_addresses_absolute():
    import base64
    base = "https://kviedt2.lls.pbs.org/kviedt2-hls.m3u8"

    def text(uri):
        assert uri.startswith("data:application/vnd.apple.mpegurl;base64,")
        return base64.b64decode(uri.split(",", 1)[1]).decode()
    master = text(streaminfo.data_master(PBS_MASTER, base))
    assert "\nhttps://kviedt2.lls.pbs.org/kviedt2-hls_1080p.m3u8\n" in master
    assert 'URI="https://kviedt2.lls.pbs.org/kviedt2-hls_captions.m3u8"' in master
    assert "RESOLUTION=1920x1080" in master
    # a media playlist becomes the only variant of a master that points at it
    media = text(streaminfo.data_master("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\na.ts\n",
                                        base))
    assert streaminfo.parse_hls(media)["variants"][0]["uri"] == base
    assert streaminfo.data_master("<html>", base) is None


def test_no_playlist_label():
    from lindvb.analysis import no_playlist
    assert no_playlist({"content_type": "application/vnd.apple.mpegurl"}) == \
        "unreadable (the server announces a playlist)"
    assert no_playlist({"content_type": "video/mp2t"}) == "none (a plain stream)"


def test_dash_manifest():
    mpd = streaminfo.parse_mpd(
        '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">'
        '<Period><AdaptationSet contentType="video"><Representation id="v" bandwidth="3000000"'
        ' width="1280" height="720" codecs="avc1.64001f"/></AdaptationSet>'
        '<AdaptationSet contentType="audio" lang="de"><Representation id="a" bandwidth="128000"/>'
        '</AdaptationSet></Period></MPD>')
    assert mpd["kind"] == "dash" and mpd["live"]
    assert {r["type"] for r in mpd["representations"]} == {"video", "audio"}


# ---------------------------------------------------------------- frontend statistics

def test_frontend_stats_decoding():
    st = festats.decode_stats({festats.DTV_STAT_CNR: (festats.FE_SCALE_DECIBEL, 12340),
                               festats.DTV_STAT_SIGNAL_STRENGTH: (festats.FE_SCALE_RELATIVE, 32768),
                               festats.DTV_STAT_ERROR_BLOCK_COUNT: (festats.FE_SCALE_COUNTER, 7),
                               festats.DTV_STAT_TOTAL_BLOCK_COUNT: (festats.FE_SCALE_COUNTER, 1000)})
    assert st["cnr_db"] == pytest.approx(12.34)
    assert st["signal_rel"] == pytest.approx(0.5, abs=0.01)
    assert st["block_errors"] == 7 and st["block_total"] == 1000
    assert festats.Frontend(99, root="/nonexistent").available is False


def test_property_struct_layout():
    import ctypes
    assert ctypes.sizeof(festats.DtvProperty) == 76
    assert ctypes.sizeof(festats.DtvProperties) == 16


# ---------------------------------------------------------------- reception log

def test_reception_log_writes_minutes(tmp_path):
    t = {"now": 1_700_000_000.0}
    log = ReceptionLog(tmp_path, clock=lambda: t["now"])
    ch = Channel(name="Das Erste", delsys="dvb-s2", frequency=11494000, polarity="h", sid=1)
    for i in range(120):
        log.feed(ch, 0.8, cnr_db=10.0 + (i % 2), unc=i // 60, lock=True)
        t["now"] += 1
    log.flush()
    rows = log.read(1, "Das Erste")
    assert len(rows) >= 2
    assert rows[0]["quality_avg"] == pytest.approx(0.8)
    assert 10.0 <= rows[0]["cnr_avg"] <= 11.0
    assert log.read(1, "Other") == []


# ---------------------------------------------------------------- the TS analyser

def test_ts_analyser_finds_the_service():
    data, frames = build_ts(2.0, cc_error=True)
    a = TsAnalyzer(sid=0x0101)
    for i in range(0, len(data), 188 * 50):
        a.feed(data[i:i + 188 * 50], i / len(data) * 2.0)
    snap = a.snapshot()
    assert snap["packets"] == len(data) // 188 and snap["sync_losses"] == 0
    assert snap["pat"] == {0x0101: 0x100}
    pmt = snap["pmt"]
    assert pmt["sid"] == 0x0101 and pmt["pcr_pid"] == 0x101
    streams = dict(pmt["streams"])
    assert streams[0x101]["kind"] == "audio" and streams[0x101]["language"] == "deu"
    es = snap["es"][0x101]
    assert es["short"] == "MP2" and es["nominal_bps"] == 160000
    assert snap["cc_errors"] == 1 and snap["pids"][0x101]["cc_errors"] == 1
    assert snap["services"][0x0101]["name"] == "Testkanal"
    assert snap["services"][0x0101]["provider"] == "LinDVB"
    assert {t["name"] for t in snap["tables"]} >= {"PAT", "PMT", "SDT actual"}
    assert "PMT" in snap["raw"]
    owners = pid_owners(snap)
    assert owners[0x100] == (0x0101, "PMT")
    assert any(kind == "cc" for _t, kind, _d in snap["events"])


def test_raw_view_tree_and_hex():
    pat = section(0x00, 0x0001, struct.pack(">HH", 0x0101, 0xE100))
    root = sitree.decode(pat)
    text = "\n".join(f"{n.label} {n.value}" for _d, n in root.walk())
    assert "PAT" in text and "0x0100" in text
    dump = sitree.hexdump(pat)
    assert dump.startswith("0000  00 B0") or dump.startswith("0000  00 b0")


def test_layers_shares_and_ca():
    pmt = {"sid": 1, "pcr_pid": 0x101, "ca": [(0x1702, 0x150)],
           "streams": [(0x101, {"kind": "video", "codec": "H.264", "ca": []}),
                       (0x102, {"kind": "audio", "codec": "AC-3", "ca": []}),
                       (0x103, {"kind": "teletext", "codec": "Teletext", "ca": []})]}
    rates = {0x101: 4e6, 0x102: 192e3, 0x103: 50e3, 0x100: 10e3, 0x150: 5e3, NULL_PID: 1e6}
    layers = service_layers(pmt, rates, 0x100)
    assert layers[0] == (0x101, 4e6, "video")
    assert layers[-1] == ("other", pytest.approx(65e3), "other")
    snap = {"pat": {1: 0x100, 2: 0x200}, "pmts": {1: pmt}, "pmt": pmt,
            "services": {1: {"name": "A", "scrambled": True}, 2: {"name": "B"}}}
    shares = transponder_shares(snap, rates)
    assert shares["services"][0]["name"] == "A" and shares["null"] == 1e6
    assert ca_lines(snap)[0][0] == 0x1702


def test_black_borders():
    pytest.importorskip("gi")
    from lindvb.player import black_borders
    w, h = 64, 48
    rows = []
    for y in range(h):
        bright = 6 <= y < h - 6
        rows.append(bytes([200 if bright else 10] * w))
    t, b, lft, r = black_borders(b"".join(rows), w, h, w)
    assert t == pytest.approx(6 / 48) and b == pytest.approx(6 / 48)
    assert lft == 0 and r == 0
    assert black_borders(bytes(w * h), w, h, w) is None


def test_report_json_is_plain(tmp_path):
    from lindvb.analysis import _plain
    out = _plain({"a": (1, 2), "b": float("inf"), "c": b"x", 3: [1.5]})
    assert json.loads(json.dumps(out)) == {"a": [1, 2], "b": None, "3": [1.5]}


@pytest.mark.skipif(not os.path.exists("/dev/null"), reason="no /dev")
def test_free_tuners_needs_a_device(monkeypatch):
    from lindvb.tuner import free_tuners

    class M:
        settings = {"adapters": [7]}
        captures = {}
    monkeypatch.delenv("LINDVB_TEST_TS", raising=False)
    assert free_tuners(M) == ([7] if os.path.exists("/dev/dvb/adapter7") else [])
    monkeypatch.setenv("LINDVB_TEST_TS", "/tmp/x.ts")
    assert free_tuners(M) == [7]


# ---------------------------------------------------------------- internet stream bit rate

def test_stream_rate_prefers_tag_then_buffer_output():
    from lindvb.analysis import stream_rate
    # internet radio: the announced 128 kbit/s, not the download burst
    assert stream_rate({"in": 1_076_000, "out": 16_000}, 128_000) == 128_000
    # no tag: what the buffer hands on to playback, not what it downloads
    assert stream_rate({"in": 1_076_000, "out": 16_000}) == 128_000
    assert stream_rate({"in": 20_000, "out": -1}) == 160_000
    assert stream_rate({}) is None and stream_rate(None) is None


# ---------------------------------------------------------------- IPTV buffer and the report

def test_capture_buffer_of_a_timeshifted_internet_channel():
    from lindvb.player import capture_buffer
    # 300 kB in the capture not yet read, 200 kB in the appsrc of 1 MB, 250 kB/s
    b = capture_buffer(1_300_000, 1_000_000, 200_000, 1_000_000, 250_000)
    assert b["percent"] == 50 and b["left_ms"] == 2000 and b["ahead_bytes"] == 500_000
    # far behind live (timeshift): full
    assert capture_buffer(90_000_000, 1_000_000, 0, 1_000_000, 250_000)["percent"] == 100
    # the appsrc ran dry at the live end
    assert capture_buffer(1_000_000, 1_000_000, 0, 1_000_000, 250_000)["percent"] == 0
    assert "left_ms" not in capture_buffer(10, 0, 0, 100, 0)


def _report_session(kind, state, channel):
    import functools
    import time
    import types
    from collections import deque

    from lindvb.analysis import AnalysisSession
    s = types.SimpleNamespace(kind=kind, state=state, status=state.get("status", "player"),
                              channel=channel, window_seconds=300, tuning={}, capture=None, transponder=None,
                              player=None, events=deque(), started=time.time(),
                              app=types.SimpleNamespace(epg=None),
                              history=deque([{"t": time.time(), "total": 4e6, "quality": 1.0,
                                              "buffer": 80, "download": 9e6}]))
    for name in ("stats", "window_history", "summary", "report_dict", "report_sections",
                 "report_text"):
        setattr(s, name, functools.partial(getattr(AnalysisSession, name), s))
    return s


def test_report_of_an_internet_channel_has_the_internet_stream():
    from lindvb.analysis import report_json
    ch = Channel(name="arte", delsys="iptv", url="https://example.org/live/playlist.m3u8")
    probe = {"protocol": "HTTPS", "status": 200, "content_type": "application/x-mpegURL",
             "latency": 0.067, "server": "nginx", "download_bps": 12e6,
             "playlist": {"kind": "master", "live": True,
                          "variants": [{"bandwidth": 5_000_000, "width": 1280, "height": 720,
                                        "fps": 25.0, "codecs": "avc1.4d401f,mp4a.40.2"}],
                          "media": [{"type": "AUDIO", "language": "de", "name": "Deutsch"}],
                          "media_playlist": {"segments": 10, "avg_segment": 5.0, "target": 6,
                                             "container": "MPEG-TS", "live": True}}}
    state = {"kind": "iptv", "status": "background", "on_screen": False,
             "iptv": {"probe": probe}, "signal": {"quality": 1.0}}
    s = _report_session("iptv", state, ch)
    text = s.report_text()
    assert "Internet stream\n---------------" in text
    for line in ("Address: https://example.org/live/playlist.m3u8", "Protocol: HTTPS",
                 "HTTP status: 200", "Server: nginx", "Content type: application/x-mpegURL",
                 "Response time: 67 ms", "Download speed: 12.00 Mbit/s",
                 "Playlist: HLS with 1 variants · live",
                 "Segments: 10 segments of Ø 5.0 s (target 6 s) · MPEG-TS",
                 "Buffer: only for the channel on screen", "Stream: now 4.00 Mbit/s"):
        assert line in text, line
    assert "1280 × 720" in text and "avc1.4d401f" in text           # the variants
    assert "audio de Deutsch" in text                                # renditions
    for heading in ("Video", "Audio tracks", "Stream health", "Encryption", "Tables"):
        assert f"\n{heading}\n" in text, heading
    assert "Signal\n" not in text and "Reception\n" not in text
    d = json.loads(report_json(s))
    assert d["sections"][1]["title"] == "Internet stream"


def test_report_of_a_dvb_channel_has_signal_and_reception():
    ch = Channel(name="Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h",
                 symbol_rate=22000, sid=10301)
    state = {"kind": "dvb", "status": "live", "on_screen": True,
             "signal": {"quality": 0.9, "cnr_db": 12.5, "margin": 4.0, "lock": True,
                        "status": {"lock": True}}}
    text = _report_session("dvb", state, ch).report_text()
    assert "\nSignal\n" in text and "C/N: 12.5 dB" in text and "Margin: +4.0 dB" in text
    assert "\nReception\n" in text and "Frequency: 11494 MHz H" in text and "Symbol rate: 22000 kBd" in text
    assert "Internet stream" not in text


def test_caption_lines():
    """The channel analysis tells "sends nothing" from "draws nothing"."""
    assert caption_lines(None) == []
    assert caption_lines({"seen": False}) == ["Closed captions in the video: none so far."]
    lines = caption_lines({"seen": True, "buffers": 900, "xds": 24,
                           "608": {1: (2400, 1200), 2: (40, 0)}, "708": {1: (3000, 0)}})
    assert lines == [
        "Closed captions in the video (900 frames with caption data):",
        "   CEA-608 field 1 (CC1/CC2): 2.4 kB, 1200 characters of text",
        "   CEA-608 field 2 (CC3/CC4): 40 B, no text, only commands",
        "   CEA-708 service 1: 3.0 kB, no text, only commands",
        "   XDS programme data: 24 B"]
    assert caption_lines({"seen": True, "buffers": 30, "608": {}, "708": {}})[1:] == [
        "   only padding, no captions"]


# ---------------------------------------------------------------- where the channel and its guide come from

def test_playlist_rows_name_the_imported_list_without_its_password():
    from lindvb.analysis import playlist_rows
    loc = "http://iptv.example:8080/get.php?username=me&password=secret&type=m3u_plus"
    settings = {"iptv_sources": [
        {"kind": "url", "location": "https://lists.example/de.m3u?token=abc", "root": "Free TV"},
        {"kind": "xtream", "location": loc, "root": "My provider"}]}
    ch = Channel(name="arte", delsys="iptv", url="http://x/1.ts", root="My provider",
                 category="Documentary", also_in=["Free TV"])
    rows = dict(playlist_rows(ch, settings))
    assert rows["IPTV list"] == "My provider (Xtream Codes)"
    assert rows["List address"] == "iptv.example:8080 (me)"
    assert rows["Also in"] == "Free TV" and rows["Group"] == "Documentary"
    ch.root = "Free TV"
    rows = dict(playlist_rows(ch, settings))
    assert rows["IPTV list"] == "Free TV (M3U playlist)"
    assert rows["List address"] == "https://lists.example/de.m3u?token=***"
    ch.root = "Opened by hand"
    assert dict(playlist_rows(ch, settings))["IPTV list"] == "Opened by hand · not an imported list"
    dvb = Channel(name="Das Erste HD", root="Astra 19.2°E", category="ARD")
    assert playlist_rows(dvb, {}) == [("Channel list", "Astra 19.2°E"), ("Provider", "ARD")]
    dvbi = Channel(name="ZDF", delsys="iptv", url="http://x/zdf.mpd", dvbi_id="tag:zdf")
    rows = dict(playlist_rows(dvbi, {"dvbi_list_name": "Germany",
                                     "dvbi_list_url": "https://dvbi.example/de.xml"}))
    assert rows == {"DVB-I list": "Germany",
                    "List address": "https://dvbi.example/de.xml"}


def test_safe_url_hides_passwords():
    from lindvb.analysis import safe_url
    assert safe_url("http://u:pw@h.example/get.php?username=a&password=b&type=ts") == \
        "http://u:***@h.example/get.php?username=a&password=***&type=ts"
    assert safe_url("https://h.example/epg.xml.gz") == "https://h.example/epg.xml.gz"
    assert safe_url("") == ""


def test_epg_origin_names_the_source_of_the_programme_on_air():
    import time

    from lindvb.analysis import epg_origin
    from lindvb.epg import EPGStore, Event
    now = int(time.time())
    ch = Channel(name="arte", delsys="iptv", url="http://x/arte.ts", xmltv_id="arte.de")
    store = EPGStore(persist=False)
    store.linker = lambda: {ch.epg_key: ch.epg_links}
    store.add_many("xmltv:arte.de", [Event(now - 600, 3600, "Doku"),
                                     Event(now + 3000, 3600, "Film")], source="xmltv")
    settings = {"xmltv_sources": [{"kind": "url", "location": "https://epg.example/de.xml.gz",
                                   "name": "de (epg.example)"},
                                  {"kind": "url", "location": "https://other.example/x.xml"}]}
    by_source = {"https://epg.example/de.xml.gz": {"arte.de": ["arte"]},
                 "https://other.example/x.xml": {"zdf.de": ["ZDF"]}}
    o = epg_origin(ch, store, settings, by_source)
    assert o["now"] == "xmltv" and o["sources"] == [("xmltv", 2)]
    rows = dict(o["rows"])
    assert rows["Programme now from"] == "XMLTV (internet)" and rows["Priority"] == "automatic"
    [row] = o["table"]["rows"]
    assert row[0] == "XMLTV (internet)" and row[1] == "2"
    assert "guide channel arte.de" in row[3] and "matched automatically" in row[3]
    assert "de (epg.example) (https://epg.example/de.xml.gz)" in row[3]
    assert "other.example" not in row[3]
    # an internet channel without a matched guide says so
    o = epg_origin(Channel(name="x", delsys="iptv", url="http://x/y.ts"), store, {}, {})
    assert o["now"] is None and o["table"] is None
    assert any("No XMLTV guide channel" in line for line in o["lines"])
    # a DVB channel expects the broadcast EIT
    dvb = Channel(name="Das Erste HD", sid=28106, tsid=1019, onid=1)
    o = epg_origin(dvb, store, {}, {})
    assert o["table"]["rows"] == [["Broadcast (EIT)", "0", "–", "ONID 1 · TSID 1019 · SID 28106"]]


def test_report_names_the_playlist_and_the_guide_sources():
    ch = Channel(name="arte", delsys="iptv", url="https://example.org/live/playlist.m3u8",
                 root="Free TV")
    state = {"kind": "iptv", "status": "background", "on_screen": False, "iptv": {},
             "signal": {"quality": 1.0}}
    s = _report_session("iptv", state, ch)
    s.app.settings = {"iptv_sources": [{"kind": "file", "location": "/home/me/free.m3u",
                                        "root": "Free TV"}]}
    text = s.report_text()
    assert "IPTV list: Free TV (M3U file)" in text and "List address: /home/me/free.m3u" in text
    assert "\nProgramme guide sources\n" in text and "No XMLTV guide channel" in text


def test_dry_step_waits_for_a_reserve():
    """Issue 205: an internet stream that comes in slower than it plays ran
    dry and the sound was lost; playback waits until DRY_RESUME_SECONDS of
    the stream lie ready again."""
    from lindvb.player import DRY_EMPTY_BYTES, dry_step
    rate = 500_000                                   # 4 Mbit/s
    assert dry_step(False, 2 * rate, rate) == (False, 100)
    assert dry_step(False, DRY_EMPTY_BYTES + 1, rate) == (False, 100)
    holding, pct = dry_step(False, 0, rate)          # ran dry: wait
    assert holding and pct == 0
    holding, pct = dry_step(True, rate, rate)        # 1 s of 3 s there
    assert holding and pct == 33
    assert dry_step(True, 3 * rate, rate) == (False, 100)
    assert dry_step(True, 10, 0) == (False, 100)     # no rate known: no waiting


def test_look_dry_pauses_and_goes_on(monkeypatch):
    import types
    pytest.importorskip("gi")
    from lindvb import player as player_mod
    states, emitted = [], []
    bounds = [0, 1_000_000]
    feeder = types.SimpleNamespace(
        reader=types.SimpleNamespace(offset=1_000_000),
        appsrc=types.SimpleNamespace(get_property=lambda _n: 0))
    capture = types.SimpleNamespace(store=types.SimpleNamespace(bounds=lambda: tuple(bounds)),
                                    byte_rate=lambda: 100_000)
    p = types.SimpleNamespace(
        _token=1, playbin=types.SimpleNamespace(set_state=states.append), capture=capture,
        paused=False, _played=True, plays_stream_capture=lambda: True, feeder=feeder,
        _dry_since=None, rebuffers=0, _delay=0.0, _admix=None,
        _dry_reserve=player_mod.DRY_RESUME_SECONDS, _dry_went_on=None, _dry_capture=None,
        emit=lambda *a: emitted.append(a))
    p._hold_for_data = lambda hold, ahead=0: player_mod.Player._hold_for_data(p, hold, ahead)
    look = lambda: player_mod.Player._look_dry(p, 1)  # noqa: E731
    assert look() and p._dry_since is not None and p.rebuffers == 1
    assert states[-1] == player_mod.Gst.State.PAUSED
    bounds[1] += 150_000                              # 1.5 s of 3 s came
    assert look() and p._dry_since is not None and emitted[-1] == ("buffering", 50)
    bounds[1] += 150_000
    assert look() and p._dry_since is None and states[-1] == player_mod.Gst.State.PLAYING
    assert emitted[-1] == ("buffering", 100) and p._delay >= 0.0
    # dry again right away: now it waits for 6 s
    p.feeder.reader.offset = bounds[1]
    assert look() and p._dry_since is not None and p._dry_reserve == 6.0
    bounds[1] += 300_000                              # 3 s: not enough now
    assert look() and p._dry_since is not None and emitted[-1] == ("buffering", 50)
    bounds[1] += 300_000
    assert look() and p._dry_since is None
    assert not player_mod.Player._look_dry(p, 2)      # another channel: the timer ends


def test_dry_reserve_grows_on_a_line_too_slow_and_shrinks_again():
    """Issue 205: Home 4K ran dry every 15 s and waited 3 s each time; the
    reserve doubles while it keeps running dry, and is back to 3 s once the
    stream kept up for a while."""
    from lindvb.player import DRY_RESUME_MAX, DRY_RESUME_SECONDS, dry_reserve
    r = dry_reserve(DRY_RESUME_SECONDS, None)
    assert r == DRY_RESUME_SECONDS
    for want in (6, 12, 24, 24):
        r = dry_reserve(r, 15.0)
        assert r == want
    assert r == DRY_RESUME_MAX
    assert dry_reserve(r, 90.0) == r                  # in between: kept
    assert dry_reserve(r, 300.0) == DRY_RESUME_SECONDS
