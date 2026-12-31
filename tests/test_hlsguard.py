"""HLS addresses that crashed LinDVB in hlsdemux2 are read with the old
hlsdemux afterwards (issue 205)."""

import os
import subprocess
import sys

import pytest

from lindvb import hlsguard


@pytest.fixture
def guard(tmp_path, monkeypatch):
    monkeypatch.setattr(hlsguard, "_dir", lambda: tmp_path)
    hlsguard.reset()
    yield tmp_path
    hlsguard.reset()


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


URL = "http://88.212.7.14/live/test_home_uhd_tizen/playlist.m3u8"


def test_a_process_that_died_reading_a_stream_marks_it(guard):
    (guard / f"open-{_dead_pid()}").write_text(hlsguard.key(URL) + "\n")
    logged = []
    assert hlsguard.wants_legacy(URL + "?token=1", log=logged.append)
    assert logged and "old hlsdemux" in logged[0]
    assert not list(guard.glob("open-*"))           # taken over
    hlsguard.reset()
    assert hlsguard.wants_legacy(URL)               # kept between runs
    assert not hlsguard.wants_legacy("http://other/x.m3u8")


def test_a_running_process_and_a_clean_end_mark_nothing(guard):
    hlsguard.opened(URL)
    hlsguard.opened(URL)                            # live and a recording
    assert (guard / f"open-{os.getpid()}").read_text().strip() == hlsguard.key(URL)
    hlsguard.closed(URL)
    assert (guard / f"open-{os.getpid()}").exists()
    hlsguard.closed(URL)
    assert not (guard / f"open-{os.getpid()}").exists()
    hlsguard.opened(URL)
    hlsguard.closing()                              # shutting down
    assert not list(guard.glob("open-*"))
    # another LinDVB still running: its streams are not taken over
    (guard / f"open-{os.getppid()}").write_text(hlsguard.key(URL) + "\n")
    assert not hlsguard.wants_legacy(URL)


def test_old_entries_expire(guard):
    (guard / "legacy").write_text(f"1000 {hlsguard.key(URL)}\n")
    hlsguard._load(now=1000 + (hlsguard.KEEP_DAYS + 1) * 86400)
    assert not hlsguard.wants_legacy(URL)


def test_gst_reader_opens_a_crashed_stream_with_the_old_hlsdemux(guard, monkeypatch):
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    from lindvb import ipstream
    if Gst.ElementFactory.find(ipstream.LEGACY_HLS_DEMUXER) is None:
        pytest.skip("hlsdemux missing")
    (guard / f"open-{_dead_pid()}").write_text(hlsguard.key(URL) + "\n")
    r = ipstream.GstReader(URL, lambda d: None)
    r._guard_hls()
    assert r.legacy_hls and not list(guard.glob(f"open-{os.getpid()}"))
    other = ipstream.GstReader("http://127.0.0.1:1/other.m3u8", lambda d: None)
    other._guard_hls()
    assert not other.legacy_hls and (guard / f"open-{os.getpid()}").exists()
    other._unguard_hls()
    assert not (guard / f"open-{os.getpid()}").exists()
