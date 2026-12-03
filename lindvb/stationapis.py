# SPDX-License-Identifier: GPL-2.0-or-later
"""Programme APIs of broadcasters without RadioDNS.

Some large broadcasters run no RadioDNS server, but their own radio apps
load the programme, the song on air and the station logos from public JSON
addresses that need no key:

  * ORF (audioapi.orf.at): programme some days ahead, songs with covers
  * SRG SSR (il.srgssr.ch, SRF/RTS/RSI/RTR): programme, songs, logos
  * BBC (rms.api.bbc.co.uk): programme, songs with covers, logos
  * RAI (raiplaysound.it): programme, logos
  * Český rozhlas (api.rozhlas.cz, its open data API): programme, songs with
    covers, logos
  * NPO Radio (nporadio2.nl): the programme on air and next, songs with covers
  * ANTENNE BAYERN (antenne.de): only the song on air with its cover; its
    RadioDNS server names the stations but has no programme

Addresses, fixed station lists and the words left out when names are
compared are data (``stationapis.json``); reading each broadcaster's answer
is code. This runs with the RadioDNS guide (same switch, same EPG source)
for the radio channels RadioDNS did not match. A station is a
:class:`lindvb.radiodns.Service` of the host "stationapi" (``fqdn`` is the
provider, ``sid`` its station), so the app links, stores and shows it like a
RadioDNS station. Each provider can be switched off (setting
``radio_apis_off``). No GTK.
"""

import json
import re
import time
import unicodedata
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

from .radiodns import Service, download_logo, fetch

DATA = Path(__file__).with_name("stationapis.json")
HOST = "stationapi"
DAYS = 3                                 # today and the next two days
LIST_MAX_AGE = 7 * 24 * 3600             # station lists read from the broadcasters
_SUFFIX = re.compile(r"(?:dolby|visual|hd|digital)$")


def load(path=None):
    try:
        data = json.loads(Path(path or DATA).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def providers(data=None, off=()):
    """The providers of the data file, without those in *off*."""
    data = load() if data is None else data
    return [p for p in data.get("providers", [])
            if isinstance(p, dict) and p.get("id") and p["id"] not in set(off)]


def provider(pid, data=None):
    return next((p for p in providers(data) if p["id"] == pid), None)


def norm_name(name, strip=()):
    """A name to compare: lowercase, umlauts spelled out, no accents, spaces
    or signs, without the words *strip* at its start and a trailing "HD"
    or "Visual" ("ORF Hitradio Ö3" -> "oe3" with strip orf, hitradio, radio)."""
    text = (name or "").casefold().replace("ö", "oe").replace("ä", "ae").replace("ü", "ue")
    text = unicodedata.normalize("NFKD", text)
    text = re.sub(r"[\W_]+", "", "".join(c for c in text if not unicodedata.combining(c)))
    for word in strip:
        if text.startswith(word) and len(text) > len(word):
            text = text[len(word):]
    return _SUFFIX.sub("", text) or text


def _service(pid, sid, names, logo=""):
    return Service(HOST, pid, sid, [n for n in names if n], [], logo)


def station_of(ident):
    """(provider id, station id) of a channel's spi_id, or ("", "")."""
    if not (ident or "").startswith(HOST + "/"):
        return "", ""
    _host, pid, sid = (ident.split("/", 2) + ["", ""])[:3]
    return pid, sid


# -- station lists ------------------------------------------------------------------

def _list_srg(p, get):
    out = []
    for unit in p.get("units", []):
        doc = json.loads(get(p["list"].format(unit=unit)))
        for c in doc.get("channelList", []):
            if c.get("id") and c.get("title"):
                out.append(_service(p["id"], f"{unit}:{c['id']}", [c["title"]], c.get("imageUrl", "")))
    return out


def _list_bbc(p, get):
    doc = json.loads(get(p["list"]))
    out, seen = [], set()
    for module in doc.get("data", []):
        for item in module.get("data", []) if isinstance(module, dict) else []:
            net = item.get("network") or {} if isinstance(item, dict) else {}
            sid = item.get("id") if isinstance(item, dict) else None
            if not sid or sid in seen or not net.get("short_title"):
                continue
            seen.add(sid)
            short = net["short_title"]
            names = [net.get("long_title") or "", "BBC " + short]
            out.append(_service(p["id"], sid, names, p.get("logo", "").format(sid=sid)))
    return out


def _list_rai(p, get):
    doc = json.loads(get(p["list"]))
    out = []
    for c in doc.get("contents", []):
        ch = c.get("channel") or {} if isinstance(c, dict) else {}
        sid = ch.get("palinsesto_url")
        if sid and c.get("title"):
            logo = ch.get("logo") or ""
            out.append(_service(p["id"], sid, [c["title"], ch.get("name", "")],
                                urllib.parse.urljoin(p.get("site", ""), logo) if logo else ""))
    return out


def _list_cro(p, get):
    doc = json.loads(get(p["list"]))
    return [_service(p["id"], s["id"], [s.get("name", ""), "ČRo " + s.get("name", "")],
                     s.get("asset", ""))
            for s in doc.get("data", []) if isinstance(s, dict) and s.get("id") and s.get("name")]


def _list_antenne(p, get):
    out = []
    aliases = p.get("aliases") or {}
    for c in json.loads(get(p["list"])).get("data", []):
        mount = ((c.get("stream") or {}).get("mountpoint") or "") if isinstance(c, dict) else ""
        if not mount or not c.get("title"):
            continue
        logos = [lg.get("url", "") for lg in c.get("logo") or [] if isinstance(lg, dict)]
        logo = next((u for u in logos if u.endswith((".jpg", ".png"))), "")
        out.append(_service(p["id"], mount, [c["title"], *aliases.get(mount, [])], logo))
    return out


_LISTS = {"srg": _list_srg, "bbc": _list_bbc, "rai": _list_rai, "cro": _list_cro,
          "antenne": _list_antenne}


def stations(p, cache=None, get=fetch, now=None):
    """The stations of provider *p*: the fixed list of the data file, else the
    broadcaster's own list, read once a week (cache["stationapis"])."""
    if "stations" in p:
        return [_service(p["id"], s["sid"], list(s.get("names") or []))
                for s in p["stations"] if isinstance(s, dict) and s.get("sid")]
    reader = _LISTS.get(p["id"])
    if reader is None:
        return []
    now = now or time.time()
    lists = (cache if cache is not None else {}).setdefault("stationapis", {})
    entry = lists.get(p["id"]) or {}
    if now - entry.get("date", 0) > LIST_MAX_AGE:
        try:
            found = reader(p, get)
            if found:
                entry = lists[p["id"]] = {"date": now, "stations": [vars(s) for s in found]}
        except Exception:  # offline or a changed answer: the last list stays
            pass
    return [Service(**s) for s in entry.get("stations", [])]


# -- matching -------------------------------------------------------------------------

def match(channels, found):
    """{channel.key: Service} for the radio *channels* that are stations of
    *found* ([(provider, [Service])], in order): by the station in the
    address of the channel's stream, else by name when exactly one station
    of all broadcasters carries it."""
    out = {}
    for c in channels:
        if not getattr(c, "radio", False) or c.key in out:
            continue
        url = (getattr(c, "url", "") or "").lower() if getattr(c, "is_iptv", False) else ""
        s = next((s for p, services in found if url
                  for s in [_by_stream(p, services, url)] if s is not None), None)
        if s is None:
            # by name only when exactly one station of all broadcasters fits
            hits = {}
            for p, services in found:
                strip = p.get("names_strip") or []
                name = norm_name(c.name, strip)
                for svc in services:
                    if name and any(norm_name(n, strip) == name for n in svc.names):
                        hits[svc.ident] = svc
            s = next(iter(hits.values())) if len(hits) == 1 else None
        if s is not None:
            out[c.key] = s
    return out


def _by_stream(p, services, url):
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    hosts = p.get("stream_hosts")
    if hosts and not any(host == h or host.endswith("." + h) for h in hosts):
        return None
    text = parts.path + "?" + parts.query
    for s in sorted(services, key=lambda s: -len(s.sid)):    # "oldie-antenne" before "antenne"
        sid = s.sid.lower()
        # ORF: "oe3" in orf-live.ors-shoutcast.at/oe3-q2a; BBC: its ids are in
        # every stream address (…/bbc_radio_two/…)
        if (hosts or "_" in sid) and re.search(rf"(?<![a-z0-9_-]){re.escape(sid)}(?![a-z0-9_])", text):
            return s
    return None


# -- programmes -------------------------------------------------------------------------

def _ts(text, tz=None):
    """Unix time of an ISO time; *tz* (a zone name) when it has no offset."""
    text = (text or "").strip().replace("Z", "+00:00")
    if not text:
        return 0
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        try:
            t = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return 0
    if t.tzinfo is None and tz:
        from zoneinfo import ZoneInfo
        t = t.replace(tzinfo=ZoneInfo(tz))
    return int(t.timestamp())


def _event(start, end, title, subtitle="", description="", image="", pid=""):
    from .epg import Event, clean_text
    title = clean_text(title or "", True).strip()
    if not title or not start or not end or end <= start:
        return None
    subtitle = clean_text(subtitle or "", True).strip()
    return Event(int(start), int(end - start), title,
                 subtitle=subtitle if subtitle != title else "",
                 description=clean_text(description or "").strip(), image=image or "",
                 programme_id=str(pid or ""))


def _guide_orf(p, data):
    out = []
    for b in json.loads(data):
        start = b.get("start") or b.get("scheduledStart")
        end = b.get("end") or b.get("scheduledEnd")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            out.append(_event(start // 1000, end // 1000, b.get("title"), b.get("programTitle"),
                              b.get("subtitle") or b.get("description"), pid=b.get("id")))
    return out


def _guide_srg(p, data):
    out = []
    for g in json.loads(data).get("programGuide", []):
        for b in g.get("programList", []):
            show = b.get("show") or {}
            image = "" if b.get("imageIsFallbackUrl") else b.get("imageUrl", "")
            out.append(_event(_ts(b.get("startTime")), _ts(b.get("endTime")), b.get("title"),
                              show.get("title"),
                              b.get("lead") or b.get("description") or show.get("lead"), image))
    return out


def _guide_bbc(p, data):
    out = []
    for b in json.loads(data).get("data", []):
        titles, syn = b.get("titles") or {}, b.get("synopses") or {}
        image = (b.get("image_url") or "").replace("{recipe}", p.get("image_size", "400x400"))
        out.append(_event(_ts(b.get("start")), _ts(b.get("end")), titles.get("primary"),
                          titles.get("secondary"), syn.get("medium") or syn.get("short"), image,
                          b.get("id")))
    return out


def _guide_rai(p, data):
    out = []
    for b in json.loads(data).get("events", []):
        try:
            day = datetime.strptime(f"{b['date']} {b['hour']}", "%d/%m/%Y %H:%M")
            h, m, s = (int(x) for x in b["duration"].split(":"))
        except (KeyError, ValueError, AttributeError):
            continue
        start = _ts(day.isoformat(), p.get("timezone"))
        image = b.get("image") or ""
        out.append(_event(start, start + h * 3600 + m * 60 + s, b.get("title"), "",
                          b.get("description"),
                          urllib.parse.urljoin(p.get("site", ""), image) if image else "",
                          b.get("id")))
    return out


def _guide_npo(p, data):
    d = json.loads(data).get("data") or {}
    out = []
    for key in ("radioBroadcasts", "upcomingBroadcasts"):
        for b in (d.get(key) or {}).get("data", []):
            hosts = ", ".join(x.get("name", "") for x in b.get("radioPresenters") or [])
            out.append(_event(_ts(b.get("from"), p.get("timezone")),
                              _ts(b.get("until"), p.get("timezone")), b.get("name"), "", hosts))
    return out


def _guide_cro(p, data):
    out = []
    for b in json.loads(data).get("data", []):
        edition = b.get("edition") or {}
        out.append(_event(_ts(b.get("since")), _ts(b.get("till")), b.get("title"), "",
                          b.get("description"), edition.get("asset") or "", b.get("id")))
    return out


_GUIDES = {"orf": _guide_orf, "srg": _guide_srg, "bbc": _guide_bbc, "rai": _guide_rai,
           "cro": _guide_cro, "npo": _guide_npo}


def _addr(template, sid, **kw):
    unit, _, cid = sid.partition(":")
    return template.format(sid=urllib.parse.quote(sid, safe=""), unit=unit,
                           id=urllib.parse.quote(cid, safe=""), **kw)


def programmes(p, service, get=fetch, now=None, days=DAYS):
    """([Event], error) of *service* from today on, for *days* days."""
    parse = _GUIDES.get(p["id"])
    if parse is None:
        return [], ""
    today = datetime.fromtimestamp(now or time.time()).date()
    if "guide" in p:
        urls = [_addr(p["guide"], service.sid, day=today + timedelta(days=i)) for i in range(days)]
    else:                                # NPO: what is on now and next
        urls = [_addr(p["live"], service.sid)]
    events, error = [], ""
    for url in urls:
        try:
            events += [e for e in parse(p, get(url)) if e is not None]
        except Exception as e:  # network or JSON errors: skip that day
            error = error or f"{p['id']}/{service.sid}: {e}"
    seen, out = set(), []
    for ev in sorted(events, key=lambda e: e.start):
        if ev.start not in seen:         # a broadcast past midnight is in both days
            seen.add(ev.start)
            out.append(ev)
    return out, error


def update(channels, cache=None, off=(), get=fetch, now=None, workers=4, logo_dir=None,
           data=None):
    """Match the radio *channels* to the stations of the providers (without
    those in *off*) and load their programmes and logos.

    Returns ({channel.key: service}, {service.ident: [Event]},
    {service.ident: logo file}, errors)."""
    from concurrent.futures import ThreadPoolExecutor
    found = [(p, stations(p, cache, get, now)) for p in providers(data, off)]
    matched = match(channels, [f for f in found if f[1]])
    by_pid = {p["id"]: p for p, _ in found}
    wanted = list({s.ident: s for s in matched.values()}.values())
    guides, logos, errors = {}, {}, []
    with ThreadPoolExecutor(workers) as pool:
        results = pool.map(lambda s: programmes(by_pid[s.fqdn], s, get, now), wanted)
        files = pool.map(lambda s: download_logo(s.logo, get, logo_dir, now) if s.logo else "",
                         wanted)
        for s, (events, error), logo in zip(wanted, results, files):
            guides[s.ident] = events
            if logo:
                logos[s.ident] = logo
            if error and not events:
                errors.append(error)
    return matched, guides, logos, errors


# -- the song on air ----------------------------------------------------------------

def _cover_orf(images):
    best = (0, "")
    for img in images or []:
        if not isinstance(img, dict) or img.get("category") not in (None, "imgcov"):
            continue
        for v in img.get("versions") or []:
            w = (v.get("width") or 0) if isinstance(v, dict) else 0
            if w and v.get("path") and w <= 600 and w > best[0]:
                best = (w, v["path"])
    return best[1]


def _live_orf(p, data, now):
    from .epg import clean_text
    t = now * 1000
    for b in json.loads(data):
        for it in (b.get("items") or []) if isinstance(b, dict) else []:
            if not isinstance(it, dict) or it.get("type") != "M" or not it.get("title"):
                continue
            start, end = it.get("start"), it.get("end")
            if isinstance(start, (int, float)) and isinstance(end, (int, float)) and start <= t < end:
                return {"artist": clean_text(it.get("interpreter") or "", True).strip(),
                        "title": clean_text(it["title"], True).strip(),
                        "cover": _cover_orf(it.get("images")), "end": end / 1000}
    return {}


def _live_srg(p, data, now):
    for s in json.loads(data).get("songList", []):
        if s.get("isPlayingNow") and s.get("title"):
            start = _ts(s.get("date"))
            end = start + (s.get("duration") or 0) / 1000 if start else 0
            return {"artist": (s.get("artist") or {}).get("name", ""), "title": s["title"],
                    "cover": "", "end": end}
    return {}


def _live_bbc(p, data, now):
    for s in json.loads(data).get("data", []):
        off = s.get("offset") or {}
        if s.get("segment_type") == "music" and off.get("now_playing"):
            titles = s.get("titles") or {}
            cover = (s.get("image_url") or "").replace("{recipe}", p.get("image_size", "400x400"))
            return {"artist": titles.get("primary") or "", "title": titles.get("secondary") or "",
                    "cover": cover, "end": 0}
    return {}


def _live_npo(p, data, now):
    d = json.loads(data).get("data") or {}
    for s in (d.get("radioTrackPlays") or {}).get("data", [])[:1]:
        start = _ts(s.get("from"), p.get("timezone"))
        end = _ts(s.get("until"), p.get("timezone"))
        if start <= now < end and s.get("song"):
            return {"artist": s.get("artist") or "", "title": s["song"],
                    "cover": (s.get("radioTracks") or {}).get("coverUrl") or "", "end": end}
    return {}


def _live_cro(p, data, now):
    d = json.loads(data).get("data") or {}
    if d.get("status") != "onair" or not d.get("track"):
        return {}
    files = [f for f in d.get("files") or [] if isinstance(f, dict) and f.get("asset")]
    cover = files[0]["asset"] if files else ""
    return {"artist": (d.get("interpret") or "").title() if (d.get("interpret") or "").isupper()
            else d.get("interpret") or "",
            "title": d["track"], "cover": cover.replace("http://", "https://", 1), "end": 0}


def _live_antenne(p, data, now):
    d = json.loads(data).get("data") or {}
    if not isinstance(d, dict) or d.get("class") != "Music" or not d.get("title"):
        return {}                        # news, promotion, jingles
    cover, c = "", d.get("cover") or {}
    if c.get("baseurl") and c.get("filename"):
        sizes = c.get("sizes") or []
        size = p.get("cover_size") if p.get("cover_size") in sizes else (sizes or [""])[-1]
        if size:
            cover = f"{c['baseurl']}{size}/{c['filename']}.jpg"
    return {"artist": d.get("artist") or "", "title": d["title"], "cover": cover, "end": 0}


_LIVE = {"orf": _live_orf, "srg": _live_srg, "bbc": _live_bbc, "cro": _live_cro,
         "npo": _live_npo, "antenne": _live_antenne}


def _offline(url):
    raise OSError("no network here")


def song_station(channel, cache=None, data=None):
    """The station whose song on air the API of a broadcaster names for
    *channel*, as an ident ("stationapi/…"), or "". Also for channels that
    RadioDNS matched (ANTENNE BAYERN: RadioDNS without songs). Uses the
    station lists of *cache* only, never the network."""
    ident = getattr(channel, "spi_id", "") or ""
    if ident.startswith(HOST + "/"):
        return ident
    found = [(p, stations(p, cache, _offline)) for p in providers(data)
             if p.get("live") and p["id"] in _LIVE]
    s = match([channel], [f for f in found if f[1]]).get(channel.key)
    return s.ident if s is not None else ""


def now_playing(ident, get=fetch, now=None, data=None):
    """{"artist", "title", "cover", "end"} of the song on air on the station
    of a channel's spi_id; {} for talk, unknown stations and errors."""
    pid, sid = station_of(ident)
    p = provider(pid, data) if pid else None
    parse = _LIVE.get(pid)
    if p is None or parse is None or not p.get("live"):
        return {}
    try:
        song = parse(p, get(_addr(p["live"], sid)), now or time.time())
    except Exception:  # network or JSON errors: no song then
        return {}
    return song if song.get("title") else {}
