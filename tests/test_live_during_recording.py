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


def _window(wmod, why, **kw):
    """A stand-in window; *why*(channel, profiles) is TunerManager's answer."""
    channels = kw.pop("channels", [])
    tuners = types.SimpleNamespace(why_unreachable=why, connected_profiles=lambda: [],
                                   reach_state=lambda p: kw["state"][0])
    win = types.SimpleNamespace(
        stopped=None, settings={}, status=[], _reach_state=None, _locked={}, _row_labels={},
        app=types.SimpleNamespace(tuners=tuners, db=types.SimpleNamespace(channels=channels)))
    win.set_status = win.status.append
    win._unreachable_text = wmod.MainWindow._unreachable_text
    for name in ("_why_unreachable", "_update_locks", "_out_of_reach"):
        setattr(win, name, getattr(wmod.MainWindow, name).__get__(win))
    win._instances_of = lambda c, scanned=None: kw.get("instances", [])
    return win


def _channel(key, **kw):
    return types.SimpleNamespace(**{"key": key, "name": key, "dvbi_id": "", "dvbi_periods": [],
                                    **kw})


def test_zap_out_of_reach_keeps_the_picture():
    wmod = _wmod()
    a, b, x = _channel("a"), _channel("b"), _channel("x")
    win = _window(wmod, lambda c, p=None: "busy" if c is x else "", channels=[a, b, x],
                  state=[1])
    win.current = a
    assert win._out_of_reach(x)
    assert "x" in win.status[-1] and win._locked == {id(x): "busy"}
    assert not win._out_of_reach(b)
    win.current = None                       # nothing on screen: tried as before
    assert not win._out_of_reach(x)


def test_list_follows_the_tuners():
    wmod = _wmod()
    a, state, there = _channel("a"), [1], [False]
    win = _window(wmod, lambda c, p=None: "" if there[0] else "missing", channels=[a],
                  state=state)
    win._update_locks()
    assert win._locked == {id(a): "missing"}
    there[0] = True
    win._update_locks()                      # same state: not worked out again
    assert win._locked
    state[0] = 2                             # plugged in
    win._update_locks()
    assert win._locked == {}


def test_dvbi_channel_with_an_internet_instance_stays_available():
    wmod = _wmod()
    c, web = _channel("c", dvbi_id="tag:c"), _channel("web")
    win = _window(wmod, lambda ch, p=None: "busy" if ch is c else "", channels=[c], state=[1],
                  instances=[web])
    assert win._why_unreachable(c) == ""
    win._update_locks()
    assert win._locked == {}
    win.settings["dvbi_failover"] = False
    assert win._why_unreachable(c) == "busy"
