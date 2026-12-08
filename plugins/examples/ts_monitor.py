# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a stream observer.

Counts the TS packets per PID of every tuned channel and their continuity
errors, and shows the busiest PIDs of the live channel from the Plugins menu.
"""

import threading

NAME = "Example TS monitor"
VERSION = "2.0"
MIN_API = (1, 1)                # add_stream_observer

TS_PACKET = 188


class Counter:
    """feed() is called in GStreamer's streaming thread: no GTK calls in here."""

    def __init__(self, channel):
        self.channel = channel
        self.lock = threading.Lock()
        self.packets = {}
        self.cc_errors = {}
        self._cc = {}

    def feed(self, data):
        # whole 188-byte packets, starting with the sync byte
        with self.lock:
            for off in range(0, len(data), TS_PACKET):
                pid = ((data[off + 1] & 0x1F) << 8) | data[off + 2]
                self.packets[pid] = self.packets.get(pid, 0) + 1
                if pid == 0x1FFF or not data[off + 3] & 0x10:   # null / no payload
                    continue
                cc = data[off + 3] & 0x0F
                last = self._cc.get(pid)
                if last is not None and cc != (last + 1) & 0x0F and cc != last:
                    self.cc_errors[pid] = self.cc_errors.get(pid, 0) + 1
                self._cc[pid] = cc

    def close(self):
        if _live.get("counter") is self:
            _live.clear()

    def summary(self, top=4):
        with self.lock:
            busiest = sorted(self.packets.items(), key=lambda kv: -kv[1])[:top]
            return ", ".join(f"PID {pid}: {n} pkts, {self.cc_errors.get(pid, 0)} CC err"
                             for pid, n in busiest) or "no packets yet"


_counters = []                  # of all captures, newest last
_live = {}


def _make(channel):
    counter = Counter(channel)
    _counters.append(counter)
    del _counters[:-8]
    return counter


def _on_tuned(channel, _capture):
    for counter in reversed(_counters):
        if counter.channel is channel or getattr(counter.channel, "key", 0) == channel.key:
            _live["counter"] = counter
            return


def _show(app):
    counter = _live.get("counter")
    app.window.set_status(counter.summary() if counter else "No channel tuned")


def register(api):
    api.add_stream_observer("TS statistics", _make)
    api.add_hook("channel-tuned", _on_tuned)
    api.add_menu_action("Example: TS statistics", _show)
