"""Live TV while a recording runs: the live view starts at the live end of
a capture that already records, and channels on other transponders are
refused while every tuner records (no hardware needed)."""

import types

import pytest


def _wmod():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gdk", "4.0")
        gi.require_version("Gst", "1.0")
        from lindvb.ui import window as wmod
    except (ImportError, ValueError):
        pytest.skip("GTK 4 or GStreamer is missing")
    return wmod


class Store:
    def __init__(self, start, end):
        self.b = (start, end)

    def bounds(self):
        return self.b


def test_live_starts_at_the_end_of_a_recording_capture():
    MainWindow = _wmod().MainWindow
    recording = types.SimpleNamespace(users={"rec", "live"}, store=Store(0, 900_000_000))
    assert MainWindow._live_start(recording) == (recording, 900_000_000)
    fresh = types.SimpleNamespace(users={"live"}, store=Store(0, 4096))
    assert MainWindow._live_start(fresh) is None       # a new capture: from its start


def test_start_live_uses_the_recorded_end():
    wmod = _wmod()
    played = []
    cap = types.SimpleNamespace(users={"rec", "live"}, store=Store(0, 5000), plan=None)
    tuned = types.SimpleNamespace(tvh_server="", buffered=False, sid=28106)
    win = types.SimpleNamespace(
        capture=cap, _failed_capture=None, _tuned=tuned, current=None, _live_from=(cap, 4000),
        player=types.SimpleNamespace(play_capture=lambda c, sid, offset: played.append(offset)))
    wmod.MainWindow._start_live(win, cap)
    assert played == [4000]
    win._live_from = None
    wmod.MainWindow._start_live(win, cap)
    assert played == [4000, 0]


def test_zap_to_a_locked_channel_keeps_the_live_view():
    wmod = _wmod()
    status, updated = [], []
    other = types.SimpleNamespace(key="x", name="ZDF")
    current = types.SimpleNamespace(key="a", name="Das Erste")
    win = types.SimpleNamespace(
        current=current, stopped=None, set_status=status.append,
        _update_locks=lambda: updated.append(1),
        app=types.SimpleNamespace(tuners=types.SimpleNamespace(
            live_reachable=lambda c: c is not other)))
    blocks = wmod.MainWindow._recording_blocks
    assert blocks(win, other)
    assert status and "ZDF" in status[-1] and updated
    assert not blocks(win, types.SimpleNamespace(key="b", name="ONE"))
    assert not blocks(win, current)                  # the channel on screen
