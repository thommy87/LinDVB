# SPDX-License-Identifier: GPL-2.0-or-later
"""Services whose PMT moves their streams to other PIDs (lindvb.pmtfollow):
SAT.1 Bayern on Astra 19.2°E points its PMT at PIDs 2047/2048/2051 during
its regional window and at the national 255/256/259 otherwise. LinDVB
showed no picture in the window (Alex, 30.12.2026); the capture now keeps
the buffer on the PIDs of the first PMT and switches at a picture start."""

from lindvb import pmtfollow
from lindvb.pmtfollow import PmtFollower, pair, parse_pmt, _crc32_mpeg

SID = 17507
PMT_PID = 103


def section(streams, pcr, version=0, sid=SID):
    """A PMT section: streams = [(stream_type, pid, descriptors)]."""
    body = b""
    for st, pid, desc in streams:
        body += bytes([st, 0xE0 | pid >> 8, pid & 0xFF, 0xF0 | len(desc) >> 8, len(desc) & 0xFF])
        body += desc
    length = 9 + len(body) + 4
    head = bytes([0x02, 0xB0 | length >> 8, length & 0xFF, sid >> 8, sid & 0xFF,
                  0xC1 | version << 1, 0, 0, 0xE0 | pcr >> 8, pcr & 0xFF, 0xF0, 0])
    sec = head + body
    crc = _crc32_mpeg(sec)
    return sec + crc.to_bytes(4, "big")


AC3 = b"\x6a\x01\x00"
TTX = b"\x56\x05deu\x09\x00"
NATIONAL = section([(0x06, 32, TTX), (0x02, 255, b""), (0x03, 256, b""), (0x06, 259, AC3)], 255)
REGIONAL = section([(0x06, 32, TTX), (0x02, 2047, b""), (0x03, 2048, b""), (0x06, 2051, AC3)],
                   2047, version=1)


def pmt_packet(sec, cc=0):
    return bytes([0x47, 0x40 | PMT_PID >> 8, PMT_PID & 0xFF, 0x10 | cc, 0]) + sec + \
        b"\xff" * (188 - 5 - len(sec))


def es_packet(pid, cc=0, start=False, rap=False, tag=0):
    """A packet of a stream: *start* begins a PES packet, *rap* with an
    MPEG-2 sequence header; *tag* marks the packet for the checks."""
    payload = b""
    if start:
        payload = b"\x00\x00\x01\xe0\x00\x00\x80\x00\x00"
        payload += b"\x00\x00\x01\xb3" if rap else b"\x00\x00\x01\x00"
    payload += bytes([tag]) * (184 - len(payload))
    return bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF, 0x10 | cc]) + payload


def packets(data):
    return [data[i:i + 188] for i in range(0, len(data), 188)]


def pid_of(pkt):
    return (pkt[1] & 0x1F) << 8 | pkt[2]


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def run(f, *pkts):
    data = b"".join(pkts)
    out = f.process(data)
    return packets(data if out is None else out)


def follower(clock=None):
    learnt = []
    f = PmtFollower(SID, PMT_PID, on_layout=learnt.append, clock=clock or Clock())
    return f, learnt


def test_parse_and_pair():
    nat, reg = parse_pmt(NATIONAL, SID), parse_pmt(REGIONAL, SID)
    assert nat.pcr_pid == 255 and [p for _k, p, _t in nat.streams] == [32, 255, 256, 259]
    assert parse_pmt(NATIONAL, 17500) is None
    assert parse_pmt(NATIONAL[:-1] + b"\x00", SID) is None        # broken CRC
    assert pair(nat, reg) == {32: 32, 2047: 255, 2048: 256, 2051: 259}
    h264 = parse_pmt(section([(0x1B, 2047, b""), (0x03, 2048, b"")], 2047), SID)
    assert pair(nat, h264) is None                                # another codec


def test_canonical_layout_passes_untouched():
    f, learnt = follower()
    pkts = [pmt_packet(NATIONAL), es_packet(255, start=True, rap=True), es_packet(256, start=True),
            es_packet(32, start=True), es_packet(255, cc=1)]
    assert f.process(b"".join(pkts)) is None
    assert learnt == [[32, 255, 256, 259]]
    assert f.process(b"".join(pkts[1:])) is None


def test_regional_window_switches_at_a_picture_start():
    clock = Clock()
    f, learnt = follower(clock)
    run(f, pmt_packet(NATIONAL), es_packet(255, start=True, rap=True, tag=1))
    # the PMT moves to the regional PIDs: the player keeps getting the first one
    out = run(f, pmt_packet(REGIONAL, cc=1))
    assert out == [pmt_packet(NATIONAL, cc=1)]
    assert learnt[-1] == [32, 2047, 2048, 2051]
    # no random access point yet: the national picture goes on, the new one waits
    out = run(f, es_packet(2047, cc=0, tag=2), es_packet(255, cc=1, tag=1),
              es_packet(2048, start=True, tag=3))
    assert [(pid_of(p), p[-1]) for p in out] == [(255, 1)]
    # a sequence header on 2047: held until the national PES packet ends
    out = run(f, es_packet(2047, cc=1, start=True, rap=True, tag=4), es_packet(2047, cc=2, tag=4),
              es_packet(255, cc=2, tag=1), es_packet(255, cc=3, start=True, tag=1),
              es_packet(2047, cc=3, tag=5))
    assert [(pid_of(p), p[-1]) for p in out] == [(255, 1), (255, 4), (255, 4), (255, 5)]
    assert out[1][1] & 0x40                                       # starts a PES packet
    # the sound follows the picture at its next PES start; national packets go
    out = run(f, es_packet(2048, cc=1, tag=6), es_packet(256, start=True, tag=7),
              es_packet(2048, cc=2, start=True, tag=8), es_packet(2048, cc=3, tag=8),
              es_packet(255, cc=4, start=True, rap=True, tag=1), es_packet(32, tag=9))
    assert [(pid_of(p), p[-1]) for p in out] == [(256, 7), (32, 9)]
    out = run(f, es_packet(256, start=True, tag=7), es_packet(2048, tag=10))
    assert [(pid_of(p), p[-1]) for p in out] == [(256, 8), (256, 8), (256, 10)]
    # the regional PMT again and again: always the national one goes on
    assert run(f, pmt_packet(REGIONAL, cc=2)) == [pmt_packet(NATIONAL, cc=2)]


def test_back_to_the_national_streams():
    clock = Clock()
    f, _ = follower(clock)
    run(f, pmt_packet(NATIONAL), es_packet(255, start=True, rap=True))
    run(f, pmt_packet(REGIONAL, cc=1))
    run(f, es_packet(2047, start=True, rap=True, tag=1), es_packet(2048, start=True, tag=1))
    clock.t += 1
    run(f, es_packet(2047, start=True, tag=1))                    # 255 silent: switched
    out = run(f, pmt_packet(NATIONAL, cc=2), es_packet(2047, tag=2),
              es_packet(255, start=True, rap=True, tag=3))
    assert out[0] == pmt_packet(NATIONAL, cc=2)
    # 2047 just ran: its packets go on until its PES packet ends, 255 waits
    assert [(pid_of(p), p[-1]) for p in out[1:]] == [(255, 2)]
    out = run(f, es_packet(2047, start=True, tag=4), es_packet(255, tag=5))
    assert [(pid_of(p), p[-1]) for p in out] == [(255, 3), (255, 5)]
    assert f.current is f.canonical and f._idle()
    # back on the canonical layout: the national packets go through untouched
    data = pmt_packet(NATIONAL, cc=3) + es_packet(255, tag=6) + es_packet(2047, tag=7)
    assert packets(f.process(data)) == packets(data)[:2]


def test_old_stream_that_goes_silent_lets_the_new_one_on():
    clock = Clock()
    f, _ = follower(clock)
    run(f, pmt_packet(NATIONAL), es_packet(255, start=True, rap=True))
    run(f, pmt_packet(REGIONAL, cc=1))
    out = run(f, es_packet(2047, start=True, rap=True, tag=1))
    assert [pid_of(p) for p in out] == []                         # held: 255 just ran
    clock.t += 1
    out = run(f, es_packet(2047, tag=2))
    assert [(pid_of(p), p[-1]) for p in out] == [(255, 1), (255, 2)]


def test_picture_without_random_access_point_switches_after_a_while():
    clock = Clock()
    f, _ = follower(clock)
    run(f, pmt_packet(NATIONAL))
    run(f, pmt_packet(REGIONAL, cc=1))
    assert run(f, es_packet(2047, start=True, tag=1)) == []
    clock.t += pmtfollow.RAP_TIMEOUT + 1
    out = run(f, es_packet(2047, start=True, tag=2))
    assert [(pid_of(p), p[-1]) for p in out] == [(255, 2)]


def test_a_layout_that_cannot_be_followed_goes_on_as_it_is():
    f, _ = follower()
    run(f, pmt_packet(NATIONAL))
    other = section([(0x1B, 2047, b""), (0x03, 2048, b"")], 2047, version=1)
    out = run(f, pmt_packet(other, cc=1), es_packet(2047, start=True, rap=True))
    assert out == [pmt_packet(other, cc=1), es_packet(2047, start=True, rap=True)]
    assert f.canonical.section == other


def test_other_services_and_disabled_follower_untouched():
    f, _ = follower()
    other = section([(0x02, 255, b"")], 255, sid=17500)
    data = pmt_packet(other) + es_packet(255)
    assert f.process(data) is None
    run(f, pmt_packet(NATIONAL))
    f.enabled = False
    data = pmt_packet(REGIONAL, cc=1) + es_packet(2047)
    assert f.process(data) is None


def test_continuity_counters_run_on_across_the_switch():
    clock = Clock()
    f, _ = follower(clock)
    cc = {255: 0, 2047: 7}

    def pkt(pid, **kw):
        cc[pid] = (cc[pid] + 1) & 15
        return es_packet(pid, cc=cc[pid], **kw)
    out = run(f, pmt_packet(NATIONAL), pkt(255, start=True, rap=True), pkt(255))
    out += run(f, pmt_packet(REGIONAL, cc=1), pkt(2047), pkt(255),
               pkt(2047, start=True, rap=True), pkt(255), pkt(2047), pkt(255, start=True),
               pkt(2047), pkt(2047, start=True), pkt(255))
    out += run(f, pmt_packet(NATIONAL, cc=2), pkt(255, start=True, rap=True), pkt(2047),
               pkt(2047, start=True), pkt(255), pkt(255, start=True), pkt(255))
    video = [p[3] & 15 for p in out if pid_of(p) == 255]
    jumps = [(a, b) for a, b in zip(video, video[1:]) if b != (a + 1) & 15]
    # one jump at most: where 255 is back on its own stream, at a PES start
    assert len(jumps) <= 1
    starts = [p for p in out if pid_of(p) == 255]
    for (a, b), i in zip(zip(video, video[1:]), range(1, len(video))):
        if b != (a + 1) & 15:
            assert starts[i][1] & 0x40
