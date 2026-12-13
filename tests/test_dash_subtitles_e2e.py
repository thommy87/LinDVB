# SPDX-License-Identifier: GPL-2.0-or-later
"""DASH subtitles in the timeshift buffer and in recordings (stage H): a live
DASH channel with an EBU-TT-D AdaptationSet ("stpp" in fragmented MP4, as
ONE HD sends it) is read into a capture; the reader writes the cues of the
TTML samples into the buffer at the time of their picture, a TS recording
gets an .srt file and an MKV recording a text track."""

import shutil
import tempfile
import time
from pathlib import Path

import pytest

import stppmedia
import streamkit as sk

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

ELEMENTS = ("urisourcebin", "parsebin", "dashdemux2", "qtdemux", "h264parse", "aacparse",
            "mpegtsmux", "appsink", "matroskamux", "matroskademux")
SECONDS = 10            # recorded
CLOSE = 0.002           # s: the cues sit on the picture's clock to the tick


def _run(seconds, until=None):
    loop = GLib.MainLoop()
    end = time.monotonic() + seconds

    def tick():
        if time.monotonic() > end or (until is not None and until()):
            loop.quit()
            return False
        return True
    GLib.timeout_add(100, tick)
    loop.run()


@pytest.fixture
def capture(tmp_path):
    """capture(subtitles_in_buffer, relative=False) -> (channel, capture) of
    a live DASH channel whose cue "Live n" is due at its second n for 0.8 s
    (with *relative*: TTML times from the start of each sample)."""
    sk.gst(*ELEMENTS)
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    from lindvb import ipstream
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    from lindvb.tuner import Capture
    made, servers = [], []

    def make(on, relative=False):
        folder = Path(tempfile.mkdtemp(prefix="lindvb-dashsubs-"))
        stppmedia.dash_with_subtitles(folder, [(n, n + 0.8, f"Live {n}") for n in range(1, 90)],
                                      seconds=90, relative=relative, live_since=10)
        srv = sk.Server(folder)
        servers.append(srv)
        settings = dict(DEFAULTS, timeshift_dir=str(tmp_path / "buffer"), subtitles_in_buffer=on)
        ch = Channel(name="Test DASH", delsys="iptv", url=srv.url("out.mpd"))
        cap = Capture(ch, 902, 0, settings, tuner=ipstream.stream_profile(902, ch), live=True)
        cap.users.add("rec")
        cap.start()
        made.append(cap)
        _run(25, lambda: cap.store.bounds()[1] > 200_000 and (not on or cap.cue_pids))
        return ch, cap
    yield make
    for cap in made:
        cap.destroy()
    for srv in servers:
        srv.close()


def _buffer_cues(cap):
    """[(n, PTS s)] of the cues "Live n" in the buffer so far, and the PTS
    (s) of its first video PES."""
    from lindvb import cuebuffer
    from lindvb.tsclock import PTS_HZ, video_pes
    start, end = cap.store.bounds()
    from lindvb.tuner import SegmentReader
    reader = SegmentReader(cap.store, start)
    data = bytearray()
    while len(data) < end - start:
        got = reader.read(end - start - len(data))
        if not got:
            break
        data += got
    reader.close()
    data = bytes(data)
    first = video_pes(data)[0][1] / PTS_HZ
    found = cuebuffer.CueReader().feed(bytes(data))
    return [(int(t.split()[1]), a, b) for _pos, _pid, a, b, t in found], first


def _check_on_the_picture(cues, first):
    """Each cue "Live n" goes in at the picture of media second n: the same
    offset for all, and the first picture (a segment's start, an even
    second, shown after the B-frame delay of the encoder) on it."""
    assert len(cues) >= 5, cues
    offsets = {round(a - n, 3) for n, a, _b in cues}
    assert len(offsets) == 1, cues
    k = first - offsets.pop()            # the media time of the first picture
    assert 0 <= k % 2 < 0.2 and 0 <= k < 40, (k, first, cues)
    assert all(abs((b - a) - 0.8) < CLOSE for _n, a, b in cues), cues
    ns = [n for n, _a, _b in cues]
    assert ns == sorted(ns) and len(set(ns)) == len(ns), ns


@pytest.mark.parametrize("relative", [False, True])
def test_the_cues_go_into_the_buffer_at_their_picture(capture, relative):
    _ch, cap = capture(True, relative)
    assert list(cap.cue_pids) and list(cap.cue_languages.values()) == ["de"]
    _run(8)
    cues, first = _buffer_cues(cap)
    _check_on_the_picture(cues, first)
    reader = cap._net.reader
    assert reader.ttml_far == 0 and reader.cues.clock.matched > 50, reader.cues.report()


def test_switched_off_the_subtitles_stay_out(capture):
    _ch, cap = capture(False)
    assert cap.cue_pids == {} and cap._net.reader.cues is None
    _run(4)
    cues, _first = _buffer_cues(cap)
    assert cues == []


def test_recordings_get_the_subtitles(capture, tmp_path):
    from test_recsubs_e2e import _first_key_pts, _mkv_tracks, _srt

    from lindvb.recorder import Recording
    ch, cap = capture(True)
    _, start = cap.store.bounds()
    folder = tmp_path / "rec"
    recs = {fmt: Recording(folder / f"rec-{fmt}", capture=cap, start_offset=start, fmt=fmt,
                           channel=ch, extras=("subtitles",))
            for fmt in ("TS", "MKV")}
    _run(SECONDS)
    for rec in recs.values():
        rec.stop()
    _run(20, lambda: all(not r.thread.is_alive() and (r.remux is None or r.remux.finished)
                         for r in recs.values()))
    ts, mkv = recs["TS"], recs["MKV"]
    srt = ts.path.with_suffix(".srt")
    assert srt.exists(), (ts.subs.report(), sorted(p.name for p in folder.iterdir()))
    cues = _srt(srt)
    assert len(cues) >= SECONDS - 3, cues
    # each cue as far after the first key frame as in the buffer
    ts_key = _first_key_pts(ts.path)
    base = ts.subs._times.base[0] / 90000
    buf, _first = _buffer_cues(cap)
    at = {n: a for n, a, _b in buf}
    for n, a, b in cues:
        if at[n] >= base:
            assert abs(a - (at[n] - base)) < 0.002, (n, a, at[n], base)
            assert abs((b - a) - 0.8) < 0.002
    key, subs, tags = _mkv_tracks(mkv.path)
    assert list(subs) == ["subtitle_0"], (subs, mkv.remux.cue_report())
    assert tags["subtitle_0"].get(Gst.TAG_LANGUAGE_CODE) == "de", tags
    texts = [(int(t.split()[1]), a, b) for a, b, t in subs["subtitle_0"]]
    assert len(texts) >= SECONDS - 3, texts
    for n, a, _b in texts:
        if at[n] >= ts_key:
            assert abs(a - (at[n] - ts_key + key)) < 0.06, (n, a, at[n], ts_key, key)
    assert mkv.remux.cues_dropped == 0, mkv.remux.cue_report()
