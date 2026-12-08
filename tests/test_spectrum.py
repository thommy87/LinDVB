# SPDX-License-Identifier: GPL-2.0-or-later
"""The spectrum sweep (lindvb.spectrum) with a fake frontend: plans, ioctls,
levels, locks, giving way to watching/recording, and refusing what cannot work."""

import errno
import threading
import time
import types

import pytest

from lindvb import festats, spectrum
from lindvb.channels import Channel
from lindvb.tuner import ANALYSIS

UNIVERSAL = (9_750_000, 10_600_000, 11_700_000)


class FakeFrontend:
    """Answers the ioctls of a sweep like a driver with a few carriers on air."""

    def __init__(self, carriers=(), scale=festats.FE_SCALE_DECIBEL, lock_at=(), v5=True,
                 tune_error=None, open_error=None, block=0.0):
        self.carriers = dict(carriers)      # tuned frequency (as sent) -> level
        self.scale = scale
        self.lock_at = set(lock_at)
        self.v5 = v5
        self.tune_error = tune_error
        self.open_error = open_error
        self.block = block
        self.tuned = None
        self.calls = []
        self.opened = 0
        self.closed = 0
        self.tunes = []

    def open(self, path, flags):
        if self.open_error:
            raise OSError(self.open_error, "fake")
        self.opened += 1
        self.path = path
        self.flags = flags
        return 42

    def close(self, fd):
        assert fd == 42
        self.closed += 1

    def ioctl(self, fd, req, arg=0):
        self.calls.append(req)
        if req == spectrum.FE_SET_PROPERTY:
            if self.tune_error:
                raise OSError(self.tune_error, "fake")
            props = {arg.props[i].cmd: arg.props[i].u.data for i in range(arg.num)}
            self.tuned = props.get(festats.DTV_FREQUENCY)
            self.tunes.append(props)
            if self.block:
                time.sleep(self.block)
        elif req == spectrum.FE_GET_PROPERTY:
            if not self.v5:
                raise OSError(errno.ENOTTY, "fake")
            level = self.carriers.get(self.tuned)
            for i in range(arg.num):
                p = arg.props[i]
                if p.cmd == festats.DTV_STAT_SIGNAL_STRENGTH:
                    p.u.st.len = 1
                    p.u.st.stat[0].scale = self.scale
                    if self.scale == festats.FE_SCALE_DECIBEL:
                        p.u.st.stat[0].value = int((level if level is not None else -80.0) * 1000)
                    else:
                        p.u.st.stat[0].value = int((level if level is not None else 10) / 100 * 65535)
                elif p.cmd == festats.DTV_STAT_CNR and self.tuned in self.lock_at:
                    p.u.st.len = 1
                    p.u.st.stat[0].scale = festats.FE_SCALE_DECIBEL
                    p.u.st.stat[0].value = 12_500
        elif req == spectrum.FE_READ_STATUS:
            v = 0
            if self.tuned in self.carriers:
                v |= spectrum.FE_HAS_SIGNAL
            if self.tuned in self.lock_at:
                v |= spectrum.FE_HAS_LOCK | spectrum.FE_HAS_SIGNAL
            arg.value = v
        elif req == spectrum.FE_READ_SIGNAL_STRENGTH:
            arg.value = 32768 if self.tuned in self.carriers else 3000
        return 0

    def sweeper(self, plan, fast=True):
        sw = spectrum.Sweeper(3, 1, plan, opener=self.open, closer=self.close, ioctl=self.ioctl)
        if fast:
            sw.settle, sw.lock_wait = 0.0, 0.03
        return sw


def sat_profile(**kw):
    return {"adapter": 3, "frontend": 1, "systems": ["dvb-s", "dvb-s2"], **kw}


SETTINGS = {"lnb_lof1": 9_750_000, "lnb_lof2": 10_600_000, "lnb_slof": 11_700_000}


# -- what a tuner can do ------------------------------------------------------------

def test_network_tuners_and_single_cable_cannot_sweep():
    assert "SAT>IP" in spectrum.unsupported_reason({"adapter": 0, "type": "satip"})
    assert "HDHomeRun" in spectrum.unsupported_reason({"adapter": 0, "type": "hdhomerun"})
    assert spectrum.unsupported_reason(None)
    uc = sat_profile(unicable={"standard": "en50494", "frequency": 1210000, "slot": 0})
    assert "sat" not in spectrum.kinds(uc)
    with pytest.raises(spectrum.SweepError):
        spectrum.make_plan(uc, SETTINGS, "sat")
    with pytest.raises(spectrum.SweepError):
        spectrum.make_plan({"adapter": 0, "type": "satip"}, SETTINGS, "sat")
    assert spectrum.unsupported_reason(sat_profile()) == ""


def test_kinds_follow_the_tuner_systems():
    combo = {"adapter": 0, "systems": ["dvb-t", "dvb-t2", "dvb-c-a"]}
    assert spectrum.kinds(combo) == ["ter", "cab"]
    assert spectrum.kinds({**combo, "use": "cab"}) == ["cab"]
    assert spectrum.delsys_for(combo, "ter") == "dvb-t"
    assert spectrum.delsys_for({"systems": ["dvb-t2"]}, "ter") == "dvb-t2"
    assert spectrum.delsys_for({"systems": ["atsc"]}, "ter", "ter-us") == "atsc"
    with pytest.raises(spectrum.SweepError):
        spectrum.make_plan(combo, SETTINGS, "sat")


# -- plans -----------------------------------------------------------------------

def test_universal_lnb_gives_four_segments_that_cover_the_band_once():
    segs = spectrum.sat_segments(UNIVERSAL, step_mhz=10)
    assert [s.key for s in segs] == ["H low", "H high", "V low", "V high"]
    low, high = segs[0], segs[1]
    assert low.points[0][0] == 10_700_000 and low.points[0][1] == 950_000
    assert max(p[0] for p in low.points) < 11_700_000
    assert min(p[0] for p in high.points) >= 11_700_000
    assert max(p[0] for p in high.points) == 12_750_000          # 2150 MHz IF
    assert not low.high and high.high
    assert segs[2].polarity == "v"


def test_single_and_c_band_lnb():
    segs = spectrum.sat_segments((10_750_000, 0, 0), polarities=("h",), step_mhz=50)
    assert [s.key for s in segs] == ["H"]
    assert segs[0].points[0][0] == 11_700_000
    cband = spectrum.sat_segments((5_150_000, 0, 0), polarities=("v",), step_mhz=50)[0]
    assert cband.inverted
    rfs = [p[0] for p in cband.points]
    assert rfs == sorted(rfs)                                    # shown low to high
    assert rfs[0] == 5_150_000 - 2_150_000 and rfs[-1] == 5_150_000 - 950_000


def test_terrestrial_and_cable_rasters():
    ter = spectrum.make_plan({"adapter": 0, "systems": ["dvb-t2"]}, SETTINGS, "ter")
    assert [s.key for s in ter.segments] == ["VHF", "UHF"]
    uhf = ter.segments[1].points
    assert uhf[0] == (474_000, 474_000, 8_000_000)               # channel 21
    assert uhf[-1][0] == 690_000                                 # channel 48
    assert ter.segments[0].points[0] == (177_500, 177_500, 7_000_000)   # channel 5
    assert ter.lock_check and ter.delsys == "dvb-t2"
    full = spectrum.make_plan({"adapter": 0}, SETTINGS, "ter", raster="ter-eu-full")
    assert full.segments[1].points[-1][0] == 858_000             # channel 69
    cab = spectrum.make_plan({"adapter": 0, "systems": ["dvb-c-a"]}, SETTINGS, "cab")
    assert len(cab.segments) == 1 and cab.symbol_rate == 6900
    assert cab.segments[0].points[0][0] == 114_000
    # a raster of another reception type falls back on the right one
    assert spectrum.make_plan({"adapter": 0}, SETTINGS, "cab", raster="ter-us").segments[0].points[0][0] == 114_000


# -- the sweep -------------------------------------------------------------------------

def test_satellite_sweep_switches_the_lnb_and_reads_dbm():
    plan = spectrum.make_plan(sat_profile(), SETTINGS, "sat", polarities=("h",), bands=("high",),
                              step_mhz=50)
    fe = FakeFrontend(carriers={1_250_000: -42.0, 1_300_000: -45.0})
    pts = fe.sweeper(plan).run()
    assert fe.path == "/dev/dvb/adapter3/frontend1" and fe.opened == fe.closed == 1
    assert len(pts) == plan.total
    first_tune = fe.tunes[0]
    assert first_tune[festats.DTV_DELIVERY_SYSTEM] == festats.DELIVERY_SYSTEMS.index("dvb-s")
    assert first_tune[festats.DTV_SYMBOL_RATE] == spectrum.SAT_SYMBOL_RATE * 1000
    # horizontal = 18 V, high band = 22 kHz tone on, before any tuning
    idx_tune = fe.calls.index(spectrum.FE_SET_PROPERTY)
    assert spectrum.FE_SET_VOLTAGE in fe.calls[:idx_tune]
    assert spectrum.FE_SET_TONE in fe.calls[:idx_tune]
    peak = max(pts, key=lambda p: p.level)
    assert peak.freq_khz == 10_600_000 + 1_250_000 and peak.unit == "dBm"
    assert peak.level == pytest.approx(-42.0)
    assert peak.segment == "H high"
    assert peak.lock is None                                     # no lock check by default
    assert spectrum.FE_DISEQC_SEND_MASTER_CMD not in fe.calls    # no switch port


def test_diseqc_port_is_sent_per_segment():
    plan = spectrum.make_plan(sat_profile(), SETTINGS, "sat", port=1, polarities=("h", "v"),
                              bands=("low",), step_mhz=200)
    fe = FakeFrontend()
    sent = []
    real = fe.ioctl

    def ioctl(fd, req, arg=0):
        if req == spectrum.FE_DISEQC_SEND_MASTER_CMD:
            sent.append(bytes(arg)[:4])
        return real(fd, req, arg)
    sw = spectrum.Sweeper(3, 1, plan, opener=fe.open, closer=fe.close, ioctl=ioctl)
    sw.settle = 0
    sw.run()
    # committed: port 2 (B/A), H = 0x02, low band
    assert sent == [bytes([0xE0, 0x10, 0x38, 0xF0 | 1 << 2 | 2]),
                    bytes([0xE0, 0x10, 0x38, 0xF0 | 1 << 2 | 0])]


def test_terrestrial_sweep_marks_locked_multiplexes_with_cnr():
    plan = spectrum.make_plan({"adapter": 3, "frontend": 1, "systems": ["dvb-t", "dvb-t2"]},
                              SETTINGS, "ter")
    on_air = 506_000_000
    fe = FakeFrontend(carriers={on_air: 60.0, 514_000_000: 20.0},
                      scale=festats.FE_SCALE_RELATIVE, lock_at={on_air})
    seen = []
    pts = fe.sweeper(plan).run(on_point=lambda p, d, t: seen.append((d, t)))
    assert seen[-1] == (plan.total, plan.total)
    got = {p.freq_khz: p for p in pts}
    assert got[506_000].lock is True and got[506_000].cnr_db == pytest.approx(12.5)
    assert got[506_000].unit == "%" and got[506_000].level == pytest.approx(60.0, abs=0.01)
    assert got[514_000].lock is False and got[514_000].cnr_db is None
    assert got[474_000].lock is False
    uhf_tune = next(t for t in fe.tunes if t[festats.DTV_FREQUENCY] == on_air)
    assert uhf_tune[festats.DTV_BANDWIDTH_HZ] == 8_000_000
    vhf_tune = fe.tunes[0]
    assert vhf_tune[festats.DTV_BANDWIDTH_HZ] == 7_000_000


def test_old_drivers_fall_back_on_the_v3_signal_strength():
    plan = spectrum.make_plan({"adapter": 0, "systems": ["dvb-c-a"]}, SETTINGS, "cab",
                              lock_check=False)
    fe = FakeFrontend(carriers={122_000_000: 1}, v5=False)
    pts = fe.sweeper(plan).run()
    got = {p.freq_khz: p for p in pts}
    assert got[122_000].unit == "%" and got[122_000].level == pytest.approx(50.0, abs=0.1)
    assert got[114_000].level < 10


def test_busy_and_forbidden_tuner_and_refused_tuning():
    plan = spectrum.make_plan(sat_profile(), SETTINGS, "sat", step_mhz=10)
    with pytest.raises(spectrum.SweepError, match="in use"):
        FakeFrontend(open_error=errno.EBUSY).sweeper(plan).run()
    with pytest.raises(spectrum.SweepError, match="permission"):
        FakeFrontend(open_error=errno.EACCES).sweeper(plan).run()
    fe = FakeFrontend(tune_error=errno.EINVAL)
    with pytest.raises(spectrum.SweepError, match="refuses"):
        fe.sweeper(plan).run()
    assert fe.closed == 1                                         # closed again on error


def test_cancel_stops_quickly_and_closes():
    plan = spectrum.make_plan(sat_profile(), SETTINGS, "sat", step_mhz=2)
    fe = FakeFrontend()
    sw = fe.sweeper(plan, fast=False)             # real settle times: a slow sweep
    t = threading.Thread(target=sw.run)
    t.start()
    time.sleep(0.5)
    sw.cancel()
    t.join(2)
    assert not t.is_alive()
    assert 0 < len(sw.points) < plan.total
    assert fe.closed == 1


# -- the result ------------------------------------------------------------------------

def test_peaks_over_the_noise_floor():
    lv = [-80, -79, -80, -60, -55, -61, -80, -81, -79, -50, -80, -80]
    pts = [spectrum.Point(1000 * i, v, "dBm", segment="H") for i, v in enumerate(lv)]
    assert spectrum.noise_floor(pts) == -80
    peaks = spectrum.find_peaks(pts)
    assert [p.freq_khz for p in peaks] == [4000, 9000]
    assert spectrum.find_peaks([spectrum.Point(1, None)]) == []


def test_channel_marks_and_csv():
    chans = [Channel(name="A", delsys="dvb-s2", frequency=11_494_000, polarity="h", diseqc=0),
             Channel(name="B", delsys="dvb-s2", frequency=11_494_000, polarity="h", diseqc=0),
             Channel(name="C", delsys="dvb-s", frequency=12_188_000, polarity="V", diseqc=1),
             Channel(name="T", delsys="dvb-t2", frequency=506_000),
             Channel(name="I", delsys="iptv", url="http://x")]
    assert spectrum.channel_marks(chans, "sat", port=0) == {(11_494_000, "h")}
    assert spectrum.channel_marks(chans, "sat") == {(11_494_000, "h"), (12_188_000, "v")}
    assert spectrum.channel_marks(chans, "ter") == {(506_000, "")}
    csv = spectrum.to_csv([spectrum.Point(506_000, 55.5, "%", True, 12.0, "UHF"),
                           spectrum.Point(514_000, None, "", None, None, "UHF")])
    assert csv.splitlines() == ["segment,frequency_mhz,level,unit,lock,cnr_db",
                                "UHF,506.000,55.50,%,1,12.0", "UHF,514.000,,,,"]


# -- the tuner hold: gives way to watching and recording ----------------------------------

def test_hold_gives_way_to_a_recording_and_stops_the_sweep():
    from lindvb import tunerprofiles
    prof = sat_profile(adapter=0, frontend=0)
    manager = types.SimpleNamespace(captures={})
    plan = spectrum.make_plan(prof, SETTINGS, "sat", step_mhz=2)
    fe = FakeFrontend()
    sw = fe.sweeper(plan, fast=False)
    gone = []
    hold = spectrum.hold_tuner(manager, prof, "sat", sw, on_preempt=lambda: gone.append(1))
    hold.thread = threading.Thread(target=sw.run)
    hold.thread.start()
    assert manager.captures[0] is hold and hold.users == {ANALYSIS}
    # a second sweep or analysis on the same tuner is refused
    with pytest.raises(spectrum.SweepError):
        spectrum.hold_tuner(manager, prof, "sat", sw)
    # a recording of a satellite channel takes the tuner like from a background analysis
    rec = Channel(name="Das Erste", delsys="dvb-s2", frequency=11_494_000, polarity="h")
    how = tunerprofiles.choose(rec, "rec1", [prof], manager.captures, SETTINGS)
    assert how[0] == "tune" and how[2] is hold
    # TunerManager.release(preempt, ANALYSIS)
    hold.users.discard(ANALYSIS)
    manager.captures.pop(0)
    hold.destroy()
    assert not hold.thread.is_alive()                             # frontend closed before
    assert fe.closed == 1 and gone == [1]                         # the recording opens it
    # the analysis tuner check sees a SpectrumHold as busy, and frees it on release
    hold2 = spectrum.hold_tuner(manager, prof, "sat", fe.sweeper(plan))
    spectrum.release_tuner(manager, hold2)
    assert manager.captures == {}


def test_hold_refuses_while_a_tuner_on_the_same_cable_is_busy():
    a = sat_profile(adapter=0, group="1")
    b = sat_profile(adapter=1, group="1")
    manager = types.SimpleNamespace(captures={1: types.SimpleNamespace(tuner=b)})
    with pytest.raises(spectrum.SweepError, match="cable"):
        spectrum.hold_tuner(manager, a, "sat", None)
    # terrestrial is not affected by loop-through satellite cables
    hold = spectrum.hold_tuner(manager, a, "ter", None)
    assert manager.captures[0] is hold


def test_hold_looks_like_a_capture_to_the_statistics_window():
    hold = spectrum.SpectrumHold(sat_profile(adapter=2), "sat")
    assert hold.store.bounds() == (0, 0) and hold.byte_rate() == 0
    assert hold.channel.key == "spectrum:2" and list(hold.channels) == ["spectrum:2"]
    assert hold.stats == {}
    hold.destroy()
    hold.destroy()                                                # twice is harmless
