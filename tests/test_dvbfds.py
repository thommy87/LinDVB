# SPDX-License-Identifier: GPL-2.0-or-later
import fcntl
import os

from lindvb import dvbfds


def _cloexec(fd):
    return bool(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)


def test_protect_marks_only_dvb_devices(tmp_path):
    """dvbsrc's descriptors (no O_CLOEXEC) must not reach the HbbTV browser's
    child processes; other inheritable descriptors stay as they are."""
    fake = tmp_path / "fd"
    fake.mkdir()
    dvb = os.open(tmp_path / "a", os.O_CREAT | os.O_RDWR)
    other = os.open(tmp_path / "b", os.O_CREAT | os.O_RDWR)
    try:
        os.set_inheritable(dvb, True)
        os.set_inheritable(other, True)
        os.symlink("/dev/dvb/adapter0/frontend0", fake / str(dvb))
        os.symlink(str(tmp_path / "b"), fake / str(other))
        os.symlink("/dev/dvb/adapter0/demux0", fake / "99999")     # gone meanwhile
        assert dvbfds.protect(str(fake)) == 1
        assert _cloexec(dvb)
        assert not _cloexec(other)
        assert dvbfds.protect(str(fake)) == 0
    finally:
        os.close(dvb)
        os.close(other)


def test_holders(tmp_path):
    for pid, target, comm in ((101, "/dev/dvb/adapter0/frontend0", "WebKitWebProces"),
                              (102, "/dev/null", "bash")):
        d = tmp_path / str(pid) / "fd"
        d.mkdir(parents=True)
        os.symlink(target, d / "7")
        (tmp_path / str(pid) / "comm").write_text(comm + "\n")
    (tmp_path / "self").mkdir()
    assert dvbfds.holders("/dev/dvb/adapter0/frontend0", proc=str(tmp_path)) == \
        [(101, "WebKitWebProces")]
    assert dvbfds.protect(str(tmp_path / "missing")) == 0
