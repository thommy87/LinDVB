# SPDX-License-Identifier: GPL-2.0-or-later
"""What is playing on a radio channel: RDS RadioText, song parsing, covers, logos.

* DVB radio (ARD and many others on satellite and cable) carries RDS in the
  ancillary data at the end of each MPEG audio PES packet, stored back to front
  and closed by ``<length> 0xFD``. The bytes form UECP frames (``0xFE`` …
  ``0xFF``); message code ``0x0A`` is the RadioText, e.g. "Artist - Title".
  RadioText+ (message ``0x46``, ODA ``0x4BD7``) marks which part of it is
  the artist and which the title.
* Internet radio sends the song as ICY ``StreamTitle``, which GStreamer turns
  into a title tag ("Artist - Title").
* Album covers come from the file's tags, or are looked up online (iTunes
  Search API) when the user allows it.
* Station logos are image files named after the channel in a logo folder,
  as DVBViewer keeps them.

No GTK in here, so it can be tested on its own.
"""

import hashlib
import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

# EBU RDS character set (EN 50067 annex E), bytes 0x80..0xFE
_RDS_HIGH = ("áàéèíìóòúùÑÇŞß¡Ĳ"
             "âäêëîïôöûüñçşğıĳ"
             "ªα©‰Ğěňőπ€£$←↑→↓"
             "º¹²³±İńűµ¿÷°¼½¾§"
             "ÁÀÉÈÍÌÓÒÚÙŘČŠŽĐĿ"
             "ÂÄÊËÎÏÔÖÛÜřčšžđŀ"
             "ÃÅÆŒŷÝÕØÞŊŔĆŚŹŦð"
             "ãåæœŵýõøþŋŕćśźŧ ")

UECP_START, UECP_STOP, UECP_STUFF = 0xFE, 0xFF, 0xFD
MEC_RADIOTEXT = 0x0A
_MAX_FRAME = 263            # 255 message + ADD/SQC/MFL + CRC + start/stop


def rds_to_str(data):
    """Decode RDS text bytes to a str."""
    out = []
    for b in data:
        if b in (0x0D, 0x00):           # end of text
            break
        if b < 0x20:
            continue
        out.append(chr(b) if b < 0x80 else (_RDS_HIGH[b - 0x80] if b - 0x80 < len(_RDS_HIGH)
                                             else " "))
    return " ".join("".join(out).split())


# RadioText+ (RT+, IEC 62106 / the RDS Forum's RT+ specification): an RDS
# open data application that marks parts of the RadioText as artist, title
# and so on. UECP carries it as ODA data (message 0x46) with the
# application id 0x4BD7.
MEC_ODA_DATA = 0x46
RTPLUS_AID = 0x4BD7
# content types of RT+ that make up the song
RTP_TITLE, RTP_ALBUM, RTP_ARTIST, RTP_BAND = 1, 2, 4, 9


def rtplus_tags(frame):
    """(item running, item toggle, [(content type, start, length - 1)] * 2)
    of a UECP ODA frame of RT+, or None. *frame* is the unstuffed frame: 0
    start, 1-2 ADD, 3 SQC, 4 MFL, 5 MEC, 6 MEL (8), 7-8 AID, 9 configuration,
    10 the last five bits of group block B, 11-12 block C, 13-14 block D (the
    layout Kodi's RDS decoder reads, VideoPlayerRadioRDS.cpp)."""
    if len(frame) < 15 or frame[6] != 8 or frame[5] != MEC_ODA_DATA or \
            (frame[7] << 8 | frame[8]) != RTPLUS_AID:
        return None
    b, c1, c2, d1, d2 = frame[10:15]
    tag1 = (((b & 0x07) << 3) | (c1 >> 5), ((c1 & 0x1F) << 1) | (c2 >> 7), (c2 >> 1) & 0x3F)
    tag2 = (((c2 & 0x01) << 5) | (d1 >> 3), ((d1 & 0x07) << 3) | (d2 >> 5), d2 & 0x1F)
    return bool(b & 0x08), bool(b & 0x10), [tag1, tag2]


def rtplus_song(raw, tags):
    """{"artist", "title", "album"} that the RT+ *tags* mark in the
    RadioText (*raw*: its bytes, which the positions count in)."""
    song = {}
    names = {RTP_TITLE: "title", RTP_ALBUM: "album", RTP_ARTIST: "artist", RTP_BAND: "artist"}
    for kind, start, extra in tags:         # the length without the first character
        name = names.get(kind)
        if not name or start >= len(raw) or name in song:
            continue
        part = rds_to_str(raw[start:start + extra + 1])
        if part:
            song[name] = part
    return song


class RadioTextDecoder:
    """Collects UECP frames from the RDS bytes at the end of MPEG audio PES
    packets: the RadioText, and the RT+ tags that mark artist and title in
    it."""

    def __init__(self):
        self.text = ""
        self.song = {}                  # artist, title, album from RT+
        self._raw = b""                 # the RadioText's bytes (RT+ counts in them)
        self._tags = None               # rtplus_tags of the last frame for this text
        self._item = {}                 # the parts of the song known so far
        self._toggle = None             # its item toggle bit: flips with the next song
        self._untagged = 0              # RadioTexts since the last RT+ frame
        self._buf = None
        self._stuffed = False

    def feed_tail(self, tail):
        """``tail``: the last bytes of a PES payload (or all of it).
        Returns the RadioText when a new one is complete, else None."""
        new = self.feed(tail)
        return new.get("radiotext") if new else None

    def feed(self, tail):
        """Like feed_tail, but returns what changed as player metadata:
        "radiotext", and with RT+ "artist", "title" and "album" ("" when
        the station marks no song now). None when nothing changed."""
        if len(tail) < 3 or tail[-1] != UECP_STUFF:
            return None
        n = tail[-2]
        if n == 0 or n > len(tail) - 2:
            return None
        out = {}
        for val in reversed(tail[-2 - n:-2]):
            frame = self._byte(val)
            if frame is not None:
                out.update(self._frame(frame))
        return out or None

    def _frame(self, buf):
        out = {}
        if buf[5] == MEC_RADIOTEXT:
            if len(buf) <= 10:
                return out
            # 0 start, 1-2 ADD, 3 SQC, 4 MFL, 5 MEC, 6 DSN, 7 PSN, 8 MEL, 9 flags, 10.. text
            length = buf[8] - 1
            raw = bytes(buf[10:min(10 + length, len(buf) - 3)])
            text = rds_to_str(raw)
            if text and text != self.text:
                self.text, self._raw = text, raw
                out["radiotext"] = text
                # RT+ positions count in the text they came with: wait for
                # the tags of the new one (the station sends them right after)
                self._tags = None
                self._untagged += 1
                if self.song and self._untagged > 2:
                    out.update(self._set_song({}))      # RT+ is no longer sent
            return out
        tags = rtplus_tags(buf)
        if tags is None:
            return out
        self._untagged = 0
        if tags != self._tags and self._raw:
            self._tags = tags
            out.update(self._set_song(self._item_of(*tags)))
        return out

    def _item_of(self, running, toggle, tags):
        """The song as RT+ describes it: an item lasts while it is running
        and its toggle bit stays, also over texts that do not name it."""
        if not running:
            return {}
        new = rtplus_song(self._raw, tags)
        old = self._item if toggle == self._toggle else {}
        self._toggle = toggle
        if new.get("title", old.get("title")) != old.get("title"):
            old = {}
        return {**old, **new}

    def _set_song(self, item):
        """Take over *item*; returns the metadata that changed with it."""
        self._item = item
        song = {k: item.get(k, "") for k in ("artist", "title", "album")} \
            if item.get("title") else {}
        if song == self.song:
            return {}
        self.song = song
        # no song (news, talk): the RadioText alone again
        return song or {"artist": "", "title": "", "album": ""}

    def _byte(self, val):
        """The next byte; returns the unstuffed frame once it is complete."""
        if val == UECP_START:
            self._buf, self._stuffed = [], False
        buf = self._buf
        if buf is None:
            return None
        if self._stuffed:
            self._stuffed = False
            mapped = {0: 0xFD, 1: 0xFE, 2: 0xFF}.get(val)
            if mapped is not None:
                buf[-1] = mapped
            else:
                buf.append(val)
        else:
            buf.append(val)
            if val == UECP_STUFF and len(buf) > 1:
                self._stuffed = True
        # byte 5 is the message element code: RadioText and RT+ are wanted
        if len(buf) == 6 and buf[5] not in (MEC_RADIOTEXT, MEC_ODA_DATA):
            self._buf = None
            return None
        if len(buf) > _MAX_FRAME:
            self._buf = None
            return None
        if val == UECP_STOP and not self._stuffed and len(buf) > 10:
            self._buf = None
            return buf
        return None


def ancillary_tail(size, extract):
    """Read just the RDS bytes at the end of a buffer of ``size`` bytes.
    ``extract(offset, n)`` returns ``n`` bytes from ``offset``."""
    if size < 3:
        return None
    end = extract(size - 2, 2)
    if len(end) != 2 or end[1] != UECP_STUFF or end[0] == 0 or end[0] > size - 2:
        return None
    return extract(size - 2 - end[0], end[0] + 2)


# ---------------------------------------------------------------- song parsing

_PREFIX = re.compile(r"^\s*(?:now playing|now on air|on air|jetzt läuft|jetzt|gerade läuft|"
                     r"sie hören|ihr hört|du hörst|aktuell|nowplaying|playing)\s*[:\-–]?\s*",
                     re.IGNORECASE)
_SEPARATORS = (" - ", " – ", " — ", " / ", " | ")


def split_song(text):
    """'Artist - Title' (or 'Title von/by Artist') -> (artist, title).
    Text that is no song comes back as ("", text)."""
    t = " ".join((text or "").split())
    t = _PREFIX.sub("", t)
    if not t:
        return "", ""
    for sep in _SEPARATORS:
        if sep in t:
            a, b = t.split(sep, 1)
            if a.strip() and b.strip():
                return a.strip(), b.strip()
    m = re.match(r"^(.+?)\s+(?:von|by)\s+(.+)$", t)
    if m:
        return m.group(2).strip(), m.group(1).strip()
    return "", t


def song_from(meta):
    """Combine player metadata into the song shown over the visualisation.

    ``meta`` keys (all optional): title, artist, album, year, track, radiotext,
    organization. Returns a dict with artist, title, album, year, track."""
    artist = (meta.get("artist") or "").strip()
    title = (meta.get("title") or "").strip()
    if title and not artist:
        artist, title = split_song(title)
    if not title and meta.get("radiotext"):
        artist, title = split_song(meta["radiotext"])
    return {"artist": artist, "title": title, "album": (meta.get("album") or "").strip(),
            "year": str(meta.get("year") or ""), "track": meta.get("track") or 0}


# ---------------------------------------------------------------- online cover lookup

ITUNES_SEARCH = "https://itunes.apple.com/search"
USER_AGENT = "LinDVB (https://github.com/thommy87/lindvb)"


def _simple(s):
    return re.sub(r"[^0-9a-z]+", "", (s or "").casefold())


def pick_itunes_result(results, artist, title):
    """Best search hit for artist and title, or None."""
    want_a, want_t = _simple(artist), _simple(title)
    best, best_score = None, 0
    for r in results:
        a, t = _simple(r.get("artistName")), _simple(r.get("trackName"))
        score = 0
        if a and want_a and (a == want_a or a in want_a or want_a in a):
            score += 2
        if t and want_t and (t == want_t or t.startswith(want_t) or want_t.startswith(t)):
            score += 1
        if score > best_score and score >= 2 and r.get("artworkUrl100"):
            best, best_score = r, score
    if best is None:
        return None
    return {"album": best.get("collectionName") or "",
            "year": (best.get("releaseDate") or "")[:4],
            "track": best.get("trackNumber") or 0,
            "artwork": best["artworkUrl100"].replace("100x100bb", "600x600bb")}


def _get(url, timeout=6, limit=5 * 1024 * 1024):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(limit)


def lookup_cover(artist, title, cache_dir=None):
    """Album, year and cover image (bytes) for a song, or None.
    Results (also misses) are kept in ``cache_dir``."""
    if not artist or not title:
        return None
    key = hashlib.sha1(f"{_simple(artist)}|{_simple(title)}".encode(), usedforsecurity=False).hexdigest()
    meta_file = img_file = None
    if cache_dir:
        cache_dir = Path(cache_dir)
        meta_file, img_file = cache_dir / f"{key}.json", cache_dir / f"{key}.img"
        try:
            info = json.loads(meta_file.read_text())
            if not info:
                return None
            info["image"] = img_file.read_bytes() if img_file.exists() else None
            return info
        except (OSError, ValueError):
            pass
    q = urllib.parse.urlencode({"term": f"{artist} {title}", "media": "music",
                                "entity": "song", "limit": 10})
    data = json.loads(_get(f"{ITUNES_SEARCH}?{q}"))
    info = pick_itunes_result(data.get("results", []), artist, title)
    image = _get(info["artwork"]) if info else None
    if meta_file:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            meta_file.write_text(json.dumps(info or {}))
            if image:
                img_file.write_bytes(image)
        except OSError:
            pass
    if info:
        info["image"] = image
    return info


# ---------------------------------------------------------------- station logos

LOGO_EXTS = (".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif")


def logo_names(name):
    """File stems a logo for channel ``name`` may have."""
    base = (name or "").strip()
    if not base:
        return []
    safe = re.sub(r'[\\/:*?"<>|]', "_", base)
    stems = [base, safe, safe.replace(" ", "_"), safe.replace(" ", ""),
             re.sub(r"\s+(HD|SD|UHD)$", "", safe, flags=re.IGNORECASE)]
    out = []
    for s in stems:
        if s and s.casefold() not in out:
            out.append(s.casefold())
    return out


def find_logo(name, folders):
    """Path of the logo for channel ``name`` in one of ``folders``, or None."""
    stems = logo_names(name)
    if not stems:
        return None
    for folder in folders:
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        index = {}
        for e in entries:
            stem, ext = os.path.splitext(e)
            if ext.lower() in LOGO_EXTS:
                index.setdefault(stem.casefold(), e)
        for s in stems:
            if s in index:
                return os.path.join(folder, index[s])
    return None


def content_box(data, width, height, rowstride, channels, tolerance=24, margin=0.04):
    """Bounding box (x, y, w, h) of a logo inside its plain border.

    Many DVB-I logos are 16:9 boards with the logo in the middle; cut away
    the border (transparent, or the colour of the top-left corner) so the
    logo fills the small space in the channel list. *data* holds the pixels
    (RGB or RGBA, 8 bit) as a GdkPixbuf gives them."""
    if width <= 0 or height <= 0:
        return 0, 0, width, height
    bg = data[0:channels]
    transparent = channels == 4 and bg[3] < 16

    def is_content(o):
        if channels == 4 and data[o + 3] < 16:
            return False
        if transparent:
            return True
        return max(abs(data[o + i] - bg[i]) for i in range(3)) > tolerance

    x0, y0, x1, y1 = width, height, -1, -1
    step = max(1, min(width, height) // 160)          # enough for logo-sized images
    for y in range(0, height, step):
        row = y * rowstride
        for x in range(0, width, step):
            if is_content(row + x * channels):
                x0, x1 = min(x0, x), max(x1, x)
                y0, y1 = min(y0, y), max(y1, y)
    if x1 < 0:
        return 0, 0, width, height
    pad = int(max(x1 - x0, y1 - y0) * margin) + step
    x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
    x1, y1 = min(width - 1, x1 + pad), min(height - 1, y1 + pad)
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1
