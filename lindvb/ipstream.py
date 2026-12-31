# SPDX-License-Identifier: GPL-2.0-or-later
"""Internet streams through the timeshift buffer, and reconnecting them.

Internet TV channels (M3U, Xtream, DVB-I, addresses) used to go straight to
playbin, so pausing one only stopped the download. Now LinDVB reads the
stream itself and writes it into a capture (lindvb.tuner.Capture) like a
tuner's: pause, jumping back, "Keep Timeshift as Recording" and recordings
with teletext and EPG data then work the same way.

How a stream is read depends on what it is:

* MPEG transport stream over HTTP (most M3U and Xtream ``ts`` channels):
  read as it comes (``HttpReader``), every PID kept (teletext, subtitles,
  EIT, the AIT for HbbTV).
* HLS and MPEG-DASH, and anything over HTTP that is not a transport stream:
  GStreamer downloads it (``GstReader``: urisourcebin, the adaptive demuxer,
  parsebin) and mpegtsmux packs the streams into a transport stream. An HLS
  stream made of TS segments is passed on as it is.
* UDP / RTP multicast: GStreamer receives it (``GstReader``), RTP unpacked.

Adaptive streams (HLS / DASH): with the quality "auto" the demuxer still
switches between the variants as the connection allows, and the buffer
keeps what came. HLS and DASH segments start on a key frame, so a change of
picture size inside the buffer plays back without a hitch; a dip stays in
the buffer at the lower quality. "best" keeps the highest variant, which
looks the same all the time but stalls on a slow connection.

A connection that breaks is opened again after 1, 2, 4, 8, 15 and 30
seconds (``RECONNECT_DELAYS``, then every 30 s up to ``RECONNECT_GIVE_UP``
seconds in all); what arrives meanwhile is missing from the buffer. Only a
stream that never delivered anything fails at once, so the caller can fall
back (DVB-I: another instance, otherwise playing it directly).

``StreamReader`` is the reconnecting HTTP reader; lindvb.tvheadend builds
its stream reader (with the server login) on it.

Internet radio goes through the buffer too. The station's song titles (ICY
``StreamTitle``, which GStreamer hands on as tags) would get lost in the
transport stream mpegtsmux makes, so ``GstReader`` writes them into it
itself: one packet on a PID of its own (``META_PID``) whenever the title
changes and again every ``META_REPEAT`` seconds. The player reads them
back at the place it plays (lindvb.player), so a jump back in the buffer
shows the song that ran then. Players that do not know the PID skip it.
"""

import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import sourcestate, widevine
from .i18n import _

# Captures of internet streams get adapter numbers from here up: no
# /dev/dvb adapter, SAT>IP server (100+) or Tvheadend stream (2000+) uses them.
ADAPTER_BASE = 3000
CHUNK = 188 * 348                # about 64 KiB of transport stream packets
CLIENT_NAME = "LinDVB"
TS_PACKET = 188
TS_SYNC = 0x47
REDIRECT_TIMEOUT = 8             # seconds for resolving a gateway redirect
# HTTP answers that mean "not for you": the stream itself is there
REFUSED_CODES = sourcestate.REFUSED_CODES

RECONNECT_DELAYS = (1, 2, 4, 8, 15, 30)     # seconds before each new attempt
RECONNECT_GIVE_UP = 180                     # seconds without a stream before giving up
# a stream that ran this long since its last reconnect starts the delays anew
STABLE_SECONDS = 30
# GStreamer reader: a pipeline that delivered nothing for this long (no
# error either, e.g. a demuxer waiting for a playlist it cannot read) counts
# as broken, so the user gets a message instead of a black picture
FIRST_DATA_TIMEOUT = 20
# ... and one that stops delivering once it ran: a server that stops
# answering in the middle of a segment sends neither data nor an error
# (3sat, zdf-hls-18), so without this the picture just stands still.
# Longer than the longest HLS segments in use (10 s) with room to spare.
STALL_TIMEOUT = 20
STALL_CHECK = 2                  # seconds between two looks
# mpegtsmux failing on its first output (a sound added in that moment):
# the pipeline is built again at once, a few times, before the first data
MUX_RESTARTS = 3
MUX_RESTART_DELAY_MS = 100
# an adaptive stream's streams reach the muxer together (see
# GstReader._leave_out_text), waiting this long at most for each other
GATE_TIMEOUT_MS = 3000
GATE_QUEUE_NS = 10 * 1000 ** 3       # what a waiting stream's queue holds
# a stream into the muxer whose time stamps jump back by more than this:
# hlsdemux2 lost sync with a live playlist (a short dropout) and went back to
# the live head. mpegtsmux then holds the DTS of every buffer at the last one
# ("ignoring DTS going backward") and the sound stayed silent for good after
# the dropout (issue 205), so the pipeline is built anew instead.
BACKSTEP_NS = 1000 ** 3

# HLS audio renditions (EXT-X-MEDIA TYPE=AUDIO, e.g. ARD's "Klare Sprache")
# go into the buffer on PIDs from here, worked out from their NAME, so the
# player can tell them apart by name: a transport stream has no place for it
RENDITION_PID_BASE = 0x1C0
RENDITION_PIDS = 32

# song titles in the buffer (see the module notes); mpegtsmux uses low PIDs
META_PID = 0x1FF0
META_MAGIC = b"LinDVB-meta\x01"
META_REPEAT = 2.0               # seconds between repeats of the same title
META_FIELDS = ("title", "organization")
_META_HEAD = bytes((TS_SYNC, 0x40 | META_PID >> 8, META_PID & 0xFF))

# hlsdemux2 / dashdemux2: start on a good quality instead of climbing up
# through every variant (each switch can stall the picture), and only stop
# to buffer when less than a few seconds are left. On ARD alpha the old
# setting stalled once for 2.6 s and went through five picture sizes in 90 s.
ADAPTIVE_DEMUX_SETTINGS = {"start-bitrate": 5_000_000,              # bit/s
                           "low-watermark-time": 3_000_000_000}     # ns
# The start-bitrate above suits a fast line only: on a slower one (Wi-Fi
# with a weak signal, ~4 Mbit/s) the demuxer starts on a variant the line
# cannot carry and the first seconds arrive slower than real time; in the
# timeshift buffer they stall. The connection speed
# (what the reader got when the picture fell behind real time) is kept,
# also between runs, and the next stream starts below it, never above
# START_BITRATE_MAX. (adaptivedemux2's current-bandwidth stays 0 in 1.24.)
START_BITRATE_MAX = ADAPTIVE_DEMUX_SETTINGS["start-bitrate"]
START_BITRATE_MIN = 300_000
START_BITRATE_SHARE = 0.75      # of the measured bandwidth: headroom for its swings
BANDWIDTH_WINDOW = 10           # seconds after the first data: judged then
BANDWIDTH_KEPT_UP = 0.8         # share of real time the picture has to keep up with
_bandwidth = None               # bit/s, the last measured; None: not read yet


def _bandwidth_file():
    from .config import CACHE_DIR
    return CACHE_DIR / "bandwidth"


def measured_bandwidth():
    """The connection speed (bit/s) an adaptive demuxer last measured, or 0."""
    global _bandwidth
    if _bandwidth is None:
        try:
            _bandwidth = max(0, int(_bandwidth_file().read_text().split()[0]))
        except (OSError, ValueError, IndexError):
            _bandwidth = 0
    return _bandwidth


def note_bandwidth(bps):
    """Keep *bps*, a connection speed an adaptive demuxer measured."""
    global _bandwidth
    try:
        bps = int(bps)
    except (TypeError, ValueError):
        return
    if bps <= 0 or bps == measured_bandwidth():
        return
    _bandwidth = bps
    try:
        f = _bandwidth_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"{bps}\n")
    except OSError:
        pass


def forget_bandwidth():
    """A stream kept up with real time: the line is fast enough for the
    full START_BITRATE_MAX again."""
    global _bandwidth
    if measured_bandwidth() == 0:
        return
    _bandwidth = 0
    try:
        _bandwidth_file().unlink()
    except OSError:
        pass


def judge_bandwidth(size, seconds, media_seconds):
    """After *seconds* of an adaptive stream, *size* bytes and
    *media_seconds* of picture came: less picture than time means the line
    is slower than the stream, and what came is what it carries. A stream
    that kept up raises what is kept; one that came faster than the full
    start-bitrate needs forgets it."""
    if seconds < BANDWIDTH_WINDOW / 2 or size <= 0:
        return
    rate = size * 8 / seconds
    if media_seconds < seconds * BANDWIDTH_KEPT_UP:
        note_bandwidth(rate)
    elif rate * START_BITRATE_SHARE >= START_BITRATE_MAX:
        forget_bandwidth()
    elif measured_bandwidth():
        # it kept up at the lower start: the line carries at least this much,
        # but forgetting it would start the next stream too high again
        note_bandwidth(max(rate, measured_bandwidth()))


def start_bitrate(measured=None):
    """The start-bitrate for an adaptive demuxer (bit/s): START_BITRATE_MAX,
    or below a slower connection speed measured before."""
    bps = measured_bandwidth() if measured is None else measured
    if not bps:
        return START_BITRATE_MAX
    return int(max(START_BITRATE_MIN, min(START_BITRATE_MAX, bps * START_BITRATE_SHARE)))


def adaptive_demux_settings():
    """ADAPTIVE_DEMUX_SETTINGS with the start-bitrate for this connection."""
    out = dict(ADAPTIVE_DEMUX_SETTINGS)
    out["start-bitrate"] = start_bitrate()
    return out
ADAPTIVE_DEMUXERS = ("hlsdemux", "dashdemux", "hlsdemux2", "dashdemux2", "mssdemux",
                     "mssdemux2")
# hlsdemux2 refuses some HLS streams the old hlsdemux reads: "Could not
# determine type of stream" on the first segment (Antena 3 Internacional,
# HEVC from an Astra server), where the direct playback through playbin's
# old hlsdemux plays it. Before the first data such a stream is opened once
# more with the old demuxer, so it still goes through the timeshift buffer.
LEGACY_HLS_DEMUXER = "hlsdemux"


# -- identifying ourselves to a broadcaster -----------------------------------

_user_agent = None


def user_agent():
    """The user agent for stream requests: the same HbbTV terminal agent the
    built-in browser sends (TS 102 796 7.3.2.4).

    A DVB-I service list points at the broadcasters' own CDNs, and several of
    them (ARD's among them) answer 403 Forbidden to a client they do not
    recognise. "LinDVB" alone, or GStreamer's default agent, is such a client;
    the HbbTV agent says what LinDVB is: a TV terminal playing a DVB-I service.
    """
    global _user_agent
    if _user_agent is None:
        try:
            from . import hbbtv
            _user_agent = hbbtv.user_agent(hbbtv.terminal_version())
        except (ImportError, AttributeError):                # pragma: no cover
            _user_agent = CLIENT_NAME
    return _user_agent


def http_headers(extra=None):
    """Request headers for a stream or manifest over HTTP."""
    headers = {"User-Agent": user_agent()}
    headers.update(extra or {})
    return headers


def setup_http_source(src):
    """A GStreamer HTTP source (souphttpsrc, curlhttpsrc) for a stream: send
    our user agent and follow the redirects of a DVB-I gateway; the proxy
    of the network settings."""
    from . import network
    network.setup_source(src)
    if src.find_property("user-agent") is not None:
        src.set_property("user-agent", user_agent())
    if src.find_property("automatic-redirect") is not None:
        src.set_property("automatic-redirect", True)


class _KeepMethod(urllib.request.HTTPRedirectHandler):
    """Notes the redirect chain instead of swallowing it."""

    def __init__(self, seen, steps):
        self.seen, self.steps = seen, steps

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.seen.append(newurl)
        self.steps.append(f"{code} -> {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_redirects(url, timeout=REDIRECT_TIMEOUT, prefer_https=True, trace=None):
    """The address a DVB-I gateway URL ends at, following its redirects
    ourselves, or *url* when it does not redirect.

    DVB-I services point at a gateway (``https://itv.ard.de/dvbi/dash/36/…``)
    that redirects to the CDN carrying the stream, often to plain ``http``.
    Resolving the chain here keeps the player on a single hop, and with
    *prefer_https* a target that also answers over https is used encrypted.

    *trace* is a list that collects the status of every request made, so a
    debug log says which hop refuses the stream and over which scheme.
    """
    steps = trace if trace is not None else []
    seen = []
    from . import network
    opener = network.build_opener(_KeepMethod(seen, steps))
    req = urllib.request.Request(url, headers=http_headers(), method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            final = resp.geturl()
            steps.append(f"{getattr(resp, 'status', 200)} {final}")
    except urllib.error.HTTPError as e:
        final = seen[-1] if seen else url
        steps.append(f"{e.code} {final}")
        e.close()
    except (urllib.error.URLError, OSError, ValueError) as e:
        steps.append(f"failed {url}")
        raise OSError(str(getattr(e, "reason", e)) or e.__class__.__name__) from None
    if not final:
        return url
    if prefer_https and final.startswith("http://") and url.startswith("https://"):
        secure = "https://" + final[len("http://"):]
        ok, status = _answers(secure, timeout)
        steps.append(f"{status} {secure}")
        if ok:
            return secure
    return final


def host_addresses(url, limit=4):
    """The addresses a stream's host resolves to, as text for a debug log.

    A refusal that only hits the country-restricted variants of a stream
    (ZDF's ``/de/`` while ``/dach/`` plays) is about where the connection
    appears to come from, so the next log should say whether it went out
    over IPv6 or IPv4.
    """
    host = urllib.parse.urlsplit(url or "").hostname
    if not host:
        return ""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as e:
        return f"{host}: {e}"
    seen = []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.append(addr)
    return f"{host}: " + ", ".join(seen[:limit])


def _answers(url, timeout=REDIRECT_TIMEOUT):
    """(can *url* be read?, the status or reason of that one request)."""
    req = urllib.request.Request(url, headers=http_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(1)
            return True, getattr(resp, "status", 200)
    except urllib.error.HTTPError as e:
        e.close()
        return False, e.code
    except (urllib.error.URLError, OSError, ValueError) as e:
        return False, str(getattr(e, "reason", e)) or e.__class__.__name__


# -- what a channel is ---------------------------------------------------------

def can_buffer(url):
    """True for addresses LinDVB can read into a capture itself."""
    scheme = urllib.parse.urlsplit(url or "").scheme.lower()
    return scheme in ("http", "https", "udp", "rtp")


def stream_kind(url):
    """"adaptive" (HLS / DASH / Smooth Streaming), "multicast" (UDP / RTP) or
    "http" (anything else over HTTP; usually a transport stream)."""
    parts = urllib.parse.urlsplit(url or "")
    scheme = parts.scheme.lower()
    if scheme in ("udp", "rtp"):
        return "multicast"
    path = (parts.path + "?" + parts.query).lower()
    if ".m3u8" in path or ".mpd" in path or "/manifest" in path or ".ism" in path:
        return "adaptive"
    return "http"


def segment_sample(url, timeout=REDIRECT_TIMEOUT):
    """"content type, first bytes" of the first segment of the HLS playlist
    *url* (the first variant of a master playlist), for the debug log; the
    reason as text when it cannot be read."""
    try:
        for _step in range(2):
            text, final, _c = fetch_manifest(url, timeout=timeout)
            uris = [ln.strip() for ln in text.splitlines()
                    if ln.strip() and not ln.startswith("#")]
            if not uris:
                return "playlist without segments"
            url = urllib.parse.urljoin(final, uris[0])
            if "#EXT-X-STREAM-INF" not in text:
                break
        req = urllib.request.Request(url, headers={**http_headers(), "Range": "bytes=0-15"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            head = resp.read(16)
            ctype = resp.headers.get("Content-Type", "")
        return f"{ctype or 'no content type'}, {head.hex(' ')} ({url})"
    except urllib.error.HTTPError as e:
        e.close()
        return f"HTTP {e.code} ({url})"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return f"{getattr(e, 'reason', e)} ({url})"


def fetch_manifest(url, limit=512 * 1024, timeout=REDIRECT_TIMEOUT):
    """(text, final address, compressed) of a playlist or manifest over HTTP,
    unpacked when the server compressed it (lindvb.streaminfo.decode_body)."""
    from .streaminfo import decode_body, is_compressed
    req = urllib.request.Request(url, headers=http_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(limit)
        enc = resp.headers.get("Content-Encoding", "")
        final = resp.geturl() or url
    text = decode_body(data, enc).decode("utf-8", "replace").lstrip("\ufeff")
    return text, final, is_compressed(data, enc)


def hls_handover(url, timeout=REDIRECT_TIMEOUT, quality="auto", media=None):
    """``(data: address, why)`` to start the HLS playlist *url* from instead
    of *url*, or ``(None, "")``: when the server sends it compressed (which
    GStreamer's HTTP source cannot read) or hlsdemux2 would leave out some of
    its audio renditions (see lindvb.streaminfo.handover_master). Blocking.
    *media*: a list that gets the playlist's renditions (EXT-X-MEDIA)."""
    from .streaminfo import handover_master, parse_hls
    if not url.lower().startswith(("http://", "https://")):
        return None, ""
    try:
        text, final, compressed = fetch_manifest(url, timeout=timeout)
    except (OSError, ValueError):
        return None, ""
    if media is not None:
        try:
            media.extend(parse_hls(text).get("media", []))
        except (ValueError, KeyError, TypeError):
            pass
    return handover_master(text, final, compressed, quality)


def dash_handover(url):
    """``(local address, why)`` to start the DASH manifest *url* from
    instead of *url*, or ``(None, "")``: a live manifest whose segment
    numbers GStreamer works out wrong (lindvb.dashlive). Blocking."""
    from . import dashlive
    return dashlive.check(url)


def is_dash(url):
    return ".mpd" in (url or "").split("?")[0].lower()


def _iso639_2(code):
    """'de' -> 'ger' for the PMT; None for what is no language code."""
    code = (code or "").strip().lower()
    try:
        import gi
        gi.require_version("GstTag", "1.0")
        from gi.repository import GstTag
        return GstTag.tag_get_language_code_iso_639_2B(code)
    except (ImportError, ValueError, TypeError):
        return code if len(code) == 3 and code.isalpha() else None


def rendition_pid(name, taken=()):
    """The PID of the HLS rendition called *name* in the buffer; *taken*
    holds the PIDs already used (the next free one is taken then)."""
    import zlib
    first = zlib.crc32((name or "").encode("utf-8")) % RENDITION_PIDS
    for k in range(RENDITION_PIDS):
        pid = RENDITION_PID_BASE + (first + k) % RENDITION_PIDS
        if pid not in taken:
            return pid
    return None


def rendition_for_pid(media, pid):
    """The rendition of *media* (EXT-X-MEDIA entries, or DASH adaptation
    sets from streaminfo.parse_dash_audio, keyed by their "stream") put on
    *pid*, or None."""
    if not RENDITION_PID_BASE <= pid < RENDITION_PID_BASE + RENDITION_PIDS:
        return None
    taken = set()
    for m in media:
        if m.get("type", "AUDIO") != "AUDIO":
            continue
        p = rendition_pid(m.get("stream") or m.get("name", ""), taken)
        taken.add(p)
        if p == pid:
            return m
    return None


def is_stream(profile):
    """True for the tuner profile of an internet stream capture."""
    return bool(profile) and profile.get("type") == "stream"


def stream_profile(adapter, channel):
    """A tuner profile (lindvb.tunerprofiles) for the capture of one stream."""
    host = urllib.parse.urlsplit(channel.url).hostname or channel.url
    return {"type": "stream", "adapter": adapter, "frontend": 0,
            "name": _("Internet stream {host}").format(host=host)}


def free_adapter(used):
    """The first adapter number for a new stream that *used* does not hold."""
    a = ADAPTER_BASE
    while a in used:
        a += 1
    return a


def looks_like_ts(data):
    """True when *data* starts like an MPEG transport stream: sync bytes 188
    apart (five of them, or all there are in a short piece)."""
    n = len(data)
    if n < 2 * TS_PACKET:
        return n > 0 and data[0] == TS_SYNC and n % TS_PACKET == 0
    for start in range(TS_PACKET):
        if data[start] != TS_SYNC:
            continue
        positions = range(start, min(n, start + TS_PACKET * 5), TS_PACKET)
        if len(positions) >= 2 and all(data[i] == TS_SYNC for i in positions):
            return True
    return False


# -- song titles in the buffer -------------------------------------------------

def meta_packet(fields, cc=0):
    """One transport stream packet that carries *fields* (title, organization).

    The payload is ``META_MAGIC``, one length byte and ``key=value`` lines in
    UTF-8; a title too long for the packet is cut short."""
    room = TS_PACKET - 4 - len(META_MAGIC) - 1
    lines = []
    for key in META_FIELDS:
        value = " ".join(str(fields.get(key) or "").split())
        if value:
            lines.append(f"{key}={value}")
    body = "\n".join(lines).encode("utf-8")
    if len(body) > room:
        body = body[:room].decode("utf-8", "ignore").encode("utf-8")
    payload = META_MAGIC + bytes((len(body),)) + body
    payload += b"\xff" * (TS_PACKET - 4 - len(payload))
    return _META_HEAD + bytes((0x10 | (cc & 0x0F),)) + payload


def parse_meta_packet(packet):
    """The fields of a packet made by meta_packet(), or None."""
    if len(packet) < TS_PACKET or packet[:3] != _META_HEAD:
        return None
    start = 4
    if packet[start:start + len(META_MAGIC)] != META_MAGIC:
        return None
    start += len(META_MAGIC)
    n = packet[start]
    body = bytes(packet[start + 1:start + 1 + n]).decode("utf-8", "replace")
    fields = {}
    for line in body.split("\n"):
        key, sep, value = line.partition("=")
        if sep and key in META_FIELDS and value:
            fields[key] = value
    return fields


def find_meta(data):
    """[(position, fields)] of the song title packets in *data* (a piece of
    transport stream, aligned to its packets or not)."""
    found = []
    i = data.find(_META_HEAD)
    while 0 <= i <= len(data) - TS_PACKET:
        fields = parse_meta_packet(data[i:i + TS_PACKET])
        if fields is not None:
            found.append((i, fields))
            i += TS_PACKET
        else:
            i += 1
        i = data.find(_META_HEAD, i)
    return found


def tag_fields(taglist):
    """Title and station name from a GStreamer tag list (Gst.TAG_TITLE and
    Gst.TAG_ORGANIZATION are "title" and "organization")."""
    out = {}
    for key in META_FIELDS:
        ok, value = taglist.get_string(key)
        if ok and value and value.strip():
            out[key] = value.strip()
    return out


def multicast_source(url):
    """(udp uri, SSM source or None, rtp?) of a udp:// or rtp:// address
    (rtp://source@group:port is source-specific multicast)."""
    import re
    m = re.match(r"(rtp|udp)://(?:([^@/]+)@)?([^:/]+):(\d+)", url or "")
    if not m:
        return url, None, (url or "").startswith("rtp://")
    return f"udp://{m.group(3)}:{m.group(4)}", m.group(2), m.group(1) == "rtp"


class NotTransportStream(Exception):
    """The address answers with something else than a transport stream."""


class Refused(OSError):
    """The server refused the request (HTTP 401, 403 or 451)."""


class Retry:
    """The reconnect delays of one stream: ``next()`` gives the delay before
    the next attempt, or None when it is time to give up."""

    def __init__(self, delays=RECONNECT_DELAYS, give_up=RECONNECT_GIVE_UP,
                 stable=STABLE_SECONDS, clock=time.monotonic):
        self.delays = tuple(delays)
        self.give_up = give_up
        self.stable = stable
        self.clock = clock
        self.attempt = 0
        self.lost_at = None          # when the stream broke (first failed attempt)
        self.up_since = None         # when data flowed again

    def running(self):
        """Data arrives (again)."""
        if self.up_since is None:
            self.up_since = self.clock()

    def broken(self):
        """The connection broke: the delay before the next attempt, or None."""
        now = self.clock()
        if self.up_since is not None and now - self.up_since >= self.stable:
            self.attempt, self.lost_at = 0, None      # it ran fine for a while
        self.up_since = None
        if self.lost_at is None:
            self.lost_at = now
        if now - self.lost_at >= self.give_up:
            return None
        d = self.delays[min(self.attempt, len(self.delays) - 1)]
        self.attempt += 1
        return d


# -- HTTP ------------------------------------------------------------------------

class StreamReader:
    """Reads a stream over HTTP in a thread and hands it on in chunks.

    *on_data(bytes)* gets the stream. *on_status(kind, message)* reports
    ``"reconnecting"`` (the connection broke, another attempt follows) and
    ``"reconnected"``. *on_error(message)* ends it: the first connection
    failed, or reconnecting gave up (never after close()). *on_other()*
    replaces on_error when the address answers with something that is not a
    transport stream (when *expect_ts* is set).
    """

    name = "stream"

    def __init__(self, url, on_data, on_error=None, on_status=None, on_other=None,
                 reconnect=True, expect_ts=False, retry=None):
        self.url = url
        self.on_data = on_data
        self.on_error = on_error
        self.on_status = on_status
        self.on_other = on_other
        self.reconnect = reconnect
        self.expect_ts = expect_ts
        self.retry = retry or Retry()
        self.closed = False
        self.received = 0
        self.reconnects = 0
        self.event = ""                  # the latest event (lindvb.sourcestate)
        self.resolved = False            # a refused address was resolved
        self.gave_up = False             # on_error came: no more attempts
        self._resp = None
        self._thread = None
        self._wake = threading.Event()

    # subclasses: open the connection (a response with read()/read1())
    def _open(self):
        try:
            return self._request(self.url)
        except Refused as e:
            # a gateway that redirects to a CDN refusing us: follow the
            # redirect ourselves and ask the CDN straight away (DVB-I)
            self.resolved = True
            try:
                target = resolve_redirects(self.url)
            except OSError:
                raise Refused(str(e)) from None
            if target == self.url:
                raise Refused(str(e)) from None
            self.url = target
            return self._request(target)

    def _request(self, url):
        req = urllib.request.Request(url, headers=http_headers())
        try:
            return urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as e:
            text = f"HTTP {e.code} {e.reason}"
            e.close()
            if e.code in REFUSED_CODES:
                raise Refused(text) from None
            raise OSError(text) from None
        except urllib.error.URLError as e:
            raise OSError(str(e.reason)) from None

    @property
    def host(self):
        return urllib.parse.urlsplit(self.url).netloc

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"{self.name}-stream")
        self._thread.start()

    def _run(self):
        first = True
        while not self.closed:
            reason = ""
            try:
                self._session(first)
                reason = _("the server ended the stream")
                self.event = sourcestate.ENDED
            except NotTransportStream as e:
                self.event = sourcestate.from_exception(e)
                if not self.closed and self.on_other is not None:
                    self.on_other()
                return
            except (OSError, ValueError) as e:
                reason = str(e) or e.__class__.__name__
                self.event = sourcestate.from_exception(e)
            if self.closed:
                return
            if first and not self.received:
                self._fail(f"{self.host}: {reason}")
                return
            first = False
            delay = self.retry.broken() if self.reconnect else None
            if delay is None:
                self._fail(f"{self.host}: {reason}")
                return
            self.reconnects += 1
            self._status("reconnecting", _("{host}: {reason} – connecting again in {s} s").format(
                host=self.host, reason=reason, s=delay))
            self._wake.wait(delay)
            self._wake.clear()

    def _session(self, first):
        resp = self._open()
        self._resp = resp
        if self.closed:
            self._close_resp(resp)
            return
        checked = not (first and self.expect_ts)
        head = b""
        try:
            while not self.closed:
                data = resp.read1(CHUNK) if hasattr(resp, "read1") else resp.read(CHUNK)
                if not checked:
                    # look at the first few packets before passing anything on
                    head += data
                    if data and len(head) < 5 * TS_PACKET:
                        continue
                    if not head:
                        return
                    if not looks_like_ts(head):
                        raise NotTransportStream()
                    checked, data = True, head
                if not data:
                    return
                if self.retry.up_since is None:
                    self.retry.running()
                    self.event = sourcestate.DATA
                    if self.reconnects:
                        self._status("reconnected", _("{host}: connected again").format(
                            host=self.host))
                self.received += len(data)
                self.on_data(data)
        finally:
            self._close_resp(resp)

    @staticmethod
    def _close_resp(resp):
        try:
            resp.close()
        except OSError:
            pass

    def _status(self, kind, message):
        if not self.closed and self.on_status is not None:
            self.on_status(kind, message)

    def _fail(self, message):
        self.gave_up = True
        if not self.closed and self.on_error is not None:
            self.on_error(message)

    def close(self):
        """Stop reading (the server frees what it holds for the connection)."""
        self.closed = True
        self._wake.set()
        resp = self._resp
        if resp is None:
            return
        import socket
        sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
        try:
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)      # wakes up the blocked read
        except OSError:
            pass


HttpReader = StreamReader


# -- GStreamer -----------------------------------------------------------------------

class GstReader:
    """Receives a stream with GStreamer and hands on a transport stream.

    HLS, DASH, other HTTP media and UDP/RTP multicast: urisourcebin fetches
    it, parsebin takes it apart; a transport stream (multicast, HLS with TS
    segments) is passed on unchanged, other streams are packed by mpegtsmux.
    Same callbacks as StreamReader; errors and the end of the stream lead to
    a new pipeline after the reconnect delays. The bus is watched on the
    GLib main loop.

    With *meta* set (internet radio), the song title and station name the
    stream sends as tags go into the packed transport stream as packets of
    their own (meta_packet).

    With *subtitles* set (stage H), the WebVTT subtitle renditions of an HLS
    stream are loaded beside it and their cues go into the transport stream
    as packets of their own (lindvb.cuebuffer); ``cue_pids`` names their PIDs.

    An HLS stream with renditions gets its track catalog into the transport
    stream too (stage D, lindvb.catalogbuffer): the names and roles of its
    renditions and which PID each went on.
    """

    def __init__(self, url, on_data, on_error=None, on_status=None, quality="auto",
                 reconnect=True, retry=None, meta=False, subtitles=False):
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import GLib, Gst
        self.Gst, self.GLib = Gst, GLib
        if not Gst.is_initialized():
            Gst.init(None)
        self.url = url
        self.on_data = on_data
        self.on_error = on_error
        self.on_status = on_status
        from . import streamquality
        quality = "uhd" if quality == "best" else quality
        self.quality = quality if streamquality.valid(quality) else "auto"
        self.variant = None              # the variant held (lindvb.streamquality.pick)
        self.reconnect = reconnect
        self.retry = retry or Retry()
        self.closed = False
        self.received = 0
        self.reconnects = 0
        self.passthrough = None          # True: TS passed on; False: remuxed
        self._adaptive = False           # an adaptive demuxer (judge_bandwidth)
        self._picture = None             # [first, last] PTS of the picture (ns)
        self._judge = 0                  # the timer of judge_bandwidth
        self.pipeline = None
        self._gen = 0                    # pipeline generation (stale bus messages)
        self._timer = 0
        self._lock = threading.Lock()
        self.meta = meta
        self.meta_fields = {}            # the latest title and station name
        self._meta_due = False           # changed since the last packet
        self._meta_sent = 0.0            # time.monotonic() of the last packet
        self._meta_cc = 0
        self._rendition_pids = set()     # PIDs given to HLS audio renditions
        self.source_uri = None           # what GStreamer opens instead of url
        self._manifest_checked = False   # looked for a compressed playlist
        self._mux_restarts = 0           # muxer failures before the first data
        self.legacy_hls = False          # read with the old hlsdemux (LEGACY_HLS_DEMUXER)
        self._expected = 0
        self._parsed = 0
        self._held = []
        self._gate_timer = 0
        self._watch = 0                  # FIRST_DATA_TIMEOUT timer
        self._stall_watch = 0            # STALL_TIMEOUT timer
        self._last_data = 0.0            # time.monotonic() of the last data
        self.event = ""                  # the latest event (lindvb.sourcestate)
        self.resolved = False            # a refused address was resolved
        self.gave_up = False             # on_error came: no more attempts
        self.cues = None                 # cuebuffer.CueWriter: subtitle cues into the stream
        self.cue_languages = {}          # rendition -> its language (recordings, stage H)
        self._cue_loaders = []
        self._out_lock = threading.Lock()   # the reader's data and the cues between it
        # DASH: the TTML subtitles (EBU-TT-D) of the demuxer, by stream id
        self.dash_cues = False
        self._ttml_names = {}            # stream id -> rendition name
        self._joiners = {}               # stream id -> ttmlcues.Joiner
        self.ttml_samples = self.ttml_far = 0
        # the track catalog into the stream (HLS: its renditions, stage D)
        self.catalog = None
        hls = stream_kind(url) == "adaptive" and ".m3u8" in url.lower()
        self._hls = hls
        self._guarded = False            # noted in lindvb.hlsguard as read by hlsdemux2
        if hls:
            from .catalogbuffer import CatalogWriter
            self.catalog = CatalogWriter(held=lambda: tuple(self.cue_pids))
        if subtitles and hls:
            from .cuebuffer import CueWriter
            self.cues = CueWriter()
        elif subtitles and stream_kind(url) == "adaptive" and is_dash(url):
            from .cuebuffer import CueWriter
            self.cues = CueWriter(running=True)
            self.dash_cues = True

    @property
    def host(self):
        parts = urllib.parse.urlsplit(self.url)
        return parts.netloc or self.url

    @property
    def cue_pids(self):
        """{subtitle rendition: PID} of the cues in the stream (stage H)."""
        return dict(self.cues.pids) if self.cues is not None else {}

    def start(self):
        if self.cues is not None and not self.dash_cues:
            threading.Thread(target=self._load_subtitles, name="lindvb-cues",
                             daemon=True).start()
        if stream_kind(self.url) == "adaptive" and \
                (".m3u8" in self.url.lower() or is_dash(self.url)) and \
                self.url.lower().startswith(("http://", "https://")):
            # an HLS playlist the server sends compressed reaches the demuxer
            # cut short or garbled (variants and renditions missing, or
            # "Invalid manifest"), and hlsdemux2 leaves out audio renditions
            # that share a language: look at it first, in the background.
            # A live DASH manifest may need rewriting (lindvb.dashlive).
            self._manifest_checked = True
            threading.Thread(target=self._check_manifest, args=(None,), daemon=True).start()
        else:
            self._build()

    # -- pipeline ----------------------------------------------------------------
    def _build(self):
        Gst = self.Gst
        widevine.prepare()               # the decryptor, should the stream need it
        self._gen += 1
        gen = self._gen
        self.passthrough = None
        pl = Gst.Pipeline.new(f"ipstream{gen}")
        self._guard_hls()
        if self.legacy_hls:
            self._build_legacy_hls(pl, gen)
            return
        src = Gst.ElementFactory.make("urisourcebin")
        if src is None:
            self.event = sourcestate.UNSUPPORTED
            self._fail("GStreamer element 'urisourcebin' is missing (gst-plugins-base)")
            return
        uri, ssm, rtp = multicast_source(self.url) if stream_kind(self.url) == "multicast" \
            else (self.source_uri or self.url, None, False)
        src.set_property("uri", uri)
        src.connect("source-setup", self._on_source_setup, ssm, rtp)
        pl.add(src)
        self._add_sink(pl, gen)
        pl.connect("deep-element-added", self._on_element)
        # the handlers find the pipeline as their element's parent: passed
        # along, it would be held by its own element, and the pipeline (with
        # its sockets) never freed
        src.connect("pad-added", self._on_source_pad)
        self._start(pl, gen)

    def _guard_hls(self):
        """An HLS address: the old hlsdemux when this one crashed hlsdemux2
        before; else it is noted while hlsdemux2 reads it (lindvb.hlsguard)."""
        if not self._hls:
            return
        from . import debuglog, hlsguard
        if not self.legacy_hls and \
                self.Gst.ElementFactory.find(LEGACY_HLS_DEMUXER) is not None and \
                hlsguard.wants_legacy(self.url, log=lambda t: debuglog.write("Stream", t)):
            self.legacy_hls = True
            debuglog.write("Stream", f"{self.host}: read with the old {LEGACY_HLS_DEMUXER} "
                                     f"(hlsdemux2 crashed on it before)")
        if self.legacy_hls:
            self._unguard_hls()
        elif not self._guarded:
            self._guarded = True
            hlsguard.opened(self.url)

    def _unguard_hls(self):
        if self._guarded:
            from . import hlsguard
            self._guarded = False
            hlsguard.closed(self.url)

    def _add_sink(self, pl, gen):
        """The appsink the transport stream comes out of, and a clean start
        for the muxer and the streams it waits for."""
        Gst = self.Gst
        sink = Gst.ElementFactory.make("appsink")
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        sink.set_property("async", False)
        sink.set_property("max-buffers", 0)
        sink.connect("new-sample", self._on_sample, gen)
        pl.add(sink)
        self._sink = sink
        self._mux = None
        self._rendition_pids = set()
        with self._lock:
            self._expected = 0               # streams the muxer waits for
            self._parsed = 0                 # streams parsebin handed on
            self._held = []
            if self._gate_timer:
                self.GLib.source_remove(self._gate_timer)
                self._gate_timer = 0
        if self.cues is not None:
            self.cues.restart()             # the new muxer starts its PTS again
        if self.catalog is not None:
            self.catalog.restart()          # new PIDs for the renditions

    def _build_legacy_hls(self, pl, gen):
        """The HLS pipeline with the old hlsdemux instead of urisourcebin
        (which always takes hlsdemux2): HTTP source, typefind, hlsdemux; its
        streams go on to parsebin as urisourcebin's would."""
        Gst = self.Gst
        uri = self.source_uri or self.url
        try:
            src = Gst.Element.make_from_uri(Gst.URIType.SRC, uri, None)
        except Exception:                # GLib.Error: no source for the address
            src = None
        find = Gst.ElementFactory.make("typefind")
        demux = Gst.ElementFactory.make(LEGACY_HLS_DEMUXER)
        if src is None or find is None or demux is None:
            self.event = sourcestate.UNSUPPORTED
            self._fail(f"{self.host}: GStreamer element '{LEGACY_HLS_DEMUXER}' is missing")
            return
        self._on_source_setup(None, src, None, False)
        for e in (src, find, demux):
            pl.add(e)
        src.link(find)
        find.link(demux)
        self._add_sink(pl, gen)
        pl.connect("deep-element-added", self._on_element)
        self._on_element(pl, pl, demux)  # added before the handler: its settings
        demux.connect("pad-added", self._on_source_pad)
        self._start(pl, gen)

    def _start(self, pl, gen):
        """Watch the new pipeline *pl* and set it playing."""
        Gst = self.Gst
        bus = pl.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message, gen)
        # the stream choice has to reach the demuxer before it starts
        bus.enable_sync_message_emission()
        bus.connect("sync-message::stream-collection", self._on_collection)
        self.pipeline = pl
        if not self.received:
            self._watch = self.GLib.timeout_add_seconds(FIRST_DATA_TIMEOUT, self._no_data, gen)
        self._last_data = time.monotonic()
        self._stall_watch = self.GLib.timeout_add_seconds(STALL_CHECK, self._stalled, gen)
        if pl.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self._broken(gen, _("could not open the stream"), sourcestate.UNSUPPORTED)

    def _stalled(self, gen):
        """A stream that delivered data and then nothing for STALL_TIMEOUT:
        broken, so it is opened again (or the capture gives up and says so)."""
        if gen != self._gen or self.closed:
            return False                 # its timer was removed with its pipeline
        if self.received and time.monotonic() - self._last_data > STALL_TIMEOUT:
            self._stall_watch = 0
            self._broken(gen, _("no data for {s} s").format(s=STALL_TIMEOUT), sourcestate.STALLED)
            return False
        return True

    def _no_data(self, gen):
        self._watch = 0
        if gen == self._gen and not self.closed and not self.received:
            self._broken(gen, _("no data arrived within {s} s").format(s=FIRST_DATA_TIMEOUT),
                         sourcestate.UNSUPPORTED)
        return False

    def _on_source_setup(self, _bin, source, ssm, rtp):
        Gst = self.Gst
        f = source.get_factory()
        name = f.get_name() if f else ""
        if name == "udpsrc":
            from . import network
            network.setup_source(source)
            if ssm and source.find_property("multicast-source"):
                source.set_property("multicast-source", ssm)
            if rtp:
                source.set_property("caps", Gst.Caps.from_string(
                    "application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T"))
        else:
            setup_http_source(source)

    def _on_element(self, _pl, _bin, element):
        """The adaptive demuxer: the variant choice (auto or the best one).
        A tsdemux in it: the segments for the cue writer's clock."""
        f = element.get_factory()
        if f is not None and f.get_name() == widevine.ELEMENT:
            # a Widevine-protected stream (DASH with CENC): the licence
            from . import debuglog
            widevine.attach(element, self.url, log=lambda t: debuglog.write("Stream", t))
            return
        if f is not None and f.get_name() == "tsdemux" and self.cues is not None:
            self.cues.watch_input(element)
            return
        if f is None or f.get_name() not in ADAPTIVE_DEMUXERS:
            return
        from . import streamquality
        self._adaptive = True
        settings = adaptive_demux_settings()
        if self.variant is not None:
            # a quality profile or a variant chosen for the channel: the
            # demuxer is held on that variant
            settings.update(streamquality.demuxer_settings(f.get_name(), self.variant,
                                                           element.find_property))
        elif self.quality == "uhd":
            # the variants are unknown: a fixed (very high) connection speed
            # makes the demuxer take the best variant and stay there
            for prop in ("connection-bitrate", "connection-speed", "start-bitrate"):
                spec = element.find_property(prop)
                if spec is not None:
                    settings[prop] = getattr(spec, "maximum", 0) or 0
        for k, v in settings.items():
            if element.find_property(k) is not None and v:
                try:
                    element.set_property(k, v)
                except (TypeError, OverflowError, ValueError):
                    pass

    def _on_source_pad(self, src, pad):
        Gst = self.Gst
        pl = src.get_parent()
        if pl is None:
            return
        parse = Gst.ElementFactory.make("parsebin")
        # a transport stream stays one: parsebin hands it on without tsdemux
        parse.connect("autoplug-continue", self._autoplug_continue)
        parse.connect("pad-added", self._on_parsed_pad)
        pl.add(parse)
        parse.sync_state_with_parent()
        pad.link(parse.get_static_pad("sink"))

    @staticmethod
    def _autoplug_continue(_bin, _pad, caps):
        s = caps.get_structure(0) if caps and caps.get_size() else None
        return not (s is not None and s.get_name() == "video/mpegts")

    def _caps_name(self, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        return caps.get_structure(0).get_name() if caps and caps.get_size() else ""

    def _on_tag_event(self, _pad, info):
        """Streaming thread: keep the song title and station name of the stream."""
        ev = info.get_event()
        if ev is not None and ev.type == self.Gst.EventType.TAG:
            new = tag_fields(ev.parse_tag())
            with self._lock:
                fields = dict(self.meta_fields, **new)
                if fields != self.meta_fields:
                    self.meta_fields = fields
                    self._meta_due = True
        return self.Gst.PadProbeReturn.OK

    def _meta_out(self, data):
        """*data* with a song title packet in front when one is due."""
        if not self.meta or self.passthrough is not False or not data or \
                data[0] != TS_SYNC or len(data) % TS_PACKET:
            return data
        now = time.monotonic()
        with self._lock:
            fields = self.meta_fields
            if not fields or not (self._meta_due or now - self._meta_sent >= META_REPEAT):
                return data
            self._meta_due, self._meta_sent = False, now
            cc, self._meta_cc = self._meta_cc, (self._meta_cc + 1) & 0x0F
        return meta_packet(fields, cc) + data

    def _catalog_out(self, data):
        """*data* with the track catalog in front when it is due (stage D)."""
        if self.catalog is None or self.passthrough is not False or not data or \
                data[0] != TS_SYNC or len(data) % TS_PACKET:
            return data
        try:
            return self.catalog.out(data) + data
        except Exception as e:  # noqa: BLE001 - the catalog must never cost the stream
            from . import debuglog
            debuglog.write("Stream", f"{self.host}: no track catalog in the buffer ({e})")
            self.catalog = None
            return data

    def _on_parsed_pad(self, parse, pad):
        Gst = self.Gst
        pl = parse.get_parent()
        if pl is None:
            return
        name = self._caps_name(pad)
        if name == "application/ttml+xml" and self.dash_cues:
            self._ttml_out(pad, pl)
            return
        if self.meta:
            pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_tag_event)
        with self._lock:
            if name == "video/mpegts" and self.passthrough is None:
                self.passthrough = True
                q = Gst.ElementFactory.make("queue")
                pl.add(q)
                q.sync_state_with_parent()
                pad.link(q.get_static_pad("sink"))
                q.link(self._sink)
                return
            if self.passthrough:
                self._drop(pad, pl)
                return
            self.passthrough = False
            if self._mux is None:
                self._mux = Gst.ElementFactory.make("mpegtsmux")
                if self._mux.find_property("alignment") is not None:
                    self._mux.set_property("alignment", 7)
                pl.add(self._mux)
                self._mux.link(self._sink)
                self._mux.sync_state_with_parent()
            chain = [Gst.ElementFactory.make("queue")]
            # H.264 / H.265 as mpegtsmux takes it (byte-stream), with the
            # parameter sets before every key frame: a jump back in the buffer
            # and a change of picture size (another variant) decode at once
            fmt = {"video/x-h264": "h264parse", "video/x-h265": "h265parse"}.get(name)
            if fmt and Gst.ElementFactory.find(fmt):
                parser = Gst.ElementFactory.make(fmt)
                parser.set_property("config-interval", -1)
                cf = Gst.ElementFactory.make("capsfilter")
                cf.set_property("caps", Gst.Caps.from_string(
                    f"{name},stream-format=byte-stream,alignment=au"))
                chain += [parser, cf]
            for e in chain:
                pl.add(e)
            for a, b in zip(chain, chain[1:]):
                a.link(b)
            for e in chain:
                e.sync_state_with_parent()
            pad.link(chain[0].get_static_pad("sink"))
            out = chain[-1].get_static_pad("src")
            out.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._clean_language)
            self._parsed += 1
            held = self._expected > 0
            if held:
                # wait for the other streams (see _leave_out_text) before the
                # muxer sees this one
                q = chain[0]
                q.set_property("max-size-buffers", 0)
                q.set_property("max-size-bytes", 0)
                q.set_property("max-size-time", GATE_QUEUE_NS)
                block = out.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM,
                                      lambda *_a: Gst.PadProbeReturn.OK)
                self._held.append((pl, pad, name, fmt, chain[0], out, block))
                if self._parsed >= self._expected:
                    release, self._held, self._expected = self._held, [], 0
                else:
                    release = None
                    if not self._gate_timer:
                        self._gate_timer = self.GLib.timeout_add(
                            GATE_TIMEOUT_MS, self._open_gate, self._gen)
        if not held:
            self._to_mux(pl, pad, name, fmt, chain[0], out)
        elif release:
            self._release(release)

    def _open_gate(self, gen):
        """Main thread: not every stream came in GATE_TIMEOUT_MS; go on with
        those that did."""
        with self._lock:
            self._gate_timer = 0
            release = []
            if gen == self._gen:
                release, self._held, self._expected = self._held, [], 0
        if release:
            self._release(release)
        return False

    def _release(self, held):
        """Hand the held streams to the muxer together, so its first program
        has them all."""
        Gst = self.Gst
        with self._lock:
            if self._gate_timer:
                self.GLib.source_remove(self._gate_timer)
                self._gate_timer = 0
        # every stream gets its muxer pad before any of them flows: the
        # muxer waits for data on all its pads before its first output
        for pl, pad, name, fmt, first, out, _block in held:
            self._to_mux(pl, pad, name, fmt, first, out)
        for _pl, _pad, _name, _fmt, first, out, block in held:
            first.set_property("max-size-buffers", 200)
            first.set_property("max-size-bytes", 10 * 1024 * 1024)
            first.set_property("max-size-time", Gst.SECOND)
            out.remove_probe(block)

    def _to_mux(self, pl, pad, name, fmt, first, out):
        Gst = self.Gst
        tmpl = self._mux.get_pad_template("sink_%d")
        caps = pad.get_current_caps() or pad.query_caps(None)
        mpad = None
        if fmt or (tmpl is not None and caps is not None and
                   caps.can_intersect(tmpl.get_caps())):
            mpad = self._audio_rendition_pad(pad, name, tmpl, first)
            if mpad is None:
                mpad = self._mux.request_pad_simple("sink_%d")
        if name.startswith("video/") and mpad is not None:
            out.add_probe(Gst.PadProbeType.BUFFER, self._picture_in)
        if self.dash_cues and name.startswith("video/") and mpad is not None:
            # the clock of the TTML cues: the running time of the picture
            # against its PTS out of the muxer (cuebuffer.RunningClock)
            out.add_probe(Gst.PadProbeType.BUFFER, self._video_in)
        linked = mpad is not None and out.link(mpad) == Gst.PadLinkReturn.OK
        if linked:
            out.add_probe(Gst.PadProbeType.BUFFER, self._time_in, {"last": None, "gen": self._gen})
        if not linked:
            # a stream mpegtsmux does not take (e.g. TTML subtitles): drop it
            if mpad is not None:
                self._mux.release_request_pad(mpad)
            fake = Gst.ElementFactory.make("fakesink")
            fake.set_property("sync", False)
            fake.set_property("async", False)
            pl.add(fake)
            fake.sync_state_with_parent()
            out.link(fake.get_static_pad("sink"))

    def _time_in(self, pad, info, seen):
        """Streaming thread: a stream into the muxer whose time stamps jump
        back (BACKSTEP_NS) has the pipeline built anew on the main loop."""
        Gst = self.Gst
        try:
            buf = info.get_buffer()
            t = buf.dts if buf is not None and buf.dts != Gst.CLOCK_TIME_NONE else \
                (buf.pts if buf is not None else Gst.CLOCK_TIME_NONE)
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            if t == Gst.CLOCK_TIME_NONE or ev is None:
                return Gst.PadProbeReturn.OK
            rt = ev.parse_segment().to_running_time(Gst.Format.TIME, t)
            if rt == Gst.CLOCK_TIME_NONE:
                return Gst.PadProbeReturn.OK
            last = seen["last"]
            if last is not None and last - rt > BACKSTEP_NS:
                seen["last"] = None
                self.GLib.idle_add(self._jumped_back, seen["gen"], self._caps_name(pad),
                                   (last - rt) / Gst.SECOND)
                return Gst.PadProbeReturn.OK
            seen["last"] = rt if last is None else max(last, rt)
        except Exception:  # noqa: BLE001 - the check must never cost the stream
            pass
        return Gst.PadProbeReturn.OK

    def _jumped_back(self, gen, name, seconds):
        """Main loop: the time stamps of a stream jumped back (see
        BACKSTEP_NS); a new pipeline gives the muxer a clean start."""
        if gen == self._gen and not self.closed:
            from . import debuglog
            debuglog.write("Stream", f"{self.host}: {name or 'a stream'} jumped back "
                                     f"{seconds:.1f} s; starting the stream again")
            self._broken(gen, _("the stream jumped back in time"), sourcestate.NETWORK)
        return False

    def _picture_in(self, _pad, info):
        """Streaming thread: how far the picture has come (judge_bandwidth)."""
        buf = info.get_buffer()
        if buf is not None and buf.pts != self.Gst.CLOCK_TIME_NONE:
            p = self._picture
            if p is None:
                self._picture = [buf.pts, buf.pts]
            elif buf.pts > p[1]:
                p[1] = buf.pts
        return self.Gst.PadProbeReturn.OK

    def _judge_bandwidth(self, gen, since, size):
        """BANDWIDTH_WINDOW after the first data: did the picture keep up?"""
        self._judge = 0
        if gen != self._gen or self.closed or not self._adaptive or self._picture is None:
            return False
        first, last = self._picture
        seconds = time.monotonic() - since
        judge_bandwidth(self.received - size, seconds, (last - first) / self.Gst.SECOND)
        from . import debuglog
        debuglog.write("Stream", f"{self.host}: {(last - first) / self.Gst.SECOND:.1f} s of "
                                 f"picture in {seconds:.1f} s, "
                                 f"{(self.received - size) * 8 // 1000 // max(1, int(seconds))} "
                                 f"kbit/s; next start-bitrate {start_bitrate()} bit/s")
        return False

    def _video_in(self, pad, info):
        Gst = self.Gst
        try:
            buf = info.get_buffer()
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            if buf is not None and ev is not None and buf.pts != Gst.CLOCK_TIME_NONE:
                rt = ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
                if rt != Gst.CLOCK_TIME_NONE and self.cues is not None:
                    self.cues.video_in(rt / Gst.SECOND)
        except Exception:  # noqa: BLE001 - the subtitles must never cost the stream
            pass
        return Gst.PadProbeReturn.OK

    def _ttml_out(self, pad, pl):
        """A TTML subtitle stream of the DASH demuxer: its cues go to the
        cue writer, not to the muxer (a transport stream cannot carry TTML)."""
        from .ttmlcues import Joiner
        Gst = self.Gst
        st = pad.get_stream()
        sid = st.get_stream_id() if st is not None else ""
        name = self._ttml_names.get(sid)
        writer = self.cues
        fake = Gst.ElementFactory.make("fakesink")
        fake.set_property("sync", False)
        fake.set_property("async", False)
        pl.add(fake)
        fake.sync_state_with_parent()
        if name is not None and writer is not None:
            joiner = Joiner(lambda b, e, text: self._cue_came(writer, name, text, b, e, True))
            self._joiners[sid] = joiner
            pad.add_probe(Gst.PadProbeType.BUFFER, self._ttml_sample, joiner)
        pad.link(fake.get_static_pad("sink"))

    def _ttml_sample(self, pad, info, joiner):
        """Streaming thread: one TTML document, the cues of one sample."""
        from .ttmlcues import parse_ttml, sample_cues
        Gst = self.Gst
        try:
            buf = info.get_buffer()
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            if buf is None or ev is None or buf.pts == Gst.CLOCK_TIME_NONE:
                return Gst.PadProbeReturn.OK
            rt = ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
            if rt == Gst.CLOCK_TIME_NONE:
                return Gst.PadProbeReturn.OK
            dur = buf.duration / Gst.SECOND if buf.duration != Gst.CLOCK_TIME_NONE else 0.0
            self.ttml_samples += 1
            cues = sample_cues(parse_ttml(buf.extract_dup(0, buf.get_size())),
                               buf.pts / Gst.SECOND, dur)
            if cues is None:
                self.ttml_far += 1
                return Gst.PadProbeReturn.OK
            t0 = rt / Gst.SECOND
            joiner.sample([(t0 + b, t0 + e, text) for b, e, text in cues],
                          t0 + dur if dur else None)
        except Exception:  # noqa: BLE001 - the subtitles must never cost the stream
            pass
        return Gst.PadProbeReturn.OK

    def _ttml_streams(self, streams):
        """DASH: the TTML subtitle streams of the collection, named for the
        menu by their language; the cue writer gets their PIDs. Their ids."""
        from . import cuebuffer
        from .media_info import language_name
        Gst = self.Gst
        found = []
        for st in streams:
            caps = st.get_caps()
            if not st.get_stream_type() & Gst.StreamType.TEXT or caps is None or \
                    caps.is_empty() or caps.get_structure(0).get_name() != "application/ttml+xml":
                continue
            found.append(st)
        if not found:
            return []
        if not self._ttml_names:
            names, langs = [], {}
            for st in found:
                tags = st.get_tags()
                ok, lang = tags.get_string(Gst.TAG_LANGUAGE_CODE) if tags else (False, "")
                lang = lang if ok else ""
                base = language_name(lang) or _("Subtitles")
                label, n = base, 1
                while label in names:
                    n += 1
                    label = f"{base} ({n})"
                names.append(label)
                langs[label] = lang
                self._ttml_names[st.get_stream_id()] = label
            pids = cuebuffer.cue_pids(names)
            self.cue_languages = {n: langs[n] for n in pids}
            if self.cues is not None:
                self.cues.set_pids(pids)
            from . import debuglog
            debuglog.write("Stream", f"{self.host}: TTML subtitles into the buffer: " + ", ".join(
                f"{n} (0x{p:04X})" for n, p in pids.items()))
        return [st.get_stream_id() for st in found if st.get_stream_id() in self._ttml_names]

    def _audio_rendition_pad(self, pad, name, tmpl, first):
        """An HLS audio rendition (hlsdemux2 names its stream ".../audio-NAME"):
        a muxer pad on the PID that its name gives (rendition_pid), and its
        language for the PMT when the playlist gives a real one (ARD writes
        LANGUAGE="klare sprache"). None for other streams."""
        from .streaminfo import hls_stream_name
        Gst = self.Gst
        st = pad.get_stream()
        rendition = hls_stream_name(st.get_stream_id(), "audio") if st is not None else ""
        if not name.startswith("audio/") or not rendition:
            return None
        pid = rendition_pid(rendition, self._rendition_pids)
        if pid is None:
            return None
        self._rendition_pids.add(pid)
        if self.catalog is not None:
            self.catalog.rendition(pid, rendition)
        code = self._language_of(st.get_tags())
        if code:
            tl = Gst.TagList.new_empty()
            tl.add_value(Gst.TagMergeMode.REPLACE, Gst.TAG_LANGUAGE_CODE, code)

            def once(qpad, _info):
                # after stream-start, caps and segment, before the first data
                peer = qpad.get_peer()
                if peer is not None:
                    peer.send_event(Gst.Event.new_tag(tl))
                return Gst.PadProbeReturn.REMOVE
            first.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, once)
        return self._mux.request_pad(tmpl, f"sink_{pid}", None)

    def _clean_language(self, pad, info):
        """A language code with stray characters (NDR's DASH: "de`"): the
        language it names for mpegtsmux, which knows no such code (it warned
        at every start and left the PMT without a language)."""
        Gst = self.Gst
        ev = info.get_event()
        if ev is None or ev.type != Gst.EventType.TAG:
            return Gst.PadProbeReturn.OK
        tags = ev.parse_tag()
        ok, lang = tags.get_string(Gst.TAG_LANGUAGE_CODE)
        cleaned = re.sub(r"[^a-z-]", "", lang.lower()) if ok else ""
        if not ok or cleaned == lang or _iso639_2(lang):
            return Gst.PadProbeReturn.OK
        fixed = tags.copy()
        fixed.remove_tag(Gst.TAG_LANGUAGE_CODE)
        code = _iso639_2(cleaned)
        if code:
            fixed.add_value(Gst.TagMergeMode.REPLACE, Gst.TAG_LANGUAGE_CODE, code)
        pad.push_event(Gst.Event.new_tag(fixed))
        return Gst.PadProbeReturn.DROP

    def _language_of(self, tags):
        """The ISO 639-2 code of a stream's tags, or None. A language with a
        private subtag (see lindvb.streaminfo.distinct_languages: "deu-x-3")
        comes as a language name."""
        Gst = self.Gst
        for tag in (Gst.TAG_LANGUAGE_CODE, Gst.TAG_LANGUAGE_NAME):
            ok, lang = tags.get_string(tag) if tags else (False, "")
            code = _iso639_2(lang.split("-x-", 1)[0]) if ok and lang else None
            if code:
                return code
        return None

    def _drop(self, pad, pl):
        fake = self.Gst.ElementFactory.make("fakesink")
        fake.set_property("sync", False)
        fake.set_property("async", False)
        pl.add(fake)
        fake.sync_state_with_parent()
        pad.link(fake.get_static_pad("sink"))

    def _on_sample(self, sink, gen):
        Gst = self.Gst
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.EOS
        if self.closed or gen != self._gen:
            return Gst.FlowReturn.FLUSHING
        buf = sample.get_buffer()
        data = buf.extract_dup(0, buf.get_size())
        received = len(data)
        self._last_data = time.monotonic()
        data = self._catalog_out(self._meta_out(data))
        if self.retry.up_since is None:
            self.retry.running()
            self.event = sourcestate.DATA
            if self.reconnects:
                self.GLib.idle_add(self._status, "reconnected",
                                   _("{host}: connected again").format(host=self.host))
        if not self.received and not self._judge:
            self._picture = None
            self._judge = self.GLib.timeout_add_seconds(
                BANDWIDTH_WINDOW, self._judge_bandwidth, self._gen, time.monotonic(), received)
        self.received += received
        if self.cues is None:
            self.on_data(data)
            return Gst.FlowReturn.OK
        with self._out_lock:                # the cues that come between go in whole
            self.on_data(self._cues_out(data))
        return Gst.FlowReturn.OK

    def _on_message(self, _bus, msg, gen):
        Gst = self.Gst
        if gen != self._gen or self.closed:
            return
        if msg.type == Gst.MessageType.ELEMENT:
            text = widevine.failure(msg)
            if text is not None:
                self._broken(gen, widevine.describe(text, self.url), sourcestate.UNSUPPORTED)
            return
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            if self._muxer_start_failed(msg, err) or self._try_legacy_hls(msg, err):
                return
            event = sourcestate.from_gst_error(err, dbg)
            reason = sourcestate.refused_text(f"{err.message} {dbg or ''}") \
                if event == sourcestate.REFUSED else err.message
            if widevine.is_decrypt_error(err):
                reason = widevine.describe(err.message, self.url)
            self._broken(gen, reason, event)
        elif msg.type == Gst.MessageType.EOS:
            self._broken(gen, _("the server ended the stream"), sourcestate.ENDED)

    def _muxer_start_failed(self, msg, err):
        """mpegtsmux sets up all its streams with its first output and fails
        ("Could not create handler for stream") when a sound's input was added
        in that very moment and has no format yet: HLS sounds come a few
        milliseconds after the picture. Before the first data: build the
        pipeline again at once (up to MUX_RESTARTS times), as nothing is lost."""
        if self.received or msg.src is not self._mux or self._mux_restarts >= MUX_RESTARTS \
                or not err.matches(self.Gst.StreamError.quark(), self.Gst.StreamError.MUX):
            return False
        from . import debuglog
        self._mux_restarts += 1
        debuglog.write("Stream", f"{self.host}: {err.message} before the first data; starting again")
        self._restart_now()
        return True

    def _restart_now(self):
        """Build the pipeline again at once (nothing came yet, nothing is lost)."""
        self._gen += 1                   # ignore what the old pipeline still says
        self._teardown()
        self._timer = self.GLib.timeout_add(MUX_RESTART_DELAY_MS, self._again)

    def _try_legacy_hls(self, msg, err):
        """hlsdemux2 could not make out the segments (see LEGACY_HLS_DEMUXER):
        before the first data, open the stream again with the old hlsdemux,
        once. Returns whether it does."""
        Gst = self.Gst
        f = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
        if self.received or self.legacy_hls or f is None or f.get_name() != "hlsdemux2" \
                or Gst.ElementFactory.find(LEGACY_HLS_DEMUXER) is None \
                or not any(err.matches(Gst.StreamError.quark(), code) for code in
                           (Gst.StreamError.TYPE_NOT_FOUND, Gst.StreamError.WRONG_TYPE)):
            return False
        from . import debuglog
        self.legacy_hls = True
        debuglog.write("Stream", f"{self.host}: hlsdemux2: {err.message}; "
                                 f"trying the old {LEGACY_HLS_DEMUXER}")
        if debuglog.enabled():
            # what hlsdemux2 could not make out, so that the cause can be
            # found from a log rather than only worked around
            url = self.source_uri or self.url
            threading.Thread(target=lambda: debuglog.write(
                "Stream", f"{self.host}: first segment: {segment_sample(url)}"),
                name="lindvb-segment-sample", daemon=True).start()
        self._restart_now()
        return True

    def _on_collection(self, _bus, msg):
        """Streaming thread: the adaptive demuxer offers its streams."""
        self._leave_out_text(msg)

    def _leave_out_text(self, msg):
        """The adaptive demuxer offers its streams: take all but the subtitles.

        Every sound goes into the buffer: dashdemux2 starts with one audio
        adaptation set only, so a DASH stream lost its audio description
        and other languages in timeshift (ONE HD).

        A transport stream cannot carry WebVTT or TTML subtitles, so they are
        dropped anyway. Worse, hlsdemux2 hands its tracks on in step: a
        subtitle track whose segments carry no time stamps (PBS's WebVTT
        captions) holds picture and sound back until its next segment comes,
        so the stream arrived in bursts every few seconds or hardly at all.

        The sound a variant carries itself is left out when the playlist
        gives every sound as a rendition of its own (3sat; see
        lindvb.streaminfo.without_variant_sound)."""
        from .streaminfo import without_variant_sound
        Gst = self.Gst
        f = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
        if f is None or f.get_name() not in ADAPTIVE_DEMUXERS:
            return
        coll = msg.parse_stream_collection()
        streams = [coll.get_stream(i) for i in range(coll.get_size())]
        keep = [st.get_stream_id() for st in without_variant_sound(streams)
                if not st.get_stream_type() & Gst.StreamType.TEXT]
        sounds = sum(1 for st in streams if st.get_stream_type() & Gst.StreamType.AUDIO)
        # DASH with the subtitles in the buffer: the TTML streams go to the
        # cue writer (they do not wait for the muxer)
        text = self._ttml_streams(streams) if self.dash_cues and keep else []
        chosen = keep and (len(keep) < len(streams) or sounds > 1 or text)
        if chosen:
            msg.src.send_event(Gst.Event.new_select_streams(keep + text))
        # the muxer writes its program table with its first output: a stream
        # that comes after it changes the table, and the player's tsdemux then
        # starts all its streams anew, ending a picture that had no key frame
        # yet with an error (a Widevine sound comes later than the picture).
        # So the streams wait for each other, GATE_TIMEOUT_MS at most.
        types = {st.get_stream_type() for st in streams
                 if st.get_stream_id() in keep}
        with self._lock:
            if not self._parsed and self.passthrough is None:
                self._expected = len(keep) if chosen else len(types)

    def _teardown(self):
        if self._watch:
            self.GLib.source_remove(self._watch)
            self._watch = 0
        if self._stall_watch:
            self.GLib.source_remove(self._stall_watch)
            self._stall_watch = 0
        if self._judge:
            self.GLib.source_remove(self._judge)
            self._judge = 0
        pl, self.pipeline = self.pipeline, None
        if pl is not None:
            pl.get_bus().remove_signal_watch()
            # not straight to NULL: the old hlsdemux, which the reader falls
            # back to, can hang there when a segment is refused (lindvb.pipestop)
            from .pipestop import stop_pipeline
            stop_pipeline(pl, what="stream reader")

    def _broken(self, gen, reason, event=sourcestate.NETWORK):
        if gen != self._gen or self.closed:
            return
        self.event = event
        self._gen += 1                   # ignore what the old pipeline still says
        self._teardown()
        if event == sourcestate.REFUSED and not self.received and not self.resolved and \
                (self.source_uri or self.url).lower().startswith(("http://", "https://")):
            # a gateway that redirects to a CDN refusing us: follow the
            # redirect ourselves and ask the CDN straight away (DVB-I), once,
            # as the player does when it plays the stream directly
            self.resolved = True
            threading.Thread(target=self._resolve, args=(reason,), daemon=True).start()
            return
        if not self.received:
            if not self._manifest_checked and stream_kind(self.url) == "adaptive":
                # nothing came: perhaps a playlist the server sends gzip-
                # compressed, which the HTTP source does not unpack
                self._manifest_checked = True
                threading.Thread(target=self._check_manifest, args=(reason,),
                                 daemon=True).start()
                return
            self._fail(f"{self.host}: {reason}")
            return
        delay = self.retry.broken() if self.reconnect else None
        if delay is None:
            self._fail(f"{self.host}: {reason}")
            return
        self.reconnects += 1
        self._status("reconnecting", _("{host}: {reason} – connecting again in {s} s").format(
            host=self.host, reason=reason, s=delay))
        self._timer = self.GLib.timeout_add(int(delay * 1000), self._again)

    def _resolve(self, reason):
        uri = self.source_uri or self.url
        trace = []
        try:
            target = resolve_redirects(uri, trace=trace)
        except OSError:
            target = uri
        self.GLib.idle_add(self._resolved_done, uri, target, reason, trace)

    def _resolved_done(self, uri, target, reason, trace):
        if self.closed:
            return False
        from . import debuglog
        debuglog.write("Stream", f"{self.host}: refused ({reason}); resolved {uri}: "
                                 + "; ".join(trace))
        if target and target != uri:
            self.source_uri = target
            self._build()
        elif any(step[:1] == "2" for step in trace):
            # the same address served the look just now: a one-off refusal
            # (ONE HD, 24.11.), so the reader asks once more
            self._build()
        else:
            self._fail(f"{self.host}: {reason}")
        return False

    def _load_subtitles(self):
        """Thread: the subtitle renditions of the master playlist, each loaded
        by a WebVTT loader of its own whose cues go to the cue writer."""
        from . import cuebuffer, debuglog, vttload
        from .streaminfo import parse_hls
        try:
            text, final, _z = fetch_manifest(self.url)
            media = [m for m in parse_hls(text).get("media", [])
                     if m.get("type") == "SUBTITLES" and m.get("uri") and m.get("name")]
        except (OSError, ValueError) as e:
            debuglog.write("Stream", f"{self.host}: no subtitles for the buffer ({e})")
            self.cues = None                # nothing to write: no clock to keep
            return
        writer = self.cues
        pids = cuebuffer.cue_pids(m["name"] for m in media)
        if not pids:
            self.cues = None
            return
        self.cue_languages = {m["name"]: m.get("language", "") for m in media if m["name"] in pids}
        writer.set_pids(pids)
        loaders, loading = [], set()
        for m in media:
            # one loader a rendition: 3sat names it in two groups (copies
            # of the variant), and every cue came twice
            if m["name"] not in pids or m["name"] in loading:
                continue
            loading.add(m["name"])
            loaders.append(vttload.WebVttLoader(
                final, m["uri"], lambda text, start, end, mapped, name=m["name"]:
                self._cue_came(writer, name, text, start, end, mapped)))
        with self._lock:
            if self.closed:
                return
            self._cue_loaders = loaders
        writer.on_new = lambda: [loader.kick() for loader in loaders]
        for loader in loaders:
            loader.start()
        debuglog.write("Stream", f"{self.host}: subtitles into the buffer: " + ", ".join(
            f"{n} (0x{p:04X})" for n, p in pids.items()))

    def _cue_came(self, writer, name, text, start, end, mapped):
        """Loader thread: a cue for the writer, into the stream at once when
        it is due already (the next video comes a whole segment later)."""
        writer.cue(name, text, start, end, mapped)
        with self._out_lock:
            if self.closed:
                return
            data = writer.due_now()
            if data:
                self.on_data(data)

    def _cues_out(self, data):
        """*data* with the packets of the cues due after it (stage H)."""
        try:
            aligned = bool(data) and data[0] == TS_SYNC and not len(data) % TS_PACKET
            return data + self.cues.out(data, aligned, same=bool(self.passthrough))
        except Exception:  # noqa: BLE001 - the subtitles must never cost the stream
            return data

    def _check_manifest(self, reason):
        if reason is None and self.quality != "auto" and is_dash(self.url):
            self._pick_variant()
        if is_dash(self.url):
            uri, why = dash_handover(self.url)
        else:
            media = []
            uri, why = hls_handover(self.url, quality=self.quality, media=media)
            if self.catalog is not None and media:
                self.catalog.set_media(media)
        self.GLib.idle_add(self._manifest_checked_done, uri, reason, why)

    def _pick_variant(self):
        """Thread: the variant the quality choice holds (lindvb.streamquality);
        DASH only: an HLS playlist is handed over with that variant alone."""
        from . import debuglog, streamquality
        try:
            text, _final, _z = fetch_manifest(self.url)
        except (OSError, ValueError) as e:
            debuglog.write("Stream", f"{self.host}: quality {self.quality}: no variants ({e})")
            return
        found = streamquality.variants(text)
        self.variant = streamquality.pick(found, self.quality)
        if self.variant is not None:
            debuglog.write("Stream", f"{self.host}: quality {self.quality}: holding "
                                     f"{streamquality.label(self.variant, found)} "
                                     f"({self.variant['bandwidth']} bit/s) of {len(found)} variants")

    def _manifest_checked_done(self, uri, reason, why=""):
        """*reason*: why the pipeline broke (None: checked before the start)."""
        if self.closed:
            return False
        if uri:
            from . import debuglog
            what = "the manifest rewritten" if is_dash(self.url) else "the playlist itself"
            debuglog.write("Stream", f"{self.host}: {why}; handing GStreamer {what}")
            self.source_uri = uri
            self._build()
        elif reason is None:
            self._build()
        else:
            self._fail(f"{self.host}: {reason}")
        return False

    def _again(self):
        self._timer = 0
        if not self.closed:
            self._build()
        return False

    def _status(self, kind, message):
        if not self.closed and self.on_status is not None:
            self.on_status(kind, message)
        return False

    def _fail(self, message):
        self.gave_up = True
        if not self.closed and self.on_error is not None:
            self.on_error(message)

    def close(self):
        with self._lock:
            self.closed = True
            loaders, self._cue_loaders = self._cue_loaders, []
        if self._timer:
            self.GLib.source_remove(self._timer)
            self._timer = 0
        self._teardown()
        self._unguard_hls()
        for loader in loaders:
            loader.stop()
        if self.cues is not None:
            from . import debuglog
            if debuglog.enabled():
                ttml = ""
                if self.dash_cues:
                    joined = sum(j.joined for j in self._joiners.values())
                    ttml = (f"; TTML: {self.ttml_samples} samples, {joined} cues joined "
                            f"across samples, {self.ttml_far} samples whose times lie "
                            f"far from the sample")
                debuglog.write("Stream", f"{self.host}: {self.cues.report()}{ttml}")


# -- the source of a capture -------------------------------------------------------

class StreamSource:
    """What a capture reads an internet channel with: picks the reader for
    the address and switches from HTTP to GStreamer when an HTTP address is
    not a transport stream. Same interface as the readers. *meta*: write the
    song titles into the stream (internet radio; see GstReader); *subtitles*:
    the cues of the HLS subtitle renditions (stage H)."""

    def __init__(self, url, on_data, on_error=None, on_status=None, quality="auto",
                 reconnect=True, meta=False, subtitles=False):
        self.url = url
        self.meta = meta
        self.subtitles = subtitles
        self.on_data = on_data
        self.on_error = on_error
        self.on_status = on_status
        self.quality = quality
        self.reconnect = reconnect
        self.closed = False
        self.kind = stream_kind(url)
        self.reader = None
        self._event = ""                 # no reader could be made

    @property
    def received(self):
        return self.reader.received if self.reader is not None else 0

    @property
    def event(self):
        """The latest event of the reader (lindvb.sourcestate)."""
        return self._event or getattr(self.reader, "event", "")

    @property
    def resolved(self):
        return bool(getattr(self.reader, "resolved", False))

    @property
    def gave_up(self):
        return bool(getattr(self.reader, "gave_up", False)) or bool(self._event)

    @property
    def reconnects(self):
        return getattr(self.reader, "reconnects", 0) if self.reader is not None else 0

    @property
    def cue_pids(self):
        """{subtitle rendition: PID} of the cues in the buffer (stage H)."""
        return getattr(self.reader, "cue_pids", {}) if self.reader is not None else {}

    @property
    def cue_languages(self):
        """{subtitle rendition: language} of the cues in the buffer."""
        return dict(getattr(self.reader, "cue_languages", {}) or {}) \
            if self.reader is not None else {}

    def start(self):
        if self.kind == "http":
            self.reader = StreamReader(self.url, self.on_data, self.on_error, self.on_status,
                                       on_other=self._other, reconnect=self.reconnect,
                                       expect_ts=True)
            self.reader.start()
        else:
            self._start_gst()

    def _start_gst(self):
        if self.closed:
            return False
        try:
            self.reader = GstReader(self.url, self.on_data, self.on_error, self.on_status,
                                    quality=self.quality, reconnect=self.reconnect,
                                    meta=self.meta, subtitles=self.subtitles)
        except (ImportError, ValueError) as e:
            self._event = sourcestate.UNSUPPORTED
            if self.on_error is not None:
                self.on_error(str(e))
            return False
        self.reader.start()
        return False

    def _other(self):
        """HTTP reader thread: not a transport stream; GStreamer takes it apart."""
        from gi.repository import GLib
        GLib.idle_add(self._start_gst)

    def close(self):
        self.closed = True
        if self.reader is not None:
            self.reader.close()
