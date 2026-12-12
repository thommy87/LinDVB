# SPDX-License-Identifier: GPL-2.0-or-later
"""The fonts LinDVB brings along (``lindvb/fonts``, SIL Open Font License):
Jost for the retro visualisations named (futura), Josefin Sans for single
ones, Roboto Condensed for the programme magazine. ``register()`` adds the folder to fontconfig as application fonts, so
Pango and cairo find them by family name ("Jost", "Josefin Sans") without
installing anything; it must run before the first text is laid out."""

import ctypes
import ctypes.util
from pathlib import Path

FONT_DIR = Path(__file__).resolve().parent / "fonts"

JOST = "Jost"
JOSEFIN_SANS = "Josefin Sans"
ROBOTO_CONDENSED = "Roboto Condensed"

_registered = None


def register():
    """Make the bundled fonts known to fontconfig; True when they are. Safe
    to call more than once and without fontconfig (then the system's sans
    serif font stands in)."""
    global _registered
    if _registered is not None:
        return _registered
    _registered = False
    if not FONT_DIR.is_dir():
        return False
    name = ctypes.util.find_library("fontconfig") or "libfontconfig.so.1"
    try:
        fc = ctypes.CDLL(name)
        fc.FcConfigAppFontAddDir.argtypes = (ctypes.c_void_p, ctypes.c_char_p)
        fc.FcConfigAppFontAddDir.restype = ctypes.c_int
        _registered = bool(fc.FcConfigAppFontAddDir(None, str(FONT_DIR).encode()))
    except (OSError, AttributeError):
        _registered = False
    return _registered
