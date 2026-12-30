# SPDX-License-Identifier: GPL-2.0-or-later
"""Match IPTV (M3U) channels to the channels of an XMLTV guide.

Playlists and guides rarely spell channel names the same way ("DE: Das Erste
HD" in the playlist, "Das Erste" with the id "DasErste.de" in the guide). The
matcher tries, in this order:

  1. the playlist's tvg-id against the XMLTV channel id (case-insensitive)
  2. the normalised tvg-name / channel name against the normalised XMLTV
     display names and ids
  3. a fuzzy comparison of the normalised names (difflib ratio)

Normalising removes country prefixes, quality tags (HD, FHD, UHD, 4K, 1080p,
HEVC...), bracketed notes, accents, case and punctuation. "+1" style
time-shift suffixes are kept, because those are different channels.

The result of a match is stored on the channel (``Channel.xmltv_id``); a
choice the user made in the matching dialog is marked ``xmltv_manual`` so the
automatic matcher never overrides it.
"""

import difflib
import json
import os
import pickle
import re
import subprocess
import sys
import threading
import time
import unicodedata

from .config import CACHE_DIR

CHANNELS_CACHE = CACHE_DIR / "xmltv_channels.json"

FUZZY_THRESHOLD = 0.82

_QUALITY = (r"uhd|fhd|hd\+?|sd|hq|lq|4k|8k|2160p|1080[pi]|720p|576[pi]|480p|"
            r"hevc|h\.?26[45]|x26[45]|avc|50\s?fps|60\s?fps|25\s?fps|backup|raw")
_QUALITY_RE = re.compile(rf"(?<![a-z0-9])(?:{_QUALITY})(?![a-z0-9])")
# "DE:", "DE |", "|DE|", "[DE]", "DE -" at the start of a name
_PREFIX_RE = re.compile(r"^\s*(?:\|?\s*[a-z]{2,3}\s*(?:\||:|-|»)\s*|\[[a-z]{2,3}\]\s*)")
_BRACKETS_RE = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
# XMLTV ids often carry a country domain: "DasErste.de", "bbc1.uk", "ard.de@SD"
_ID_SUFFIX_RE = re.compile(r"(?:\.[a-z]{2,3})?(?:@[\w-]+)?$")
_TIMESHIFT_RE = re.compile(r"\+\s*(\d)\b")


# country codes that playlists and guides put before or after a channel name
# without a separator ("DE ZDF", "ZDF DE"). Codes that are also channel names
# ("BR" Bayerischer Rundfunk, Brazil) are left out.
_COUNTRIES = {"de", "deu", "ger", "at", "aut", "ch", "che", "sui", "uk", "gb", "gbr", "us",
              "usa", "fr", "fra", "nl", "nld", "pl", "pol", "tr", "tur", "ru", "rus", "it",
              "ita", "es", "esp", "pt", "por", "dk", "dnk", "se", "swe", "fi", "fin", "cz",
              "cze", "hu", "hun", "ro", "rou", "gr", "grc", "ar", "ara", "sa", "ksa", "ae",
              "uae", "qa", "eg", "ma", "in", "ind", "ca", "can", "au", "aus", "ie", "irl",
              "be", "bel", "lu", "lux", "hr", "hrv", "rs", "srb", "ba", "bih", "al", "alb",
              "bg", "bgr", "ua", "ukr", "il", "isr", "ir", "irn", "arm"} - \
    {"al", "in", "it", "be", "ma"}        # "Al Jazeera", "In TV", "It's ..." stay whole
# codes stripped at the end of a name too: not the ones that end real names
# ("Watch It", "Yes No", "Al Arab")
_END_COUNTRIES = _COUNTRIES - {"ar", "sa", "es", "us", "ca"}
# number words read as digits in a name of several words ("Kabel Eins", "Saudia One")
_NUMBERS = {"one": "1", "eins": "1", "uno": "1", "two": "2", "zwei": "2", "due": "2",
            "deux": "2", "dos": "2", "three": "3", "drei": "3", "tre": "3", "trois": "3",
            "tres": "3", "four": "4", "vier": "4", "five": "5", "funf": "5", "six": "6",
            "sechs": "6", "seven": "7", "sieben": "7", "eight": "8", "acht": "8",
            "nine": "9", "neun": "9", "ten": "10", "zehn": "10"}
# a number word glued to the end ("SAUDIAONE"): only for the own guide of a list
_GLUED_NUMBER_RE = re.compile(r"(?<=[a-z])(one|two|three|eins|zwei|drei)$")
# words a guide may add or leave out ("BR Fernsehen" / "BR"); not enough on their own
_FILLER = {"tv", "channel", "fernsehen", "television", "sender", "kanal"}
# a different word may still be a typo of the other when both are this long
_TYPO_MIN = 4
_TYPO_RATIO = 0.8


def _words(name, camel=False):
    """The words of a channel name, normalised: no country prefix with a
    separator ("DE:", "|DE|"), notes in brackets, quality tags, accents,
    case and punctuation; "+1" becomes "plus1". *camel*: split "SRFernsehen"
    (guide ids) into words."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    if camel:
        s = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    s = s.lower().replace("&", " and ").replace("ß", "ss")
    s = _PREFIX_RE.sub("", s)
    s = _BRACKETS_RE.sub(" ", s)
    s = _TIMESHIFT_RE.sub(r" plus\1 ", s)
    s = _QUALITY_RE.sub(" ", s)
    return [w for w in re.split(r"[^a-z0-9]+", s) if w]


def normalize(name):
    """Normalise a channel name for comparison."""
    return "".join(_words(name))


def _id_words(xmltv_id):
    return _words(_ID_SUFFIX_RE.sub("", (xmltv_id or "").strip()), camel=True)


def normalize_id(xmltv_id):
    return "".join(_id_words(xmltv_id))


def _country(name):
    """The country code a name starts with ("DE: ZDF", "[AT] ORF 1"), or ""."""
    s = unicodedata.normalize("NFKD", name or "").lower()
    m = _PREFIX_RE.match(s)
    code = re.sub(r"[^a-z]", "", m.group(0)) if m else ""
    return code if code in _COUNTRIES else ""


def _id_country(xmltv_id):
    m = re.search(r"\.([a-z]{2,3})(?:@[\w-]+)?$", (xmltv_id or "").strip().lower())
    return m.group(1) if m and m.group(1) in _COUNTRIES else ""


def _variants(words):
    """(compact key, words, country) for each way of reading *words*: as they
    are, without a country code at the start or end, with number words as
    digits (only in names of several words)."""
    out, code = [(words, "")], ""
    w = list(words)
    if len(w) > 1 and w[0] in _COUNTRIES:
        code, w = w[0], w[1:]
    if len(w) > 1 and w[-1] in _END_COUNTRIES:
        code, w = code or w[-1], w[:-1]
    if w != words:
        out.append((w, code))
    for ws, c in list(out):
        if len(ws) > 1 and any(x in _NUMBERS for x in ws):
            out.append(([_NUMBERS.get(x, x) for x in ws], c))
    return [("".join(ws), ws, c) for ws, c in out if "".join(ws)]


def _same_words(a, b):
    """Whether two names are the same apart from typos: as many words, each
    the same or, when both are long, nearly the same with the same digits;
    filler words such as "TV" may be missing on one side. "BR Fernsehen" and
    "SR Fernsehen" are not, nor are "Kabel 1" and "Kabel 2" or "... Nord"
    and "... Süd"."""
    def pairwise(x, y):
        return len(x) == len(y) and all(_typo(p, q) for p, q in zip(x, y))

    def drop(ws):
        return [w for w in ws if w not in _FILLER] or list(ws)
    return pairwise(a, b) or pairwise(drop(a), drop(b))


def _typo(x, y):
    """Two words that are the same, or one a typo of the other."""
    return x == y or (len(x) >= _TYPO_MIN and len(y) >= _TYPO_MIN and
                      re.sub(r"\D", "", x) == re.sub(r"\D", "", y) and
                      difflib.SequenceMatcher(None, x, y).ratio() >= _TYPO_RATIO)


class _Index:
    """Guide channels by their normalised names."""

    def __init__(self, channels, glued=False):
        self.by_norm = {}           # key -> {cid}
        self.words = {}             # key -> words
        self.country = {}           # cid -> country code
        for cid, names in channels.items():
            reads = [_words(n) for n in names] + [_id_words(cid)]
            codes = [_country(n) for n in names] + [_id_country(cid)]
            self.country[cid] = next((c for c in codes if c), "")
            for words in reads:
                for key, ws, code in _variants(words):
                    self._add(key, ws, cid)
                    if code and not self.country[cid]:
                        self.country[cid] = code
                    if glued:
                        loose = _GLUED_NUMBER_RE.sub(lambda m: _NUMBERS[m.group(1)], key)
                        if loose != key:
                            self._add(loose, ws, cid)
        self.keys = list(self.by_norm)

    def _add(self, key, words, cid):
        self.by_norm.setdefault(key, set()).add(cid)
        self.words.setdefault(key, words)

    def pick(self, cids, code):
        """One of several guide channels with the same name: the one of the
        country the playlist names, else the first."""
        same = sorted(c for c in cids if code and self.country.get(c) == code)
        return (same or sorted(cids))[0]


class Matcher:
    """Index of XMLTV channels for repeated matching. *own* maps the channel
    group (root) of an IPTV list to the guide channels of the XMLTV sources
    that belong to it (see xmltvsources.own_guides): a channel of that list
    is first looked for there, more loosely."""

    def __init__(self, xmltv_channels, own=None):
        # xmltv_channels: {id: [display names]}
        self.channels = dict(xmltv_channels)
        self.by_id = {cid.lower(): cid for cid in self.channels}
        self.index = _Index(self.channels)
        self.by_norm = self.index.by_norm
        self._keys = self.index.keys
        self.own = {root: set(cids) for root, cids in (own or {}).items() if cids}
        self._own_index = {}

    def label(self, cid):
        names = self.channels.get(cid) or [cid]
        return names[0] if names[0] == cid else f"{names[0]} ({cid})"

    def _own(self, root):
        if root not in self.own:
            return None
        if root not in self._own_index:
            self._own_index[root] = _Index(
                {c: self.channels[c] for c in self.own[root] if c in self.channels}, glued=True)
        return self._own_index[root]

    def match(self, name, tvg_id="", tvg_name="", root=""):
        """Return (xmltv_id, method, score) or (None, "", 0.0). *root*: the
        channel group of the IPTV list the channel came from."""
        if tvg_id:
            cid = self.by_id.get(tvg_id.strip().lower())
            if cid:
                return cid, "tvg-id", 1.0
        texts = [n for n in (tvg_name, name) if n]
        if tvg_id:
            texts.append(_ID_SUFFIX_RE.sub("", tvg_id.strip().lower()))
        code = next((c for c in (_country(t) for t in texts) if c), "")
        probes = []                 # (key, words, country)
        for t in texts:
            for key, ws, c in _variants(_words(t)):
                probes.append((key, ws, c or code))
        own = self._own(root)
        if own is not None:
            hit = self._exact(own, probes, glued=True)
            if hit:
                return hit[0], "own guide", hit[1]
            hit = self._loose(own, probes)
            if hit:
                return hit[0], "own guide", hit[1]
        hit = self._exact(self.index, probes)
        if hit:
            return hit[0], "name", hit[1]
        hit = self._fuzzy(self.index, probes)
        if hit:
            return hit[0], "fuzzy", hit[1]
        return None, "", 0.0

    @staticmethod
    def _exact(index, probes, glued=False):
        for key, _ws, code in probes:
            keys = [key]
            if glued:
                loose = _GLUED_NUMBER_RE.sub(lambda m: _NUMBERS[m.group(1)], key)
                if loose != key:
                    keys.append(loose)
            for k in keys:
                hit = index.by_norm.get(k)
                if hit:
                    return index.pick(hit, code), 1.0 if len(hit) == 1 else 0.95
        return None

    @staticmethod
    def _close(index, probes, accept):
        best, best_score, best_code = None, 0.0, ""
        for key, ws, code in probes:
            if len(key) < 2:
                continue
            for cand in difflib.get_close_matches(key, index.keys, n=5, cutoff=FUZZY_THRESHOLD):
                # a different time-shift number is a different channel
                if _plus(key) != _plus(cand) or not accept(ws, index.words[cand]):
                    continue
                score = difflib.SequenceMatcher(None, key, cand).ratio()
                if score > best_score:
                    best, best_score, best_code = cand, score, code
        if best:
            return index.pick(index.by_norm[best], best_code), round(best_score, 2)
        return None

    def _fuzzy(self, index, probes):
        """Nearly the same name in any guide: word by word (see _same_words)."""
        return self._close(index, probes, _same_words)

    def _loose(self, index, probes):
        """Nearly the same name in the list's own guide: a few candidates
        only, so letters are compared as a whole."""
        return self._close(index, probes, lambda a, b: True)


def _plus(s):
    m = re.search(r"plus(\d)", s)
    return m.group(1) if m else ""


def auto_match(channels, xmltv_channels, overwrite=False, own=None):
    """Fill ``xmltv_id`` of IPTV channels. Returns (matched, unmatched) counts.

    Channels the user matched by hand (``xmltv_manual``) are left alone, and
    so are existing matches unless *overwrite* is set. *own*: see Matcher.
    """
    m = Matcher(xmltv_channels, own)
    matched = unmatched = 0
    for c in channels:
        # Tvheadend channels take the guide of their server (lindvb.tvheadend)
        if not c.is_iptv or c.xmltv_manual or c.tvh_server:
            continue
        if c.xmltv_id and c.xmltv_id in m.channels and not overwrite:
            matched += 1
            continue
        cid, _method, _score = m.match(c.name, c.tvg_id, c.tvg_name, c.root)
        c.xmltv_id = cid or ""
        if cid:
            matched += 1
        else:
            unmatched += 1
    return matched, unmatched


def rematch(infos, xmltv_channels, lost, own=None):
    """The IPTV channels whose guide channel went away (a removed XMLTV
    source): {channel key: new xmltv id or ""} for those of *infos* (from
    channel_infos()) matched to an id in *lost*. Only they are compared
    again: the guide only got smaller, so channels without a guide before
    find none now either, and comparing those (thousands, fuzzy) is what
    made removing a guide take minutes."""
    lost = set(lost)
    todo = [i for i in infos if i[4] and i[4] in lost]
    if not todo:
        return {}
    m = Matcher(xmltv_channels, own) if xmltv_channels else None
    out, pace = {}, [time.monotonic()]
    for info in todo:
        key, name, tvg_id, tvg_name = info[:4]
        cid = m.match(name, tvg_id, tvg_name, _root(info))[0] if m else None
        out[key] = cid or ""
        _breathe(pace)
    return out


def save_channels(xmltv_channels):
    CHANNELS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    CHANNELS_CACHE.write_text(json.dumps(xmltv_channels))


def load_channels():
    try:
        data = json.loads(CHANNELS_CACHE.read_text())
        return {str(k): list(v) for k, v in data.items()}
    except (OSError, ValueError, AttributeError):
        return {}


# -- matching in the background ---------------------------------------------------

NOMATCH_CACHE = CACHE_DIR / "xmltv_nomatch.json"


def _entries(xmltv_channels):
    """Each guide channel as one string, its id with its names: a channel
    that is new or got other names gives a new string."""
    return {"\1".join([cid] + list(names)) for cid, names in xmltv_channels.items()}


def _breathe(state, every=0.02, pause=0.005):
    """Pause the matching thread for *pause* seconds after *every* seconds of
    work. Fuzzy matching is pure Python and holds the GIL: without the pause
    the window waited for it (the watchdog saw minutes of "not responding"
    while a guide loaded)."""
    now = time.monotonic()
    if now - state[0] >= every:
        time.sleep(pause)
        state[0] = time.monotonic()


def channel_infos(channels):
    """What match_all() needs of the IPTV channels, read on the main loop:
    [(key, name, tvg_id, tvg_name, xmltv_id, root)] without hand-made
    matches and Tvheadend channels; *root* is the channel group of the IPTV
    list the channel came from."""
    return [(c.key, c.name, c.tvg_id, c.tvg_name, c.xmltv_id, c.root) for c in channels
            if c.is_iptv and not c.xmltv_manual and not c.tvh_server]


def _root(info):
    return info[5] if len(info) > 5 else ""


# the matching rules: a cache made with other rules (or other links between
# guides and IPTV lists) is not used, and the automatic matches are checked
# again once
RULES = 2


def _links_signature(own):
    import hashlib
    h = hashlib.sha256()
    for root in sorted(own or {}):
        h.update(root.encode("utf-8", "replace") + b"\0")
        h.update("\1".join(sorted(own[root])).encode("utf-8", "replace") + b"\0")
    return h.hexdigest()


def match_all(infos, xmltv_channels, overwrite=False, cache_path=None, own=None, pause=True):
    """auto_match() for a background thread: *infos* from channel_infos(),
    *own* see Matcher, *pause*: see _breathe. Returns ({channel key: xmltv id or ""}, matched,
    unmatched).

    Channels that found no guide channel are remembered together with the
    guide channels they were compared with. The next time they are only
    compared with the guide channels that came since: one that matched none
    of the old ones still matches none of them. Loading a guide again or
    adding one no longer compares thousands of channels with every guide
    channel (fuzzy, slow). When the matching rules or the links between
    guides and IPTV lists changed, every automatic match is checked again."""
    path = cache_path or NOMATCH_CACHE
    entries = _entries(xmltv_channels)
    links = _links_signature(own)
    try:
        cache = json.loads(path.read_text())
        if cache.get("rules") == RULES and cache.get("links") == links:
            missed = set(cache.get("none", []))
            seen = set(cache.get("seen", []))
        else:
            missed, seen, overwrite = set(), set(), True
    except (OSError, ValueError, AttributeError, TypeError):
        missed, seen = set(), set()
    m = Matcher(xmltv_channels, own)
    added = None                        # Matcher of the guide channels new since then
    out, matched, unmatched, still = {}, 0, 0, set()
    pace = [time.monotonic()]
    for info in infos:
        key, name, tvg_id, tvg_name, xmltv_id = info[:5]
        root = _root(info)
        if xmltv_id and xmltv_id in m.channels and not overwrite:
            matched += 1
            continue
        probe = "\1".join((name or "", tvg_id or "", tvg_name or "", root or ""))
        if probe in missed:
            if added is None:
                fresh = {e.split("\1")[0]: e.split("\1")[1:] for e in entries - seen}
                added = Matcher(fresh, {r: set(c) & set(fresh) for r, c in (own or {}).items()})
            cid = added.match(name, tvg_id, tvg_name, root)[0] if added.channels else None
        else:
            cid = m.match(name, tvg_id, tvg_name, root)[0]
        if pause:
            _breathe(pace)
        if cid:
            matched += 1
        else:
            unmatched += 1
            still.add(probe)
        if (cid or "") != (xmltv_id or ""):
            out[key] = cid or ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"rules": RULES, "links": links, "seen": sorted(entries),
                                   "none": sorted(still)}))
        os.replace(tmp, path)
    except OSError:
        pass
    return out, matched, unmatched


def match_apart(infos, xmltv_channels, own=None):
    """match_all() in a separate Python process, for a background thread:
    comparing 12,000 channels with a big guide takes minutes of pure Python.
    In a thread of LinDVB every call of the main loop into GTK waited for that
    thread to let go of the interpreter lock, so the window hardly answered as
    long as it ran. Falls back to match_all() where no process can be started
    or when it fails."""
    from .epgreader import command
    cmd, env = command("lindvb.xmltvmatch")
    if cmd is not None:
        try:
            out = subprocess.run(cmd, input=pickle.dumps((infos, xmltv_channels, own)),
                                 stdout=subprocess.PIPE, env=env, check=True,
                                 cwd=env["PYTHONPATH"].split(os.pathsep)[0]).stdout
            return pickle.loads(out)
        except (OSError, ValueError, EOFError, subprocess.SubprocessError,
                pickle.UnpicklingError) as e:
            from . import debuglog
            debuglog.write("EPG", f"matching process failed ({e}); matching in LinDVB")
    return match_all(infos, xmltv_channels, own=own)


def main():
    """The process of match_apart(): the arguments come in as a pickle, the
    result goes out as one."""
    from .epg import lower_priority
    lower_priority()
    parent = os.getppid()

    def follow():                       # LinDVB ended: nobody wants the result
        while os.getppid() == parent:
            time.sleep(1)
        os._exit(0)
    args = pickle.load(sys.stdin.buffer)
    threading.Thread(target=follow, daemon=True).start()
    infos, guide, own = args
    sys.stdout.buffer.write(pickle.dumps(match_all(infos, guide, own=own, pause=False)))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
