# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a drawn radio visualisation.

Draws the 48 spectrum bands as a ring of bars around a circle that pulses on
the beat. Pick it under "Radio Visualisation" while a radio channel plays.
"""

import math

NAME = "Example ring spectrum"
VERSION = "1.0"


def _style_class():
    # Subclassing lindvb.visuals.Style gives the attributes the window and the
    # now-playing overlay expect (keeps_caption, overlay_layout() ...), and
    # access to the helpers the built-in styles use (background, caption).
    from lindvb import visuals

    class RingSpectrum(visuals.Style):
        label = NAME

        def draw(self, cr, w, h, f):
            visuals.background(cr, w, h)
            cx, cy = w / 2, h / 2
            base = min(w, h) * (0.18 + 0.04 * f.beat)
            reach = min(w, h) * 0.28
            r, g, b = f.accent
            n = len(f.bands)
            cr.set_line_width(max(2.0, min(w, h) / 160))
            for i, (band, peak) in enumerate(zip(f.bands, f.peaks)):
                a = 2 * math.pi * i / n - math.pi / 2
                ca, sa = math.cos(a), math.sin(a)
                cr.set_source_rgba(r, g, b, 0.35 + 0.65 * band)
                cr.move_to(cx + ca * base, cy + sa * base)
                cr.line_to(cx + ca * (base + reach * band), cy + sa * (base + reach * band))
                cr.stroke()
                # the falling peak caps as dots
                cr.arc(cx + ca * (base + reach * peak), cy + sa * (base + reach * peak),
                       cr.get_line_width(), 0, 2 * math.pi)
                cr.fill()
            visuals.caption(cr, w, h, f.caption)

    return RingSpectrum


def register(api):
    api.add_visualizer("Ring spectrum (example)", draw=_style_class())
