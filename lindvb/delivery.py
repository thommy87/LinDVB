# SPDX-License-Identifier: GPL-2.0-or-later
"""What each way of reception brings and needs (stage G).

One entry per delivery system (the dvbsrc nick of Channel.delsys, or "iptv"
for internet streams). The capture pipeline is the same for all of them; the
differences between DVB, ATSC, ISDB, DTMB and IPTV are facts of the standard,
not preferences, and they are asked here instead of with ``delsys in (...)``
checks spread over the code. A new standard is one entry more.

* ``label``: the name the OSD shows (DVB-S2, ATSC, ...)
* ``family``: "sat", "cab", "ter" or "ip"
* ``guide``: where the programme guide comes from: "eit" (DVB/ISDB/DTMB
  event tables) or "psip" (ATSC); internet streams have none in the stream
* ``hbbtv``: interactive applications may be signalled (an AIT in the PMT).
  ATSC has none, ISDB uses Ginga instead.
* ``captions``: CEA-608/708 closed captions are to be expected in the video
* ``full_ts``: the whole transport stream is needed (ATSC: the PSIP guide's
  PIDs are only known from the MGT)
* ``subtitles``: the subtitle kinds the standard carries
* ``descriptors``: which reader the programme descriptors of its guide
  get (lindvb.descriptors): "dvb" (EN 300 468, also DTMB), "arib" (ISDB,
  ARIB STD-B10), "psip" (ATSC A/65); "" for none in the stream
* ``numbers``: where the programme numbers of its channels come from:
  "nit" (DVB logical channel numbers, lindvb.netinfo) or "" (ATSC and
  ISDB number their channels themselves, "7.1")
* ``symbols``: the symbol style (lindvb.descriptors.styles) when the
  desktop's locale names no region: the country the standard is used in
  ("" for LinDVB's own symbols)
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Delivery:
    label: str
    family: str
    guide: str = "eit"
    hbbtv: bool = True
    captions: bool = False
    full_ts: bool = False
    subtitles: tuple = ("teletext", "dvb")
    descriptors: str = "dvb"
    numbers: str = "nit"
    symbols: str = ""


_DVB_SAT = dict(family="sat")
_DVB_CAB = dict(family="cab")
_DVB_TER = dict(family="ter")
_ATSC = dict(guide="psip", hbbtv=False, captions=True, full_ts=True, subtitles=("cea608", "cea708"),
             descriptors="psip", numbers="", symbols="usa")
_ISDB = dict(hbbtv=False, subtitles=("arib",), descriptors="arib", numbers="")

SYSTEMS = {
    "dvb-s": Delivery("DVB-S", **_DVB_SAT),
    "dvb-s2": Delivery("DVB-S2", **_DVB_SAT),
    "turbo": Delivery("DVB-S2", **_DVB_SAT),
    "dss": Delivery("DSS", family="sat", hbbtv=False, subtitles=(), numbers=""),
    # ISDB-S is used in Japan only
    "isdb-s": Delivery("ISDB-S", family="sat", symbols="jpn", **_ISDB),
    "dvb-c": Delivery("DVB-C", **_DVB_CAB),
    "dvb-c-a": Delivery("DVB-C", **_DVB_CAB),
    "dvb-c-c": Delivery("DVB-C", **_DVB_CAB),
    "dvb-c2": Delivery("DVB-C2", **_DVB_CAB),
    # US cable (Annex B) carries ATSC services
    "dvb-c-b": Delivery("DVB-C", family="cab", **_ATSC),
    "dvb-t": Delivery("DVB-T", **_DVB_TER),
    "dvb-t2": Delivery("DVB-T2", **_DVB_TER),
    "atsc": Delivery("ATSC", family="ter", **_ATSC),
    # ISDB-T in LinDVB's reach is the South American variant (Japanese
    # receivers need a B-CAS card); a Japanese desktop gets Japan's marks
    # from its locale
    "isdb-t": Delivery("ISDB-T", family="ter", symbols="bra", **_ISDB),
    "dtmb": Delivery("DTMB", family="ter", hbbtv=False, subtitles=("dvb",)),
    "iptv": Delivery("IPTV", family="ip", guide="", subtitles=("webvtt", "ttml", "dvb", "teletext"),
                     descriptors="", numbers=""),
}

# an unknown system is treated like DVB: what LinDVB did before this table
_UNKNOWN = Delivery("", family="")


def info(delsys):
    """The entry of *delsys*; an unknown system gets DVB's behaviour."""
    return SYSTEMS.get(delsys or "", _UNKNOWN)


def systems(**want):
    """The delivery systems whose entries have all the given values, e.g.
    systems(guide="psip")."""
    return tuple(k for k, d in SYSTEMS.items()
                 if all(getattr(d, f) == v for f, v in want.items()))


def label(delsys):
    return info(delsys).label


def family(delsys):
    return info(delsys).family
