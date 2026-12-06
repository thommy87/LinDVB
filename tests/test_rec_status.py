"""Running recordings: which belong to the channel on screen, stopping one (no GStreamer)."""
from types import SimpleNamespace

from lindvb import recorder
from lindvb.recorder import Timer, TimerManager


class Chan(SimpleNamespace):
    radio = False


def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    monkeypatch.setattr(recorder.GLib, "timeout_add_seconds", lambda *a: 0)
    settings = {"rec_tv_format": "TS", "rec_radio_format": "TS", "rec_audio_mode": "all",
                "lead_minutes": 0, "follow_minutes": 0}
    tm = TimerManager(SimpleNamespace(settings=settings, plugins=None))
    stopped = []
    tm.stopped = stopped

    def fake_stop(key):
        tm.active.pop(key, None)
        stopped.append(key)
    monkeypatch.setattr(tm, "_stop", fake_stop)
    return tm


def rec(channel, title="", started=0):
    return SimpleNamespace(channel=channel, title=title, started=started)


def test_timer_recording_of_the_channel_on_screen(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    sat = Chan(key="url:http://a/3sat", epg_key="xmltv:3sat", name="3sat HD")
    t = Timer(sat.key, sat.name, "ZIB", 0, 600)
    tm.timers = [t]
    tm.active[t.id] = (rec(sat, "ZIB"), None)
    assert tm.is_recording(sat) and tm.recordings_of(sat) == [t.id]


def test_same_station_from_another_list_counts(tmp_path, monkeypatch):
    """The timer's channel and the one on screen are two entries of one station."""
    tm = manager(tmp_path, monkeypatch)
    timer_ch = Chan(key="url:http://a/3sat?token=1", epg_key="xmltv:3sat", name="3sat HD")
    screen = Chan(key="url:http://b/3sat.m3u8", epg_key="xmltv:3sat", name="3sat HD")
    other = Chan(key="url:http://b/arte", epg_key="xmltv:arte", name="ARTE HD")
    t = Timer(timer_ch.key, timer_ch.name, "ZIB", 0, 600)
    tm.timers = [t]
    tm.active[t.id] = (rec(timer_ch), None)
    assert tm.is_recording(screen)
    assert not tm.is_recording(other)


def test_running_lists_oldest_first_with_timer(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    a = Chan(key="a", epg_key="1:1", name="A")
    b = Chan(key="b", epg_key="1:2", name="B")
    t = Timer("b", "B", "Show", 0, 600)
    tm.timers = [t]
    tm.active["manual:a"] = (rec(a, started=20), None)
    tm.active[t.id] = (rec(b, started=10), None)
    assert [(k, tt) for k, _r, tt in tm.running()] == [(t.id, t), ("manual:a", None)]


def test_stopping_a_timer_recording_marks_it_done(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    ch = Chan(key="a", epg_key="1:1", name="A")
    t = Timer("a", "A", "Show", 0, 4102444800, status="Recording")
    tm.timers = [t]
    tm.active[t.id] = (rec(ch), None)
    tm.stop_recording(t.id)
    assert tm.stopped == [t.id] and t.status == "Done" and not tm.active
    tm._tick()                                     # not started again in its window
    assert not tm.active and t.status == "Done"


def test_stopping_a_repeating_timer_moves_it_on(tmp_path, monkeypatch):
    import time
    tm = manager(tmp_path, monkeypatch)
    now = int(time.time())
    ch = Chan(key="a", epg_key="1:1", name="A")
    t = Timer("a", "A", "Daily", now - 60, now + 600, days=list(range(7)), status="Recording")
    tm.timers = [t]
    tm.active[t.id] = (rec(ch), None)
    tm.stop_recording(t.id)
    assert t.status == "Scheduled" and t.start > now


def test_cancel_removes_a_timer_and_skips_a_series_episode(tmp_path, monkeypatch):
    tm = manager(tmp_path, monkeypatch)
    single = Timer("a", "A", "Film", 1000, 2000)
    tm.timers = [single]
    tm.cancel(single)
    assert tm.timers == []
    tm.rules = [recorder.SeriesRule("Krimi", "a")]
    episode = Timer("a", "A", "Krimi", 3000, 4000, series=True)
    tm.timers = [episode]
    tm.cancel(episode)
    assert tm.timers == [episode] and not episode.enabled
    assert tm.timer_for("a", 3000, 4000) is None
