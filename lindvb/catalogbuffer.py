# SPDX-License-Identifier: GPL-2.0-or-later
"""The track catalog in the timeshift buffer (stage D of the concept).

A transport stream has no place for the names and roles of HLS audio
renditions ("Klare Sprache", "Audiodeskription") or for the subtitle
renditions whose cues the buffer holds (lindvb.cuebuffer). So far the
player worked them out again from the master playlist it fetched itself,
guessing which rendition the reader had put on which PID, and a recording
played later knew nothing of them. Now the reader of an HLS stream
(lindvb.ipstream.GstReader) writes the catalog (lindvb.trackcatalog) into
the buffer itself, on a PID of its own (``CATALOG_PID``), whenever it
changes and again every ``CATALOG_REPEAT`` seconds. The player reads it
back at the place it plays, and from the start of a TS recording.

Each packet carries a CRC of the PMT the catalog was built with: the
player takes the catalog only while that PMT plays, otherwise it builds the
catalog itself as before. A catalog longer than one packet goes into
several; each packet is whole on its own: ``CATALOG_MAGIC``, the PMT's CRC,
the catalog's CRC (which packets belong together), the part, the number of
parts, the length and the piece of the catalog (zlib-packed JSON). The
packets are no PES and carry no time stamp, and the PID is not in the PMT,
as the song titles of internet radio are not (lindvb.ipstream.META_PID):
demuxers and other players skip it, and ffmpeg does not count it as the
file's start.

Only streams whose catalog knows more than their PMT get the packets (HLS
with renditions in the master playlist); DVB, multicast, radio and plain
streams stay byte for byte as they were.

Kept free of GTK and GStreamer so it can be tested on its own."""

import json
import threading
import time
import zlib

from . import trackcatalog

TS_PACKET = 188
TS_SYNC = 0x47

CATALOG_PID = 0x1FF1             # beside ipstream.META_PID (0x1FF0)
CATALOG_MAGIC = b"LVCAT\x01"
CATALOG_REPEAT = 2.0             # s between repeats of the same catalog
CATALOG_PARTS = 32               # a catalog longer than this many packets is left out
_HEAD = bytes((TS_SYNC, 0x40 | CATALOG_PID >> 8, CATALOG_PID & 0xFF))
_FIXED = len(CATALOG_MAGIC) + 4 + 4 + 3          # PMT CRC, catalog CRC, part, parts, length
CATALOG_ROOM = TS_PACKET - 4 - _FIXED            # catalog bytes a packet holds

_KINDS = (trackcatalog.AUDIO, trackcatalog.SUBTITLE)
_ROLES = (trackcatalog.MAIN, trackcatalog.DESCRIPTION, trackcatalog.HARD_OF_HEARING,
          trackcatalog.EASY, trackcatalog.ORIGINAL)


def pmt_crc(section):
    """The CRC-32 of a whole PMT section, as the packets name it (not the
    section's own CRC field, which a muxer may leave empty); None for no
    section."""
    if not section or len(section) < 8:
        return None
    return zlib.crc32(bytes(section))


# -- the catalog as bytes ----------------------------------------------------------

def encode(tracks):
    """The catalog *tracks* ([trackcatalog.Track]) as packed bytes."""
    out = []
    for t in tracks:
        d = {"k": t.kind, "o": t.origin}
        if t.format:
            d["f"] = t.format
        if t.language:
            d["l"] = t.language
        if t.name:
            d["n"] = t.name
        if t.roles:
            d["r"] = sorted(t.roles)
        if not t.in_buffer:
            d["b"] = 0
        if not t.playable:
            d["p"] = 0
        if t.receiver_mix:
            d["m"] = 1
        out.append(d)
    text = json.dumps({"v": 1, "t": out}, ensure_ascii=False, separators=(",", ":"))
    return zlib.compress(text.encode("utf-8"), 9)


def decode(data):
    """[trackcatalog.Track] of bytes made by encode(); ValueError when they
    are no catalog. Fields this version does not know are left out."""
    try:
        doc = json.loads(zlib.decompress(data).decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"no track catalog: {e}") from None
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("t"), list):
        raise ValueError("no track catalog of version 1")
    tracks = []
    for d in doc["t"]:
        if not isinstance(d, dict) or d.get("k") not in _KINDS:
            continue
        roles = d.get("r") if isinstance(d.get("r"), list) else []
        tracks.append(trackcatalog.Track(
            d["k"], str(d.get("f", "")), str(d.get("l", "")), str(d.get("n", "")),
            frozenset(r for r in roles if r in _ROLES), str(d.get("o", "")),
            in_buffer=bool(d.get("b", 1)), playable=bool(d.get("p", 1)),
            receiver_mix=bool(d.get("m", 0))))
    return tracks


# -- the bytes as packets ------------------------------------------------------------

def catalog_packets(tracks, crc_of_pmt, cc=0):
    """(TS packets, next continuity counter) carrying *tracks*, built with
    the PMT whose CRC is *crc_of_pmt*; (b"", cc) when the catalog does not
    fit into CATALOG_PARTS packets."""
    data = encode(tracks)
    pieces = [data[i:i + CATALOG_ROOM] for i in range(0, len(data), CATALOG_ROOM)] or [b""]
    if len(pieces) > CATALOG_PARTS:
        return b"", cc
    ident = zlib.crc32(data).to_bytes(4, "big")
    out = []
    for i, piece in enumerate(pieces):
        payload = CATALOG_MAGIC + (crc_of_pmt & 0xFFFFFFFF).to_bytes(4, "big") + ident + \
            bytes((i, len(pieces), len(piece))) + piece
        payload += b"\xff" * (TS_PACKET - 4 - len(payload))
        out.append(_HEAD + bytes((0x10 | cc,)) + payload)
        cc = (cc + 1) & 0x0F
    return b"".join(out), cc


def parse_catalog_packet(packet):
    """(PMT CRC, catalog CRC, part, parts, piece) of a packet made by
    catalog_packets(), else None."""
    if len(packet) < TS_PACKET or bytes(packet[:3]) != _HEAD or not packet[3] & 0x10:
        return None
    body = bytes(packet[4:TS_PACKET])
    if body[:len(CATALOG_MAGIC)] != CATALOG_MAGIC:
        return None
    k = len(CATALOG_MAGIC)
    crc = int.from_bytes(body[k:k + 4], "big")
    ident = int.from_bytes(body[k + 4:k + 8], "big")
    part, parts, n = body[k + 8], body[k + 9], body[k + 10]
    if not parts or part >= parts or n > CATALOG_ROOM:
        return None
    return crc, ident, part, parts, body[_FIXED:_FIXED + n]


class CatalogReader:
    """Finds the catalogs in transport stream data as it goes by (aligned to
    its packets or not): :meth:`feed` gives [(position, PMT CRC, [Track])]
    of the catalogs whose last part is in the data."""

    def __init__(self):
        self._parts = {}             # catalog CRC -> [pieces]
        self._rest = b""             # a packet the data before ended in

    def feed(self, data):
        found = []
        back = len(self._rest)
        if back:
            data, self._rest = self._rest + data, b""
        i = data.find(_HEAD)
        while i >= 0:
            if i + TS_PACKET > len(data):
                self._rest = data[i:]            # its end comes with the next data
                break
            got = parse_catalog_packet(data[i:i + TS_PACKET])
            if got is not None:
                crc, ident, part, parts, piece = got
                pieces = self._parts.setdefault(ident, [None] * parts)
                if len(pieces) == parts:
                    pieces[part] = piece
                if all(p is not None for p in pieces):
                    del self._parts[ident]
                    if zlib.crc32(b"".join(pieces)) == ident:
                        try:
                            found.append((max(0, i - back), crc, decode(b"".join(pieces))))
                        except ValueError:
                            pass
                i = data.find(_HEAD, i + TS_PACKET)
            else:
                i = data.find(_HEAD, i + 1)
        if not self._rest:
            # perhaps the first bytes of a catalog packet
            for n in (2, 1):
                if data[-n:] == _HEAD[:n]:
                    self._rest = data[-n:]
                    break
        if len(self._parts) > 8:                 # parts whose others never came
            self._parts.clear()
        return found


def find_catalog(data):
    """The last catalog in *data* as (PMT CRC, [Track]), or None."""
    found = CatalogReader().feed(data)
    return (found[-1][1], found[-1][2]) if found else None


# -- the reader's side: the PMT of what goes out, and writing the catalog -----------

class PmtWatch:
    """The PMT section of the program in transport stream data that goes by
    (whole packets; PAT, then the PMT it names, over several packets if
    need be). ``section`` is the latest one seen."""

    def __init__(self):
        self.pmt_pid = None
        self.section = None
        self._pat = _SectionJoiner()
        self._pmt = _SectionJoiner()

    def feed(self, data):
        """True when the PMT changed in *data*."""
        changed = False
        i = data.find(b"\x47")
        while 0 <= i <= len(data) - TS_PACKET:
            if data[i] != TS_SYNC:
                i = data.find(b"\x47", i + 1)
                continue
            pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
            if pid == 0:
                sec = self._pat.feed(data[i:i + TS_PACKET])
                if sec is not None and sec[0] == 0x00:
                    self.pmt_pid = _first_pmt_pid(sec) or self.pmt_pid
            elif pid == self.pmt_pid:
                sec = self._pmt.feed(data[i:i + TS_PACKET])
                if sec is not None and sec[0] == 0x02 and sec != self.section:
                    self.section = sec
                    changed = True
            i += TS_PACKET
        return changed


class _SectionJoiner:
    """One PSI section from the packets of its PID."""

    def __init__(self):
        self._buf = None

    def feed(self, pkt):
        afc = (pkt[3] >> 4) & 3
        if not afc & 1:
            return None
        off = 4 + (1 + pkt[4] if afc & 2 else 0)
        if off >= TS_PACKET:
            return None
        if pkt[1] & 0x40:
            ptr = pkt[off]
            self._buf = bytes(pkt[off + 1 + ptr:TS_PACKET])
        elif self._buf is not None:
            self._buf += bytes(pkt[off:TS_PACKET])
        else:
            return None
        if len(self._buf) < 3:
            return None
        length = 3 + (((self._buf[1] & 0x0F) << 8) | self._buf[2])
        if len(self._buf) < length:
            if len(self._buf) > 4096:
                self._buf = None
            return None
        sec, self._buf = self._buf[:length], None
        return sec


def _first_pmt_pid(pat):
    """The PMT PID of the first program a PAT section names, or None."""
    end = 3 + (((pat[1] & 0x0F) << 8) | pat[2]) - 4
    for i in range(8, max(8, end), 4):
        if i + 4 > len(pat):
            break
        program = pat[i] << 8 | pat[i + 1]
        if program:
            return (pat[i + 2] & 0x1F) << 8 | pat[i + 3]
    return None


def rendition_lookup(names):
    """A rendition_for_pid (lindvb.ipstream) that knows which rendition the
    reader put on which PID: *names* is {PID: rendition name}."""

    def lookup(media, pid):
        name = names.get(pid)
        if not name:
            return None
        for m in media:
            if m.get("type", "AUDIO") == "AUDIO" and (m.get("stream") or m.get("name", "")) == name:
                return m
        return {"type": "AUDIO", "name": name}       # not in the playlist the reader read
    return lookup


def build(pmt_section, media, names, held_subtitles=()):
    """The catalog of the buffer: what the player builds from the same PMT
    and renditions (trackcatalog.catalog_for, buffered), with the PIDs
    the reader really gave the renditions (*names*: {PID: name})."""
    return trackcatalog.catalog_for(pmt_section, media, rendition_lookup(names),
                                    buffered=True, held_subtitles=tuple(held_subtitles))


class CatalogWriter:
    """The reader's side: the catalog packets to put in front of the data
    that goes into the buffer. The streaming threads tell it the renditions
    (:meth:`rendition`), the reader's thread the master playlist
    (:meth:`set_media`); :meth:`out` finds the PMT in the data itself."""

    def __init__(self, held=None, clock=time.monotonic):
        self._held = held or (lambda: ())
        self._clock = clock
        self._lock = threading.Lock()
        self.media = None            # EXT-X-MEDIA renditions; None: not read (yet)
        self._names = {}             # PID -> rendition name
        self._pmt = PmtWatch()
        self._key = None             # what the catalog was built from
        self._packets = b""          # the catalog of _key as packets
        self._sent = None            # clock() of the last packets
        self._cc = 0
        self.written = 0             # catalogs written (debug log)

    def set_media(self, media):
        with self._lock:
            self.media = list(media or ())

    def rendition(self, pid, name):
        with self._lock:
            self._names[pid] = name

    def restart(self):
        """A new pipeline: a new muxer, new PIDs for the renditions."""
        with self._lock:
            self._names = {}
            self._pmt = PmtWatch()
            self._key, self._packets, self._sent = None, b"", None

    def out(self, data):
        """The catalog packets due before *data* (whole packets), or b""."""
        with self._lock:
            self._pmt.feed(data)
            section, media = self._pmt.section, self.media
            if section is None or not media:
                return b""                       # the PMT says all there is
            key = (section, id(self.media), tuple(sorted(self._names.items())),
                   tuple(self._held()))
            now = self._clock()
            if key != self._key:
                self._key = key
                tracks = build(section, media, self._names, key[3])
                self._packets = catalog_packets(tracks, pmt_crc(section))[0]
                self._sent = None
            if not self._packets or (self._sent is not None and
                                     now - self._sent < CATALOG_REPEAT):
                return b""
            self._sent = now
            self.written += 1
            n = len(self._packets) // TS_PACKET
            out = bytearray(self._packets)
            for k in range(n):                   # continuity counters of their own
                out[k * TS_PACKET + 3] = 0x10 | self._cc
                self._cc = (self._cc + 1) & 0x0F
            return bytes(out)
