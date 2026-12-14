# SPDX-License-Identifier: GPL-2.0-or-later
"""Live DASH manifests GStreamer counts wrong, rewritten so it counts right.

Live DASH from AWS Elemental MediaPackage (SRF, RTS, RSI and others) names
its segments by number and lists them in a SegmentTimeline whose times are
large: ``<Period start="PT24438H">`` (hours since the availability start)
and ``<S t="89850354800000" .../>`` (media time since the encoder started).
GStreamer 1.24 cannot play that:

* dashdemux (playbin) refuses a duration of 24 hours or more ("Hour out of
  range"), takes the period as starting at 0 and asks for segments that do
  not exist yet.
* dashdemux and dashdemux2 both find the segment for a time with
  ``(ts - segment start + start of the first segment) / duration``
  (gst_mpd_client_stream_seek). The start of the first segment should not be
  there; when it is large, the number comes out far too high: 404 for every
  segment, or "Seek to after last segment" and no request at all. The
  picture stays black.

The fix here is a local HTTP server (``Proxy``) that hands GStreamer the
manifest rewritten:

* The period starts at 0; ``availabilityStartTime`` moves on by the old
  period start and the start of the first segment, so every segment keeps
  its time on the wall clock.
* A SegmentTimeline whose segments are all about the same length (video
  exactly, audio in a pattern that averages out) becomes a SegmentTemplate
  with ``duration``: GStreamer then works the number out from the time,
  which is right. ``startNumber`` and ``presentationTimeOffset`` are chosen
  so that each number still belongs to the same segment and the same media
  time. The reference point is kept for as long as the period lasts, so the
  manifest GStreamer sees on each update is the same.
* An absolute ``BaseURL`` points the segments at the broadcaster's server,
  and ``Location`` (where the next update would come from) is dropped so the
  updates come through here too.

The segments themselves do not go through LinDVB. Manifests that do not need
the fix (on-demand, no timeline, ``$Time$`` addresses, more than one period,
irregular segments) are not rewritten (``check`` says so).
"""

import hashlib
import html
import http.server
import re
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from xml.sax.saxutils import escape

MANIFEST_LIMIT = 8 * 1024 * 1024
FETCH_TIMEOUT = 6

_ATTR = re.compile(r'([\w:.-]+)\s*=\s*("([^"]*)"|\'([^\']*)\')')
_TEMPLATE = re.compile(r"<(?:\w+:)?SegmentTemplate\b([^>]*?)>(.*?)</(?:\w+:)?SegmentTemplate\s*>",
                       re.S)
_TIMELINE = re.compile(r"<(?:\w+:)?SegmentTimeline\b[^>]*>(.*?)</(?:\w+:)?SegmentTimeline\s*>", re.S)
_S = re.compile(r"<(?:\w+:)?S\b([^>]*?)/?>")
_PERIOD = re.compile(r"<(?:\w+:)?Period\b([^>]*?)(/?)>")
_DURATION = re.compile(r"^P(?:(\d+(?:\.\d+)?)Y)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)D)?"
                       r"(?:T(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?)?$")
_DATETIME = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?\s*"
                       r"(Z|[+-]\d\d:?\d\d)?$")


def _attrs(text):
    return {m.group(1).split(":")[-1]: m.group(3) if m.group(3) is not None else m.group(4)
            for m in _ATTR.finditer(text)}


def _set_attr(tag, name, value):
    """*tag* (the text inside ``<...>``) with attribute *name* set to *value*."""
    pat = re.compile(r'(\s%s\s*=\s*)("[^"]*"|\'[^\']*\')' % re.escape(name))
    if pat.search(tag):
        return pat.sub(lambda m: f'{m.group(1)}"{value}"', tag, count=1)
    return f'{tag.rstrip()} {name}="{value}"'


def _drop_attr(tag, name):
    return re.sub(r'\s%s\s*=\s*("[^"]*"|\'[^\']*\')' % re.escape(name), "", tag)


def parse_duration(text):
    """An ISO 8601 duration (``PT24438H``, ``P1DT2.5S``) as a Fraction of
    seconds, or None. Years and months count 365 and 30 days, as GStreamer's."""
    m = _DURATION.match((text or "").strip())
    if not m or not any(m.groups()):
        return None
    secs = Fraction(0)
    for value, unit in zip(m.groups(), (365 * 86400, 30 * 86400, 86400, 3600, 60, 1)):
        if value:
            secs += Fraction(value) * unit
    return secs


def parse_datetime(text):
    """An xs:dateTime as an aware datetime (UTC when it names no zone), or None."""
    m = _DATETIME.match((text or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, s, frac, zone = m.groups()
    micro = int((frac or "0")[:6].ljust(6, "0"))
    tz = timezone.utc
    if zone and zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        hh, mm = int(zone[1:3]), int(zone[-2:])
        tz = timezone(sign * timedelta(hours=hh, minutes=mm))
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro, tzinfo=tz)
    except ValueError:
        return None


def format_datetime(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _timeline(body):
    """The segments of a SegmentTimeline: [(t, d)], or None when it cannot
    be counted (``r="-1"``, missing ``d``)."""
    segs = []
    t = 0
    for m in _S.finditer(body):
        a = _attrs(m.group(1))
        try:
            if "t" in a:
                t = int(a["t"])
            d = int(a["d"])
            r = int(a.get("r", "0"))
        except (KeyError, ValueError):
            return None
        if r < 0 or d <= 0:
            return None
        for _i in range(r + 1):
            segs.append((t, d))
            t += d
    return segs or None


def _regular(segs):
    """The mean segment length (Fraction) when every segment starts within a
    quarter of it of where the mean puts it, else None."""
    first = segs[0][0]
    end = segs[-1][0] + segs[-1][1]
    mean = Fraction(end - first, len(segs))
    for i, (t, _d) in enumerate(segs):
        if abs(t - first - i * mean) > mean / 4:
            return None
    return mean


class _Template:
    def __init__(self, match, attrs, segs, mean):
        self.match, self.attrs, self.segs, self.mean = match, attrs, segs, mean
        self.timescale = int(attrs.get("timescale", "1") or 1)
        self.pto = int(attrs.get("presentationTimeOffset", "0") or 0)
        self.start_number = int(attrs.get("startNumber", "1") or 1)

    def first_start(self, period_start):
        """When the first segment of the timeline starts, in seconds after
        the availability start (what GStreamer adds wrongly)."""
        return period_start + Fraction(self.segs[0][0] - self.pto, self.timescale)


def _templates(text):
    """The SegmentTemplates with a timeline that this module can rewrite,
    or None when any of them cannot be (then nothing is rewritten)."""
    found = []
    for m in _TEMPLATE.finditer(text):
        tl = _TIMELINE.search(m.group(2))
        if tl is None:
            continue
        a = _attrs(m.group(1))
        media = a.get("media", "")
        if "$Number" not in media or "$Time" in media or "timescale" not in a:
            return None
        segs = _timeline(tl.group(1))
        mean = _regular(segs) if segs else None
        if mean is None or mean < 1:
            return None
        found.append(_Template(m, a, segs, mean))
    return found


def _lengths(templates):
    """{template: segment length in timescale units} for the rewritten
    templates. The mean of a window that does not hold whole cycles of an
    audio pattern (6.016, 5.995, 5.995, 5.995 s) is a little off, and a
    length a little off makes GStreamer lose its place at each update (it
    loads a segment twice and the stream stalls). So a template whose
    segments all have the same length gives the length (video); the others
    take it when theirs come close to it, or else their own rounded to
    the millisecond."""
    exact = [Fraction(t.segs[0][1], t.timescale) for t in templates
             if all(d == t.segs[0][1] for _t, d in t.segs)]
    out = {}
    for t in templates:
        secs = Fraction(t.mean, t.timescale)
        ref = next((e for e in exact if abs(secs - e) <= e / 100), None)
        if ref is None:
            ref = Fraction(round(secs * 1000), 1000)
        out[id(t)] = max(1, round(ref * t.timescale))
    return out


def analyse(text):
    """Why *text* (a DASH manifest) needs rewriting, or '' when it does not
    or cannot be rewritten."""
    if not re.search(r"<(?:\w+:)?MPD\b[^>]*\btype\s*=\s*[\"']dynamic[\"']", text):
        return ""
    periods = list(_PERIOD.finditer(text))
    if len(periods) != 1:
        return ""
    mpd = re.search(r"<(?:\w+:)?MPD\b([^>]*)>", text)
    if parse_datetime(_attrs(mpd.group(1)).get("availabilityStartTime", "")) is None:
        return ""
    templates = _templates(text)
    if not templates:
        return ""
    start = parse_duration(_attrs(periods[0].group(1)).get("start", "PT0S"))
    if start is None:
        return ""
    late = [t for t in templates
            if t.first_start(start) >= Fraction(t.mean, t.timescale)]
    if not late:
        return ""
    first = late[0].first_start(start)
    return (f"segment timeline starts {float(first) / 3600:.0f} h after the availability "
            f"start (period start {float(start) / 3600:.0f} h)")


def rewrite(text, base_url, anchors=None):
    """*text* (a live DASH manifest from *base_url*) the way GStreamer counts
    its segments right, or None when it needs no rewriting (see ``analyse``).

    *anchors*: a dict kept between the updates of one stream; it holds the
    reference point of the period so each update comes out the same."""
    if not analyse(text):
        return None
    anchors = {} if anchors is None else anchors
    period = _PERIOD.search(text)
    pattrs = _attrs(period.group(1))
    pstart = parse_duration(pattrs.get("start", "PT0S"))
    mpd = re.search(r"<(?:\w+:)?MPD\b([^>]*)>", text)
    ast = parse_datetime(_attrs(mpd.group(1))["availabilityStartTime"])
    templates = _templates(text)

    key = pattrs.get("id", "") + "|" + format_datetime(ast)
    ref = anchors.get(key)
    if ref is None:
        # whole microseconds, so availabilityStartTime says it exactly
        ref = Fraction(round(min(t.first_start(pstart) for t in templates) * 1_000_000),
                       1_000_000)
        anchors.clear()
        anchors[key] = ref

    lengths = _lengths(templates)
    out = []
    pos = 0
    for t in templates:
        ts = t.timescale
        duration = lengths[id(t)]
        seg_len = Fraction(duration, ts)                   # seconds
        # media time of the new period's start; the numbers keep their segments
        pto = t.pto + round((ref - pstart) * ts)
        n0 = t.start_number - round((t.first_start(pstart) - ref) / seg_len)
        tag = t.match.group(1)
        tag = _set_attr(tag, "startNumber", str(n0))
        tag = _set_attr(tag, "presentationTimeOffset", str(pto))
        tag = _set_attr(tag, "duration", str(duration))
        body = _TIMELINE.sub("", t.match.group(2))
        out.append(text[pos:t.match.start()])
        out.append(f"<SegmentTemplate{tag}>{body}</SegmentTemplate>")
        pos = t.match.end()
    out.append(text[pos:])
    text = "".join(out)

    # the period from 0, the availability start moved on to it
    new_ast = ast + timedelta(microseconds=int(ref * 1_000_000))
    period = _PERIOD.search(text)
    ptag = _set_attr(period.group(1), "start", "PT0S")
    text = text[:period.start()] + f"<Period{ptag}{period.group(2)}>" + text[period.end():]
    mpd = re.search(r"<((?:\w+:)?MPD)\b([^>]*)>", text)
    mtag = _set_attr(mpd.group(2), "availabilityStartTime", format_datetime(new_ast))
    text = text[:mpd.start()] + f"<{mpd.group(1)}{mtag}>" + text[mpd.end():]
    return absolute(text, base_url)


def absolute(text, base_url):
    """*text* served from elsewhere: its MPD-level BaseURL made absolute
    against *base_url* (added when there is none), its Location dropped."""
    text = re.sub(r"<(?:\w+:)?(?:Location|PatchLocation)\b[^>]*>.*?</(?:\w+:)?"
                  r"(?:Location|PatchLocation)\s*>\s*", "", text, flags=re.S)
    period = _PERIOD.search(text)
    head_end = period.start() if period else len(text)
    head = text[:head_end]
    m = re.search(r"(<(?:\w+:)?BaseURL\b[^>]*>)\s*([^<]*?)\s*(</(?:\w+:)?BaseURL\s*>)", head)
    if m:
        url = urllib.parse.urljoin(base_url, m.group(2).replace("&amp;", "&"))
        return (text[:m.start()] + m.group(1) + escape(url) + m.group(3) + text[m.end():])
    if period is None:
        return text
    return text[:head_end] + f"<BaseURL>{escape(base_url)}</BaseURL>\n  " + text[head_end:]


# -- the local server ----------------------------------------------------------

class _Stream:
    def __init__(self, url):
        self.url = url
        self.anchors = {}
        self.lock = threading.Lock()


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "LinDVB"
    protocol_version = "HTTP/1.0"

    def do_GET(self):  # noqa: N802 - the http.server name
        parts = self.path.split("?")[0].strip("/").split("/")
        stream = self.server.streams.get(parts[1]) if len(parts) >= 2 and parts[0] == "dash" \
            else None
        if stream is None:
            self.send_error(404)
            return
        try:
            body = self.server.serve(stream)
        except (OSError, ValueError) as e:
            self.send_error(502, explain=str(e))
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/dash+xml")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):
        pass


class Proxy(http.server.ThreadingHTTPServer):
    """Serves the manifests of ``register``ed streams on 127.0.0.1,
    fetched afresh from the broadcaster each time and rewritten."""

    daemon_threads = True

    def __init__(self, fetch):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.fetch = fetch                    # url -> (text, final url)
        self.streams = {}
        threading.Thread(target=self.serve_forever, name="lindvb-dash", daemon=True).start()

    def register(self, url):
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        self.streams.setdefault(key, _Stream(url))
        return f"http://127.0.0.1:{self.server_address[1]}/dash/{key}/manifest.mpd"

    def serve(self, stream):
        text, final = self.fetch(stream.url)
        with stream.lock:
            fixed = rewrite(text, final, stream.anchors)
        return fixed if fixed is not None else absolute(text, final)


_proxy = None
_proxy_lock = threading.Lock()


def _fetch(url):
    from .ipstream import fetch_manifest
    text, final, _z = fetch_manifest(url, MANIFEST_LIMIT, FETCH_TIMEOUT)
    return text, final


def local_address(url):
    """The address on LinDVB's local server that serves *url* rewritten."""
    global _proxy
    with _proxy_lock:
        if _proxy is None:
            _proxy = Proxy(_fetch)
        return _proxy.register(url)


def known(url):
    """The local address of *url* when an earlier ``check`` asked for one
    (a recording of the channel that plays), else None. Does not block."""
    with _proxy_lock:
        if _proxy is None:
            return None
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return _proxy.register(url) if key in _proxy.streams else None


def check(url, text=None):
    """``(local address, why)`` to play the DASH manifest *url* from, or
    ``(None, "")`` when GStreamer can have it as it is. *text*: the manifest,
    when already fetched. Blocking (fetches it otherwise)."""
    if not url.lower().startswith(("http://", "https://")):
        return None, ""
    if text is None:
        try:
            text, _final = _fetch(url)
        except (OSError, ValueError):
            return None, ""
    why = analyse(text)
    if not why:
        return None, ""
    return local_address(url), why


_DYNAMIC = re.compile(r"<(?:[\w.-]+:)?MPD\b[^>]*\btype\s*=\s*[\"']dynamic[\"']", re.S)
_LOCATION = re.compile(r"<(?:[\w.-]+:)?Location\b[^>]*>\s*(https?://[^<\s]+)\s*<", re.S)


def saved_live(text):
    """For a DASH manifest saved to a file: ``(live, address)``. *live* is
    True for a live (dynamic) manifest, which GStreamer reads again and
    again for new segments, so a copy on disk soon runs out of them;
    *address* is where the manifest says it can be fetched anew (its
    <Location>), or ''."""
    head = text[:65536]
    if not _DYNAMIC.search(head):
        return False, ""
    m = _LOCATION.search(head)
    return True, html.unescape(m.group(1)) if m else ""


def saved_live_message():
    """What to tell the user about a saved live manifest without an address."""
    from .i18n import _
    return _("This is a live MPEG-DASH stream saved to a file. A live stream cannot "
             "play from a saved copy: add its web address (the address of the .mpd file) "
             "instead.")
