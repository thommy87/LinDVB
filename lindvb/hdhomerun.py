# SPDX-License-Identifier: GPL-2.0-or-later
"""HDHomeRun (SiliconDust) network tuners.

An HDHomeRun has two to four tuners for antenna (DVB-T/T2, ATSC, ISDB-T) or
cable (DVB-C, US QAM) and sends what they receive over HTTP. LinDVB uses it
like a local tuner: it asks for a whole frequency,

    http://<host>:5004/tuner<n>/ch<frequency in Hz>

and gets the full MPEG transport stream of that frequency, so the channel
search, several channels of one frequency, the EPG, HbbTV, timeshift and
recordings work as with a DVB card (lindvb.tuner.Capture).

* Finding devices: a broadcast of the HDHomeRun discover packet on UDP
  65001 (the protocol of libhdhomerun), and ``/discover.json`` of each
  device for its model and the number of tuners. A device the broadcast
  does not reach is added by its address.
* The signal: ``/tuner<n>/status`` over the HDHomeRun control protocol (TCP
  65001): ``ch=auto:474000000 lock=t8qam64 ss=83 snq=90 seq=100 ...``.
* Errors: the stream request answers HTTP 503 with an ``X-HDHomeRun-Error``
  code (805 all tuners in use, 807 no signal, ...).

The devices are kept in the setting ``hdhomerun_devices``::

    {"id": 1, "host": "192.168.178.40", "name": "HDHomeRun CONNECT QUATRO",
     "device_id": "1053ABCD", "model": "HDHR5-4DT", "tuners": 4, "systems": []}

``systems`` empty: the reception types follow from the model number. Each
tuner becomes a tuner profile (lindvb.tunerprofiles) with ``"type":
"hdhomerun"`` and an adapter number from :data:`ADAPTER_BASE` up.

No GTK, no GStreamer.
"""

import json
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

from . import ipstream
from .scanprogress import report_channels

ADAPTER_BASE = 5000
TUNERS_PER_DEVICE = 8            # adapter numbers each device may use
HTTP_PORT = 5004                 # the stream port
LAN_SCHEME = "http"              # the devices offer no HTTPS
CONTROL_PORT = 65001             # discovery (UDP) and control (TCP)
USER_AGENT = "LinDVB HDHomeRun"

# libhdhomerun hdhomerun_pkt.h
TYPE_DISCOVER_REQ = 0x0002
TYPE_DISCOVER_RPY = 0x0003
TYPE_GETSET_REQ = 0x0004
TYPE_GETSET_RPY = 0x0005
TAG_DEVICE_TYPE = 0x01
TAG_DEVICE_ID = 0x02
TAG_GETSET_NAME = 0x03
TAG_GETSET_VALUE = 0x04
TAG_ERROR_MESSAGE = 0x05
TAG_TUNER_COUNT = 0x10
TAG_LINEUP_URL = 0x27
TAG_BASE_URL = 0x2A
DEVICE_TYPE_TUNER = 0x00000001
WILDCARD = 0xFFFFFFFF

# what a device receives, by the letters after the dash of its model number
# (HDHR5-4DT, HDHR4-2DT, HDHR5-4DC, HDHR3-EU, HDHR5-4US, HDFX-4K, ...)
MODEL_SYSTEMS = {
    "DT": ["dvb-t", "dvb-t2"],
    "DC": ["dvb-c-a"],
    "DTC": ["dvb-t", "dvb-t2", "dvb-c-a"],
    "EU": ["dvb-t", "dvb-c-a"],
    "TW": ["dvb-t"],
    "US": ["atsc", "dvb-c-b"],
    "K": ["atsc", "dvb-c-b"],
    "CC": ["dvb-c-b"],
    "IS": ["isdb-t"],
}
# reception types to choose from for a device added by hand ("" = from the model)
MANUAL_SYSTEMS = {
    "": [],
    "ter": ["dvb-t", "dvb-t2"],
    "cab": ["dvb-c-a"],
    "atsc": ["atsc", "dvb-c-b"],
}
CARRIED = {"dvb-t", "dvb-t2", "dvb-c-a", "dvb-c-b", "dvb-c-c", "atsc", "isdb-t", "dtmb"}

# X-HDHomeRun-Error codes (HDHomeRun HTTP development guide)
ERRORS = {
    "801": "unknown channel",
    "803": "the device is busy (a channel search is running)",
    "804": "the tuner is in use",
    "805": "all tuners are in use",
    "806": "tuning failed",
    "807": "no signal on this frequency",
    "811": "the channel is copy protected",
}


class HDHomeRunError(RuntimeError):
    pass


# -- devices and tuner profiles ------------------------------------------------------

def is_hdhomerun(profile):
    return bool(profile) and profile.get("type") == "hdhomerun"


def model_systems(model):
    """The delivery systems of a device, from its model number ([] if unknown)."""
    _head, _sep, tail = (model or "").upper().partition("-")
    code = re.sub(r"^\d+", "", tail).split("-")[0]
    return list(MODEL_SYSTEMS.get(code, []))


def device_systems(dev):
    return list(dev.get("systems") or []) or model_systems(dev.get("model"))


def next_device_id(devices):
    return max([int(d.get("id", 0) or 0) for d in devices] + [0]) + 1


def device_label(dev):
    name = (dev.get("name") or "").strip()
    host = dev.get("host", "")
    return f"{name} ({host})" if name and name != host else host


def tuner_count(dev):
    try:
        n = int(dev.get("tuners") or 2)
    except (TypeError, ValueError):
        n = 2
    return max(1, min(TUNERS_PER_DEVICE, n))


def device_profiles(settings):
    """One tuner profile per tuner of each configured HDHomeRun."""
    out = []
    for dev in settings.get("hdhomerun_devices") or []:
        if not dev.get("host"):
            continue
        did = int(dev.get("id", 0) or 0)
        n = tuner_count(dev)
        base = device_label(dev) or dev["host"]
        for i in range(n):
            out.append({
                "type": "hdhomerun", "adapter": ADAPTER_BASE + did * TUNERS_PER_DEVICE + i,
                "frontend": 0, "name": f"HDHomeRun {base}" + (f" #{i + 1}" if n > 1 else ""),
                "systems": device_systems(dev), "enabled": True, "priority": 0, "group": "",
                "server": did, "server_label": base, "host": dev["host"], "tuner": i, "tuners": n,
                "port": int(dev.get("port") or HTTP_PORT)})
    return out


def merge_profiles(saved, settings):
    """*saved* profiles with the HDHomeRun tuners brought up to date: the
    user's choices (on/off, priority, name) stay, the device data comes from
    the settings, tuners of removed devices go and new ones are added."""
    current = {p["adapter"]: p for p in device_profiles(settings)}
    out = []
    for p in saved:
        if not is_hdhomerun(p):
            out.append(p)
            continue
        cur = current.pop(p.get("adapter"), None)
        if cur is None:
            continue
        q = dict(cur)
        for k in ("enabled", "priority", "label"):
            if k in p:
                q[k] = p[k]
        out.append(q)
    out += current.values()
    return out


# -- streams -------------------------------------------------------------------------

def _lan_url(netloc, path):
    """An address on the device. HDHomeRun devices only serve plain HTTP in
    the local network (no TLS), so the scheme cannot be HTTPS."""
    return urllib.parse.urlunsplit((LAN_SCHEME, netloc, path, "", ""))


def stream_url(profile, frequency_khz, delsys=""):
    """The URL of the whole transport stream of a frequency on the profile's tuner."""
    if delsys and delsys not in CARRIED:
        raise HDHomeRunError("An HDHomeRun does not receive {system} channels.".format(
            system=delsys.upper()))
    if not frequency_khz:
        raise HDHomeRunError("The channel has no frequency.")
    host = profile["host"]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = int(profile.get("port") or HTTP_PORT)
    return _lan_url(f"{host}:{port}",
                    f"/tuner{int(profile.get('tuner', 0))}/ch{int(frequency_khz) * 1000}")


def error_text(code, fallback=""):
    """The message for an X-HDHomeRun-Error code."""
    code = (code or "").strip().split(" ")[0]
    if code in ERRORS:
        return ERRORS[code]
    return fallback or (f"error {code}" if code else "")


def open_stream(url, timeout=10):
    """The HTTP response of a stream request, or HDHomeRunError with the reason."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        return urllib.request.urlopen(req, timeout=timeout)       # noqa: S310 - LAN device
    except urllib.error.HTTPError as e:
        reason = error_text(e.headers.get("X-HDHomeRun-Error", "") if e.headers else "",
                            f"HTTP {e.code} {e.reason}")
        e.close()
        raise HDHomeRunError(reason) from None
    except (urllib.error.URLError, OSError) as e:
        raise HDHomeRunError(str(getattr(e, "reason", e))) from None


class StreamReader(ipstream.StreamReader):
    """Reads the transport stream of a frequency from the device in a thread
    (lindvb.ipstream.StreamReader: reconnects, *on_error*, *on_status*)."""

    name = "hdhomerun"

    def _open(self):
        try:
            return open_stream(self.url, timeout=20)
        except HDHomeRunError as e:
            raise OSError(str(e)) from None


# -- the control protocol (UDP discovery, TCP get/set) -------------------------------

def _tag(tag, value):
    n = len(value)
    length = bytes([n]) if n < 0x80 else bytes([(n & 0x7F) | 0x80, n >> 7])
    return bytes([tag]) + length + value


def packet(ptype, tags):
    """A control packet: type, length, the tags, CRC-32 (little endian)."""
    payload = b"".join(_tag(t, v) for t, v in tags)
    body = struct.pack(">HH", ptype, len(payload)) + payload
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def parse_packet(data):
    """(type, [(tag, value)]) of a control packet; HDHomeRunError if broken."""
    if len(data) < 8:
        raise HDHomeRunError("short packet")
    ptype, length = struct.unpack_from(">HH", data)
    if len(data) < 4 + length + 4:
        raise HDHomeRunError("short packet")
    body = data[:4 + length]
    crc = struct.unpack_from("<I", data, 4 + length)[0]
    if zlib.crc32(body) & 0xFFFFFFFF != crc:
        raise HDHomeRunError("bad CRC")
    tags, pos = [], 4
    while pos + 2 <= len(body):
        tag, n = body[pos], body[pos + 1]
        pos += 2
        if n & 0x80:
            if pos >= len(body):
                break
            n = (n & 0x7F) | (body[pos] << 7)
            pos += 1
        tags.append((tag, body[pos:pos + n]))
        pos += n
    return ptype, tags


def _cstr(value):
    return value.split(b"\0", 1)[0].decode("utf-8", "replace")


def discover_request():
    return packet(TYPE_DISCOVER_REQ, [(TAG_DEVICE_TYPE, struct.pack(">I", DEVICE_TYPE_TUNER)),
                                      (TAG_DEVICE_ID, struct.pack(">I", WILDCARD))])


def parse_discover_reply(data):
    """{"device_id", "tuners", "base_url"} of a discover reply, or None."""
    try:
        ptype, tags = parse_packet(data)
    except HDHomeRunError:
        return None
    if ptype != TYPE_DISCOVER_RPY:
        return None
    out = {"device_id": "", "tuners": 0, "base_url": "", "tuner_device": False}
    for tag, value in tags:
        if tag == TAG_DEVICE_TYPE and len(value) == 4:
            out["tuner_device"] = struct.unpack(">I", value)[0] == DEVICE_TYPE_TUNER
        elif tag == TAG_DEVICE_ID and len(value) == 4:
            out["device_id"] = f"{struct.unpack('>I', value)[0]:08X}"
        elif tag == TAG_TUNER_COUNT and value:
            out["tuners"] = value[0]
        elif tag == TAG_BASE_URL:
            out["base_url"] = _cstr(value)
    return out if out["device_id"] else None


def device_from_json(host, info):
    """A device dict (without id) from ``/discover.json``."""
    return {"host": host, "port": HTTP_PORT,
            "name": info.get("FriendlyName") or f"HDHomeRun {info.get('DeviceID', host)}",
            "device_id": str(info.get("DeviceID") or ""),
            "model": str(info.get("ModelNumber") or ""),
            "tuners": int(info.get("TunerCount") or 2), "systems": []}


def fetch_device(host, fetch=None):
    """The device at *host* (address the user typed), from its discover.json."""
    host = (host or "").strip()
    host = re.sub(r"^https?://", "", host).split("/")[0]
    if not host:
        raise HDHomeRunError("No address given.")
    fetch = fetch or _fetch
    try:
        info = json.loads(fetch(_lan_url(host, "/discover.json")))
    except (OSError, ValueError) as e:
        raise HDHomeRunError("{host} does not answer like an HDHomeRun: {reason}".format(
            host=host, reason=getattr(e, "reason", e))) from None
    if not isinstance(info, dict) or not info.get("DeviceID"):
        raise HDHomeRunError("{host} does not answer like an HDHomeRun.".format(host=host))
    return device_from_json(host.rsplit(":", 1)[0] if host.count(":") == 1 else host, info)


def discover(timeout=2.0, fetch=None, sock_factory=None, address=("255.255.255.255", CONTROL_PORT)):
    """HDHomeRun tuners in the local network (UDP broadcast), as device dicts
    without an id."""
    fetch = fetch or _fetch
    make = sock_factory or (lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
    sock = make()
    found = {}
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.3)
        req = discover_request()
        for _i in range(2):
            sock.sendto(req, address)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            rpy = parse_discover_reply(data)
            if rpy and rpy["tuner_device"] and rpy["device_id"] not in found:
                found[rpy["device_id"]] = (addr[0], rpy)
    except OSError:
        pass
    finally:
        sock.close()
    out = []
    for did, (host, rpy) in found.items():
        try:
            dev = fetch_device(host, fetch)
        except HDHomeRunError:
            dev = {"host": host, "port": HTTP_PORT, "name": f"HDHomeRun {did}",
                   "device_id": did, "model": "", "tuners": rpy["tuners"] or 2, "systems": []}
        if rpy["tuners"]:
            dev["tuners"] = rpy["tuners"]
        out.append(dev)
    return out


def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=3) as r:      # noqa: S310 - LAN device
        return r.read(256 * 1024).decode("utf-8", "replace")


def get(host, name, timeout=2.0, port=CONTROL_PORT):
    """The value of *name* ("/tuner0/status") over the control protocol."""
    with socket.create_connection((host.strip("[]"), port), timeout=timeout) as s:
        s.sendall(packet(TYPE_GETSET_REQ, [(TAG_GETSET_NAME, name.encode() + b"\0")]))
        data = b""
        while True:
            if len(data) >= 4:
                need = 4 + struct.unpack_from(">H", data, 2)[0] + 4
                if len(data) >= need:
                    break
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
    ptype, tags = parse_packet(data)
    if ptype != TYPE_GETSET_RPY:
        raise HDHomeRunError("unexpected reply")
    value = None
    for tag, v in tags:
        if tag == TAG_ERROR_MESSAGE:
            raise HDHomeRunError(_cstr(v))
        if tag == TAG_GETSET_VALUE:
            value = _cstr(v)
    if value is None:
        raise HDHomeRunError("no value")
    return value


def parse_status(text):
    """dvbsrc-like figures from a tuner status
    ("ch=auto:474000000 lock=t8qam64 ss=83 snq=90 seq=100 bps=... pps=...").

    ss and snq (0..100) become signal and snr 0..65535."""
    fields = dict(p.partition("=")[::2] for p in (text or "").split() if "=" in p)
    if "ss" not in fields:
        return {}
    try:
        ss, snq = int(fields.get("ss", 0)), int(fields.get("snq", 0))
    except ValueError:
        return {}
    lock = fields.get("lock", "none") not in ("none", "", "(none)")
    return {"signal": min(65535, ss * 65535 // 100), "lock": lock,
            "snr": min(65535, snq * 65535 // 100) if lock else 0}


class StatusPoller:
    """Asks the device for the tuner's status every *interval* seconds in a
    thread and hands the figures to *on_status(dict)* until close()."""

    def __init__(self, host, tuner, on_status, interval=1.0, getter=None):
        self.host, self.tuner, self.on_status = host, int(tuner), on_status
        self.interval = interval
        self.getter = getter or get
        self.status = {}
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"hdhomerun-status{self.tuner}")
        self._thread.start()

    def _run(self):
        fails = 0
        while not self._stop.is_set():
            try:
                st = parse_status(self.getter(self.host, f"/tuner{self.tuner}/status"))
                fails = 0
            except (OSError, HDHomeRunError):
                st = {}
                fails += 1
                if fails >= 5:               # no control port (blocked): stop asking
                    return
            if st and not self._stop.is_set():
                self.status = st
                self.on_status(st)
            self._stop.wait(self.interval)

    def close(self):
        self._stop.set()


# -- channel search ------------------------------------------------------------------

def _vct_channels(sec):
    """{program number: (major.minor, short name)} of an ATSC TVCT/CVCT section."""
    out = {}
    if len(sec) < 10:
        return out
    n, pos = sec[9], 10
    for _i in range(n):
        if pos + 32 > len(sec):
            break
        name = sec[pos:pos + 14].decode("utf-16-be", "replace").strip("\0 ")
        nums = int.from_bytes(sec[pos + 14:pos + 17], "big")
        major, minor = (nums >> 10) & 0x3FF, nums & 0x3FF
        program = struct.unpack_from(">H", sec, pos + 24)[0]
        desc_len = struct.unpack_from(">H", sec, pos + 30)[0] & 0x3FF
        pos += 32 + desc_len
        out[program] = (f"{major}.{minor}", name)
    return out


def _scanner():
    """A lindvb.scscan.TransponderScan that also reads the ATSC virtual
    channel table (PID 0x1FFB), which gives ATSC channels their names."""
    from .ca import SectionAssembler, ts_pid
    from .scscan import TS, TransponderScan

    class Scan(TransponderScan):
        PSIP_PID = 0x1FFB

        def __init__(self):
            super().__init__()
            self.vct = {}
            self._psip = SectionAssembler()

        def feed(self, data):
            for off in range(0, len(data) - TS + 1, TS):
                pkt = data[off:off + TS]
                if pkt[0] == 0x47 and ts_pid(pkt) == self.PSIP_PID:
                    for sec in self._psip.feed(pkt):
                        if sec and sec[0] in (0xC8, 0xC9):
                            self.vct.update(_vct_channels(sec))
            return super().feed(data)

        @property
        def complete(self):
            if self.vct and self.pat is not None:
                return all(sid in self.pmts for sid in self.pat if sid)
            return super().complete

        def channels(self, tp, root="", diseqc=-1):
            out = super().channels(tp, root, diseqc)
            for c in out:
                if c.sid in self.vct:
                    c.vchannel, name = self.vct[c.sid]
                    if name and c.name.startswith("Service "):
                        c.name = name
            return out

    return Scan()


def _open_free(profile, tp, opener):
    """The stream of *tp* on the profile's tuner, or on the next free one when
    another receiver uses it (the tuner that worked is kept in the profile)."""
    first = int(profile.get("tuner", 0))
    n = max(first + 1, int(profile.get("tuners", 1) or 1))
    busy = error_text("804")
    for k in range(n):
        t = (first + k) % n
        try:
            resp = opener(stream_url(dict(profile, tuner=t), tp.frequency,
                                     getattr(tp, "delsys", "")), timeout=8)
        except HDHomeRunError as e:
            if str(e) == busy and k + 1 < n:
                continue
            raise
        profile["tuner"] = t
        return resp
    raise HDHomeRunError(error_text("805"))


def scan(profile, tps, root="", log=print, cancelled=lambda: False, read_wait=8.0,
         opener=None, on_status=None, getter=None, on_channels=None):
    """Search the cable or terrestrial transponders *tps* (lindvb.satip.ScanTp
    like objects) on an HDHomeRun tuner. The device sends the whole frequency,
    so no PID filter is needed. *on_channels(chans)* gets the channels of each
    transponder as soon as they are read. Returns the channels found."""
    opener = opener or open_stream
    profile = dict(profile)
    found = []
    for i, tp in enumerate(tps, 1):
        if cancelled():
            break
        log(f"Scanning frequency {i}/{len(tps)}: {tp.frequency / 1000:g} MHz")
        try:
            resp = _open_free(profile, tp, opener)
        except HDHomeRunError as e:
            log(f"  {e}")
            continue
        ts = _scanner()
        poll = None
        if on_status is not None:
            poll = StatusPoller(profile["host"], profile.get("tuner", 0), on_status,
                                interval=0.5, getter=getter)
            poll.start()
        try:
            end = time.monotonic() + read_wait
            got = False
            while time.monotonic() < end and not cancelled():
                try:
                    data = resp.read1(188 * 348) if hasattr(resp, "read1") else resp.read(188 * 348)
                except OSError as e:
                    log(f"  {e}")
                    break
                if not data:
                    break
                got = True
                ts.feed(data)
                if ts.complete:
                    break
            if not got:
                log("  no signal")
        finally:
            if poll is not None:
                poll.close()
            try:
                resp.close()
            except OSError:
                pass
        chans = ts.channels(tp, root, -1)
        for c in chans:
            c.bandwidth_hz = getattr(tp, "bandwidth_hz", 0) or c.bandwidth_hz
        report_channels(chans, log, on_channels)
        log(f"  {len(chans)} services")
        found += chans
    return found
