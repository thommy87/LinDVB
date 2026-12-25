# SPDX-License-Identifier: GPL-2.0-or-later
"""ARIB closed captions of ISDB: Japan (ARIB STD-B24), Brazil and the other
countries of ISDB-Tb (ABNT NBR 15606-1), the Philippines (UTF-8).

They are a private PES stream of their own (stream type 0x06, data component
0x0008; 0x0012 for the 1seg service) which GStreamer's tsdemux hands on to
nobody. So LinDVB takes them off the transport stream in front of tsdemux
(:class:`AribFeed`), decodes them with the decoder of libaribcaption
(native/aribcaption, through ctypes) and draws the text over the picture
like teletext subtitles, at the time the video clock (lindvb.tsclock) gives
for the PTS of the captions.

What a station sends as text is shown as text: line by line from top to
bottom, without its position, colours, the reading aids (ruby) and the
characters it draws itself (DRCS) when the library knows no letter for
them. Superimposed text (emergency messages) is not shown.

No GTK or GStreamer in here, so it can be tested on its own.
"""

import ctypes
import ctypes.util
import os
import threading

from .ca import SectionAssembler, parse_pmt, ts_payload_offset
from .tsanalysis import descriptors

TS_PACKET = 188
PTS_HZ, PTS_WRAP = 90000, 1 << 33
SNIFF = 2 << 20                  # bytes of a file or buffer looked at for captions
LIBRARY = "libaribcaption.so"
DATA_COMPONENT = 0xFD            # data component descriptor (ARIB STD-B10)
STREAM_IDENTIFIER = 0x52
PROFILE_A, PROFILE_C = 0x0008, 0x0012        # data component ids: full service, 1seg
MAX_PES = 1 << 16
PTS_EARLY, PTS_LATE = 2 * PTS_HZ, 10 * PTS_HZ    # how far a PTS may be from the PCR
_UNKNOWN = "\u3013"              # the "geta" mark: a character that cannot be shown
_INDEFINITE = 0x7FFFFFFFFFFFFFFF
_NO_PTS = -0x8000000000000000


# -- the library ---------------------------------------------------------------------

class _Char(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("codepoint", ctypes.c_uint32),
                ("pua_codepoint", ctypes.c_uint32), ("drcs_code", ctypes.c_uint32),
                ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("char_width", ctypes.c_int), ("char_height", ctypes.c_int),
                ("h_spacing", ctypes.c_int), ("v_spacing", ctypes.c_int),
                ("h_scale", ctypes.c_float), ("v_scale", ctypes.c_float),
                ("text_color", ctypes.c_uint32), ("back_color", ctypes.c_uint32),
                ("stroke_color", ctypes.c_uint32), ("style", ctypes.c_int),
                ("enclosure_style", ctypes.c_int), ("u8str", ctypes.c_char * 8)]


class _Region(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int), ("y", ctypes.c_int),
                ("width", ctypes.c_int), ("height", ctypes.c_int),
                ("is_ruby", ctypes.c_bool), ("chars", ctypes.POINTER(_Char)),
                ("char_count", ctypes.c_uint32)]


class _Caption(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("flags", ctypes.c_int), ("language", ctypes.c_uint32),
                ("text", ctypes.c_char_p), ("regions", ctypes.POINTER(_Region)),
                ("region_count", ctypes.c_uint32), ("drcs_map", ctypes.c_void_p),
                ("pts", ctypes.c_int64), ("wait_duration", ctypes.c_int64),
                ("plane_width", ctypes.c_int), ("plane_height", ctypes.c_int),
                ("has_builtin_sound", ctypes.c_bool), ("builtin_sound_id", ctypes.c_uint8)]


_lib = None
_lib_tried = False
_lib_lock = threading.Lock()


def _declare(lib):
    ptr, i = ctypes.c_void_p, ctypes.c_int
    for name, res, args in (
            ("aribcc_context_alloc", ptr, []),
            ("aribcc_context_free", None, [ptr]),
            ("aribcc_decoder_alloc", ptr, [ptr]),
            ("aribcc_decoder_free", None, [ptr]),
            ("aribcc_decoder_initialize", ctypes.c_bool, [ptr, i, i, i, i]),
            ("aribcc_decoder_set_replace_msz_fullwidth_ascii", None, [ptr, ctypes.c_bool]),
            ("aribcc_decoder_query_iso6392_language_code", ctypes.c_uint32, [ptr, i]),
            ("aribcc_decoder_decode", i, [ptr, ctypes.c_char_p, ctypes.c_size_t,
                                          ctypes.c_int64, ctypes.POINTER(_Caption)]),
            ("aribcc_caption_cleanup", None, [ctypes.POINTER(_Caption)])):
        f = getattr(lib, name)
        f.restype, f.argtypes = res, args
    return lib


def library():
    """The decoder library: LinDVB's own, else an installed one; None
    without."""
    global _lib, _lib_tried
    with _lib_lock:
        if not _lib_tried:
            _lib_tried = True
            own = os.path.join(os.path.dirname(os.path.abspath(__file__)), "native", LIBRARY)
            for path in (own, ctypes.util.find_library("aribcaption")):
                if not path or (path == own and not os.path.exists(own)):
                    continue
                try:
                    _lib = _declare(ctypes.CDLL(path))
                    break
                except (OSError, AttributeError):
                    continue
        return _lib


def available():
    return library() is not None


class Decoder:
    """Decodes the caption PES of one stream in its language *number* (1 or
    2). Used from one thread at a time."""

    def __init__(self, profile=PROFILE_A, number=1):
        self._lib = lib = library()
        self._ctx = self._dec = None
        if lib is None:
            raise RuntimeError(f"{LIBRARY} is missing")
        self._ctx = lib.aribcc_context_alloc()
        self._dec = lib.aribcc_decoder_alloc(self._ctx)
        # encoding 0: chosen by the languages the stream names; 0x80: captions
        if not lib.aribcc_decoder_initialize(self._dec, 0, 0x80, profile, number):
            self.close()
            raise RuntimeError("the ARIB caption decoder did not start")
        lib.aribcc_decoder_set_replace_msz_fullwidth_ascii(self._dec, True)

    def decode(self, data):
        """(text, seconds shown or None: until the next one) of a PES
        payload ("" clears the captions), None when it brings no caption."""
        cap = _Caption()
        if self._lib.aribcc_decoder_decode(self._dec, data, len(data), _NO_PTS,
                                           ctypes.byref(cap)) != 2:
            return None
        try:
            wait = cap.wait_duration
            return _text(cap), None if wait == _INDEFINITE or wait <= 0 else wait / 1000
        finally:
            self._lib.aribcc_caption_cleanup(ctypes.byref(cap))

    def language(self, number):
        """ISO 639-2 code of language *number* the stream announced, or ""."""
        code = self._lib.aribcc_decoder_query_iso6392_language_code(self._dec, number)
        raw = code.to_bytes(4, "big")[1:]
        return raw.decode("ascii").lower() if raw.isalpha() else ""

    def close(self):
        lib, self._lib = self._lib, None
        if lib is None:
            return
        if self._dec:
            lib.aribcc_decoder_free(self._dec)
        if self._ctx:
            lib.aribcc_context_free(self._ctx)

    def __del__(self):
        self.close()


def _text(cap):
    """The lines of a caption, top to bottom, left to right."""
    rows = {}
    for region in cap.regions[:cap.region_count]:
        if region.is_ruby:
            continue
        chars = region.chars[:region.char_count]
        text = "".join(c.u8str.decode("utf-8", "replace") or _UNKNOWN for c in chars)
        rows.setdefault(region.y, []).append((region.x, text))
    lines = (" ".join(t.strip() for _x, t in sorted(parts)) for _y, parts in sorted(rows.items()))
    return "\n".join(line.strip() for line in lines if line.strip())


# -- the streams -----------------------------------------------------------------------

def caption_streams(pmt):
    """[(PID, profile)] of the ARIB caption streams of a parsed PMT
    (lindvb.ca.ProgramMapTable)."""
    out = []
    for stream_type, pid, _ca, info in pmt.streams:
        if stream_type != 0x06:
            continue
        profile = component = None
        for tag, body in descriptors(bytes(info)):
            if tag == DATA_COMPONENT and len(body) >= 2:
                profile = body[0] << 8 | body[1]
            elif tag == STREAM_IDENTIFIER and body:
                component = body[0]
        # component tags 0x38-0x3F are superimposed text, sent the same way
        if profile in (PROFILE_A, PROFILE_C) and not 0x38 <= (component or 0) <= 0x3F:
            out.append((pid, profile))
    return out


def pes_payload(pes):
    """(PTS ticks or None, payload) of a whole PES packet, None if it is none."""
    if len(pes) < 9 or pes[:3] != b"\0\0\1":
        return None
    pts, start = None, 9 + pes[8]
    if pes[7] & 0x80 and len(pes) >= 14:
        b = pes[9:14]
        pts = ((b[0] >> 1) & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1
    return pts, bytes(pes[start:])


def packet_pcr(packet):
    """The PCR of a TS packet in PTS ticks, None without."""
    if not packet[3] & 0x20 or packet[4] < 7 or not packet[5] & 0x10:
        return None
    return int.from_bytes(packet[6:11], "big") >> 7


def caption_time(pts, pcr):
    """The PTS of a caption that came at *pcr* (ticks, None: not known).
    TV Globo gives all its captions one and the same PTS (1.6 s) that has
    nothing to do with the programme: those are due when they come."""
    if pcr is None:
        return pts
    if pts is not None and (pts - pcr + PTS_EARLY) % PTS_WRAP <= PTS_EARLY + PTS_LATE:
        return pts
    return pcr


class AribFeed:
    """Finds the caption streams of service *sid* (0: the first) in the
    transport stream as it goes to tsdemux and decodes them, on the streaming
    thread. *on_streams(tracks)* gets [(PID, language number, ISO 639-2
    code)] when they become known or change, *on_caption(pid, number, text,
    pts, seconds)* each caption."""

    def __init__(self, sid, on_streams, on_caption):
        self.sid = sid
        self._on_streams, self._on_caption = on_streams, on_caption
        self.tracks = []
        self._streams = {}               # PID -> (profile, [Decoder of language 1, 2])
        self._pmt_pid = 0
        self._pat = SectionAssembler()
        self._pmt = SectionAssembler()
        self._pmt_seen = None
        self._pes = {}                   # PID -> bytearray in progress
        self._rest = b""
        self._gap = 0                    # bytes between the packets: 204 or 192 byte ones
        self._pcr_pid, self._pcr = None, None

    def flush(self):
        """A seek: what was in progress is gone."""
        self._rest = b""
        self._pcr = None
        self._pes.clear()
        self._pat, self._pmt = SectionAssembler(), SectionAssembler()

    def feed(self, data):
        """Transport stream bytes, not always whole packets."""
        data = self._rest + data
        i, n = data.find(b"\x47"), len(data)
        while 0 <= i and i + TS_PACKET + self._gap <= n:
            if data[i] != 0x47:
                self._gap = next((g for g in (16, 4) if data[i + g] == 0x47), 0)
                i = i + self._gap if self._gap else data.find(b"\x47", i + 1)
                continue
            pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
            if pid == self._pcr_pid:
                pcr = packet_pcr(data[i:i + 12])
                self._pcr = self._pcr if pcr is None else pcr
            if pid in self._streams:
                self._caption_packet(pid, data[i:i + TS_PACKET])
            elif pid == 0 or pid == self._pmt_pid:
                self._table_packet(pid, data[i:i + TS_PACKET])
            i += TS_PACKET + self._gap
        self._rest = data[i:] if i >= 0 else b""

    def use_pmt(self, section):
        """Start with the PMT the player already saw, so that the captions
        are found without waiting for the tables to come round again."""
        try:
            pmt = parse_pmt(bytes(section))
        except ValueError:
            return
        if not self.sid or pmt.program_number == self.sid:
            self._read_pmt(bytes(section))

    def _table_packet(self, pid, packet):
        for section in (self._pat if pid == 0 else self._pmt).feed(packet):
            if pid == 0:
                self._read_pat(section)
            elif section[0] == 0x02 and section != self._pmt_seen:
                self._read_pmt(section)

    def _read_pat(self, section):
        for k in range(8, len(section) - 7, 4):
            number = section[k] << 8 | section[k + 1]
            if number and number == (self.sid or number):
                pid = (section[k + 2] & 0x1F) << 8 | section[k + 3]
                if pid != self._pmt_pid:
                    self._pmt_pid, self._pmt = pid, SectionAssembler()
                return

    def _read_pmt(self, section):
        try:
            pmt = parse_pmt(section)
        except ValueError:
            return
        if self.sid and pmt.program_number != self.sid:
            return
        self._pmt_seen = section
        if pmt.pcr_pid != self._pcr_pid:
            self._pcr_pid, self._pcr = pmt.pcr_pid, None
        streams = dict(caption_streams(pmt))
        if streams != {pid: profile for pid, (profile, _d) in self._streams.items()}:
            self._pes.clear()
            self._streams = {pid: (profile, [Decoder(profile, 1), Decoder(profile, 2)])
                             for pid, profile in streams.items()}
            self._tell()

    def _tell(self):
        tracks = []
        for pid, (_profile, (first, _second)) in self._streams.items():
            tracks.append((pid, 1, first.language(1)))
            other = first.language(2)
            if other:
                tracks.append((pid, 2, other))
        if tracks != self.tracks:
            self.tracks = tracks
            self._on_streams(list(tracks))

    def _caption_packet(self, pid, packet):
        start = ts_payload_offset(packet)
        if start is None:
            return
        if packet[1] & 0x40:                 # a new PES: one without a length ended
            self._done(pid)
            self._pes[pid] = bytearray(packet[start:])
        elif pid in self._pes:
            self._pes[pid] += packet[start:]
        pes = self._pes.get(pid)
        if pes is None or len(pes) < 6:
            return
        length = pes[4] << 8 | pes[5]
        if length and len(pes) >= 6 + length:
            del pes[6 + length:]
            self._done(pid)
        elif len(pes) > MAX_PES + 6:
            del self._pes[pid]

    def _done(self, pid):
        pes = self._pes.pop(pid, None)
        got = pes_payload(pes) if pes else None
        if got is None or got[1][:1] != b"\x80":     # data_identifier: captions
            return
        pts, payload = caption_time(got[0], self._pcr), got[1]
        for number, decoder in enumerate(self._streams[pid][1], 1):
            caption = decoder.decode(payload)
            if caption is not None:
                self._on_caption(pid, number, caption[0], pts, caption[1])
        self._tell()


def in_stream(data, sid=0):
    """The TS bytes *data* (the start of a file or buffer) name ARIB captions."""
    if not available():
        return False
    found = []
    feed = AribFeed(sid, found.extend, lambda *_a: None)
    feed.feed(data)
    return bool(found)


def stream_time(pts, offset, near=None):
    """The stream time (ns) of PTS *pts* (ticks) with the video clock's
    *offset* (stream time minus MPEG-TS time, s); *near* (ns): the playback
    position, to tell a PTS that started again from 0 (after 26.5 hours)."""
    t = pts / PTS_HZ + offset
    wrap = PTS_WRAP / PTS_HZ
    base = 0 if near is None else near / 1e9
    while t < base - wrap / 2:
        t += wrap
    while t > base + wrap / 2:
        t -= wrap
    return round(t * 1e9)
