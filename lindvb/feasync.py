# SPDX-License-Identifier: GPL-2.0-or-later
"""Read DVB frontends without blocking the user interface.

Every ioctl on a frontend waits for the kernel's lock of that frontend. Some
drivers hold it for a long time while they tune: the STB0899 of the TechniSat
SkyStar USB 2 HD CI (az6027) runs its whole signal search in the frontend's
kernel thread, over the slow I2C of the USB bridge, and an ioctl from another
program then waits up to a minute (issue #378). Reading sysfs files of a USB
device can wait for the device in the same way.

Done in the GTK main loop, such a call freezes the window. So:

* :class:`Poller` reads statistics in a thread of its own; the main loop only
  takes the latest result.
* :func:`bounded` runs a one-off query (the delivery systems, the card's name)
  in a thread and waits for it at most a moment. A slow answer is kept for the
  next call, which then gets it at once.
"""

import os
import threading
import time

# how long a one-off query may hold up its caller (seconds)
QUERY_TIMEOUT = 1.0


class Poller:
    """Calls *read* every *interval* seconds in a thread of its own.

    :meth:`latest` returns the last result at once (*initial* before the first
    one). *read* may raise OSError (counts as *initial*); returning None ends
    the polling. *close* runs in the thread once polling has ended, after the
    last call to *read*: a file descriptor is never closed under an ioctl that
    still waits on it.
    """

    def __init__(self, read, interval, close=None, initial=None, name="frontend"):
        self._read = read
        self.interval = interval
        self._close = close
        self._initial = {} if initial is None else initial
        self._latest = self._initial
        self.updated = None           # time.monotonic() of the last result
        self._stop = threading.Event()
        self.ended = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name=name)
        self._thread.start()

    def _run(self):
        try:
            while not self._stop.is_set():
                try:
                    value = self._read()
                except OSError:
                    value = self._initial
                if value is None or self._stop.is_set():
                    break
                self._latest = value
                self.updated = time.monotonic()
                self._stop.wait(self.interval)
        finally:
            if self._close is not None:
                try:
                    self._close()
                except OSError:
                    pass
            self.ended.set()

    @property
    def active(self):
        return not self.ended.is_set()

    def latest(self):
        return self._latest

    def stop(self):
        """End the polling; returns at once (the thread closes when its call returns)."""
        self._stop.set()


_cache = {}                 # key -> result of a finished query
_pending = {}               # key -> thread of a query that still runs
_lock = threading.Lock()


def device_key(adapter, frontend=0, root="/dev/dvb"):
    """Tells this frontend's device node apart from a later one at the same
    number (another stick plugged in): the node's inode and change time."""
    try:
        st = os.stat(f"{root}/adapter{adapter}/frontend{frontend}")
    except OSError:
        return None
    return st.st_ino, st.st_ctime_ns


def bounded(key, query, default, timeout=QUERY_TIMEOUT):
    """The result of *query()*, waiting for it at most *timeout* seconds.

    Results are kept per *key*. A query that takes longer goes on in its
    thread and the caller gets *default*; the next call with the same key
    returns the kept result once it is there. A key of None runs the query
    directly, without a thread and without keeping it.
    """
    if key is None:
        return query()
    with _lock:
        if key in _cache:
            return _cache[key]
        t = _pending.get(key)
        if t is None:
            def run():
                try:
                    value = query()
                except Exception:      # noqa: BLE001 - a failed query is not kept
                    with _lock:
                        _pending.pop(key, None)
                    return
                with _lock:
                    _cache[key] = value
                    _pending.pop(key, None)
            t = threading.Thread(target=run, daemon=True, name="frontend-query")
            _pending[key] = t
            t.start()
    t.join(timeout)
    with _lock:
        return _cache.get(key, default)


def forget():
    """Drop the kept results (tests; hardware changes are told by device_key)."""
    with _lock:
        _cache.clear()
