# SPDX-License-Identifier: GPL-2.0-or-later
"""DVB EIT descriptors (EN 300 468): the component descriptor (0x50,
6.2.8, table 26) and the parental rating descriptor (0x55, 6.2.28);
the content identifier descriptor (0x76, TS 102 323 12.1: the CRIDs of
the programme and its series) and the UK D-Book guidance descriptor
(0x89, private, after the DTG private data specifier).
DTMB carries the same descriptors."""

from .features import (CLEAR_SPEECH, DESCRIPTION, HD, MONO, NARROW, ORIGINAL, ROLES, SIGN,
                       STEREO, SUBTITLES, SURROUND)

COMPONENT = 0x50
CONTENT = 0x54
PARENTAL_RATING = 0x55
BLACK_AND_WHITE = 0xB1           # content nibbles 0xB1 (table 29)
CONTENT_IDENTIFIER = 0x76
GUIDANCE = 0x89                  # D-Book, after private data specifier PDS_DTG
PDS_DTG = 0x0000233A
# crid_type of the content identifier descriptor: TS 102 323 table 129 and
# the UK DTG's own values 0x31..0x33
_CRID_KINDS = {0x01: "programme", 0x31: "programme", 0x02: "series", 0x32: "series"}

# stream_content 0x2 (MPEG-1 Layer 2) and 0x6 (HE-AAC) component types
_MP2_AUDIO = {0x01: {MONO}, 0x02: {ORIGINAL}, 0x03: {STEREO}, 0x05: {SURROUND},
              0x40: {DESCRIPTION}, 0x41: {CLEAR_SPEECH}, 0x47: {DESCRIPTION},
              0x48: {DESCRIPTION}}
_AAC_AUDIO = {0x01: {MONO}, 0x03: {STEREO}, 0x05: {SURROUND}, 0x40: {DESCRIPTION},
              0x41: {CLEAR_SPEECH}, 0x43: {STEREO}, 0x44: {DESCRIPTION},
              0x45: {CLEAR_SPEECH}, 0x47: {DESCRIPTION}, 0x48: {DESCRIPTION},
              0x49: {DESCRIPTION}, 0x4A: {DESCRIPTION}}
# AC-3 and E-AC-3 (stream_content 0x4, EN 300 468 annex D): the service
# type in bits 5-3 (2 visually impaired, 3 hearing impaired) and the
# channels in bits 2-0 (0 mono, 1 dual mono, 2 and 3 two, 4 and 5 more)
_AC3_SERVICE = {2: {DESCRIPTION}, 3: {CLEAR_SPEECH}}
_AC3_CHANNELS = {0: {MONO}, 1: {ORIGINAL}, 2: {STEREO}, 3: {STEREO}, 4: {SURROUND},
                 5: {SURROUND}}
# MPEG-2 (0x1) and H.264 (0x5) video: 4:3 and HD by component type
_VIDEO_4_3 = {0x01, 0x05, 0x09, 0x0D}
_VIDEO_HD = set(range(0x09, 0x11)) | set(range(0x80, 0x85))
_AUDIO = (0x2, 0x4, 0x6)


def component_features(stream_content, stream_content_ext, component_type, language="", text=""):
    """The features one component descriptor (0x50) of the EIT names: its
    stream_content, stream_content_ext, component_type, ISO 639 language
    and text."""
    sc, ext, ct = stream_content & 0x0F, stream_content_ext & 0x0F, component_type
    found = set()
    if sc in (0x1, 0x5):
        if ct in _VIDEO_4_3:
            found.add(NARROW)
        if ct in _VIDEO_HD:
            found.add(HD)
    elif sc == 0x9 and ext == 0x0 and ct <= 0x07:      # HEVC, HD and UHD
        found.add(HD)
    elif sc == 0x2:
        found |= _MP2_AUDIO.get(ct, set())
    elif sc == 0x6:
        found |= _AAC_AUDIO.get(ct, set())
    elif sc == 0x4:
        found |= _AC3_SERVICE.get((ct >> 3) & 7, set()) | _AC3_CHANNELS.get(ct & 7, set())
    elif sc == 0x3:
        if ct in (0x01, 0x02) or 0x10 <= ct <= 0x25:
            found.add(SUBTITLES)
        elif ct in (0x30, 0x31):
            found.add(SIGN)
    if sc in _AUDIO:
        # the language codes and names a sound track has for its role
        # (qaa original, qad audio description, "Klare Sprache"), as for
        # the tracks on air (imported here: the guide needs no GStreamer)
        from ..trackcatalog import language_and_roles
        _lang, roles = language_and_roles(language, text)
        found |= {ROLES[r] for r in roles if r in ROLES}
    return found


def eit_features(tag, body):
    """The features of one DVB EIT descriptor (only 0x50 names any)."""
    if tag == COMPONENT and len(body) >= 6:
        from ..epgsources import dvb_text
        return component_features(body[0], body[0] >> 4, body[1],
                                  body[3:6].decode("latin-1"), dvb_text(body[6:]))
    return set()


def black_and_white(body):
    """A content descriptor (0x54) body says "black and white"."""
    return any(body[i] == BLACK_AND_WHITE for i in range(0, len(body), 2))


def parental_rating(body):
    """[(country, age, "")] of a parental_rating_descriptor (0x55) body
    (0x01..0x0F = age - 3; 0 and broadcaster codes say nothing)."""
    out = []
    for k in range(0, len(body) - 3, 4):
        rating = body[k + 3]
        if 0x01 <= rating <= 0x0F:
            out.append((body[k:k + 3].decode("latin-1", "replace").upper(), rating + 3, ""))
    return out


def content_identifiers(body):
    """{"programme": CRID, "series": CRID} of a content_identifier_descriptor
    (0x76) body. CRIDs given by reference (crid_location 1) are left out; a
    CRID without its authority ("/abc") is kept as sent: it is unique on the
    channel that sends it, which is all a series recording compares."""
    out, i = {}, 0
    while i < len(body):
        kind, location = body[i] >> 2, body[i] & 0x03
        i += 1
        if location == 0 and i < len(body):
            n = body[i]
            crid = bytes(body[i + 1:i + 1 + n]).decode("utf-8", "replace").strip()
            i += 1 + n
            if crid and kind in _CRID_KINDS:
                out.setdefault(_CRID_KINDS[kind], crid)
        elif location == 1:
            i += 2
        else:
            break
    return out


def guidance(body):
    """The text of a D-Book guidance_descriptor (0x89): a warning about the
    programme, such as "Contains strong language"."""
    if not body:
        return ""
    gtype = body[0] & 0x03
    if gtype == 0:
        text = body[4:]
    elif gtype == 1 and len(body) >= 5:
        text = body[5:]
    else:
        return ""
    from ..epgsources import dvb_text
    return dvb_text(bytes(text))
