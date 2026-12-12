# SPDX-License-Identifier: GPL-2.0-or-later
"""ATSC EIT descriptors (A/65): caption service (0x86), AC-3 audio
(0x81, A/52), content advisory (0x87, CEA-766) and genre (0xAB)."""

from .features import MONO, ORIGINAL, STEREO, SUBTITLES, SURROUND, ordered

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
# AC-3 num_channels (A/52 table 5.8 as used by A/65): 0 dual mono, 1 mono,
# 2 stereo, 8 mono, 9 stereo (of up to two), the rest more than two
_AC3_CHANNELS = {0: {ORIGINAL}, 1: {MONO}, 2: {STEREO}, 8: {MONO}, 9: {STEREO}}


def event_details(e, descriptors, language=""):
    """What the descriptors of an EIT event say about the programme, into
    the epg.Event *e*: closed captions, the AC-3 sound, the age rating
    (a US rating in ``e.ratings``) and the genre with its live, premiere
    and repeat flags."""
    from .ratings import label_age
    features = set(e.features)
    pos = 0
    while pos + 2 <= len(descriptors):
        tag, size = descriptors[pos], descriptors[pos + 1]
        body = descriptors[pos + 2:pos + 2 + size]
        pos += 2 + size
        if len(body) < size:
            break
        if tag == CAPTION_SERVICE and body and body[0] & 0x1F:
            features.add(SUBTITLES)
        elif tag == AC3_AUDIO and len(body) >= 3:
            features |= _AC3_CHANNELS.get((body[2] >> 1) & 0x0F, {SURROUND})
        elif tag == CONTENT_ADVISORY:
            try:
                label = _rating_label(body, language)
            except IndexError:
                label = ""
            if label:
                e.ratings = e.ratings + [["USA", label_age(label), label]]
                e.min_age = max(e.min_age, label_age(label))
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
    e.features = ordered(features)
    return e


def _rating_label(body, language=""):
    """The rating of a content advisory descriptor: its own text where it
    has one ("TV-PG-V"), else the US label of its values."""
    from ..atsc import pick_text, read_multiple_string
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
