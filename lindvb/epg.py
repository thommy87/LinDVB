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
from .descriptors import features as dfeatures
from .descriptors import ratings as dratings
from .descriptors import xmltv as dxmltv

GENRES = {
    0x1: "Movie/Drama", 0x2: "News/Current affairs", 0x3: "Show/Game show",
    0x4: "Sports", 0x5: "Children's/Youth", 0x6: "Music/Ballet/Dance",
    0x7: "Arts/Culture", 0x8: "Social/Political/Economics",
    0x9: "Education/Science", 0xA: "Leisure/Hobbies", 0xB: "Special",
}


# a broadcast day runs from 5.00 to 5.00; the guide keeps what has already
# run today (the programme magazine shows the whole day)
DAY_START_HOUR = 5


def day_start(t=None):
    """Start (5.00 local time) of the broadcast day *t* falls in."""
    t = time.time() if t is None else t
    lt = time.localtime(t)
    start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, DAY_START_HOUR, 0, 0, 0, 0, -1))
    if t < start:
        lt = time.localtime(start - 12 * 3600)
        start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, DAY_START_HOUR, 0, 0, 0, 0, -1))
    return int(start)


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
    # LastShowing); with repeat and premiere the flags of
    # lindvb.descriptors.features.event_flags
    live: bool = False
    final: bool = False
    # DVB-I content guide: programme id (CRID), image, minimum age and the
    # accessibility features (see lindvb.contentguide)
    programme_id: str = ""
    # the broadcast's CRIDs of the programme and of the series it belongs to
    # (DVB content identifier descriptor); a series recording follows the
    # series and records each programme once. Kept apart from programme_id,
    # which names a DVB-I content guide entry (its image comes from there).
    episode_id: str = ""
    series_id: str = ""
    # a warning about the content (UK D-Book guidance: "Contains strong
    # language"), shown with the programme's details
    advisory: str = ""
    image: str = ""
    min_age: int = 0
    access: list = field(default_factory=list)
    bw: bool = False      # black and white (EIT content 0xB1, XMLTV <colour>no)
    # sound, subtitles, HD ... as the guide signals them (lindvb.descriptors.features)
    features: list = field(default_factory=list)
    # age ratings of the broadcast: [country (ISO 3166 alpha-3), age, label]
    # (DVB parental rating, ATSC content advisory, XMLTV; lindvb.descriptors.ratings)
    ratings: list = field(default_factory=list)

    @property
    def end(self):
        return self.start + self.duration

    def is_now(self, t=None):
        t = t or time.time()
        return self.start <= t < self.end


# the guide file: 3 = like 2 (by source), with the XMLTV texts stored clean
FILE_VERSION = 3
# merged guides kept (EPGStore.merged): more than a big channel list has. With
# 13,000 IPTV channels and 5,000 kept ones, every look at the whole list
# merged all of them again.
CACHE_KEYS = 50_000


class EPGStore:
    """Events keyed by "tsid:sid" (DVB), "xmltv:<id>", "dvbi:<id>" ... and by
    source (see :mod:`lindvb.epgmerge`).

    Every source keeps its own programmes; asking for a key returns the
    merged guide of all keys *linked* to it (the channel's broadcast EIT,
    its XMLTV and DVB-I guides), in the priority set by :meth:`set_priority`.
    """

    path = CACHE_DIR / "epg.json"

    def __init__(self, persist=True, defer_load=False):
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
        # changed since the guide was last written or read (a save at the
        # end is left out when nothing changed: 500,000 programmes took 8 s)
        self.dirty = False
        self._file_version = FILE_VERSION
        # load_async() is running: no save may replace the file with the
        # part of the guide that is in the store so far
        self.loading = False
        if persist and not defer_load:
            self.load()

    def load(self):
        """Read the stored guide now (the main loop waits for it)."""
        self._take(self._read())

    def load_async(self, main_call, done=None, separate=True):
        """Read the stored guide in the background and put it into the store
        on the main loop (*main_call*, e.g. GLib.idle_add), then call
        *done()*. A big guide took 9 s at every start with the window not
        answering (hang.log of 13.12.).

        *separate*: the file is read by another Python process
        (lindvb.epgreader), which hands over the programmes in small parts
        that the main loop takes a few milliseconds at a time. A reader
        thread in this process held the interpreter lock for seconds at a
        time: every call into GTK or GStreamer of the main loop then waited
        for it, 1,400 calls 6.5 s instead of 3 ms, and the start took up to
        12 s (hang.log of 25.12.). Where no such process can be started, the
        file is read in a thread as before."""
        if not self.persist:
            if done:
                done()
            return
        self.loading = True
        hold_gc()                       # released (and the guide frozen) once it is in

        def finish(found, version=None):
            if version is not None:
                self._file_version = version
            self._take(found, merge=True)
            release_gc()
            if done:
                done()
            return False

        def work():
            lower_priority()
            try:
                found = self._read()
            except Exception:            # a broken file must not stop the start
                found = {}
            main_call(lambda: finish(found))

        if separate and self.path.exists():
            from . import epgreader
            self._remove_cut_off_writes()
            if epgreader.load(self.path, main_call, finish, work):
                return
        threading.Thread(target=work, daemon=True, name="epg-load").start()

    def _take(self, found, merge=False):
        """Put the buckets read by _read() into the store. *merge*: programmes
        that came while reading (the broadcast EIT) are kept."""
        for key, by_src in found.items():
            have = self.events.setdefault(key, {})
            for src, bucket in by_src.items():
                if merge and have.get(src):
                    bucket = merge_events(bucket.values(), have[src].values())
                have[src] = bucket
        self.loading = False
        self._links = None
        self._changed()
        if not merge:
            # just as it is on disk; an older file is written anew
            self.dirty = bool(found) and self._file_version != FILE_VERSION

    def _read(self):
        """{key: {source: {start: Event}}} of the stored guide; also removes
        files of cut-off writes. Safe in a background thread."""
        out = {}
        self._remove_cut_off_writes()
        try:
            version, items = read_guide(self.path)
            self._file_version = version
            for key, src, evs in items:
                out.setdefault(key, {})[src] = {e.start: e for e in evs}
        except READ_ERRORS:
            pass
        return out

    def _remove_cut_off_writes(self):
        for old in self.path.parent.glob(self.path.name + ".*.tmp"):
            if _pid_alive(old.name[len(self.path.name) + 1:-len(".tmp")]):
                continue                # another LinDVB is writing it right now
            try:                        # a write cut off when LinDVB ended
                old.unlink()
            except OSError:
                pass

    def save(self):
        """Write the guide now (the main loop waits for it): at the end.
        Left out when nothing changed since it was last written or read,
        or while it is still being read."""
        if not self.persist:
            self._remove_file()
            return
        if self.loading or not self.dirty:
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
        if self.loading:
            return                      # the file holds more than the store so far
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
        self.dirty = False
        return [(k, src, list(b.values())) for k, v in list(self.events.items())
                for src, b in list(v.items())]

    def _write(self, snap, gentle=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        keep = day_start()
        by_key = {}
        for k, src, evs in snap:
            by_key.setdefault(k, []).append((src, evs))
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write('{"version": %d, "events": {' % FILE_VERSION)
                first = True
                for n, (k, items) in enumerate(by_key.items()):
                    data = {src: [dict(vars(e)) for e in evs if e.start + e.duration > keep]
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
        self.dirty = True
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
        self.dirty = True
        self._changed(key)

    def drop(self, key, source):
        """Remove the programmes of *source* for *key* (a removed XMLTV source)."""
        by_src = self.events.get(key)
        if by_src and by_src.pop(source, None) is not None:
            if not by_src:
                del self.events[key]
            self.dirty = True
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
        # the time only matters where sources are merged in the automatic
        # order (what is on air now, how far ahead each source reaches)
        many = len({src for k in keys for src in self.events.get(k, ())}) > 1
        minute = int(time.time()) // 60 if many and not order else 0
        stamp = (self._version, minute, tuple(keys), tuple(order or ()),
                 tuple(self._key_versions.get(k, 0) for k in keys))
        hit = self._cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
        if len(self._cache) > CACHE_KEYS:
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


_HEAD = re.compile(r'\{"version": (\d+), "events": \{')


def _stored_entries(text):
    """(version, iterator of (key, {source: [event dicts]})) of a guide file
    as _write() writes it, read one channel at a time: one json.loads() of
    the whole file holds the interpreter lock for seconds, so a background
    reader would stop the window just the same. (None, None) for another
    layout. A broken entry ends the iterator with ValueError."""
    m = _HEAD.match(text)
    if m is None or int(m.group(1)) not in (2, FILE_VERSION):
        return None, None
    decode = json.JSONDecoder().raw_decode

    def entries():
        pos, n = m.end(), 0
        if text.startswith("}}", pos):
            return
        while True:
            key, pos = decode(text, pos)
            if not text.startswith(": ", pos):
                raise ValueError("guide file: ': ' expected")
            value, pos = decode(text, pos + 2)
            yield key, value
            n += 1
            if n % 20 == 0:
                time.sleep(0)           # let the main loop have the lock
            if text.startswith(", ", pos):
                pos += 2
            elif text.startswith("}}", pos):
                return
            else:
                raise ValueError("guide file: ', ' or '}}' expected")
    return int(m.group(1)), entries()


# what a broken or unreadable guide file raises while it is read
READ_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError)


def read_guide(path):
    """parse_guide() of the guide file at *path*."""
    return parse_guide(path.read_text())


def parse_guide(text):
    """(version, iterator of (key, source, [Event])) of the text of a guide
    file, without programmes that ended before today's broadcast day and
    without empty buckets. Raises one of READ_ERRORS for a file that cannot
    be read, also while iterating (what came before stays valid)."""
    keep = day_start()
    version, entries = _stored_entries(text)
    if version is None:                 # another layout: read it at once
        data = json.loads(text)
        version = data.get("version") if isinstance(data, dict) else None
        entries = (data["events"].items() if version in (2, FILE_VERSION)
                   else ((k, {source_for_key(k): evs}) for k, evs in data.items()))

    def items():
        for key, by_src in entries:
            for src, evs in by_src.items():
                # guides stored before clean_text() existed may hold markup;
                # from FILE_VERSION on the texts are stored clean
                clean = src == "xmltv" and version != FILE_VERSION
                bucket = [clean_event(Event(**e)) if clean else Event(**e)
                          for e in evs if e["start"] + e["duration"] > keep]
                if bucket:
                    yield key, src, bucket
    return version, items()


def _pid_alive(text):
    """Whether the process numbered *text* (from a file name) still runs."""
    try:
        pid = int(text)
    except ValueError:
        return False
    if pid == os.getpid() or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:                     # someone else's: it runs
        return True
    return True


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
    ratings = dxmltv.ratings(p)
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
        final=p.find("last-chance") is not None,
        image=(icon.get("src") or "").strip() if icon is not None else "",
        min_age=dratings.max_age(ratings), ratings=ratings,
        bw=(p.findtext("video/colour") or "").strip().lower() == "no",
        features=dfeatures.ordered(dxmltv.features(p) - {dfeatures.BW}))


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
        dxmltv.write_ratings(p, e.ratings, e.min_age, ET.SubElement)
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
