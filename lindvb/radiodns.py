# SPDX-License-Identifier: GPL-2.0-or-later
"""RadioDNS SPI: the programme guide of radio stations from the internet.

Radio stations publish their service list and programme guide as XML
(ETSI TS 102 818, "Service and Programme Information", SPI 3.1) on a
server of their own:

  * ``https://<host>/radiodns/spi/3.1/SI.xml`` lists the stations, each with
    its names, logos and *bearers*: the DAB and FM ids and the addresses of
    its internet streams (``https://dispatcher.rndfnk.com/br/br3/live/mp3/mid``).
  * ``https://<host>/radiodns/spi/3.1/id/<fqdn>/<serviceIdentifier>/<YYYYMMDD>_PI.xml``
    is the programme of one station for one day.

A server is found by the DNS SRV record ``_radiospi._tcp.<domain>`` (or the
older ``_radioepg._tcp.<domain>``). For an internet radio there is no DAB or
FM id to look up, so LinDVB asks the server named by the domain of the
channel's stream, the servers of the community list and the user's own
servers (setting ``radiodns_hosts``), and matches a channel to a station by
its stream address, else by name.

The community list (``radiodns-servers.json``) lives in the repository: LinDVB
downloads it from the main branch once a day and keeps the copy it ships with
as a fallback. A workflow checks every server weekly and drops dead ones;
servers LinDVB finds by itself can be sent in by a prepared e-mail to the
project's feedback address (:func:`share_mail`). A script in that mailbox
(tools/radiodns-mail-intake.gs) turns such mails into GitHub issues, which
the workflow checks and adds. Nothing is sent without the user sending the
mail.
No GTK: the app runs :func:`update` in a thread.
"""

import hashlib
import json
import os
import random
import re
import socket
import struct
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from .config import CACHE_DIR

USER_AGENT = "LinDVB RadioDNS"
CACHE = CACHE_DIR / "radiodns.json"
LOGO_DIR = CACHE_DIR / "radiodns-logos"
LOGO_MAX_AGE = 7 * 24 * 3600
SI_MAX_AGE = 24 * 3600                   # the service lists change rarely
HOST_MAX_AGE = 7 * 24 * 3600             # SRV lookups of stream domains
DAYS = 2                                 # today and tomorrow

FEEDBACK_MAIL = "lindvb.feedback@gmail.com"
COMMUNITY_FILE = Path(__file__).with_name("radiodns-servers.json")
COMMUNITY_URL = "https://raw.githubusercontent.com/thommy87/LinDVB/main/lindvb/radiodns-servers.json"
COMMUNITY_MAX_AGE = 24 * 3600
SHARE_TITLE = "RadioDNS server"          # mail script and workflow take subjects starting so

@dataclass
class Service:
    """A station of an SI.xml."""
    host: str                            # "host:port" of the SPI server
    fqdn: str                            # <radiodns fqdn=… serviceIdentifier=…>
    sid: str
    names: list = field(default_factory=list)
    bearers: list = field(default_factory=list)
    logo: str = ""
    # the internet streams among the bearers: {"id", "bitrate" (kbit/s),
    # "mime", "cost"} (the sound quality menu, lindvb.streamquality)
    streams: list = field(default_factory=list)

    @property
    def ident(self):
        """The id LinDVB keeps for the station (channel.spi_id, store key "spi:…")."""
        return f"{self.host}/{self.fqdn}/{self.sid}"


# -- DNS ------------------------------------------------------------------------

def _nameservers(path="/etc/resolv.conf"):
    try:
        with open(path) as f:
            servers = [p[1] for p in (line.split() for line in f)
                       if len(p) > 1 and p[0] == "nameserver"]
    except OSError:
        servers = []
    return servers or ["127.0.0.53"]


def _dns_name(data, pos):
    """(name, position after it) of a (possibly compressed) DNS name."""
    labels, end, jumps = [], None, 0
    while True:
        n = data[pos]
        if n & 0xC0 == 0xC0:
            if end is None:
                end = pos + 2
            pos = ((n & 0x3F) << 8) | data[pos + 1]
            jumps += 1
            if jumps > 20:
                raise ValueError("DNS name loop")
            continue
        pos += 1
        if not n:
            break
        labels.append(data[pos:pos + n].decode("ascii", "replace"))
        pos += n
    return ".".join(labels), end if end is not None else pos


def dns_query(name, qtype=33):
    """Encoded DNS query for *name* (33 = SRV)."""
    qid = random.randrange(0x10000)
    head = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    body = b"".join(bytes([len(p)]) + p.encode("ascii") for p in name.strip(".").split(".") if p)
    return qid, head + body + b"\0" + struct.pack(">HH", qtype, 1)


def parse_srv(data, qid=None):
    """The SRV records of a DNS answer: [(priority, weight, port, target)]."""
    if len(data) < 12:
        return []
    rid, flags, qd, an = struct.unpack(">HHHH", data[:8])
    if (qid is not None and rid != qid) or flags & 0x000F:
        return []
    pos = 12
    for _ in range(qd):
        _, pos = _dns_name(data, pos)
        pos += 4
    out = []
    for _ in range(an):
        _, pos = _dns_name(data, pos)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", data[pos:pos + 10])
        pos += 10
        if rtype == 33:
            prio, weight, port = struct.unpack(">HHH", data[pos:pos + 6])
            target, _ = _dns_name(data, pos + 6)
            out.append((prio, weight, port, target.rstrip(".")))
        pos += rdlen
    return sorted(out, key=lambda r: (r[0], -r[1]))


def srv(name, timeout=3.0):
    """The SRV records of *name* from the system's resolver (empty on errors)."""
    qid, query = dns_query(name)
    for server in _nameservers():
        try:
            family = socket.AF_INET6 if ":" in server else socket.AF_INET
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                s.sendto(query, (server, 53))
                data, _ = s.recvfrom(4096)
            return parse_srv(data, qid)
        except (OSError, ValueError, IndexError, struct.error):
            continue
    return []


def spi_host(domain, lookup=srv):
    """"host:port" of the SPI server of *domain* (or of its older RadioEPG
    server, which serves the same files), or ""."""
    for service in ("_radiospi._tcp.", "_radioepg._tcp."):
        for _prio, _w, port, target in lookup(service + domain):
            if target:
                return f"{target}:{port}"
    return ""


def stream_domains(url):
    """The domains whose SPI server might know the stream at *url*:
    "stream.example.de" and "example.de"."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not host or re.fullmatch(r"[\d.:]+", host):
        return []
    parts = host.split(".")
    tails = [".".join(parts[-n:]) for n in (3, 2) if len(parts) >= n]
    return list(dict.fromkeys([host] + tails)) if len(parts) > 1 else []


# -- the community list ------------------------------------------------------------

_HOST = re.compile(r"(?=.{1,253}(:|$))(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+"
                   r"[a-z][a-z0-9-]{0,62}(?::(\d{1,5}))?")


def valid_host(entry):
    """True for "host:port" or a provider name: a public DNS name, no address,
    no "localhost", a port from 1 to 65535."""
    m = _HOST.fullmatch(entry or "")
    if not m:
        return False
    port = m.group(2)
    return not (port and not 0 < int(port) < 65536)


def parse_list(data):
    """The server entries of a community list (bytes or text of the JSON),
    invalid ones left out; ValueError when it is no list at all."""
    doc = json.loads(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("servers"), list):
        raise ValueError("no server list")
    hosts = [str(e.get("host", "")).strip().lower() for e in doc["servers"] if isinstance(e, dict)]
    return list(dict.fromkeys(h for h in hosts if valid_host(h)))


def bundled_servers(path=None):
    """The community list LinDVB ships with."""
    try:
        return parse_list(Path(path or COMMUNITY_FILE).read_bytes())
    except (OSError, ValueError):
        return []


def community_servers(cache, get=None, now=None, path=None):
    """The community list: downloaded once a day, else the last download,
    else the copy LinDVB ships with."""
    now = now or time.time()
    entry = cache.get("community") or {}
    if now - entry.get("date", 0) > COMMUNITY_MAX_AGE:
        try:
            found = parse_list((get or fetch)(COMMUNITY_URL))
            if found:
                entry = cache["community"] = {"date": now, "servers": found}
        except Exception:  # offline or a broken download: the last good list stays
            pass
    return list(entry.get("servers") or []) or bundled_servers(path)


def share_mail(entries, version=""):
    """(address, subject, text) of the e-mail that sends *entries* to the
    community list: the servers under "### Servers", one per line."""
    entries = list(entries)
    subject = f"{SHARE_TITLE}: {entries[0]}" + (f" (+{len(entries) - 1})" if len(entries) > 1 else "")
    sender = f"LinDVB {version}".strip()
    text = ("### Servers\n\n" + "\n".join(entries) + "\n\n"
            + f"({sender}: RadioDNS servers for the community list)\n")
    return FEEDBACK_MAIL, subject, text


def mailto(address, subject, text):
    """A mailto: address that opens the mail program with this message."""
    q = urllib.parse.urlencode({"subject": subject, "body": text}, quote_via=urllib.parse.quote)
    return f"mailto:{address}?{q}"


# -- service lists and programmes -------------------------------------------------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _children(elem, name):
    return [c for c in elem if _local(c.tag) == name]


def _text(elem, *names):
    """The text of the first child named one of *names* (in that order)."""
    for name in names:
        for c in elem:
            if _local(c.tag) == name and (c.text or "").strip():
                return c.text.strip()
    return ""


def parse_si(data, host):
    """The stations of an SI.xml as :class:`Service`."""
    root = ET.fromstring(data)
    out = []
    for svc in (e for e in root.iter() if _local(e.tag) == "service"):
        rdns = next((c for c in svc if _local(c.tag) == "radiodns"), None)
        if rdns is None or not rdns.get("fqdn") or not rdns.get("serviceIdentifier"):
            continue
        names = [(c.text or "").strip() for c in svc
                 if _local(c.tag) in ("longName", "mediumName", "shortName") and (c.text or "").strip()]
        bearers = [b.get("id", "") for b in svc if _local(b.tag) == "bearer" and b.get("id")]
        streams = [{"id": b.get("id"), "bitrate": _int(b.get("bitrate")),
                    "mime": b.get("mimeValue", ""), "cost": _int(b.get("cost"))}
                   for b in svc if _local(b.tag) == "bearer"
                   and b.get("id", "").lower().startswith(("http://", "https://"))]
        # a <multimedia> without type is a logo too (ANTENNE BAYERN gives none)
        logos = [m for m in svc.iter() if _local(m.tag) == "multimedia" and m.get("url")
                 and (m.get("type") or "logo").startswith("logo")
                 and (m.get("mimeValue") or "image/").startswith("image/")]
        out.append(Service(host, rdns.get("fqdn"), rdns.get("serviceIdentifier"),
                           list(dict.fromkeys(names)), bearers, pick_logo(logos), streams))
    return out


def _int(v):
    try:
        return int(float(v or 0))
    except ValueError:
        return 0


_memo = {"mtime": None, "data": {}}


def _cached():
    """The cache file, read again only when it changed."""
    try:
        mtime = CACHE.stat().st_mtime
    except OSError:
        return {}
    if _memo["mtime"] != mtime:
        _memo["mtime"], _memo["data"] = mtime, load_cache()
    return _memo["data"]


def station_streams(ident, cache=None):
    """The internet streams (Service.streams) of the station *ident*
    (channel.spi_id) in the cache of the service lists; [] when unknown."""
    if not ident:
        return []
    cache = _cached() if cache is None else cache
    host = ident.split("/", 1)[0]
    for svc in cache.get("si", {}).get(host, {}).get("services", []):
        if f"{svc.get('host')}/{svc.get('fqdn')}/{svc.get('sid')}" == ident:
            return list(svc.get("streams") or [])
    return []


def _size(m):
    """(width, height) of a <multimedia> logo; the fixed SPI types have theirs."""
    fixed = {"logo_colour_square": (32, 32), "logo_colour_rectangle": (112, 32)}
    try:
        w, h = int(m.get("width") or 0), int(m.get("height") or 0)
    except ValueError:
        w = h = 0
    return (w, h) if w and h else fixed.get(m.get("type"), (0, 0))


def pick_logo(logos):
    """The logo for the channel list and the radio view: the largest square
    one up to 1400 pixels, else the largest one."""
    sized = [(_size(m), m.get("url", "")) for m in logos]
    square = [(w, url) for (w, h), url in sized if w == h and w <= 1400]
    best = max(square, default=None) or max(((w * h, url) for (w, h), url in sized), default=None)
    return best[1] if best else ""


def logo_file(url, folder=None):
    """Where the logo at *url* is kept (a cache keyed by the address)."""
    ext = os.path.splitext(urllib.parse.urlsplit(url).path)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif"):
        ext = ".png"
    return os.path.join(str(folder or LOGO_DIR), hashlib.sha256(url.encode()).hexdigest()[:24] + ext)


def download_logo(url, get=None, folder=None, now=None):
    """The file of the logo at *url*, downloaded unless a fresh copy is kept; "" on errors."""
    if not url.startswith(("http://", "https://")):
        return ""
    path = logo_file(url, folder)
    now = now or time.time()
    if os.path.exists(path) and now - os.path.getmtime(path) < LOGO_MAX_AGE:
        return path
    try:
        data = (get or fetch)(url)
        if data:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
    except Exception:  # keep an older copy when the server does not answer
        pass
    return path if os.path.exists(path) else ""


def _duration(text):
    """Seconds of an ISO 8601 duration ("PT2H55M")."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?",
                     (text or "").strip())
    if not m:
        return 0
    d, h, mi, s = m.groups()
    return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + int(float(s or 0))


def _timestamp(text):
    try:
        t = datetime.fromisoformat((text or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return 0
    return int(t.timestamp())


def parse_pi(data):
    """The programmes of a PI.xml as :class:`lindvb.epg.Event`."""
    from .epg import Event, clean_text
    root = ET.fromstring(data)
    out = []
    for prog in (e for e in root.iter() if _local(e.tag) == "programme"):
        when = next((t for loc in _children(prog, "location") for t in _children(loc, "time")), None)
        if when is None:
            continue
        start = _timestamp(when.get("actualTime") or when.get("time"))
        duration = _duration(when.get("actualDuration") or when.get("duration"))
        title = clean_text(_text(prog, "longName", "mediumName", "shortName"), True)
        if not start or duration <= 0 or not title:
            continue
        desc = ""
        for kind in ("longDescription", "shortDescription"):
            for md in _children(prog, "mediaDescription"):
                desc = desc or _text(md, kind)
        genres = [(g.text or "").strip() for g in _children(prog, "genre") if (g.text or "").strip()]
        out.append(Event(start, duration, title, description=clean_text(desc),
                         genre=clean_text(genres[0], True) if genres else "",
                         programme_id=prog.get("id", "")))
    return out


def pi_url(service, day):
    """The address of the programme of *service* on *day* (a date)."""
    host, _, port = service.host.partition(":")
    scheme = "http" if port == "80" else "https"
    netloc = host if port in ("", "80", "443") else service.host
    path = "/".join(urllib.parse.quote(p, safe="") for p in (service.fqdn, service.sid))
    return f"{scheme}://{netloc}/radiodns/spi/3.1/id/{path}/{day:%Y%m%d}_PI.xml"


def si_url(host):
    name, _, port = host.partition(":")
    scheme = "http" if port == "80" else "https"
    netloc = name if port in ("", "80", "443") else host
    return f"{scheme}://{netloc}/radiodns/spi/3.1/SI.xml"


# -- matching channels to stations --------------------------------------------------

def norm_url(url):
    """A stream address without scheme, query and trailing slash, lowercase host."""
    if ":" in url.split("/", 1)[0] and not url.startswith(("http:", "https:")):
        return ""                        # "dab:…", "fm:…"
    p = urllib.parse.urlsplit(url.strip())
    host = (p.hostname or "").lower()
    if p.port and p.port not in (80, 443):
        host += f":{p.port}"
    return host + p.path.rstrip("/") if host else ""


def norm_name(name):
    return re.sub(r"[\W_]+", "", (name or "").casefold())


def _station(s):
    """The same station on two servers has the same RadioDNS id."""
    return (s.fqdn, s.sid) if s.fqdn and s.sid else s.ident


def match(channels, services):
    """{channel.key: service} for the radio *channels* that one of the
    *services* is: the same stream address first, else the same name. A name
    two different stations carry matches neither (only clear matches)."""
    by_url, by_name, twice = {}, {}, set()
    for s in services:
        for b in s.bearers:
            u = norm_url(b)
            if u:
                by_url.setdefault(u, s)
        for n in s.names:
            key = norm_name(n)
            if len(key) < 3:
                continue
            other = by_name.setdefault(key, s)
            if _station(other) != _station(s):
                twice.add(key)
    for key in twice:
        del by_name[key]
    out = {}
    for c in channels:
        if not getattr(c, "radio", False):
            continue
        s = by_url.get(norm_url(c.url)) if getattr(c, "is_iptv", False) and c.url else None
        s = s or by_name.get(norm_name(c.name))
        if s is not None:
            out[c.key] = s
    return out


# -- the cache and the update ------------------------------------------------------

def load_cache(path=None):
    try:
        data = json.loads((path or CACHE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(data, path=None):
    path = path or CACHE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def hosts_for(channels, cache, servers=(), lookup=srv, now=None):
    """The SPI servers to ask: *servers* (the community list and setting
    ``radiodns_hosts``) and those the stream domains of the radio channels
    name in DNS."""
    return list(_hosts(channels, cache, servers, lookup, now))


def _hosts(channels, cache, servers=(), lookup=srv, now=None):
    """{"host:port": the entry or stream domain that named it}, in order."""
    now = now or time.time()
    found = cache.setdefault("domains", {})

    def lookup_domain(d):
        entry = found.get(d)
        if not entry or now - entry.get("date", 0) > HOST_MAX_AGE:
            entry = found[d] = {"host": spi_host(d, lookup), "date": now}
        return entry["host"]

    # "host:port" is an SPI server; a name without a port is a RadioDNS
    # authority (as the lists of radiodns.uk or recnet.com name them), whose
    # server DNS names, else the name itself over http
    hosts = {}
    for h in servers:
        if h:
            hosts.setdefault(h if ":" in h else (lookup_domain(h) or h + ":80"), h)
    for c in channels:
        if not (getattr(c, "radio", False) and getattr(c, "is_iptv", False) and c.url):
            continue
        for d in stream_domains(c.url):
            host = lookup_domain(d)
            if host:
                hosts.setdefault(host, d)
    return hosts


def services(hosts, cache, get=fetch, now=None, workers=8):
    """The stations of all *hosts*, from the cache while it is fresh."""
    from concurrent.futures import ThreadPoolExecutor
    now = now or time.time()
    lists = cache.setdefault("si", {})
    stale = [h for h in hosts if now - lists.get(h, {}).get("date", 0) > SI_MAX_AGE]

    def load(host):
        try:
            return host, [vars(s) for s in parse_si(get(si_url(host)), host)], ""
        except Exception as e:  # network and XML errors: keep the old list a while
            return host, None, f"{host}: {e}"

    errors = []
    with ThreadPoolExecutor(workers) as pool:
        for host, found, error in pool.map(load, stale):
            if found is not None:
                lists[host] = {"date": now, "services": found}
            else:
                errors.append(error)
    out = []
    for host in hosts:
        out += [Service(**s) for s in lists.get(host, {}).get("services", [])]
    return out, errors


def programmes(service, get=fetch, now=None, days=DAYS):
    """The programmes of *service* from today on, for *days* days."""
    today = datetime.fromtimestamp(now or time.time()).date()
    events = []
    for i in range(days):
        try:
            events += parse_pi(get(pi_url(service, today + timedelta(days=i))))
        except Exception:  # no guide for that day: skip it
            continue
    return events


def update(channels, cache, servers=(), get=fetch, lookup=srv, now=None, workers=4,
           logo_dir=None, community=(), known=None):
    """Match the radio *channels* and load their guides and logos.

    *servers* are the user's own, *community* the community list to ask as
    well; *known* (the community list when not given) are the entries not
    to offer for sharing.

    Returns ({channel.key: service}, {service.ident: [Event]},
    {service.ident: logo file}, errors, new): new are the entries and stream
    domains whose server answered with stations but which are not on the
    community list (to offer for sharing)."""
    from concurrent.futures import ThreadPoolExecutor
    named = _hosts(channels, cache, list(community) + list(servers), lookup, now)
    hosts = list(named)
    found, errors = services(hosts, cache, get, now)
    new = shareable(named, cache, community if known is None else known, lookup, now)
    matched = match(channels, found)
    wanted = list({s.ident: s for s in matched.values()}.values())
    with ThreadPoolExecutor(workers) as pool:
        guides = dict(zip((s.ident for s in wanted),
                          pool.map(lambda s: programmes(s, get, now), wanted)))
        logos = dict(zip((s.ident for s in wanted),
                         pool.map(lambda s: download_logo(s.logo, get, logo_dir, now), wanted)))
    return matched, guides, {k: v for k, v in logos.items() if v}, errors, new


def shareable(named, cache, known, lookup=srv, now=None):
    """The entries of *named* ({host: entry}, see :func:`_hosts`) whose server
    gave stations at its last load but that are neither on the list *known*
    nor the server of an entry on it."""
    known = {k.lower() for k in known}
    listed = set(_hosts([], cache, sorted(known), lookup, now)) | known
    lists = cache.get("si", {})
    return list(dict.fromkeys(
        entry for host, entry in named.items()
        if lists.get(host, {}).get("services") and host not in listed
        and entry.lower() not in listed and valid_host(entry.lower())))
