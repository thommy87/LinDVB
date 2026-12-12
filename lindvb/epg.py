# SPDX-License-Identifier: GPL-2.0-or-later
"""Electronic programme guide: DVB EIT parsing (via GstMpegts) and XMLTV import."""

import bisect
import gc
import gzip
import html
import io
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import CACHE_DIR
from .epgmerge import DEFAULT_ORDER, merge, normalize_order, source_for_key
from . import progfeatures, symbolstyles

GENRES = {
    0x1: "Movie/Drama", 0x2: "News/Current affairs", 0x3: "Show/Game show",
    0x4: "Sports", 0x5: "Children's/Youth", 0x6: "Music/Ballet/Dance",
    0x7: "Arts/Culture", 0x8: "Social/Political/Economics",
    0x9: "Education/Science", 0xA: "Leisure/Hobbies", 0xB: "Special",
}


@dataclass
class Event:
    start: int            # unix time
    duration: int         # seconds
    title: str
    subtitle: str = ""
    description: str = ""
    genre: str = ""
    event_id: int = 0
    country: str = ""     # production country (XMLTV <country>)
    year: int = 0         # production year (XMLTV <date>)
    # more of what a guide tells (XMLTV, DVB-I, EIT extended event items):
    # every genre, the people ([role, name]; role director, actor, presenter,
    # writer, guest ...), the critics' rating ("3/5"), the episode ("S2 E5",
    # "Folge 12"), whether it is a repeat or new
    categories: list = field(default_factory=list)
    credits: list = field(default_factory=list)
    star_rating: str = ""
    episode: str = ""
    repeat: bool = False
    premiere: bool = False
    # live, the last showing or episode (XMLTV <last-chance>, DVB-I
    # LastShowing), the age rating as the guide names it ("TV-PG", "PG-13")
    live: bool = False
    final: bool = False
    rating_label: str = ""
    # DVB-I content guide: programme id (CRID), image, minimum age and the
    # accessibility features (see lindvb.contentguide)
    programme_id: str = ""
    image: str = ""
    min_age: int = 0
    access: list = field(default_factory=list)
    bw: bool = False      # black and white (EIT content 0xB1, XMLTV <colour>no)
    # sound, subtitles, HD ... as the guide signals them (lindvb.progfeatures)
    features: list = field(default_factory=list)
    # age ratings of the broadcast: [country (ISO 3166 alpha-3), age, label]
    # (DVB parental rating, ATSC content advisory; lindvb.symbolstyles)
    ratings: list = field(default_factory=list)

    @property
    def end(self):
        return self.start + self.duration

    def is_now(self, t=None):
        t = t or time.time()
        return self.start <= t < self.end


class EPGStore:
    """Events keyed by "tsid:sid" (DVB), "xmltv:<id>", "dvbi:<id>" ... and by
    source (see :mod:`lindvb.epgmerge`).

    Every source keeps its own programmes; asking for a key returns the
    merged guide of all keys *linked* to it (the channel's broadcast EIT,
    its XMLTV and DVB-I guides), in the priority set by :meth:`set_priority`.
    """

    path = CACHE_DIR / "epg.json"

    def __init__(self, persist=True):
        # key -> source -> start -> Event
        self.events: dict[str, dict[str, dict[int, Event]]] = {}
        self.listeners = []
        # "Save EPG data": keep the guide on disk beyond the end of the program.
        self.persist = persist
        # linker() -> {key: [linked keys]}, rebuilt after each notify()
        self.linker = None
        self._links = None
        self.mode = "auto"
        self.order = list(DEFAULT_ORDER)
        self.channel_orders = {}         # key -> source order
        self._version = 0
        self._key_versions = {}
        self._cache = {}
        # save_async(): one writer at a time; *main_call(fn)* runs fn on the
        # main loop (GLib.idle_add), for a save asked for while one was running
        self.main_call = None
        self._write_lock = threading.Lock()
        self._saving = False
        self._save_again = False
        if persist:
            self.load()

    def load(self):
        for old in self.path.parent.glob(self.path.name + ".*.tmp"):
            try:                        # a write cut off when LinDVB ended
                old.unlink()
            except OSError:
                pass
        try:
            data = json.loads(self.path.read_text())
            now = time.time()
            if isinstance(data, dict) and data.get("version") == 2:
                items = [(k, src, evs) for k, by_src in data["events"].items()
                         for src, evs in by_src.items()]
            else:                       # LinDVB 0.6 and older: no sources
                items = [(k, source_for_key(k), evs) for k, evs in data.items()]
            for key, src, evs in items:
                # guides cached before clean_text() existed may hold markup
                bucket = {e["start"]: clean_event(Event(**e)) if src == "xmltv" else Event(**e)
                          for e in evs if e["start"] + e["duration"] > now}
                if bucket:
                    self.events.setdefault(key, {})[src] = bucket
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        self._changed()

    def save(self):
        """Write the guide now (the main loop waits for it): at the end."""
        if not self.persist:
            self._remove_file()
            return
        snap = self._snapshot()
        with self._write_lock:
            self._write(snap)

    def save_async(self):
        """Write the guide in a background thread, so a big guide (hundreds
        of thousands of programmes) does not stop the window. The file is
        replaced only when complete: LinDVB ended while writing keeps the
        last whole guide."""
        if not self.persist:
            self._remove_file()
            return
        if self._saving:
            self._save_again = True
            return
        self._saving, self._save_again = True, False
        snap = self._snapshot()

        def work():
            lower_priority()
            try:
                with self._write_lock:
                    self._write(snap, gentle=True)
            except OSError:
                pass
            finally:
                self._saving = False
                if self._save_again and self.main_call is not None:
                    self.main_call(lambda: (self.save_async(), False)[1])
        threading.Thread(target=work, daemon=True, name="epg-save").start()

    def _remove_file(self):
        try:
            self.path.unlink()
        except OSError:
            pass

    def _snapshot(self):
        """(key, source, [Event]) of the whole guide: quick, on the main loop;
        the events themselves are not changed after they were added."""
        return [(k, src, list(b.values())) for k, v in list(self.events.items())
                for src, b in list(v.items())]

    def _write(self, snap, gentle=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        by_key = {}
        for k, src, evs in snap:
            by_key.setdefault(k, []).append((src, evs))
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write('{"version": 2, "events": {')
                first = True
                for n, (k, items) in enumerate(by_key.items()):
                    data = {src: [dict(vars(e)) for e in evs if e.start + e.duration > now]
                            for src, evs in items}
                    f.write(("" if first else ", ") + json.dumps(k) + ": " + json.dumps(data))
                    first = False
                    if gentle and n % 50 == 49:
                        time.sleep(0.001)        # let the main loop have the GIL
                f.write("}}")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def add(self, key, ev, source=None):
        """Add a programme of *source* (default: guessed from the key)."""
        bucket = self.events.setdefault(key, {}).setdefault(source or source_for_key(key), {})
        # drop overlapping older entries of the same source (rescheduled programmes)
        for s in [s for s, e in bucket.items()
                  if s != ev.start and s < ev.end and e.end > ev.start]:
            del bucket[s]
        bucket[ev.start] = ev
        self._changed(key)

    def add_many(self, key, events, source=None):
        """Add many programmes of *source* for *key* at once: as add() for
        each of them, but sorted once instead of compared with every
        programme already there (a 7-day XMLTV guide: 250,000 programmes)."""
        if not events:
            return
        bucket = self.events.setdefault(key, {}).setdefault(source or source_for_key(key), {})
        merged = merge_events(bucket.values(), events)
        bucket.clear()
        bucket.update(merged)
        self._changed(key)

    def drop(self, key, source):
        """Remove the programmes of *source* for *key* (a removed XMLTV source)."""
        by_src = self.events.get(key)
        if by_src and by_src.pop(source, None) is not None:
            if not by_src:
                del self.events[key]
            self._changed(key)

    def _changed(self, key=None):
        """Drop cached merges: of all keys, or of those *key* is part of."""
        if key is None:
            self._version += 1
        else:
            self._key_versions[key] = self._key_versions.get(key, 0) + 1

    def notify(self):
        self._links = None              # the channel list may have changed too
        for cb in self.listeners:
            cb()

    # -- priority --------------------------------------------------------------------
    def set_priority(self, mode="auto", order=None, channel_orders=None):
        """*mode* "auto" or "custom" (then *order* is used for all channels);
        *channel_orders* maps a store key to the order for that channel."""
        self.mode = mode if mode in ("auto", "custom") else "auto"
        self.order = normalize_order(order)
        self.channel_orders = {k: normalize_order(v) for k, v in (channel_orders or {}).items()}
        self._changed()

    def links(self):
        if self._links is None:
            try:
                self._links = dict(self.linker()) if self.linker else {}
            except Exception:           # a broken channel list must not break the guide
                self._links = {}
        return self._links

    def relink(self):
        self._links = None
        self._changed()

    def buckets(self, key):
        """source -> [Event] of *key* and the keys linked to it."""
        out = {}
        for k in dict.fromkeys([key] + list(self.links().get(key, ()))):
            for src, b in self.events.get(k, {}).items():
                out.setdefault(src, []).extend(b.values())
        return out

    def order_for(self, key):
        """The custom source order of *key*, or None for the automatic one."""
        self.links()                    # the linker also sets channel_orders
        if key in self.channel_orders:
            return self.channel_orders[key]
        return self.order if self.mode == "custom" else None

    def merged(self, key):
        order = self.order_for(key)
        keys = [key] + list(self.links().get(key, ()))
        stamp = (self._version, int(time.time()) // 60, tuple(keys), tuple(order or ()),
                 tuple(self._key_versions.get(k, 0) for k in keys))
        hit = self._cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        if len(self._cache) > 5000:
            self._cache.clear()
        evs = merge(self.buckets(key), order)
        self._cache[key] = (stamp, evs)
        return evs

    def keys(self):
        """The keys a guide is shown for: linked keys stand for their own."""
        links = self.links()
        hidden = {k for main, ks in links.items() for k in ks if k != main}
        return [k for k in dict.fromkeys(list(links) + list(self.events)) if k not in hidden]

    # -- queries ---------------------------------------------------------------------
    def for_key(self, key, since=None):
        since = since if since is not None else time.time()
        return [e for e in self.merged(key) if e.end > since]

    def now_next(self, key):
        evs = self.for_key(key)
        now = next((e for e in evs if e.is_now()), None)
        nxt = next((e for e in evs if e.start >= (now.end if now else time.time())), None)
        return now, nxt

    def at(self, key, t):
        return next((e for e in self.for_key(key, t) if e.start <= t < e.end), None)

    def search(self, text, include_description=True, case=False):
        needle = text if case else text.lower()
        for key in self.keys():
            for e in self.for_key(key):
                hay = e.title + " " + e.subtitle
                if include_description:
                    hay += " " + e.description
                if not case:
                    hay = hay.lower()
                if needle in hay:
                    yield key, e


def merge_events(old, new):
    """{start: Event} of the programmes *old* with *new* added: a new
    programme replaces the old ones it overlaps (rescheduled programmes), and
    of new ones that overlap, the later one stays (as EPGStore.add one by
    one)."""
    fresh = {}
    for ev in new:
        fresh[ev.start] = ev
    kept = []
    for ev in sorted(fresh.values(), key=lambda e: e.start):
        while kept and kept[-1].end > ev.start:
            kept.pop()
        kept.append(ev)
    starts = [e.start for e in kept]
    out = {}
    for ev in old:
        if ev.start in fresh:
            continue
        i = bisect.bisect_left(starts, ev.end) - 1
        if i >= 0 and kept[i].end > ev.start:
            continue                    # overlaps a new programme
        out[ev.start] = ev
    for ev in kept:
        out[ev.start] = ev
    return dict(sorted(out.items()))


_gc_holds = 0


def hold_gc():
    """While a big guide is read and stored: no full garbage collections
    (with hundreds of thousands of programmes in memory each one stopped
    the window for 0.1 to 0.35 s). Reference counting still frees what is
    no longer used."""
    global _gc_holds
    _gc_holds += 1
    gc.disable()


def release_gc():
    """After hold_gc(): the guide is stored; its programmes stay for long,
    so later collections need not look at them again (gc.freeze)."""
    global _gc_holds
    _gc_holds = max(0, _gc_holds - 1)
    if not _gc_holds:
        gc.freeze()
        gc.enable()


def lower_priority():
    """Give the calling thread a lower CPU priority (Linux: per thread), so
    guide work in the background never slows down the system."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except (AttributeError, OSError):
        pass


# ----------------------------------------------------------------------------
# DVB EIT
# ----------------------------------------------------------------------------

def section_bytes(section):
    """The raw bytes of a GstMpegts.Section (header to CRC)."""
    data = section.get_data()
    return bytes(data.get_data() if hasattr(data, "get_data") else data)


def parse_eit_section(section, GstMpegts=None, language=""):
    """Return (key, [Event]) for an EIT section (a GstMpegts.Section), or None.

    *language* is the preferred EPG language (ISO 639-2); when an event is
    broadcast in several languages that one is used, otherwise the first.

    The events are read from the section's raw bytes (lindvb.epgsources.
    parse_eit_raw), not with GstMpegts' descriptor parsers: from Python,
    GstMpegtsDescriptor.parse_dvb_content() hands out a list whose items
    PyGObject has already freed, and frees them a second time when the list
    goes away. Every EIT with a content (genre) descriptor corrupted the heap
    and LinDVB aborted right after tuning ("free(): double free detected in
    tcache 2" / "malloc(): unaligned tcache chunk detected").
    """
    from .epgsources import parse_eit_raw
    if GstMpegts is not None and section.section_type != GstMpegts.SectionType.EIT:
        return None
    try:
        return parse_eit_raw(section_bytes(section), language)
    except (IndexError, ValueError, TypeError):
        return None


# ----------------------------------------------------------------------------
# XMLTV (for IPTV)
# ----------------------------------------------------------------------------

def _xmltv_time(s):
    s = s.strip()
    fmt = "%Y%m%d%H%M%S %z" if " " in s else "%Y%m%d%H%M%S"
    try:
        return int(datetime.strptime(s, fmt).timestamp())
    except ValueError:
        return 0


# Some guides are scraped from web pages and carry the page's markup in their
# texts ("ROCK ANTENNE am Abend<meta itemprop="endDate" …> <button …"), at
# times escaped once more ("&lt;b&gt;", "&amp;amp;").
# Only HTML's own tags or a tag with attributes count as markup: "<live>" or
# "<3" in a guide text are words.
_HTML_TAGS = (r"a|abbr|article|aside|b|big|blockquote|body|br|button|center|code|dd|div|dl|"
              r"dt|em|figure|font|footer|form|h[1-6]|head|header|hr|html|i|iframe|img|"
              r"input|label|li|link|main|meta|nav|noscript|ol|option|p|picture|pre|s|"
              r"script|section|select|small|source|span|strong|style|sub|sup|svg|table|"
              r"tbody|td|template|th|thead|time|tr|u|ul|video")
_TAG_NAME = (r"(?:/?(?:" + _HTML_TAGS + r")(?=[\s/>]|$)"
             r"|[A-Za-z][\w:.-]*\s+[A-Za-z][\w:.-]*\s*=)")
_TAG_START = re.compile(r"<" + _TAG_NAME + r"|<!--|<!\[CDATA\[", re.I)
_TAG = re.compile(r"<!--.*?(?:-->|$)|<!\[CDATA\[|\]\]>|"
                  r"<" + _TAG_NAME + r"[^<>]*(?:>|$)", re.I | re.S)
_BLOCK = re.compile(r"<\s*(script|style|button|noscript|svg|select|template)\b[^>]*>.*?"
                    r"(?:<\s*/\s*\1\s*>|$)", re.I | re.S)
_BREAK = re.compile(r"<\s*(?:br|p|/p|div|/div|li|/li|h\d|/h\d|tr|/tr)\b[^<>]*>", re.I)


def clean_text(text, single_line=False):
    """*text* without HTML/XML markup, with entities decoded.

    A title (*single_line*) never holds markup: what follows its first tag
    is the rest of a scraped page, so it is cut there. Longer texts keep
    their words; line breaks become new lines."""
    if not text or ("<" not in text and "&" not in text):
        return text
    for _ in range(3):                  # "&amp;lt;" -> "&lt;" -> "<"
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    if _TAG_START.search(text):
        m = _TAG_START.search(text) if single_line else None
        head = text[:m.start()].strip() if m else ""
        if head:
            text = head
        else:
            text = _BLOCK.sub(" ", text)
            text = _BREAK.sub("\n", text)
            text = _TAG.sub(" ", text)
    if single_line:
        return " ".join(text.split())
    lines = (" ".join(line.split()) for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clean_event(ev):
    """*ev* with the markup removed from its texts (see :func:`clean_text`)."""
    ev.title = clean_text(ev.title, True)
    ev.subtitle = clean_text(ev.subtitle, True)
    ev.description = clean_text(ev.description)
    ev.genre = clean_text(ev.genre, True)
    return ev


def _pick_text(elem, tag, language, single_line=False):
    from .epgsources import pick_language
    opts = [(e.get("lang", ""), clean_text((e.text or "").strip(), single_line))
            for e in elem.findall(tag)]
    return pick_language([o for o in opts if o[1]], language) or ""


def read_xmltv(data: bytes, language="", gentle=False):
    """Parse an XMLTV guide.

    Returns (channels, items): *channels* maps each XMLTV channel id to its
    list of display names, *items* is a list of (channel id, Event).

    The guide is read piece by piece (not as one tree): big guides need far
    less memory, and a background thread lets the main loop run in between
    (*gentle*: with a short pause after each piece).
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    raw = gzip.GzipFile(fileobj=io.BytesIO(data)) if data[:2] == b"\x1f\x8b" else io.BytesIO(data)
    parser = ET.XMLPullParser(events=("start", "end"))
    channels, items = {}, []
    root = None
    while True:
        chunk = raw.read(1 << 16)
        if chunk:
            parser.feed(chunk)
        else:
            parser.close()
        for event, elem in parser.read_events():
            if event == "start":
                if root is None:
                    root = elem
                continue
            if elem.tag == "channel" and root is not None and elem in root:
                cid = elem.get("id") or ""
                names = [(d.text or "").strip() for d in elem.findall("display-name")]
                channels[cid] = [n for n in names if n] or [cid]
                root.remove(elem)
            elif elem.tag == "programme" and root is not None and elem in root:
                item = _xmltv_programme(elem, language)
                if item:
                    channels.setdefault(item[0], [item[0]])
                    items.append(item)
                root.remove(elem)
        if not chunk:
            break
        if gentle:
            time.sleep(0.001)
    if root is None:
        raise ET.ParseError("no XMLTV data")
    return channels, items


def _xmltv_programme(p, language):
    start, stop = _xmltv_time(p.get("start", "")), _xmltv_time(p.get("stop", ""))
    if not start or stop <= start:
        return None
    date = (p.findtext("date") or "").strip()
    icon = p.find("icon")
    categories = _xmltv_categories(p, language)
    return p.get("channel", ""), Event(
        start, stop - start, _pick_text(p, "title", language, True),
        _pick_text(p, "sub-title", language, True), _pick_text(p, "desc", language),
        categories[0] if categories else "",
        country=(p.findtext("country") or "").strip(),
        year=int(date[:4]) if date[:4].isdigit() else 0,
        categories=categories, credits=_xmltv_credits(p),
        star_rating=_xmltv_star_rating(p), episode=_xmltv_episode(p),
        repeat=p.find("previously-shown") is not None,
        premiere=p.find("premiere") is not None or p.find("new") is not None,
        final=p.find("last-chance") is not None, rating_label=_xmltv_rating_label(p),
        image=(icon.get("src") or "").strip() if icon is not None else "",
        min_age=_xmltv_min_age(p),
        bw=(p.findtext("video/colour") or "").strip().lower() == "no",
        features=progfeatures.ordered(progfeatures.xmltv_features(p) - {progfeatures.BW}),
        ratings=symbolstyles.xmltv_ratings(p))


# XMLTV <credits> children, in the order the guide shows them
CREDIT_ROLES = ("director", "actor", "presenter", "commentator", "guest", "writer",
                "adapter", "producer", "composer", "editor")


def _xmltv_categories(p, language):
    """Every <category> once, in the guide's language where it gives several."""
    from .epgsources import norm_lang
    want = norm_lang(language) if language else ""
    by_lang = {}
    for c in p.findall("category"):
        text = clean_text((c.text or "").strip(), True)
        if text:
            by_lang.setdefault(norm_lang(c.get("lang", "")) if c.get("lang") else "", []).append(text)
    picked = by_lang.get(want) or by_lang.get("") or next(iter(by_lang.values()), [])
    return list(dict.fromkeys(picked))


def _xmltv_credits(p):
    cr = p.find("credits")
    if cr is None:
        return []
    out = []
    for e in cr:
        name = clean_text((e.text or "").strip(), True)
        if e.tag in CREDIT_ROLES and name:
            out.append([e.tag, name, (e.get("role") or "").strip()])
    return out


def _xmltv_star_rating(p):
    """'7.2/10': the IMDb rating where the guide gives one, else its first."""
    found = []
    for sr in p.findall("star-rating"):
        v = (sr.findtext("value") or "").strip().replace(",", ".")
        if re.fullmatch(r"\d+(?:\.\d+)?\s*/\s*\d+", v):
            found.append(("imdb" not in (sr.get("system") or "").casefold(), re.sub(r"\s+", "", v)))
    return min(found, key=lambda f: f[0])[1] if found else ""


def _xmltv_episode(p):
    """'S2 E5' from xmltv_ns, else the guide's own on-screen text."""
    nums = {e.get("system", ""): (e.text or "").strip() for e in p.findall("episode-num")}
    ns = nums.get("xmltv_ns", "")
    if ns:
        parts = [x.split("/")[0].strip() for x in ns.split(".")]
        if len(parts) >= 2 and (parts[0] or parts[1]):
            season = int(parts[0]) + 1 if parts[0].isdigit() else 0
            ep = int(parts[1]) + 1 if parts[1].isdigit() else 0
            return " ".join(x for x in (f"S{season}" if season else "",
                                        f"E{ep}" if ep else "") if x)
    return nums.get("onscreen", "")


def _xmltv_min_age(p):
    """The lowest age a <rating> allows: 'FSK 12', '12', 'PG-13', 'TV-14' ..."""
    ages = []
    for r in p.findall("rating"):
        m = re.search(r"(\d{1,2})", (r.findtext("value") or ""))
        if m and int(m.group(1)) <= 21:
            ages.append(int(m.group(1)))
    return max(ages) if ages else 0


# rating systems whose labels a guide prints as they are ("TV-PG", "PG-13")
_LABEL_SYSTEMS = ("vchip", "mpaa", "us", "ca", "chvrs", "jp")


def _xmltv_rating_label(p):
    """The age rating as the guide names it: 'TV-PG' (VCHIP), 'PG-13' (MPAA),
    else the first rating that is more than a number ('FSK 12')."""
    found = []
    for r in p.findall("rating"):
        v = (r.findtext("value") or "").strip()
        if v and not v.isdigit():
            system = (r.get("system") or "").casefold()
            found.append((0 if "vchip" in system else 1 if any(
                s in system for s in _LABEL_SYSTEMS) else 2, v))
    return min(found, key=lambda f: f[0])[1] if found else ""


def _xmltv_stamp(t):
    return datetime.fromtimestamp(int(t), timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def xmltv_channel_id(channel):
    """A stable XMLTV id for a channel: its own XMLTV id, else name + key."""
    if getattr(channel, "xmltv_id", ""):
        return channel.xmltv_id
    slug = re.sub(r"[^A-Za-z0-9]+", "", channel.name) or "channel"
    return f"{slug}.{abs(hash_key(channel.epg_key)) % 100000:05d}.lindvb"


def hash_key(text):
    """A small hash that is the same in every run (``hash()`` is salted)."""
    h = 0
    for ch in text.encode():
        h = (h * 131 + ch) & 0xFFFFFFFF
    return h


def write_xmltv(store, channels, since=None):
    """The guide of ``channels`` as XMLTV (bytes), for other programs or backups."""
    root = ET.Element("tv", {"generator-info-name": "LinDVB"})
    progs = []
    seen = set()
    for c in channels:
        key = c.epg_key
        events = store.for_key(key, since)
        if not events or key in seen:
            continue
        seen.add(key)
        cid = xmltv_channel_id(c)
        ch = ET.SubElement(root, "channel", {"id": cid})
        ET.SubElement(ch, "display-name").text = c.name
        if getattr(c, "number", 0):
            ET.SubElement(ch, "display-name").text = str(c.number)
        for e in events:
            progs.append((cid, e))
    for cid, e in progs:
        p = ET.SubElement(root, "programme", {"start": _xmltv_stamp(e.start),
                                              "stop": _xmltv_stamp(e.end), "channel": cid})
        ET.SubElement(p, "title").text = e.title
        if e.subtitle:
            ET.SubElement(p, "sub-title").text = e.subtitle
        if e.description:
            ET.SubElement(p, "desc").text = e.description
        # in the order of the XMLTV DTD
        if e.credits:
            cr = ET.SubElement(p, "credits")
            for role in CREDIT_ROLES:
                for c in e.credits:
                    if c[0] == role:
                        el = ET.SubElement(cr, role)
                        el.text = c[1]
                        if len(c) > 2 and c[2] and role == "actor":
                            el.set("role", c[2])
        if e.year:
            ET.SubElement(p, "date").text = str(e.year)
        for cat in (e.categories or ([e.genre] if e.genre else [])):
            ET.SubElement(p, "category").text = cat
        if e.image:
            ET.SubElement(p, "icon", {"src": e.image})
        if e.country:
            ET.SubElement(p, "country").text = e.country
        if e.episode:
            ET.SubElement(p, "episode-num", {"system": "onscreen"}).text = e.episode
        if e.repeat:
            ET.SubElement(p, "previously-shown")
        if e.premiere:
            ET.SubElement(p, "premiere")
        if e.final:
            ET.SubElement(p, "last-chance")
        if e.rating_label:
            system = "VCHIP" if e.rating_label.upper().startswith("TV-") else ""
            el = ET.SubElement(p, "rating", {"system": system} if system else {})
            ET.SubElement(el, "value").text = e.rating_label
        if e.min_age and not any(ch.isdigit() for ch in e.rating_label):
            ET.SubElement(ET.SubElement(p, "rating"), "value").text = str(e.min_age)
        if e.star_rating:
            ET.SubElement(ET.SubElement(p, "star-rating"), "value").text = e.star_rating
    ET.indent(root)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n' + \
        ET.tostring(root, encoding="utf-8")


def parse_xmltv(data: bytes):
    """Yield (channel display-name lowercased, Event)."""
    channels, items = read_xmltv(data)
    for cid, ev in items:
        yield channels.get(cid, [cid])[0].lower(), ev


# ----------------------------------------------------------------------------
# Details for the info bar: genre, country, year
# ----------------------------------------------------------------------------

# "Show, Deutschland 2026", "Spielfilm, USA 1995", "Deutschland 2025",
# "Krimiserie, D/A 2019-2024" -- how German broadcasters write it in the EIT
_DETAILS = re.compile(
    r"^(?:(?P<genre>[^,\d]{2,40}),\s*)?(?P<country>[A-ZÄÖÜ][^,\d]{0,60}?)\s+"
    r"(?P<year>(?:19|20)\d\d)(?:\s*[-–/]\s*(?:19|20)?\d\d)?\.?$")


def _short_genre(genre):
    """'Show/Game show' (EIT content nibble) -> 'Show'."""
    return genre.split("/")[0].strip() if genre else ""


def programme_details(ev):
    """(genre, country, year, used_subtitle) for the info bar.

    Takes the XMLTV fields when present, else reads a "Genre, Country Year"
    line from the subtitle or the start of the description. used_subtitle
    says the subtitle was just that line (so it need not be shown again)."""
    genre, country, year = _short_genre(ev.genre), ev.country, ev.year
    used = False
    if not (country and year):
        first_desc = (ev.description or "").strip().splitlines()[:1]
        for i, text in enumerate([ev.subtitle] + first_desc):
            m = _DETAILS.match((text or "").strip())
            if m:
                genre = genre or (m.group("genre") or "").strip()
                if m.group("genre") and not ev.genre:
                    genre = m.group("genre").strip()
                country = country or m.group("country").strip()
                year = year or int(m.group("year"))
                used = i == 0
                break
    return genre, country, year, used


def details_line(ev):
    """'Show, Deutschland 2026' -- empty when the EPG has none of it."""
    genre, country, year, _ = programme_details(ev)
    origin = " ".join(p for p in (country, str(year) if year else "") if p)
    return ", ".join(p for p in (genre, origin) if p)


# ----------------------------------------------------------------------------
# Time zone
# ----------------------------------------------------------------------------

_SYSTEM_TZ = os.environ.get("TZ")


def apply_timezone(settings):
    """Show EPG (and all other) times in the system time zone, or in a fixed
    offset to GMT when the user chose a manual time zone."""
    if settings.get("epg_tz_auto", True):
        if _SYSTEM_TZ is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = _SYSTEM_TZ
    else:
        os.environ["TZ"] = posix_tz(int(settings.get("epg_tz_offset", 60)))
    time.tzset()


def posix_tz(offset_minutes):
    """POSIX TZ string for a fixed offset east of GMT (note the inverted sign)."""
    sign = "-" if offset_minutes >= 0 else "+"
    m = abs(offset_minutes)
    return f"GMT{sign}{m // 60:02d}:{m % 60:02d}"
