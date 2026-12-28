# SPDX-License-Identifier: GPL-2.0-or-later
"""Conditional access for the user's own encrypted channels.

LinDVB does not contain any decryption keys and does not break any encryption.
What this module does is the same thing tvheadend, VDR and enigma2 do: it talks
to a conditional-access client that the *user* runs and that reads the user's
*own* subscription smart card. That external client (a "softcam" such as OSCam
reading the card in a card reader, or a hardware CI/CI+ module plugged into the
tuner) does the actual ECM processing with the subscription card and returns the
control words. LinDVB then applies those control words to descramble the
transport stream with the common scrambling algorithm (libdvbcsa).

Two built-in providers:

``dvbapi``
    A client of the DVBAPI socket protocol exposed by OSCam and compatible
    softcams. LinDVB runs the demux section filters the softcam asks for,
    forwards the ECM/EMM sections to it, receives the control words and
    descrambles in software with libdvbcsa.

``ci``
    A hardware CI/CI+ common-interface module in the adapter's CA device
    (``/dev/dvb/adapterN/caM``). The module descrambles; LinDVB sends it the
    CA PMT through the kernel CA device.

Plugins can register further providers (see :mod:`lindvb.plugins`). All of this
is for descrambling channels the user is entitled to with their own card; it is
not a means of circumventing access control.
"""

import ctypes
import ctypes.util
import os
import socket
import struct
import threading

TS_PACKET = 188
TS_SYNC = 0x47


# --------------------------------------------------------------------------
#  MPEG-TS / PSI section helpers (pure, unit-tested)
# --------------------------------------------------------------------------
def ts_pid(packet):
    return ((packet[1] & 0x1F) << 8) | packet[2]


def ts_scrambling(packet):
    """transport_scrambling_control: 0 clear, 2 even key, 3 odd key (1 reserved)."""
    return (packet[3] >> 6) & 0x03


def ts_payload_offset(packet):
    """Offset of the payload within the packet, or ``None`` if there is none."""
    adaptation = (packet[3] >> 4) & 0x03
    if adaptation in (0, 2):          # 0 reserved, 2 adaptation only, no payload
        return None
    offset = 4
    if adaptation == 3:               # adaptation field followed by payload
        offset += 1 + packet[4]
    return offset if offset < TS_PACKET else None


def parse_ca_descriptors(data):
    """Yield ``(ca_system_id, ca_pid)`` from a descriptor loop (tag 0x09)."""
    i = 0
    while i + 2 <= len(data):
        tag, length = data[i], data[i + 1]
        body = data[i + 2:i + 2 + length]
        if tag == 0x09 and len(body) >= 4:
            ca_system_id = (body[0] << 8) | body[1]
            ca_pid = ((body[2] & 0x1F) << 8) | body[3]
            yield ca_system_id, ca_pid
        i += 2 + length


class ProgramMapTable:
    """A parsed PMT section: the information a softcam needs for one service."""

    def __init__(self, program_number=0, pcr_pid=0):
        self.program_number = program_number
        self.pcr_pid = pcr_pid
        self.program_ca = []                 # [(ca_system_id, ca_pid)]
        self.program_info = b""              # raw program-level descriptor loop
        self.streams = []                    # [(stream_type, pid, ca_list, info)]

    @property
    def ca_pids(self):
        pids = {pid for _sys, pid in self.program_ca}
        for _st, _pid, ca, _info in self.streams:
            pids |= {p for _s, p in ca}
        return sorted(pids)

    @property
    def es_pids(self):
        return [pid for _st, pid, _ca, _info in self.streams]


def parse_pmt(section):
    """Parse a PMT section (starting at table_id 0x02). Returns a ProgramMapTable.

    Raises ``ValueError`` if the section is not a well-formed PMT.
    """
    if len(section) < 12 or section[0] != 0x02:
        raise ValueError("not a PMT section")
    section_length = ((section[1] & 0x0F) << 8) | section[2]
    end = 3 + section_length
    if section_length < 9 or end > len(section):
        raise ValueError("bad PMT section length")
    program_number = (section[3] << 8) | section[4]
    pcr_pid = ((section[8] & 0x1F) << 8) | section[9]
    program_info_length = ((section[10] & 0x0F) << 8) | section[11]
    pmt = ProgramMapTable(program_number, pcr_pid)
    i = 12
    pmt.program_info = section[i:i + program_info_length]
    pmt.program_ca = list(parse_ca_descriptors(pmt.program_info))
    i += program_info_length
    crc_end = end - 4                      # last 4 bytes are the CRC32
    while i + 5 <= crc_end:
        stream_type = section[i]
        pid = ((section[i + 1] & 0x1F) << 8) | section[i + 2]
        es_info_length = ((section[i + 3] & 0x0F) << 8) | section[i + 4]
        info = section[i + 5:i + 5 + es_info_length]
        pmt.streams.append((stream_type, pid, list(parse_ca_descriptors(info)), info))
        i += 5 + es_info_length
    return pmt


def pat_pmt_pid(section, program_number):
    """The PMT PID of *program_number* in a PAT section (table_id 0x00), or 0.
    Needed for channels tuned without a channel search (DVB-I satellite
    direct tuning), which only know their service ID."""
    if len(section) < 12 or section[0] != 0x00:
        return 0
    end = min(len(section), 3 + (((section[1] & 0x0F) << 8) | section[2])) - 4
    for i in range(8, end - 3, 4):
        prog = (section[i] << 8) | section[i + 1]
        if prog and prog == program_number:
            return ((section[i + 2] & 0x1F) << 8) | section[i + 3]
    return 0


def pat_first_program(section):
    """The first program number (not the NIT entry 0) of a PAT section, or 0."""
    if len(section) < 12 or section[0] != 0x00:
        return 0
    end = min(len(section), 3 + (((section[1] & 0x0F) << 8) | section[2])) - 4
    for i in range(8, end - 3, 4):
        prog = (section[i] << 8) | section[i + 1]
        if prog:
            return prog
    return 0


# CA_PMT list-management and command ids (EN 50221)
CA_PMT_LIST_ONLY = 0x03
CA_PMT_CMD_OK_DESCRAMBLING = 0x01
CA_PMT_CMD_NOT_SELECTED = 0x04


def _ca_descriptors_only(loop):
    """Keep only the CA descriptors (tag 0x09) of a descriptor loop."""
    out, i = bytearray(), 0
    while i + 2 <= len(loop):
        length = loop[i + 1]
        if loop[i] == 0x09:
            out += loop[i:i + 2 + length]
        i += 2 + length
    return bytes(out)


def build_ca_pmt(pmt, list_mgmt=CA_PMT_LIST_ONLY,
                 cmd_id=CA_PMT_CMD_OK_DESCRAMBLING, demux=0, adapter=0,
                 service_pmt_pid=0, dvbapi=True):
    """Build an EN 50221 CA_PMT object body from a :class:`ProgramMapTable`.

    This is the payload the softcam / CI module consumes to learn which ECM
    PIDs belong to the service. With ``dvbapi`` a private descriptor (tag
    0x82) carries the demux and adapter indices, as the DVBAPI protocol
    expects; for a CI module (``dvbapi=False``) only the CA descriptors are
    passed, as EN 50221 requires.
    """
    if dvbapi:
        prog_desc = bytes([0x82, 0x02, demux & 0xFF, adapter & 0xFF])
        if service_pmt_pid:
            prog_desc += bytes([0x84, 0x02, (service_pmt_pid >> 8) & 0x1F,
                                service_pmt_pid & 0xFF])
        prog_loop = prog_desc + pmt.program_info
    else:
        prog_loop = _ca_descriptors_only(pmt.program_info)
    program_info = (bytes([cmd_id]) + prog_loop) if prog_loop else b""

    out = bytearray()
    out.append(list_mgmt)
    out += struct.pack(">H", pmt.program_number)
    out.append(0x01)                        # reserved + version(0) + current_next(1)
    out += struct.pack(">H", len(program_info) & 0x0FFF)
    out += program_info
    for stream_type, pid, _ca, info in pmt.streams:
        loop = info if dvbapi else _ca_descriptors_only(info)
        es_info = (bytes([cmd_id]) + loop) if loop else b""
        out.append(stream_type)
        out += struct.pack(">H", pid & 0x1FFF)
        out += struct.pack(">H", len(es_info) & 0x0FFF)
        out += es_info
    return bytes(out)


def _asn1_length(n):
    if n < 0x80:
        return bytes([n])
    body = []
    while n:
        body.insert(0, n & 0xFF)
        n >>= 8
    return bytes([0x80 | len(body)]) + bytes(body)


AOT_CA_PMT = b"\x9f\x80\x32"


def wrap_ca_pmt(ca_pmt_body):
    """Wrap a CA_PMT body as an AOT_CA_PMT application object (DVBAPI opcode)."""
    return AOT_CA_PMT + _asn1_length(len(ca_pmt_body)) + ca_pmt_body


# --------------------------------------------------------------------------
#  Common scrambling algorithm via libdvbcsa
# --------------------------------------------------------------------------
class CSADescrambler:
    """Software DVB-CSA descrambler backed by libdvbcsa.

    ``available`` is ``False`` when libdvbcsa is not installed, in which case
    :meth:`descramble_packet` leaves packets untouched (the stream stays
    scrambled) instead of failing.
    """

    def __init__(self):
        self.available = False
        self._lib = None
        self._key_even = None
        self._key_odd = None
        self._have = [False, False]     # a control word came for even / odd
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        name = ctypes.util.find_library("dvbcsa") or "libdvbcsa.so.1"
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            return
        try:
            lib.dvbcsa_key_alloc.restype = ctypes.c_void_p
            lib.dvbcsa_key_set.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
            lib.dvbcsa_decrypt.argtypes = [ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int]
            self._lib = lib
            self._key_even = lib.dvbcsa_key_alloc()
            self._key_odd = lib.dvbcsa_key_alloc()
            self.available = bool(self._key_even and self._key_odd)
        except AttributeError:
            self._lib = None

    def set_control_word(self, parity, cw):
        """parity 0 = even key, 1 = odd key; ``cw`` is 8 bytes."""
        if not self.available or len(cw) != 8:
            return
        key = self._key_even if parity == 0 else self._key_odd
        with self._lock:
            self._lib.dvbcsa_key_set(bytes(cw), key)
            self._have[parity & 1] = True

    def descramble_packet(self, packet):
        """Descramble one 188-byte TS packet in place (``bytearray``).

        Returns ``True`` when the packet was (or did not need to be)
        descrambled, ``False`` when no key is loaded for its parity yet.
        """
        scr = (packet[3] >> 6) & 0x03
        if scr < 2:                         # already clear
            return True
        if not self.available or not self._have[scr & 1]:
            # no control word for this parity yet: left scrambled (tsparse
            # drops it) instead of "descrambled" with an empty key into
            # garbage that went into the buffer as if it were clear
            return False
        key = self._key_even if scr == 2 else self._key_odd
        offset = ts_payload_offset(packet)
        if offset is None:
            # scrambling bits set but no payload: just clear the bits
            packet[3] &= 0x3F
            return True
        length = TS_PACKET - offset
        buf = (ctypes.c_ubyte * length).from_buffer(packet, offset)
        with self._lock:
            self._lib.dvbcsa_decrypt(key, buf, length)
        packet[3] &= 0x3F                   # mark payload as clear
        return True


# --------------------------------------------------------------------------
#  Section assembly (for forwarding ECM/EMM sections to the softcam)
# --------------------------------------------------------------------------
class SectionAssembler:
    """Reassembles PSI sections from the TS payload of a single PID."""

    def __init__(self):
        self._buf = bytearray()
        self._want = 0

    def feed(self, packet):
        """Feed one TS packet; yield each complete section (bytes)."""
        offset = ts_payload_offset(packet)
        if offset is None:
            return
        payload = packet[offset:]
        if packet[1] & 0x40:                # payload_unit_start_indicator
            if not payload:
                return
            pointer = payload[0]
            if self._buf:
                # the bytes before the pointer end the section in progress
                self._buf += payload[1:1 + pointer]
                yield from self._complete()
            self._buf = bytearray(payload[1 + pointer:])
        else:
            if not self._buf:
                return
            self._buf += payload
        yield from self._complete()

    def _complete(self):
        while len(self._buf) >= 3:
            if self._buf[0] == 0xFF:        # stuffing
                self._buf = bytearray()
                break
            length = ((self._buf[1] & 0x0F) << 8) | self._buf[2]
            total = 3 + length
            if len(self._buf) < total:
                break
            yield bytes(self._buf[:total])
            self._buf = self._buf[total:]


def section_matches(section, flt, mask):
    """EN demux filter match used by the DVBAPI section filters.

    Byte 0 of the filter is matched against the table_id (section byte 0);
    bytes 1.. are matched against section bytes 3.. (skipping the length), as
    the Linux demux ``dmx_sct_filter_params`` defines.
    """
    if not section:
        return False
    positions = [0] + list(range(3, 3 + len(flt) - 1))
    for i, pos in enumerate(positions):
        if i >= len(flt):
            break
        m = mask[i] if i < len(mask) else 0
        value = section[pos] if pos < len(section) else 0
        if (value & m) != (flt[i] & m):
            return False
    return True


# --------------------------------------------------------------------------
#  CA provider base class
# --------------------------------------------------------------------------
class CAProvider:
    """A source of control words for the user's own encrypted channels.

    The tuner's capture calls :meth:`start` once per tuned encrypted service,
    then :meth:`process_packet` for every TS packet (descrambling in place),
    and :meth:`stop` when the service is released.
    """

    name = "none"
    # PMT PID found in the PAT when the channel does not know it (set by the
    # capture before set_pmt; 0 = use channel.pmt_pid)
    pmt_pid = 0

    def start(self, channel, pmt_section=None):
        """Begin descrambling ``channel``. ``pmt_section`` is its PMT if known."""

    def set_pmt(self, pmt_section):
        """Supply the PMT section once it has been seen in the stream."""

    def process_packet(self, packet):
        """Descramble one TS packet (``bytearray``) in place if needed."""

    def stop(self):
        """Release the service."""

    @property
    def status(self):
        return "idle"


class NullProvider(CAProvider):
    """Does nothing; encrypted packets stay scrambled."""

    def process_packet(self, packet):
        return False


# --------------------------------------------------------------------------
#  DVBAPI softcam client (OSCam and compatible)
# --------------------------------------------------------------------------
# Opcodes as defined by OSCam's module-dvbapi.
DVBAPI_FILTER_DATA = 0xFFFF0000
DVBAPI_CLIENT_INFO = 0xFFFF0001
DVBAPI_SERVER_INFO = 0xFFFF0002
DVBAPI_ECM_INFO = 0xFFFF0003
DVBAPI_CA_SET_DESCR = 0x40106F86
DVBAPI_CA_SET_DESCR_MODE = 0x400C6F88
DVBAPI_CA_SET_PID = 0x40086F87
DVBAPI_DMX_SET_FILTER = 0x403C6F2B
DVBAPI_DMX_STOP = 0x40046F2A
DVBAPI_PROTOCOL_VERSION = 2
# DVBAPI_DMX_SET_FILTER: opcode, adapter, demux, filter number, pid,
# filter, mask, mode, timeout, flags
DMX_SET_FILTER_SIZE = 4 + 1 + 1 + 1 + 2 + 16 + 16 + 16 + 4 + 4
LINDVB_CLIENT_NAME = b"LinDVB"


class DvbApiProvider(CAProvider):
    """Client of an external softcam over the DVBAPI socket protocol.

    The softcam (OSCam &c.) reads the user's subscription card and drives the
    descrambling: it tells us which ECM/EMM sections to filter, we forward the
    sections it asked for, and it returns the control words. No keys or card
    data live in LinDVB.
    """

    name = "dvbapi"

    def __init__(self, settings):
        self.settings = settings
        self._csa = CSADescrambler()
        self._sock = None
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._pmt = None
        self._channel = None
        self._filters = {}        # (demux, filter_num) -> (pid, filter, mask)
        self._assemblers = {}     # pid -> SectionAssembler
        self._state = "stopped"

    @property
    def status(self):
        extra = "" if self._csa.available else " (libdvbcsa missing)"
        return self._state + extra

    # -- life cycle -----------------------------------------------------------
    def start(self, channel, pmt_section=None):
        self._channel = channel
        self._running = True
        self._state = "connecting"
        if pmt_section:
            self.set_pmt(pmt_section)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_pmt(self, pmt_section):
        try:
            self._pmt = parse_pmt(pmt_section)
        except ValueError:
            return
        if self._sock is not None:
            self._send_capmt()

    def stop(self):
        self._running = False
        self._state = "stopped"
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    # -- connection -----------------------------------------------------------
    def _connect(self):
        target = self.settings.get("ca_dvbapi_socket", "/tmp/camd.socket")
        if ":" in target and not os.path.exists(target):
            host, _, port = target.rpartition(":")
            sock = socket.create_connection((host or "127.0.0.1", int(port)), timeout=10)
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(target)
        sock.settimeout(1.0)
        return sock

    def _run(self):
        try:
            self._sock = self._connect()
        except OSError as e:
            self._state = f"no softcam: {e}"
            return
        self._state = "connected"
        self._send_client_info()
        if self._pmt is not None:
            self._send_capmt()
        buf = b""
        while self._running:
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            buf = self._consume(buf)
        self._state = "disconnected"

    # -- outbound -------------------------------------------------------------
    def _send(self, data):
        sock = self._sock
        if sock is None:
            return
        try:
            with self._lock:
                sock.sendall(data)
        except OSError:
            pass

    def _send_client_info(self):
        msg = struct.pack(">IH", DVBAPI_CLIENT_INFO, DVBAPI_PROTOCOL_VERSION)
        msg += bytes([len(LINDVB_CLIENT_NAME)]) + LINDVB_CLIENT_NAME
        self._send(msg)

    def _send_capmt(self):
        if self._pmt is None:
            return
        pmt_pid = self.pmt_pid or (getattr(self._channel, "pmt_pid", 0) if self._channel else 0)
        body = build_ca_pmt(self._pmt, service_pmt_pid=pmt_pid)
        self._send(wrap_ca_pmt(body))
        self._state = "waiting for control word"

    def _send_filter_data(self, demux, filter_num, section):
        msg = struct.pack(">I", DVBAPI_FILTER_DATA)
        msg += bytes([demux & 0xFF, filter_num & 0xFF]) + section
        self._send(msg)

    # -- inbound --------------------------------------------------------------
    def _consume(self, buf):
        """Parse as many complete server messages as ``buf`` holds."""
        while len(buf) >= 4:
            opcode = struct.unpack(">I", buf[:4])[0]
            consumed = self._handle(opcode, buf)
            if consumed is None:            # need more bytes
                break
            buf = buf[consumed:]
        return buf

    def _handle(self, opcode, buf):
        if opcode == DVBAPI_SERVER_INFO:
            if len(buf) < 7:
                return None
            namelen = buf[6]
            total = 7 + namelen
            if len(buf) < total:
                return None
            self._state = "ready"
            return total
        if opcode == DVBAPI_CA_SET_DESCR:
            if len(buf) < 4 + 1 + 4 + 4 + 8:
                return None
            _adapter = buf[4]
            index, parity = struct.unpack(">II", buf[5:13])
            cw = buf[13:21]
            self._csa.set_control_word(parity & 1, cw)
            self._state = "descrambling"
            return 21
        if opcode == DVBAPI_CA_SET_DESCR_MODE:
            return 4 + 1 + 4 + 4 + 4 if len(buf) >= 17 else None
        if opcode == DVBAPI_CA_SET_PID:
            return 4 + 1 + 4 + 4 if len(buf) >= 13 else None
        if opcode == DVBAPI_DMX_SET_FILTER:
            # opcode(4) adapter(1) demux(1) filter_num(1), then the fields of
            # dmx_sct_filter_params one by one (README.dvbapi_protocol): pid(2)
            # filter(16) mask(16) mode(16) timeout(4) flags(4) = 58 bytes. (The
            # C struct is 60 with its padding; counting that held the filter
            # back until two more bytes came and misread everything after it.)
            if len(buf) < DMX_SET_FILTER_SIZE:
                return None
            demux, filter_num = buf[5], buf[6]
            pid = struct.unpack(">H", buf[7:9])[0]
            flt = buf[9:25]
            mask = buf[25:41]
            with self._lock:
                self._filters[(demux, filter_num)] = (pid, flt, mask)
                self._assemblers.setdefault(pid, SectionAssembler())
            return DMX_SET_FILTER_SIZE
        if opcode == DVBAPI_DMX_STOP:
            if len(buf) < 4 + 3 + 2:
                return None
            demux, filter_num = buf[5], buf[6]
            with self._lock:
                self._filters.pop((demux, filter_num), None)
            return 4 + 3 + 2
        if opcode == DVBAPI_ECM_INFO:
            # opcode(4) adapter(1) sid(2) caid(2) pid(2) provid(4) ecm time(4),
            # four length-prefixed strings (card system, reader, source,
            # protocol) and hops(1). Not needed, but skipped whole: dropping
            # byte by byte could take a byte of its strings for an opcode.
            at = 4 + 1 + 2 + 2 + 2 + 4 + 4
            for _ in range(4):
                if len(buf) <= at:
                    return None
                at += 1 + buf[at]
            return at + 1 if len(buf) >= at + 1 else None
        # Unknown opcode: drop one byte to resynchronise.
        return 1

    # -- the TS path ----------------------------------------------------------
    def process_packet(self, packet):
        pid = ts_pid(packet)
        if self._filters:
            self._run_filters(pid, packet)
        return self._csa.descramble_packet(packet)

    def _run_filters(self, pid, packet):
        with self._lock:
            assembler = self._assemblers.get(pid)
            matching = [(d, f, flt, mask) for (d, f), (p, flt, mask)
                        in self._filters.items() if p == pid]
        if assembler is None or not matching:
            return
        for section in assembler.feed(packet):
            for demux, filter_num, flt, mask in matching:
                if section_matches(section, flt, mask):
                    self._send_filter_data(demux, filter_num, section)


# --------------------------------------------------------------------------
#  Hardware CI / CI+ via the kernel CA device
# --------------------------------------------------------------------------
class CIProvider(CAProvider):
    """A hardware CI module (with the user's card) in the adapter's CA device.

    The module descrambles the stream inside the tuner once it has the CA PMT,
    so LinDVB leaves the TS payload alone and only talks EN 50221 to the
    module (see :mod:`lindvb.en50221`), which also provides the CAM menu.
    """

    name = "ci"

    def __init__(self, settings):
        from . import en50221
        self.settings = settings
        self.device = en50221.shared_device(settings)
        self._pmt = None

    @property
    def status(self):
        name = self.device.stack.module_name
        return f"{self.device.state}" + (f" ({name})" if name else "")

    def start(self, channel, pmt_section=None):
        self.device.open()
        if pmt_section:
            self.set_pmt(pmt_section)

    def set_pmt(self, pmt_section):
        try:
            self._pmt = parse_pmt(pmt_section)
        except ValueError:
            return
        self.device.send_ca_pmt(build_ca_pmt(self._pmt, dvbapi=False))

    def process_packet(self, packet):
        return False                        # descrambled in hardware

    def stop(self):
        if self._pmt is not None:
            self.device.send_ca_pmt(build_ca_pmt(self._pmt, cmd_id=CA_PMT_CMD_NOT_SELECTED,
                                                 dvbapi=False))
            self._pmt = None


def builtin_provider(name, settings):
    """Return a built-in provider by name, or ``None``."""
    if name == "dvbapi":
        return DvbApiProvider(settings)
    if name == "ci":
        return CIProvider(settings)
    return None
