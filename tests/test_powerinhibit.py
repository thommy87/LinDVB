"""No standby while recording (lindvb.powerinhibit)."""

import os
from types import SimpleNamespace

from lindvb import powerinhibit
from lindvb.powerinhibit import PowerGuard


class FakeApp:
    def __init__(self):
        self.held = {}
        self.next = 1

    def inhibit(self, window, flags, why):
        self.held[self.next] = (window, flags, why)
        self.next += 1
        return self.next - 1

    def uninhibit(self, cookie):
        del self.held[cookie]


def test_guard_takes_and_releases_both_locks(monkeypatch):
    r, w = os.pipe()
    os.close(w)
    calls = []
    monkeypatch.setattr(powerinhibit, "logind_inhibit",
                        lambda what, why, mode="block": calls.append((what, why, mode)) or r)
    app = FakeApp()
    g = PowerGuard(app, "Recording")
    g.set(True)
    g.set(True)                          # a second recording: still one lock each
    assert calls == [("sleep:idle", "Recording", "block")]
    assert len(app.held) == 1
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    (_win, flags, why), = app.held.values()
    assert flags == Gtk.ApplicationInhibitFlags.SUSPEND and why == "Recording"
    g.set(False)
    assert app.held == {}
    try:
        os.fstat(r)
        raise AssertionError("the logind lock must be closed")
    except OSError:
        pass


def test_guard_without_logind_still_asks_the_session(monkeypatch):
    monkeypatch.setattr(powerinhibit, "logind_inhibit", lambda *a, **k: None)
    app = FakeApp()
    g = PowerGuard(app, "Recording")
    g.set(True)
    assert len(app.held) == 1
    g.set(False)
    assert app.held == {} and not g.held


def test_playback_guard_keeps_the_screen_on(monkeypatch):
    monkeypatch.setattr(powerinhibit, "logind_inhibit",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no sleep block")))
    saver = []
    monkeypatch.setattr(powerinhibit, "screensaver_inhibit", lambda why: saver.append(why) or "lock")
    monkeypatch.setattr(powerinhibit, "screensaver_uninhibit", lambda lock: saver.remove("Play"))
    app = FakeApp()
    g = PowerGuard(app, "Play", screen=True, window="win")
    g.set(True)
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    (win, flags, _why), = app.held.values()
    assert win == "win" and saver == ["Play"]
    assert flags == Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND
    g.set(False)
    assert app.held == {} and saver == []


def test_guard_does_nothing_without_an_application(monkeypatch):
    monkeypatch.setattr(powerinhibit, "logind_inhibit",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no bus call")))
    g = PowerGuard(SimpleNamespace(settings={}), "Recording")
    g.set(True)
    g.set(False)


def test_recorder_holds_the_guard_while_recording(monkeypatch):
    from lindvb.recorder import TimerManager
    tm = TimerManager(SimpleNamespace(settings={}, plugins=None))
    states = []
    tm._sleep_guard = SimpleNamespace(set=states.append)

    class Rec:
        path = None

        def stop(self):
            pass
    monkeypatch.setattr("lindvb.library.write_info", lambda *a, **k: None)
    tm.active["a"] = (Rec(), None)
    tm.active["b"] = (Rec(), None)
    tm._stop("a")
    tm._stop("b")
    assert states == [True, False]
