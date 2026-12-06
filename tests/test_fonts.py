# SPDX-License-Identifier: GPL-2.0-or-later
"""The bundled fonts: present with their licences and known to fontconfig."""

from lindvb import fonts, visuals


def test_bundled_fonts_and_licences():
    for name in ("Jost-VariableFont_wght.ttf", "Jost-OFL.txt",
                 "JosefinSans-VariableFont_wght.ttf", "JosefinSans-OFL.txt"):
        assert (fonts.FONT_DIR / name).is_file(), name


def test_futura_styles_use_jost():
    futura = [s for s in visuals.STYLES if s.label.endswith("(futura)")]
    assert futura
    assert all(s.font == fonts.JOST for s in futura)
    assert visuals.GlowWaves.font == "Sans"


def test_register_is_idempotent():
    first = fonts.register()
    again = fonts.register()
    assert again is first
