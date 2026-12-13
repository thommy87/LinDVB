# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme details written beside a recording (TimerManager._write_info)."""

from types import SimpleNamespace

from lindvb import library
from lindvb.epg import Event
from lindvb.recorder import TimerManager

# 3sat, 13.12.: "Blackbox Konklave" until 18:30, then "Die Schweizergarde"
NOW = Event(start=1797180000, duration=3000, title="Blackbox Konklave")
NEXT = Event(start=1797183000, duration=3000, title="Die Schweizergarde - Das geheime Leben")


def _info(tmp_path, title, start, timer=None):
    epg = SimpleNamespace(now_next=lambda _key: (NOW, NEXT))
    manager = SimpleNamespace(app=SimpleNamespace(epg=epg))
    rec = SimpleNamespace(path=tmp_path / "rec.ts")
    channel = SimpleNamespace(name="3sat", epg_key="3sat")
    TimerManager._write_info(manager, rec, channel, title, start, "TS", timer=timer)
    return library.read_info(rec.path)


def test_a_manual_recording_ten_minutes_before_the_next_programme(tmp_path):
    info = _info(tmp_path, "Blackbox Konklave", 1797182446)
    assert info["title"] == "Blackbox Konklave" and info["event_start"] == NOW.start


def test_named_after_the_channel_the_programme_that_runs(tmp_path):
    info = _info(tmp_path, "3sat", 1797182446)
    assert info["title"] == "Blackbox Konklave"


def test_a_timer_with_lead_time_takes_the_programme_it_waits_for(tmp_path):
    info = _info(tmp_path, "3sat", NEXT.start - 300, timer=SimpleNamespace())
    assert info["title"] == NEXT.title
