# SPDX-License-Identifier: GPL-2.0-or-later
"""How the guide and the OSD show what a programme offers, in the
conventions the viewer knows from home.

Countries mark subtitles, sign language, audio description and the
original sound differently: the UK writes S, SL and AD (Ofcom 2004),
Spain "Dual", France "VM", Italy "777" (Televideo page), Brazil CC, LSB
and ORG (ABNT NBR 15290), the USA CC, DVS and SAP, Japan the ARIB marks
字, 手, 解 and 二 in a box (ARIB STD-B24). A style is one of these; where
its country has no mark of its own (black and white, mono, clear speech
...) LinDVB's symbol stays.

The style follows, in this order: the preferences, the region of the
desktop's locale (en_GB and en_US differ, the language alone does not
tell), the reception (ATSC, ISDB-T) when the locale names no region.
It is the same for all channels.

Age ratings are the exception: they belong to the country of the
broadcaster, so each one is shown the way its own country writes it
(:func:`rating_badge`)."""

import os

from . import progfeatures as pf
from .i18n import N_

AUTO = "auto"
LINDVB = "lindvb"
STYLES = (AUTO, LINDVB, "gbr", "esp", "fra", "ita", "bra", "usa", "jpn")
STYLE_NAMES = {
    AUTO: N_("Automatic (region of the system)"),
    LINDVB: N_("LinDVB symbols"),
    "gbr": N_("United Kingdom and Ireland"),
    "esp": N_("Spain"),
    "fra": N_("France"),
    "ita": N_("Italy"),
    "bra": N_("Brazil"),
    "usa": N_("USA"),
    "jpn": N_("Japan (ARIB)"),
}

# locale region (ISO 3166 alpha-2) -> style
_REGIONS = {"GB": "gbr", "UK": "gbr", "IE": "gbr", "ES": "esp", "FR": "fra", "IT": "ita",
            "BR": "bra", "US": "usa", "JP": "jpn"}
# delivery system of the channel list -> style, when the locale names no region
# (ISDB-T in LinDVB's reach is the South American variant: Japanese
# receivers need a B-CAS card)
_DELSYS = {"atsc": "usa", "isdb-t": "bra"}

# feature -> text badge, per style; a feature without one keeps its symbol
BADGES = {
    "gbr": {pf.SUBTITLES: "S", pf.SIGN: "SL", pf.DESCRIPTION: "AD"},
    "esp": {pf.ORIGINAL: "Dual", pf.SIGN: "LSE", pf.DESCRIPTION: "AD"},
    "fra": {pf.ORIGINAL: "VM", pf.SUBTITLES: "ST", pf.SIGN: "LSF", pf.DESCRIPTION: "AD"},
    "ita": {pf.SUBTITLES: "777", pf.SIGN: "LIS", pf.DESCRIPTION: "AD"},
    "bra": {pf.SUBTITLES: "CC", pf.SIGN: "LSB", pf.DESCRIPTION: "AD", pf.ORIGINAL: "ORG"},
    "usa": {pf.SUBTITLES: "CC", pf.DESCRIPTION: "DVS", pf.ORIGINAL: "SAP"},
    # ARIB STD-B24: 字 captions, 手 sign language, 解 commentary (audio
    # description), 二 bilingual (dual mono), S stereo, SS surround, HV high
    # definition. Shown as the plain characters in a box (any CJK font has
    # them; the squared code points U+1F210 ... need a font few systems have)
    "jpn": {pf.SUBTITLES: "字", pf.SIGN: "手", pf.DESCRIPTION: "解", pf.ORIGINAL: "二",
            pf.STEREO: "S", pf.SURROUND: "SS", pf.SURROUND_71: "SS", pf.HD: "HV"},
}


def locale_region(environ=None):
    """The region of the desktop's locale ("de_AT.UTF-8" -> "AT"), "" when
    it names none (C, POSIX, "de")."""
    env = os.environ if environ is None else environ
    for var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = (env.get(var) or "").split(":")[0]
        if not val or val in ("C", "POSIX") or val.startswith("C."):
            continue
        return val.split(".")[0].split("@")[0].partition("_")[2].upper()
    return ""


def resolve(setting, environ=None, delsys=()):
    """The style to show: *setting* unless it is automatic, else the one of
    the locale's region, else the one of the reception (*delsys*: delivery
    systems of the channel list), else LinDVB's."""
    if setting in STYLES and setting != AUTO:
        return setting
    region = locale_region(environ)
    if region:
        return _REGIONS.get(region, LINDVB)
    for d in delsys:
        if d in _DELSYS:
            return _DELSYS[d]
    return LINDVB


def app_style(settings, channels=()):
    """The style for LinDVB's settings and channel list."""
    return resolve(settings.get("symbol_style", AUTO),
                   delsys={getattr(c, "delsys", "") for c in channels})


def badge(style, feature):
    """The text badge *style* shows for *feature*, or None (LinDVB's symbol)."""
    return BADGES.get(style, {}).get(feature)


def subtitle_signs(style, subtitles, captions):
    """Which signs the OSD shows for the subtitles on air: "subtitles"
    (DVB, teletext, text streams: the ear or the style's mark) and
    "captions" (CEA-608/708 in the video: LinDVB's CC symbol). Where the
    style writes subtitles as "CC" (USA, Brazil) one CC stands for both."""
    if badge(style, pf.SUBTITLES) == "CC" and (subtitles or captions):
        return ["subtitles"]
    return [k for k, on in (("subtitles", subtitles), ("captions", captions)) if on]


# -- age ratings ---------------------------------------------------------------------

# ClassInd (Brazil): the colour of each age
_CLASSIND = ((18, "18", "#1d1815"), (16, "16", "#d8232a"), (14, "14", "#e5792b"),
             (12, "12", "#f6c215"), (10, "10", "#1f7ec2"), (0, "L", "#0b9444"))


def _steps(age, steps, below=""):
    """The label of the highest step *age* reaches; *below* under all."""
    for at, label in steps:
        if age >= at:
            return label
    return below


def rating_badge(country, age, label=""):
    """(text, colour or "") of an age rating in the way *country* (ISO 3166
    alpha-3) writes it; ("", "") when it says nothing. *label* is a name the
    broadcast gave itself (ATSC: "TV-14"), which wins."""
    country = (country or "").upper()
    if label:
        return label, ""
    if age <= 0 and country not in ("BRA", "ESP", "ITA", "GBR", "USA"):
        return "", ""
    if country in ("DEU", "AUT"):
        return f"FSK {age}", ""
    if country == "FRA":            # signalétique jeunesse (CSA 2002)
        return _steps(age, ((18, "-18"), (16, "-16"), (12, "-12"), (10, "-10"))), ""
    if country == "ESP":            # Código de Autorregulación
        return _steps(age, ((18, "+18"), (16, "+16"), (12, "+12"), (7, "+7")), "TP"), ""
    if country == "ITA":            # vietato ai minori di 14 / 18
        return _steps(age, ((18, "VM18"), (14, "VM14"), (6, "6+")), "T"), ""
    if country == "GBR":            # BBFC, as listings give films
        return _steps(age, ((18, "18"), (15, "15"), (12, "12"), (8, "PG")), "U"), ""
    if country == "IRL":            # RTÉ
        return _steps(age, ((15, "MA"), (12, "PS")), "GA"), ""
    if country == "BRA":            # Classificação Indicativa
        for at, text, colour in _CLASSIND:
            if age >= at:
                return text, colour
    if country == "USA":            # TV Parental Guidelines
        return _steps(age, ((17, "TV-MA"), (14, "TV-14"), (10, "TV-PG"), (7, "TV-Y7")), "TV-G"), ""
    if country == "JPN":            # Eirin, the only scale Japan knows
        return _steps(age, ((18, "R18+"), (15, "R15+"), (12, "PG12"))), ""
    return f"{age}+", ""


def pick_rating(ratings, country=""):
    """The rating to show of [(country, age, label)]: the viewer's country
    (*country*) first, else the first one the broadcast gives."""
    ratings = [tuple(r) for r in ratings or ()]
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


# -- ATSC content advisory (A/65 6.9.5, rating region 1: USA) -------------------------

_US_AUDIENCE = {2: ("TV-G", 0), 3: ("TV-PG", 10), 4: ("TV-14", 14), 5: ("TV-MA", 17)}
_US_CHILDREN = {1: ("TV-Y", 0), 2: ("TV-Y7", 7)}
_US_LETTERS = ((1, "D"), (2, "L"), (3, "S"), (4, "V"), (6, "FV"))


def atsc_content_advisory(body):
    """[("USA", age, label)] of a content_advisory_descriptor (0x87) body."""
    from .atsc import pick_text, read_multiple_string
    out = []
    count, pos = body[0] & 0x3F, 1
    for _ in range(count):
        region, dims = body[pos], body[pos + 1]
        pos += 2
        values = {}
        for _ in range(dims):
            values[body[pos]] = body[pos + 1] & 0x0F
            pos += 2
        dlen = body[pos]
        texts = read_multiple_string(body, pos + 1)[0] if dlen else []
        pos += 1 + dlen
        if region != 1:
            continue
        name, age = _US_CHILDREN.get(values.get(5, 0)) or _US_AUDIENCE.get(values.get(0, 0)) \
            or ("", 0)
        letters = "".join(l for d, l in _US_LETTERS if values.get(d))
        text = pick_text(texts) or (f"{name}-{letters}" if name and letters else name)
        if text:
            out.append(("USA", age, text))
    return out


def dvb_parental_rating(body):
    """[(country, age, "")] of a parental_rating_descriptor (0x55) body
    (EN 300 468 6.2.28: 0x01..0x0F = age - 3; 0 and broadcaster codes say
    nothing)."""
    out = []
    for k in range(0, len(body) - 3, 4):
        rating = body[k + 3]
        if 0x01 <= rating <= 0x0F:
            out.append((body[k:k + 3].decode("latin-1", "replace").upper(), rating + 3, ""))
    return out
