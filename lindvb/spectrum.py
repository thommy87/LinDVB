# SPDX-License-Identifier: GPL-2.0-or-later
"""Spectrum display: the signal level over a frequency band, by sweeping a tuner.

The mainline Linux DVB API has no call that hands out a spectrum. What every
frontend does have is a signal level (DTV_STAT_SIGNAL_STRENGTH in dBm or as
a relative figure, else the old FE_READ_SIGNAL_STRENGTH), which most drivers
take from the tuner's gain control and report also without a lock. Tuning a
free tuner step by step across a band and reading that level gives a usable
spectrum: transponders and multiplexes stand out as humps over the noise
floor, missing or weak ones and interference are easy to see.

* Satellite: the intermediate frequency 950 to 2150 MHz of each band
  (low/high) and polarisation (H/V) the LNB offers, behind a DiSEqC 1.0/1.1
  switch port if the tuner has one. Single-cable (Unicable/JESS) tuners only
  get one user band, so they cannot sweep.
* Cable and terrestrial: one point per channel of the raster (8 MHz in
  Europe, 7 MHz in Australia and VHF band III, 6 MHz for ATSC), optionally
  waiting for a lock to mark the channels that carry a multiplex.

The sweep needs the tuner for itself: it is taken only when free, it is
registered with the TunerManager like a background analysis (lindvb.tuner)
and gives way at once when the tuner is needed for watching or recording.
Network tuners (SAT>IP, HDHomeRun, Tvheadend) do not expose a level for an
arbitrary frequency, so they get a clear "not possible" instead.

Everything that touches the device goes through injectable open/close/ioctl
functions, so the module is tested without hardware (tests/test_spectrum.py).
"""

import ctypes
import errno
import fcntl
import os
import threading
import time
from dataclasses import dataclass, field

from . import festats, tunerprofiles, unicable

FE_SET_PROPERTY = (1 << 30) | (ctypes.sizeof(festats.DtvProperties) << 16) | (ord("o") << 8) | 82
FE_GET_PROPERTY = festats.FE_GET_PROPERTY
FE_READ_STATUS = festats.FE_READ_STATUS
FE_READ_SIGNAL_STRENGTH = festats.FE_READ_SIGNAL_STRENGTH
FE_SET_TONE = unicable.FE_SET_TONE
FE_SET_VOLTAGE = unicable.FE_SET_VOLTAGE
FE_DISEQC_SEND_MASTER_CMD = unicable.FE_DISEQC_SEND_MASTER_CMD
SEC_VOLTAGE_13, SEC_VOLTAGE_18 = 0, 1
SEC_TONE_ON, SEC_TONE_OFF = 0, 1
FE_HAS_SIGNAL, FE_HAS_LOCK = 0x01, 0x10

DTV_TUNE = 1
DTV_CLEAR = 2
QPSK = 0
QAM_AUTO = 6
FEC_AUTO = 9
INVERSION_AUTO = 2
DTV_INVERSION = 6
GUARD_AUTO = 4
TRANSMISSION_AUTO = 2
HIERARCHY_AUTO = 4
DTV_HIERARCHY = 40
NO_STREAM_ID_FILTER = 0xFFFFFFFF

SAT_IF_MIN, SAT_IF_MAX = 950_000, 2_150_000        # kHz
SAT_SYMBOL_RATE = 2_000                            # kBd: narrow filter, fine resolution
SAT_STEPS_MHZ = (2, 5, 10)

# the raster of a reception type: [(first centre, last centre, step, bandwidth)] in kHz
RASTERS = {
    # DVB-T/T2 Europe: VHF band III 7 MHz (ch 5-12), UHF 8 MHz (ch 21-48, 694 MHz)
    "ter-eu": [(177_500, 226_500, 7_000, 7_000), (474_000, 690_000, 8_000, 8_000)],
    # the same up to channel 69 (862 MHz), for countries that still use it
    "ter-eu-full": [(177_500, 226_500, 7_000, 7_000), (474_000, 858_000, 8_000, 8_000)],
    # Australia: 7 MHz everywhere (VHF 6-12, UHF 28-51)
    "ter-au": [(177_500, 226_500, 7_000, 7_000), (529_500, 690_500, 7_000, 7_000)],
    # ATSC / ISDB-T 6 MHz: VHF 7-13, UHF 14-36 (after the US repack)
    "ter-us": [(177_000, 213_000, 6_000, 6_000), (473_000, 605_000, 6_000, 6_000)],
    # DVB-C Europe: 8 MHz from S21/113 MHz up to 858 MHz
    "cab-eu": [(114_000, 858_000, 8_000, 8_000)],
}
RASTER_FOR = {"sat": None, "ter": "ter-eu", "cab": "cab-eu"}

# how long a tuned point needs before its level is read, and the lock wait
SETTLE = {"sat": 0.06, "ter": 0.20, "cab": 0.20}
LOCK_WAIT = {"sat": 0.6, "ter": 1.2, "cab": 0.8}


class SweepError(RuntimeError):
    """The sweep cannot start or run; the message is for the user."""


@dataclass
class Point:
    freq_khz: int                    # RF frequency (satellite: in the band, not the IF)
    level: float | None              # dBm, or 0..100 for a relative level
    unit: str = ""                   # "dBm" or "%"
    lock: bool | None = None         # None: not checked
    cnr_db: float | None = None
    segment: str = ""


@dataclass
class Segment:
    """One run of the sweep with the same LNB setup (or the whole raster)."""
    key: str                         # "H low", "V high", "UHF" ...
    points: list                     # [(rf kHz, frequency to tune in kHz, bandwidth Hz)]
    polarity: str = ""               # "h" / "v"
    high: bool = False
    inverted: bool = False


@dataclass
class Plan:
    kind: str                        # "sat", "ter", "cab"
    delsys: str                      # dvbsrc nick of the delivery system tuned
    segments: list = field(default_factory=list)
    port: int = -1                   # DiSEqC port, -1 none
    diseqc_mode: str = "1.0"
    lock_check: bool = False
    symbol_rate: int = 0             # kBd

    @property
    def total(self):
        return sum(len(s.points) for s in self.segments)


# -- what a tuner can do ------------------------------------------------------

def unsupported_reason(profile):
    """Why this tuner cannot sweep (a sentence for the user), or "" if it can."""
    from .i18n import _
    if not profile:
        return _("No tuner selected.")
    kind = profile.get("type")
    if kind == "satip":
        return _("SAT>IP servers only report the level of the transponder they are tuned to, "
                 "so they cannot show a spectrum.")
    if kind == "hdhomerun":
        return _("HDHomeRun tuners only report the level of the channel they are tuned to, "
                 "so they cannot show a spectrum.")
    if kind == "tvheadend" or str(kind or "").startswith("iptv"):
        return _("Network sources have no tuner of their own to sweep.")
    if not kinds(profile):
        return _("This tuner offers no satellite, cable or terrestrial reception.")
    return ""


def kinds(profile):
    """The reception types ("sat", "cab", "ter") the tuner can sweep."""
    fams = tunerprofiles.families(profile) if (profile or {}).get("systems") else \
        list(tunerprofiles.FAMILIES)
    use = (profile or {}).get("use") or ""
    if use and use in fams:
        fams = [use]
    if "sat" in fams and unicable.config(profile) is not None:
        fams = [f for f in fams if f != "sat"]          # one user band only
    return fams


def delsys_for(profile, kind, raster=None):
    """The delivery system to tune for a sweep of *kind* on this tuner."""
    systems = (profile or {}).get("systems") or []
    if kind == "sat":
        order = ("dvb-s", "dvb-s2")
    elif kind == "cab":
        order = ("dvb-c-a", "dvb-c-c", "dvb-c-b")
    elif raster == "ter-us":
        order = ("atsc", "isdb-t", "dvb-t", "dvb-t2")
    else:
        order = ("dvb-t", "dvb-t2", "isdb-t", "dtmb")
    for d in order:
        if not systems or d in systems:
            return d
    return order[0]


# -- the plan -------------------------------------------------------------------

def raster_points(raster):
    """[(rf kHz, rf kHz, bandwidth Hz)] of a raster in RASTERS."""
    out = []
    for first, last, step, bw in RASTERS[raster]:
        f = first
        while f <= last:
            out.append((f, f, bw * 1000))
            f += step
    return out


def sat_segments(lnb, polarities=("h", "v"), bands=("low", "high"), step_mhz=5):
    """The segments of a satellite sweep for the LNB's (LOF low, LOF high, switch)
    frequencies in kHz. A single oscillator LNB has one band; a C band LNB
    (oscillator above the signal) has the band upside down."""
    lof1, lof2, slof = (int(x or 0) for x in lnb)
    step = int(step_mhz) * 1000
    ifs = list(range(SAT_IF_MIN, SAT_IF_MAX + 1, step))
    bands_avail = []
    if lof2 and slof:
        bands_avail = [("low", lof1, False), ("high", lof2, True)]
    else:
        bands_avail = [("low", lof1, False)]
    out = []
    for pol in polarities:
        for name, lof, high in bands_avail:
            if name not in bands:
                continue
            inverted = 4_000_000 < lof < 6_000_000 and not lof2       # C band LNB
            pts = []
            for if_khz in ifs:
                rf = lof - if_khz if inverted else lof + if_khz
                if lof2 and slof:
                    # each band covers its own part only (the other band does the rest)
                    if (not high and rf >= slof) or (high and rf < slof):
                        continue
                pts.append((rf, if_khz, 0))
            if inverted:
                pts.reverse()
            if pts:
                out.append(Segment(f"{pol.upper()} {name}" if len(bands_avail) > 1 else pol.upper(),
                                   pts, pol, high, inverted))
    return out


def make_plan(profile, settings, kind, raster=None, port=-1, polarities=("h", "v"),
              bands=("low", "high"), step_mhz=5, lock_check=None):
    """The sweep of *kind* on the tuner *profile*. Raises SweepError."""
    reason = unsupported_reason(profile)
    if reason:
        raise SweepError(reason)
    if kind not in kinds(profile):
        from .i18n import _
        raise SweepError(_("This tuner cannot receive this reception type."))
    if kind == "sat":
        lnb = tunerprofiles.tuner_lnb(profile, settings)
        segs = sat_segments(lnb, polarities, bands, step_mhz)
        from . import diseqc
        return Plan("sat", delsys_for(profile, "sat"), segs, port=int(port),
                    diseqc_mode=diseqc.mode(profile),
                    lock_check=bool(lock_check), symbol_rate=SAT_SYMBOL_RATE)
    raster = raster or RASTER_FOR[kind]
    if not raster.startswith(kind):
        raster = RASTER_FOR[kind]
    pts = raster_points(raster)
    segs = []
    for name, lo, hi in (("VHF", 0, 300_000), ("UHF", 300_000, 10_000_000)):
        part = [p for p in pts if lo <= p[0] < hi]
        if part:
            segs.append(Segment(name if kind == "ter" else "", part))
    if kind == "cab":
        segs = [Segment("", pts)]
    return Plan(kind, delsys_for(profile, kind, raster), segs,
                lock_check=True if lock_check is None else bool(lock_check),
                symbol_rate=6_900 if kind == "cab" else 0)


# -- reading the result ------------------------------------------------------------

def noise_floor(points):
    """The level most points without a signal have (the 20th percentile)."""
    vals = sorted(p.level for p in points if p.level is not None)
    if not vals:
        return None
    return vals[int(0.2 * (len(vals) - 1))]


def find_peaks(points, rise=None, width=2):
    """Points that stand out: local maxima at least *rise* above the noise floor
    (3 dB, or 8 points for a relative level), per segment."""
    out = []
    by_seg = {}
    for p in points:
        by_seg.setdefault(p.segment, []).append(p)
    for seg in by_seg.values():
        seg = sorted(seg, key=lambda p: p.freq_khz)
        floor = noise_floor(seg)
        if floor is None:
            continue
        r = rise if rise is not None else (3.0 if seg[0].unit == "dBm" else 8.0)
        for i, p in enumerate(seg):
            if p.level is None or p.level < floor + r:
                continue
            near = [q.level for q in seg[max(0, i - width):i + width + 1]
                    if q is not p and q.level is not None]
            if all(p.level >= v for v in near) and \
                    not (out and out[-1].segment == p.segment and
                         abs(out[-1].freq_khz - p.freq_khz) <= width * _step(seg) and
                         out[-1].level == p.level):
                out.append(p)
    return out


def _step(seg):
    if len(seg) < 2:
        return 1
    return abs(seg[1].freq_khz - seg[0].freq_khz) or 1


def channel_marks(channels, kind, port=-1):
    """{(frequency kHz, polarity)} of the channel list's transponders for *kind*,
    to mark them on the chart (satellite: only those behind *port*)."""
    out = set()
    for c in channels or []:
        if getattr(c, "is_iptv", False) or not c.frequency:
            continue
        if tunerprofiles.family_of(c.delsys) != kind and \
                not (kind == "cab" and c.delsys.startswith("dvb-c")):
            continue
        if kind == "sat":
            if int(getattr(c, "diseqc", -1)) != int(port) and port >= 0:
                continue
            out.add((int(c.frequency), (c.polarity or "h").lower()[:1]))
        else:
            # channel lists keep cable/terrestrial in kHz or Hz depending on the source
            f = int(c.frequency)
            out.add((f // 1000 if f > 10_000_000 else f, ""))
    return out


def to_csv(points):
    """The sweep as CSV text (frequency in MHz)."""
    lines = ["segment,frequency_mhz,level,unit,lock,cnr_db"]
    for p in points:
        lines.append(",".join([
            p.segment, f"{p.freq_khz / 1000:.3f}",
            "" if p.level is None else f"{p.level:.2f}", p.unit,
            "" if p.lock is None else ("1" if p.lock else "0"),
            "" if p.cnr_db is None else f"{p.cnr_db:.1f}"]))
    return "\n".join(lines) + "\n"


# -- the sweep -------------------------------------------------------------------

class Sweeper:
    """Runs a Plan on /dev/dvb/adapterN/frontendM (call :meth:`run` in a thread)."""

    def __init__(self, adapter, frontend, plan, root="/dev/dvb", opener=os.open,
                 closer=os.close, ioctl=fcntl.ioctl):
        self.path = f"{root}/adapter{adapter}/frontend{frontend}"
        self.plan = plan
        self._open, self._close, self._ioctl = opener, closer, ioctl
        self._stop = threading.Event()
        self.fd = None
        self.points = []
        self.error = ""
        self.settle = SETTLE[plan.kind]           # seconds before the level is read
        self.lock_wait = LOCK_WAIT[plan.kind]     # longest wait for a lock

    # -- control ----------------------------------------------------------------
    def cancel(self):
        self._stop.set()

    @property
    def cancelled(self):
        return self._stop.is_set()

    def _wait(self, seconds):
        return self._stop.wait(seconds)

    # -- device -------------------------------------------------------------------
    def open(self):
        from .i18n import _
        try:
            self.fd = self._open(self.path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            if e.errno == errno.EBUSY:
                raise SweepError(_("The tuner is in use by another program.")) from None
            if e.errno in (errno.EACCES, errno.EPERM):
                raise SweepError(_("No permission to open the tuner ({path}).").format(
                    path=self.path)) from None
            raise SweepError(_("The tuner could not be opened: {err}").format(
                err=e.strerror or e)) from None

    def close(self):
        if self.fd is not None:
            try:
                self._close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _set(self, pairs):
        arr = (festats.DtvProperty * len(pairs))()
        for i, (cmd, value) in enumerate(pairs):
            arr[i].cmd = cmd
            arr[i].u.data = int(value) & 0xFFFFFFFF
        req = festats.DtvProperties(len(pairs), ctypes.cast(arr, ctypes.POINTER(festats.DtvProperty)))
        self._ioctl(self.fd, FE_SET_PROPERTY, req)

    def _sat_setup(self, seg):
        """Voltage (polarisation), DiSEqC port and 22 kHz tone (band) for a segment."""
        horizontal = seg.polarity in ("h", "l")
        self._ioctl(self.fd, FE_SET_TONE, SEC_TONE_OFF)
        self._ioctl(self.fd, FE_SET_VOLTAGE, SEC_VOLTAGE_18 if horizontal else SEC_VOLTAGE_13)
        self._wait(0.02)
        port = self.plan.port
        if port >= 0:
            msgs = []
            if self.plan.diseqc_mode == "1.1u":
                msgs.append(bytes([0xE0, 0x10, 0x39, 0xF0 | port]))
            else:
                if self.plan.diseqc_mode == "1.1" or port >= 4:
                    msgs.append(bytes([0xE0, 0x10, 0x39, 0xF0 | port // 4]))
                msgs.append(bytes([0xE0, 0x10, 0x38,
                                   0xF0 | (port % 4) << 2 | int(horizontal) << 1 | int(seg.high)]))
            for msg in msgs:
                self._ioctl(self.fd, FE_DISEQC_SEND_MASTER_CMD, unicable.master_cmd(msg))
                self._wait(0.1)
        self._ioctl(self.fd, FE_SET_TONE, SEC_TONE_ON if seg.high else SEC_TONE_OFF)
        self._wait(0.05)

    def _tune(self, tune_khz, bw_hz):
        p = self.plan
        props = [(festats.DTV_DELIVERY_SYSTEM, festats.DELIVERY_SYSTEMS.index(p.delsys))]
        if p.kind == "sat":
            props += [(festats.DTV_FREQUENCY, tune_khz),
                      (festats.DTV_SYMBOL_RATE, p.symbol_rate * 1000),
                      (festats.DTV_MODULATION, QPSK), (festats.DTV_INNER_FEC, FEC_AUTO),
                      (DTV_INVERSION, INVERSION_AUTO)]
        elif p.kind == "cab":
            props += [(festats.DTV_FREQUENCY, tune_khz * 1000),
                      (festats.DTV_SYMBOL_RATE, p.symbol_rate * 1000),
                      (festats.DTV_MODULATION, QAM_AUTO), (festats.DTV_INNER_FEC, FEC_AUTO),
                      (DTV_INVERSION, INVERSION_AUTO)]
        else:
            props += [(festats.DTV_FREQUENCY, tune_khz * 1000),
                      (DTV_INVERSION, INVERSION_AUTO)]
            if p.delsys in ("dvb-t", "dvb-t2", "dtmb", "isdb-t"):
                props.append((festats.DTV_BANDWIDTH_HZ, bw_hz))
            if p.delsys in ("dvb-t", "dvb-t2"):
                props += [(festats.DTV_MODULATION, QAM_AUTO),
                          (festats.DTV_CODE_RATE_HP, FEC_AUTO),
                          (festats.DTV_GUARD_INTERVAL, GUARD_AUTO),
                          (festats.DTV_TRANSMISSION_MODE, TRANSMISSION_AUTO)]
            if p.delsys == "dvb-t2":
                props.append((festats.DTV_STREAM_ID, NO_STREAM_ID_FILTER))
        props.append((DTV_TUNE, 0))
        self._set(props)

    def _status(self):
        buf = ctypes.c_uint32(0)
        try:
            self._ioctl(self.fd, FE_READ_STATUS, buf)
        except OSError:
            return None
        return buf.value

    def _level(self):
        """(level, unit, cnr dB) right now; (None, "", None) if the driver reports nothing."""
        arr = (festats.DtvProperty * 2)()
        arr[0].cmd = festats.DTV_STAT_SIGNAL_STRENGTH
        arr[1].cmd = festats.DTV_STAT_CNR
        req = festats.DtvProperties(2, ctypes.cast(arr, ctypes.POINTER(festats.DtvProperty)))
        raw = {}
        try:
            self._ioctl(self.fd, FE_GET_PROPERTY, req)
            for p in arr:
                if p.u.st.len:
                    raw[p.cmd] = (p.u.st.stat[0].scale, p.u.st.stat[0].value)
        except OSError:
            pass
        st = festats.decode_stats(raw)
        cnr = st.get("cnr_db")
        if "signal_dbm" in st:
            return st["signal_dbm"], "dBm", cnr
        if "signal_rel" in st:
            return st["signal_rel"] * 100.0, "%", cnr
        buf = ctypes.c_uint16(0)
        try:
            self._ioctl(self.fd, FE_READ_SIGNAL_STRENGTH, buf)
        except OSError:
            return None, "", cnr
        return buf.value / 65535.0 * 100.0, "%", cnr

    # -- run ----------------------------------------------------------------------
    def run(self, on_point=None, on_segment=None):
        """Sweep the plan; *on_point(point, done, total)* for each point (in this
        thread). Returns the points. Raises SweepError when it cannot start."""
        from .i18n import _
        self.open()
        p = self.plan
        settle, lock_wait = self.settle, self.lock_wait
        done = ok = failed = 0
        try:
            for seg in p.segments:
                if self.cancelled:
                    break
                if on_segment is not None:
                    on_segment(seg)
                if p.kind == "sat":
                    try:
                        self._sat_setup(seg)
                    except OSError as e:
                        raise SweepError(_("The LNB could not be switched: {err}").format(
                            err=e.strerror or e)) from None
                for rf, tune_khz, bw in seg.points:
                    if self.cancelled:
                        break
                    try:
                        self._tune(tune_khz, bw)
                    except OSError as e:
                        failed += 1
                        if ok == 0 and failed >= 3:
                            raise SweepError(_("The tuner refuses to tune: {err}").format(
                                err=e.strerror or e)) from None
                        pt = Point(rf, None, "", None, None, seg.key)
                    else:
                        ok += 1
                        self._wait(settle)
                        lock = None
                        if p.lock_check:
                            lock = False
                            t0 = time.monotonic()
                            while not self.cancelled:
                                st = self._status()
                                if st is None:
                                    lock = None
                                    break
                                if st & FE_HAS_LOCK:
                                    lock = True
                                    break
                                # nothing at all on the frequency: no need to wait for a lock
                                if not st & FE_HAS_SIGNAL and time.monotonic() - t0 > lock_wait / 3:
                                    break
                                if time.monotonic() - t0 >= lock_wait:
                                    break
                                self._wait(0.05)
                        level, unit, cnr = self._level()
                        pt = Point(rf, level, unit, lock, cnr if lock else None, seg.key)
                    done += 1
                    self.points.append(pt)
                    if on_point is not None:
                        on_point(pt, done, p.total)
        finally:
            self.close()
        return self.points


# -- holding the tuner -----------------------------------------------------------

class SpectrumHold:
    """Stands in the TunerManager's captures while a sweep has the tuner.

    It looks like a capture of a background channel analysis (users
    ``{ANALYSIS}``), so watching and recording take the tuner from it the same
    way (lindvb.tunerprofiles.choose); :meth:`destroy` then stops the sweep and
    waits for the frontend to be closed before the new capture opens it.
    """

    def __init__(self, profile, kind, sweeper=None, on_preempt=None):
        from .channels import Channel
        from .tuner import ANALYSIS
        self.adapter = profile["adapter"]
        self.frontend = int(profile.get("frontend", 0) or 0)
        self.tuner = profile
        delsys = {"sat": "dvb-s2", "cab": "dvb-c-a", "ter": "dvb-t2"}.get(kind, "dvb-t2")
        adapter = self.adapter

        class _SweepChannel(Channel):
            @property
            def key(self):                  # never matches a real channel
                return f"spectrum:{adapter}"
        self.channel = _SweepChannel(name="Spectrum", delsys=delsys, frequency=0)
        self.channels = {self.channel.key: self.channel}
        self.users = {ANALYSIS}
        self.stats = {}
        self.sweeper = sweeper
        self.thread = None
        self.on_preempt = on_preempt
        self.destroyed = False
        self.source_label = "Spectrum"

        class _Store:
            @staticmethod
            def bounds():
                return 0, 0
        self.store = _Store()

    # what the rest of LinDVB may ask of a capture
    def byte_rate(self):
        return 0

    def add_tap(self, _fn):
        pass

    def remove_tap(self, _fn):
        pass

    def set_full_ts(self, _on):
        pass

    def destroy(self):
        """The tuner is needed (or the sweep ended): stop and free the frontend."""
        if self.destroyed:
            return
        self.destroyed = True
        if self.sweeper is not None:
            self.sweeper.cancel()
        t = self.thread
        if t is not None and t is not threading.current_thread():
            t.join(3.0)
        if self.sweeper is not None:
            self.sweeper.close()
        if self.on_preempt is not None:
            cb, self.on_preempt = self.on_preempt, None
            cb()


def hold_tuner(manager, profile, kind, sweeper, on_preempt=None):
    """Register a SpectrumHold for the free tuner *profile*. Raises SweepError."""
    from .i18n import _
    a = profile["adapter"]
    if a in manager.captures:
        raise SweepError(_("The tuner is busy (watching, recording or channel analysis)."))
    if kind == "sat":
        group = (profile.get("group") or "").strip()
        if group:
            for other in manager.captures.values():
                tun = getattr(other, "tuner", None) or {}
                if (tun.get("group") or "").strip() == group:
                    raise SweepError(_("Another tuner on the same antenna cable is in use; "
                                       "a sweep would switch the cable away from it."))
    hold = SpectrumHold(profile, kind, sweeper, on_preempt)
    manager.captures[a] = hold
    return hold


def release_tuner(manager, hold):
    """Take the hold out of the TunerManager again (if it is still there)."""
    if manager.captures.get(hold.adapter) is hold:
        manager.captures.pop(hold.adapter, None)
    hold.on_preempt = None
    hold.destroy()


__all__ = ["Plan", "Point", "Segment", "SpectrumHold", "SweepError", "Sweeper", "channel_marks",
           "find_peaks", "hold_tuner", "kinds", "make_plan", "noise_floor", "release_tuner",
           "sat_segments", "to_csv", "unsupported_reason"]
