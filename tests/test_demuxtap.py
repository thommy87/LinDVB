# SPDX-License-Identifier: GPL-2.0-or-later
"""Reading a local tuner's stream in large chunks from a demux filter of
LinDVB's own (lindvb.demuxtap): dvbsrc read about 1,500 times a second
1.2 KB each from a USB tuner and its thread used 22 % of a core (Alex,
28.12.2026). dvbsrc still tunes; the tap is left out where the kernel
refuses it."""

import errno
import os
import threading

import pytest

from lindvb import demuxtap
from lindvb.directtune import ALL_PIDS, DMX_SET_BUFFER_SIZE, DMX_SET_PES_FILTER


class FakeDemux:
    def __init__(self, refuse=None):
        self.calls, self.opened, self.closed = [], [], []
        self.refuse = refuse

    def open(self, path, flags):
        self.opened.append(path)
        return 42

    def ioctl(self, fd, req, arg):
        if req == self.refuse:
            raise OSError(errno.EINVAL, "Invalid argument")
        if req == DMX_SET_PES_FILTER:
            self.calls.append(("filter", arg.pid, arg.output))
        elif req in (demuxtap.DMX_ADD_PID, demuxtap.DMX_REMOVE_PID):
            self.calls.append(("add" if req == demuxtap.DMX_ADD_PID else "remove", arg.value))
        elif req == DMX_SET_BUFFER_SIZE:
            self.calls.append(("buffer", arg))
        elif req == demuxtap.DMX_STOP:
            self.calls.append(("stop",))

    def tap(self):
        return demuxtap.DemuxTap(1, 0, opener=self.open, closer=self.closed.append,
                                 ioctl=self.ioctl)


def test_one_filter_passes_all_pids_in_order():
    dev = FakeDemux()
    tap = dev.tap()
    tap.open("0:17:18:101:1001")
    assert dev.opened == ["/dev/dvb/adapter1/demux0"]
    assert dev.calls[0] == ("buffer", demuxtap.BUFFER)       # before the filter starts
    assert dev.calls[1] == ("filter", 0, demuxtap.DMX_OUT_TSDEMUX_TAP)
    assert dev.calls[2:] == [("add", 17), ("add", 18), ("add", 101), ("add", 1001)]
    assert tap.pids == {0, 17, 18, 101, 1001}


def test_pids_change_while_it_reads():
    dev = FakeDemux()
    tap = dev.tap()
    tap.open("0:17")
    dev.calls.clear()
    tap.set_pids("0:17:300")                 # the AIT of HbbTV joins
    assert dev.calls == [("add", 300)]
    dev.calls.clear()
    tap.set_pids("0:300")
    assert dev.calls == [("remove", 17)]
    dev.calls.clear()
    tap.set_pids("8192")                     # the whole transponder: a filter of its own
    assert dev.calls == [("stop",), ("filter", ALL_PIDS, demuxtap.DMX_OUT_TSDEMUX_TAP)]
    dev.calls.clear()
    tap.set_pids("0:300")
    assert dev.calls == [("stop",), ("filter", 0, demuxtap.DMX_OUT_TSDEMUX_TAP), ("add", 300)]
    tap.close()
    assert dev.closed == [42] and tap.fd is None


@pytest.mark.parametrize("refused", [demuxtap.DMX_ADD_PID, DMX_SET_BUFFER_SIZE])
def test_a_kernel_that_refuses_it_leaves_the_reading_to_dvbsrc(refused):
    dev = FakeDemux(refuse=refused)
    tap = dev.tap()
    with pytest.raises(OSError):
        tap.open("0:17:18")
    assert dev.closed == [42] and tap.fd is None


def test_it_waits_after_a_read_so_the_next_one_takes_more():
    r, w = os.pipe()
    os.write(w, b"\x47" * 188 * 7)
    got, pauses = [], []
    tap = demuxtap.DemuxTap(1, opener=lambda p, f: r, closer=lambda fd: None,
                            ioctl=lambda fd, req, arg: None)
    tap.open("0")

    def sleep(s):
        pauses.append(s)
        tap.close()                          # the capture stops
    tap._sleep = sleep
    t = threading.Thread(target=tap.read_loop, args=(got.append,))
    t.start()
    t.join(5)
    os.close(r)
    os.close(w)
    assert not t.is_alive()
    assert got == [b"\x47" * 188 * 7] and pauses == [demuxtap.PAUSE]


def test_capture_lets_dvbsrc_tune_and_reads_through_the_tap(monkeypatch):
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    if Gst.ElementFactory.find("dvbsrc") is None:
        pytest.skip("dvbsrc missing")
    from lindvb import tuner
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    opened = []

    class Tap:
        def __init__(self, adapter, frontend):
            self.pids = None

        def open(self, pids):
            opened.append(pids)

        def close(self):
            pass

    monkeypatch.setattr(tuner.demuxtap, "DemuxTap", Tap)
    monkeypatch.setenv(tuner.TAP_ENV, "tap")
    ch = Channel("Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h",
                 symbol_rate=22000, sid=10301, pmt_pid=5100, video_pid=5101, audio_pids=[5102])
    cap = tuner.Capture(ch, 0, 0, dict(DEFAULTS), live=True)
    try:
        src = cap.pipeline.get_by_name("src")
        assert src.get_factory().get_name() == "dvbsrc"
        idle = cap.pipeline.get_by_name("tune-only")                 # it only tunes
        assert src.get_static_pad("src").get_peer().get_parent() is idle
        assert opened and "5101" in opened[0].split(":")
        assert cap.pid_filter == opened[0]
        assert cap._tap_src is not None and cap._tap_src.get_factory().get_name() == "appsrc"
        assert cap._tap_src.get_static_pad("src").get_peer() is not None
    finally:
        cap.destroy()
    monkeypatch.delenv(tuner.TAP_ENV)                 # the default: dvbsrc reads
    cap = tuner.Capture(ch, 0, 0, dict(DEFAULTS), live=True)
    try:
        assert cap._tap is None and cap.pipeline.get_by_name("tune-only") is None
    finally:
        cap.destroy()
