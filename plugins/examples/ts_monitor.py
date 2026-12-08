# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: reading the transport stream.

Counts the TS packets per PID of the tuned channel and their continuity
errors, and shows the busiest PIDs from the Plugins menu.

This uses ``Capture.add_tap`` reached through the ``channel-tuned`` hook. That
is read-only access (the tap gets a copy of every buffer) and not yet a stable
part of the plugin API; see docs/PLUGIN_EXTENSION_CONCEPT.md.
"""

import threading

NAME = "Example TS monitor"
VERSION = "1.0"

TS_PACKET = 188


class Counter:
    """Called in GStreamer's streaming thread: no GTK calls in here."""

    def __init__(self):
        self.lock = threading.Lock()
        self.packets = {}
        self.cc_errors = {}
        self._cc = {}
        self._rest = b""

    def __call__(self, data):
        data = self._rest + data
        end = len(data) - len(data) % TS_PACKET
        self._rest = data[end:]
        with self.lock:
            for off in range(0, end, TS_PACKET):
                if data[off] != 0x47:
                    continue
                pid = ((data[off + 1] & 0x1F) << 8) | data[off + 2]
                self.packets[pid] = self.packets.get(pid, 0) + 1
                if pid == 0x1FFF or not data[off + 3] & 0x10:   # null / no payload
                    continue
                cc = data[off + 3] & 0x0F
                last = self._cc.get(pid)
                if last is not None and cc != (last + 1) & 0x0F and cc != last:
                    self.cc_errors[pid] = self.cc_errors.get(pid, 0) + 1
                self._cc[pid] = cc

    def summary(self, top=4):
        with self.lock:
            busiest = sorted(self.packets.items(), key=lambda kv: -kv[1])[:top]
            return ", ".join(f"PID {pid}: {n} pkts, {self.cc_errors.get(pid, 0)} CC err"
                             for pid, n in busiest) or "no packets yet"


_state = {"capture": None, "counter": None}


def _on_tuned(channel, capture):
    old_cap, old_counter = _state["capture"], _state["counter"]
    if old_cap is not None and old_counter is not None:
        old_cap.remove_tap(old_counter)
    _state["capture"], _state["counter"] = None, None
    if capture is None or not hasattr(capture, "add_tap"):
        return
    counter = Counter()
    capture.add_tap(counter)
    _state["capture"], _state["counter"] = capture, counter


def _on_stopped(_channel):
    _on_tuned(None, None)


def _show(app):
    counter = _state["counter"]
    app.window.set_status(counter.summary() if counter else "No channel tuned")


def register(api):
    api.add_hook("channel-tuned", _on_tuned)
    api.add_hook("playback-stopped", _on_stopped)
    api.add_hook("shutdown", lambda: _on_tuned(None, None))
    api.add_menu_action("Example: TS statistics", _show)
