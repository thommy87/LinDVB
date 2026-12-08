# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a radio visualisation with a GPU shader.

Draws the 48 spectrum bands as a ring of bars around a circle that pulses on
the beat. Pick it under "Radio Visualisation" while a radio channel plays.

With OpenGL the ``shader`` below draws it on the graphics card at the
display's frame rate (API 1.1); without OpenGL, or if the shader fails,
``draw`` paints the same picture with cairo.
"""

import math

NAME = "Example ring spectrum"
VERSION = "2.0"

# The body of a fragment shader: the uniforms and helpers it can use (u_res,
# v_uv, u_time, u_beat, u_accent, band(i), peak(i), bg(), ...) are listed in
# docs/PLUGIN_DEVELOPMENT.md. Older LinDVB versions ignore it.
SHADER = """
const float PI = 3.14159265;
void main() {
    vec2 px = v_uv * u_res;
    vec3 col = bg(vec3(0.07, 0.07, 0.085), vec3(0.02, 0.02, 0.03));
    float m = min(u_res.x, u_res.y);
    vec2 d = px - u_res * 0.5;
    float r = length(d);
    float a = atan(d.y, d.x) + PI / 2.0;           // 0 at the top, clockwise
    a = mod(a, 2.0 * PI);
    float pos = a / (2.0 * PI) * float(u_bands);
    int i = int(floor(pos + 0.5)) % u_bands;
    float base = m * (0.18 + 0.04 * u_beat);
    float reach = m * 0.28;
    // a thin bar per band: distance across the bar in pixels at this radius
    float across = abs(pos - floor(pos + 0.5)) * 2.0 * PI * r / float(u_bands);
    float lw = max(2.0, m / 160.0);
    float bar = clamp(lw * 0.5 - across + 0.5, 0.0, 1.0);
    float v = band(i);
    if (r >= base && r <= base + reach * v)
        col = mix(col, u_accent, bar * (0.35 + 0.65 * v));
    float pr = base + reach * peak(i);
    float dot_ = clamp(lw - length(vec2(across, r - pr)) + 0.5, 0.0, 1.0);
    col = mix(col, u_accent, dot_ * (0.35 + 0.65 * v));
    fragColor = vec4(col + dither(), 1.0);
}
"""


def _style_class():
    # Subclassing lindvb.visuals.Style gives the attributes the window and the
    # now-playing overlay expect (keeps_caption, overlay_layout() ...), and
    # access to the helpers the built-in styles use (background, caption).
    from lindvb import visuals

    class RingSpectrum(visuals.Style):
        label = NAME
        shader = SHADER          # drawn on the graphics card when it can be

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
