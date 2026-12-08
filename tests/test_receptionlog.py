# SPDX-License-Identifier: GPL-2.0-or-later
"""Reading the reception log back: summary, incidents, hourly figures, export."""

import csv
import io
import types

import pytest

from lindvb import receptionlog as rl


def ch(name, mux):
    return types.SimpleNamespace(key=name, name=name, mux_key=mux)


def rows_for(tmp_path):
    t0 = 1_700_000_000 // 3600 * 3600
    clock = [t0]
    log = rl.ReceptionLog(tmp_path, clock=lambda: clock[0])
    a = ch("Das Erste HD", "dvb-s2:11494000:h:-1")
    b = ch("arte HD", "dvb-s2:10744000:h:-1")
    # 0..9 good minutes, 10..12 errors on A (rain fade), 30 a lost lock on B
    unc = 0
    for m in range(40):
        for s in range(0, 60, 20):
            clock[0] = t0 + m * 60 + s
            bad = 10 <= m <= 12
            if bad:
                unc += 5
            log.feed(a, 0.2 if bad else 0.8, 4.0 if bad else 11.0, 1e-4 if bad else 1e-7, unc,
                     lock=True)
            log.feed(b, 0.75, 10.5, 0.0, 0, lock=not (m == 30 and s == 20))
    log.flush()
    clock[0] = t0 + 3600
    return log, t0


def test_read_filters_by_channel_and_transponder(tmp_path):
    log, _t0 = rows_for(tmp_path)
    all_rows = log.read(7)
    assert len(all_rows) == 80
    assert len(log.read(7, "arte HD")) == 40
    assert len(log.read(7, mux="dvb-s2:11494000:h:-1")) == 40
    assert log.read(7, "nobody") == []


def test_summary(tmp_path):
    log, t0 = rows_for(tmp_path)
    s = rl.summary(log.read(7, "Das Erste HD"))
    assert s["minutes"] == 40 and s["errored_minutes"] == 3
    assert s["availability"] == pytest.approx(92.5)
    assert s["unc"] == 45 and s["lock_lost"] == 0     # also across minute boundaries
    assert s["cnr_min"] == pytest.approx(4.0)
    assert s["worst_quality"] == pytest.approx(0.2)
    assert t0 + 600 <= s["worst_time"] <= t0 + 720
    assert s["channels"] == 1
    b = rl.summary(log.read(7, "arte HD"))
    assert b["lock_lost"] == 1 and b["errored_minutes"] == 1
    assert rl.summary([]) == {"minutes": 0}


def test_incidents_merge_neighbouring_minutes(tmp_path):
    log, t0 = rows_for(tmp_path)
    inc = rl.incidents(log.read(7))
    assert len(inc) == 2
    newest, older = inc
    assert newest["channels"] == ["arte HD"] and newest["lock_lost"] == 1
    assert older["channels"] == ["Das Erste HD"] and older["minutes"] == 3
    assert older["start"] == t0 + 600 and older["end"] == t0 + 720
    assert older["quality_min"] == pytest.approx(0.2) and older["cnr_min"] == pytest.approx(4.0)
    # two errored minutes far apart are two incidents
    rows = [{"time": 0, "mux": "m", "unc": 1}, {"time": 600, "mux": "m", "unc": 1}]
    assert len(rl.incidents(rows)) == 2
    assert rl.incidents([{"time": 0, "mux": "m", "unc": 0, "quality_min": 0.9}]) == []


def test_hourly_aggregate(tmp_path):
    log, t0 = rows_for(tmp_path)
    agg = rl.aggregate(log.read(7, "Das Erste HD"))
    assert len(agg) == 1
    h = agg[0]
    assert h["time"] == t0 and h["minutes"] == 40 and h["errored"] == 3
    assert h["cnr_min"] == pytest.approx(4.0) and h["cnr_max"] == pytest.approx(11.0)
    assert h["ber_max"] == pytest.approx(1e-4)
    assert len(rl.aggregate(log.read(7), bucket=600)) == 4


def test_channels_and_csv_export(tmp_path):
    log, _t0 = rows_for(tmp_path)
    rows = log.read(7)
    assert [c[0] for c in rl.logged_channels(rows)] == ["Das Erste HD", "arte HD"]
    text = rl.to_csv(rows[:2])
    got = list(csv.reader(io.StringIO(text)))
    assert got[0] == ["local_time"] + rl.FIELDS
    assert len(got) == 3 and got[1][2] in ("Das Erste HD", "arte HD")
