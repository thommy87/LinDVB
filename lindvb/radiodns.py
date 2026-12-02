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

A server is found by the DNS SRV record ``_radiospi._tcp.<domain>``. For an
internet radio there is no DAB or FM id to look up, so LinDVB asks the
servers it knows (:data:`KNOWN_HOSTS`) and the domain of the channel's stream,
and matches a channel to a station by its stream address, else by name.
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

from .config import CACHE_DIR

USER_AGENT = "LinDVB RadioDNS"
CACHE = CACHE_DIR / "radiodns.json"
LOGO_DIR = CACHE_DIR / "radiodns-logos"
LOGO_MAX_AGE = 7 * 24 * 3600
SI_MAX_AGE = 24 * 3600                   # the service lists change rarely
HOST_MAX_AGE = 7 * 24 * 3600             # SRV lookups of stream domains
DAYS = 2                                 # today and tomorrow

# SPI servers asked for every radio channel: the RadioDNS servers of the ARD
# stations (checked 01.12.2026), of German private stations and of the UK
# stations listed on
# https://www.radiodns.uk/authorities (02.12.2026, the SRV records of their
# authorities; the BBC is left out, its programmes need an agreement).
KNOWN_HOSTS = tuple(f"de{a}.radiodns.ard.de:443" for a in
                    ("br", "hr", "mdr", "ndr", "rb", "rbb", "sr", "swr", "wdr")) + (
    "epg.aiir.net:80",                       # Aiir
    "listenapi.planetradio.co.uk:80",        # Bauer Radio
    "epg.betastream.net:80",                 # BetaStream
    "spi.bristoldigitalradio.org:443",
    "deanradio.co.uk:80",
    "epg.atmosphere.radio:80",               # Four Frequency
    "epg.musicradio.com:80",                 # Global
    "spi.muxnet.uk:443",
    "wireless.radiodns.metadata.radio:80",   # News Broadcasting
    "outreachradio.uk:80",
    "www.pbhr.org.uk:443",
    "rdns.weloveradio.co.uk:443",
    "rdns.radiobroadcast.co.uk:443",         # YorkMix
    "bfbsuknetwork.bfbs.radiodns.radiomanager.io:80",
    "epg.cambridge.radio:80",
    "rdns.digris.net:80",
    "hospitalradioplymouth.org.uk:443",
    "mail.hellasradio.uk:443",
    "rdns.pointblankradio.com:80",
    "pumpradio.net:443",
    "radioplayer.marlowfm.co.uk:80",
    "selectradioapp.com:443",
    "media.funkycorner.it:443",
) + (
    # German private stations, found by their FM ids (02.12.2026); some only
    # list their stations, streams and logos, without programmes
    "www.antenne.de:80",                     # ANTENNE BAYERN and its web radios
    "www.rockantenne.de:80",
    "www.ffh.de:80",                         # HIT RADIO FFH
    "www.planetradio.de:80",
    "epg.die-neue-welle.de:80",
    "c276.radioplayer.org:443",              # Radioplayer Deutschland
)


@dataclass
class Service:
    """A station of an SI.xml."""
    host: str                            # "host:port" of the SPI server
    fqdn: str                            # <radiodns fqdn=… serviceIdentifier=…>
    sid: str
    names: list = field(default_factory=list)
    bearers: list = field(default_factory=list)
    logo: str = ""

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
        # a <multimedia> without type is a logo too (ANTENNE BAYERN gives none)
        logos = [m for m in svc.iter() if _local(m.tag) == "multimedia" and m.get("url")
                 and (m.get("type") or "logo").startswith("logo")
                 and (m.get("mimeValue") or "image/").startswith("image/")]
        out.append(Service(host, rdns.get("fqdn"), rdns.get("serviceIdentifier"),
                           list(dict.fromkeys(names)), bearers, pick_logo(logos)))
    return out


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


def match(channels, services):
    """{channel.key: service} for the radio *channels* that one of the
    *services* is: the same stream address first, else the same name."""
    by_url, by_name = {}, {}
    for s in services:
        for b in s.bearers:
            u = norm_url(b)
            if u:
                by_url.setdefault(u, s)
        for n in s.names:
            if len(norm_name(n)) >= 3:
                by_name.setdefault(norm_name(n), s)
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


def hosts_for(channels, cache, extra=(), lookup=srv, now=None):
    """The SPI servers to ask: the known ones, *extra* (setting
    ``radiodns_hosts``) and those of the stream domains of the radio channels."""
    now = now or time.time()
    found = cache.setdefault("domains", {})
    hosts = list(KNOWN_HOSTS) + [h if ":" in h else h + ":443" for h in extra if h]
    for c in channels:
        if not (getattr(c, "radio", False) and getattr(c, "is_iptv", False) and c.url):
            continue
        for d in stream_domains(c.url):
            entry = found.get(d)
            if not entry or now - entry.get("date", 0) > HOST_MAX_AGE:
                entry = found[d] = {"host": spi_host(d, lookup), "date": now}
            if entry["host"]:
                hosts.append(entry["host"])
    return list(dict.fromkeys(hosts))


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


def update(channels, cache, extra=(), get=fetch, lookup=srv, now=None, workers=4,
           logo_dir=None):
    """Match the radio *channels* and load their guides and logos.

    Returns ({channel.key: service}, {service.ident: [Event]},
    {service.ident: logo file}, errors)."""
    from concurrent.futures import ThreadPoolExecutor
    hosts = hosts_for(channels, cache, extra, lookup, now)
    found, errors = services(hosts, cache, get, now)
    matched = match(channels, found)
    wanted = list({s.ident: s for s in matched.values()}.values())
    with ThreadPoolExecutor(workers) as pool:
        guides = dict(zip((s.ident for s in wanted),
                          pool.map(lambda s: programmes(s, get, now), wanted)))
        logos = dict(zip((s.ident for s in wanted),
                         pool.map(lambda s: download_logo(s.logo, get, logo_dir, now), wanted)))
    return matched, guides, {k: v for k, v in logos.items() if v}, errors
