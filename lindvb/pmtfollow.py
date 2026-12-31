# SPDX-License-Identifier: GPL-2.0-or-later
"""Follow a service whose PMT moves its streams to other PIDs, before the buffer.

Some broadcasters switch a service to other elementary streams for a while
without changing anything else: the regional variants of SAT.1 on Astra
19.2°E (SAT.1 Bayern, SAT.1 NRW, ...) carry the national picture on PID 255
and, during their regional window, a PMT that points at PIDs 2047/2048/2051.
A receiver simply points its decoders at the new PIDs. LinDVB filtered only
the PIDs of its channel list, and even with them the player's demuxer
rebuilt the whole program on every PMT change (a gap, error messages).

PmtFollower runs in the capture, between tsparse and the buffer, and keeps
the stream the buffer gets steady: the first PMT of the service is the
"canonical" layout. When a later PMT moves the streams, the packets of the
new PIDs go on under the canonical PIDs, the PMT packets are replaced by the canonical PMT and the packets
of PIDs that left the program are dropped. The player, the timeshift buffer
and recordings see one program that never changes; only the pictures and
sound in it do.

The switch is made where it shows least: the picture moves over at a random
access point of the new stream (a sequence header, an IDR picture) while the
old stream goes on until its next PES packet starts, so no picture is cut in
half; sound and the other streams follow the picture at their next PES start.
The continuity counters of a canonical PID run on across a switch, so the
demuxer sees one unbroken stream; back on its own stream, a PID keeps its
own counters from its next PES start.

A PMT that cannot be followed (another video codec, a PCR that moves apart
from its stream, a PMT longer than one TS packet) goes on as it is: the
player then rebuilds the program as before.
"""

import re
import time

TS_PACKET = 188
TS_SYNC = 0x47

# stream_type -> kind; streams are paired by kind, in their order in the PMT
_VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x42, 0xD1, 0xEA}
_AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x81, 0x87}
# the descriptors that tell what a private stream (stream_type 6) carries
_PRIVATE_TAGS = (0x6A, 0x7A, 0x7B, 0x7C, 0x7F, 0x56, 0x59, 0x46)

# how long the picture waits for a random access point of the new stream, and
# how long an old stream may stay silent before the new one goes on without it
RAP_TIMEOUT = 2.0
SILENT_TIMEOUT = 0.3
QUIET_PACKETS = 300                   # ... or while this many packets of the service passed
HOLD_LIMIT = 6000                     # packets held back for one stream at most


def _crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else \
                (crc << 1) & 0xFFFFFFFF
    return crc


def kind_of(stream_type, descriptors):
    """What a PMT stream is, for pairing the streams of two PMTs."""
    if stream_type in _VIDEO_TYPES:
        return ("video", stream_type)
    if stream_type in _AUDIO_TYPES:
        return ("audio", stream_type)
    if stream_type == 0x06:
        tags = set()
        i = 0
        while i + 2 <= len(descriptors):
            tags.add(descriptors[i])
            i += 2 + descriptors[i + 1]
        for tag in _PRIVATE_TAGS:
            if tag in tags:
                return ("private", tag)
        return ("private", 0)
    return ("other", stream_type)


class Layout:
    """The streams of one PMT section of the service."""

    __slots__ = ("section", "version", "pcr_pid", "streams")

    def __init__(self, section, version, pcr_pid, streams):
        self.section = section         # the whole section, CRC included
        self.version = version
        self.pcr_pid = pcr_pid
        self.streams = streams         # [(kind, pid, stream_type)]

    @property
    def pids(self):
        return ({pid for _k, pid, _t in self.streams} | {self.pcr_pid}) - {0x1FFF}

    def same_streams(self, other):
        return other is not None and self.pcr_pid == other.pcr_pid and \
            self.streams == other.streams


def parse_pmt(section, sid):
    """A Layout of *section* (bytes of one PMT section), or None when it is
    not a valid, current PMT of the service *sid*."""
    if len(section) < 16 or section[0] != 0x02:
        return None
    length = ((section[1] & 0x0F) << 8) | section[2]
    if length + 3 > len(section) or length < 13:
        return None
    section = bytes(section[:length + 3])
    if ((section[3] << 8) | section[4]) != sid or not section[5] & 1 or section[6] or section[7]:
        return None
    if _crc32_mpeg(section) != 0:
        return None
    pcr = ((section[8] & 0x1F) << 8) | section[9]
    info = ((section[10] & 0x0F) << 8) | section[11]
    i = 12 + info
    end = length + 3 - 4
    streams = []
    while i + 5 <= end:
        st = section[i]
        pid = ((section[i + 1] & 0x1F) << 8) | section[i + 2]
        es = ((section[i + 3] & 0x0F) << 8) | section[i + 4]
        streams.append((kind_of(st, section[i + 5:i + 5 + es]), pid, st))
        i += 5 + es
    return Layout(section, (section[5] >> 1) & 0x1F, pcr, streams)


def pair(canonical, current):
    """{current PID: canonical PID} for the streams of *current* carried under
    the PIDs of *canonical*, or None when *current* cannot be followed."""
    vids = [s for s in canonical.streams if s[0][0] == "video"]
    cur_vids = [s for s in current.streams if s[0][0] == "video"]
    if len(vids) != len(cur_vids) or [s[0] for s in vids] != [s[0] for s in cur_vids]:
        return None                    # another picture: the player has to rebuild
    mapping = {}
    by_kind = {}
    for s in canonical.streams:
        by_kind.setdefault(s[0], []).append(s[1])
    used = {}
    for kind, pid, _st in current.streams:
        n = used.get(kind, 0)
        used[kind] = n + 1
        targets = by_kind.get(kind, [])
        if n < len(targets):
            if pid in mapping and mapping[pid] != targets[n]:
                return None
            mapping[pid] = targets[n]
    es_cur = {pid for _k, pid, _t in current.streams}
    es_can = {pid for _k, pid, _t in canonical.streams}
    if current.pcr_pid in es_cur or canonical.pcr_pid in es_can:
        if mapping.get(current.pcr_pid) != canonical.pcr_pid:
            return None                # the clock would move to another stream
    elif current.pcr_pid != 0x1FFF and canonical.pcr_pid != 0x1FFF:
        mapping[current.pcr_pid] = canonical.pcr_pid
    if len(set(mapping.values())) != len(mapping):
        return None
    return mapping


def _payload(pkt):
    """Offset of the payload in the packet *pkt*, or None without one."""
    afc = (pkt[3] >> 4) & 3
    if not afc & 1:
        return None
    off = 4
    if afc & 2:
        off += 1 + pkt[4]
    return off if off < TS_PACKET else None


def is_random_access(pkt, stream_type):
    """A picture stream can be entered at this packet: it starts a PES packet
    with a sequence header (MPEG-1/2), an SPS or IDR (H.264) or a parameter
    set or IRAP picture (HEVC); or the adaptation field says so."""
    if not pkt[1] & 0x40:
        return False
    if (pkt[3] >> 4) & 2 and pkt[4] and pkt[5] & 0x40:
        return True                    # random_access_indicator
    off = _payload(pkt)
    if off is None or pkt[off:off + 3] != b"\x00\x00\x01" or off + 9 > TS_PACKET:
        return False
    es = bytes(pkt[off + 9 + pkt[off + 8]:])
    i = es.find(b"\x00\x00\x01")
    while 0 <= i < len(es) - 3:
        code = es[i + 3]
        if stream_type in (0x01, 0x02):
            if code == 0xB3:
                return True
        elif stream_type == 0x1B:
            if code & 0x1F in (5, 7):
                return True
        elif stream_type == 0x24:
            if (code >> 1) & 0x3F in (16, 17, 18, 19, 20, 21, 32, 33):
                return True
        else:
            return True                # a codec this does not know: any PES start
        i = es.find(b"\x00\x00\x01", i + 3)
    return False


def _pid_pattern(pids):
    """A regular expression that finds the TS headers of *pids*."""
    alts = []
    for pid in sorted(pids):
        hi, lo = (pid >> 8) & 0x1F, pid & 0xFF
        his = b"".join(re.escape(bytes([hi | f])) for f in (0x00, 0x20, 0x40, 0x60,
                                                              0x80, 0xA0, 0xC0, 0xE0))
        alts.append(b"[" + his + b"]" + re.escape(bytes([lo])))
    return re.compile(b"\\x47(?:" + b"|".join(alts) + b")", re.S)


class PmtFollower:
    """Keeps one service on the PIDs of its first PMT (see the module text).

    process() takes whole TS packets (bytes) and returns what goes on, or None
    when they go on unchanged. on_layout(pids) is called (in the streaming
    thread) with the PIDs of the first PMT and of every PMT that moves the
    streams."""

    def __init__(self, sid, pmt_pid, on_layout=None, clock=time.monotonic):
        self.sid = sid
        self.pmt_pid = pmt_pid
        self.on_layout = on_layout
        self.clock = clock
        self.enabled = True
        self.reset()

    def reset(self):
        self.canonical = None          # Layout of the PIDs the buffer gets
        self.current = None            # Layout the broadcaster sends now
        self.kinds = {}                # canonical PID -> (kind, stream type)
        self.known = set()             # PIDs of all layouts seen (dropped unless used)
        self.active = {}               # canonical PID -> PID that feeds it now
        self.pending = {}              # canonical PID -> (new PID, since)
        self.held = {}                 # canonical PID -> (new PID, [packets held])
        self.seen = {}                 # PID -> when its last packet came
        self.count = 0                 # packets of the service looked at
        self.seen_at = {}              # PID -> self.count at its last packet
        self.cc = {}                   # canonical PID -> continuity counter last sent
        self.renumber = set()          # canonical PIDs whose counters are rewritten
        self._pmt_out = None           # the canonical PMT packet payload
        self._pattern = None
        self._pattern_pids = None
        self.switches = 0              # PMT changes followed (debug log)

    # -- the PMT ---------------------------------------------------------------------
    def _canonical_packet(self, pkt):
        """*pkt* (a PMT packet) carrying the canonical section instead."""
        if self._pmt_out is None:
            sec = self.canonical.section
            self._pmt_out = bytes([0]) + sec + b"\xff" * (TS_PACKET - 5 - len(sec))
        return bytes([TS_SYNC, pkt[1] | 0x40, pkt[2], 0x10 | (pkt[3] & 0x0F)]) + self._pmt_out

    def _on_pmt(self, pkt):
        """A packet of the PMT PID: what goes on in its place (None: itself)."""
        off = _payload(pkt)
        if off is None or not pkt[1] & 0x40 or off + 4 > TS_PACKET:
            return None
        start = off + 1 + pkt[off]
        if start + 3 > TS_PACKET:
            return None
        length = ((pkt[start + 1] & 0x0F) << 8) | pkt[start + 2]
        raw = pkt[start:start + 3 + length]
        if self.current is not None and raw == self.current.section:
            # the PMT the broadcaster sends now, again (ten times a second)
            return None if self.current is self.canonical else self._canonical_packet(pkt)
        layout = parse_pmt(raw, self.sid) if start + 3 + length <= TS_PACKET else None
        if layout is None:
            return None                # another service's PMT, or longer than a packet
        if self.canonical is None:
            self._adopt(layout)
            return None
        if layout.same_streams(self.canonical):
            mapping = {pid: pid for pid in layout.pids}
        else:
            mapping = pair(self.canonical, layout)
        if mapping is None:
            # cannot be followed: this layout becomes the canonical one
            self._adopt(layout, keep_known=True)
            return None
        self.current = self.canonical if layout.section == self.canonical.section else layout
        self.known |= layout.pids
        self.held = {}
        self.pending = {}
        now = self.clock()
        for src, dst in mapping.items():
            old = self.active.get(dst)
            if old != src:
                self.pending[dst] = (src, now)
                if old is not None:
                    self.seen[old] = now   # the old stream is taken to run on
                    self.seen_at[old] = self.count
        for dst in list(self.active):
            if dst not in mapping.values():
                del self.active[dst]   # a canonical stream the broadcaster left out
        self.switches += 1
        if self.on_layout is not None:
            self.on_layout(sorted(layout.pids))
        return self._canonical_packet(pkt)

    def _adopt(self, layout, keep_known=False):
        known = self.known if keep_known else set()
        on_layout = self.on_layout
        self.reset()
        self.canonical = self.current = layout
        self.known = known | layout.pids
        self.kinds = {pid: (kind, st) for kind, pid, st in layout.streams}
        self.active = {pid: pid for pid in layout.pids}
        if len(layout.section) > TS_PACKET - 5:
            self.canonical = self.current = None   # cannot be put into one packet
            self.known, self.active = set(), {}
            return
        if on_layout is not None:
            on_layout(sorted(layout.pids))

    # -- the streams -----------------------------------------------------------------
    def _out(self, pkt, dst, src):
        """*pkt* of *src* as a packet of the canonical PID *dst*, its continuity
        counter running on from the packets sent before under *dst*."""
        if src != dst:
            self.renumber.add(dst)
        elif dst in self.renumber and pkt[1] & 0x40:
            # back on its own stream at a PES start: its counters go on from
            # here (a jump at a PES start costs the demuxer nothing)
            self.renumber.discard(dst)
        if dst not in self.renumber:
            self.cc[dst] = pkt[3] & 0x0F
            return pkt
        last = self.cc.get(dst)
        if last is None:
            cc = pkt[3] & 0x0F
        elif (pkt[3] >> 4) & 1:
            cc = (last + 1) & 0x0F
        else:
            cc = last                  # adaptation field only: the counter stays
        self.cc[dst] = cc
        return bytes([TS_SYNC, (pkt[1] & 0xE0) | (dst >> 8), dst & 0xFF,
                      (pkt[3] & 0xF0) | cc]) + bytes(pkt[4:])

    def _gone(self, pid, now):
        """The stream *pid* stopped: nothing of it for a while, or while many
        packets of the service passed."""
        if pid is None:
            return True
        return now - self.seen.get(pid, 0) > SILENT_TIMEOUT or \
            self.count - self.seen_at.get(pid, -QUIET_PACKETS - 1) > QUIET_PACKETS

    def _video_waiting(self):
        return any(self.kinds.get(d, (("",),))[0][0] == "video" for d in
                   list(self.pending) + list(self.held))

    def _may_switch(self, dst, now):
        kind = self.kinds.get(dst, (("pcr",), 0))[0][0]
        return kind == "video" or not self._video_waiting() or \
            self._gone(self.active.get(dst), now)

    def _switch_point(self, pkt, dst, since, now):
        kind, st = self.kinds.get(dst, (("pcr",), 0))
        if kind[0] == "video":
            if is_random_access(pkt, st):
                return True
            return now - since > RAP_TIMEOUT and bool(pkt[1] & 0x40)
        if kind[0] == "pcr":
            return True
        return bool(pkt[1] & 0x40)

    def _flush(self, dst):
        src, packets = self.held.pop(dst)
        self.active[dst] = src
        return b"".join(self._out(p, dst, src) for p in packets)

    def _on_stream(self, pkt, pid, now):
        """A packet of a PID of the service: what goes on in its place."""
        self.seen[pid] = now
        self.count += 1
        self.seen_at[pid] = self.count
        out = []
        consumed = False
        for dst, (src, since) in list(self.pending.items()):
            if src != pid or not self._may_switch(dst, now):
                continue
            if not self._switch_point(pkt, dst, since, now):
                consumed = True
                continue
            del self.pending[dst]
            old = self.active.get(dst)
            if old is None or old == src or self._gone(old, now):
                self.active[dst] = src
                out.append(self._out(pkt, dst, src))
            else:
                self.held[dst] = (src, [pkt])
            consumed = True
        for dst, (src, packets) in list(self.held.items()):
            if src == pid and not consumed:
                packets.append(pkt)
                consumed = True
                if len(packets) > HOLD_LIMIT or self._gone(self.active.get(dst), now):
                    out.append(self._flush(dst))
        if not consumed:
            for dst, src in list(self.active.items()):
                if src != pid:
                    continue
                if dst in self.held:
                    if pkt[1] & 0x40:  # the old stream reached a PES start: switch
                        out.append(self._flush(dst))
                    else:
                        out.append(self._out(pkt, dst, src))
                else:
                    out.append(self._out(pkt, dst, src))
                consumed = True
        return b"".join(out)

    def _timeouts(self, now):
        """Held streams whose old stream went silent go on (end of a buffer)."""
        out = []
        for dst in list(self.held):
            if self._gone(self.active.get(dst), now):
                out.append(self._flush(dst))
        return b"".join(out)

    # -- the buffers -----------------------------------------------------------------
    def _idle(self):
        """The broadcaster sends the canonical streams and nothing is switching:
        only the PMT and PIDs of other layouts (dropped) need a look."""
        return not self.pending and not self.held and not self.renumber and \
            all(src == dst for dst, src in self.active.items())

    def _targets(self, idle):
        if self.canonical is None:
            pids = {self.pmt_pid}
        elif idle:
            pids = {self.pmt_pid} | (self.known - set(self.active))
        else:
            pids = {self.pmt_pid} | self.known
        if pids != self._pattern_pids:
            self._pattern_pids = pids
            self._pattern = _pid_pattern(pids)
        return self._pattern

    def process(self, data):
        if not self.enabled or not self.pmt_pid or not self.sid:
            return None
        n = len(data)
        if n < TS_PACKET or n % TS_PACKET or data[0] != TS_SYNC:
            return None
        idle = self._idle()
        pattern = self._targets(idle)
        now = self.clock()
        parts = []
        last = 0
        pos = 0
        while True:
            m = pattern.search(data, pos)
            if m is None:
                break
            off = m.start()
            if off % TS_PACKET:
                pos = off + 1
                continue
            pos = off + TS_PACKET
            pkt = data[off:pos]
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            if pid == self.pmt_pid:
                rep = self._on_pmt(pkt)
                if self._idle() != idle or self._pattern_pids is None or \
                        self._targets(self._idle()) is not pattern:
                    idle = self._idle()
                    pattern = self._targets(idle)
            elif idle and self.active.get(pid) == pid:
                continue
            else:
                rep = self._on_stream(pkt, pid, now)
                if rep == pkt:
                    rep = None
                if idle != self._idle():
                    idle = self._idle()
                    pattern = self._targets(idle)
            if rep is None:
                continue
            parts.append(data[last:off])
            parts.append(rep)
            last = pos
        tail = self._timeouts(now) if self.held else b""
        if not parts and not tail:
            return None
        parts.append(data[last:])
        parts.append(tail)
        return b"".join(parts)
