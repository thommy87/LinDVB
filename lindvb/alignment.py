# SPDX-License-Identifier: GPL-2.0-or-later
"""The figures of the dish / antenna alignment aid (lindvb.ui.analysis.AlignWindow).

The window reads the tuner four times a second. This module turns each
measurement (lindvb.analysis.signal_sample) into what the window shows and
plays: the main figure (C/N once there is a lock, before that the signal
level, which already moves while the dish is far off), a 0..1 fraction for
the bar and the tone, the best value so far, whether it gets better or worse,
the lock and its moment, and a short history.

Kept free of GTK so it is tested on its own (tests/test_alignment.py).
"""

import math
import time
from collections import deque

AUTO, CNR, LEVEL, QUALITY = "auto", "cnr", "level", "quality"
MODES = (AUTO, CNR, LEVEL, QUALITY)
TONE_PITCH, TONE_RATE = "pitch", "rate"

CNR_FULL_DB = 20.0               # C/N at or above this fills the bar
LEVEL_DBM_LOW, LEVEL_DBM_HIGH = -90.0, -30.0
TREND_SECONDS = 1.5              # compare the last 1.5 s with the 1.5 s before
TREND_DEAD = {CNR: 0.15, LEVEL: 0.3, QUALITY: 1.0}    # dB, dB(m) or % ignored as noise
HISTORY_SECONDS = 60


def figure(sample, mode=AUTO):
    """(kind, value, unit, fraction) of one measurement for *mode*.

    kind is CNR, LEVEL or QUALITY; value None when the tuner reports nothing
    for it. For a relative level the unit is "%" and the value 0..100.
    """
    s = sample or {}
    cnr = s.get("cnr_db")
    dbm = s.get("level_dbm")
    rel = s.get("level_rel")
    if mode == AUTO:
        if s.get("lock") and cnr is not None:
            mode = CNR
        elif dbm is not None or rel is not None:
            mode = LEVEL
        elif cnr is not None:
            mode = CNR
        else:
            mode = QUALITY
    if mode == CNR:
        if cnr is None:
            return CNR, None, "dB", 0.0
        return CNR, cnr, "dB", max(0.0, min(1.0, cnr / CNR_FULL_DB))
    if mode == LEVEL:
        if dbm is not None:
            frac = (dbm - LEVEL_DBM_LOW) / (LEVEL_DBM_HIGH - LEVEL_DBM_LOW)
            return LEVEL, dbm, "dBm", max(0.0, min(1.0, frac))
        if rel is not None:
            return LEVEL, rel * 100.0, "%", max(0.0, min(1.0, rel))
        return LEVEL, None, "%", 0.0
    q = s.get("quality")
    if q is None:
        return QUALITY, None, "%", 0.0
    return QUALITY, q * 100.0, "%", max(0.0, min(1.0, q))


def ber_fraction(ber):
    """0 (1e-2 or worse) .. 1 (1e-8 or better, or no errors) for a bar."""
    if ber is None:
        return None
    if ber <= 0:
        return 1.0
    return max(0.0, min(1.0, (-math.log10(ber) - 2) / 6))


def tone_frequency(fraction):
    """The pitch of the tone: 300 Hz with nothing, 1800 Hz at the top."""
    return 300.0 + 1500.0 * max(0.0, min(1.0, fraction or 0.0))


def beep_interval(fraction):
    """Seconds between beeps for the "faster beeps" tone: 1 s down to 0.08 s."""
    f = max(0.0, min(1.0, fraction or 0.0))
    return 1.0 - 0.92 * f ** 0.8


class AlignTracker:
    """Keeps the figures of the alignment aid between measurements."""

    def __init__(self, mode=AUTO, clock=time.monotonic):
        self.clock = clock
        self.mode = mode
        self.reset()

    def reset(self):
        """Forget the best values and the history (also when the figure changes)."""
        self.best = {}                    # (kind, unit) -> best value
        self.history = deque()            # (t, kind, unit, value)
        self.kind, self.value, self.unit, self.fraction = QUALITY, None, "%", 0.0
        self.lock = None
        self.locked_at = None
        self.just_locked = False
        self.sample = {}

    def set_mode(self, mode):
        if mode in MODES and mode != self.mode:
            self.mode = mode
            self.history.clear()

    def feed(self, sample):
        """One measurement; returns self for chaining."""
        now = self.clock()
        self.sample = sample or {}
        lock = bool(self.sample.get("lock"))
        self.just_locked = lock and self.lock is False
        if self.just_locked or (lock and self.locked_at is None):
            self.locked_at = now
        if not lock:
            self.locked_at = None
        self.lock = lock
        kind, value, unit, frac = figure(self.sample, self.mode)
        if (kind, unit) != (self.kind, self.unit):
            self.history.clear()          # auto switched from level to C/N: a new curve
        self.kind, self.value, self.unit, self.fraction = kind, value, unit, frac
        if value is not None:
            key = (kind, unit)
            if key not in self.best or value > self.best[key]:
                self.best[key] = value
            self.history.append((now, kind, unit, value))
        while self.history and now - self.history[0][0] > HISTORY_SECONDS:
            self.history.popleft()
        return self

    @property
    def best_value(self):
        return self.best.get((self.kind, self.unit))

    def trend(self):
        """+1 getting better, -1 getting worse, 0 steady or not known."""
        now = self.clock()
        recent = [v for t, _k, _u, v in self.history if now - t <= TREND_SECONDS]
        before = [v for t, _k, _u, v in self.history
                  if TREND_SECONDS < now - t <= 2 * TREND_SECONDS]
        if not recent or not before:
            return 0
        diff = sum(recent) / len(recent) - sum(before) / len(before)
        dead = TREND_DEAD.get(self.kind, 0.3)
        if diff > dead:
            return 1
        if diff < -dead:
            return -1
        return 0

    def series(self):
        """[(t, value)] of the current figure for the chart."""
        return [(t, v) for t, k, u, v in self.history if (k, u) == (self.kind, self.unit)]

    def meters(self):
        """{level, cnr, ber}: (fraction or None, text) for the three small meters."""
        s = self.sample
        out = {}
        _k, v, unit, frac = figure(s, LEVEL)
        out["level"] = (frac if v is not None else None,
                        "–" if v is None else (f"{v:.1f} dBm" if unit == "dBm" else f"{v:.0f} %"))
        _k, v, _u, frac = figure(s, CNR)
        out["cnr"] = (frac if v is not None else None, "–" if v is None else f"{v:.1f} dB")
        ber = s.get("ber")
        out["ber"] = (ber_fraction(ber), "–" if ber is None else ("0" if ber == 0 else f"{ber:.1e}"))
        return out


__all__ = ["AlignTracker", "MODES", "beep_interval", "ber_fraction", "figure", "tone_frequency"]
