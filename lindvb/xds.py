# SPDX-License-Identifier: GPL-2.0-or-later
"""XDS programme data of CEA-608 (field 2 of line 21, US and Canadian TV).

What teletext is in Europe, XDS (Extended Data Services, CEA-608-E section 9)
is on American channels, in a much smaller way: the title, length and type of
the programme, its rating (V-chip), a short description, the network and
call letters, and the time of day. It rides in field 2 of the line 21 data,
which ATSC carries as CEA-608 inside the CEA-708 caption data of the video,
and so do the US IPTV streams that keep their captions.

A packet: a start pair (class, type), data pairs, the end pair (0x0F,
checksum); the 7-bit sum of all its bytes is 0. Captions in field 2 may
interrupt it; a continue pair (class + 1, type) picks it up again.

No GStreamer or GTK in here, so it can be tested on its own.
"""

import calendar
import threading
import time
from dataclasses import dataclass, field

_CC_VALID = 0x04
_CC_TYPE = 0x03

CURRENT, FUTURE, CHANNEL, MISC = 0x01, 0x03, 0x05, 0x07
END = 0x0F

GENRES = (
    "Education", "Entertainment", "Movie", "News", "Religious", "Sports", "Other", "Action",
    "Advertisement", "Animated", "Anthology", "Automobile", "Awards", "Baseball", "Basketball",
    "Bulletin", "Business", "Classical", "College", "Combat", "Comedy", "Commentary", "Concert",
    "Consumer", "Contemporary", "Crime", "Dance", "Documentary", "Drama", "Elementary",
    "Erotica", "Exercise", "Fantasy", "Farm", "Fashion", "Fiction", "Food", "Football",
    "Foreign", "Fund Raiser", "Game/Quiz", "Garden", "Golf", "Government", "Health",
    "High School", "History", "Hobby", "Hockey", "Home", "Horror", "Information",
    "Instruction", "International", "Interview", "Language", "Legal", "Live", "Local", "Math",
    "Medical", "Meeting", "Military", "Miniseries", "Music", "Mystery", "National", "Nature",
    "Police", "Politics", "Premiere", "Prerecorded", "Product", "Professional", "Public",
    "Racing", "Reading", "Repair", "Repeat", "Review", "Romance", "Science", "Series",
    "Service", "Shopping", "Soap Opera", "Special", "Suspense", "Talk", "Technical", "Tennis",
    "Travel", "Variety", "Video", "Weather", "Western")

MPAA = ("N/A", "G", "PG", "PG-13", "R", "NC-17", "X", "Not Rated")
US_TV = ("", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA", "")
CA_EN = ("Exempt", "C", "C8+", "G", "PG", "14+", "18+", "")
CA_FR = ("Exemptée", "G", "8 ans +", "13 ans +", "16 ans +", "18 ans +", "", "")


def rating(b1, b2):
    """The content advisory (type 0x05) as text, "" when there is none."""
    system = (b1 >> 3) & 3
    if system in (0, 2):
        r = MPAA[b1 & 7]
        return "" if r == "N/A" else f"MPAA {r}"
    if system == 1:
        r = US_TV[b2 & 7]
        if not r:
            return ""
        flags = ""
        if r == "TV-Y7":
            flags = "FV" if b2 & 0x20 else ""
        else:
            flags = "".join(f for f, bit in (("D", b1 & 0x20), ("L", b2 & 0x08),
                                             ("S", b2 & 0x10), ("V", b2 & 0x20)) if bit)
        return r + (f"-{flags}" if flags else "")
    table = CA_FR if b2 & 0x08 else CA_EN
    return table[b1 & 7]


def _text(data):
    return bytes(c for c in data if c >= 0x20).decode("latin-1").strip()


@dataclass
class XdsInfo:
    """What XDS told so far about the channel and its programme."""
    title: str = ""
    length: int = 0                 # seconds, 0: not sent
    elapsed: int = 0                # seconds of it that went by
    elapsed_at: float = 0.0         # when elapsed was sent (time.time())
    start: int = 0                  # programme start (unix time, UTC), 0: not sent
    genres: list = field(default_factory=list)
    rating: str = ""
    description: list = field(default_factory=list)       # up to 8 rows
    next_title: str = ""
    network: str = ""
    call_letters: str = ""
    channel: int = 0                # the station's broadcast channel number
    clock: int = 0                  # time of day sent (unix time, UTC)
    packets: int = 0                # whole packets with a good checksum

    def started(self, now=None):
        """Programme start: from the elapsed time, else from the programme
        identification, else 0."""
        if self.length and self.elapsed_at:
            return int(self.elapsed_at - self.elapsed)
        return self.start

    def summary(self):
        """{name: value} of what was received, for the channel analysis."""
        out = {}
        for k in ("title", "rating", "next_title", "network", "call_letters"):
            if getattr(self, k):
                out[k] = getattr(self, k)
        if self.genres:
            out["genres"] = ", ".join(self.genres)
        if self.length:
            out["length"] = self.length
        if self.description:
            out["description"] = " ".join(self.description)
        if self.channel:
            out["channel"] = self.channel
        return out


class XdsDecoder:
    """Collects XDS packets from caption data (lindvb.captions formats)."""

    def __init__(self, clock=time.time):
        self.info = XdsInfo()
        self.lock = threading.Lock()
        self._clock = clock
        self._open = {}                 # (class, type) -> bytearray of the packet so far
        self._current = None            # the (class, type) receiving data, None: captions
        self.changed = False            # set when a packet changed the info

    def feed(self, data, fmt="cc_data"):
        """One buffer of the caption pad: cc_data triplets, s334-1a
        triplets, or raw 608 pairs (field 1 only: no XDS)."""
        if fmt == "raw":
            return
        for i in range(0, len(data) - 2, 3):
            b0, b1, b2 = data[i], data[i + 1], data[i + 2]
            if fmt == "s334-1a":
                if not b0 & 0x80:
                    self.pair(b1, b2)
            elif b0 & _CC_VALID and b0 & _CC_TYPE == 1:
                self.pair(b1, b2)

    def pair(self, b1, b2):
        """One byte pair of field 2 (parity bits are dropped)."""
        c1, c2 = b1 & 0x7F, b2 & 0x7F
        if not c1 and not c2:
            return
        if 0x01 <= c1 <= 0x0E:
            key = ((c1 - 1) | 1, c2)                    # the start code of its class
            if c1 & 1:                                  # start: a new packet
                self._open[key] = bytearray([c1, c2])
            elif key not in self._open:                 # continue of a packet we missed
                self._current = None
                return
            self._current = key
        elif c1 == END:
            key = self._current
            self._current = None
            if key is None or key not in self._open:
                return
            packet = self._open.pop(key) + bytes([c1, c2])
            if sum(packet) & 0x7F == 0:
                self._packet(packet[0], packet[1], bytes(packet[2:-2]))
        elif 0x10 <= c1 <= 0x1F:                        # caption command: XDS waits
            self._current = None
        elif self._current is not None:
            buf = self._open[self._current]
            if len(buf) > 40:                           # no packet is that long
                del self._open[self._current]
                self._current = None
            else:
                buf += bytes([c1, c2])

    def _packet(self, cls, kind, data):
        with self.lock:
            info = self.info
            info.packets += 1
            before = (info.title, info.length, info.rating, info.network, info.call_letters,
                      tuple(info.genres), tuple(info.description), info.next_title)
            if cls == CURRENT:
                self._programme(info, kind, data)
            elif cls == FUTURE and kind == 0x03:
                info.next_title = _text(data)
            elif cls == CHANNEL:
                if kind == 0x01:
                    info.network = _text(data)
                elif kind == 0x02 and len(data) >= 4:
                    info.call_letters = _text(data[:4])
                    if len(data) >= 6 and bytes(data[4:6]).isdigit():
                        info.channel = int(bytes(data[4:6]))
            elif cls == MISC and kind == 0x01 and len(data) >= 6:
                info.clock = _date(data[3] & 0x0F, data[2] & 0x1F, data[1] & 0x1F,
                                   data[0] & 0x3F, 1990 + (data[5] & 0x3F))
            after = (info.title, info.length, info.rating, info.network, info.call_letters,
                     tuple(info.genres), tuple(info.description), info.next_title)
            if after != before:
                self.changed = True

    def _programme(self, info, kind, data):
        if kind == 0x01 and len(data) >= 4:                 # programme identification
            minute, hour, day, month = (data[0] & 0x3F, data[1] & 0x1F, data[2] & 0x1F,
                                        data[3] & 0x0F)
            year = time.gmtime(self._clock()).tm_year
            info.start = _date(month, day, hour, minute, year)
        elif kind == 0x02 and len(data) >= 2:               # length, time in show
            new_length = ((data[1] & 0x3F) * 60 + (data[0] & 0x3F)) * 60
            info.length = new_length
            if len(data) >= 4:
                info.elapsed = ((data[3] & 0x3F) * 60 + (data[2] & 0x3F)) * 60
                if len(data) >= 5:
                    info.elapsed += data[4] & 0x3F
                info.elapsed_at = self._clock()
        elif kind == 0x03:                                  # programme name
            title = _text(data)
            if title != info.title:
                # another programme: what was said of the old one goes
                info.genres, info.rating, info.description = [], "", []
                info.length = info.elapsed = 0
                info.elapsed_at = 0.0
                info.title = title
        elif kind == 0x04:                                  # programme type
            info.genres = [GENRES[c - 0x20] for c in data if 0x20 <= c <= 0x7F]
        elif kind == 0x05 and len(data) >= 2:               # content advisory
            info.rating = rating(data[0], data[1])
        elif 0x10 <= kind <= 0x17:                          # description rows
            row = kind - 0x10
            rows = info.description + [""] * (row + 1 - len(info.description))
            rows[row] = _text(data)
            while rows and not rows[-1]:
                rows.pop()
            info.description = rows

    def snapshot(self):
        """A copy of what was received so far."""
        with self.lock:
            i = self.info
            return XdsInfo(**{**i.__dict__, "genres": list(i.genres),
                              "description": list(i.description)})

    def take_changed(self):
        """True once after a packet changed the programme or channel data."""
        with self.lock:
            changed, self.changed = self.changed, False
            return changed


def _date(month, day, hour, minute, year):
    if not 1 <= month <= 12 or not 1 <= day <= 31 or hour > 23 or minute > 59:
        return 0
    try:
        return calendar.timegm((year, month, day, hour, minute, 0, 0, 0, 0))
    except (ValueError, OverflowError):
        return 0


def event(info, now=None):
    """An lindvb.epg.Event of the programme XDS describes (for the OSD on a
    channel without a guide), None without a title."""
    from .epg import Event
    if not info.title:
        return None
    now = time.time() if now is None else now
    start = info.started() or int(now)
    duration = info.length if info.length else 0
    if duration and start + duration < now:        # the old programme ran out
        return None
    ratings = []
    if info.rating:
        from .descriptors.ratings import label_age
        label = info.rating.removeprefix("MPAA ")
        country = "CAN" if info.rating in CA_EN + CA_FR else "USA"
        ratings = [[country, label_age(label), label]]
    return Event(start=start, duration=duration, title=info.title,
                 description="\n".join(info.description),
                 genre=", ".join(info.genres), categories=list(info.genres), ratings=ratings)
