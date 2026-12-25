# SPDX-License-Identifier: GPL-2.0-or-later
"""Stopping a GStreamer pipeline without hanging the caller (the UI).

GStreamer 1.24's old hlsdemux can deadlock inside itself when a segment
download fails (souphttpsrc posting the 403 while the URI downloader stops
it): setting such a pipeline to NULL never returns, and switching the
channel froze LinDVB for good (hang.log of 15.12.2026). The player and the
timeshift reader of internet streams (lindvb.ipstream) both stop their
pipelines here.

A pipeline that does not stop in time is left behind: kept referenced, so it
is never finalized while stuck (that would crash), and let go once it stops
after all. LinDVB cannot free one that never stops. From the STUCK_LIMIT-th
on, the listeners in ``on_too_many`` are told, so the user can be asked to
start LinDVB again instead of memory and threads growing unnoticed."""

import threading

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from . import debuglog  # noqa: E402

# How long the caller waits for a pipeline to stop before leaving it behind.
STOP_TIMEOUT = 2.0
# From this many pipelines left behind, the user is asked to restart.
STUCK_LIMIT = 3
stuck = []                      # pipelines that did not stop in time (kept alive)
# callables(count) told when a pipeline is left behind and STUCK_LIMIT or
# more are stuck (the main window shows a hint)
on_too_many = []


def too_many():
    return len(stuck) >= STUCK_LIMIT


def stop_pipeline(pipeline, timeout=None, what="pipeline"):
    """Set *pipeline* to NULL on a thread of its own and wait *timeout*
    seconds (STOP_TIMEOUT) for it. True when it stopped; False when it was
    left behind. On success the caller holds the last reference again, so the
    pipeline is finalized on the caller's thread as before."""
    if timeout is None:
        timeout = STOP_TIMEOUT
    box = [pipeline]                # the worker reaches it only through here
    lock = threading.Lock()
    state = {"done": False, "abandoned": False}
    finished = threading.Event()

    def work():
        box[0].set_state(Gst.State.NULL)
        with lock:
            state["done"] = True
            if state["abandoned"]:  # given up on: let go of it on the main thread
                GLib.idle_add(_forget, box[0])
        finished.set()

    threading.Thread(target=work, name="lindvb-stop", daemon=True).start()
    finished.wait(timeout)
    with lock:
        if state["done"]:
            box.clear()
            return True
        state["abandoned"] = True
    stuck.append(pipeline)
    print(f"LinDVB: the {what} did not stop within {timeout:.0f} s "
          f"(GStreamer hangs); leaving it behind")
    debuglog.write("Player", f"the {what} did not stop within {timeout:.0f} s "
                             f"(GStreamer hangs); left behind, {len(stuck)} stuck so far")
    if too_many():
        for listener in list(on_too_many):
            try:
                listener(len(stuck))
            except Exception as e:  # noqa: BLE001 - a hint must not break the stop
                debuglog.write("Player", f"stuck pipeline hint failed: {e}")
    return False


def _forget(pipeline):
    if pipeline in stuck:
        stuck.remove(pipeline)
        debuglog.write("Player", "a pipeline left behind has stopped after all")
    return False
