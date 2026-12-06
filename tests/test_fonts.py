# SPDX-License-Identifier: GPL-2.0-or-later
"""The bundled fonts: present with their licences and known to fontconfig."""

from lindvb import fonts, visuals


def test_bundled_fonts_and_licences():
    for name in ("Jost-VariableFont_wght.ttf", "Jost-OFL.txt",
                 "JosefinSans-VariableFont_wght.ttf", "JosefinSans-OFL.txt"):
        assert (fonts.FONT_DIR / name).is_file(), name


def test_futura_styles_use_jost():
    """Jost for the futura styles; the ray wreath alone has Josefin Sans."""
    futura = [s for s in visuals.STYLES if s.label.endswith("(futura)") and s is not visuals.RayWreath]
    assert futura
    assert all(s.font == fonts.JOST for s in futura)
    assert visuals.RayWreath.font == fonts.JOSEFIN_SANS
    assert visuals.GlowWaves.font == "Sans"


def test_register_is_idempotent():
    first = fonts.register()
    again = fonts.register()
    assert again is first
