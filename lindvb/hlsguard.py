# SPDX-License-Identifier: GPL-2.0-or-later
"""HLS streams that crashed LinDVB in hlsdemux2 are opened with the old hlsdemux.

GStreamer's hlsdemux2 (1.24 to at least 1.27) aborts the whole program on
some live streams: when it cannot line up the playlists of a stream's
renditions ("Could not synchronize media playlists") it soon fails the
assertion ``GST_CLOCK_TIME_IS_VALID (anchor->stream_time)`` in m3u8.c, and
an assertion ends the process (issue 205: Home 4K). LinDVB cannot catch
that. So the timeshift reader (lindvb.ipstream.GstReader) notes here which
HLS addresses it is reading with hlsdemux2, in a file of this process. A
file left behind by a process that is gone means that process ended without
closing its streams, most likely in such a crash: its addresses are read with
the old hlsdemux from then on (for KEEP_DAYS, so that a newer GStreamer gets
its chance again).
"""

import os
import time
import urllib.parse

KEEP_DAYS = 30
KEEP_MAX = 200                   # addresses remembered at most

_open = {}                       # key -> count of readers on it in this process
_legacy = None                   # key -> time it was noted; None: not read yet


def _dir():
    from .config import CACHE_DIR
    return CACHE_DIR / "hlsguard"


def key(url):
    """The address without its query (tokens change from start to start)."""
    p = urllib.parse.urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}{p.path}"


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True              # it exists, but is not ours
    return True


def _read_legacy():
    out = {}
    try:
        lines = (_dir() / "legacy").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        t, _, k = line.partition(" ")
        try:
            out[k] = float(t)
        except ValueError:
            continue
    return out


def _write_legacy():
    try:
        d = _dir()
        d.mkdir(parents=True, exist_ok=True)
        items = sorted(_legacy.items(), key=lambda kv: kv[1])[-KEEP_MAX:]
        (d / "legacy").write_text("".join(f"{t:.0f} {k}\n" for k, t in items))
    except OSError:
        pass


def _load(now=None, log=None):
    """Read the addresses kept, after taking over those of crashed processes."""
    global _legacy
    now = time.time() if now is None else now
    _legacy = {k: t for k, t in _read_legacy().items()
               if now - t < KEEP_DAYS * 86400}
    found = []
    try:
        files = list(_dir().glob("open-*"))
    except OSError:
        files = []
    for f in files:
        try:
            pid = int(f.name.split("-", 1)[1])
        except ValueError:
            continue
        if pid == os.getpid() or _alive(pid):
            continue
        try:
            keys = [k for k in f.read_text().splitlines() if k]
            f.unlink()
        except OSError:
            continue
        for k in keys:
            _legacy[k] = now
            found.append(k)
    if found:
        _write_legacy()
        if log is not None:
            for k in found:
                log(f"{k}: LinDVB ended while hlsdemux2 read it (GStreamer crash?); "
                    f"it is read with the old hlsdemux from now on")


def wants_legacy(url, log=None):
    """Read *url* with the old hlsdemux (it crashed hlsdemux2 before)."""
    if _legacy is None:
        _load(log=log)
    return key(url) in _legacy


def _write_open():
    f = _dir() / f"open-{os.getpid()}"
    try:
        if _open:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("".join(f"{k}\n" for k in _open))
        else:
            f.unlink(missing_ok=True)
    except OSError:
        pass


def opened(url):
    """A reader starts reading *url* with hlsdemux2."""
    k = key(url)
    _open[k] = _open.get(k, 0) + 1
    _write_open()


def closed(url):
    """That reader stopped (or went over to the old hlsdemux)."""
    k = key(url)
    n = _open.get(k, 0) - 1
    if n > 0:
        _open[k] = n
    else:
        _open.pop(k, None)
    _write_open()


def closing():
    """LinDVB shuts down: what it still reads is not left behind by a crash."""
    _open.clear()
    _write_open()


def reset():
    """For the tests: forget what this process read."""
    global _legacy
    _open.clear()
    _legacy = None
