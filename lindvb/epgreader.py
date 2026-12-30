# SPDX-License-Identifier: GPL-2.0-or-later
"""Reads the stored guide (epg.json) in a separate Python process.

With half a million programmes, reading the file takes several seconds of
pure Python work (JSON, one Event per programme). In a thread of LinDVB that
work holds the interpreter lock, and every call of the main loop into GTK or
GStreamer has to wait for it again: during the start 1,400 such calls took
6.5 s instead of 3 ms and the window did not answer for up to 12 s (hang.log
of 25.12.). Another process has its own interpreter lock.

The reader writes frames to its standard output: a kind byte and an 8-byte
length, then a pickle. A part is a list of (key, source, [field tuple of
Event]), the last frame holds the file version. In LinDVB a thread waits for
the frames (it only waits, the lock is free meanwhile) and the main loop
turns them into events a few milliseconds at a time, so the window keeps
answering.

Run as ``python -m lindvb.epgreader < epg.json``: LinDVB opens the file
and hands it over as standard input.
"""

import gc
import os
import pickle
import queue
import struct
import subprocess
import sys
import threading
import time
from dataclasses import fields
from operator import attrgetter
from pathlib import Path

_HEAD = struct.Struct(">BQ")    # kind, length of the pickle
_PART, _END = 0, 1
PART_EVENTS = 2000            # programmes per part: a few ms for the main loop
SLICE = 0.008                 # seconds the main loop spends on parts at a time


def _fields():
    from .epg import Event
    return Event, attrgetter(*(f.name for f in fields(Event)))


# -- the reader process ---------------------------------------------------------

def main():
    from . import epg
    gc.disable()                      # nothing in here is cyclic
    epg.lower_priority()
    out = sys.stdout.buffer
    _Event, astuple = _fields()

    def send(kind, obj):
        blob = pickle.dumps(obj, pickle.HIGHEST_PROTOCOL)
        out.write(_HEAD.pack(kind, len(blob)))
        out.write(blob)

    part, n, version = [], 0, None
    try:
        try:
            version, items = epg.parse_guide(sys.stdin.buffer.read().decode("utf-8"))
            for key, src, evs in items:
                part.append((key, src, [astuple(e) for e in evs]))
                n += len(evs)
                if n >= PART_EVENTS:
                    send(_PART, part)
                    part, n = [], 0
        except epg.READ_ERRORS as e:  # a broken file: what came before stays
            sys.stderr.write(f"LinDVB guide reader: {e}\n")
        if part:
            send(_PART, part)
        send(_END, version)
        out.flush()
    except BrokenPipeError:           # LinDVB ended meanwhile
        os._exit(0)
    return 0


# -- in LinDVB -------------------------------------------------------------------

def command(module):
    """The process running *module*: this Python with this lindvb (also from a
    source folder), or None where no Python program can be started."""
    exe = sys.executable
    if not exe or not os.access(exe, os.X_OK):
        return None, None
    root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (root, env.get("PYTHONPATH")) if p)
    return [exe, "-m", module], env


def _command():
    return command("lindvb.epgreader")


def _read_exact(f, n):
    data = f.read(n)
    if len(data) != n:
        raise EOFError("guide reader: cut off")
    return data


def load(path, main_call, finish, fallback):
    """Read the guide file *path* in a reader process. The programmes come
    in on the main loop (*main_call*, e.g. GLib.idle_add); at the end
    ``finish(found, version)`` is called there, *found* being
    {key: {source: {start: Event}}}. When the process fails before the end,
    what came is dropped and *fallback()* runs in a thread instead (it reads
    the file in this process). False when no process could be started (the
    caller reads the file itself)."""
    cmd, env = _command()
    if cmd is None:
        return False
    started = time.monotonic()
    try:
        with open(path, "rb") as guide:      # the reader gets the open file
            proc = subprocess.Popen(cmd, stdin=guide, stdout=subprocess.PIPE,
                                    env=env, cwd=env["PYTHONPATH"].split(os.pathsep)[0])
    except (OSError, ValueError):
        return False

    Event, _astuple = _fields()
    parts = queue.Queue()
    lock = threading.Lock()
    state = {"scheduled": False, "found": {}, "events": 0}

    def pump():
        # on the main loop: turn parts into events for SLICE seconds, then
        # let the window draw and answer before the next ones
        until = time.monotonic() + SLICE
        found = state["found"]
        while time.monotonic() < until:
            with lock:
                if parts.empty():
                    state["scheduled"] = False
                    return False
                kind, value = parts.get_nowait()
            if kind == "part":
                for key, src, evs in pickle.loads(value):
                    found.setdefault(key, {})[src] = {t[0]: Event(*t) for t in evs}
                    state["events"] += len(evs)
            elif kind == "end":
                _log(f"stored guide read in a separate process: {state['events']} programmes "
                     f"in {time.monotonic() - started:.1f} s")
                return finish(found, value)
            else:                     # the process failed: read it here
                _log(f"guide reader process failed ({value}); reading the guide in LinDVB")
                state["found"] = {}
                threading.Thread(target=fallback, daemon=True, name="epg-load").start()
                return False
        return True

    def put(item):
        parts.put(item)
        with lock:
            if not state["scheduled"]:
                state["scheduled"] = True
                main_call(pump)

    def wait():
        # only waits for the pipe: the interpreter lock is free meanwhile
        f = proc.stdout
        try:
            while True:
                kind, size = _HEAD.unpack(_read_exact(f, _HEAD.size))
                blob = _read_exact(f, size)
                if kind == _END:
                    put(("end", pickle.loads(blob)))
                    break
                put(("part", blob))
        except Exception as e:        # cut off, killed, no Python there ...
            proc.kill()
            put(("failed", e))
        finally:
            f.close()
            proc.wait()

    threading.Thread(target=wait, daemon=True, name="epg-reader").start()
    return True


def _log(text):
    try:
        from . import debuglog
        debuglog.write("EPG", text)
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
