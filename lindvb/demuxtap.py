# SPDX-License-Identifier: GPL-2.0-or-later
"""Reading a local tuner's transport stream in large chunks.

GStreamer's dvbsrc polls the DVR device and reads whatever is there, and a
USB tuner hands the kernel a few packets with every URB: on Alex's TerraTec
Cinergy S2 that came to about 1,500 poll() and read() calls a second of
1.2 KB each, and the thread of dvbsrc used about 22 % of a core on an
i5-4430 (Das Erste HD, 28.12.2026), two thirds of it in the kernel.

:class:`DemuxTap` takes the stream from a demux filter of its own instead
(``DMX_OUT_TSDEMUX_TAP``: the packets of all its PIDs, in order, read from
the demux device itself), with a buffer of a few megabytes, and waits a
little after each read, so one read takes what came in that time: a few
dozen reads a second. dvbsrc still tunes, holds the frontend and posts the
lock; it then only passes the PAT (see lindvb.tuner.Capture).

Plain Linux DVB API v5 through ioctls, so it can be tested with fake ioctls
and no hardware.
"""

import ctypes
import errno
import fcntl
import os
import time

from . import fdwait
from .directtune import (ALL_PIDS, DMX_IMMEDIATE_START, DMX_IN_FRONTEND, DMX_PES_OTHER,
                         DMX_SET_BUFFER_SIZE, DMX_SET_PES_FILTER, DmxPesFilterParams)

DMX_OUT_TSDEMUX_TAP = 3
DMX_STOP = (ord("o") << 8) | 42
# _IOW('o', 51, __u16) and _IOW('o', 52, __u16)
DMX_ADD_PID = (1 << 30) | (ctypes.sizeof(ctypes.c_uint16) << 16) | (ord("o") << 8) | 51
DMX_REMOVE_PID = (1 << 30) | (ctypes.sizeof(ctypes.c_uint16) << 16) | (ord("o") << 8) | 52

# the filter's buffer: the default (8 KB) would overflow while the reader waits
BUFFER = 4 * 1024 * 1024
# what one read takes at most, and how long the reader waits after a read
# that emptied the buffer (a whole DVB-S2 transponder brings about 1 MB in it)
CHUNK = 188 * 2048
PAUSE = 0.02


def parse_pids(pids):
    """The PIDs of a dvbsrc "pids" string ("0:16:17", "8192" = everything)."""
    out = {int(x) for x in str(pids).split(":") if x.strip().isdigit()}
    return {ALL_PIDS} if any(p >= ALL_PIDS for p in out) else out


class DemuxTap:
    """One demux filter that passes the PIDs of a capture, from :meth:`open`
    to :meth:`close`."""

    def __init__(self, adapter, demux=0, root="/dev/dvb", opener=os.open, closer=os.close,
                 ioctl=fcntl.ioctl, reader=os.read, sleep=time.sleep, pause=PAUSE):
        self.path = f"{root}/adapter{adapter}/demux{demux}"
        self._open, self._close, self._ioctl = opener, closer, ioctl
        self._read, self._sleep, self.pause = reader, sleep, pause
        self.fd = None
        self.pids = set()

    def open(self, pids):
        """Open the demux and start the filter for *pids* (a dvbsrc "pids"
        string or a set). Raises OSError, for instance on a kernel or driver
        without multi-PID filters: the caller then lets dvbsrc read."""
        want = parse_pids(pids) if isinstance(pids, str) else set(pids)
        if not want:
            raise OSError(errno.EINVAL, "no PIDs")
        fd = self._open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            self._ioctl(fd, DMX_SET_BUFFER_SIZE, BUFFER)
            self._start(fd, want)
        except OSError:
            self._close(fd)
            raise
        self.fd, self.pids = fd, want

    def _start(self, fd, want):
        first, *rest = sorted(want)
        params = DmxPesFilterParams(pid=first, input=DMX_IN_FRONTEND, output=DMX_OUT_TSDEMUX_TAP,
                                    pes_type=DMX_PES_OTHER, flags=DMX_IMMEDIATE_START)
        self._ioctl(fd, DMX_SET_PES_FILTER, params)
        for pid in rest:
            self._ioctl(fd, DMX_ADD_PID, ctypes.c_uint16(pid))

    def set_pids(self, pids):
        """Pass these PIDs from now on. Raises OSError."""
        want = parse_pids(pids) if isinstance(pids, str) else set(pids)
        fd = self.fd
        if fd is None or not want or want == self.pids:
            return
        if ALL_PIDS in want or ALL_PIDS in self.pids:
            # the whole transponder is a filter of its own: set it up anew
            self._ioctl(fd, DMX_STOP, 0)
            self._start(fd, want)
        else:
            for pid in sorted(want - self.pids):
                self._ioctl(fd, DMX_ADD_PID, ctypes.c_uint16(pid))
            for pid in sorted(self.pids - want):
                self._ioctl(fd, DMX_REMOVE_PID, ctypes.c_uint16(pid))
        self.pids = want

    def read_loop(self, deliver):
        """Read until :meth:`close`, calling *deliver(bytes)*. A full buffer
        (EOVERFLOW) loses some packets, and reading goes on."""
        while True:
            fd = self.fd
            if fd is None:
                return
            try:
                if not fdwait.readable([fd], 0.5):
                    continue
                data = self._read(fd, CHUNK)
            except OSError as e:
                if e.errno in (errno.EOVERFLOW, errno.EAGAIN, errno.EINTR):
                    continue
                return                # closed under us, or the device is gone
            except ValueError:
                return
            if data:
                deliver(data)
            if len(data) < CHUNK:
                self._sleep(self.pause)   # let the next packets gather

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                self._close(fd)
            except OSError:
                pass
