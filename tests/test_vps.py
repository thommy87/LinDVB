"""Tests for recordings that end with the broadcaster's signal (VPS/PDC, no GTK)."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb.epgsources import EITCollector, mpeg_crc  # noqa: E402
from lindvb.vps import (NOT_RUNNING, PAUSING, RUNNING, STARTS_SOON, PfEvent,  # noqa: E402
                        PresentFollowing, VpsTracker, parse_pf_section, pil_from_time)


def _bcd(n):
    return ((n // 10) << 4) | (n % 10)


def _event(event_id, start, dur, running, title="", pil=None):
    days, rest = divmod(start, 86400)
    h, rest = divmod(rest, 3600)
    m, s = divmod(rest, 60)
    dh, drest = divmod(dur, 3600)
    dm, ds = divmod(drest, 60)
    desc = b""
    if title:
        t = title.encode("latin-1")
        desc += bytes([0x4D, 5 + len(t)]) + b"deu" + bytes([len(t)]) + t + b"\x00"
    if pil is not None:
        desc += bytes([0x69, 3, 0xF0 | (pil >> 16), (pil >> 8) & 0xFF, pil & 0xFF])
    return (event_id.to_bytes(2, "big") + (days + 40587).to_bytes(2, "big") +
            bytes([_bcd(h), _bcd(m), _bcd(s), _bcd(dh), _bcd(dm), _bcd(ds)]) +
            bytes([(running << 5) | (len(desc) >> 8), len(desc) & 0xFF]) + desc)


def _pf_section(sid, number, event, version=0, table=0x4E):
    body = (sid.to_bytes(2, "big") + bytes([0xC1 | (version << 1), number, 1]) +
            (1).to_bytes(2, "big") + (1).to_bytes(2, "big") + bytes([1, 0x4E]) + event)
    head = bytes([table, 0xF0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF])
    sec = head + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


T0 = 1_800_000_000 - 1_800_000_000 % 60


def test_pil_is_day_month_hour_minute():
    lt = time.localtime(T0)
    pil = pil_from_time(T0)
    assert (pil >> 15, pil >> 11 & 15, pil >> 6 & 31, pil & 63) == \
        (lt.tm_mday, lt.tm_mon, lt.tm_hour, lt.tm_min)


def test_parse_pf_section_reads_running_status_pil_and_title():
    sec = _pf_section(28106, 0, _event(77, T0, 5400, RUNNING, "Tatort", pil=0x12345))
    sid, number, events = parse_pf_section(sec, "deu")
    assert (sid, number) == (28106, 0)
    assert events == [PfEvent(77, T0, 5400, RUNNING, 0x12345, "Tatort")]


def test_present_following_through_the_eit_collector():
    pf = PresentFollowing("deu")
    seen = []
    col = EITCollector(lambda *a: seen.append(a), "deu", on_pf=pf.feed_section)
    col.feed_section(_pf_section(10, 0, _event(1, T0, 600, RUNNING, "News")))
    col.feed_section(_pf_section(10, 1, _event(2, T0 + 600, 3600, NOT_RUNNING, "Film")))
    present, following = pf.get(10)
    assert (present.title, present.running) == ("News", RUNNING)
    assert (following.title, following.running) == ("Film", NOT_RUNNING)
    # the guide still gets the events
    assert len(seen) == 2
    # the same section again after its status went back and forth: read again
    col.feed_section(_pf_section(10, 0, _event(1, T0, 600, PAUSING, "News"), version=1))
    col.feed_section(_pf_section(10, 0, _event(1, T0, 600, RUNNING, "News"), version=1))
    assert pf.get(10)[0].running == RUNNING
    assert pf.get(11) is None
    # a section with a broken CRC is left out
    bad = bytearray(_pf_section(10, 0, _event(1, T0, 600, NOT_RUNNING, "News"), version=2))
    bad[-1] ^= 1
    pf.feed_section(bytes(bad))
    assert pf.get(10)[0].running == RUNNING


PIL = pil_from_time(T0)
END = T0 + 3600
REC_END = END + 300


def _ev(event_id, start, running, title="Film", pil=0):
    return PfEvent(event_id, start, 3600, running, pil, title)


def _tracker(title="Film", event_id=5, **kw):
    return VpsTracker(T0, END, title, event_id, REC_END, **kw)


def test_ends_early_only_with_a_pdc_descriptor():
    nxt = _ev(6, END, RUNNING, "Talk")
    for pil, early in ((PIL, False), (0, None)):
        tr = _tracker()
        assert tr.update((_ev(4, T0 - 1800, RUNNING, "News"), _ev(5, T0, NOT_RUNNING)),
                         T0 - 60) is None
        assert tr.update((_ev(5, T0, RUNNING, pil=pil), None), T0 + 10) is True
        assert tr.update((nxt, None), END - 600) is True          # grace
        assert tr.update((nxt, None), END - 569) is early
        assert tr.update((nxt, None), REC_END) is False


def test_goes_on_while_the_programme_runs_late():
    tr = _tracker()
    assert tr.update((_ev(5, T0, RUNNING), None), T0) is True
    assert tr.update((_ev(5, T0, RUNNING), None), END + 1800) is True
    assert tr.update((_ev(5, T0, PAUSING), None), END + 1900) is True
    nxt = (_ev(6, END, RUNNING, "News"), None)
    assert tr.update(nxt, END + 2400) is True
    assert tr.update(nxt, END + 2431) is False


def test_a_break_in_the_programme_does_not_end_it():
    tr = _tracker()
    assert tr.update((_ev(5, T0, RUNNING, pil=PIL), None), T0) is True
    news = (_ev(8, T0 + 1800, RUNNING, "News"), _ev(5, T0, NOT_RUNNING, pil=PIL))
    assert tr.update(news, T0 + 1800) is True
    assert tr.update(news, T0 + 2700) is True
    assert tr.update((_ev(5, T0, RUNNING, pil=PIL), None), T0 + 2800) is True


def test_waits_for_a_postponed_programme():
    # a special takes the slot, with the very start time of the film
    special = _ev(1, T0, RUNNING, "Special")
    film = _ev(2, T0 + 5400, NOT_RUNNING, pil=PIL)
    tr = _tracker(event_id=0)                       # found by its PIL and title
    assert tr.update((special, film), T0) is None
    assert tr.update((special, film), REC_END + 60) is True
    assert tr.update((_ev(2, T0 + 5400, STARTS_SOON), None), REC_END + 1600) is True
    assert tr.update((_ev(2, T0 + 5400, RUNNING), None), REC_END + 1700) is True
    nxt = (_ev(3, T0 + 9000, RUNNING, "News"), None)
    assert tr.update(nxt, T0 + 9000) is True
    assert tr.update(nxt, T0 + 9031) is False


def test_no_signal_leaves_the_timer_its_own_end():
    tr = _tracker()
    assert tr.update(None, T0) is None
    assert tr.update((None, None), T0) is None
    # running status 0 (undefined): broadcasters that do not signal
    assert tr.update((_ev(5, T0, 0), None), REC_END) is None
    assert tr.update((_ev(4, T0, 0, "Other"), _ev(5, END, 0)), REC_END) is None
    # another programme under the event id the timer was made with
    tr = _tracker()
    assert tr.update((_ev(5, T0 - 1800, RUNNING, "Other"), None), T0) is None
    assert not tr.seen_running


def test_title_namesakes_before_and_after_are_not_it():
    tr = VpsTracker(T0, T0 + 1500, "Series", 0, T0 + 1500)
    assert tr.update((_ev(19, T0 - 1500, RUNNING, "Series"), None), T0 - 60) is None
    assert tr.update((_ev(20, T0, RUNNING, "Series"), None), T0 + 5) is True
    nxt = (_ev(21, T0 + 1500, RUNNING, "Series"), None)
    assert tr.update(nxt, T0 + 1505) is True
    assert tr.update(nxt, T0 + 1540) is False


def test_limit_ends_a_programme_that_never_ends():
    tr = _tracker(max_extend=7200)
    assert tr.update((_ev(5, T0, RUNNING), None), REC_END + 7199) is True
    assert tr.update((_ev(5, T0, RUNNING), None), REC_END + 7200) is False


# -- the timer manager -----------------------------------------------------------

def _manager(tmp_path, monkeypatch, timers, clock):
    from types import SimpleNamespace

    from lindvb import recorder
    monkeypatch.setattr(recorder.TimerManager, "path", tmp_path / "timers.json")
    monkeypatch.setattr(recorder.GLib, "timeout_add_seconds", lambda *a: 0)
    monkeypatch.setattr(recorder.time, "time", lambda: clock[0])
    ch = SimpleNamespace(key="k", name="Ch", sid=10, takes_capture=True)
    tm = recorder.TimerManager(SimpleNamespace(
        settings={}, db=SimpleNamespace(by_key=lambda _k: ch)))
    tm.timers = timers
    return tm


def _fake_start(tm, pf, tuners=1):
    from types import SimpleNamespace

    def start(key, *_a, **_kw):
        if len(tm.active) >= tuners:
            return None
        tm.active[key] = (SimpleNamespace(), SimpleNamespace(pf=pf))
        return tm.active[key][0]
    tm._start = start
    tm._stop = lambda key: (tm._vps.pop(key, None), tm.active.pop(key, None))


def test_timer_manager_follows_the_signal(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from lindvb.recorder import Timer
    clock, now_on = [T0], [_ev(5, T0, RUNNING)]
    late = Timer("k", "Ch", "Film", T0, END, follow=5, vps=True, event_id=5)
    plain = Timer("k", "Ch", "Film", T0, END, follow=5)
    pf = SimpleNamespace(get=lambda sid: (now_on[0], None) if sid == 10 else None)
    tm = _manager(tmp_path, monkeypatch, [late, plain], clock)
    _fake_start(tm, pf, tuners=2)
    tm._tick()
    assert (late.status, plain.status) == ("Recording", "Recording")
    clock[0] = REC_END + 600
    tm._tick()
    assert (late.status, plain.status) == ("Recording", "Done")
    now_on[0] = _ev(6, END, RUNNING, "News")
    tm._tick()
    clock[0] += 31
    tm._tick()
    assert late.status == "Done" and not tm.active and not tm._vps


def test_overtime_gives_its_tuner_to_the_next_timer(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from lindvb.recorder import Timer
    clock = [T0]
    late = Timer("k", "Ch", "Film", T0, END, vps=True, event_id=5)
    nxt = Timer("k2", "Ch2", "Talk", END + 600, END + 1200)
    tm = _manager(tmp_path, monkeypatch, [late, nxt], clock)
    _fake_start(tm, SimpleNamespace(get=lambda _sid: (_ev(5, T0, RUNNING), None)))
    for t in (T0, END + 60, END + 600):
        clock[0] = t
        tm._tick()
    assert (late.status, nxt.status) == ("Done", "Recording")


def test_repeating_timer_moves_on_after_an_early_end(tmp_path, monkeypatch):
    from lindvb.recorder import Timer
    clock = [T0]
    t = Timer("k", "Ch", "Film", T0, END, follow=5, vps=True, event_id=5, days=list(range(7)))
    tm = _manager(tmp_path, monkeypatch, [t], clock)
    tm.active[t.id] = (None, None)
    tm._stop = lambda key: tm.active.pop(key, None)
    tm._finish(t, END - 600)
    assert (t.start, t.status, t.event_id) == (T0 + 86400, "Scheduled", 0)
