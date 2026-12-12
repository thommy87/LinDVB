# SPDX-License-Identifier: GPL-2.0-or-later
"""ATSC programme guide (PSIP): VCT, EIT, ETT and STT.

ATSC (USA, Canada, Mexico, South Korea) carries its guide differently from
DVB: the virtual channel table (TVCT / CVCT) names each channel with its
major.minor number and a ``source_id``; the event information tables (EIT-0
to EIT-127, three hours each) list the programmes of a source with GPS start
times, and the extended text tables (ETT) carry the descriptions. The PIDs
come from the master guide table (MGT), which GStreamer's tsparse follows
itself. Events come out under the same "tsid:program_number" key as DVB EIT,
so the guide, timers and the info bar work unchanged.

The tables are read from the raw section bytes: reading the table lists of
GstMpegts' ATSC structures from Python frees them twice (a binding bug).
"""

import struct

from .epg import Event

GPS_EPOCH = 315964800          # 1980-01-06 00:00:00 UTC in unix time
DEFAULT_LEAP_SECONDS = 18      # GPS - UTC since 2017, until the STT tells

TVCT, CVCT, EIT, ETT, STT = 0xC8, 0xC9, 0xCB, 0xCC, 0xCD


def gps_to_unix(gps_seconds, leap=DEFAULT_LEAP_SECONDS):
    return int(gps_seconds) + GPS_EPOCH - int(leap)


def etm_id(source_id, event_id):
    """ETM id of an event's extended text (ATSC A/65, 6.6.1)."""
    return (source_id << 16) | (event_id << 2) | 0x2


def _segment_text(compression, mode, raw):
    if compression != 0:
        return ""            # Huffman coded (A/65 Annex C): not supported
    if mode == 0x3F:
        return raw.decode("utf-16-be", "replace")
    if mode <= 0x33:          # one Unicode page: (mode << 8) | byte
        return "".join(chr((mode << 8) | b) for b in raw)
    return ""


def read_multiple_string(data, pos=0):
    """Parse a multiple_string_structure: ([(language, text)], next position)."""
    out = []
    n = data[pos]
    pos += 1
    for _ in range(n):
        lang = data[pos:pos + 3].decode("latin-1").strip("\0 ").lower()
        segs = data[pos + 3]
        pos += 4
        text = ""
        for _ in range(segs):
            compression, mode, nbytes = data[pos], data[pos + 1], data[pos + 2]
            text += _segment_text(compression, mode, data[pos + 3:pos + 3 + nbytes])
            pos += 3 + nbytes
        if text:
            out.append((lang, text))
    return out, pos


def pick_text(texts, language=""):
    """The preferred language, else English, else the first text."""
    for want in (language.lower(), "eng"):
        for lang, text in texts:
            if want and lang == want:
                return text
    return texts[0][1] if texts else ""


# A/65 descriptors of an EIT event
AC3_AUDIO = 0x81
CAPTION_SERVICE = 0x86
CONTENT_ADVISORY = 0x87
GENRE = 0xAB

# the genre categories of A/65 table 6.20 (the same as EIA-608 XDS) from
# 0x20; the guide's genre, and whether it is live, a premiere or a repeat
GENRE_NAMES = (
    "Education", "Entertainment", "Movie", "News", "Religious", "Sports", "Other", "Action",
    "Advertisement", "Animated", "Anthology", "Automobile", "Awards", "Baseball", "Basketball",
    "Bulletin", "Business", "Classical", "College", "Combat", "Comedy", "Commentary", "Concert",
    "Consumer", "Contemporary", "Crime", "Dance", "Documentary", "Drama", "Elementary",
    "Erotica", "Exercise", "Fantasy", "Farm", "Fashion", "Fiction", "Food", "Football",
    "Foreign", "Fund Raiser", "Game/Quiz", "Garden", "Golf", "Government", "Health",
    "High School", "History", "Hobby", "Hockey", "Home", "Horror", "Information", "Instruction",
    "International", "Interview", "Language", "Legal", "Live", "Local", "Math", "Medical",
    "Meeting", "Military", "Miniseries", "Music", "Mystery", "National", "Nature", "Police",
    "Politics", "Premiere", "Prerecorded", "Product", "Professional", "Public", "Racing",
    "Reading", "Repair", "Repeat", "Review", "Romance", "Science", "Series", "Service",
    "Shopping", "Soap Opera", "Special", "Suspense", "Talk", "Technical", "Tennis", "Travel",
    "Variety", "Video", "Weather", "Western")
_FLAG_GENRES = {"Live", "Premiere", "Prerecorded", "Repeat", "Other"}

# rating region 1 (US, CEA-766): the labels of the dimensions a TV guide prints
# (0 "Entire Audience", 5 "Children", 7 "MPAA") by rating value
US_RATINGS = {
    0: {2: "TV-G", 3: "TV-PG", 4: "TV-14", 5: "TV-MA"},
    5: {1: "TV-Y", 2: "TV-Y7"},
    7: {2: "G", 3: "PG", 4: "PG-13", 5: "R", 6: "NC-17", 7: "X"},
}
RATING_AGES = {"TV-Y7": 7, "TV-14": 14, "TV-MA": 17, "PG-13": 13, "R": 17, "NC-17": 17,
               "X": 18}


def event_details(e, descriptors, language=""):
    """What the descriptors of an EIT event say about the programme, into
    the epg.Event *e*: closed captions, the AC-3 sound, the age rating as
    printed ("TV-PG") and the genre with its live, premiere and repeat flags."""
    from . import progfeatures as pf
    features = set(e.features)
    pos = 0
    while pos + 2 <= len(descriptors):
        tag, size = descriptors[pos], descriptors[pos + 1]
        body = descriptors[pos + 2:pos + 2 + size]
        pos += 2 + size
        if len(body) < size:
            break
        if tag == CAPTION_SERVICE and body and body[0] & 0x1F:
            features.add(pf.SUBTITLES)
        elif tag == AC3_AUDIO and len(body) >= 3:
            channels = (body[2] >> 1) & 0x0F
            features |= {0: {pf.ORIGINAL}, 1: {pf.MONO}, 2: {pf.STEREO}, 8: {pf.MONO},
                         9: {pf.STEREO}}.get(channels, {pf.SURROUND})
        elif tag == CONTENT_ADVISORY:
            try:
                label = _rating_label(body, language)
            except IndexError:
                label = ""
            if label:
                e.rating_label = label
                e.min_age = max(e.min_age, RATING_AGES.get(label, 0))
        elif tag == GENRE and body:
            names = [GENRE_NAMES[g - 0x20] for g in body[1:1 + (body[0] & 0x1F)]
                     if 0x20 <= g < 0x20 + len(GENRE_NAMES)]
            e.live = e.live or "Live" in names
            e.premiere = e.premiere or "Premiere" in names
            e.repeat = e.repeat or "Repeat" in names
            cats = [n for n in names if n not in _FLAG_GENRES]
            if cats:
                e.categories = list(dict.fromkeys(e.categories + cats))
                e.genre = e.genre or cats[0]
    e.features = pf.ordered(features)
    return e


def _rating_label(body, language=""):
    """The rating of a content advisory descriptor: its own text where it
    has one ("TV-PG-V"), else the US label of its values."""
    label = ""
    pos = 1
    for _ in range(body[0] & 0x3F if body else 0):
        if pos + 2 > len(body):
            break
        region, dims = body[pos], body[pos + 1]
        values = {}
        pos += 2
        for _d in range(dims):
            values[body[pos]] = body[pos + 1] & 0x0F
            pos += 2
        text_len = body[pos]
        texts, _end = read_multiple_string(body[pos + 1:pos + 1 + text_len]) if text_len \
            else ([], 0)
        pos += 1 + text_len
        text = pick_text(texts, language).strip()
        if text:
            return text
        if region == 1 and not label:
            for dim in (5, 0, 7):
                label = US_RATINGS[dim].get(values.get(dim, 0), "")
                if label:
                    break
    return label


class AtscGuide:
    """Collects PSIP sections of one transport stream and returns guide events."""

    def __init__(self, language=""):
        self.language = language
        self.leap = DEFAULT_LEAP_SECONDS
        self.sources = {}          # source_id -> (tsid, program_number)
        self.channels = {}         # program_number -> ("major.minor", short name)
        self.pending = {}          # source_id -> {event_id: Event} before the VCT came
        self.events = {}           # (source_id, event_id) -> Event
        self.texts = {}            # etm_id -> description

    def feed(self, section, _GstMpegts=None):
        """A GstMpegts.Section; returns a list of (key, [Event]) (often empty)."""
        try:
            data = section.get_data().get_data()
        except (AttributeError, TypeError):
            return []
        return self.feed_bytes(bytes(data))

    def feed_bytes(self, data):
        """One complete PSIP section (with header and CRC)."""
        if len(data) < 13:
            return []
        table = data[0]
        length = ((data[1] & 0x0F) << 8) | data[2]
        data = data[:3 + length - 4]              # without the CRC
        ext = (data[3] << 8) | data[4]
        try:
            if table in (TVCT, CVCT):
                return self._vct(data, ext)
            if table == STT:
                self.leap = data[13]
                return []
            if table == EIT:
                return self._eit(data, ext)
            if table == ETT:
                return self._ett(data)
        except (IndexError, struct.error):
            pass                                  # a broken section costs nothing
        return []

    def key(self, source_id):
        tsid, program = self.sources[source_id]
        return f"{tsid}:{program}"

    def _vct(self, data, tsid):
        out = []
        n = data[9]
        pos = 10
        for _ in range(n):
            name = data[pos:pos + 14].decode("utf-16-be", "replace").strip("\0 ")
            nums = int.from_bytes(data[pos + 14:pos + 17], "big")
            major, minor = (nums >> 10) & 0x3FF, nums & 0x3FF
            ch_tsid, program, _flags, source_id, desc_len = struct.unpack(
                ">HHHHH", data[pos + 22:pos + 32])
            desc_len &= 0x3FF
            pos += 32 + desc_len
            self.sources[source_id] = (ch_tsid or tsid, program)
            self.channels[program] = (f"{major}.{minor}", name)
            waiting = self.pending.pop(source_id, None)
            if waiting:
                out.append((self.key(source_id), list(waiting.values())))
        return out

    def _eit(self, data, source_id):
        n = data[9]
        pos = 10
        events = []
        for _ in range(n):
            event_id = ((data[pos] & 0x3F) << 8) | data[pos + 1]
            start = struct.unpack(">I", data[pos + 2:pos + 6])[0]
            length = int.from_bytes(data[pos + 6:pos + 9], "big") & 0xFFFFF
            title_len = data[pos + 9]
            titles, _end = read_multiple_string(data, pos + 10) if title_len else ([], 0)
            pos += 10 + title_len
            desc_len = ((data[pos] & 0x0F) << 8) | data[pos + 1]
            descriptors = data[pos + 2:pos + 2 + desc_len]
            pos += 2 + desc_len
            title = pick_text(titles, self.language)
            if not title or not length:
                continue
            e = Event(gps_to_unix(start, self.leap), length, title, event_id=event_id,
                      description=self.texts.get(etm_id(source_id, event_id), ""))
            event_details(e, descriptors, self.language)
            self.events[(source_id, event_id)] = e
            events.append(e)
        if not events:
            return []
        if source_id not in self.sources:
            self.pending.setdefault(source_id, {}).update({e.event_id: e for e in events})
            return []
        return [(self.key(source_id), events)]

    def _ett(self, data):
        eid = struct.unpack(">I", data[9:13])[0]
        if (eid & 0x3) != 0x2:                     # channel texts, not event texts
            return []
        texts, _end = read_multiple_string(data, 13)
        text = pick_text(texts, self.language)
        if not text:
            return []
        self.texts[eid] = text
        source_id, event_id = eid >> 16, (eid >> 2) & 0x3FFF
        e = self.events.get((source_id, event_id))
        if e is None or e.description == text:
            return []
        e.description = text
        if source_id not in self.sources:
            return []
        return [(self.key(source_id), [e])]
