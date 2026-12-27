# SPDX-License-Identifier: GPL-2.0-or-later
"""Where and how large the capture buffer (timeshift) is.

Every capture writes its transport stream into rolling segment files
(lindvb.tuner.SegmentStore); live view, timeshift, recordings and teletext
all read from them. The "timeshift_mode" preference decides where they live:

* "disk": in the timeshift folder (the default), at most the set size, and
  never more than the free space of that disk minus a reserve;
* "ram": in a tmpfs (/dev/shm), at most half of the memory, and never more
  than what is available right now minus a reserve;
* "off": a small buffer in memory that only carries the live picture and
  recordings; pause and jumping back are not offered.

A capture that only records (nobody watches it) keeps the small buffer in
RAM mode too, so a background recording does not take a second large share
of the memory; it grows when the live view joins it (Capture.set_live).

Profiles (stage G): the "timeshift_profile" preference picks the buffer
sizes and the time limit as a bundle: "lean", "standard", "generous", or
"custom" for the user's own values in the timeshift_* keys; "auto" is
the default (it was "standard" before the sizes followed the reception).
"auto" takes "lean" on a small machine (little memory, little
free disk, a buffer on an SD card or eMMC) and "standard" everywhere else.

With "auto" the standard sizes also follow the way the channel is received
(:func:`reception`): about an hour to go back to on every one of them, as
far as the disk and the memory allow (``RECEPTION_VALUES``). A fixed size
reaches very differently far back: 4 GB are some 90 minutes of an internet
stream, 45 of DVB-S HD and ten of a whole transponder.
"""

import os
import re
import shutil
import stat
import time
from pathlib import Path

MB = 1024 * 1024
MODES = ("off", "ram", "disk")
STORES = ("ram", "disk")          # where the buffer lives while timeshift is on

SEGMENT_BYTES = 64 * MB           # disk and RAM buffers
SMALL_SEGMENT_BYTES = 16 * MB     # the small buffer (off, RAM recordings)
SMALL_SEGMENTS = 4                # 64 MB: a few seconds of a full transponder
MIN_MB = 128

DISK_DEFAULT_MB = 4096
RAM_DEFAULT_MB = 1024
DISK_MAX_MB = 200_000
RAM_SHARE = 0.5                   # of the total memory
DISK_RESERVE_MB = 2048            # left free on the disk (recordings)
RAM_RESERVE_MB = 1024             # left of the available memory

# profiles (stage G) --------------------------------------------------------------
PROFILES = ("auto", "lean", "standard", "generous", "custom")
PROFILE_KEYS = ("timeshift_max_mb", "timeshift_ram_mb", "timeshift_minutes")
PROFILE_VALUES = {
    "lean": {"timeshift_max_mb": 2048, "timeshift_ram_mb": 1024, "timeshift_minutes": 30},
    "standard": {"timeshift_max_mb": DISK_DEFAULT_MB, "timeshift_ram_mb": RAM_DEFAULT_MB,
                 "timeshift_minutes": 0},
    "generous": {"timeshift_max_mb": 16384, "timeshift_ram_mb": 2048, "timeshift_minutes": 0},
}
GENEROUS_RAM_FROM_MB = 16 * 1024  # the generous RAM buffer only with this much memory
# "auto" on a machine that is not small: the standard sizes for each way of
# reception (lindvb.delivery families, "full" for a whole transponder), about
# an hour at their usual rates: internet streams 5-8 Mbit/s, DVB-T2 HD
# 3-8 Mbit/s, DVB-S/C HD 10-14 Mbit/s, a whole transponder some 50 Mbit/s
RECEPTIONS = ("ip", "ter", "sat", "cab", "full")
RECEPTION_VALUES = {
    "ip": {"timeshift_max_mb": 4096, "timeshift_ram_mb": 1024},
    "ter": {"timeshift_max_mb": 4096, "timeshift_ram_mb": 1024},
    "sat": {"timeshift_max_mb": 6144, "timeshift_ram_mb": 1536},
    "cab": {"timeshift_max_mb": 6144, "timeshift_ram_mb": 1536},
    "full": {"timeshift_max_mb": 16384, "timeshift_ram_mb": 2048},
}
LIMITS = (0, 15, 30, 60, 120)     # the time limits offered, minutes (0 = none)
RADIO_LIMIT_FACTOR = 2            # radio keeps twice as long: it takes little room
# "auto" takes the lean profile below these, or on an SD card / eMMC
LEAN_MEMORY_MB = 4096
LEAN_FREE_MB = 16384
MMC_MAJOR = 179                   # block device major number of mmcblk

STALE_SECONDS = 600               # a buffer nothing wrote to for so long is left over
DEAD_OWNER_SECONDS = 60           # ... or so long, when the LinDVB that wrote it is gone
# tempfile.mkdtemp(prefix=buffer_prefix(adapter)): "a<adapter>-p<pid>-<random>";
# buffers of older versions have no "p<pid>-"
_BUFFER_DIR = re.compile(r"a\d+-(?:p(\d+)-)?\w+$")
_SEGMENT = re.compile(r"seg\d+\.ts$")


def mode(settings):
    m = settings.get("timeshift_mode", "disk")
    return m if m in MODES else "disk"


def store(settings):
    """Where the buffer lives when timeshift is on: "ram" or "disk"."""
    m = mode(settings)
    if m in STORES:
        return m
    s = settings.get("timeshift_store", "disk")
    return s if s in STORES else "disk"


def enabled(settings):
    return mode(settings) != "off"


def profile(settings):
    """The profile chosen in the preferences (one of PROFILES)."""
    p = settings.get("timeshift_profile", "auto")
    return p if p in PROFILES else "auto"


def _on_mmc(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return os.major(os.stat(p).st_dev) == MMC_MAJOR
    except OSError:
        return False


def auto_profile(settings, _mem=None, _free=None, _mmc=None):
    """(profile, reason) that "auto" stands for on this machine: "lean" with
    a reason when the machine is small, else ("standard", "")."""
    from .i18n import _
    total = (_mem if _mem is not None else _meminfo())[0]
    if total and total < LEAN_MEMORY_MB:
        return "lean", _("little memory")
    if store(settings) == "disk":
        base = disk_dir(settings)
        free = _free if _free is not None else _free_mb(base)
        if free is not None and free < LEAN_FREE_MB:
            return "lean", _("little free disk space")
        if _mmc if _mmc is not None else _on_mmc(base):
            return "lean", _("the buffer is on an SD card or eMMC")
    return "standard", ""


def active_profile(settings, **probe):
    """The profile whose values apply now: "auto" resolved; "custom" stays."""
    p = profile(settings)
    return auto_profile(settings, **probe)[0] if p == "auto" else p


def _has_stream_pids(channel):
    """The channel list knows its picture or sound PIDs (see Channel.has_stream_pids)."""
    return bool(getattr(channel, "video_pid", 0) or getattr(channel, "audio_pids", None))


def reception(channel, settings, tuner=None):
    """How *channel* is received, for the sizes of "auto" (one of
    RECEPTIONS): its delivery family, or "full" when a local DVB adapter
    takes the whole transponder (as lindvb.tuner.dvb_params decides it).
    *tuner*: the capture's tuner profile; a network tuner (SAT>IP,
    HDHomeRun), Tvheadend or an internet stream sends one service."""
    from . import delivery
    info = delivery.info(getattr(channel, "delsys", "") or "")
    kind = (tuner or {}).get("type")
    if info.family == "ip" or kind == "stream":
        return "ip"
    if kind in ("satip", "hdhomerun", "tvheadend"):
        return info.family if info.family in RECEPTIONS else "sat"
    software_ca = getattr(channel, "encrypted", False) and \
        settings.get("ca_provider", "none") not in ("none", "ci", "")
    if settings.get("full_transponder") or not getattr(channel, "pmt_pid", 0) or \
            not _has_stream_pids(channel) or software_ca or info.full_ts:
        return "full"
    return info.family if info.family in RECEPTIONS else "sat"


def value(settings, key, reception=None, **probe):
    """A PROFILE_KEYS value as it applies: the profile's, or the user's own
    for the custom profile. *reception* (one of RECEPTIONS): the sizes of
    "auto" for that way of reception."""
    p = active_profile(settings, **probe)
    if p == "custom":
        from .config import DEFAULTS
        v = settings.get(key, DEFAULTS.get(key, 0))
    else:
        v = PROFILE_VALUES[p][key]
        if p == "standard" and profile(settings) == "auto" and \
                key in RECEPTION_VALUES.get(reception, {}):
            v = RECEPTION_VALUES[reception][key]
        if p == "generous" and key == "timeshift_ram_mb":
            total = (probe.get("_mem") or _meminfo())[0]
            if not total or total < GENEROUS_RAM_FROM_MB:
                v = RAM_DEFAULT_MB
    try:
        return int(v)
    except (TypeError, ValueError):
        return PROFILE_VALUES["standard"][key]


EXTRAS = ("audio", "subtitles", "teletext")


def extras(settings, **probe):
    """What goes into the buffer beside the tracks that play, as a set of
    EXTRAS: the other audio tracks, the other subtitle tracks, teletext.
    The lean profile keeps none of them: only what played can be replayed."""
    if active_profile(settings, **probe) == "lean":
        return frozenset()
    return frozenset(e for e in EXTRAS if settings.get(f"timeshift_extra_{e}", True))


def limit_minutes(settings, radio=False, **probe):
    """How far back the buffer reaches at most, in minutes (0 = no limit,
    only the size). Radio keeps RADIO_LIMIT_FACTOR times as long."""
    m = max(0, value(settings, "timeshift_minutes", **probe))
    return m * RADIO_LIMIT_FACTOR if radio else m


def max_mb(settings, reception=None, **probe):
    """The buffer size for the current mode, as the profile sets it."""
    key = "timeshift_ram_mb" if mode(settings) == "ram" else "timeshift_max_mb"
    return max(MIN_MB, value(settings, key, reception, **probe))


def files_for(limit_s, bytes_per_s, segment_bytes, most):
    """The segment count that holds *limit_s* seconds at *bytes_per_s*, at
    least 2 and at most *most* (the size limit). One segment more than the
    time needs: the oldest is dropped only when a new one starts."""
    if limit_s <= 0 or bytes_per_s <= 0:
        return most
    need = -(-int(limit_s * bytes_per_s) // segment_bytes) + 1
    return max(2, min(most, need))


def _meminfo():
    """(MemTotal, MemAvailable) in MB, or (None, None)."""
    vals = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                if k in ("MemTotal", "MemAvailable"):
                    vals[k] = int(rest.split()[0]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return vals.get("MemTotal"), vals.get("MemAvailable")


def ram_limit_mb():
    """The largest RAM buffer the preferences offer (half of the memory)."""
    total, _ = _meminfo()
    return max(MIN_MB, int(total * RAM_SHARE)) if total else 8192


def private_dir(path):
    """*path* as a folder only this user can enter, or None when it cannot be
    one. /dev/shm is writable by everyone: another user could have put a
    folder or a symbolic link there first, under the name LinDVB uses."""
    path = Path(path)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    try:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            return None
        if st.st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        return None
    return path


def ram_dir():
    """A tmpfs folder of this user for buffers in memory (created 0700), or
    None. /dev/shm is a tmpfs of up to half of the memory; the per-user
    XDG_RUNTIME_DIR is private but usually only a tenth of it."""
    uid = os.getuid()
    shm = Path("/dev") / "shm"
    snap = os.environ.get("SNAP_INSTANCE_NAME") or os.environ.get("SNAP_NAME")
    if shm.is_dir() and os.access(shm, os.W_OK):
        # strict snaps may only use names that start with snap.<name>.
        d = private_dir(shm / (f"snap.{snap}.lindvb-{uid}" if snap else f"lindvb-{uid}"))
        if d is not None:
            return d
    run = os.environ.get("XDG_RUNTIME_DIR")
    if run and os.path.isdir(run):
        return private_dir(Path(run) / "lindvb-timeshift")
    return None


def disk_dir(settings):
    from .config import DEFAULTS
    return Path(settings.get("timeshift_dir") or DEFAULTS["timeshift_dir"])


def _free_mb(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        return shutil.disk_usage(p).free // MB
    except OSError:
        return None


class Plan:
    """Where a capture writes and how large its buffer is."""

    def __init__(self, directory, segment_bytes, max_files, note="", full=True):
        self.dir = Path(directory)
        self.segment_bytes = segment_bytes
        self.max_files = max_files
        self.note = note                  # why the buffer is smaller than set ("" if not)
        self.full = full                  # False: the small buffer

    @property
    def size_mb(self):
        return self.segment_bytes * self.max_files // MB

    def __repr__(self):
        return f"Plan({self.dir}, {self.size_mb} MB, full={self.full})"


def _small(directory):
    return Plan(directory, SMALL_SEGMENT_BYTES, SMALL_SEGMENTS, full=False)


def plan(settings, live=True, _mem=None, _free=None, reception=None):
    """The buffer of a new capture. *live*: the live view watches it;
    *reception*: how its channel is received (:func:`reception`)."""
    from .i18n import _
    m = mode(settings)
    ram = ram_dir()
    lean = active_profile(settings, _mem=_mem, _free=_free) == "lean"
    if m == "off" or (not live and (m == "ram" or lean)):
        return _small(ram or disk_dir(settings))
    want = max_mb(settings, reception, _mem=_mem, _free=_free)
    seg = SMALL_SEGMENT_BYTES if lean else SEGMENT_BYTES
    if m == "ram":
        if ram is None:
            return _plan_disk(settings, want, _free, seg)
        total, avail = _mem if _mem is not None else _meminfo()
        size, note = want, ""
        if total:
            size = min(size, int(total * RAM_SHARE))
        if avail is not None and avail - RAM_RESERVE_MB < size:
            size = avail - RAM_RESERVE_MB
            note = _("not enough free memory")
        return _sized(ram, size, note, segment=seg)
    return _plan_disk(settings, want, _free, seg)


def _plan_disk(settings, want, _free=None, seg=SEGMENT_BYTES):
    from .i18n import _
    base = disk_dir(settings)
    free = _free if _free is not None else _free_mb(base)
    size, note = want, ""
    if free is not None and free - DISK_RESERVE_MB < size:
        size = free - DISK_RESERVE_MB
        note = _("the disk is almost full")
    return _sized(base, size, note, small_dir=ram_dir() or base, segment=seg)


def _sized(directory, size, reason, small_dir=None, segment=SEGMENT_BYTES):
    """A full buffer of *size* MB, or the small one when that is too little;
    *reason* why it is smaller than set ("" if it is not)."""
    from .i18n import _
    if size < MIN_MB:
        p = _small(small_dir or directory)
        p.note = _("Timeshift is off for this channel: {reason}").format(reason=reason)
        return p
    p = Plan(directory, segment, max(2, size * MB // segment))
    if reason:
        p.note = _("Timeshift buffer reduced to {mb} MB: {reason}").format(mb=p.size_mb,
                                                                          reason=reason)
    return p


def bases(settings):
    out = [disk_dir(settings)]
    r = ram_dir()
    if r is not None:
        out.append(r)
    return out


def buffer_prefix(adapter):
    """The name of a new buffer folder starts with this: the adapter and the
    process that writes it, so a later start can tell a left over buffer by
    its owner being gone (cleanup_stale)."""
    return f"a{adapter}-p{os.getpid()}-"


def _in_flatpak():
    return bool(os.environ.get("FLATPAK_ID")) or os.path.exists("/.flatpak-info")


def _owner_gone(pid):
    """True when no process *pid* runs any more. Inside a Flatpak every start
    has a process namespace of its own, so the number says nothing there."""
    if _in_flatpak():
        return False
    if pid == os.getpid():
        # a number of an earlier boot can come round again; cleanup_stale
        # runs before this LinDVB starts a capture, so this is not ours
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:              # EPERM: it runs, as another user or confined
        return False
    return False


def other_bases():
    """The timeshift folders and RAM folders of the other LinDVB packages of
    this user (deb or AppImage, snap, Flatpak), as far as this one can see
    them: a buffer the snap left behind is not found by the AppImage's own
    cleanup, and the other way round, and takes up the disk until that
    package runs again."""
    from .config import _snap_real_home
    home = _snap_real_home() or Path(os.path.expanduser("~"))
    uid = os.getuid()
    shm = Path("/dev") / "shm"
    out = [home / ".cache" / "lindvb" / "timeshift",
           home / "snap" / "lindvb" / "common" / ".cache" / "lindvb" / "timeshift",
           home / ".var" / "app" / "io.github.thommy87.LinDVB" / "cache" / "lindvb" / "timeshift",
           shm / f"lindvb-{uid}", shm / f"snap.lindvb.lindvb-{uid}"]
    return out


def _size(files):
    total = 0
    for f in files:
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total


def cleanup_stale(settings, now=None, _others=None):
    """Remove buffers a crashed or killed LinDVB left behind: on the disk they
    take up gigabytes, in memory they would hold RAM until the next reboot.
    A buffer is left over when the LinDVB that wrote it no longer runs, or
    when nothing was written to it for STALE_SECONDS (running captures write
    all the time). Runs once at the start, before the first capture.
    Returns [(folder, bytes)]."""
    now = now or time.time()
    removed = []
    own = []
    for b in bases(settings):
        if b not in own:
            own.append(b)
    others = [b for b in (other_bases() if _others is None else _others) if b not in own]
    for base in own + others:
        foreign = base in others
        try:
            dirs = [d for d in base.iterdir() if d.is_dir() and _BUFFER_DIR.match(d.name)]
        except OSError:
            continue
        for d in dirs:
            try:
                files = list(d.iterdir())
                # only folders of segments (the timeshift folder may be any folder)
                if any(not (f.is_file() and _SEGMENT.match(f.name)) for f in files):
                    continue
                newest = max([f.stat().st_mtime for f in files] or [d.stat().st_mtime])
            except OSError:
                continue
            idle = now - newest
            pid = _BUFFER_DIR.match(d.name).group(1)
            # another package's buffer: its process numbers may belong to
            # another namespace, so only the time counts there
            gone = (not foreign and pid is not None and idle > DEAD_OWNER_SECONDS
                    and _owner_gone(int(pid)))
            if gone or idle > STALE_SECONDS:
                size = _size(files)
                shutil.rmtree(d, ignore_errors=True)
                if not d.exists():
                    removed.append((d, size))
    return removed


def duration_hint(mb):
    """'≈ 55 min HD · 22 min UHD' for a buffer of *mb* megabytes."""
    from .i18n import _

    def mins(mbit):
        return mb * MB * 8 / (mbit * 1_000_000) / 60

    def fmt(m):
        return _("{m} min").format(m=int(m))
    return _("≈ {sd} SD · {hd} HD · {uhd} UHD").format(sd=fmt(mins(4)), hd=fmt(mins(10)),
                                                       uhd=fmt(mins(25)))


class TimeLimit:
    """The time limit of a running buffer: from the bytes written so far it
    works out how many segments hold *limit_s* seconds and tells when that
    count changes (Capture sets it as multifilesink's max-files, which takes
    it at the next segment and then drops the oldest ones).

    Internet streams arrive in bursts (a HLS or DASH segment every few
    seconds, faster after a start), so the rate is taken over minutes, and
    the count only grows at once: a lower count deletes rewind time, so it
    must hold for SHRINK_AFTER seconds first, and goes to the highest count
    of that time. A tenth of headroom keeps small swings from changing it at
    all (debug log of 01.12.: 42 to 73 segments within minutes)."""

    WINDOW = 300                      # seconds of writing the rate is taken over
    START = 15                        # the first seconds (a start fetches ahead) are left out
    FIRST = 30                        # seconds of writing before the first estimate
    SHRINK_AFTER = 120                # seconds a lower count must hold

    def __init__(self, limit_s, segment_bytes, most):
        self.limit_s = limit_s
        self.segment_bytes = segment_bytes
        self.most = most
        self.files = most
        self._samples = []            # (time, end offset)
        self._born = None             # time of the first sample
        self._estimated = False       # the first estimate is taken at once
        self._low_since = None        # since when fewer segments would do
        self._low_peak = 0            # the most of them in that time

    def _with_headroom(self, n):
        return min(self.most, n + n // 10)

    def feed(self, now, end):
        """A new (time, bytes written) sample; the new segment count when it
        changed, else None."""
        if self._born is None:
            self._born = now
        if now - self._born < self.START:
            self._samples = [(now, end)]
            return None
        self._samples.append((now, end))
        while len(self._samples) > 2 and now - self._samples[1][0] >= self.WINDOW:
            self._samples.pop(0)
        t0, e0 = self._samples[0]
        if now - t0 < self.FIRST or end <= e0:
            return None
        need = files_for(self.limit_s, (end - e0) / (now - t0), self.segment_bytes, self.most)
        want = self._with_headroom(need)
        if not self._estimated or need > self.files:
            # the first estimate (the buffer is young, nothing to lose), or
            # more time than the count holds: grow at once
            self._estimated = True
            self._low_since = None
            return self._set(want)
        if want >= self.files - self.files // 10:
            # less than a tenth fewer: not worth deleting rewind time for
            self._low_since = None
            return None
        if self._low_since is None:
            self._low_since, self._low_peak = now, want
            return None
        self._low_peak = max(self._low_peak, want)
        if now - self._low_since < self.SHRINK_AFTER:
            return None
        self._low_since = None
        return self._set(self._low_peak)

    def _set(self, n):
        if n == self.files:
            return None
        self.files = n
        return n
