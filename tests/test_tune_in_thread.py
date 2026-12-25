"""dvbsrc tunes inside the state change and waits up to 10 s for a lock: the
capture starts it in a thread, so the window keeps answering."""

import threading
import time

import pytest

Gst = pytest.importorskip("gi.repository.Gst")


def _capture(tmp_path, monkeypatch, ts):
    Gst.init(None)
    from lindvb import timeshift, tuner
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    monkeypatch.setenv("LINDVB_TEST_TS", str(ts))
    s = dict(DEFAULTS, timeshift_dir=str(tmp_path / "ts"))
    ch = Channel("X", delsys="dvb-t2", frequency=538000, sid=28, pmt_pid=0x100)
    cap = tuner.Capture(ch, 0, 0, s)
    monkeypatch.setattr(cap, "_tunes_in_start", lambda: True)
    return cap, tuner


def _run_until(cond, seconds=5):
    from gi.repository import GLib
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while not cond() and time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.01)
    return cond()


def test_a_slow_tune_does_not_hold_the_main_loop(tmp_path, monkeypatch):
    cap, tuner = _capture(tmp_path, monkeypatch, tmp_path / "missing.ts")
    release = threading.Event()
    real = cap.pipeline.set_state

    def slow(state):
        if state == Gst.State.PLAYING:
            release.wait(5)                  # a tune waiting for a lock
        return real(state)

    monkeypatch.setattr(cap.pipeline, "set_state", slow)
    errors = []
    cap.connect("error", lambda _c, m: errors.append(m))
    t0 = time.monotonic()
    cap.start()
    assert time.monotonic() - t0 < 1.0          # start() came back at once
    assert not errors
    release.set()
    assert _run_until(lambda: errors)          # the missing file: the start failed
    monkeypatch.setattr(cap.pipeline, "set_state", real)
    cap.destroy()


def test_stopped_while_tuning_reports_nothing(tmp_path, monkeypatch):
    cap, tuner = _capture(tmp_path, monkeypatch, tmp_path / "missing.ts")
    errors = []
    cap.connect("error", lambda _c, m: errors.append(m))
    cap.store.finished = True                   # stop() came first
    cap._started(Gst.StateChangeReturn.FAILURE)
    assert not errors
    cap.destroy()
