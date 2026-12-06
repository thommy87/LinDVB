"""Deleting a series rule removes its timers (no GStreamer)."""
from types import SimpleNamespace

from lindvb import recorder
from lindvb.recorder import SeriesRule, Timer, TimerManager


def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    monkeypatch.setattr(recorder.GLib, "timeout_add_seconds", lambda *a: 0)
    return TimerManager(SimpleNamespace(settings={"lead_minutes": 0, "follow_minutes": 0}))


def test_deleting_a_series_removes_its_timers(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    rule = SeriesRule("Tatort", "k")
    tm.rules = [rule, SeriesRule("Tagesschau")]
    a = Timer("k", "Ch", "Tatort", 0, 60, series=True)
    b = Timer("k", "Ch", "tatort", 100, 160, series=True)
    running = Timer("k", "Ch", "Tatort", 200, 260, series=True, status="Recording")
    once = Timer("k", "Ch", "Tatort", 300, 360)              # single timer, not series
    elsewhere = Timer("x", "X", "Tatort", 400, 460, series=True)   # rule is for "k" only
    news = Timer("k", "Ch", "Tagesschau", 500, 560, series=True)
    tm.timers = [a, b, running, once, elsewhere, news]
    tm.remove_rule(rule)
    assert [r.title for r in tm.rules] == ["Tagesschau"]
    assert tm.timers == [running, once, elsewhere, news]


def test_timer_kept_while_another_rule_covers_it(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    on_k, anywhere = SeriesRule("Tatort", "k"), SeriesRule("Tatort")
    tm.rules = [on_k, anywhere]
    t = Timer("k", "Ch", "Tatort", 0, 60, series=True)
    tm.timers = [t]
    tm.remove_rule(on_k)
    assert tm.timers == [t]
    tm.remove_rule(anywhere)
    assert tm.timers == [] and tm.rules == []


def test_single_series_timer_still_deletable(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    tm.rules = [SeriesRule("Tatort")]
    a = Timer("k", "Ch", "Tatort", 0, 60, series=True)
    b = Timer("k", "Ch", "Tatort", 100, 160, series=True)
    tm.timers = [a, b]
    tm.remove(a)
    assert tm.timers == [b] and len(tm.rules) == 1
