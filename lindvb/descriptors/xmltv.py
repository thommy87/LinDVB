# SPDX-License-Identifier: GPL-2.0-or-later
"""XMLTV (for IPTV and imported guides): <audio>, <subtitles>, <video>
and <rating> of a <programme>. One reader for everything the model
keeps; lindvb.epg reads the texts and times."""

from .features import BW, HD, MONO, NARROW, ORIGINAL, SIGN, STEREO, SUBTITLES, SURROUND
from .ratings import label_age

# <rating system="..."> -> the country whose scale it is; a rating of
# another system (or none) gets country "" (the channel's country tells
# how to show it)
SYSTEMS = {"BBFC": "GBR", "IFCO": "IRL", "RTE": "IRL", "RTÉ": "IRL", "VCHIP": "USA",
           "MPAA": "USA", "TV PARENTAL GUIDELINES": "USA"}
# the other way round, for the export
_EXPORT = {"GBR": "BBFC", "IRL": "RTE"}


def features(programme):
    """The features of an XMLTV <programme> element."""
    found = set()
    stereo = (programme.findtext("audio/stereo") or "").strip().casefold()
    found |= {"mono": {MONO}, "stereo": {STEREO}, "dolby": {STEREO},
              "dolby digital": {SURROUND}, "surround": {SURROUND},
              "bilingual": {ORIGINAL}}.get(stereo, set())
    for sub in programme.findall("subtitles"):
        found.add(SIGN if (sub.get("type") or "") == "deaf-signed" else SUBTITLES)
    if (programme.findtext("video/aspect") or "").strip() == "4:3":
        found.add(NARROW)
    quality = (programme.findtext("video/quality") or "").strip().casefold()
    if quality in ("hdtv", "hd", "uhd", "uhdtv") or quality.startswith(("720", "1080", "2160")):
        found.add(HD)
    if (programme.findtext("video/colour") or "").strip().casefold() == "no":
        found.add(BW)
    return found


def ratings(programme):
    """[[country, age, label]] of the <rating> elements of a <programme>:
    'TV-PG' (VCHIP) and 'PG-13' (MPAA) for the USA, BBFC and IFCO/RTÉ for
    the UK and Ireland, 'FSK 12' or '12' of an unknown system with
    country ""."""
    out = []
    for r in programme.findall("rating"):
        value = (r.findtext("value") or "").strip()
        if value:
            system = (r.get("system") or "").strip().upper()
            out.append([SYSTEMS.get(system, ""), label_age(value), value])
    return out


def write_ratings(parent, ratings, min_age, subelement):
    """Add <rating> elements for an export: the ratings as the guide gave
    them, else the minimum age (DVB-I) as a bare number."""
    for country, age, label in ratings or ():
        system = "VCHIP" if country == "USA" and label.upper().startswith("TV-") else \
            "MPAA" if country == "USA" else _EXPORT.get(country, "")
        el = subelement(parent, "rating", {"system": system} if system else {})
        subelement(el, "value").text = label or str(age)
    if not ratings and min_age:
        subelement(subelement(parent, "rating"), "value").text = str(min_age)
