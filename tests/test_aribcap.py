# SPDX-License-Identifier: GPL-2.0-or-later
"""ARIB closed captions of ISDB (lindvb.aribcap)."""

import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import broadcastkit as bk
import streamkit as sk

from lindvb import aribcap

ROOT = Path(__file__).resolve().parent.parent

# a Japanese caption (JIS coded, with position and size controls): "♬〜"
JAPANESE = bytes.fromhex(
    "80fff0040000004e3f00004a1f200000010c1f2000003f9b3720539b3137303b333020"
    "5f9b3632303b34383020561d619b33363b333620579b3420589b323420598a87902044"
    "90519b3137303b35303920617d7a21414ff1")


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    """The decoder library: the one in the tree or installed, else built."""
    if not aribcap.available():
        if not all(map(shutil.which, ("meson", "ninja", "g++"))):
            pytest.skip("no libaribcaption and no tools to build it")
        out = tmp_path_factory.mktemp("aribcaption")
        path = subprocess.run([ROOT / "packaging/build-aribcaption.sh", out, out / "build"],
                              check=True, capture_output=True, text=True).stdout.strip()
        import ctypes
        aribcap._lib = aribcap._declare(ctypes.CDLL(path))
    return aribcap.library()


def _packets(pid, pes, counter=0):
    out, first = b"", True
    while pes:
        part, pes = pes[:184], pes[184:]
        head = bytes([0x47, (0x40 if first else 0) | pid >> 8, pid & 0xFF])
        fill = 184 - len(part)
        if fill:
            field = b"" if fill == 1 else b"\0" + b"\xff" * (fill - 2)
            out += head + bytes([0x30 | counter % 16, fill - 1]) + field + part
        else:
            out += head + bytes([0x10 | counter % 16]) + part
        counter, first = counter + 1, False
    return out


def _pes(payload, pts):
    stamp = bytes([0x21 | (pts >> 29) & 0x0E, (pts >> 22) & 0xFF, (pts >> 14) & 0xFE | 1,
                   (pts >> 7) & 0xFF, (pts << 1) & 0xFE | 1])
    body = bytes([0x80, 0x80, 5]) + stamp + payload
    return b"\0\0\1\xbd" + len(body).to_bytes(2, "big") + body


def _tables(streams):
    pat = bytes([0, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE1, 0x00])
    pat += sk._crc32(pat).to_bytes(4, "big")
    pmt = sk._pmt_section(1, streams)
    return b"".join(_section(pid, s) for pid, s in ((0, pat), (0x100, pmt)))


def _section(pid, section):
    data = b"\0" + section
    return bytes([0x47, 0x40 | pid >> 8, pid & 0xFF, 0x10]) + data + b"\xff" * (184 - len(data))


ARIB = bytes([0xFD, 3, 0x00, 0x08, 0x3D])


def test_decoder_reads_japanese_and_brazilian_captions(library):
    assert aribcap.Decoder().decode(JAPANESE) == ("♬〜", None)
    d = aribcap.Decoder()
    assert d.decode(bk.arib_management("por", "eng")) is None
    assert (d.language(1), d.language(2)) == ("por", "eng")
    assert d.decode(bk.arib_statement("Olá, ação".encode("latin-1"))) == ("Olá, ação", None)
    assert d.decode(bk.arib_statement(b"")) == ("", None)       # the screen is cleared
    assert d.decode(b"\x80\xff\xf0\x04garbage") is None


def test_caption_streams_leaves_superimposed_text_and_other_data_out():
    pmt = SimpleNamespace(streams=[
        (0x06, 0x120, (), bytes([0x52, 1, 0x30]) + ARIB),
        (0x06, 0x121, (), bytes([0x52, 1, 0x38]) + ARIB),
        (0x06, 0x122, (), bytes([0x59, 8]) + b"deu" + bytes([0x10, 0, 1, 0, 1])),
        (0x06, 0x123, (), bytes([0x52, 1, 0x87, 0xFD, 2, 0x00, 0x12])),
        (0x0D, 0x124, (), bytes([0xFD, 2, 0x00, 0x0C]))])
    assert aribcap.caption_streams(pmt) == [(0x120, aribcap.PROFILE_A),
                                            (0x123, aribcap.PROFILE_C)]


def test_feed_finds_and_decodes_the_captions(library):
    tracks, captions = [], []
    feed = aribcap.AribFeed(1, tracks.append, lambda *c: captions.append(c))
    long = "Uma legenda comprida. " * 20                         # over several packets
    pts = (1 << 33) - 1000
    data = _tables([(0x1B, 0x101, b""), (0x06, 0x120, ARIB)]) + \
        _packets(0x120, _pes(bk.arib_management("por"), pts)) + \
        _packets(0x120, _pes(bk.arib_statement(long.encode()), pts), 1)
    for i in range(0, len(data), 100):                           # not whole packets
        feed.feed(data[i:i + 100])
    assert tracks == [[(0x120, 1, "")], [(0x120, 1, "por")]]
    (pid, number, text, when, seconds), = captions
    assert (pid, number, when, seconds) == (0x120, 1, pts, None)
    assert "".join(text.split()) == "".join(long.split())
    # another version of the PMT without them
    feed.feed(_tables([(0x1B, 0x101, b"")]))
    assert tracks[-1] == []
    assert aribcap.in_stream(data) and not aribcap.in_stream(data[:188])


def _pcr_packet(pid, pcr):
    field = (pcr << 15 | 0x7E00).to_bytes(6, "big")
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x20, 183, 0x10]) + field + b"\xff" * 176


@pytest.mark.parametrize("trailer", [0, 4, 16])
def test_captions_with_a_senseless_pts_are_due_when_they_come(library, trailer):
    """TV Globo: every caption has the PTS 1.6 s; its packets have 204 bytes."""
    captions = []
    feed = aribcap.AribFeed(1, lambda _t: None, lambda *c: captions.append(c))
    pcr = 63364 * 90000
    data = _tables([(0x1B, 0x101, b""), (0x06, 0x120, ARIB)])
    data += _packets(0x120, _pes(bk.arib_management("por"), 144000))
    for n in range(3):
        data += _pcr_packet(0x101, pcr + n * 90000)
        data += _packets(0x120, _pes(bk.arib_statement(b"Oi %d" % n), 144000), n + 1)
    data += _packets(0x120, _pes(bk.arib_statement(b"certo"), pcr + 225000), 4)
    # a trailer may look like the start of a packet
    data = b"".join(data[i:i + 188] + b"\x11\x47" * (trailer // 2)
                    for i in range(0, len(data), 188))
    for i in range(0, len(data), 1000):
        feed.feed(data[i:i + 1000])
    feed.feed(b"\x47" + b"\xff" * 400)
    assert [(c[2], c[3] - pcr) for c in captions] == [
        ("Oi 0", 0), ("Oi 1", 90000), ("Oi 2", 180000), ("certo", 225000)]


def test_caption_time_over_the_wrap_and_without_a_clock():
    wrap = aribcap.PTS_WRAP
    assert aribcap.caption_time(500, wrap - 500) == 500
    assert aribcap.caption_time(wrap - 500, 500) == wrap - 500
    assert aribcap.caption_time(None, 700) == 700
    assert aribcap.caption_time(144000, None) == 144000


def test_stream_time_goes_over_the_wrap_of_the_pts():
    wrap = aribcap.PTS_WRAP
    offset = 10 - (wrap - 90000) / 90000             # the picture at 10 s: 1 s before the wrap
    assert aribcap.stream_time(wrap - 90000, offset) == 10_000_000_000
    assert abs(aribcap.stream_time(90000, offset, 11_000_000_000) - 12_000_000_000) < 100


@pytest.mark.parametrize("source", ["file", "capture"])
def test_player_draws_the_captions_in_time(library, tmp_path, monkeypatch, source):
    """The ISDB stream with "Legenda n" at second n (odd ones)."""
    GLib, Gst = sk.gst("playbin", "tsdemux", "h264parse", "avdec_h264", "avdec_aac")
    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    if not Gtk.init_check():
        pytest.skip("no display")
    openal = Gst.ElementFactory.find("openalsink")
    openal_rank = openal.get_rank() if openal is not None else None
    if openal is not None:
        openal.set_rank(Gst.Rank.NONE)       # libopenal crashes where there is no sound device
    from lindvb import contentguide
    from lindvb.config import DEFAULTS
    from lindvb.player import Player
    from lindvb.tuner import SegmentStore
    # the player switches this on for the whole process: put it back afterwards
    monkeypatch.setattr(contentguide, "INTERNET_SUBTITLES", contentguide.INTERNET_SUBTITLES)
    folder = tmp_path / "store"
    folder.mkdir()
    path = folder / "seg00000.ts"
    channel = bk.make(path, "isdb", 12)
    player = Player(Gtk.Picture(), dict(DEFAULTS, deinterlace=False, video_decoder="software"))
    shown = []
    player.connect("caption-text",
                   lambda _p, text: shown.append((text, player._cue_position())))

    def run(seconds, until):
        loop, end = GLib.MainLoop(), time.monotonic() + seconds

        def tick():
            if time.monotonic() > end or until():
                loop.quit()
                return False
            return True
        GLib.timeout_add(20, tick)
        loop.run()
    try:
        if source == "file":
            player.play_uri(path.as_uri())
        else:
            store = SegmentStore(folder)
            capture = SimpleNamespace(store=store, channel=channel, adapter=0, pids=[],
                                      byte_rate=lambda: path.stat().st_size / 12)
            capture.add_pid = capture.pids.append
            player.play_capture(capture, 1, 0)
        run(10, lambda: any("ARIB" in t for t in player.subtitle_tracks()[0]))
        labels, cur = player.subtitle_tracks()
        assert len(labels) == 1 and cur == -1 and player.has_subtitles()
        # the track comes from the PMT: nothing reads the stream yet
        assert not player._arib_probe_id and not player._arib.wants_stream
        player.select_subtitle(0)
        assert player._arib_probe_id and player._arib.wants_stream
        assert player.subtitle_tracks()[1] == 0
        run(12, lambda: sum(bool(t) for t, _p in shown) >= 3)
        assert re.search(r"\(ARIB\)", player.subtitle_tracks()[0][0])
        texts = [(t, p) for t, p in shown if t]
        assert len(texts) >= 3
        for text, pos in texts[1:]:
            assert -0.05 <= pos / Gst.SECOND - int(text.split()[1]) < 0.4, shown
        if source == "capture":
            assert capture.pids and set(capture.pids) == {bk.ARIB_PID}
        player.select_subtitle(-1)
        assert shown[-1][0] == "" and player.subtitle_tracks()[1] == -1
        assert not player._arib_probe_id and not player._arib.wants_stream
    finally:
        player.stop()
        if openal is not None:
            openal.set_rank(openal_rank)


def test_renderer_reads_only_while_on():
    """The sixth renderer: off, nothing goes through it."""
    from lindvb import subrender, trackcatalog
    posted, texts = [], []
    r = subrender.AribRenderer(1, lambda: None, lambda: None, texts.append,
                               lambda fn, *a: posted.append((fn, a)))
    track = trackcatalog.Track(trackcatalog.SUBTITLE, subrender.ARIB,
                               origin=subrender.arib_origin(0x120, 1))
    assert r.can(track) and not r.wants_stream and not r.state().on
    r.feed(b"\x47" + bytes(187))
    assert r.state().data == 0
    assert subrender.arib_key(track.origin) == (0x120, 1)
    assert subrender.arib_key("ttx:150") is None


def test_arib_language_by_country():
    from types import SimpleNamespace as NS
    from lindvb.channelcontext import arib_language
    assert arib_language(NS(delsys="isdb-s"), {}) == "jpn"
    assert arib_language(NS(delsys="isdb-t"), {"hbbtv_country": "BRA"}) == "por"
    assert arib_language(NS(delsys="isdb-t"), {"hbbtv_country": "PER"}) == "spa"
    assert arib_language(NS(delsys="isdb-t"), {"hbbtv_country": "DEU"}) == ""
