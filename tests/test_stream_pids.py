# SPDX-License-Identifier: GPL-2.0-or-later
"""Stream PIDs learnt from the PMT for channels the list knows only by their PMT PID."""
import zlib

import pytest

pytest.importorskip("gi")

from lindvb.channels import Channel  # noqa: E402
from lindvb.tuner import learn_stream_pids  # noqa: E402


def pmt_section(sid, pcr, streams):
    body = bytes([sid >> 8, sid & 0xFF, 0xC1, 0, 0, 0xE0 | pcr >> 8, pcr & 0xFF, 0xF0, 0])
    for st, pid in streams:
        body += bytes([st, 0xE0 | pid >> 8, pid & 0xFF, 0xF0, 0])
    length = len(body) + 4
    head = bytes([0x02, 0xB0 | length >> 8, length & 0xFF]) + body
    return head + zlib.crc32(head).to_bytes(4, "big")


def channel(**kw):
    c = Channel("ARD alpha HD", delsys="dvb-s2", frequency=11052, polarity="h",
                sid=10377, pmt_pid=5420)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


SECTION = pmt_section(10377, 0x152D, [(0x1B, 0x152D), (0x03, 0x152E), (0x03, 0x152F)])


def test_a_channel_without_stream_pids_learns_them():
    c = channel()
    assert not c.has_stream_pids()
    fields = learn_stream_pids(c, SECTION)
    assert fields is not None
    assert c.video_pid == 0x152D and c.audio_pids == [0x152E, 0x152F]
    assert c.pcr_pid == 0x152D and c.has_stream_pids()
    assert fields["video_pid"] == 0x152D and fields["audio_pids"] == [0x152E, 0x152F]
    assert 8192 not in c.pids()


def test_known_stream_pids_stay():
    c = channel(video_pid=100, audio_pids=[101])
    assert learn_stream_pids(c, SECTION) is None
    assert c.video_pid == 100 and c.audio_pids == [101]


def test_the_pmt_of_another_service_is_ignored():
    c = channel(sid=10376)
    assert learn_stream_pids(c, SECTION) is None
    assert not c.has_stream_pids()


def test_a_broken_section_is_ignored():
    c = channel()
    assert learn_stream_pids(c, SECTION[:5]) is None
    assert not c.has_stream_pids()
