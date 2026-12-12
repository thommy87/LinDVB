# SPDX-License-Identifier: GPL-2.0-or-later
"""Age ratings (stage 2 and 3 of lindvb.descriptors).

epg.Event.ratings holds what the guides send as [country (ISO 3166
alpha-3), age, label]: a DVB parental rating (country, age, ""), an ATSC
content advisory ("USA", 14, "TV-14"), an XMLTV rating ("GBR", 15, "15",
or "" for an unknown system). A rating belongs to the country of the
broadcaster, so each one is shown the way its own country writes it
(:func:`rating_badge`), not in the viewer's symbol style."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Scale:
    """How a country writes an age rating.

    *steps*: (from age, text[, colour]) from the highest age down; *below*:
    the text under all steps ("" says nothing); *template*: instead of
    steps, a text with {age} ("FSK {age}"); *labels*: the names of the
    country's own scale that are shown as they are, whatever source gave
    them (the UK, Ireland); *zero*: a rating of age 0 is shown (by
    *below*), not left out."""
    steps: tuple = ()
    below: str = ""
    template: str = ""
    labels: frozenset = frozenset()
    zero: bool = False


# the countries (ISO 3166 alpha-3) whose way of writing is known; another
# country is one entry more. A country without one gets "12+".
SCALES = {
    "DEU": Scale(template="FSK {age}"),
    "AUT": Scale(template="FSK {age}"),
    # signalétique jeunesse (CSA 2002)
    "FRA": Scale(((18, "-18"), (16, "-16"), (12, "-12"), (10, "-10"))),
    # Código de Autorregulación
    "ESP": Scale(((18, "+18"), (16, "+16"), (12, "+12"), (7, "+7")), "TP", zero=True),
    # vietato ai minori di 14 / 18
    "ITA": Scale(((18, "VM18"), (14, "VM14"), (6, "6+")), "T", zero=True),
    # BBFC names as listings give films; neutral text badges, never the
    # BBFC's registered symbols
    "GBR": Scale(((18, "18"), (15, "15"), (12, "12"), (8, "PG")), "U", zero=True,
                 labels=frozenset({"U", "PG", "12A", "12", "15", "18", "R18"})),
    # RTÉ television, IFCO films
    "IRL": Scale(((15, "MA"), (12, "PS")), "GA",
                 labels=frozenset({"GA", "CH", "YA", "PS", "MA", "G", "12A", "15A", "16", "18"})),
    # Classificação Indicativa, with its colours
    "BRA": Scale(((18, "18", "#1d1815"), (16, "16", "#d8232a"), (14, "14", "#e5792b"),
                  (12, "12", "#f6c215"), (10, "10", "#1f7ec2"), (0, "L", "#0b9444")), zero=True),
    # TV Parental Guidelines
    "USA": Scale(((17, "TV-MA"), (14, "TV-14"), (10, "TV-PG"), (7, "TV-Y7")), "TV-G", zero=True),
    # Eirin, the only scale Japan knows
    "JPN": Scale(((18, "R18+"), (15, "R15+"), (12, "PG12"))),
}
_DEFAULT = Scale(template="{age}+")

# the age each rating name stands for, of every known scale
_LABEL_AGES = {"U": 0, "G": 0, "GA": 0, "CH": 0, "PG": 8, "YA": 12, "PS": 12, "12A": 12,
               "15A": 15, "MA": 15, "R18": 18,
               # USA: TV Parental Guidelines and MPAA (CEA-766)
               "TV-Y": 0, "TV-Y7": 7, "TV-G": 0, "TV-PG": 10, "TV-14": 14, "TV-MA": 17,
               "PG-13": 13, "R": 17, "NC-17": 17, "X": 18}


def label_age(label):
    """The age a rating name stands for ("PG" 8, "15A" 15, "12+" 12,
    "TV-14-LV" 14), 0 if unknown."""
    text = (label or "").strip().upper()
    # a US rating with its content letters ("TV-MA-LSV", "TV-PG-D")
    parts = text.split("-")
    for n in range(len(parts), 0, -1):
        if "-".join(parts[:n]) in _LABEL_AGES:
            return _LABEL_AGES["-".join(parts[:n])]
    digits = "".join(c for c in text if c.isdigit())
    return int(digits) if digits and int(digits) <= 21 else 0


def rating_badge(country, age, label=""):
    """(text, colour or "") of an age rating in the way *country* (ISO 3166
    alpha-3) writes it (:data:`SCALES`); ("", "") when it says nothing.
    *label* is a name the broadcast gave itself (ATSC: "TV-14"), which
    wins, unless the country has a scale of its own names: then a name of
    it stays and anything else ("12+", a bare age) is told by its age."""
    country = (country or "").upper()
    scale = SCALES.get(country, _DEFAULT)
    if label and scale.labels:
        if label.strip().upper() in scale.labels:
            return label.strip().upper(), ""
        age = label_age(label) if age <= 0 else age
        label = ""
    if label:
        return label, ""
    if age <= 0 and not scale.zero:
        return "", ""
    if scale.template:
        return scale.template.format(age=age), ""
    for step in scale.steps:
        if age >= step[0]:
            return step[1], step[2] if len(step) > 2 else ""
    return scale.below, ""


def pick_rating(ratings, country=""):
    """The rating to show of [(country, age, label)]: the viewer's country
    (*country*) first, else the first one the broadcast gives."""
    # a rating of unknown origin is told in *country*'s way
    ratings = [((r[0] or country or "").upper(),) + tuple(r[1:]) for r in ratings or ()]
    if not ratings:
        return None
    mine = [r for r in ratings if r[0].upper() == (country or "").upper()]
    return (mine or ratings)[0]


def event_rating(ev, country=""):
    """(text, colour) of the age rating of an epg.Event: its broadcast
    rating (in the broadcaster's own country's way) or the minimum age of a
    DVB-I guide (in *country*'s way); ("", "") without one."""
    r = pick_rating(getattr(ev, "ratings", None), country)
    if r is not None:
        return rating_badge(*r)
    age = getattr(ev, "min_age", 0)
    return rating_badge(country or "DEU", age) if age else ("", "")


def max_age(ratings):
    """The highest age of [(country, age, label)], 0 without one (the
    minimum age youth protection and HbbTV applications are told)."""
    return max((r[1] for r in ratings or () if r[1]), default=0)
