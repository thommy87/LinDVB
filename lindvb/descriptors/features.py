# SPDX-License-Identifier: GPL-2.0-or-later
"""The model of what a programme offers and what it is, the same for
every guide (stage 2 of lindvb.descriptors).

Features: sound (mono, stereo, 5.1, original language, clear speech),
audio description, subtitles, sign language, black and white, HD and
4:3; stored in epg.Event.features by the source readers. Flags: new,
repeat, final, live; stored in epg.Event's premiere, repeat, final and
live, or written into the title ("[再]", "(Wdh.)").

LinDVB's own symbols are :data:`ICONS`; a country's marks come from
lindvb.descriptors.styles."""

import re

from ..i18n import N_

# feature keys (stored in epg.Event.features)
MONO = "mono"
STEREO = "stereo"
SURROUND = "5.1"
SURROUND_71 = "7.1"
ORIGINAL = "original"            # original language (dual mono "Zweikanalton", ISO 639 qaa)
CLEAR_SPEECH = "clear_speech"    # an extra sound with clear speech ("Klare Sprache")
DESCRIPTION = "description"      # audio description for the blind ("Hörfilm")
SUBTITLES = "subtitles"
SIGN = "sign"
BW = "bw"                        # black and white
HD = "hd"
NARROW = "4:3"

ORDER = (BW, HD, NARROW, MONO, STEREO, SURROUND, SURROUND_71, ORIGINAL, CLEAR_SPEECH,
         DESCRIPTION, SUBTITLES, SIGN)
SOUND = (MONO, STEREO, SURROUND, SURROUND_71)

ICONS = {
    MONO: "lindvb-audio-mono-symbolic",
    STEREO: "lindvb-audio-stereo-symbolic",
    SURROUND: "lindvb-audio-surround-51-symbolic",
    SURROUND_71: "lindvb-audio-surround-71-symbolic",
    ORIGINAL: "lindvb-original-language-symbolic",
    CLEAR_SPEECH: "lindvb-clear-speech-symbolic",
    DESCRIPTION: "lindvb-audio-description-symbolic",
    SUBTITLES: "lindvb-hearing-impaired-symbolic",
    BW: "lindvb-black-white-symbolic",
}

LABELS = {
    MONO: N_("Mono"), STEREO: N_("Stereo"), SURROUND: N_("Surround sound 5.1"),
    SURROUND_71: N_("Surround sound 7.1"), ORIGINAL: N_("Original language"),
    CLEAR_SPEECH: N_("Clear speech"), DESCRIPTION: N_("Audio description"),
    SUBTITLES: N_("Subtitles"), SIGN: N_("Sign language"), BW: N_("Black and white"),
    HD: "HD", NARROW: "4:3",
}

# lindvb.trackcatalog's roles of sound tracks
ROLES = {"original": ORIGINAL, "description": DESCRIPTION, "easy": CLEAR_SPEECH}

# what a programme is (epg.Event's premiere, repeat, final and live)
NEW = "new"
REPEAT = "repeat"
FINAL = "final"
LIVE = "live"
FLAG_LABELS = {NEW: N_("New"), REPEAT: N_("Repeat"), FINAL: N_("Final episode"),
               LIVE: N_("Live")}


def ordered(features):
    """*features* in the order the symbols are shown, one sound layout only
    (the most channels)."""
    found = set(features)
    sound = [f for f in SOUND if f in found]
    found -= set(sound[:-1])
    return [f for f in ORDER if f in found]


def event_features(ev):
    """The features of an epg.Event in their order: those of its guide, its
    black and white flag and the accessibility of the DVB-I guide."""
    from . import arib, dvbi
    found = set(getattr(ev, "features", None) or ())
    if getattr(ev, "bw", False):
        found.add(BW)
    found |= dvbi.access_features(getattr(ev, "access", None))
    _title, marks = title_marks(getattr(ev, "title", ""))
    found |= {arib.MARK_FEATURES[m] for m in marks if m in arib.MARK_FEATURES}
    return ordered(found)


def has_sound_info(ev):
    """The guide says what sound the programme has (then it, not the
    streams on air, tells whether the original language or clear speech is
    on: a channel can keep such a sound stream on air all day)."""
    return bool(set(getattr(ev, "features", None) or ()) &
                {MONO, STEREO, SURROUND, SURROUND_71, ORIGINAL, CLEAR_SPEECH, DESCRIPTION})


def on_air(ev, tracks):
    """Which of the original language and clear speech the OSD shows: what
    the guide says for the programme on now (*ev*) when it says anything
    about the sound, else what the sound tracks on air (media_info
    AudioTrack: language, title) are for."""
    if ev is not None and has_sound_info(ev):
        return set(ev.features) & {ORIGINAL, CLEAR_SPEECH}
    from ..trackcatalog import language_and_roles
    found = set()
    for t in tracks:
        # the roles the track catalog gives the track (stage D), and what
        # its language code and name say where the catalog does not know it
        roles = set(getattr(t, "roles", None) or ()) | \
            language_and_roles(getattr(t, "language", ""), getattr(t, "title", ""))[1]
        found |= {ROLES[r] for r in roles if r in ROLES} & {ORIGINAL, CLEAR_SPEECH}
    return found


def offered(ev, description_track, subtitle_streams, guide_writes_subtitles=True):
    """Which of audio description and subtitles the OSD shows for the
    programme on now (*ev*): a channel keeps such streams on air all day,
    whether the programme has them or not.

    A symbol needs its stream (*description_track*, *subtitle_streams*).
    Audio description also needs the guide to name it, where the guide says
    anything about the programme's sound (has_sound_info). Subtitles need
    the guide to name them where the entry names any feature and the
    channel's guide names subtitles for any programme at all
    (*guide_writes_subtitles*): a guide that never writes them says nothing
    about them."""
    found = set(event_features(ev)) if ev is not None else set()
    shown = set()
    if description_track and (ev is None or not has_sound_info(ev) or DESCRIPTION in found):
        shown.add(DESCRIPTION)
    # an entry that names no component at all (a programme guide from the
    # internet, an EIT without component descriptors) says nothing either
    if subtitle_streams and (not found or not guide_writes_subtitles or SUBTITLES in found):
        shown.add(SUBTITLES)
    return shown


def writes_subtitles(events):
    """The guide of a channel names subtitles for any of its *events*."""
    return any(SUBTITLES in (getattr(e, "features", None) or ()) or
               SUBTITLES in event_features(e) for e in events)


# -- not a programme ----------------------------------------------------------------
# Guides fill the hours a channel is off air with an entry of its own: KiKA's
# "Sendepause" from 21.00 to 6.00, "Sendeschluss", a test card, "Off Air".
_OFF_AIR = re.compile(
    r"^\W*(?:sendepause|sendeschluss|programmpause|programmende|ende des programms|"
    r"pause|testbild|off[ -]?air|closedown|close ?down|end of transmission|"
    r"fin des programmes|fin de (?:l[a'’] )?(?:diffusion|emission|émission)s?|"
    r"interruzione|fine (?:delle )?trasmissioni|monoscopio|"
    r"cierre de emisi[oó]n|fin de emisi[oó]n|carta de ajuste|"
    r"放送休止|休止|停波|クロージング)\W*$", re.IGNORECASE)


def off_air(ev):
    """The guide entry only says the channel is off air (no programme)."""
    return bool(_OFF_AIR.match((getattr(ev, "title", "") or "").strip()))


# -- marks in the title ------------------------------------------------------------
# Japanese guides write the programme's marks into the title (ARIB STD-B24,
# lindvb.descriptors.arib); European guides sometimes end a title with "(Wdh.)".
_REPEAT_WORDS = re.compile(r"\s*[(\[](?:Wdh\.?|Whg\.?|Wiederholung|rpt\.?|repeat|"
                           r"rediff(?:usion)?|replica|reposición)[)\]]\s*$", re.I)


def title_marks(title):
    """(title without its marks, [marks in their order]): "ドラマ[字][再]" ->
    ("ドラマ", ["字", "再"]); "Tatort (Wdh.)" -> ("Tatort", ["再"])."""
    from . import arib
    text, found = arib.title_marks(title or "")
    m = _REPEAT_WORDS.search(text)
    if m:
        found.append("再")
        text = text[:m.start()]
    return re.sub(r"\s{2,}", " ", text).strip(), list(dict.fromkeys(found))


def event_flags(ev):
    """What a programme is, from its guide's flags and its title's marks:
    a set of NEW, REPEAT, FINAL, LIVE."""
    from . import arib
    _title, found = title_marks(getattr(ev, "title", ""))
    flags = {arib.MARK_FLAGS[m] for m in found if m in arib.MARK_FLAGS}
    for attr, flag in (("premiere", NEW), ("repeat", REPEAT), ("final", FINAL), ("live", LIVE)):
        if getattr(ev, attr, False):
            flags.add(flag)
    return flags
