# SPDX-License-Identifier: GPL-2.0-or-later
"""Programme guide of the ORF radio stations from ORF's audio API.

The ORF has no RadioDNS server, but its radio apps load the programme from
``https://audioapi.orf.at/<station>/api/json/4.0/broadcasts/<YYYYMMDD>``:
every broadcast of a day with title, description and its real start and
end, already some days ahead. The stations and the names they are matched
by are data (``orfaudio.json``), not code.

This runs with the RadioDNS guide (lindvb.radiodns, same switch, same EPG
source "spi") for the radio channels RadioDNS did not match: a station is
a :class:`lindvb.radiodns.Service` of the host "audioapi.orf.at", so the app
links and stores it like a RadioDNS station. No GTK.
"""

import json
import re
import unicodedata
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

from .radiodns import Service, fetch

DATA = Path(__file__).with_name("orfaudio.json")
HOST = "audioapi.orf.at"
DAYS = 3                                 # today and the next two days
_PREFIX = re.compile(r"^(?:orf)?(?:hitradio|radio)?")
_SUFFIX = re.compile(r"(?:dolby|visual|hd|digital)$")


def load(path=None):
    try:
        data = json.loads(Path(path or DATA).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def norm_name(name):
    """"ORF Hitradio Ö3" and "ORF HITRADIO OE3 VISUAL" -> "oe3"."""
    text = (name or "").casefold().replace("ö", "oe").replace("ä", "ae").replace("ü", "ue")
    text = unicodedata.normalize("NFKD", text)
    text = re.sub(r"[\W_]+", "", "".join(c for c in text if not unicodedata.combining(c)))
    return _SUFFIX.sub("", _PREFIX.sub("", text))


def stations(data=None):
    """[Service] of the stations in the data file."""
    data = load() if data is None else data
    return [Service(HOST, "orf", s["code"], list(s.get("names") or []))
            for s in data.get("stations", []) if isinstance(s, dict) and s.get("code")]


def match(channels, data=None):
    """{channel.key: Service} for the radio *channels* that are ORF stations:
    by the station in the address of an ORF stream, else by name."""
    data = load() if data is None else data
    found = stations(data)
    by_code = {s.sid: s for s in found}
    by_name = {norm_name(n): s for s in found for n in s.names if norm_name(n)}
    hosts = tuple(data.get("stream_hosts") or ())
    out = {}
    for c in channels:
        if not getattr(c, "radio", False):
            continue
        s = None
        url = getattr(c, "url", "") if getattr(c, "is_iptv", False) else ""
        host = (urllib.parse.urlsplit(url).hostname or "").lower() if url else ""
        if host and any(host == h or host.endswith("." + h) for h in hosts):
            p = urllib.parse.urlsplit(url)
            for token in re.split(r"[^a-z0-9]+", (p.path + " " + p.query).lower()):
                if token in by_code:
                    s = by_code[token]
                    break
        s = s or by_name.get(norm_name(c.name))
        if s is not None:
            out[c.key] = s
    return out


def parse(data):
    """The broadcasts of one day (the API's JSON) as :class:`lindvb.epg.Event`."""
    from .epg import Event, clean_text
    items = json.loads(data)
    out = []
    for b in items if isinstance(items, list) else []:
        if not isinstance(b, dict):
            continue
        start = b.get("start") or b.get("scheduledStart")
        end = b.get("end") or b.get("scheduledEnd")
        title = clean_text(b.get("title") or "", True).strip()
        if not (isinstance(start, (int, float)) and isinstance(end, (int, float))) or not title:
            continue
        start, end = int(start // 1000), int(end // 1000)
        if end <= start:
            continue
        series = clean_text(b.get("programTitle") or "", True).strip()
        desc = clean_text(b.get("subtitle") or b.get("description") or "").strip()
        out.append(Event(start, end - start, title,
                         subtitle=series if series and series != title else "",
                         description=desc, programme_id=str(b.get("id") or "")))
    return out


def programmes(service, data=None, get=fetch, now=None, days=DAYS):
    """The broadcasts of *service* from today on, for *days* days."""
    import time
    data = load() if data is None else data
    api = data.get("api") or ""
    today = datetime.fromtimestamp(now or time.time()).date()
    events, error = [], ""
    for i in range(days):
        day = today + timedelta(days=i)
        url = api.format(code=urllib.parse.quote(service.sid, safe=""), day=f"{day:%Y%m%d}")
        try:
            events += parse(get(url))
        except Exception as e:  # network or JSON errors: skip that day
            error = error or f"{HOST}/{service.sid}: {e}"
    seen, out = set(), []
    for ev in sorted(events, key=lambda e: e.start):
        if ev.start not in seen:         # a broadcast past midnight is in both days
            seen.add(ev.start)
            out.append(ev)
    return out, error


def update(channels, get=fetch, now=None, workers=4, data=None):
    """Match the radio *channels* and load their programmes.

    Returns ({channel.key: service}, {service.ident: [Event]}, errors)."""
    from concurrent.futures import ThreadPoolExecutor
    data = load() if data is None else data
    matched = match(channels, data)
    wanted = list({s.ident: s for s in matched.values()}.values())
    guides, errors = {}, []
    with ThreadPoolExecutor(workers) as pool:
        for s, (events, error) in zip(wanted, pool.map(
                lambda s: programmes(s, data, get, now), wanted)):
            guides[s.ident] = events
            if error and not events:
                errors.append(error)
    return matched, guides, errors


# -- the song on air ----------------------------------------------------------------

PREFIX = f"{HOST}/orf/"                  # Service.ident of an ORF station


def code_of(ident):
    """The station of a channel's spi_id ("audioapi.orf.at/orf/oe3" -> "oe3"), or ""."""
    return ident[len(PREFIX):] if (ident or "").startswith(PREFIX) else ""


def _cover(images):
    """The address of the largest cover up to 600 pixels."""
    best = (0, "")
    for img in images or []:
        if not isinstance(img, dict) or img.get("category") not in (None, "imgcov"):
            continue
        for v in img.get("versions") or []:
            w = (v.get("width") or 0) if isinstance(v, dict) else 0
            if w and v.get("path") and w <= 600 and w > best[0]:
                best = (w, v["path"])
    return best[1]


def parse_live(data, now):
    """{"artist", "title", "cover", "end"} of the song on air at *now* (unix
    time) in the API's live JSON, or {} (talk, news, no song data)."""
    from .epg import clean_text
    items = json.loads(data)
    t = now * 1000
    for b in items if isinstance(items, list) else []:
        for it in (b.get("items") or []) if isinstance(b, dict) else []:
            if not isinstance(it, dict) or it.get("type") != "M":
                continue
            start, end = it.get("start"), it.get("end")
            if not (isinstance(start, (int, float)) and isinstance(end, (int, float))):
                continue
            if start <= t < end and it.get("title"):
                return {"artist": clean_text(it.get("interpreter") or "", True).strip(),
                        "title": clean_text(it["title"], True).strip(),
                        "cover": _cover(it.get("images")), "end": end / 1000}
    return {}


def now_playing(code, data=None, get=fetch, now=None):
    """The song on air on station *code* (see :func:`parse_live`); {} on errors."""
    import time
    data = load() if data is None else data
    live = data.get("live") or ""
    if not live or not code:
        return {}
    try:
        return parse_live(get(live.format(code=urllib.parse.quote(code, safe=""))),
                          now or time.time())
    except Exception:  # network or JSON errors: no song then
        return {}
