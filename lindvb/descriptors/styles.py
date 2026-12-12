# SPDX-License-Identifier: GPL-2.0-or-later
"""How the OSD, the programme guide and the programme magazine show what
a programme offers and what it is, in the conventions the viewer knows
from home (stage 3 of lindvb.descriptors).

Countries mark subtitles, sign language, audio description and the
original sound differently: the UK writes S, SL and AD (Ofcom 2004),
Spain "Dual", France "VM", Italy "777" (Televideo page), Brazil CC, LSB
and ORG (ABNT NBR 15290), the USA CC, DVS, SAP and a stereo S in a disc,
Japan the ARIB marks 字, 手, 解 and 二 in a box (ARIB STD-B24). A style is
one of these, as a table of :class:`Mark`; where its country has no mark
of its own (black and white, mono, clear speech ...) LinDVB's symbol
(lindvb.descriptors.features.ICONS) stays.

The style follows, in this order: the preferences, the region of the
desktop's locale (en_GB and en_US differ, the language alone does not
tell), the delivery system of the channel list when the locale names no
region (lindvb.delivery, ``Delivery.symbols``). It is the same for all
channels.

Age ratings are the exception: they belong to the country of the
broadcaster (lindvb.descriptors.ratings)."""

import os
from collections import Counter
from dataclasses import dataclass, field

from .. import delivery
from ..i18n import N_
from . import features as ft
from .ratings import event_rating

AUTO = "auto"
LINDVB = "lindvb"

# how a mark is drawn
FRAME = "frame"          # text in a square frame (S, AD, 字, TV-PG)
ROUND = "round"          # text in a rounded frame (US: CC, 5.1, DVS, HD)
DISC = "disc"            # white text on a black disc (US: the stereo S)
INVERTED = "inverted"    # white text on black (US: NEW; Japan: 新, 初, 終)
TEXT = "text"            # italic text without a frame (US: (R), (Live), (B&W))

RATING = "rating"        # the key of the age rating's mark


@dataclass(frozen=True)
class Mark:
    """One printed mark: *key* is a feature, a flag, RATING or an ARIB
    title mark; *legend* what it means (translatable, N_)."""
    key: str
    text: str
    shape: str = FRAME
    legend: str = ""
    colour: str = ""


def _m(key, text, shape=FRAME, legend=""):
    return Mark(key, text, shape, legend or ft.LABELS.get(key) or ft.FLAG_LABELS.get(key, ""))


@dataclass(frozen=True)
class Style:
    """A country's way of marking programmes.

    *code*: the key in the preferences; *name*: its name there (N_);
    *regions*: the locale regions (ISO 3166 alpha-2) whose desktops get it;
    *countries*: the receiving countries (ISO 3166 alpha-3, the country
    set in LinDVB) that get it;
    *marks*: its :class:`Mark` in the order the country prints them;
    *title_marks*: the ARIB marks of a title that name no feature are
    printed as they are, sorted by *order* (texts), with *legends*;
    *layout*: the programme magazine's page for it ("europe", "us",
    "japan": lindvb.ui.guidebook)."""
    code: str
    name: str
    regions: tuple = ()
    marks: tuple = ()
    countries: tuple = ()
    title_marks: bool = False
    order: tuple = ()
    legends: dict = field(default_factory=dict)
    layout: str = "europe"


# the styles, by code; a new country is one entry more (register())
REGISTRY = {}


def register(style):
    """Add (or replace) a :class:`Style`."""
    REGISTRY[style.code] = style
    return style


def codes():
    """The choices of the preference: automatic, then every style."""
    return (AUTO,) + tuple(REGISTRY)


def name(code):
    """The (untranslated) name of a choice of the preference."""
    return N_("Automatic (region of the system)") if code == AUTO else REGISTRY[code].name


register(Style(LINDVB, N_("LinDVB symbols")))
register(Style("gbr", N_("United Kingdom and Ireland"), ("GB", "UK", "IE"),
               (_m(ft.SUBTITLES, "S"), _m(ft.SIGN, "SL"), _m(ft.DESCRIPTION, "AD")),
               countries=("GBR", "IRL")))
register(Style("esp", N_("Spain"), ("ES",),
               (_m(ft.ORIGINAL, "Dual"), _m(ft.SIGN, "LSE"), _m(ft.DESCRIPTION, "AD")),
               countries=("ESP",)))
register(Style("fra", N_("France"), ("FR",),
               (_m(ft.ORIGINAL, "VM"), _m(ft.SUBTITLES, "ST"), _m(ft.SIGN, "LSF"),
                _m(ft.DESCRIPTION, "AD")), countries=("FRA",)))
register(Style("ita", N_("Italy"), ("IT",),
               (_m(ft.SUBTITLES, "777"), _m(ft.SIGN, "LIS"), _m(ft.DESCRIPTION, "AD")),
               countries=("ITA",)))
register(Style("bra", N_("Brazil"), ("BR",),
               (_m(ft.SUBTITLES, "CC"), _m(ft.SIGN, "LSB"), _m(ft.DESCRIPTION, "AD"),
                _m(ft.ORIGINAL, "ORG")), countries=("BRA",)))
# US TV listings: NEW, CC, a stereo S, 5.1, DVS, SAP, HD, the rating in a
# box and (B&W), (Live), (R) in italics
register(Style("usa", N_("USA"), ("US",), (
    _m(ft.NEW, "NEW", INVERTED, N_("New episode")),
    _m(ft.SUBTITLES, "CC", ROUND, N_("Closed captioned")),
    _m(ft.STEREO, "S", DISC), _m(ft.SURROUND, "5.1", ROUND), _m(ft.SURROUND_71, "7.1", ROUND),
    _m(ft.DESCRIPTION, "DVS", ROUND), _m(ft.ORIGINAL, "SAP", ROUND), _m(ft.HD, "HD", ROUND),
    _m(RATING, "TV-PG", FRAME, N_("Parental rating")),
    _m(ft.BW, "(B&W)", TEXT), _m(ft.LIVE, "(Live)", TEXT), _m(ft.REPEAT, "(R)", TEXT)),
    countries=("USA",), layout="us"))
# ARIB STD-B24: 字 captions, 二 bilingual (dual mono), 解 commentary (audio
# description), 手 sign language, S stereo, SS surround, HV high
# definition, 再 repeat, 新 new, 終 final, 生 live. Shown as the plain
# characters in a box (any CJK font has them; the squared code points
# U+1F210 ... need a font few systems have). Other marks of a Japanese
# title (デ data broadcast, 多 multiple sound, 初 first broadcast) are
# printed as they are, in the ARIB order.
register(Style("jpn", N_("Japan (ARIB)"), ("JP",), (
    _m(ft.SUBTITLES, "字"), _m(ft.ORIGINAL, "二", legend=N_("Bilingual")),
    _m(ft.DESCRIPTION, "解"), _m(ft.SIGN, "手"), _m(ft.STEREO, "S"),
    _m(ft.SURROUND, "SS"), _m(ft.SURROUND_71, "SS"), _m(ft.HD, "HV"),
    _m(ft.REPEAT, "再", legend=N_("Repeat broadcast")),
    _m(ft.NEW, "新", INVERTED, N_("New programme")), _m(ft.FINAL, "終", INVERTED),
    _m(ft.LIVE, "生")),
    title_marks=True, order=tuple("字二双解手S SS HV デ多再新初終生".split()),
    legends={"デ": N_("Data broadcast"), "双": N_("Bilingual"), "初": N_("New programme")},
    countries=("JPN",), layout="japan"))


def _style(code):
    return REGISTRY.get(code) or REGISTRY[LINDVB]


def layout(code):
    """The programme magazine's page for the style *code*."""
    return _style(code).layout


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


def resolve(setting, environ=None, delsys=(), country=""):
    """The style to show, the first of: *setting* unless it is automatic;
    the style of the locale's region; the style of the receiving country
    set in LinDVB (*country*, ISO 3166 alpha-3: someone in Japan with an
    Arabic desktop); the fallback of the reception (*delsys*: the delivery
    systems of the channel list, one per channel; the style most of them
    have when that is at least half); LinDVB's. A region or country
    without a style of its own goes on to the next step."""
    if setting in REGISTRY:
        return setting
    region = locale_region(environ)
    country = (country or "").upper()
    for st in REGISTRY.values():
        if region and region in st.regions:
            return st.code
    for st in REGISTRY.values():
        if country and country in st.countries:
            return st.code
    systems = list(delsys)
    votes = Counter(delivery.info(d).symbols for d in systems)
    votes.pop("", None)
    if votes:
        style, n = votes.most_common(1)[0]
        if n * 2 >= len(systems):
            return style
    return LINDVB


def receiving_country(settings):
    """The country the viewer set in LinDVB (ISO 3166 alpha-3): the HbbTV
    country when it was chosen (by default it only repeats the desktop's),
    else the country of the DVB-I list; "" when neither was set."""
    if settings.get("hbbtv_country_set") and settings.get("hbbtv_country"):
        return settings["hbbtv_country"].upper()
    code = (settings.get("dvbi_country") or "").upper()
    return "" if code == "ZZZ" else code


def app_style(settings, channels=()):
    """The style for LinDVB's settings and channel list."""
    return resolve(settings.get("symbol_style", AUTO),
                   delsys=[getattr(c, "delsys", "") for c in channels],
                   country=receiving_country(settings))


def mark(style, key):
    """The :class:`Mark` *style* prints for a feature or flag *key*, or
    None (LinDVB's symbol, or nothing)."""
    return next((m for m in _style(style).marks if m.key == key), None)


def marks(style, ev, country=""):
    """The marks of the programme *ev* (epg.Event) in *style*, in the
    order the style prints them. The age rating is one where the style
    prints it in the row (USA), told the way its broadcaster's country
    writes it (*country*: the channel's)."""
    st = _style(style)
    feats = set(ft.event_features(ev))
    flags = ft.event_flags(ev)
    out = []
    for m in st.marks:
        if m.key == RATING:
            text, colour = event_rating(ev, country)
            if text:
                out.append(Mark(RATING, text, m.shape, m.legend, colour))
        elif m.key in feats or m.key in flags:
            out.append(m)
    if st.title_marks:
        from .arib import MARK_FEATURES, MARK_FLAGS
        _title, in_title = ft.title_marks(getattr(ev, "title", ""))
        out += [Mark(t, t, INVERTED if t == "初" else FRAME, st.legends.get(t, ""))
                for t in in_title if t not in MARK_FEATURES and t not in MARK_FLAGS or t == "初"]
    if st.order:
        out.sort(key=lambda m: st.order.index(m.text) if m.text in st.order else len(st.order))
    seen, unique = set(), []
    for m in out:
        if m.text not in seen:
            seen.add(m.text)
            unique.append(m)
    return unique


def legend(style):
    """The marks of *style* with what they mean, one per text."""
    seen, out = set(), []
    for m in _style(style).marks:
        if m.text not in seen and m.legend:
            seen.add(m.text)
            out.append(m)
    return out


def subtitle_signs(style, subtitles, captions):
    """Which signs the OSD shows for the subtitles on air: "subtitles"
    (DVB, teletext, text streams: the ear or the style's mark) and
    "captions" (CEA-608/708 in the video: LinDVB's CC symbol). Where the
    style writes subtitles as "CC" (USA, Brazil) one CC stands for both."""
    m = mark(style, ft.SUBTITLES)
    if m is not None and m.text == "CC" and (subtitles or captions):
        return ["subtitles"]
    return [k for k, on in (("subtitles", subtitles), ("captions", captions)) if on]
