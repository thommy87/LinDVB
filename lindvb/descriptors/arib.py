# SPDX-License-Identifier: GPL-2.0-or-later
"""ISDB descriptors (ARIB STD-B10, ABNT NBR 15603) and the ARIB marks in
titles (ARIB STD-B24).

ISDB uses the DVB descriptor tags with its own meanings: the component
descriptor's video types count lines, and the sound has a descriptor of
its own (0xC4). Japanese guides also put the programme's marks into the
title: the enclosed ideographs U+1F210-U+1F23B and U+1F14A-U+1F14F
(Unicode 5.2 took them from ARIB), or, in many XMLTV guides, the same
characters in brackets ("[字]", "【再】")."""

import re

from .features import (CLEAR_SPEECH, DESCRIPTION, HD, MONO, NARROW, ORIGINAL, SIGN, STEREO,
                       SUBTITLES, SURROUND, SURROUND_71)

COMPONENT = 0x50
AUDIO_COMPONENT = 0xC4
DATA_CONTENT = 0xC7
CAPTIONS = 0x0008                # data_component_id of ARIB closed captions

# the video component types say the lines in the high nibble (0x0 480i,
# 0xA 480p, 0xB 1080i, 0xC 720p, 0xD 240p, 0xE 1080p, 0xF 180p) and the
# aspect in the low one (1 = 4:3)
_HD_LINES = {0xB, 0xC, 0xE}
# audio component descriptor: sound mode, bits 4-0 of component_type
_MODES = {0x01: MONO, 0x02: ORIGINAL, 0x03: STEREO, 0x04: SURROUND, 0x05: SURROUND,
          0x06: SURROUND, 0x07: SURROUND, 0x08: SURROUND, 0x09: SURROUND}
# for the handicapped, bits 6-5: 01 visually impaired, 10 hearing impaired
_HANDICAPPED = {1: DESCRIPTION, 2: CLEAR_SPEECH}


def eit_features(tag, body):
    """The features one ISDB EIT descriptor names: a component descriptor
    (0x50) with ARIB video types, an audio component descriptor (0xC4) or a
    data content descriptor (0xC7) with captions."""
    found = set()
    if tag == COMPONENT and len(body) >= 2:
        sc, ct = body[0] & 0x0F, body[1]
        if sc in (0x1, 0x5):               # MPEG-2 and H.264 (ISDB-Tb) video
            if ct >> 4 in _HD_LINES:
                found.add(HD)
            if ct & 0x0F == 0x1:
                found.add(NARROW)
    elif tag == AUDIO_COMPONENT and len(body) >= 6:
        ct = body[1]
        mode = ct & 0x1F
        if mode in _MODES:
            found.add(_MODES[mode])
        elif 0x0A <= mode <= 0x11:         # 3/3.1, 5/2.1 (7.1) ... 22.2
            found.add(SURROUND_71)
        if (ct >> 5) & 3 in _HANDICAPPED:
            found.add(_HANDICAPPED[(ct >> 5) & 3])
        if body[5] & 0x80 and mode == 0x02:  # ES_multi_lingual_flag: bilingual
            found.add(ORIGINAL)
    elif tag == DATA_CONTENT and len(body) >= 2:
        if (body[0] << 8) | body[1] == CAPTIONS:
            found.add(SUBTITLES)
    return found


# -- marks in the title ------------------------------------------------------------
MARKS = "手字双デ二多解天交映無料前後再新初終生販声吹演投捕一三遊左中右指走打"
_LATIN = {"\U0001F14A": "HV", "\U0001F14B": "MV", "\U0001F14C": "SD",
          "\U0001F14D": "SS", "\U0001F14E": "PPV", "\U0001F14F": "WC",
          "\U0001F13F": "P", "\U0001F142": "S", "\U0001F146": "W",
          "\U0001F13D": "N", "\U0001F12B": "C"}
_ENCLOSED = {chr(0x1F210 + i): m for i, m in enumerate(MARKS)} | _LATIN
_BRACKETED = re.compile(r"[\[【〔(（]\s*([" + MARKS + r"])\s*[\]】〕)）]"
                        r"|[\[【]\s*(HV|SD|SS|PPV|S|N|5\.1)\s*[\]】]")

# what a title mark means in the model: a feature or a flag
MARK_FEATURES = {"字": SUBTITLES, "二": ORIGINAL, "双": ORIGINAL, "解": DESCRIPTION,
                 "手": SIGN, "S": STEREO, "SS": SURROUND, "5.1": SURROUND, "HV": HD}
MARK_FLAGS = {"新": "new", "初": "new", "再": "repeat", "終": "final", "生": "live"}


def title_marks(text):
    """(text without its ARIB marks, [marks in their order])."""
    found = []
    if any(ch in _ENCLOSED for ch in text):
        found = [_ENCLOSED[ch] for ch in text if ch in _ENCLOSED]
        text = "".join(ch for ch in text if ch not in _ENCLOSED)
    if any(b in text for b in "[【(（〔"):
        found += [a or b for a, b in _BRACKETED.findall(text)]
        text = _BRACKETED.sub("", text)
    return text, found
