# SPDX-License-Identifier: GPL-2.0-or-later
"""Writes where the program hangs when its main loop stops answering.

A timer on the GTK main loop notes the time every second; a thread checks it.
If the main loop has not run for ``STALL`` seconds, the stacks of all threads
are written to ``~/.cache/lindvb/hang.log`` (once per hang), so a freeze can be
traced even when the program has to be killed afterwards.

A freeze inside GTK or the graphics driver shows only "Gio.run" in those
stacks. For it the report also says whether the main thread computes or waits,
in which system call, and which library functions are on its stack (native()).
"""

import ctypes
import faulthandler
import os
import struct
import sys
import threading
import time

from gi.repository import GLib

# the desktop offers to end a program that has not answered for about 5 s
STALL = 4.0
STACK_BYTES = 32 * 1024         # how much of the main thread's stack is looked at
STACK_NAMES = 40                # functions named at most


class _DlInfo(ctypes.Structure):
    _fields_ = [("fname", ctypes.c_char_p), ("fbase", ctypes.c_void_p),
                ("sname", ctypes.c_char_p), ("saddr", ctypes.c_void_p)]


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return ""


def _cpu_ticks(task):
    """(state, CPU ticks used) of a thread from its stat file."""
    parts = _read(f"{task}/stat").rpartition(")")[2].split()
    return (parts[0], int(parts[11]) + int(parts[12])) if len(parts) > 12 else ("?", 0)


def _stack_functions(sp):
    """Names of the functions whose return addresses lie on the stack from
    *sp* up: "library(function+offset)". Read from memory without unwinding,
    so left-over addresses of earlier calls can be among them."""
    code, end = [], 0
    for line in _read("/proc/self/maps").splitlines():
        span, perms = line.split(None, 2)[:2]
        lo, hi = (int(x, 16) for x in span.split("-"))
        if lo <= sp < hi:
            end = hi
        if "x" in perms:
            code.append((lo, hi))
    if not end:
        return []
    with open("/proc/self/mem", "rb", buffering=0) as mem:
        mem.seek(sp)
        data = mem.read(min(STACK_BYTES, end - sp))
    dladdr = ctypes.CDLL(None).dladdr
    dladdr.argtypes = [ctypes.c_void_p, ctypes.POINTER(_DlInfo)]
    out, info = [], _DlInfo()
    for (addr,) in struct.iter_unpack("P", data[:len(data) // 8 * 8]):
        if not any(lo <= addr < hi for lo, hi in code) or not dladdr(addr, ctypes.byref(info)):
            continue
        lib = os.path.basename((info.fname or b"?").decode(errors="replace"))
        if lib.startswith(("python", "libpython")):
            continue                    # the Python stack is in the report already
        if info.sname:
            name = f"{lib}({info.sname.decode(errors='replace')}+{addr - info.saddr:#x})"
        else:
            name = f"{lib}(+{addr - (info.fbase or 0):#x})"
        if name not in out:
            out.append(name)
            if len(out) >= STACK_NAMES:
                break
    return out


def native(tid, pause=0.3):
    """What thread *tid* of this process does outside of Python (Linux)."""
    task = f"/proc/self/task/{tid}"
    _state, before = _cpu_ticks(task)
    time.sleep(pause)
    state, after = _cpu_ticks(task)
    call = _read(f"{task}/syscall").split()
    lines = [f"  state {state}, {after - before} CPU ticks in {pause} s "
             f"({'computing' if after - before > pause * 50 else 'waiting'}), "
             f"kernel: {_read(f'{task}/wchan') or '-'}, system call: {' '.join(call[:4]) or '-'}"]
    if len(call) >= 3 and struct.calcsize("P") == 8:
        lines += [f"    {name}" for name in _stack_functions(int(call[-2], 16))]
    return "\n".join(lines) + "\n"


class Watchdog:
    def __init__(self, path, stall=STALL):
        self.path = path
        self.stall = stall
        self.beat = time.monotonic()
        self.reported = False
        self.file = None
        self.closing = False             # LinDVB is shutting down (closing())
        self._stop = threading.Event()

    def start(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            big = self.path.exists() and self.path.stat().st_size > 1_000_000
            self.file = open(self.path, "w" if big else "a", buffering=1)
        except OSError:
            return False
        try:
            faulthandler.enable(self.file)       # crashes (segfaults) too
        except (RuntimeError, ValueError):
            pass
        GLib.timeout_add_seconds(1, self._heartbeat)
        threading.Thread(target=self._watch, name="lindvb-watchdog", daemon=True).start()
        return True

    def stop(self):
        self._stop.set()

    def _heartbeat(self):
        self.beat = time.monotonic()
        if self.reported:
            self.reported = False
            self._write(f"main loop running again at {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        return not self._stop.is_set()

    def _write(self, text):
        try:
            self.file.write(text)
            self.file.flush()
        except (OSError, ValueError):
            pass

    def _watch(self):
        while not self._stop.wait(1.0):
            stalled = time.monotonic() - self.beat
            if stalled > self.stall and not self.reported:
                self.reported = True
                what = "shutdown taking" if self.closing else "not responding for"
                self._write(f"=== LinDVB {what} {stalled:.0f} s at "
                            f"{time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
                try:
                    faulthandler.dump_traceback(self.file, all_threads=True)
                except (OSError, ValueError):
                    pass
                self._write("\n")
                try:
                    self._write("Main thread outside of Python:\n"
                                + native(threading.main_thread().native_id) + "\n")
                except Exception as e:  # noqa: BLE001 - the report above is complete
                    self._write(f"  not known: {e}\n\n")
                if self.closing:
                    print(f"LinDVB is taking long to shut down; details in {self.path}",
                          file=sys.stderr)
                else:
                    print(f"LinDVB is not responding; details in {self.path}", file=sys.stderr)


current = None                   # the running Watchdog (start())


def start(path):
    global current
    dog = Watchdog(path)
    current = dog if dog.start() else None
    return current


def closing():
    """LinDVB shuts down: the main loop runs no more from here on, so a later
    report says that the shutdown takes long (with where it is), not that
    LinDVB stopped responding (issue 205)."""
    if current is not None:
        current.closing = True
        current.beat = time.monotonic()
