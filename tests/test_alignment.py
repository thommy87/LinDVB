# SPDX-License-Identifier: GPL-2.0-or-later
"""The figures of the dish alignment aid (lindvb.alignment)."""

import pytest

from lindvb import alignment as al


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_auto_shows_the_level_until_lock_then_cnr():
    assert al.figure({"lock": False, "level_dbm": -60.0, "cnr_db": 3.0}) == \
        ("level", -60.0, "dBm", pytest.approx(0.5))
    assert al.figure({"lock": True, "level_dbm": -60.0, "cnr_db": 10.0}) == \
        ("cnr", 10.0, "dB", 0.5)
    assert al.figure({"lock": False, "level_rel": 0.4}) == ("level", pytest.approx(40.0), "%", 0.4)
    assert al.figure({"lock": False, "cnr_db": 4.0}) == ("cnr", 4.0, "dB", 0.2)
    assert al.figure({"quality": 0.66}) == ("quality", pytest.approx(66.0), "%", 0.66)
    assert al.figure({}) == ("quality", None, "%", 0.0)


def test_fixed_figures_and_clamping():
    assert al.figure({"cnr_db": 30.0}, al.CNR)[3] == 1.0
    assert al.figure({"cnr_db": -2.0}, al.CNR)[3] == 0.0
    assert al.figure({}, al.CNR) == ("cnr", None, "dB", 0.0)
    assert al.figure({"level_dbm": -120.0}, al.LEVEL)[3] == 0.0
    assert al.figure({"level_dbm": -10.0}, al.LEVEL)[3] == 1.0
    assert al.figure({}, al.LEVEL)[1] is None


def test_ber_bar_and_tones():
    assert al.ber_fraction(None) is None
    assert al.ber_fraction(0) == 1.0
    assert al.ber_fraction(1e-2) == 0.0
    assert al.ber_fraction(1e-5) == pytest.approx(0.5)
    assert al.ber_fraction(1e-9) == 1.0
    assert al.tone_frequency(0) == 300 and al.tone_frequency(1) == 1800
    assert al.tone_frequency(None) == 300
    assert al.beep_interval(0) == pytest.approx(1.0)
    assert al.beep_interval(1) == pytest.approx(0.08)
    assert al.beep_interval(0.5) < al.beep_interval(0.2)


def test_best_value_trend_and_history():
    clk = Clock()
    tr = al.AlignTracker(clock=clk)
    for i, dbm in enumerate([-70, -70, -70, -69, -66, -62, -60, -58]):
        clk.t = 1000 + i * 0.5
        tr.feed({"lock": False, "level_dbm": float(dbm)})
    assert tr.kind == "level" and tr.best_value == -58
    assert tr.trend() == 1
    for i, dbm in enumerate([-60, -63, -66, -68, -70, -72]):
        clk.t = 1004 + i * 0.5
        tr.feed({"lock": False, "level_dbm": float(dbm)})
    assert tr.trend() == -1
    assert tr.best_value == -58                       # the best stays
    for i in range(8):
        clk.t = 1008 + i * 0.5
        tr.feed({"lock": False, "level_dbm": -72.0})
    assert tr.trend() == 0
    assert all(isinstance(v, float) for _t, v in tr.series())
    clk.t = 2000                                      # old values leave the history
    tr.feed({"lock": False, "level_dbm": -50.0})
    assert len(tr.series()) == 1
    tr.reset()
    assert tr.best_value is None and tr.series() == []


def test_lock_moment_and_switch_to_cnr_starts_a_new_curve():
    clk = Clock()
    tr = al.AlignTracker(clock=clk)
    tr.feed({"lock": False, "level_dbm": -60.0})
    assert not tr.just_locked and tr.locked_at is None
    clk.t += 1
    tr.feed({"lock": True, "level_dbm": -55.0, "cnr_db": 9.0})
    assert tr.just_locked and tr.locked_at == clk.t
    assert tr.kind == "cnr" and tr.series() == [(clk.t, 9.0)]
    clk.t += 1
    tr.feed({"lock": True, "level_dbm": -55.0, "cnr_db": 9.5})
    assert not tr.just_locked and tr.locked_at == clk.t - 1
    clk.t += 1
    tr.feed({"lock": False, "level_dbm": -80.0})
    assert tr.locked_at is None and tr.kind == "level"
    # a tracker that starts on a locked tuner knows the lock too
    tr2 = al.AlignTracker(clock=clk)
    tr2.feed({"lock": True, "cnr_db": 11.0})
    assert tr2.locked_at == clk.t and not tr2.just_locked


def test_fixed_mode_and_meters():
    tr = al.AlignTracker(mode=al.LEVEL)
    tr.feed({"lock": True, "level_rel": 0.5, "cnr_db": 12.3, "ber": 2.5e-6})
    assert tr.kind == "level" and tr.unit == "%"
    m = tr.meters()
    assert m["level"] == (0.5, "50 %")
    assert m["cnr"][1] == "12.3 dB"
    assert m["ber"][1] == "2.5e-06" and 0 < m["ber"][0] < 1
    tr.set_mode(al.CNR)
    tr.feed({"lock": True, "cnr_db": 12.0})
    assert tr.kind == "cnr" and tr.series() == [(tr.history[-1][0], 12.0)]
    tr.set_mode("nonsense")
    assert tr.mode == al.CNR
    empty = al.AlignTracker().feed({}).meters()
    assert empty == {"level": (None, "–"), "cnr": (None, "–"), "ber": (None, "–")}
