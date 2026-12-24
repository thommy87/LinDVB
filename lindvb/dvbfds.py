# SPDX-License-Identifier: GPL-2.0-or-later
"""The DVB device files LinDVB holds open, kept out of child processes.

GStreamer's dvbsrc opens the frontend, the demux filters and the DVR device
without O_CLOEXEC. The HbbTV browser (WebKit) starts its helper processes
with every descriptor of LinDVB that is not close-on-exec
(G_SUBPROCESS_FLAGS_INHERIT_FDS), so a web process started while a channel
plays kept the frontend open after LinDVB had let go of it: every later
tune of that tuner, and the channel search, failed with "Device or resource
busy" until LinDVB was closed. protect() marks these descriptors
close-on-exec; holders() names the processes that keep a device busy, for
the debug log.
"""

import fcntl
import os

DVB_DIR = "/dev/dvb/"


def protect(proc="/proc/self/fd"):
    """Mark every open DVB device file of this process close-on-exec.
    Returns how many were changed; never raises."""
    changed = 0
    try:
        names = os.listdir(proc)
    except OSError:
        return 0
    for name in names:
        try:
            if not os.readlink(f"{proc}/{name}").startswith(DVB_DIR):
                continue
            fd = int(name)
            flags = fcntl.fcntl(fd, fcntl.F_GETFD)
            if not flags & fcntl.FD_CLOEXEC:
                fcntl.fcntl(fd, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
                changed += 1
        except (OSError, ValueError):
            continue
    return changed


def holders(path, proc="/proc"):
    """[(pid, command name)] of the processes that have *path* open (those of
    this user; other users' are not readable)."""
    out = []
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            fds = os.listdir(f"{proc}/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"{proc}/{pid}/fd/{fd}") == path:
                    break
            except OSError:
                continue
        else:
            continue
        try:
            with open(f"{proc}/{pid}/comm") as f:
                comm = f.read().strip()
        except OSError:
            comm = "?"
        out.append((int(pid), comm))
    return out
