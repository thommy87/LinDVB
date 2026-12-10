# SPDX-License-Identifier: GPL-2.0-or-later
"""Built-in radio visualisations, drawn with cairo.

Each style is a small class with an ``id``, a ``label`` and a
``draw(cr, width, height, frame)`` method, where ``frame`` is an
:class:`lindvb.audioviz.Frame`. Styles may keep state between frames (peak
caps, needles, particles); a new instance is made whenever the user picks a
style. Plugins can add their own styles the same way (see docs/PLUGINS.md).
"""

import colorsys
import math
import random
import time

import cairo

from . import fonts

fonts.register()

TAU = 2 * math.pi


def rgb(hex_colour):
    h = hex_colour.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _mix(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def background(cr, w, h, inner=(0.07, 0.07, 0.085), outer=(0.02, 0.02, 0.03)):
    g = cairo.RadialGradient(w / 2, h / 2, 0, w / 2, h / 2, max(w, h) * 0.75)
    g.add_color_stop_rgb(0, *inner)
    g.add_color_stop_rgb(1, *outer)
    cr.set_source(g)
    cr.paint()


def caption(cr, w, h, text, size=None, alpha=0.10, y=None, family="Sans"):
    """Large faint station name, the backdrop of a visualisation."""
    if not text:
        return
    cr.save()
    cr.select_font_face(family, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    size = size or max(14.0, min(w / max(6, len(text)) * 1.4, h * 0.16))
    cr.set_font_size(size)
    ext = cr.text_extents(text)
    cr.move_to((w - ext.width) / 2 - ext.x_bearing, (y if y is not None else h / 2) - ext.y_bearing / 2)
    cr.set_source_rgba(1, 1, 1, alpha)
    cr.show_text(text)
    cr.restore()


def footer(cr, w, h, text, family="Sans"):
    """Small station name centred at the bottom edge."""
    if text:
        caption(cr, w, h, text, size=max(11.0, h * 0.04), alpha=0.55, y=h - max(14.0, h * 0.05),
                family=family)


def digital_time(cr, w, h, x, y, text, family="Sans"):
    """The digital time as the now-playing overlay shows it (light, white,
    with a soft shadow), centred on (x, y): for styles that draw it
    themselves, beneath their own hands."""
    s = max(0.35, min(w / 1920, h / 1080))
    px = 76 * s
    try:
        import gi
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Pango, PangoCairo
    except (ImportError, ValueError):
        Pango = PangoCairo = None
    cr.save()
    if PangoCairo is not None:
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription.from_string(f"{family}, Light {px:.1f}px"))
        layout.set_text(text, -1)
        _ink, logical = layout.get_pixel_extents()
        left, top = x - logical.width / 2, y - logical.height / 2

        def show(dx, dy):
            cr.move_to(left + dx, top + dy)
            PangoCairo.show_layout(cr, layout)
    else:
        cr.select_font_face(family, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(px * 0.8)
        ext = cr.text_extents(text)

        def show(dx, dy):
            cr.move_to(x - ext.width / 2 - ext.x_bearing + dx, y - ext.height / 2 - ext.y_bearing + dy)
            cr.show_text(text)
    cr.set_source_rgba(0, 0, 0, 0.55)
    show(2 * s, 2 * s)
    cr.set_source_rgba(1, 1, 1, 0.96)
    show(0, 0)
    cr.restore()


def _rounded(cr, x, y, w, h, r):
    r = min(r, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -TAU / 4, 0)
    cr.arc(x + w - r, y + h - r, r, 0, TAU / 4)
    cr.arc(x + r, y + h - r, r, TAU / 4, TAU / 2)
    cr.arc(x + r, y + r, r, TAU / 2, 3 * TAU / 4)
    cr.close_path()


class Style:
    id = ""
    label = ""
    # the style draws the station name itself even when the now-playing
    # overlay shows the logo or the song
    keeps_caption = False
    # the style draws the digital time itself, at the overlay's "clock" place
    # and beneath its own hands; the overlay then leaves it out. The window
    # sets ``show_time`` while the overlay would show the time.
    draws_time = False
    show_time = False
    # a style with hands (``draw_front``) leaves them out of its own picture
    # while the window draws them in a layer above the now-playing overlay,
    # so the hands pass in front of logo, cover and song lines
    hands_in_front = False
    # the font family of the style's own text and of the now-playing overlay
    font = "Sans"

    def draw(self, cr, w, h, frame):
        raise NotImplementedError

    def overlay_layout(self, w, h):
        """Where the now-playing overlay puts its parts on this style, or None
        for the usual places: a dict that may hold "logo" and "cover" as
        (x, y, size) squares, "text" as (centre x, top y, width) for centred
        song lines (with "align": "right", x is their right edge), "station"
        to name the station above them, "text_scale" for their size and "ink"
        (r, g, b) for dark text without a shadow, "backdrop" (x, y, radius)
        for a soft dark disc behind them, "clock" (x, y) for the centre of
        the clock and "clock_ink" (r, g, b) to draw it in dark ink. Parts
        left out keep their usual place. A dict with only "block_scale" (and
        maybe "clock") keeps the usual bottom-left block of cover and song
        lines, scaled by it."""
        return None


class Blank(Style):
    """No visualisation: a calm background with the station name."""
    id, label = "off", "Off (station name only)"

    def draw(self, cr, w, h, f):
        background(cr, w, h)
        caption(cr, w, h, f.caption, alpha=0.35)


class SpectrumBars(Style):
    """The classic LED spectrum analyser: green, yellow and red segments
    with falling peak caps."""
    id, label = "bars", "Spectrum analyser (classic)"

    GREEN, YELLOW, RED = rgb("#3DDC84"), rgb("#FFD23F"), rgb("#FF453A")

    def draw(self, cr, w, h, f):
        background(cr, w, h)
        footer(cr, w, h, f.caption)
        n = len(f.bands)
        margin_x, top, bottom = w * 0.06, h * 0.08, h * 0.14
        area_w, area_h = w - 2 * margin_x, h - top - bottom
        gap = max(1.0, area_w / n * 0.18)
        bw = area_w / n - gap
        seg_h = max(3.0, area_h / 32)
        segs = max(4, int(area_h / seg_h))
        seg_gap = max(1.0, seg_h * 0.25)
        for i, v in enumerate(f.bands):
            x = margin_x + i * (bw + gap) + gap / 2
            lit = int(v * segs + 0.5)
            for s in range(segs):
                pos = s / segs
                col = self.RED if pos > 0.85 else self.YELLOW if pos > 0.62 else self.GREEN
                y = top + area_h - (s + 1) * seg_h
                cr.set_source_rgba(*col, 0.95 if s < lit else 0.07)
                cr.rectangle(x, y + seg_gap / 2, bw, seg_h - seg_gap)
                cr.fill()
            p = int(f.peaks[i] * segs)
            if p > 0:
                pos = p / segs
                col = self.RED if pos > 0.85 else self.YELLOW if pos > 0.62 else self.GREEN
                cr.set_source_rgba(*_mix(col, (1, 1, 1), 0.4), 1)
                cr.rectangle(x, top + area_h - p * seg_h - seg_h + seg_gap / 2, bw, seg_h - seg_gap)
                cr.fill()


class VUMeters(Style):
    """Two backlit analogue VU meters with needles (left and right)."""
    id, label = "vu", "VU meters (classic)"

    SCALE = [-20, -10, -7, -5, -3, -2, -1, 0, 1, 2, 3]
    REF_DBFS = -18.0          # 0 VU, the usual broadcast alignment

    @staticmethod
    def _pos(vu):
        """VU reading -> 0..1 along the arc (the scale is linear in voltage)."""
        lo, hi = 10 ** (-20 / 20), 10 ** (3 / 20)
        v = 10 ** (max(-30.0, min(4.0, vu)) / 20)
        return max(-0.03, min(1.03, (v - lo) / (hi - lo)))

    def meters(self, w, h):
        """Position of the two meters: [(x, y, width, height, channel, name)]."""
        if w >= h * 1.2:
            mw = min(w * 0.44, h * 0.9 * 1.6)
            mh = mw / 1.6
            xs = [w / 2 - mw - w * 0.02, w / 2 + w * 0.02]
            ys = [(h - mh) / 2] * 2
        else:
            mh = min(h * 0.42, w * 0.9 / 1.6)
            mw = mh * 1.6
            xs = [(w - mw) / 2] * 2
            ys = [h / 2 - mh - h * 0.02, h / 2 + h * 0.02]
        return [(xs[ch], ys[ch], mw, mh, ch, name) for ch, name in enumerate(("L", "R"))]

    def draw(self, cr, w, h, f):
        background(cr, w, h)
        for x, y, mw, mh, ch, name in self.meters(w, h):
            self.face(cr, x, y, mw, mh, name)
            lx, ly, lr, lit = self.led(x, y, mw, mh, f.peak_db[ch] > -1.0)
            cr.arc(lx, ly, lr, 0, TAU)
            cr.set_source_rgb(*lit)
            cr.fill()
            cx, cy, ex, ey, width = self.needle(x, y, mw, mh, f.vu[ch] - self.REF_DBFS)
            cr.save()
            _rounded(cr, x, y, mw, mh, 8)
            cr.clip()
            cr.set_source_rgba(0, 0, 0, 0.18)
            cr.set_line_width(max(1.5, mh / 70))
            cr.move_to(cx + 3, cy + 3)
            cr.line_to(ex + 3, ey + 3)
            cr.stroke()
            cr.set_source_rgb(0.08, 0.06, 0.05)
            cr.set_line_width(width)
            cr.move_to(cx, cy)
            cr.line_to(ex, ey)
            cr.stroke()
            cr.restore()
            self.glass(cr, x, y, mw, mh)
        footer(cr, w, h, f.caption)

    def _geometry(self, x, y, w, h):
        # pivot below the face, arc in the upper part
        return x + w / 2, y + h * 1.05, h * 0.80, math.radians(-138), math.radians(-42)

    def needle(self, x, y, w, h, vu):
        """Needle from the pivot to its tip: (cx, cy, tip_x, tip_y, line width)."""
        cx, cy, r, a0, a1 = self._geometry(x, y, w, h)
        a = a0 + (a1 - a0) * self._pos(vu)
        return cx, cy, cx + math.cos(a) * r * 1.08, cy + math.sin(a) * r * 1.08, max(1.2, h / 90)

    @staticmethod
    def led(x, y, w, h, clip):
        """Peak LED: (x, y, radius, colour)."""
        return (x + w * 0.92, y + h * 0.84, max(3.0, h / 28),
                (1.0, 0.2, 0.15) if clip else (0.45, 0.20, 0.15))

    def face(self, cr, x, y, w, h, name):
        """The case, backlit face, scale and labels (everything that does not move)."""
        cr.set_source_rgb(0.08, 0.08, 0.09)
        _rounded(cr, x - 6, y - 6, w + 12, h + 12, 12)
        cr.fill()
        g = cairo.LinearGradient(x, y, x, y + h)
        g.add_color_stop_rgb(0, 0.99, 0.93, 0.78)
        g.add_color_stop_rgb(1, 0.90, 0.76, 0.50)
        cr.set_source(g)
        _rounded(cr, x, y, w, h, 8)
        cr.fill()
        cx, cy, r, a0, a1 = self._geometry(x, y, w, h)

        def ang(p):
            return a0 + (a1 - a0) * p

        cr.set_line_width(max(1.0, h / 120))
        cr.set_source_rgb(0.12, 0.10, 0.08)
        cr.arc(cx, cy, r, a0, ang(self._pos(0)))
        cr.stroke()
        cr.set_source_rgb(0.78, 0.10, 0.08)
        cr.set_line_width(max(2.0, h / 40))
        cr.arc(cx, cy, r, ang(self._pos(0)), a1)
        cr.stroke()
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(max(8.0, h / 14))
        for mark in self.SCALE:
            a = ang(self._pos(mark))
            red = mark > 0
            cr.set_source_rgb(*((0.78, 0.10, 0.08) if red else (0.12, 0.10, 0.08)))
            cr.set_line_width(max(1.0, h / 100))
            cr.move_to(cx + math.cos(a) * r, cy + math.sin(a) * r)
            cr.line_to(cx + math.cos(a) * (r + h * 0.07), cy + math.sin(a) * (r + h * 0.07))
            cr.stroke()
            if mark in (-20, -10, -7, -5, -3, 0, 3):
                label = f"{mark:+d}" if mark > 0 else str(mark)
                ext = cr.text_extents(label)
                tx = cx + math.cos(a) * (r + h * 0.15) - ext.width / 2 - ext.x_bearing
                ty = cy + math.sin(a) * (r + h * 0.15) - ext.y_bearing / 2
                cr.move_to(tx, ty)
                cr.show_text(label)
        cr.set_font_size(max(10.0, h / 7))
        cr.set_source_rgb(0.12, 0.10, 0.08)
        ext = cr.text_extents("VU")
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, y + h * 0.72)
        cr.show_text("VU")
        cr.set_font_size(max(8.0, h / 12))
        cr.move_to(x + w * 0.06, y + h * 0.9)
        cr.show_text(name)

    @staticmethod
    def glass(cr, x, y, w, h):
        g = cairo.LinearGradient(x, y, x, y + h * 0.5)
        g.add_color_stop_rgba(0, 1, 1, 1, 0.25)
        g.add_color_stop_rgba(1, 1, 1, 1, 0.0)
        cr.set_source(g)
        _rounded(cr, x, y, w, h * 0.5, 8)
        cr.fill()


class Oscilloscope(Style):
    """A green phosphor oscilloscope showing the waveform."""
    id, label = "scope", "Oscilloscope (classic)"

    PHOSPHOR = rgb("#39FF88")

    def draw(self, cr, w, h, f):
        background(cr, w, h, inner=(0.02, 0.06, 0.04), outer=(0.0, 0.02, 0.01))
        cr.set_line_width(1)
        cr.set_source_rgba(*self.PHOSPHOR, 0.08)
        for i in range(1, 10):
            cr.move_to(w * i / 10, 0)
            cr.line_to(w * i / 10, h)
        for i in range(1, 8):
            cr.move_to(0, h * i / 8)
            cr.line_to(w, h * i / 8)
        cr.stroke()
        cr.set_source_rgba(*self.PHOSPHOR, 0.18)
        cr.move_to(0, h / 2)
        cr.line_to(w, h / 2)
        cr.stroke()
        footer(cr, w, h, f.caption)
        wave = f.wave or [0.0, 0.0]
        n = len(wave)
        amp = h * 0.38
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for width, alpha in ((9, 0.06), (4, 0.18), (1.6, 0.95)):
            cr.set_line_width(width)
            cr.set_source_rgba(*self.PHOSPHOR, alpha)
            for i, v in enumerate(wave):
                x = w * i / max(1, n - 1)
                y = h / 2 - max(-1.0, min(1.0, v)) * amp
                (cr.move_to if i == 0 else cr.line_to)(x, y)
            cr.stroke()


class GlowWaves(Style):
    """Modern flowing light waves in the accent colour, cyan and magenta,
    blended additively around a thin centre line."""
    id, label = "glow", "Glow waves (modern)"

    def __init__(self):
        self.waves = [
            # colour, centre (0..1), width, frequency, speed, band group
            (None, 0.44, 0.13, 6.0, 1.3, 0),
            (rgb("#2EE6D6"), 0.56, 0.11, 8.0, -1.7, 1),
            (rgb("#FF2D95"), 0.60, 0.09, 7.0, 2.1, 2),
            (rgb("#7A5CFF"), 0.48, 0.12, 5.0, -1.1, 1),
            ((1.0, 1.0, 1.0), 0.52, 0.07, 9.0, 2.6, 2),
        ]
        self.amps = [0.0] * len(self.waves)

    def draw(self, cr, w, h, f):
        background(cr, w, h, inner=(0.06, 0.08, 0.13), outer=(0.02, 0.025, 0.04))
        footer(cr, w, h, f.caption)
        cy = h / 2
        # centre line, fading towards the ends
        g = cairo.LinearGradient(0, 0, w, 0)
        g.add_color_stop_rgba(0, 1, 1, 1, 0)
        g.add_color_stop_rgba(0.15, 1, 1, 1, 0.75)
        g.add_color_stop_rgba(0.85, 1, 1, 1, 0.75)
        g.add_color_stop_rgba(1, 1, 1, 1, 0)
        cr.set_source(g)
        cr.set_line_width(max(1.5, h / 300))
        cr.move_to(w * 0.08, cy)
        cr.line_to(w * 0.92, cy)
        cr.stroke()
        cr.set_operator(cairo.OPERATOR_SCREEN)
        steps = max(60, int(w / 6))
        for col, c, width, freq, phase, amp in self.params(f, h):
            for scale, alpha in ((1.3, 0.10), (1.0, 0.45)):
                pts = []
                for i in range(steps + 1):
                    u = i / steps
                    env = math.exp(-((u - c) / (width * scale)) ** 2)
                    pts.append((w * u, amp * scale * env * math.sin(u * freq * math.pi + phase)))
                cr.move_to(*((pts[0][0], cy - pts[0][1])))
                for x, y in pts[1:]:
                    cr.line_to(x, cy - y)
                for x, y in reversed(pts):
                    cr.line_to(x, cy + y)
                cr.close_path()
                g = cairo.LinearGradient(0, cy - amp, 0, cy + amp)
                g.add_color_stop_rgba(0, *col, alpha * 0.5)
                g.add_color_stop_rgba(0.5, *_mix(col, (1, 1, 1), 0.35), alpha)
                g.add_color_stop_rgba(1, *col, alpha * 0.5)
                cr.set_source(g)
                cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)

    def params(self, f, h):
        """Advance the wave amplitudes; returns the visible waves as
        [(colour, centre, width, frequency, phase, amplitude in pixels)]."""
        energy = (f.bass, f.mid, f.treble)
        out = []
        for k, (col, centre, width, freq, speed, grp) in enumerate(self.waves):
            col = col or f.accent
            target = min(1.0, energy[grp] * 1.4 + f.beat * 0.25)
            self.amps[k] += (target - self.amps[k]) * min(1.0, f.dt * 8)
            amp = self.amps[k] * h * 0.36
            if amp < 0.5:
                continue
            drift = 0.06 * math.sin(f.t * 0.35 + k * 1.7)
            out.append((col, centre + drift, width, freq, f.t * speed, amp))
        return out


class Nebula(Style):
    """Glowing particles and light trails that burst out on the beat,
    around a pulsing core."""
    id, label = "nebula", "Nebula particles (modern)"

    MAX = 320

    def __init__(self):
        self.parts = []
        self.rng = random.Random(7)
        self.spin = 0.0

    def _spawn(self, f, count):
        pink, warm = rgb("#FF5FA2"), (1.0, 0.92, 0.82)
        for _ in range(count):
            if len(self.parts) >= self.MAX:
                return
            a = self.rng.uniform(0, TAU)
            speed = self.rng.uniform(0.05, 0.25) * (0.6 + f.bass + f.beat)
            colour = self.rng.choice((f.accent, pink, warm, pink))
            life = self.rng.uniform(1.6, 3.6)
            self.parts.append([0.0, 0.0, math.cos(a) * speed, math.sin(a) * speed,
                               life, life, self.rng.uniform(0.6, 2.2), colour,
                               self.rng.uniform(-1.5, 1.5)])

    BG = ((0.16, 0.10, 0.12), (0.03, 0.02, 0.03))

    def step(self, f):
        """Advance the particles; returns [(x, y, nx, ny, size, colour, fade)]
        in units of min(width, height), relative to the centre."""
        dt = f.dt
        if not f.silent:
            self._spawn(f, int(2 + 60 * dt * (1 + 4 * f.mid)) + (int(18 * f.beat) if f.beat > 0.9 else 0))
        self.spin += dt * (0.2 + f.treble)
        alive, out = [], []
        for p in self.parts:
            x, y, vx, vy, life, total, size, col, curl = p
            life -= dt
            if life <= 0:
                continue
            # swirl: rotate the velocity a little each frame
            ang = curl * dt * 0.6
            vx, vy = vx * math.cos(ang) - vy * math.sin(ang), vx * math.sin(ang) + vy * math.cos(ang)
            nx, ny = x + vx * dt, y + vy * dt
            fade = min(1.0, life / total * 1.5) * min(1.0, (total - life) * 4)
            out.append((x, y, nx, ny, size, col, fade))
            p[:] = [nx, ny, vx, vy, life, total, size, col, curl]
            alive.append(p)
        self.parts = alive
        return out

    def orbs(self, f, w, h):
        """A few big soft orbs that drift with the spin: [(x, y, radius)]."""
        cx, cy, scale = w / 2, h / 2, min(w, h)
        out = []
        for k in range(5):
            a = self.spin * (0.5 + k * 0.17) + k * 1.3
            rad = scale * (0.18 + 0.08 * k)
            size = scale * (0.015 + 0.02 * f.treble)
            out.append((cx + math.cos(a) * rad, cy + math.sin(a * 1.3) * rad * 0.7, size * 3))
        return out

    @staticmethod
    def core(f, w, h):
        return min(w, h) * (0.05 + 0.10 * f.bass + 0.06 * f.beat) * 3

    def draw(self, cr, w, h, f):
        background(cr, w, h, *self.BG)
        footer(cr, w, h, f.caption)
        cx, cy, scale = w / 2, h / 2, min(w, h)
        cr.set_operator(cairo.OPERATOR_ADD)
        for x, y, nx, ny, size, col, fade in self.step(f):
            cr.set_source_rgba(*col, 0.35 * fade)
            cr.set_line_width(max(0.6, size * 0.7))
            cr.move_to(cx + x * scale, cy + y * scale)
            cr.line_to(cx + (nx + (nx - x) * 4) * scale, cy + (ny + (ny - y) * 4) * scale)
            cr.stroke()
            cr.set_source_rgba(*col, 0.8 * fade)
            cr.arc(cx + nx * scale, cy + ny * scale, size, 0, TAU)
            cr.fill()
        for ox, oy, r in self.orbs(f, w, h):
            g = cairo.RadialGradient(ox, oy, 0, ox, oy, r)
            g.add_color_stop_rgba(0, 1.0, 0.75, 0.85, 0.35)
            g.add_color_stop_rgba(1, 1.0, 0.75, 0.85, 0)
            cr.set_source(g)
            cr.arc(ox, oy, r, 0, TAU)
            cr.fill()
        # the core
        r = self.core(f, w, h)
        g = cairo.RadialGradient(cx, cy, 0, cx, cy, r)
        g.add_color_stop_rgba(0, 1, 1, 1, 0.95)
        g.add_color_stop_rgba(0.15, 1.0, 0.80, 0.90, 0.55)
        g.add_color_stop_rgba(1, *f.accent, 0)
        cr.set_source(g)
        cr.arc(cx, cy, r, 0, TAU)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)


class _Spectrum:
    """The bands, smoothed in time (fast up, slow down) and across neighbours,
    for shapes that should flow rather than flicker."""

    def __init__(self, rise=14.0, fall=2.5, blur=1):
        self.rise, self.fall, self.blur = rise, fall, blur
        self.values = []

    def update(self, f):
        bands = list(f.bands)
        n = len(bands)
        if len(self.values) != n:
            self.values = [0.0] * n
        for _ in range(self.blur):
            bands = [(bands[max(0, i - 1)] + 2 * bands[i] + bands[min(n - 1, i + 1)]) / 4 for i in range(n)]
        out = self.values
        for i, v in enumerate(bands):
            rate = self.rise if v > out[i] else self.fall
            out[i] += (v - out[i]) * min(1.0, f.dt * rate)
        return out

    def at(self, m):
        """Value at ``m`` in 0..1 (0: lowest band), linearly interpolated."""
        v = self.values
        if not v:
            return 0.0
        x = max(0.0, min(1.0, m)) * (len(v) - 1)
        i = int(x)
        j = min(i + 1, len(v) - 1)
        return v[i] + (v[j] - v[i]) * (x - i)


class LightRibbons(Style):
    """Translucent ribbons of fine light threads, cyan in front and magenta
    behind, that twist and swell with the music above a rippling water
    reflection. The bass lifts the middle of the ribbons, the treble their
    ends."""
    id, label = "ribbons", "Light ribbons (modern)"

    LINES = 24
    HORIZON = 0.70
    MIRROR = 2.2          # the reflection is squashed by this, as seen at a low angle
    # base y (0..1 of h), wave frequency, wave speed, twist frequency, twist speed,
    # width (0..1 of h), band group, colour in front, colour behind
    RIBBONS = (
        (0.52, 1.05, 0.33, 1.35, 0.50, 0.085, 0, rgb("#2EC8FF"), rgb("#B03CFF")),
        (0.55, 1.55, -0.42, 1.90, -0.66, 0.065, 1, rgb("#3A6BFF"), rgb("#FF3FC8")),
        (0.49, 0.80, 0.24, 1.10, 0.38, 0.075, 2, rgb("#7FE8FF"), rgb("#8A4DFF")),
        (0.57, 2.10, 0.52, 2.50, 0.88, 0.045, 1, rgb("#24A0FF"), rgb("#FF5FA8")),
    )

    def __init__(self):
        self.spectrum = _Spectrum(blur=3)
        self.energy = [0.0, 0.0, 0.0]
        self.phase = [0.0] * len(self.RIBBONS)
        self.twist = [k * 1.7 for k in range(len(self.RIBBONS))]
        self.glow = 0.0

    def params(self, f, h):
        """Advance the ribbons; returns [(y0, amplitude, frequency, phase, width,
        twist frequency, twist phase, spectrum gain, front, back)] in pixels."""
        self.spectrum.update(f)
        for g, v in enumerate((f.bass, f.mid, f.treble)):
            self.energy[g] += (v - self.energy[g]) * min(1.0, f.dt * 4)
        level = sum(self.energy) / 3
        self.glow += (min(1.0, level * 1.5 + f.beat * 0.4) - self.glow) * min(1.0, f.dt * 6)
        pace = 0.35 + 1.4 * level
        out = []
        for k, (y0, freq, speed, tfreq, tspeed, width, grp, front, back) in enumerate(self.RIBBONS):
            e = self.energy[grp]
            self.phase[k] += f.dt * speed * pace
            self.twist[k] += f.dt * tspeed * (0.5 + pace)
            out.append((h * (y0 + 0.015 * math.sin(f.t * 0.21 + k)),
                        h * (0.035 + 0.11 * e + 0.035 * f.beat),
                        freq, self.phase[k],
                        h * width * (0.65 + 0.9 * e),
                        tfreq, self.twist[k],
                        h * (0.10 + 0.08 * e),
                        front, back))
        return out

    def spec_at(self, u):
        """Spectrum along the ribbons: bass in the middle, treble at the ends."""
        return self.spectrum.at(abs(2 * u - 1))

    @staticmethod
    def centre(r, u, spec):
        y0, amp, freq, phase = r[:4]
        return (y0 + amp * (0.7 * math.sin(TAU * freq * u + phase)
                            + 0.3 * math.sin(TAU * freq * 2.3 * u - 1.3 * phase)) - r[7] * spec)

    def draw(self, cr, w, h, f):
        ribbons = self.params(f, h)
        yh = h * self.HORIZON
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgb(0, 0.01, 0.02, 0.07)
        g.add_color_stop_rgb(self.HORIZON, 0.02, 0.05, 0.16)
        g.add_color_stop_rgb(min(1.0, self.HORIZON + 0.01), 0.01, 0.02, 0.07)
        g.add_color_stop_rgb(1, 0.0, 0.005, 0.02)
        cr.set_source(g)
        cr.paint()
        steps = max(48, int(w / 8))
        lines = self.LINES // 3
        specs = [self.spec_at(i / steps) for i in range(steps + 1)]

        def ribbons_paths(alpha):
            for r in ribbons:
                width, tfreq, tphase, front, back = r[4], r[5], r[6], r[8], r[9]
                for j in range(lines):
                    s = -1 + 2 * j / (lines - 1)
                    pts = []
                    for i in range(steps + 1):
                        u = i / steps
                        phi = TAU * tfreq * u + tphase
                        wd = width * (0.6 + 0.4 * math.sin(TAU * 0.7 * u + 0.5 * tphase))
                        pts.append((w * u, self.centre(r, u, specs[i])
                                    + wd * (s * math.cos(phi) + 0.15 * s * s * math.sin(phi))))
                    mid = math.cos(TAU * tfreq * 0.5 + tphase)
                    cr.set_source_rgba(*_mix(back, front, 0.5 + 0.5 * mid), alpha)
                    cr.move_to(*pts[0])
                    for p in pts[1:]:
                        cr.line_to(*p)
                    cr.stroke()

        cr.set_operator(cairo.OPERATOR_ADD)
        cr.set_line_width(max(1.0, h / 700))
        ribbons_paths(0.5)
        # the reflection: mirrored about the horizon, squashed and dimmer
        cr.save()
        cr.rectangle(0, yh, w, h - yh)
        cr.clip()
        cr.translate(0, yh)
        cr.scale(1, -1 / self.MIRROR)
        cr.translate(0, -yh)
        cr.set_line_width(max(2.0, h / 250) * self.MIRROR)
        ribbons_paths(0.2)
        cr.restore()
        cr.set_operator(cairo.OPERATOR_OVER)
        footer(cr, w, h, f.caption)


class Pulsar(Style):
    """A dark core whose rim bursts into layered colour flames shaped by the
    spectrum, with light spokes, orbiting curves, star dust and purple
    waves at the edges."""
    id, label = "pulsar", "Pulsar (modern)"

    MAX = 260
    # colour, turn offset, turn speed, gain (core radii), opacity, sharpness;
    # drawn in this order, each over the ones before
    LAYERS = (
        (rgb("#18D8FF"), 0.62, -0.012, 1.50, 0.80, 2.6),
        (rgb("#FF2E4D"), 0.00, 0.010, 1.30, 0.85, 1.3),
        (rgb("#2B5BFF"), 0.80, 0.018, 0.90, 0.70, 1.8),
        (rgb("#FF2FA0"), 0.30, -0.016, 1.00, 0.75, 1.6),
        (rgb("#FF9A2E"), 0.12, 0.022, 0.50, 0.45, 1.8),
    )
    # colour, radius (core radii), centre drift, speed
    ORBITS = (
        (rgb("#FFD23F"), 2.05, 0.10, 0.11),
        (rgb("#3DFF7A"), 2.45, 0.13, -0.08),
        (rgb("#2EE6D6"), 1.55, 0.06, 0.14),
    )
    SPOKES = 144

    def __init__(self):
        self.spectrum = _Spectrum(rise=16.0, fall=3.0, blur=3)
        self.rng = random.Random(11)
        self.parts = []
        self.energy = [0.0, 0.0, 0.0]
        self.turn = [0.0] * len(self.LAYERS)
        self.orbit = [k * 2.1 for k in range(len(self.ORBITS))]
        self.spin = 0.0
        self.aura = 0.0
        self.pulse = 0.0

    def params(self, f, w, h):
        """Advance the state; returns a dict with everything in pixels."""
        self.spectrum.update(f)
        for g, v in enumerate((f.bass, f.mid, f.treble)):
            self.energy[g] += (v - self.energy[g]) * min(1.0, f.dt * 5)
        bass, mid, treble = self.energy
        level = (bass + mid + treble) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 10)
        scale = min(w, h)
        r0 = scale * 0.16 * (1 + 0.07 * self.pulse)
        self.spin += f.dt * (0.02 + 0.05 * level)
        self.aura += f.dt * (0.15 + 0.6 * level)
        layers = []
        for k, (col, off, speed, gain, alpha, sharp) in enumerate(self.LAYERS):
            self.turn[k] += f.dt * speed * (1 + 3 * level)
            layers.append((off + self.turn[k], r0 * gain * (0.45 + 0.5 * level + 0.25 * self.pulse),
                           alpha, sharp, col))
        orbits = []
        for k, (col, rad, drift, speed) in enumerate(self.ORBITS):
            self.orbit[k] += f.dt * speed * (1 + 2 * mid)
            a = self.orbit[k]
            orbits.append((w / 2 + math.cos(a * 1.3 + k) * drift * scale,
                           h / 2 + math.sin(a + 2 * k) * drift * scale * 0.7,
                           r0 * rad * (1 + 0.18 * bass), a * 2.0,
                           0.10 + 0.16 * mid, 0.05 + 0.12 * treble, -a * 3.1 + k, col))
        return {"r0": r0, "layers": layers, "orbits": orbits, "spin": self.spin,
                "aura": (max(w, h) * 0.47 * (1 - 0.03 * self.pulse), self.aura),
                "pulse": self.pulse, "level": level}

    def spec_at(self, turns):
        """Spectrum around the circle (mirrored: bass at the offset, treble opposite)."""
        return self.spectrum.at(1 - abs(2 * (turns % 1.0) - 1))

    def step(self, f, r0, scale):
        """Advance the star dust; returns [(x, y, size, colour, fade)] in pixels
        relative to the centre."""
        dt = f.dt
        if not f.silent:
            n = int(1 + 40 * dt * (1 + 3 * f.treble)) + (int(14 * f.beat) if f.beat > 0.9 else 0)
            palette = ((1, 1, 1), rgb("#FFD23F"), rgb("#3DFF7A"), rgb("#18D8FF"), rgb("#FF2FA0"))
            for _ in range(n):
                if len(self.parts) >= self.MAX:
                    break
                a = self.rng.uniform(0, TAU)
                speed = self.rng.uniform(0.04, 0.2) * (0.5 + f.bass + f.beat)
                life = self.rng.uniform(1.5, 4.0)
                self.parts.append([a, 1.0 + self.rng.uniform(0, 0.1), speed, life, life,
                                   self.rng.uniform(0.6, 1.8), self.rng.choice(palette)])
        out, alive = [], []
        for p in self.parts:
            a, d, speed, life, total, size, col = p
            life -= dt
            if life <= 0:
                continue
            d += speed * dt * scale / max(1.0, r0)
            a += dt * 0.05
            p[:] = [a, d, speed, life, total, size, col]
            alive.append(p)
            fade = min(1.0, life / total * 1.5) * min(1.0, (total - life) * 3)
            out.append((math.cos(a) * d * r0, math.sin(a) * d * r0, size * scale / 540, col, fade))
        self.parts = alive
        return out

    @staticmethod
    def orbit_radius(o, a):
        _cx, _cy, rad, p2, a2, a3, p3, _col = o
        return rad * (1 + a2 * math.sin(2 * a + p2) + a3 * math.sin(3 * a + p3))

    def draw(self, cr, w, h, f):
        p = self.params(f, w, h)
        cx, cy, r0 = w / 2, h / 2, p["r0"]
        cr.set_source_rgb(0.0, 0.0, 0.01)
        cr.paint()
        steps = 120
        # purple waves at the edges
        base, ph = p["aura"]
        cr.set_operator(cairo.OPERATOR_ADD)
        cr.set_line_width(max(1.0, h / 600))
        for k in range(6):
            cr.set_source_rgba(0.55, 0.2, 1.0, 0.35)
            for i in range(steps + 1):
                a = i / steps
                rr = base * (1 + 0.05 * math.sin(3 * TAU * a + ph) + 0.035 * math.sin(5 * TAU * a - 1.3 * ph)) \
                    + k * h / 140
                x, y = cx + math.sin(a * TAU) * rr, cy - math.cos(a * TAU) * rr
                (cr.move_to if i == 0 else cr.line_to)(x, y)
            cr.stroke()
        # colour flames
        for turn, gain, alpha, sharp, col in p["layers"]:
            for i in range(steps + 1):
                a = i / steps
                rr = r0 + gain * self.spec_at(a - turn) ** sharp + r0 * 0.04 * math.sin(a * TAU * 5 + f.t)
                x, y = cx + math.sin(a * TAU) * rr, cy - math.cos(a * TAU) * rr
                (cr.move_to if i == 0 else cr.line_to)(x, y)
            cr.close_path()
            g = cairo.RadialGradient(cx, cy, r0, cx, cy, r0 + gain)
            g.add_color_stop_rgba(0, 1, 1, 1, alpha)
            g.add_color_stop_rgba(0.12, *col, alpha)
            g.add_color_stop_rgba(1, *col, alpha * 0.6)
            cr.set_source(g)
            cr.fill()
        # spokes
        cr.set_line_width(max(1.0, h / 900))
        cr.set_source_rgba(0.6, 0.95, 1.0, 0.25)
        for i in range(0, self.SPOKES, 2):
            a = i / self.SPOKES + p["spin"]
            length = r0 * (1.3 + 1.8 * self.spec_at(i / self.SPOKES))
            s, c = math.sin(a * TAU), -math.cos(a * TAU)
            cr.move_to(cx + s * r0, cy + c * r0)
            cr.line_to(cx + s * length, cy + c * length)
        cr.stroke()
        cr.set_operator(cairo.OPERATOR_OVER)
        # the core
        cr.set_source_rgb(0.0, 0.01, 0.03)
        cr.arc(cx, cy, r0, 0, TAU)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_ADD)
        cr.set_source_rgba(0.5, 0.95, 1.0, 0.9)
        cr.set_line_width(max(1.5, h / 400))
        cr.arc(cx, cy, r0, 0, TAU)
        cr.stroke()
        # orbits
        cr.set_line_width(max(1.0, h / 600))
        for o in p["orbits"]:
            cr.set_source_rgba(*o[7], 0.8)
            for i in range(steps + 1):
                a = i / steps * TAU
                rr = self.orbit_radius(o, a)
                (cr.move_to if i == 0 else cr.line_to)(o[0] + math.cos(a) * rr, o[1] + math.sin(a) * rr)
            cr.close_path()
            cr.stroke()
        for x, y, size, col, fade in self.step(f, r0, min(w, h)):
            cr.set_source_rgba(*col, 0.9 * fade)
            cr.arc(cx + x, cy + y, size, 0, TAU)
            cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)
        footer(cr, w, h, f.caption)


class _Scene(Style):
    """Base of the slow painted scenes (supernova, sunset, aurora).

    The picture is drawn entirely by a fragment shader
    (:mod:`lindvb.ui.gpuvisuals`); the CPU only smooths the music into a few
    numbers per frame. Every movement comes from the music: ``speed``
    follows the loudness and jumps on each beat, and both clocks only run
    with it, so the scenes stand still in silence, drift with quiet music
    and surge forward on the beat. ``clock`` drives the large, slow
    movements, ``motion`` (in seconds of music) the small ones such as
    twinkling stars."""

    PACE = 0.1                    # clock units per second at a speed of 1
    EASE = 2.5                    # how quickly the energies follow (1/s)

    def __init__(self):
        self.spectrum = _Spectrum(rise=6.0, fall=1.2, blur=3)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.speed = 0.0
        self.clock = 0.0
        self.motion = 0.0
        self.presence = 0.0       # 1 while music plays, sinks to 0 when it stops

    FADE_IN, FADE_OUT = 2.0, 8.0  # seconds for ``presence`` to come and go

    def params(self, f):
        """Advance the state; returns (clock, bass, mid, treble, pulse, level)."""
        self.spectrum.update(f)
        for g, v in enumerate((f.bass, f.mid, f.treble)):
            self.energy[g] += (v - self.energy[g]) * min(1.0, f.dt * self.EASE)
        bass, mid, treble = self.energy
        level = (bass + mid + treble) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 4)
        target = min(1.8, 1.8 * level + 0.9 * f.beat)
        self.speed += (target - self.speed) * min(1.0, f.dt * 3.0)
        self.clock += f.dt * self.PACE * self.speed
        self.motion += f.dt * self.speed
        if not f.silent and level > 0.01:
            self.presence = min(1.0, self.presence + f.dt / self.FADE_IN)
        else:
            self.presence = max(0.0, self.presence - f.dt / self.FADE_OUT)
        return self.clock, bass, mid, treble, self.pulse, level

    # -- without OpenGL: a simpler version of the scene, drawn with cairo, that
    # follows the music like the shader (veils, rays, clouds, band, mountains) --
    def draw(self, cr, w, h, f):
        p = self.params(f)
        self.sketch(cr, w, h, *p)
        footer(cr, w, h, f.caption)

    def sketch(self, cr, w, h, clock, bass, mid, treble, pulse, level):
        raise NotImplementedError


def _glow(cr, x, y, r, stops):
    g = cairo.RadialGradient(x, y, 0, x, y, max(1.0, r))
    for pos, col, alpha in stops:
        g.add_color_stop_rgba(pos, *col, alpha)
    cr.set_source(g)
    cr.arc(x, y, max(1.0, r), 0, TAU)
    cr.fill()


def _stars(cr, w, h, t, count, seed=0, alpha=1.0):
    """Stars at fixed places that light up and fade with the clock ``t``."""
    rnd = random.Random(seed)
    for _ in range(count):
        x, y = rnd.random() * w, rnd.random() * h
        ph, sp = rnd.random() * TAU, 0.5 + rnd.random()
        a = alpha * max(0.0, math.sin(t * sp + ph)) ** 2
        if a > 0.02:
            cr.set_source_rgba(1, 1, 1, 0.8 * a)
            cr.arc(x, y, 1.0 + rnd.random(), 0, TAU)
            cr.fill()


class Supernova(_Scene):
    """An exploding star: veils of glowing gas in orange, yellow, violet,
    pink, blue and turquoise are born at random places in the white-hot core
    and drift outwards, growing more transparent until they vanish while new
    ones follow, so the star keeps spreading without ever getting bigger.
    Behind it a spiral galaxy turns slowly and stars light up and go out.
    When the music stops the veils thin out, a last flash fills the screen,
    then all goes dark and a single star twinkles where the supernova was.
    Veils are born only while music plays; their strength and colours come
    from the music of their birth, the spectrum sets their brightness around
    the star (bass at the top, treble at the bottom), the beat makes the
    core flare."""
    id, label = "supernova", "Supernova (opus)"

    PACE = 0.10
    FADE_OUT = 10.0
    VEILS = 9             # veils alive at once, as in the shader
    FLOW = 1.1            # veil lives per clock unit

    def __init__(self):
        super().__init__()
        self.flow = 0.0
        self.drive = 0.0
        self.veils = [0.5] * self.VEILS
        self.hues = [0.5] * self.VEILS
        self.tone = 0.5
        self.born = [None] * self.VEILS

    def params(self, f):
        """Also decides, when a veil is born, how strong it gets and its
        colours: the music of that moment, smoothed, so a loud passage sends
        out bright, thick veils, a bass-heavy one warm orange and yellow
        veils, a bright one pink, blue and turquoise ones; they then drift
        outwards unchanged. Veils are only born while music plays."""
        p = super().params(f)
        bass, mid, treble, pulse, level = p[1], p[2], p[3], p[4], p[5]
        target = min(1.6, 0.1 + 1.3 * level + 0.6 * pulse)
        self.drive += (target - self.drive) * min(1.0, f.dt * 1.5)
        tone = 0.5 + 1.5 * (treble - bass) / max(0.05, bass + mid + treble)
        self.tone += (min(1.0, max(0.0, tone)) - self.tone) * min(1.0, f.dt * 1.5)
        self.flow = p[0] * self.FLOW
        for k in range(self.VEILS):
            gen = math.floor(self.flow + k / self.VEILS)
            if gen != self.born[k]:
                self.born[k] = gen
                self.veils[k] = self.drive
                self.hues[k] = self.tone
        return p

    WARM = ((1.0, 0.55, 0.15), (1.0, 0.85, 0.3), (0.75, 0.3, 0.9))
    COOL = ((1.0, 0.35, 0.65), (0.3, 0.5, 1.0), (0.2, 0.9, 0.85))

    def _veil_colour(self, k, tone):
        a, b = self.WARM[k % 3], self.COOL[k % 3]
        return _mix(a, b, tone)

    def sketch(self, cr, w, h, clock, bass, mid, treble, pulse, level):
        cr.set_source_rgb(0.0, 0.0, 0.01)
        cr.paint()
        cx, cy, s = w / 2, h / 2, min(w, h)
        pr = self.presence
        # stars that light up and go out with the music's own clock
        _stars(cr, w, h, self.motion, 40, seed=11)
        cr.set_operator(cairo.OPERATOR_ADD)
        r0 = s * 0.30 * (0.35 + 0.65 * pr) * (1 + 0.15 * bass + 0.1 * pulse)
        # veils: born in the core with the music of their birth, they drift
        # outwards and fade while new ones follow
        for k in range(self.VEILS):
            age = (self.flow + k / self.VEILS) % 1.0
            gen = self.born[k] or 0
            rnd = random.Random(gen * 31 + k)
            ang = rnd.random() * TAU
            off = r0 * 0.35 * rnd.random() * (0.3 + age)
            x, y = cx + math.cos(ang) * off, cy + math.sin(ang) * off
            r = r0 * (0.35 + 1.6 * age)
            a = min(1.0, self.veils[k]) * (1.0 - age) * (0.25 + 0.75 * min(1.0, age * 5)) * pr
            if a < 0.01:
                continue
            col = self._veil_colour(k, self.hues[k])
            _glow(cr, x, y, r, ((0, col, 0.0), (0.55, col, 0.35 * a), (0.85, col, 0.55 * a),
                                (1, col, 0.0)))
        # the spectrum around the star: bass at the top, treble at the bottom
        n = 24
        for i in range(n):
            m = i / (n - 1)
            v = self.spectrum.at(m)
            if v < 0.03:
                continue
            for side in (-1, 1):
                ang = -TAU / 4 + side * m * TAU / 2
                d = r0 * (0.9 + 0.5 * v)
                col = _mix((1.0, 0.6, 0.2), (0.4, 0.6, 1.0), m)
                _glow(cr, cx + math.cos(ang) * d, cy + math.sin(ang) * d, r0 * (0.12 + 0.25 * v),
                      ((0, col, 0.5 * v * pr), (1, col, 0.0)))
        # the white-hot core flares on the beat
        _glow(cr, cx, cy, r0 * (0.9 + 0.3 * level), ((0, (1.0, 0.95, 0.85), 0.8 * pr),
                                                     (0.4, (1.0, 0.6, 0.2), 0.4 * pr),
                                                     (1, (0.9, 0.2, 0.3), 0.0)))
        _glow(cr, cx, cy, r0 * (0.2 + 0.35 * pulse), ((0, (1, 1, 1), 0.3 + 0.7 * pr),
                                                     (1, (1, 0.9, 0.7), 0.0)))
        # in silence: a single star twinkles where the supernova was
        if pr < 1.0:
            tw = 0.6 + 0.4 * math.sin(self.motion * 3 + 1.3 * (1 - pr) * 10)
            _glow(cr, cx, cy, s * 0.02 * (1 + tw), ((0, (1, 1, 1), (1 - pr) * tw), (1, (0.7, 0.8, 1), 0.0)))
        cr.set_operator(cairo.OPERATOR_OVER)


class OccasusSolis(_Scene):
    """A sunset (lat. *occasus solis*): a small sun low over the horizon in
    an orange and red sky, a fan of rays turning slowly around it and clouds
    lit gold from below drifting from left to right. The spectrum shapes the
    rays from left (bass) to right (treble) and thickens the clouds above
    it, the mids stir the clouds, the bass sets the glow of the sun. New
    clouds coming in from the left are grown from the music: the louder,
    the cloudier. Clouds and rays only move while music plays, faster when
    it is loud and with a push on every beat; when the music stops no new
    clouds form, the ones there dissolve, the rays fade away and the sun
    slowly sets."""
    id, label = "sunset", "Occasus solis (opus)"

    PACE = 0.40
    COLUMNS = 32          # cloud columns across the screen, as in the shader
    DRIFT = 0.032         # screen widths per second at a speed of 1

    def __init__(self, seed=None):
        super().__init__()
        self.rng = random.Random(seed)
        self.drift = 0.0          # screen widths the clouds have moved to the right
        self.cfrac = 0.0          # fraction of a column
        self.drive = 0.35
        self.clouds = [self._next(0.5) for _ in range(self.COLUMNS + 8)]

    def _next(self, prev):
        """How cloudy (0..1) the next stretch of sky coming in from the left is:
        the music of the moment, smoothed, with some chance in it."""
        target = min(1.0, self.drive * (0.6 + 0.8 * self.rng.random()))
        return prev + (target - prev) * 0.45

    def params(self, f):
        p = super().params(f)
        level, pulse = p[5], p[4]
        self.drive += (min(1.0, 0.15 + 1.1 * level + 0.3 * pulse) - self.drive) * min(1.0, f.dt * 1.0)
        step = f.dt * self.DRIFT * self.speed
        self.drift += step
        self.cfrac += step * self.COLUMNS
        while self.cfrac >= 1.0:
            self.cfrac -= 1.0
            self.clouds.pop()
            self.clouds.insert(0, self._next(self.clouds[0]))
        return p
    SUN = (0.5, 0.86)             # position, 0..1 of the width and the height
    SET = 0.24                    # how far the sun sinks when the music stops

    @property
    def sun(self):
        """Where the sun stands: low over the horizon while music plays; when
        it stops the sun slowly sets below the bottom edge, and rises again
        when the music comes back."""
        pr = self.presence
        return self.SUN[0], self.SUN[1] + self.SET * (1.0 - pr * pr * (3 - 2 * pr))

    def sketch(self, cr, w, h, clock, bass, mid, treble, pulse, level):
        pr = self.presence
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgb(0, *_mix((0.10, 0.10, 0.22), (0.42, 0.33, 0.45), pr))
        g.add_color_stop_rgb(0.45, *_mix((0.35, 0.22, 0.30), (0.93, 0.55, 0.32), pr))
        g.add_color_stop_rgb(0.8, *_mix((0.55, 0.25, 0.15), (1.0, 0.45, 0.12), pr))
        g.add_color_stop_rgb(1, *_mix((0.40, 0.12, 0.08), (0.85, 0.2, 0.08), pr))
        cr.set_source(g)
        cr.paint()
        ux, uy = self.sun
        sx, sy = w * ux, h * uy
        cr.set_operator(cairo.OPERATOR_ADD)
        # the fan of rays turning around the sun: bass on the left, treble on the right
        rays = 18
        cr.save()
        cr.translate(sx, sy)
        for i in range(rays):
            ang = TAU / 2 + (i + 0.5) / rays * TAU / 2 + 0.25 * math.sin(clock * 2.0 + i)
            m = (math.cos(ang) + 1) / 2
            v = self.spectrum.at(1.0 - m)
            a = (0.05 + 0.4 * v) * pr
            if a < 0.01:
                continue
            length = h * (0.5 + 0.9 * v)
            spread = 0.035 + 0.03 * v
            g = cairo.LinearGradient(0, 0, math.cos(ang) * length, math.sin(ang) * length)
            g.add_color_stop_rgba(0, 1.0, 0.85, 0.5, a)
            g.add_color_stop_rgba(1, 1.0, 0.6, 0.3, 0.0)
            cr.set_source(g)
            cr.move_to(0, 0)
            cr.arc(0, 0, length, ang - spread, ang + spread)
            cr.close_path()
            cr.fill()
        cr.restore()
        _glow(cr, sx, sy, h * (0.4 + 0.25 * bass + 0.1 * pulse),
              ((0, (1.0, 0.8, 0.4), 0.3 + 0.35 * pr), (1, (1.0, 0.4, 0.1), 0.0)))
        cr.set_operator(cairo.OPERATOR_OVER)
        _glow(cr, sx, sy, h * (0.03 + 0.01 * pulse), ((0, (1, 1, 0.95), 1.0), (0.8, (1, 0.95, 0.75), 1.0),
                                                      (1, (1, 0.85, 0.5), 0.0)))
        # clouds lit gold from below, drifting from left to right
        col_w = w / self.COLUMNS
        for i, c in enumerate(self.clouds):
            x = (i - 4 + self.cfrac) * col_w
            if x < -col_w * 3 or x > w + col_w * 3:
                continue
            v = self.spectrum.at(min(1.0, max(0.0, x / w)))
            dens = c * (0.5 + 0.7 * v + 0.3 * mid)
            if dens < 0.05:
                continue
            rnd = random.Random(int(self.drift * self.COLUMNS) - i)
            y = h * (0.18 + 0.25 * rnd.random()) + h * 0.02 * math.sin(clock * 3 + i * 0.7) * mid
            rx, ry = col_w * (1.4 + 1.5 * dens), h * (0.025 + 0.05 * dens)
            g = cairo.LinearGradient(0, y - ry, 0, y + ry)
            g.add_color_stop_rgba(0, 0.45, 0.30, 0.38, 0.0)
            g.add_color_stop_rgba(0.5, 0.55, 0.32, 0.36, 0.7 * dens)
            g.add_color_stop_rgba(1, 1.0, 0.75, 0.35, 0.8 * dens)
            cr.save()
            cr.translate(x, y)
            cr.scale(rx, ry)
            cr.arc(0, 0, 1, 0, TAU)
            cr.restore()
            cr.set_source(g)
            cr.fill()
        # the horizon
        cr.set_source_rgb(0.12, 0.05, 0.06)
        cr.rectangle(0, h * 0.93, w, h * 0.07)
        cr.fill()


class AuroraBorealis(_Scene):
    """Northern lights over snowy mountains: a band of light whose lower edge
    is a free curve that slowly changes its shape and wanders across the sky.
    It glows most at one end, yellow-green, then turns turquoise and finally
    pink or violet, with rays reaching upwards. Behind the mountains there is
    a yellow-green glow; the mountains move slowly from right to left, the
    new hills and peaks coming in grown from the music (higher and steeper
    with the bass, a peak on a strong beat); snow drifts and glitters on the
    slopes, and stars light up at random places and fade away. Each part of
    the band brightens with its part of the spectrum, the bass lengthens its
    rays and the beat makes it flare. Nothing moves in silence; when the
    music stops the aurora fades away, the stars dim and the mountains sink
    until only the deep blue night sky with a few stars is left."""
    id, label = "aurora", "Aurora borealis (opus)"

    PACE = 0.40
    RIDGE = 48            # height points of the mountains, as in the shader
    VISIBLE = 40          # of them across the width of the screen
    SCROLL = 0.85         # points per second at a speed of 1

    def __init__(self, seed=None):
        super().__init__()
        self.rng = random.Random(seed)
        self.scroll = 0.0         # fraction of a point scrolled to the left
        self.world = 0.0          # points scrolled in total
        self.trend = 0.0
        h = 0.10
        self.ridge = []
        for _ in range(self.RIDGE):
            h = self._next(h, 0.0, 0.0)
            self.ridge.append(h)

    def _next(self, h, bass, beat):
        """The height (0..1 of the screen above the bottom edge) of the next
        point coming in from the right: a calm random walk for the hills,
        steeper and higher with the bass, a peak on a strong beat."""
        rng = self.rng
        self.trend += rng.gauss(0.0, 0.012 + 0.03 * bass) - 0.25 * self.trend
        h += self.trend + 0.12 * (0.08 + 0.08 * bass - h)
        if beat > 0.8 and rng.random() < 0.5:
            h += 0.04 + 0.06 * beat * rng.random()
        return max(0.02, min(0.26, h))

    def params(self, f):
        p = super().params(f)
        bass, pulse = p[1], p[4]
        step = f.dt * self.SCROLL * self.speed
        self.scroll += step
        self.world += step
        while self.scroll >= 1.0:
            self.scroll -= 1.0
            self.ridge.pop(0)
            self.ridge.append(self._next(self.ridge[-1], bass, max(pulse, f.beat)))
        return p

    def sketch(self, cr, w, h, clock, bass, mid, treble, pulse, level):
        pr = self.presence
        g = cairo.LinearGradient(0, 0, 0, h)
        g.add_color_stop_rgb(0, 0.01, 0.03, 0.12)
        g.add_color_stop_rgb(1, *_mix((0.02, 0.06, 0.20), (0.05, 0.22, 0.30), pr))
        cr.set_source(g)
        cr.paint()
        _stars(cr, w, h * 0.7, self.motion, 50, seed=5, alpha=0.4 + 0.6 * pr)
        cr.set_operator(cairo.OPERATOR_ADD)
        # the band of light: a free curve as its lower edge, rays reaching up;
        # each part brightens with its part of the spectrum
        strips = 40
        sw = w / strips
        for i in range(strips):
            m = (i + 0.5) / strips
            v = self.spectrum.at(m)
            a = (0.1 + 0.8 * v + 0.3 * pulse) * pr
            if a < 0.01:
                continue
            x, x1 = round(i * sw), round((i + 1) * sw)
            base = h * (0.48 + 0.10 * math.sin(m * 4.0 + clock * 2.5)
                        + 0.05 * math.sin(m * 9.0 - clock * 4.0))
            ray = h * (0.12 + 0.30 * bass + 0.15 * v)
            if m < 0.5:
                col = _mix((0.55, 1.0, 0.35), (0.2, 0.95, 0.8), m * 2)
            else:
                col = _mix((0.2, 0.95, 0.8), (0.85, 0.3, 0.85), (m - 0.5) * 2)
            g = cairo.LinearGradient(0, base - ray, 0, base)
            g.add_color_stop_rgba(0, *col, 0.0)
            g.add_color_stop_rgba(0.8, *col, 0.45 * min(1.0, a))
            g.add_color_stop_rgba(1, *col, 0.0)
            cr.set_source(g)
            cr.set_antialias(cairo.ANTIALIAS_NONE)   # no seams between the strips
            cr.rectangle(x, base - ray, x1 - x, ray)
            cr.fill()
            cr.set_antialias(cairo.ANTIALIAS_DEFAULT)
        # the glow behind the mountains
        g = cairo.LinearGradient(0, h * 0.55, 0, h)
        g.add_color_stop_rgba(0, 0.5, 1.0, 0.3, 0.0)
        g.add_color_stop_rgba(1, 0.5, 1.0, 0.3, 0.25 * pr * (0.5 + level))
        cr.set_source(g)
        cr.rectangle(0, h * 0.55, w, h * 0.45)
        cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)
        # the mountains move from right to left and sink when the music stops
        sink = h * 0.3 * (1.0 - pr)
        step = w / (self.VISIBLE - 1)
        cr.move_to(0, h)
        for i, r in enumerate(self.ridge):
            x = (i - self.scroll) * step
            cr.line_to(x, h - r * h * 1.4 + sink)
            if x > w:
                break
        cr.line_to(w, h)
        cr.close_path()
        g = cairo.LinearGradient(0, h * 0.6, 0, h)
        g.add_color_stop_rgb(0, 0.75, 0.82, 0.92)
        g.add_color_stop_rgb(1, 0.20, 0.28, 0.42)
        cr.set_source(g)
        cr.fill()


def _ease(state, f, rate):
    """Let ``state`` (bass, mid, treble) follow the frame at ``rate`` per second."""
    for g, v in enumerate((f.bass, f.mid, f.treble)):
        state[g] += (v - state[g]) * min(1.0, f.dt * rate)
    return state


def light_footer(cr, w, h, text, family="Sans"):
    """The station name on a light picture: a cream label with dark text."""
    if not text:
        return
    cr.save()
    cr.select_font_face(family, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    cr.set_font_size(max(11.0, h * 0.04))
    ext = cr.text_extents(text)
    bw, bh = ext.width + h * 0.05, h * 0.065
    x, y = (w - bw) / 2, h - max(14.0, h * 0.05) - bh / 2
    cr.set_source_rgba(0.95, 0.91, 0.82, 0.92)
    _rounded(cr, x, y, bw, bh, bh / 2)
    cr.fill()
    cr.set_source_rgb(0.11, 0.10, 0.10)
    cr.move_to(w / 2 - ext.width / 2 - ext.x_bearing, y + bh / 2 - ext.height / 2 - ext.y_bearing)
    cr.show_text(text)
    cr.restore()


class _History:
    """The smoothed spectrum of the last few seconds, sampled at a fixed rate,
    so shapes further out can show what was heard a moment ago."""

    RATE = 30.0

    def __init__(self, length):
        self.length = length
        self.frames = []
        self._acc = 0.0

    def push(self, values, dt):
        if not self.frames:
            self.frames = [list(values)] * self.length
        self._acc += dt
        while self._acc >= 1 / self.RATE:
            self._acc -= 1 / self.RATE
            self.frames.insert(0, list(values))
            del self.frames[self.length:]

    def _frame(self, age):
        return self.frames[min(len(self.frames) - 1, max(0, int(age)))] if self.frames else [0.0]

    def at(self, age, m):
        """Value ``age`` samples ago at ``m`` (0..1, 0: the lowest band)."""
        v = self._frame(age)
        x = max(0.0, min(1.0, m)) * (len(v) - 1)
        i = int(x)
        j = min(i + 1, len(v) - 1)
        return v[i] + (v[j] - v[i]) * (x - i)

    def group(self, age, lo, hi):
        """Mean of the bands from ``lo`` to ``hi`` (0..1), ``age`` samples ago."""
        v = self._frame(age)
        a = int(lo * len(v))
        b = max(a + 1, int(hi * len(v)))
        return sum(v[a:b]) / (b - a)


class OpArt(Style):
    """1960s op art: black, orange, mustard and petrol rings on a cream ground.
    Every sound starts in the middle and travels outwards as a ripple: each
    ring shows the spectrum of a moment earlier, the further out the older.
    Its outline is a mix of slow, soft waves whose strength comes from the
    bass, mids and treble of that moment and whose phases drift only while
    music plays, so the rings bend and breathe like a liquid; the coloured
    rings swell with their own part of the spectrum. A second set of thin
    rings drifts against them for the moiré, and the checkered disc in the
    middle turns with the beat. In silence everything stands still."""
    id, label = "opart", "Op art (futura)"
    font = fonts.JOST

    CREAM, INK = rgb("#F2E8D0"), rgb("#1B1A1A")
    COLOURS = (rgb("#E4572E"), rgb("#F3A712"), rgb("#2A7F7A"), rgb("#C8553D"), rgb("#F3A712"), rgb("#2A7F7A"))
    RINGS = 24
    LAG = 2.2             # history samples per ring: how fast a ripple travels outwards
    # harmonic, band range (lo, hi), gain, drift speed, twist from ring to ring
    WAVES = ((2, 0.00, 0.15, 0.090, 0.35, 0.21), (3, 0.05, 0.30, 0.060, -0.50, -0.17),
             (4, 0.20, 0.50, 0.040, 0.65, 0.29), (5, 0.40, 0.70, 0.025, -0.80, -0.23),
             (7, 0.60, 1.00, 0.018, 1.10, 0.31))
    MOIRE = 41            # thin rings of the second set

    def __init__(self):
        self.spectrum = _Spectrum(rise=10.0, fall=2.0, blur=3)
        self.history = _History(int(self.RINGS * self.LAG) + 4)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.turn = 0.0
        self.clock = 0.0
        self.phases = [k * 1.3 for k in range(len(self.WAVES))]

    def ring_colour(self, k):
        """Fill of ring ``k`` (0: innermost): coloured, black or cream."""
        if k % 2:
            return self.COLOURS[(k // 2) % len(self.COLOURS)]
        return self.INK if k % 4 == 0 else self.CREAM

    def params(self, f, w, h):
        """Advance the state; returns the rings as [(radius, centre offset x, y,
        amplitudes of WAVES, phases of WAVES, colour)], innermost first, and
        the moiré and the disc in the middle, all in pixels."""
        self.history.push(self.spectrum.update(f), f.dt)
        _ease(self.energy, f, 5)
        bass, mid, treble = self.energy
        level = (bass + mid + treble) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 8)
        pace = 0.0 if f.silent else 0.15 + 1.6 * level + 0.8 * self.pulse
        self.clock += f.dt * pace
        self.turn += f.dt * (0.6 * self.pulse + 0.05 * pace)
        for k, wave in enumerate(self.WAVES):
            self.phases[k] += f.dt * wave[4] * pace
        hist = self.history
        # ring widths: the coloured ones swell with their part of the spectrum
        widths = [(1.0 + 1.4 * hist.at(k * self.LAG, (k // 2 % 6) / 5)) if k % 2 else 1.0
                  for k in range(self.RINGS)]
        scale = math.hypot(w, h) * 0.62 / sum(widths) * 0.94
        r = min(w, h) * 0.06
        rings = []
        for k, wd in enumerate(widths):
            r += wd * scale
            age = k * self.LAG
            amps = tuple(gain * (0.25 + 2.2 * hist.group(age, lo, hi)) * (0.4 + k / self.RINGS)
                         for _n, lo, hi, gain, _s, _t in self.WAVES)
            phases = tuple(self.phases[i] + wave[5] * k for i, wave in enumerate(self.WAVES))
            b = hist.group(age, 0.0, 0.15)      # the centre wanders with the bass of its moment
            ox = r * 0.06 * b * math.cos(self.clock * 0.7 + k * 0.4)
            oy = r * 0.06 * b * math.sin(self.clock * 0.9 + k * 0.3)
            rings.append((r, ox, oy, amps, phases, self.ring_colour(k)))
        s = min(w, h)
        moire = (w / 2 + math.sin(self.clock * 0.7) * w * 0.07, h / 2 + math.cos(self.clock * 0.5) * h * 0.07,
                 s * 0.021, max(1.2, s / 220) * (1 + 0.6 * treble))
        disc = (s * (0.09 + 0.04 * bass + 0.02 * self.pulse), self.turn, self.pulse)
        return rings, moire, disc

    def outline(self, cx, cy, ring, steps=160):
        r, ox, oy, amps, phases, _col = ring
        pts = []
        for i in range(steps):
            a = i / steps * TAU
            d = 1.0
            for (n, *_rest), amp, ph in zip(self.WAVES, amps, phases):
                d += amp * math.sin(n * a + ph)
            pts.append((cx + ox + math.cos(a) * r * d, cy + oy + math.sin(a) * r * d))
        return pts

    def disc(self, cr, cx, cy, rd, turn, pulse):
        """The checkered disc in the middle: three rows of sixteen fields
        turning in turns against each other, an orange dot in the centre."""
        segs, rows = 16, 3
        for j in range(rows):
            r0, r1 = rd * j / rows, rd * (j + 1) / rows
            for i in range(segs):
                a0 = (i / segs + turn * (1 if j % 2 else -1)) * TAU
                a1 = a0 + TAU / segs
                cr.arc(cx, cy, r1, a0, a1)
                cr.arc_negative(cx, cy, r0, a1, a0)
                cr.close_path()
                cr.set_source_rgb(*(self.INK if (i + j) % 2 else self.CREAM))
                cr.fill()
        cr.set_source_rgb(*self.COLOURS[0])
        cr.arc(cx, cy, rd * 0.18 * (1 + pulse), 0, TAU)
        cr.fill()

    def draw(self, cr, w, h, f):
        rings, (mx, my, pitch, lw), (rd, turn, pulse) = self.params(f, w, h)
        cr.set_source_rgb(*self.CREAM)
        cr.paint()
        cx, cy = w / 2, h / 2
        for ring in reversed(rings):
            pts = self.outline(cx, cy, ring)
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.close_path()
            cr.set_source_rgb(*ring[5])
            cr.fill()
        cr.set_source_rgba(*self.INK, 0.55)
        cr.set_line_width(lw)
        for k in range(1, self.MOIRE + 1):
            cr.new_sub_path()
            cr.arc(mx, my, pitch * k, 0, TAU)
        cr.stroke()
        self.disc(cr, cx, cy, rd, turn, pulse)
        light_footer(cr, w, h, f.caption, family=self.font)


class RadioTower(Style):
    """A 1960s poster: a black lattice radio tower with a platform halfway
    up, a deck near the top and an aerial mast, standing behind the
    high-rises of a big city. From the tip of the mast thin white circular
    radio waves spread out over large flat colour fields (petrol, orange,
    mustard) on grainy paper. Waves go out with the music, more of them the
    louder it is, an extra one on every beat; each is as bright and as thick
    as the sound at its birth and fades as it travels. The colour fields
    breathe with bass and mids, small stars twinkle with the treble and the
    warning light on the mast flashes on the beat. In silence no new waves
    go out."""
    id, label = "tower", "Radio tower (futura)"
    font = fonts.JOST

    ORANGE, TEAL, MUSTARD = rgb("#D8622C"), rgb("#3F9AA6"), rgb("#E6B23A")
    RED, INK, CREAM = rgb("#C23B22"), rgb("#141210"), rgb("#F6EBD4")
    TIP = (0.17, 0.30)    # tip of the mast, 0..1 of the width and the height
    WAVES = 64            # at most alive at once
    STARS = 26

    def __init__(self, seed=12):
        self.seed = seed
        self.spectrum = _Spectrum(rise=10.0, fall=2.5, blur=2)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.clock = 0.0
        self.emit = 0.0
        self.waves = []           # [radius (0..1 of the diagonal), strength, thickness]

    def params(self, f, w, h):
        """Advance the state; returns the colour fields [(x, y, radius, colour)],
        the waves [(radius, alpha, line width)] and the stars [(x, y, size,
        alpha)], all in pixels."""
        self.spectrum.update(f)
        _ease(self.energy, f, 5)
        bass, mid, treble = self.energy
        level = (bass + mid + treble) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 8)
        if not f.silent:
            self.clock += f.dt * (0.3 + level)
            self.emit += f.dt * (0.8 + 4.0 * level)
            if self.emit >= 1.0:
                self.emit -= 1.0
                self.waves.append([0.0, min(1.0, 0.25 + 1.3 * level), 0.6 + 1.4 * bass])
            if f.beat > 0.95 and (not self.waves or self.waves[-1][0] > 0.02):
                self.waves.append([0.0, 1.0, 2.5])
        speed = 0.06 + 0.10 * level
        for wv in self.waves:
            wv[0] += f.dt * speed
        self.waves = [wv for wv in self.waves if wv[0] < 1.2][-self.WAVES:]
        tx, ty = self.tip(w, h)
        fields = ((w * 0.80, h * 0.12, h * (0.48 + 0.05 * mid), self.MUSTARD),
                  (w * 0.62, h * 1.25, h * (0.55 + 0.04 * mid), self.RED),
                  (tx, ty, h * (0.52 + 0.06 * bass + 0.02 * self.pulse), self.TEAL))
        diag = math.hypot(w, h)
        waves = []
        for r, strength, thick in self.waves:
            alpha = 0.9 * strength * max(0.0, 1.0 - r / 1.2) ** 1.3 * min(1.0, r * 40)
            if alpha >= 0.02:
                waves.append((r * diag, alpha, max(0.8, h / 900) * thick))
        rnd = random.Random(21)
        stars = []
        for _ in range(self.STARS):
            x, y = rnd.random() * w, rnd.random() * h * 0.75
            ph, sp = rnd.random() * TAU, 2 + 3 * rnd.random()
            a = max(0.0, math.sin(self.clock * sp + ph)) * (0.2 + treble)
            if a >= 0.05:
                stars.append((x, y, h * 0.008 * (1 + a), min(1.0, a)))
        return fields, waves, stars

    def overlay_layout(self, w, h):
        """The station logo small in the top left corner; the album cover
        large in the middle of the mustard field and the song lines centred
        below it, in ink."""
        fx, fy, fr = w * 0.80, h * 0.12, h * 0.48
        cover = h * 0.25
        block = cover + h * 0.13              # the cover, a gap and about three lines
        # centred in the part of the field on the screen
        mid_y = (max(0.0, fy - fr) + fy + fr) / 2
        half = math.sqrt(max(0.0, fr * fr - (mid_y - fy) ** 2))
        mid_x = (max(0.0, fx - half) + min(w, fx + half)) / 2
        top = mid_y - block / 2
        logo = h * 0.085
        return {"logo": (h * 0.035, h * 0.035, logo),
                "cover": (mid_x - cover / 2, top, cover),
                "text": (mid_x, top + cover + h * 0.02, fr * 1.15),
                "text_scale": 0.62, "ink": self.INK}

    def tip(self, w, h):
        return w * self.TIP[0], h * self.TIP[1]

    def light(self, w, h):
        """The warning light at the tip: (x, y, radius, alpha)."""
        tx, ty = self.tip(w, h)
        return tx, ty, h * 0.03, 0.4 + 0.6 * self.pulse

    # -- the parts that do not move ----------------------------------------------------
    def paper(self, cr, w, h):
        """Grain of the printed paper."""
        rnd = random.Random(4)
        for _ in range(int(w * h / 900)):
            x, y = rnd.random() * w, rnd.random() * h
            light = rnd.random() < 0.5
            cr.set_source_rgba(*((1, 0.95, 0.85) if light else (0.1, 0.05, 0.0)), rnd.uniform(0.04, 0.14))
            cr.arc(x, y, rnd.uniform(0.4, 1.6), 0, TAU)
            cr.fill()

    def tower(self, cr, w, h):
        """The lattice tower, from the bottom edge up to the tip of the mast."""
        tx, ty = self.tip(w, h)
        base_y = h
        mast_y = ty + (base_y - ty) * 0.13         # top of the lattice, the mast above it
        half_base, half_top = h * 0.09, h * 0.012
        lw = max(1.2, h / 380)

        def half(y):
            t = (y - mast_y) / (base_y - mast_y)
            return half_top + (half_base - half_top) * t ** 1.15

        cr.set_source_rgb(*self.INK)
        cr.set_line_width(lw * 1.8)
        for side in (-1, 1):
            cr.move_to(tx + side * half_top, mast_y)
            for i in range(1, 21):
                y = mast_y + (base_y - mast_y) * i / 20
                cr.line_to(tx + side * half(y), y)
            cr.stroke()
        # cross bracing, the panels getting taller towards the bottom
        cr.set_line_width(lw)
        y = mast_y
        while y < base_y - 1:
            y1 = min(base_y, y + max(4.0, half(y) * 1.1))
            cr.move_to(tx - half(y), y)
            cr.line_to(tx + half(y1), y1)
            cr.move_to(tx + half(y), y)
            cr.line_to(tx - half(y1), y1)
            cr.move_to(tx - half(y1), y1)
            cr.line_to(tx + half(y1), y1)
            y = y1
        cr.stroke()
        # the deck halfway up and a shorter, thinner one near the top
        deck, tall = half_top * 7.04, h * 0.03
        for frac, hw, th in ((0.40, deck, tall), (0.06, deck * 2 / 3, tall * 0.6)):
            y = mast_y + (base_y - mast_y) * frac
            cr.rectangle(tx - hw, y - th / 2, 2 * hw, th)
            cr.fill()
        # the aerial mast
        cr.set_line_width(lw * 2.2)
        cr.move_to(tx, mast_y)
        cr.line_to(tx, ty)
        cr.stroke()
        cr.set_line_width(lw)
        for k in range(3):
            yy = ty + (mast_y - ty) * (0.3 + 0.25 * k)
            cr.move_to(tx - half_top * 0.9, yy)
            cr.line_to(tx + half_top * 0.9, yy)
        cr.stroke()

    def skyline(self, cr, w, h):
        """A big-city skyline in front of the tower: high-rises with setbacks,
        slabs and aerials, a few lit windows."""
        rnd = random.Random(self.seed)
        rects, x = [], 0.0
        while x < w:
            bw = rnd.uniform(0.018, 0.05) * w
            kind = rnd.random()
            if kind < 0.25:
                bh = rnd.uniform(0.18, 0.30) * h        # high-rise
            elif kind < 0.6:
                bh = rnd.uniform(0.09, 0.17) * h
            else:
                bh = rnd.uniform(0.04, 0.09) * h
            rects.append((x, h - bh, bw, bh, True))
            if bh > 0.12 * h:
                sw, sh = bw * rnd.uniform(0.5, 0.75), bh * rnd.uniform(0.08, 0.18)
                rects.append((x + (bw - sw) / 2, h - bh - sh, sw, sh, False))
                if rnd.random() < 0.5:
                    rects.append((x + bw / 4 + (bw / 2 - sw / 2) / 2, h - bh - sh * 1.8, sw / 2, sh * 0.8, False))
                if rnd.random() < 0.6:
                    rects.append((x + bw / 2 - max(1.0, w / 900), h - bh - sh - h * 0.06,
                                  max(2.0, w / 450), h * 0.06, False))
            x += bw * rnd.uniform(0.9, 1.0)
        cr.set_source_rgb(*self.INK)
        for x, y, bw, bh, _main in rects:
            cr.rectangle(x, y, bw, bh)
        cr.fill()
        cr.set_source_rgba(0.95, 0.80, 0.45, 0.55)
        for x, y, bw, bh, main in rects:
            if not main or bh < h * 0.15:
                continue
            for wy in range(int(bh / (h * 0.02))):
                for wx in range(max(1, int(bw / (w * 0.008)))):
                    if rnd.random() < 0.12:
                        cr.rectangle(x + w * 0.003 + wx * w * 0.008, y + h * 0.01 + wy * h * 0.02,
                                     w * 0.003, h * 0.008)
        cr.fill()

    def front(self, cr, w, h, text=""):
        """Everything in front of the waves: paper grain, the tower, the city
        and the station name."""
        self.paper(cr, w, h)
        self.tower(cr, w, h)
        self.skyline(cr, w, h)
        footer(cr, w, h, text, family=self.font)

    def draw(self, cr, w, h, f):
        fields, waves, stars = self.params(f, w, h)
        cr.set_source_rgb(*self.ORANGE)
        cr.paint()
        for x, y, r, col in fields:
            cr.set_source_rgb(*col)
            cr.arc(x, y, r, 0, TAU)
            cr.fill()
        tx, ty = self.tip(w, h)
        for r, alpha, lw in waves:
            cr.set_source_rgba(*self.CREAM, alpha)
            cr.set_line_width(lw)
            cr.new_sub_path()
            cr.arc(tx, ty, r, 0, TAU)
            cr.stroke()
        cr.set_line_width(max(0.8, h / 900))
        for x, y, s, a in stars:
            cr.set_source_rgba(*self.CREAM, a)
            cr.move_to(x - s, y)
            cr.line_to(x + s, y)
            cr.move_to(x, y - s)
            cr.line_to(x, y + s)
            cr.stroke()
        self.front(cr, w, h, f.caption)
        lx, ly, lr, la = self.light(w, h)
        g = cairo.RadialGradient(lx, ly, 0, lx, ly, lr)
        g.add_color_stop_rgba(0, 1.0, 0.3, 0.2, la)
        g.add_color_stop_rgba(1, 1.0, 0.3, 0.2, 0.0)
        cr.set_source(g)
        cr.arc(lx, ly, lr, 0, TAU)
        cr.fill()


class StationClock(Style):
    """The station clock of 1960s black-and-white television: twelve white
    bars on a black screen, all lying between an inner and an outer frame
    (the ones at twelve, three, six and nine as plain bars, the others as
    trapezoids pointing at the centre), a slim hour hand with a spear tip,
    a long minute hand and a needle-thin second hand with a round
    counterweight, slightly soft as on a tube screen. It shows the system
    time and does not react to the music."""
    id, label = "clock", "Station clock (futura)"
    font = fonts.JOST

    WHITE = (0.93, 0.93, 0.90)

    draws_time = True

    def __init__(self, clock=None):
        self.now = clock or time.time

    def time_text(self):
        """The digital time this style draws, or "" when it shows none."""
        return time.strftime("%H:%M", time.localtime(self.now())) if self.show_time else ""

    def time_spot(self, w, h):
        """Halfway between the bar at twelve o'clock and the centre of the hands."""
        _outer, inner, _width = self.frames(w, h)
        return w / 2, h / 2 - inner[1] / 2

    def draw_time(self, cr, w, h, text):
        if text:
            digital_time(cr, w, h, *self.time_spot(w, h), text, family=self.font)

    def hands(self):
        """Angles (in turns) of the hour, minute and second hand."""
        now = self.now()
        t = time.localtime(now)
        # the second hand jumps each second with a short, soft swing
        sec = t.tm_sec + min(1.0, (now % 1.0) / 0.15) ** 0.5
        return ((t.tm_hour % 12 + t.tm_min / 60 + t.tm_sec / 3600) / 12,
                (t.tm_min + t.tm_sec / 60) / 60, sec / 60)

    @staticmethod
    def frames(w, h):
        """Half sizes of the outer and the inner frame, and the bar width."""
        oy = h * 0.46
        ox = min(w * 0.46, oy * 1.36)
        depth = min(w, h) * 0.12
        return (ox, oy), (ox - depth, oy - depth), min(w, h) * 0.046

    @staticmethod
    def bar(cx, cy, i, outer, inner, width):
        """Corners of bar ``i`` (0: twelve o'clock): a wedge pointing at the
        centre, cut by the inner and the outer frame on the side it meets."""
        a = i / 12 * TAU
        dx, dy = math.sin(a), -math.cos(a)
        ox, oy = outer
        horizontal = abs(dy) * ox >= abs(dx) * oy     # meets the top or the bottom
        dist = oy / abs(dy) if horizontal else ox / abs(dx)
        half = math.atan2(width / 2, dist)
        rows = []
        for fx, fy in (outer, inner):
            row = []
            for edge in (a - half, a + half):
                ex, ey = math.sin(edge), -math.cos(edge)
                k = fy / abs(ey) if horizontal else fx / abs(ex)
                row.append((cx + ex * k, cy + ey * k))
            rows.append(row)
        (o1, o2), (i1, i2) = rows
        return [o1, o2, i2, i1]

    def _soft(self, cr, path):
        """Fill a white shape soft-edged, as on a tube: wide faint copies first."""
        for grow, alpha in ((5.0, 0.05), (2.5, 0.12), (1.0, 0.35), (0.0, 1.0)):
            path(grow)
            cr.set_source_rgba(*self.WHITE, alpha)
            cr.fill()

    def face(self, cr, w, h, text=""):
        """The black screen, the bars and the station name."""
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        cx, cy = w / 2, h / 2
        unit = min(w, h) / 700
        outer, inner, width = self.frames(w, h)
        for i in range(12):
            corners = self.bar(cx, cy, i, outer, inner, width)

            def path(grow, corners=corners):
                mx = sum(p[0] for p in corners) / 4
                my = sum(p[1] for p in corners) / 4
                for k, (x, y) in enumerate(corners):
                    d = math.hypot(x - mx, y - my) or 1.0
                    (cr.move_to if k == 0 else cr.line_to)(x + (x - mx) / d * grow * unit,
                                                           y + (y - my) / d * grow * unit)
                cr.close_path()
            self._soft(cr, path)
        if text:
            # small, halfway between the centre of the hands and six o'clock
            caption(cr, w, h, text, size=max(11.0, h * 0.035), alpha=0.45, y=self.caption_y(w, h),
                    family=self.font)

    keeps_caption = True

    @classmethod
    def label_block(cls, w, h):
        """The block halfway between the centre of the hands and the bar at
        six o'clock, centred on that point: the top and size of the station
        logo, and the centre line of the station name below it."""
        _outer, inner, _width = cls.frames(w, h)
        text = max(11.0, h * 0.035)
        logo = max(16.0, min(h * 0.07, inner[1] / 2 - text * 1.3))
        top = h / 2 + inner[1] / 2 - (logo + text * 1.3) / 2
        return top, logo, top + logo + text * 0.8

    @classmethod
    def caption_y(cls, w, h):
        return cls.label_block(w, h)[2]

    def overlay_layout(self, w, h):
        """The station logo small above the station name, halfway between
        the centre of the hands and the bar at six o'clock, and the digital time halfway between the bar at
        twelve o'clock and the centre of the hands."""
        top, logo, _name = self.label_block(w, h)
        outer, inner, width = self.frames(w, h)
        place = {"logo": (w / 2 - logo / 2, top, logo), "clock": self.time_spot(w, h)}
        # cover and song lines small on the left, between the bars at nine
        # and ten o'clock, as far from the edge as the overlay's margin
        s = max(0.35, min(w / 1920, h / 1080))
        gap = min(w, h) * 0.02
        upper = max(y for _x, y in self.bar(w / 2, h / 2, 10, outer, inner, width)) + gap
        lower = min(y for _x, y in self.bar(w / 2, h / 2, 9, outer, inner, width)) - gap
        scale = 0.55
        text = (60 + 36 + 46) * 1.25 * s * scale
        cover = lower - upper - text - gap * 0.6
        if cover >= 24:
            x = 32 * s
            place["cover"] = (x, upper, cover)
            place["text"] = (x, upper + cover + gap * 0.6, min(w * 0.35, h * 0.7))
            place["align"], place["text_scale"] = "left", scale
        return place

    def draw_hands(self, cr, w, h, hours, minutes, seconds):
        cx, cy = w / 2, h / 2
        s = min(w, h)
        unit = s / 700

        def hand(turns, shape):
            def path(grow):
                cr.new_path()
                cr.save()
                cr.translate(cx, cy)
                cr.rotate(turns * TAU)
                shape(grow * unit)
                cr.restore()
            self._soft(cr, path)

        def hour_shape(g):
            L = s * 0.27
            cr.move_to(-0.010 * s - g, 0.02 * s)
            for x, y in ((-0.008, -0.58), (-0.024, -0.64), (-0.020, -0.86)):
                cr.line_to(x * s - g, y * L)
            cr.line_to(0, -L - g)
            for x, y in ((0.020, -0.86), (0.024, -0.64), (0.008, -0.58)):
                cr.line_to(x * s + g, y * L)
            cr.line_to(0.010 * s + g, 0.02 * s)
            cr.close_path()

        def minute_shape(g):
            L = s * 0.39
            cr.move_to(-s * 0.016 - g, s * 0.02)
            cr.line_to(-s * 0.004 - g, -L)
            cr.line_to(s * 0.004 + g, -L - g)
            cr.line_to(s * 0.016 + g, s * 0.02)
            cr.close_path()

        def second_shape(g):
            L = s * 0.40
            # a needle tapering to a point, with a short tail and a ball
            cr.move_to(-s * 0.007 - g, s * 0.15)
            cr.line_to(-s * 0.006 - g, 0)
            cr.line_to(0, -L - g)
            cr.line_to(s * 0.006 + g, 0)
            cr.line_to(s * 0.007 + g, s * 0.15)
            cr.close_path()
            cr.new_sub_path()
            cr.arc(0, s * 0.165, s * 0.027 + g, 0, TAU)

        hand(hours, hour_shape)
        hand(minutes, minute_shape)
        hand(seconds, second_shape)

        def cap(grow):
            cr.new_sub_path()
            cr.arc(cx, cy, s * 0.03 + grow * unit, 0, TAU)
        self._soft(cr, cap)

    def tube(self, cr, w, h):
        """A soft vignette, as on a tube."""
        s = min(w, h)
        g = cairo.RadialGradient(w / 2, h / 2, s * 0.4, w / 2, h / 2, math.hypot(w, h) * 0.6)
        g.add_color_stop_rgba(0, 0, 0, 0, 0.0)
        g.add_color_stop_rgba(1, 0, 0, 0, 0.55)
        cr.set_source(g)
        cr.paint()

    def hands_key(self):
        """Changes whenever a hand moves visibly (a 21600th of a turn)."""
        return tuple(round(v * 21600) for v in self.hands())

    def draw_front(self, cr, w, h):
        """The hands alone, on a transparent layer above everything else."""
        self.draw_hands(cr, w, h, *self.hands())

    def draw(self, cr, w, h, f):
        self.face(cr, w, h, f.caption)
        self.draw_time(cr, w, h, self.time_text())
        self.tube(cr, w, h)
        if not self.hands_in_front:
            self.draw_hands(cr, w, h, *self.hands())


class WorldClock(StationClock):
    """A world clock of 1960s television in black and white: a relief map of
    the world turns slowly from left to right and wanders up and down behind
    a clock without a face, its sixty marks (bold bars for the hours) and
    three white hands lying on the map and showing the system time. Bright
    rays of light shine from behind the clock to the left and the right,
    each ray a part of the spectrum (bass on the left, treble on the right),
    brighter and longer the louder it is; they shimmer only while music
    plays."""
    id, label = "worldclock", "World clock (futura)"
    font = fonts.JOST
    keeps_caption = False

    def time_spot(self, w, h):
        """Halfway between the mark at twelve o'clock and the centre of the hands."""
        return w / 2, h / 2 - self.dial_radius(w, h) * 0.84 / 2

    def overlay_layout(self, w, h):
        """The station logo small in the top left corner, the digital time in
        the upper half of the dial, and the album cover and the song lines at
        the bottom left at half their usual size."""
        s = max(0.35, min(w / 1920, h / 1080))
        margin = 32 * s
        scale = 0.5
        cover = min(300 * s, h * 0.3) * scale
        text = (60 + 36 + 46) * 1.25 * s * scale     # about three song lines
        top = h - margin * 2 - text - 20 * s * scale - cover
        return {"logo": (margin, margin, 150 * s), "clock": self.time_spot(w, h),
                "cover": (margin, top, cover),
                "text": (margin, top + cover + 20 * s * scale, min(w * 0.4, 900 * s)),
                "align": "left", "text_scale": scale}

    SEA, LAND, LIGHT, SHADE = (0.10, 0.10, 0.11), (0.66, 0.66, 0.65), (0.93, 0.93, 0.91), (0.03, 0.03, 0.035)
    DIAL = (0.075, 0.075, 0.08)
    TURN = 300.0          # seconds for the map to go round once
    RAYS = 14             # on each side
    # a ray in cairo: soft layers, wide and faint to narrow and bright, adding up
    # to a bell-shaped cross-section (the shader draws the bell itself)
    RAY_LAYERS = tuple((2.4 - 0.3 * i, 0.125) for i in range(8))
    GAP = 1.12            # where the rays start, in clock radii
    ZOOM = 1.85           # map height in screen heights
    WANDER = 90.0         # seconds for the map to wander up and down once
    SHADOW = 0.6          # under the marks and hands, so they read on the map

    def __init__(self, clock=None):
        super().__init__(clock)
        self.spectrum = _Spectrum(rise=8.0, fall=2.0, blur=2)
        self.shimmer = 0.0
        self.scroll = 0.0         # map widths the map has turned
        self.level = 0.0
        self.drift = 0.0
        self.alive = 0.0          # 0 in silence, 1 with music
        rnd = self._rnd = random.Random(7)
        # every ray: [angle in the fan, width, two speeds, two phases, lit]
        self.beams = [self._beam(rnd, rnd.uniform(-1, 1)) for _ in range(2 * self.RAYS)]
        self._map = None

    @staticmethod
    def _beam(rnd, where):
        return [where * 0.8, rnd.uniform(0.012, 0.05), rnd.uniform(0.25, 0.7), rnd.uniform(0.6, 1.5),
                rnd.uniform(0, TAU), rnd.uniform(0, TAU), False]

    def params(self, f, w, h):
        """Advance the state; returns the map offset x and top y and its size
        (pixels), and the rays as [(x, y, angle, half width, length, alpha,
        start)] in pixels, all coming from behind the clock."""
        self.spectrum.update(f)
        self.level += ((f.bass + f.mid + f.treble) / 3 - self.level) * min(1.0, f.dt * 3)
        if not f.silent:
            self.shimmer += f.dt * (0.3 + 1.5 * self.level)
        self.scroll = (self.scroll + f.dt / self.TURN) % 1.0
        self.drift += f.dt
        mh = h * self.ZOOM
        mw = 2 * mh
        # the map wanders slowly up and down
        top = (h - mh) / 2 + (mh - h) / 2 * 0.7 * math.sin(self.drift * TAU / self.WANDER)
        cx, cy = w / 2, h / 2
        start = self.dial_radius(w, h) * self.GAP
        reach = math.hypot(w, h) / 2
        self.alive += ((0.0 if f.silent else 1.0) - self.alive) * min(1.0, f.dt * 1.5)
        rays = []
        for k, beam in enumerate(self.beams):
            side = -1 if k < self.RAYS else 1
            t = (k % self.RAYS) / (self.RAYS - 1)
            m = (0.05 + 0.40 * t) if side < 0 else (0.55 + 0.40 * t)
            v = self.spectrum.at(m)
            where, width, f1, f2, p1, p2, lit = beam
            # each ray comes and goes on its own: dark for a while, then it
            # brightens, sometimes to burnt-out white, and fades again
            n = 0.6 * math.sin(self.shimmer * f1 + p1) + 0.4 * math.sin(self.shimmer * f2 * 1.7 + p2)
            env = min(1.0, max(0.0, (n + 0.25) / 1.0)) ** 1.5
            if env <= 0.0 and lit:           # gone: it comes back somewhere else
                beam[:] = self._beam(self._rnd, self._rnd.uniform(-1, 1))
                beam[4], beam[5] = p1, p2
                where, width = beam[0], beam[1]
            beam[6] = env > 0.0
            alpha = env * (0.6 + 2.0 * v) * self.alive
            if alpha <= 0.002:
                continue
            ang = (math.pi if side < 0 else 0.0) + where * -side
            ang += 0.03 * math.sin(self.shimmer * 0.4 + p1)
            half = width * (0.8 + 0.6 * v)
            rays.append((cx, cy, ang, half, reach * (0.85 + 0.35 * v + 0.25 * env), alpha, start))
        # Europe and Africa in the middle at the start, then the map turns to the right
        return self.scroll * mw + w / 2 - mw / 2, top, (mw, mh), rays

    # -- the map ----------------------------------------------------------------------
    def relief(self, width, height):
        """The map drawn in relief at ``width`` x ``height`` pixels: light land,
        lit from the upper left, with a shadow on the sea and a stipple of dark
        dots, as printed. Made once per size."""
        if self._map and self._map[0] == (width, height):
            return self._map[1]
        from . import worldmap
        bits = cairo.ImageSurface.create_for_data(bytearray(worldmap.land_alpha()), cairo.FORMAT_A8,
                                                  worldmap.WIDTH, worldmap.HEIGHT, worldmap.WIDTH)
        # halved with a box filter: soft, anti-aliased coasts when scaled up again
        land = cairo.ImageSurface(cairo.FORMAT_A8, worldmap.WIDTH // 2, worldmap.HEIGHT // 2)
        c = cairo.Context(land)
        c.scale(0.5, 0.5)
        c.set_source_surface(bits, 0, 0)
        c.get_source().set_filter(cairo.FILTER_GOOD)
        c.paint()
        surf = cairo.ImageSurface(cairo.FORMAT_RGB24, max(1, int(width)), max(1, int(height)))
        cr = cairo.Context(surf)
        cr.set_source_rgb(*self.SEA)
        cr.paint()
        kx, ky = width / land.get_width(), height / land.get_height()
        d = width / 1400

        def mask(source, dx=0.0, dy=0.0):
            cr.save()
            cr.set_source(source)
            cr.translate(dx, dy)
            cr.scale(kx, ky)
            pattern = cairo.SurfacePattern(land)
            pattern.set_filter(cairo.FILTER_BILINEAR)
            cr.mask(pattern)
            cr.restore()

        mask(cairo.SolidPattern(*self.SHADE, 0.85), 3 * d, 3 * d)
        mask(cairo.SolidPattern(*self.LIGHT), -d, -d)
        mask(cairo.SolidPattern(*self.LAND))
        # a stipple of dark dots on the land, as in the print
        cr.push_group()
        rnd = random.Random(2)
        cr.set_source_rgba(*self.SHADE, 0.30)
        for _ in range(int(width * height / 120)):
            cr.arc(rnd.random() * width, rnd.random() * height, d * rnd.uniform(0.25, 0.7), 0, TAU)
            cr.new_sub_path()
        cr.fill()
        mask(cr.pop_group())
        surf.flush()
        self._map = ((width, height), surf)
        return surf

    MAX_MAP = 4096        # widest relief drawn; scaled up beyond

    def draw_map(self, cr, w, h, offset, top, size):
        mw, mh = size
        k = min(1.0, self.MAX_MAP / mw)
        relief = self.relief(int(mw * k), int(mh * k))
        x = offset % mw - mw
        while x < w:
            cr.save()
            cr.translate(round(x), round(top))
            cr.scale(1 / k, 1 / k)
            cr.set_source_surface(relief, 0, 0)
            cr.get_source().set_filter(cairo.FILTER_BILINEAR if k < 1 else cairo.FILTER_FAST)
            cr.paint()
            cr.restore()
            x += mw

    @staticmethod
    def ray_stops(start, length):
        """Where the light of a ray starts, peaks and fades, 0..1 of its length."""
        s = min(0.9, start / length)
        return s, min(0.95, s + (1 - s) * 0.15), min(0.97, s + (1 - s) * 0.45)

    @classmethod
    def draw_rays(cls, cr, rays, level, w, h):
        cr.save()
        cr.set_operator(cairo.OPERATOR_ADD)
        x, y = w / 2, h / 2
        start = cls.dial_radius(w, h) * cls.GAP
        # a faint glow a little away from the clock, where the rays come from
        g = cairo.RadialGradient(x, y, start * 0.9, x, y, start * 1.7)
        g.add_color_stop_rgba(0, 1, 1, 1, 0.0)
        g.add_color_stop_rgba(0.25, 1, 1, 1, 0.12 + 0.25 * level)
        g.add_color_stop_rgba(1, 1, 1, 1, 0.0)
        cr.set_source(g)
        cr.arc(x, y, start * 1.7, 0, TAU)
        cr.fill()
        for x, y, ang, half, length, alpha, start in rays:
            s0, s1, s2 = cls.ray_stops(start, length)
            for spread, part in cls.RAY_LAYERS:
                g = cairo.RadialGradient(x, y, 0, x, y, length)
                g.add_color_stop_rgba(s0, 1, 1, 1, 0.0)
                g.add_color_stop_rgba(s1, 1, 1, 1, min(1.0, alpha * part))
                g.add_color_stop_rgba(s2, 1, 1, 1, min(1.0, alpha * part * 0.45))
                g.add_color_stop_rgba(1, 1, 1, 1, 0.0)
                cr.set_source(g)
                cr.move_to(x, y)
                cr.arc(x, y, length, ang - half * spread, ang + half * spread)
                cr.close_path()
                cr.fill()
        cr.restore()

    # -- the dial ---------------------------------------------------------------------
    @staticmethod
    def dial_radius(w, h):
        return min(h * 0.41, w * 0.45)

    def face(self, cr, w, h, text=""):
        """The dark dial with its sixty marks (transparent around it)."""
        cx, cy = w / 2, h / 2
        R = self.dial_radius(w, h)
        unit = self._unit = min(w, h) / 700
        for i in range(60):
            a = i / 60 * TAU
            hour = i % 5 == 0
            r0, r1 = R * (0.84 if hour else 0.87), R * 0.97
            half = R * (0.026 if hour else 0.006)

            def path(grow, a=a, r0=r0, r1=r1, half=half):
                g = grow * unit
                cr.save()
                cr.translate(cx, cy)
                cr.rotate(a)
                cr.rectangle(-half - g, -r1 - g, 2 * (half + g), r1 - r0 + 2 * g)
                cr.restore()
            if hour:
                self._soft(cr, path)
            else:
                self._shadow(cr, path, unit)
                path(0)
                cr.set_source_rgba(*self.WHITE, 0.85)
                cr.fill()
        footer(cr, w, h, text, family=self.font)

    def _shadow(self, cr, path, unit):
        """A soft dark shadow under a shape, so it reads on the bright map."""
        for grow, alpha in ((3.0, 0.4), (1.2, 0.6)):
            cr.save()
            cr.translate(1.5 * unit, 2.0 * unit)
            path(grow)
            cr.restore()
            cr.set_source_rgba(0, 0, 0, self.SHADOW * alpha)
            cr.fill()

    def _soft(self, cr, path):
        self._shadow(cr, path, self._unit)
        super()._soft(cr, path)

    def draw_hands(self, cr, w, h, hours, minutes, seconds):
        cx, cy = w / 2, h / 2
        R = self.dial_radius(w, h)
        unit = self._unit = min(w, h) / 700

        def hand(turns, shape):
            def path(grow):
                cr.new_path()
                cr.save()
                cr.translate(cx, cy)
                cr.rotate(turns * TAU)
                shape(grow * unit)
                cr.restore()
            self._soft(cr, path)

        def paddle(length, base, tip, tail):
            def shape(g):
                cr.move_to(-base - g, R * tail + g)
                cr.line_to(-tip - g, -length - g)
                cr.line_to(tip + g, -length - g)
                cr.line_to(base + g, R * tail + g)
                cr.close_path()
            return shape

        hand(hours, paddle(R * 0.55, R * 0.045, R * 0.028, 0.10))
        hand(minutes, paddle(R * 0.86, R * 0.036, R * 0.016, 0.10))

        def second(g):
            cr.move_to(-R * 0.010 - g, R * 0.22)
            cr.line_to(-R * 0.007 - g, 0)
            cr.line_to(0, -R * 0.95 - g)
            cr.line_to(R * 0.007 + g, 0)
            cr.line_to(R * 0.010 + g, R * 0.22)
            cr.close_path()
        hand(seconds, second)

        def cap(grow):
            cr.new_path()
            cr.arc(cx, cy, R * 0.045 + grow * unit, 0, TAU)
        self._soft(cr, cap)
        # the dark ring in the hub, as on the original hands
        cr.set_source_rgb(*self.DIAL)
        cr.set_line_width(R * 0.012)
        cr.arc(cx, cy, R * 0.022, 0, TAU)
        cr.stroke()

    def tube(self, cr, w, h):
        """The world clock has its own vignette, below the dial."""

    def vignette(self, cr, w, h):
        g = cairo.RadialGradient(w / 2, h / 2, min(w, h) * 0.45, w / 2, h / 2, math.hypot(w, h) * 0.6)
        g.add_color_stop_rgba(0, 0, 0, 0, 0.0)
        g.add_color_stop_rgba(1, 0, 0, 0, 0.6)
        cr.set_source(g)
        cr.paint()

    def draw(self, cr, w, h, f):
        offset, top, size, rays = self.params(f, w, h)
        self.draw_map(cr, w, h, offset, top, size)
        self.draw_rays(cr, rays, self.level, w, h)
        self.vignette(cr, w, h)
        self.face(cr, w, h, f.caption)
        self.draw_time(cr, w, h, self.time_text())
        if not self.hands_in_front:
            self.draw_hands(cr, w, h, *self.hands())


def spiro_point(kind, r, d, t):
    """A point of the spirograph pattern ``kind`` at angle ``t``, inside the
    unit circle; ``r`` is the gear's radius and ``d`` the pen's distance from
    its centre, both in ring radii."""
    if kind == "loops":           # the pen beyond the gear's rim: little loops
        d = r * (1.3 + 0.9 * d / max(r, 1e-3))
        kind = "hypo"
    if kind == "hypo":            # a gear rolling inside the ring: flowers
        k = (1 - r) / r
        x = (1 - r) * math.cos(t) + d * math.cos(k * t)
        y = (1 - r) * math.sin(t) - d * math.sin(k * t)
        return x / (1 - r + d), y / (1 - r + d)
    if kind == "epi":             # a gear rolling outside: petals pointing out
        k = (1 + r) / r
        x = (1 + r) * math.cos(t) - d * math.cos(k * t)
        y = (1 + r) * math.sin(t) - d * math.sin(k * t)
        return x / (1 + r + d), y / (1 + r + d)
    if kind == "rose":            # a rose of petals round the centre
        n = max(3, round(1 / r))
        k = 0.35 + 0.65 * min(1.0, d / r)
        rho = (1 - k) + k * abs(math.cos(n * t / 2))
        return rho * math.cos(t), rho * math.sin(t)
    # "wheels": three wheels turning on each other, n-fold symmetric
    n = max(3, round(1 / r) % 9 + 3)
    a, b = 0.22 * d / r, 0.3
    x = math.cos(t) + a * math.cos((1 + n) * t) - b * math.sin((1 - 2 * n) * t)
    y = math.sin(t) + a * math.sin((1 + n) * t) + b * math.cos((1 - 2 * n) * t)
    return x / (1 + a + b), y / (1 + a + b)


class Spirograph(Style):
    """The drawing toy of the 1970s: three pens draw glowing lines in orange,
    pink and turquoise on a dark aubergine ground inside a toothed ring.
    Each pen belongs to a band (bass, mids, treble): its loudness sets how
    fast the pen moves and how far out it sits, where the energy lies within
    the band slowly changes the gear. After a while the figure changes into
    another one, flowing over: free figures that morph with the music take
    turns with symmetric ones that close neatly (flowers, loops, petals
    pointing out, roses, wheels on wheels). Left and right, mirrored, small
    spirographs take turns with large halves at the edges. Old lines fade,
    a beat makes the pens flare, in silence the pens stop."""
    id, label = "spiro", "Spirograph (modern)"
    keeps_caption = True          # the station name under the logo, top left

    BG = (rgb("#2A1530"), rgb("#0E0611"))
    PENS = (rgb("#FF8A3D"), rgb("#FF5E8A"), rgb("#3FD6C6"))
    FRESH = (rgb("#FFC84A"), rgb("#FFB0C8"), rgb("#B6F0A0"))   # the newest part of each line
    BANDS = ((0.0, 0.2), (0.2, 0.55), (0.55, 1.0))
    TRAIL = 3900          # points per line
    SIDE_TRAIL = 2600
    STEP = 0.02           # angle between points
    CHUNK = 40            # points drawn with one colour and alpha (cairo)
    KINDS = ("hypo", "loops", "epi", "wheels", "rose")
    # symmetric figures: gears whose size divides the ring, so the lines close
    SYMMETRIC = (("hypo", 2 / 7), ("hypo", 3 / 8), ("loops", 1 / 6), ("loops", 1 / 8), ("epi", 1 / 5),
                 ("epi", 2 / 9), ("rose", 1 / 6), ("wheels", 1 / 5))
    CHANGE = 60.0         # seconds of music between two figures in the middle
    MORPH = 6.0           # seconds the middle takes to flow into the next figure
    SIDE_TURN = 75.0      # seconds between small pairs and halves at the edges
    SIDE_FADE = 3.0

    def __init__(self, seed=4):
        self.spectrum = _Spectrum(rise=6.0, fall=1.5, blur=3)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.angle = [0.0, 1.0, 2.0]
        self.drawn = list(self.angle)
        self.ratio = [0.14, 0.18, 0.22]
        self.offset = [0.6, 0.6, 0.6]
        self.trails = [[], [], []]       # newest first, in units of the ring radius
        self.turn = 0.0
        self.rnd = random.Random(seed)
        self.kind = ["hypo"] * 3
        self.prev = ["hypo"] * 3
        self.fixed = None                # (kind, ratio) while a symmetric figure is drawn
        self.mix = 1.0
        self.clock = 0.0                 # seconds of music
        self.next_change = self.CHANGE
        self.sides = []
        self.side_mode = "pairs"
        self.next_turn = self.SIDE_TURN
        self.next_side = 6.0

    def point(self, k, t):
        """Pen ``k`` at angle ``t``, in units of the ring radius."""
        r = self.ratio[k]
        d = r * self.offset[k]
        x, y = spiro_point(self.kind[k], r, d, t)
        if self.mix < 1:
            px, py = spiro_point(self.prev[k], r, d, t)
            m = self.mix * self.mix * (3 - 2 * self.mix)
            x, y = px + (x - px) * m, py + (y - py) * m
        c, s = math.cos(self.turn + k * 2.1), math.sin(self.turn + k * 2.1)
        return x * c - y * s, x * s + y * c

    def _figure(self, f):
        """Now and then the middle flows into another figure."""
        if self.clock < self.next_change:
            return
        self.next_change += self.CHANGE
        self.prev = list(self.kind)
        if self.fixed is None and self.rnd.random() < 0.6:
            self.fixed = self.rnd.choice(self.SYMMETRIC)
            new = self.fixed[0]
        else:
            self.fixed = None
            new = self.rnd.choice([k for k in self.KINDS if k != self.kind[0]])
        self.kind, self.mix = [new] * 3, 0.0

    def _sides(self, f):
        """Mirrored figures left and right: two small pairs or one big half at
        each edge, taking turns."""
        if self.clock >= self.next_turn:
            self.next_turn += self.SIDE_TURN
            self.side_mode = "halves" if self.side_mode == "pairs" else "pairs"
            for s in self.sides:
                s["life"] = min(s["life"], s["age"] + self.SIDE_FADE)
            self.next_side = self.clock + self.SIDE_FADE
        mine = [s for s in self.sides if s["mode"] == self.side_mode]
        if self.clock >= self.next_side and len(mine) < (2 if self.side_mode == "pairs" else 1):
            self.next_side = self.clock + 8.0
            if self.side_mode == "halves":
                # a big, dense figure with many lobes that slowly fills
                kind, ratio = self.rnd.choice(("hypo", "loops", "epi")), self.rnd.uniform(0.12, 0.19)
                subs = (0.3, 0.65, 1.0)
            else:
                kind, ratio = self.rnd.choice(self.SYMMETRIC) if self.rnd.random() < 0.7 else \
                    (self.rnd.choice(self.KINDS), self.rnd.uniform(0.18, 0.32))
                subs = (None,)
            self.sides.append({"kind": kind, "ratio": ratio, "angle": 0.0, "subs": subs,
                               "trails": [[] for _ in subs], "age": 0.0, "life": 1e9,
                               "pen": (len(mine) + 1 + (self.side_mode == "halves")) % 3,
                               "slot": len(mine), "mode": self.side_mode})
        for s in self.sides:
            s["age"] += f.dt
            if f.silent:
                continue
            e = self.energy[s["pen"]]
            a0 = s["angle"]
            s["angle"] += f.dt * (1.5 + 8.0 * e + 3.0 * self.pulse)
            steps = max(1, min(400, int((s["angle"] - a0) / self.STEP)))
            r = s["ratio"]
            for n, (sub, trail) in enumerate(zip(s["subs"], s["trails"])):
                d = r * (sub + 0.15 * e if sub else 0.6 + 0.4 * e)
                trail[:0] = [spiro_point(s["kind"], r, d, a0 + n * 0.7 + (s["angle"] - a0) * i / steps)
                             for i in range(steps, 0, -1)]
                del trail[self.SIDE_TRAIL:]
        self.sides = [s for s in self.sides if s["age"] < s["life"]]

    def params(self, f):
        """Advance the pens and add the points they drew since the last frame."""
        self.spectrum.update(f)
        _ease(self.energy, f, 4)
        level = sum(self.energy) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 8)
        if not f.silent:
            self.clock += f.dt
        self._figure(f)
        self.mix = min(1.0, self.mix + f.dt / self.MORPH)
        for k, (lo, hi) in enumerate(self.BANDS):
            e = self.energy[k]
            if self.fixed is not None:
                # a symmetric figure: the gears keep their size, the pens nest
                self.ratio[k] += (self.fixed[1] - self.ratio[k]) * min(1.0, f.dt * 2.0)
                self.offset[k] += ((0.45 + 0.25 * k + 0.2 * e) - self.offset[k]) * min(1.0, f.dt)
            else:
                seg = [self.spectrum.at(lo + (hi - lo) * i / 8) for i in range(9)]
                centroid = sum(i * v for i, v in enumerate(seg)) / max(1e-3, sum(seg)) / 8
                target = 0.10 + 0.15 * centroid + 0.04 * k
                self.ratio[k] += (target - self.ratio[k]) * min(1.0, f.dt * 0.15)
                self.offset[k] += ((0.65 + 0.35 * e) - self.offset[k]) * min(1.0, f.dt * 0.6)
            if not f.silent:
                self.angle[k] += f.dt * (1.2 + 10.0 * e + 4.0 * self.pulse)
            a, end = self.drawn[k], self.angle[k]
            steps = max(1, min(400, int((end - a) / self.STEP)))
            pts = self.trails[k]
            if end > a:
                pts[:0] = [self.point(k, a + (end - a) * i / steps) for i in range(steps, 0, -1)]
                del pts[self.TRAIL:]
            self.drawn[k] = end
        self._sides(f)
        if not f.silent:
            self.turn += f.dt * 0.05 * (1.0 + level)
        return level

    def strokes(self, w, h):
        """Every line to draw: [(points in pixels, newest first, pen index,
        the line's full length in points, opacity, width factor)]."""
        cx, cy = w / 2, h / 2
        R = min(w, h) * 0.44
        out = [([(cx + x * R, cy + y * R) for x, y in pts], k, self.TRAIL, 1.0, 1.0)
               for k, pts in enumerate(self.trails)]
        for s in self.sides:
            x0, rs, ys, a = self.side_geometry(s, w, h, R)
            if a <= 0.0:
                continue
            for n, pts in enumerate(s["trails"]):
                for side in (-1, 1):
                    for y0 in ys:
                        # mirrored: the left one is the right one flipped
                        out.append(([(cx + side * (x0 + x * rs), cy + y0 + y * rs) for x, y in pts],
                                    (s["pen"] + n) % 3, self.SIDE_TRAIL, a, 0.8))
        return out

    def side_geometry(self, s, w, h, R):
        """Centre distance from the middle (the right one; the left one
        mirrors it), radius, centre heights and opacity of a side figure."""
        a = max(0.0, min(1.0, s["age"] / self.SIDE_FADE, (s["life"] - s["age"]) / self.SIDE_FADE))
        room = w / 2 - R * 1.06
        if s["mode"] == "halves":
            return w / 2, min(R * 0.95, room * 0.92), (0.0,), a if room > R * 0.15 else 0.0
        big = min(R * 0.42, room * 0.45)
        x = R * 1.06 + room / 2
        if s["slot"] == 0:
            return x, big, (0.0,), a if big > R * 0.08 else 0.0
        return x + big * 0.55, big * 0.48, (R * 0.78, -R * 0.78), a if big > R * 0.08 else 0.0

    def gears(self, R):
        """Each pen's gear: (centre x, centre y, radius, pen x, pen y), relative
        to the centre, in pixels; the gear's radius is 0 where the figure is
        not a gear rolling in the ring."""
        out = []
        for k in range(3):
            show = self.kind[k] in ("hypo", "loops") and self.mix >= 1
            r = R * self.ratio[k] if show else 0.0
            a = self.drawn[k] + self.turn + k * 2.1
            px, py = self.trails[k][0] if self.trails[k] else self.point(k, self.drawn[k])
            out.append(((R - r) * math.cos(a), (R - r) * math.sin(a), r, px * R, py * R))
        return out

    def overlay_layout(self, w, h):
        """The station logo small in the top left corner (the style writes
        the station name below it); in the middle of the big spirograph, one
        centred column: the album cover and the song lines below it."""
        R = min(w, h) * 0.44
        cover = R * 0.42
        top = h / 2 - R * 0.385
        logo = h * 0.085
        return {"logo": (h * 0.035, h * 0.035, logo),
                "cover": (w / 2 - cover / 2, top, cover),
                "text": (w / 2, top + cover + R * 0.08, R * 1.0), "text_scale": 0.45,
                "backdrop": (w / 2, h / 2, R * 0.68)}

    @staticmethod
    def name(cr, w, h, text):
        """The station name in the top left corner, flush left under the
        place of the station logo."""
        if not text:
            return
        cr.save()
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(max(11.0, h * 0.032))
        ext = cr.text_extents(text)
        cr.move_to(h * 0.035 - ext.x_bearing, h * (0.035 + 0.085 + 0.02) - ext.y_bearing)
        cr.set_source_rgba(1, 1, 1, 0.75)
        cr.show_text(text)
        cr.restore()

    def ring(self, cr, cx, cy, R):
        """The toothed ring, faint."""
        cr.set_source_rgba(1, 0.85, 0.7, 0.10)
        cr.set_line_width(max(1.0, R / 200))
        teeth = 144
        for i in range(teeth):
            a = i / teeth * TAU + self.turn
            r1 = R * (1.02 if i % 2 else 1.05)
            (cr.move_to if i == 0 else cr.line_to)(cx + math.cos(a) * r1, cy + math.sin(a) * r1)
        cr.close_path()
        cr.stroke()

    def draw(self, cr, w, h, f):
        self.params(f)
        g = cairo.RadialGradient(w / 2, h / 2, 0, w / 2, h / 2, max(w, h) * 0.7)
        g.add_color_stop_rgb(0, *self.BG[0])
        g.add_color_stop_rgb(1, *self.BG[1])
        cr.set_source(g)
        cr.paint()
        cx, cy = w / 2, h / 2
        R = min(w, h) * 0.44
        self.ring(cr, cx, cy, R)
        cr.set_operator(cairo.OPERATOR_ADD)
        unit = max(1.0, R / 300)
        for pts, k, count, opacity, thin in self.strokes(w, h):
            for c0 in range(0, len(pts) - 1, self.CHUNK):
                age = c0 / count
                fade = (1 - age) ** 1.6 * opacity
                colour = _mix(self.FRESH[k], self.PENS[k], min(1.0, age * 3))
                flare = 1 + 0.8 * self.pulse * (1 - age)
                for width, alpha in ((5.0, 0.07), (1.3, 0.85)):
                    cr.set_line_width(unit * width * flare * thin)
                    cr.set_source_rgba(*colour, alpha * fade)
                    seg = pts[c0:c0 + self.CHUNK + 1]
                    cr.move_to(*seg[0])
                    for x, y in seg[1:]:
                        cr.line_to(x, y)
                    cr.stroke()
        for k, (gx, gy, r, px, py) in enumerate(self.gears(R)):
            if r > 0:
                cr.set_source_rgba(*self.PENS[k], 0.12)
                cr.set_line_width(max(1.0, R / 250))
                cr.arc(cx + gx, cy + gy, r, 0, TAU)
                cr.stroke()
            gl = cairo.RadialGradient(cx + px, cy + py, 0, cx + px, cy + py, R * 0.05)
            gl.add_color_stop_rgba(0, 1, 1, 1, 0.9)
            gl.add_color_stop_rgba(0.2, *self.FRESH[k], 0.6)
            gl.add_color_stop_rgba(1, *self.PENS[k], 0.0)
            cr.set_source(gl)
            cr.arc(cx + px, cy + py, R * 0.05, 0, TAU)
            cr.fill()
        cr.set_operator(cairo.OPERATOR_OVER)
        self.name(cr, w, h, f.caption)


class StripeFan(Style):
    """1970s stripes on a night-blue ground: a bundle of thin parallel stripes
    on the right, the deep teal one in the middle reaching furthest and the
    others ending one after the other towards the outside, that fans out to
    the left and sweeps up in a wide curve, less so below. The colours run
    from teal in the middle through mint, amber and orange to red outside.
    Every stripe is one part of the spectrum (bass outside, treble in the
    middle) and swells with it on the left; on the right the ends of the
    stripes are an equalizer, from the bass at the top to the treble at the
    bottom, jumping with the music. The bass bends the curve, the mids let the bundle
    drift up and down, and bright streaks race along the stripes to their
    ends, faster the louder the music, a burst of them on every beat."""
    id, label = "stripes", "Stripe fan (futura)"
    font = fonts.JOST

    NIGHT = rgb("#080C22")
    # outermost first; mirrored above and below the middle stripe
    COLOURS = (rgb("#B5261C"), rgb("#CF4A1D"), rgb("#E2731F"), rgb("#EFA22B"),
               rgb("#A9DDCB"), rgb("#22A0A4"), rgb("#16798B"))
    MIDDLE = rgb("#0F6275")
    AXIS = 0.68           # height of the middle stripe on the right, 0..1
    KNEE = 0.62           # where the fan starts to open, 0..1 of the width
    BEND = (2.4, 1.7)     # how sharply the fan opens above and below
    STREAKS = 64

    def __init__(self, seed=5):
        self.spectrum = _Spectrum(rise=10.0, fall=2.5, blur=2)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.clock = 0.0
        self.streaks = []             # [stripe (signed, 0: middle), position 0..1, speed, length]
        self.rng = random.Random(seed)
        # the ends of the stripes are an equalizer: quick up, a little slower down
        self.meter = _Spectrum(rise=30.0, fall=7.0, blur=1)

    def params(self, f, w, h):
        """Advance the state; returns (axis, knee, stripes) with the stripes as
        [(signed index, colour, side, r_in, r_out, l_in, l_out, gain, end)]:
        the offsets of the inner and outer edge from the axis on the right (r)
        and on the left (l), how much the curve lifts them, and where they end,
        all in pixels. See :meth:`edges`."""
        self.spectrum.update(f)
        self.meter.update(f)
        _ease(self.energy, f, 4)
        bass, mid, treble = self.energy
        level = (bass + mid + treble) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 7)
        n = len(self.COLOURS)
        if not f.silent:
            self.clock += f.dt * (0.2 + 1.5 * level + 0.8 * self.pulse)
            births = f.dt * (1.5 + 10 * level) + (6 if f.beat > 0.95 else 0)
            while births > 0:
                if births >= 1 or self.rng.random() < births:
                    self.streaks.append([self.rng.randint(-n, n), 0.0, self.rng.uniform(0.25, 0.6),
                                         self.rng.uniform(0.08, 0.2)])
                births -= 1
        for s in self.streaks:
            s[1] += f.dt * s[2] * (0.4 + 1.6 * level + self.pulse)
        self.streaks = [s for s in self.streaks if s[1] - s[3] < 1.0][-self.STREAKS:]

        axis = h * (self.AXIS + 0.025 * math.sin(self.clock * 0.5) * (0.3 + mid))
        thin, gap, wide_gap = h * 0.011, h * 0.0075, h * 0.012

        def band(j):
            return self.spectrum.at(1.0 - abs(j) / n)

        wide = {j: h * (0.018 + 0.026 * band(j)) for j in range(-n, n + 1)}
        reach = {-1: h * (0.85 + 0.3 * bass + 0.08 * self.pulse), 1: h * (0.30 + 0.12 * bass)}
        total = {side: sum(wide[side * i] + wide_gap for i in range(1, n + 1)) + wide[0] / 2
                 for side in (-1, 1)}
        stripes = []
        for j in range(-n, n + 1):
            k = abs(j)
            side = -1 if j < 0 else 1
            if k:
                r_in = thin / 2 + gap + (k - 1) * (thin + gap)
                r_out = r_in + thin
                l_in = wide[0] / 2 + wide_gap + sum(wide[side * i] + wide_gap for i in range(1, k))
                l_out = l_in + wide[j]
                gain = reach[side] / total[side]
                colour = self.COLOURS[n - k]
                end = self.bar_end(w, j, n)
            else:
                r_in, r_out, l_in, l_out, gain = -thin / 2, thin / 2, -wide[0] / 2, wide[0] / 2, 0.0
                colour = self.MIDDLE
                end = self.bar_end(w, 0, n)
            stripes.append((j, colour, side, r_in, r_out, l_in, l_out, gain, end))
        return axis, w * self.KNEE, stripes

    def bar_end(self, w, j, n):
        """Where stripe ``j`` ends: one bar of an equalizer, from the bass at
        the top to the treble at the bottom, on the staggered ends."""
        v = min(1.0, self.meter.at(0.04 + 0.92 * (j + n) / (2 * n)) * 1.25)
        return w * (0.97 - 0.028 * abs(j) - 0.24 * (1 - v))

    keeps_caption = True

    def overlay_layout(self, w, h):
        """Flush right: the album cover and the song lines in the dark space
        at the top right, below the digital time, the station logo at the
        bottom right above the station name (which the style draws itself)."""
        right = w - h * 0.045
        logo, cover = h * 0.08, h * 0.2
        # the overlay's time sits at the top right, half a margin from the
        # edge and about 1.2 lines of its 76 px font high (scaled)
        s = max(0.35, min(w / 1920, h / 1080))
        top = 32 * s * 0.5 + 76 * s * 1.2 + h * 0.015
        return {"logo": (right - logo, h - h * 0.04 - h * 0.04 - h * 0.025 - logo, logo),
                "cover": (right - cover, top, cover),
                "text": (right, top + cover + h * 0.02, min(w * 0.36, h * 0.7)), "align": "right",
                "text_scale": 0.6}

    def edges(self, axis, knee, stripe, x):
        """y of the inner and the outer edge of ``stripe`` at x."""
        _j, _col, side, r_in, r_out, l_in, l_out, gain, _end = stripe
        s = max(0.0, (knee - x) / knee) ** self.BEND[0 if side < 0 else 1]
        q = min(1.0, s / 0.7)
        blend = q * q * (3 - 2 * q)
        return (axis + side * (r_in + (l_in - r_in) * blend + l_in * s * gain),
                axis + side * (r_out + (l_out - r_out) * blend + l_out * s * gain))

    def draw(self, cr, w, h, f):
        axis, knee, stripes = self.params(f, w, h)
        cr.set_source_rgb(*self.NIGHT)
        cr.paint()
        x0 = -w * 0.02

        def path(stripe, xa, xb, steps=90):
            xs = [xa + (xb - xa) * i / steps for i in range(steps + 1)]
            ys = [self.edges(axis, knee, stripe, x) for x in xs]
            cr.move_to(xs[0], ys[0][0])
            for x, (a, _b) in zip(xs[1:], ys[1:]):
                cr.line_to(x, a)
            for x, (_a, b) in zip(reversed(xs), reversed(ys)):
                cr.line_to(x, b)
            cr.close_path()

        for stripe in stripes:
            path(stripe, x0, stripe[8])
            cr.set_source_rgb(*stripe[1])
            cr.fill()
        by_index = {s[0]: s for s in stripes}
        for j, pos, _speed, length in self.streaks:
            stripe = by_index[j]
            u0, u1 = max(0.0, pos - length), min(1.0, pos)
            if u1 <= u0:
                continue
            xa, xb = x0 + (stripe[8] - x0) * u0, x0 + (stripe[8] - x0) * u1
            path(stripe, xa, xb, 24)
            g = cairo.LinearGradient(xa, 0, xb, 0)
            hi = _mix(stripe[1], (1, 1, 1), 0.55)
            g.add_color_stop_rgba(0, *hi, 0.0)
            g.add_color_stop_rgba(1, *hi, 0.8)
            cr.set_source(g)
            cr.fill()
        self.name(cr, w, h, f.caption)

    def name(self, cr, w, h, text):
        """The station name at the bottom right, flush right, under the
        place of the station logo."""
        if not text:
            return
        size = max(11.0, h * 0.04)
        cr.save()
        cr.select_font_face(self.font, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(size)
        ext = cr.text_extents(text)
        cr.move_to(w - h * 0.045 - ext.width - ext.x_bearing, h - h * 0.04 - ext.height - ext.y_bearing)
        cr.set_source_rgba(1, 1, 1, 0.7)
        cr.show_text(text)
        cr.restore()


class Resonance(Style):
    """Field lines of a magnet on a night-blue ground: fine rays fan out from
    a small black core to the edges, and on either side of it the closed
    loops of a dipole field nest inside each other, dark inside, like iron
    filings around a bar magnet seen end-on. Every ray is one part of the
    spectrum (bass along the magnet's axis above and below the core, treble
    towards the sides) and shines brighter and further out the louder its
    part is. The loops are as wide as the bass: each loop shows the bass of a
    moment earlier, the further out the older, so a kick drum rolls outwards
    through them. Field lines erupt from the core all the time while music
    plays and travel past the loops to the edges: a bright one on every beat
    and every rise of the bass, fainter ones in a steady stream as fast as
    the music is loud. The magnet itself stays upright and still
    in the middle of the picture; the core's halo glows with the loudness. The loops' colours run
    round the colour wheel from the inside out, faster the louder it is. In silence the rays and
    loops dim to a faint, still picture."""
    id, label = "resonance", "Resonance (futura)"
    font = fonts.JOST

    INNER, OUTER = rgb("#0B1A36"), rgb("#02050E")
    LINE = rgb("#3F82BC")          # rays and loops at rest
    HOT = rgb("#A9DBFF")           # what they turn towards when loud
    RAYS = 120
    LOOPS = 16
    LAG = 1.25                     # history samples per loop: how fast the bass rolls outwards
    PULSES = 14
    SHADE = 0.5                    # how dark the inside of the loops is

    def __init__(self):
        self.spectrum = _Spectrum(rise=12.0, fall=2.8, blur=2)
        self.history = _History(int(self.LOOPS * self.LAG) + 4)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.level = 0.0
        self.pulses = []            # [field line size 0..1 of the way out, strength]
        self.hue = 0.0
        self._cool = 0.0
        self._slow = 0.0            # slow average of the bass, for its onsets
        self._due = 0.0             # time to the next field line of the steady stream

    def centre(self, w, h):
        return w / 2, h / 2

    def params(self, f, w, h):
        """Advance the state; returns a dict, sizes in pixels: "core" radius,
        "halo" brightness, "tilt" of the magnet's axis (radians from the
        vertical), "rays" as [(brightness 0..1, reach)] going round from the
        top clockwise, "loops" as [(size, brightness, colour)] from the inside
        out (a loop reaches ``size`` from the core at the sides), "shadow" the
        size of the dark inside, "pulses" as [(size, brightness, colour)]."""
        bands = self.spectrum.update(f)
        self.history.push([sum(bands[:max(1, len(bands) // 6)]) / max(1, len(bands) // 6)], f.dt)
        _ease(self.energy, f, 5)
        bass, mid, treble = self.energy
        self.level += ((bass + mid + treble) / 3 - self.level) * min(1.0, f.dt * 4)
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 9)
        if not f.silent:
            self.hue += f.dt * (0.02 + 0.1 * self.level + 0.08 * self.pulse)
        s = min(w, h)
        far = math.hypot(w, h)
        # field lines erupt from the core all the time while music plays: a
        # strong one on every beat and every rise of the bass, weaker ones in
        # a steady stream as fast as the music is loud
        raw = f.bands[:max(1, len(f.bands) // 6)]
        low = sum(raw) / len(raw)
        self._slow += (low - self._slow) * min(1.0, f.dt * 2.5)
        self._cool = max(0.0, self._cool - f.dt)
        self._due -= f.dt
        if not f.silent:
            onset = low - self._slow
            if self._cool <= 0.0 and (f.beat > 0.9 or onset > 0.08):
                self.pulses.append([0.0, 0.6 + 0.4 * min(1.0, low * 1.3)])
                self._cool = 0.16
                self._due = max(self._due, 0.12)
            elif self._due <= 0.0:
                self.pulses.append([0.0, 0.25 + 0.35 * self.level])
                self._due = 1.0 / (1.2 + 5.0 * self.level)
        for p in self.pulses:
            p[0] += f.dt * (0.28 + 0.35 * self.level)
        self.pulses = [p for p in self.pulses if p[0] < 1.0][-self.PULSES:]
        tilt = 0.0                  # the magnet stands upright and still in the middle
        rays = []
        for j in range(self.RAYS):
            a = j / self.RAYS                      # turns from the axis
            m = 1.0 - abs(1.0 - 4.0 * (a % 0.5))   # 0 along the axis, 1 at the sides
            v = min(1.0, self.spectrum.at(m) * 1.15)
            rays.append((0.12 + 0.88 * v, s * (0.30 + 1.1 * v)))
        hist = self.history
        big = s * (0.40 + 0.14 * bass)
        loops = []
        for k in range(self.LOOPS):
            b = hist.at(k * self.LAG, 0.0)
            u = k / (self.LOOPS - 1)
            size = big * (0.16 + 0.84 * u ** 1.15) * (0.92 + 0.22 * b)
            v = 0.18 + 0.55 * b + 0.15 * (1 - u)
            # the colours run through the loops from the inside out, faster with the music
            hue = 0.58 + self.hue - 0.35 * u + 0.08 * b
            loops.append((size, v, self.lit(_hsv(hue, 0.62, 0.95), v)))
        core = s * (0.036 + 0.008 * self.pulse)
        pulses = []
        for pos, strength in self.pulses:
            size = core * 2 + (far * 1.4) * pos ** 1.3
            v = strength * (1 - pos) ** 1.5
            pulses.append((size, v, self.lit(_hsv(0.58 + self.hue, 0.35, 1.0), v)))
        return {"core": core, "halo": 0.25 + 0.6 * self.level + 0.4 * self.pulse, "tilt": tilt,
                "rays": rays, "loops": loops, "shadow": loops[-1][0] * 1.06, "pulses": pulses,
                "level": self.level}

    @staticmethod
    def lit(colour, v):
        """A loop's colour at brightness v: towards white when loud."""
        return _mix(colour, (1.0, 1.0, 1.0), 0.45 * max(0.0, min(1.0, (v - 0.35) / 0.65)) ** 1.5)

    def colour(self, v):
        """Line colour at brightness v (0..1)."""
        return _mix(self.LINE, self.HOT, max(0.0, min(1.0, (v - 0.35) / 0.65)) ** 1.5)

    @staticmethod
    def ray_alpha(v, reach, d):
        """Opacity of a ray of brightness v at distance d from the core."""
        return min(1.0, 0.06 + 0.6 * v * math.exp(-d / reach))

    @staticmethod
    def loop_alpha(v):
        return min(1.0, 0.2 + 0.65 * v)

    @staticmethod
    def loop_points(cx, cy, size, tilt, side, steps=72):
        """One loop of a dipole field line, r = size * sin²θ (θ from the axis),
        on the right (side 1) or the left (side -1) of the core."""
        pts = []
        for i in range(steps + 1):
            th = i / steps * math.pi
            r = size * math.sin(th) ** 2
            x, y = side * r * math.sin(th), -r * math.cos(th)
            ca, sa = math.cos(tilt), math.sin(tilt)
            pts.append((cx + x * ca - y * sa, cy + x * sa + y * ca))
        return pts

    def draw(self, cr, w, h, f):
        p = self.params(f, w, h)
        cx, cy = self.centre(w, h)
        background(cr, w, h, self.INNER, self.OUTER)
        s = min(w, h)
        far = math.hypot(w, h)
        lw = max(1.0, s / 650)
        core, tilt = p["core"], p["tilt"]
        # the rays, fading outwards; brighter ones reach further
        cr.set_line_width(lw)
        for j, (v, reach) in enumerate(p["rays"]):
            a = j / self.RAYS * TAU + tilt
            dx, dy = math.sin(a), -math.cos(a)
            x0, y0 = cx + dx * core * 1.3, cy + dy * core * 1.3
            x1, y1 = cx + dx * far, cy + dy * far
            g = cairo.LinearGradient(x0, y0, x1, y1)
            col = self.colour(v)
            for t in (0.0, 0.15, 0.35, 0.7, 1.0):
                d = t * far
                g.add_color_stop_rgba(t, *col, self.ray_alpha(v, reach, d))
            cr.set_source(g)
            cr.move_to(x0, y0)
            cr.line_to(x1, y1)
            cr.stroke()
        # the dark inside of the loops, over the rays
        for side in (1, -1):
            pts = self.loop_points(cx, cy, p["shadow"], tilt, side)
            cr.move_to(*pts[0])
            for q in pts[1:]:
                cr.line_to(*q)
            cr.close_path()
        cr.set_source_rgba(*self.OUTER, self.SHADE)
        cr.fill()
        # the loops and the beat's field lines
        for size, v, colour in list(p["loops"]) + list(p["pulses"]):
            cr.set_line_width(lw * (0.7 + 0.6 * v))
            cr.set_source_rgba(*colour, self.loop_alpha(v))
            for side in (1, -1):
                pts = self.loop_points(cx, cy, size, tilt, side)
                cr.move_to(*pts[0])
                for q in pts[1:]:
                    cr.line_to(*q)
            cr.stroke()
        # the core: a black disc in a blue halo
        g = cairo.RadialGradient(cx, cy, core, cx, cy, core * 2.4)
        g.add_color_stop_rgba(0, *self.HOT, min(1.0, 0.55 * p["halo"]))
        g.add_color_stop_rgba(0.25, *self.LINE, min(1.0, 0.45 * p["halo"]))
        g.add_color_stop_rgba(1, *self.LINE, 0.0)
        cr.set_source(g)
        cr.arc(cx, cy, core * 2.4, 0, TAU)
        cr.fill()
        cr.set_source_rgb(0.0, 0.0, 0.01)
        cr.arc(cx, cy, core, 0, TAU)
        cr.fill()
        footer(cr, w, h, f.caption, family=self.font)


def _hsv(h, s, v):
    return colorsys.hsv_to_rgb(h % 1.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, v)))


class Kaleidoscope(Style):
    """Rings of fine lines in a guilloché frame, after 1970s television
    idents and the engraving on banknotes. In the middle four wide rings sit
    inside each other. Each ring is woven from a few dozen closed lines, each
    the ring's shape (mostly a heptagon) again, a little smaller and turned a
    little further, as in string art, so the ring shows twisted facets of
    light and shade; fine waves run along the lines, each a little further
    on, for the moiré. The music changes everything all the time: each ring
    follows its part of the spectrum (bass outside, treble inside), which
    sets its size and how deep its waves are, and changes its shape between
    polygon, circle and star, the faster the louder, with a kick on every
    beat; the mids and the beat twist the lines further. Every ring goes
    round the colour wheel at its own pace, faster the louder its part of
    the spectrum. Around the picture runs a frame of two sets of wavy lines
    drifting against each other; the bass deepens their waves, the loudness
    brightens them. In silence everything stands still."""
    id, label = "kaleidoscope", "Kaleidoscope (futura)"
    font = fonts.JOST

    GROUND = rgb("#03050A")
    # sides, size (0..1 of the shorter side), lobes of the two blended waves
    # and of the rope (as multiples of the sides), lines, hue; outermost first
    RINGS = ((7, 0.37, 2, 3, 1, 51, 0.53), (7, 0.26, 3, 2, 2, 45, 0.58),
             (6, 0.185, 1, 2, 1, 38, 0.49), (7, 0.13, 2, 3, 1, 32, 0.62))
    WIDTH = 0.3                    # width of a ring, 0..1 of its radius
    # the frame: (lobes, lines, amplitude, drift speed) of the two sets of lines
    FAMILIES = ((26, 10, 0.30, 0.35), (19, 10, 0.34, -0.27))
    FRAME = 0.17                   # width of the frame, in the frame's own units (1: its edge)
    POWER = 5.0                    # how square the frame is
    CAIRO_STEP = 4                 # without OpenGL only every 4th line of a ring is drawn

    def __init__(self):
        self.spectrum = _Spectrum(rise=12.0, fall=2.5, blur=2)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.level = 0.0
        self.clock = 0.0
        self.hue = 0.0
        n = len(self.RINGS)
        self.turns = [0.4 * k for k in range(n)]
        self.phases = [[0.7 * k, 1.9 * k] for k in range(n)]
        self.morphs = [1.7 * k for k in range(n)]
        self.hues = [0.0] * n
        self.drift = [0.0, 1.3]

    def centre(self, w, h):
        return w / 2, h / 2

    def params(self, f, w, h):
        """Advance the state; returns (rings, frame), in pixels. rings,
        outermost first, as dicts: radius, sides, roundness (1: circle, 0:
        polygon, below 0: star), turn, lobes (n1, n2, n3), blend of the waves
        n1 and n2, their depth a1 and phase p1, depth a2 and phase p2 of the
        rope n3, lines, colours (two), brightness. frame: (half width, half
        height, power, band, [(lobes, centre, depth, phase, modulation
        phase)] of every line, colour, brightness, line width)."""
        self.spectrum.update(f)
        _ease(self.energy, f, 5)
        bass, mid, treble = self.energy
        self.level += ((bass + mid + treble) / 3 - self.level) * min(1.0, f.dt * 4)
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 9)
        pace = 0.0 if f.silent else 0.2 + 1.3 * self.level + 0.6 * self.pulse
        self.clock += f.dt * pace
        self.hue += f.dt * pace * (0.012 + 0.05 * mid)
        s = min(w, h)
        n = len(self.RINGS)
        rings = []
        for k, (sides, size, m1, m2, m3, lines, hue) in enumerate(self.RINGS):
            lo = self.spectrum.at(k / n)
            hi = self.spectrum.at((k + 1) / n)
            v = min(1.0, (lo + hi) * 0.6)
            sign = 1 if k % 2 else -1
            self.turns[k] += f.dt * pace * (0.08 + 0.03 * k) * sign
            self.phases[k][0] += f.dt * pace * (0.5 + 0.8 * lo) * sign
            self.phases[k][1] -= f.dt * pace * (0.4 + 1.0 * hi) * sign
            # every ring goes round the colour wheel at its own pace, faster with its music
            self.hues[k] += f.dt * pace * (0.025 + 0.012 * k + 0.08 * v) * (1 if k % 2 else 0.8)
            hue = hue + self.hues[k] + 0.08 * v
            # the shape changes faster the louder its part of the music, with a kick on every beat
            self.morphs[k] += f.dt * pace * (0.35 + 0.05 * k + 0.9 * v) + (0.25 if f.beat > 0.95 else 0.0) * pace
            morph = self.morphs[k]
            seg = TAU / sides
            rings.append({
                "radius": s * size * (0.86 + 0.26 * v + 0.07 * self.pulse),
                "sides": sides,
                "roundness": 0.25 + 0.7 * math.sin(morph) + 0.15 * math.sin(2.3 * morph),
                "turn": self.turns[k],
                "width": self.WIDTH * (0.85 + 0.3 * math.sin(0.7 * morph + k)),
                # each line inside the ring is the shape turned a little further, as in string art
                "twist": seg * (0.3 + 0.45 * mid + 0.25 * self.pulse + 0.2 * math.sin(0.9 * morph)) * sign,
                "lobes": (sides * m1, sides * m2, sides * m3),
                "blend": 0.5 + 0.5 * math.sin(0.6 * morph + 0.8 * k + 2.0 * mid),
                "a1": 0.004 + 0.022 * lo + 0.008 * self.pulse, "p1": self.phases[k][0],
                "a2": 0.003 + 0.014 * hi, "p2": self.phases[k][1],
                "lines": lines,
                "colours": (_hsv(hue, 0.70 - 0.35 * self.pulse, 1.0),
                            _hsv(hue + 0.09, 0.55 - 0.3 * self.pulse, 1.0)),
                "bright": 0.45 + 0.55 * v + 0.3 * self.pulse,
            })
        lines = []
        for i, (lobes, count, amp, speed) in enumerate(self.FAMILIES):
            self.drift[i] += f.dt * pace * speed
            depth = amp * (0.55 + 0.9 * bass)
            for j in range(count):
                lines.append((lobes, 1 - self.FRAME / 2, self.FRAME / 2 * depth * (0.6 + 0.4 * (j % 2)),
                              self.drift[i] * lobes + j * TAU / count, self.drift[i] * 3 + j * 0.5))
        frame_colour = _hsv(0.55 + 0.1 * math.sin(self.hue * TAU * 0.7 + 2.0), 0.55, 1.0)
        frame = (w / 2 * 0.975, h / 2 * 0.965, self.POWER, self.FRAME, lines, frame_colour,
                 0.35 + 0.5 * self.level + 0.2 * self.pulse, max(1.0, s / 620))
        return rings, frame

    @staticmethod
    def shape(a, sides, roundness):
        """Radius of a ring's shape at angle a (radians, from its turn), 1 at
        the corners of the polygon; ``roundness`` 1 is a circle, below 0 the
        sides bend in to a star."""
        seg = TAU / sides
        poly = math.cos(seg / 2) / math.cos((a % seg) - seg / 2)
        return poly + (1.0 - poly) * roundness

    @classmethod
    def ring_radius(cls, ring, a, j):
        """Radius of line ``j`` of a ring at angle a (radians, from its turn):
        line 0 is the outer edge, each further one a little smaller and
        turned by ``twist`` over the width of the ring, all with the same
        waves, each a little further on."""
        n1, n2, n3 = ring["lobes"]
        u = j / max(1, ring["lines"] - 1)
        d = math.pi * j / ring["lines"]
        x = ring["blend"]
        wave = ring["a1"] * ((1 - x) * math.sin(n1 * a + ring["p1"] + d) + x * math.sin(n2 * a + ring["p1"] + d)) \
            + ring["a2"] * math.sin(n3 * a + ring["p2"] - 2 * d)
        return ring["radius"] * (1 - ring["width"] * u) \
            * cls.shape(a - ring["twist"] * u, ring["sides"], ring["roundness"]) * (1 + wave)

    @staticmethod
    def frame_point(cx, cy, hw, hh, power, q, a):
        """The point at angle a whose frame coordinate is q (1: the frame's edge)."""
        c, s = math.cos(a), math.sin(a)
        unit = (abs(c / hw) ** power + abs(s / hh) ** power) ** (1 / power)
        return cx + c * q / unit, cy + s * q / unit

    @staticmethod
    def frame_q(line, a):
        """Frame coordinate of a guilloché line at angle a."""
        lobes, centre, depth, phase, mod = line
        return centre + depth * math.sin(lobes * a + phase) * (0.75 + 0.25 * math.sin(3 * a + mod))

    def draw(self, cr, w, h, f):
        rings, (hw, hh, power, _band, lines, fcol, fbright, lw) = self.params(f, w, h)
        cx, cy = self.centre(w, h)
        cr.set_source_rgb(*self.GROUND)
        cr.paint()
        cr.save()
        cr.set_operator(cairo.OPERATOR_ADD)
        cr.set_line_width(lw)
        cr.set_source_rgba(*fcol, min(1.0, 0.55 * fbright))
        steps = 480
        for line in lines:
            for i in range(steps + 1):
                a = i / steps * TAU
                p = self.frame_point(cx, cy, hw, hh, power, self.frame_q(line, a), a)
                (cr.line_to if i else cr.move_to)(*p)
            cr.close_path()
            cr.stroke()
        # the rings: every line is the same wave a little further on
        cr.set_line_width(lw * 0.8)
        steps = 240
        for ring in rings:
            turn = ring["turn"]
            alpha = min(1.0, 0.45 * ring["bright"] * math.sqrt(self.CAIRO_STEP))
            for j in range(0, ring["lines"], self.CAIRO_STEP):
                for i in range(steps):
                    a = i / steps * TAU
                    r = self.ring_radius(ring, a, j)
                    p = (cx + math.cos(a + turn) * r, cy + math.sin(a + turn) * r)
                    (cr.line_to if i else cr.move_to)(*p)
                cr.close_path()
                cr.set_source_rgba(*ring["colours"][(j // self.CAIRO_STEP) % 2], alpha)
                cr.stroke()
        cr.restore()
        footer(cr, w, h, f.caption, family=self.font)


class TileFlight(Style):
    """A 1970s television ident in space: stars twinkle on a deep blue-black
    ground, in the middle a stylised eye of thin wire rings watches, and from
    behind the viewer glowing tiles, square slabs in orange, yellow, cyan and
    blue, fly past into the eye, large and blurred with light close by and
    ever smaller until its pupil swallows them. The music steers the flight:
    every part of the spectrum sends tiles from its own direction (bass from
    below, treble from above), as many and as large as it is loud, in its
    own colour (orange for the bass, yellow, cyan, blue for the treble),
    and all colours drift round the colour wheel, faster the louder it is
    and with a jump on every beat;
    every beat sends a burst of them and makes all tiles flash and swell,
    the loudness sets their speed. The
    eye opens wider the louder it is, its iris breathes with the bass and
    shifts its colour with the music, and its pupil widens on every beat.
    In silence everything stands still."""
    id, label = "tiles", "Tile flight (futura)"
    font = fonts.JOST

    GROUND = (rgb("#0A1024"), rgb("#010205"))
    WIRE = rgb("#C9D6E8")
    # bass to treble
    COLOURS = (rgb("#E8873A"), rgb("#F0B13A"), rgb("#F2D24A"), rgb("#5FC8E8"), rgb("#3F9BE0"), rgb("#2F6FD0"))
    SECTORS = 24
    MAX = 180
    NEAR, FAR = 0.32, 14.0         # depth where tiles appear and where they vanish
    STARS = 140
    FADE_IN = 0.45                 # seconds a new tile takes to fade and grow in

    def __init__(self, seed=7):
        self.spectrum = _Spectrum(rise=14.0, fall=3.0, blur=1)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.flash = 0.0           # the beat flash of all tiles, 0..1
        self.level = 0.0
        self.clock = 0.0
        self.open = 0.5
        self.hue = 0.0
        self.shift = 0.0
        self.tiles = []            # [angle, inner radius, length, half width, depth, thickness, spectrum position, size, age]
        self.rng = random.Random(seed)
        self._beat_ready = True

    def centre(self, w, h):
        return w / 2, h / 2

    def overlay_layout(self, w, h):
        # the cover and the song lines a third smaller, so the tunnel keeps the room
        return {"block_scale": 2 / 3}

    def band_of(self, angle):
        """Where in the spectrum the direction ``angle`` lies: 0 (bass) below,
        1 (treble) above, the same on the left and the right."""
        a = (angle - TAU / 4) % TAU                 # 0: straight down
        return 1.0 - abs(a - TAU / 2) / (TAU / 2)

    def colour_of(self, m):
        """Colour of a tile from spectrum position ``m``: the palette, turned
        round the colour wheel by the drifting ``shift``."""
        x = max(0.0, min(1.0, m)) * (len(self.COLOURS) - 1)
        i = min(int(x), len(self.COLOURS) - 2)
        h, sat, val = colorsys.rgb_to_hsv(*_mix(self.COLOURS[i], self.COLOURS[i + 1], x - i))
        return _hsv(h + self.shift, sat, val)

    def spawn(self, angle, v):
        rng = self.rng
        m = self.band_of(angle)
        size = 0.75 + 0.6 * v
        self.tiles.append([angle, rng.uniform(0.3, 0.75), rng.uniform(0.09, 0.16) * size,
                           rng.uniform(0.04, 0.07) * size, rng.uniform(self.NEAR, self.NEAR * 2.0),
                           rng.uniform(0.1, 0.22), m + rng.uniform(-0.08, 0.08), size, 0.0])

    def params(self, f, w, h):
        """Advance the state; returns (eye, tiles), in pixels. eye: dict with
        the half width and the opening of the lids, the iris radius and
        colour, the pupil radius and the turn of the wire rings; tiles, the
        furthest first: [(front quad, inner quad, colour, opacity, glow)]
        with the quads as four (x, y) corners."""
        self.spectrum.update(f)
        _ease(self.energy, f, 5)
        bass, mid, treble = self.energy
        self.level += ((bass + mid + treble) / 3 - self.level) * min(1.0, f.dt * 4)
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 9)
        self.flash += (f.beat - self.flash) * min(1.0, f.dt * 14)
        pace = 0.0 if f.silent else 0.25 + 1.5 * self.level + 0.6 * self.pulse
        self.clock += f.dt * pace
        self.hue += f.dt * pace * (0.03 + 0.08 * mid)
        # the tiles' colours drift round the colour wheel, faster the louder, a jump on every beat
        self.shift += f.dt * pace * (0.03 + 0.12 * self.level) + (0.04 if f.beat > 0.95 else 0.0) * pace
        if not f.silent:
            self.open += ((0.45 + 0.55 * min(1.0, self.level * 1.6)) - self.open) * min(1.0, f.dt * 3)
        if not f.silent:
            for i in range(self.SECTORS):
                angle = (i + self.rng.random()) / self.SECTORS * TAU
                v = self.spectrum.at(self.band_of(angle))
                if self.rng.random() < f.dt * (0.06 + 2.6 * v * v + 0.7 * self.level):
                    self.spawn(angle, v)
            if f.beat > 0.9 and self._beat_ready:
                for _ in range(4 + int(6 * bass)):
                    angle = self.rng.uniform(0, TAU)
                    self.spawn(angle, self.spectrum.at(self.band_of(angle)))
                self._beat_ready = False
            elif f.beat < 0.5:
                self._beat_ready = True
        speed = pace * 2.2
        for t in self.tiles:
            t[4] *= 1.0 + f.dt * speed * 0.9      # the same share of the way each moment: a steady flight
            t[0] += f.dt * pace * 0.05            # and a slow swirl
            t[8] += f.dt
        self.tiles = [t for t in self.tiles if t[4] < self.FAR][-self.MAX:]
        s = min(w, h)
        cx, cy = self.centre(w, h)
        foc = s * 0.5

        def proj(r, a, z):
            return cx + foc * r * math.cos(a) / z, cy + foc * r * math.sin(a) / z

        out = []
        for a, r0, length, half, z, depth, m, _size, age in sorted(self.tiles, key=lambda t: -t[4]):
            # a new tile does not pop up: it fades in and grows to its size
            grow = min(1.0, age / self.FADE_IN)
            grow = grow * grow * (3 - 2 * grow)
            length *= 0.45 + 0.55 * grow
            half *= 0.45 + 0.55 * grow
            r1 = r0 + length
            da = half / r0
            front = [proj(r0, a - da, z), proj(r1, a - da, z), proj(r1, a + da, z), proj(r0, a + da, z)]
            inner = [proj(r0, a - da, z), proj(r0, a + da, z), proj(r0, a + da, z + depth), proj(r0, a - da, z + depth)]
            near = 1.0 - math.log(z / self.NEAR) / math.log(self.FAR / self.NEAR)      # 1 close by, 0 in the eye
            alpha = min(1.0, near * 2.5) * grow
            # on every beat all tiles light up and swell a little
            k = self.flash
            mx, my = sum(p[0] for p in front) / 4, sum(p[1] for p in front) / 4
            sc = 1 + 0.22 * k
            front = [(mx + (x - mx) * sc, my + (y - my) * sc) for x, y in front]
            inner = [(mx + (x - mx) * sc, my + (y - my) * sc) for x, y in inner]
            colour = tuple(min(1.0, c * (0.7 + 0.6 * k) + 0.25 * k) for c in self.colour_of(m))
            out.append((front, inner, colour, alpha,
                        foc * 0.05 * near ** 2 / max(z, 0.2) * (1 + self.pulse) * grow * (1 + 1.5 * k)))
        eye = {"width": s * 0.24 * (1 + 0.04 * self.pulse), "open": self.open,
               "iris": s * 0.055 * (0.85 + 0.35 * bass), "pupil": s * 0.022 * (1 + 0.6 * self.pulse),
               "iris_colour": _hsv(0.55 + self.hue, 0.55, 1.0), "turn": self.clock * 0.3,
               "glow": 0.25 + 0.5 * self.level}
        return eye, out

    def star_field(self, w, h):
        """The stars: [(x, y, radius, brightness)], at fixed places, each
        lighting up and fading with the clock."""
        rnd = random.Random(4)
        t = self.clock * 2 + 3
        out = []
        for _ in range(self.STARS):
            x, y = rnd.random() * w, rnd.random() * h
            ph, sp, r = rnd.random() * TAU, 0.5 + rnd.random(), 1.0 + rnd.random()
            a = max(0.0, math.sin(t * sp + ph)) ** 2
            if a > 0.02:
                out.append((x, y, r, a))
        return out

    def eye_rings(self, cx, cy, eye, steps=72):
        """The wire rings of the eye: the lids (top and bottom) and three
        tilted rings round the iris, as lists of points."""
        wd, op = eye["width"], eye["open"]
        rings = []
        for k in range(3):
            pts = []
            tilt = eye["turn"] + k * TAU / 6
            ax, ay = wd * (0.62 - 0.08 * k), wd * (0.28 + 0.1 * k) * op
            for i in range(steps + 1):
                t = i / steps * TAU
                x, y = ax * math.cos(t), ay * math.sin(t)
                ct, st = math.cos(tilt * 0.3), math.sin(tilt * 0.3)
                pts.append((cx + x * ct - y * st, cy + x * st + y * ct))
            rings.append(pts)
        for side in (-1, 1):                    # the lids: an almond
            pts = []
            for i in range(steps + 1):
                t = i / steps
                x = (t * 2 - 1) * wd
                y = side * wd * 0.55 * op * math.sin(t * math.pi) ** 1.3
                pts.append((cx + x, cy + y))
            rings.append(pts)
        return rings

    def draw(self, cr, w, h, f):
        eye, tiles = self.params(f, w, h)
        cx, cy = self.centre(w, h)
        background(cr, w, h, *self.GROUND)
        for x, y, r, a in self.star_field(w, h):
            cr.set_source_rgba(1, 1, 1, 0.8 * a)
            cr.arc(x, y, r, 0, TAU)
            cr.fill()
        s = min(w, h)
        lw = max(1.0, s / 500)
        # the eye
        _glow(cr, cx, cy, eye["width"] * 1.3, ((0, self.WIRE, 0.18 * eye["glow"]), (1, self.WIRE, 0.0)))
        cr.set_line_width(lw)
        cr.set_source_rgba(*self.WIRE, 0.75)
        for pts in self.eye_rings(cx, cy, eye):
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.stroke()
        _glow(cr, cx, cy, eye["iris"], ((0, eye["iris_colour"], 0.9), (0.7, eye["iris_colour"], 0.6),
                                         (1, eye["iris_colour"], 0.0)))
        cr.set_source_rgb(0.0, 0.0, 0.0)
        cr.arc(cx, cy, eye["pupil"], 0, TAU)
        cr.fill()
        # the tiles, the furthest first
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for front, inner, colour, alpha, glow in tiles:
            if glow > 1.5:
                cr.move_to(*front[0])
                for p in front[1:]:
                    cr.line_to(*p)
                cr.close_path()
                cr.save()
                cr.set_operator(cairo.OPERATOR_ADD)
                for k in (1.0, 0.6, 0.3):
                    cr.set_line_width(glow * 2 * k)
                    cr.set_source_rgba(*_mix(colour, (1, 1, 1), 0.3), 0.07 * alpha)
                    cr.stroke_preserve()
                cr.new_path()
                cr.restore()
            for quad, shade in ((inner, 1.25), (front, 1.0)):
                cr.move_to(*quad[0])
                for p in quad[1:]:
                    cr.line_to(*p)
                cr.close_path()
                cr.set_source_rgba(*(min(1.0, c * shade) for c in colour), alpha)
                cr.fill()
        footer(cr, w, h, f.caption, family=self.font)


class _SongPalettes:
    """A set of palettes that moves on to the next one with every new song,
    with a short cross-fade. ``f.song`` names the song on air."""

    FADE = 1.2            # seconds

    def __init__(self, palettes):
        self.palettes = palettes
        self.index = 0
        self.song = None
        self.fade = 1.0

    def update(self, f):
        song = getattr(f, "song", "")
        if song and song != self.song:
            if self.song is not None:
                self.index = (self.index + 1) % len(self.palettes)
                self.fade = 0.0
            self.song = song
        self.fade = min(1.0, self.fade + f.dt / self.FADE)

    def colour(self, k):
        """Colour ``k`` of the palette on screen, cross-faded from the last."""
        new = self.palettes[self.index][k]
        if self.fade >= 1.0:
            return new
        old = self.palettes[(self.index - 1) % len(self.palettes)][k]
        t = self.fade * self.fade * (3 - 2 * self.fade)
        return _mix(old, new, t)


class Wave(Style):
    """1960s poster: six thick rows of round waves made of circle arcs,
    stacked on a cream ground and running from light to dark, without a
    corner anywhere. Every row is one part of
    the spectrum (treble at the top, bass at the bottom) with its own
    wavelength, long waves for the bass and short ones for the treble. A row
    rolls sideways as fast as its part of the spectrum is loud, so the rows
    drift against each other; every arc is as high as its part was
    loud a moment ago, the newest sound coming in at the left edge and
    travelling to the right. Nothing moves at random: in silence all stands
    still. Five palettes of the sixties take turns with every new song."""
    id, label = "wave", "Wave (futura)"

    INK = rgb("#141414")
    font = fonts.JOST
    # (cream ground, rows from the top to the bottom)
    PALETTES = tuple(tuple(rgb(c) for c in p) for p in (
        ("#F1E9D8", "#9BD3EA", "#55B6DE", "#1E93C4", "#0E5FA6", "#0B2F73", "#121212"),   # ocean
        ("#F3EAD3", "#F2C14E", "#F29E4C", "#E2711D", "#B5451B", "#6B2A14", "#1E1410"),   # mustard
        ("#EFEBD8", "#D6D58E", "#B5B95A", "#8A9A3B", "#5E7A2E", "#3A5122", "#18200F"),   # avocado
        ("#F6EADB", "#F7B2AD", "#F2727F", "#D9376E", "#9C2A6B", "#5B1E5C", "#1F1024"),   # flower power
        ("#F0EDE0", "#BFE3D0", "#7FCDB5", "#3AA597", "#E07A3F", "#B6462A", "#1C1A18"),   # mint
    ))
    ROWS = 6
    TOP, BOTTOM = 0.24, 0.80      # the band of waves, 0..1 of the height
    ARC = 20                      # points per half circle

    keeps_caption = True

    def __init__(self):
        self.spectrum = _Spectrum(rise=9.0, fall=2.2, blur=2)
        self.history = _History(150)             # five seconds across the screen
        self.phases = [0.0] * self.ROWS
        self.palette = _SongPalettes(self.PALETTES)

    def band(self, i):
        """Spectrum position of row ``i``: the treble at the top."""
        return 0.05 + 0.9 * (1.0 - i / (self.ROWS - 1))

    def _past(self, age, m):
        a = int(age)
        t = age - a
        return self.history.at(a, m) * (1 - t) + self.history.at(a + 1, m) * t

    def params(self, f):
        """Advance the state by one frame."""
        self.spectrum.update(f)
        self.history.push(self.spectrum.values, f.dt)
        self.palette.update(f)
        if not f.silent:
            for i in range(self.ROWS):
                v = self.spectrum.at(self.band(i))
                self.phases[i] += f.dt * (0.05 + 1.2 * v * v)    # loud rows roll fast

    def halves(self, i, w, h):
        """Shape of row ``i``: (y0, wavelength, phase, first, heights, thick).
        The row is a chain of arcs round y0, each ``wavelength`` / 2 wide and
        as high as its entry in ``heights`` (signed: up, down, up...), the
        first of them number ``first``, drawn ``thick`` wide."""
        n = self.ROWS
        pitch = (self.BOTTOM - self.TOP) * h / (n - 0.2)
        y0 = self.TOP * h + i * pitch
        wl = h * (0.27 + 0.25 * i / (n - 1))       # treble short, bass long
        top = wl / 4                                # a half circle at the most
        m = self.band(i)
        frames = max(1, len(self.history.frames) - 2)
        phase = self.phases[i]
        x0 = -h * 0.3
        first = math.floor((x0 / wl - phase) * 2)
        last = math.floor(((w - x0) / wl - phase) * 2)
        heights = []
        for k in range(first, last + 1):
            # one height per arc, from the sound at its middle
            xc = ((k + 0.5) / 2 + phase) * wl
            v = min(1.0, self._past(min(max(0.0, xc), w) / w * frames, m) * 1.25)
            heights.append(min(top, pitch * (0.08 + 0.55 * v)) * (1 if k % 2 == 0 else -1))
        return y0, wl, phase, first, heights, min(pitch * 1.2, wl * 0.42)

    def row(self, i, w, h):
        """Points (x, y) of the middle line of row ``i`` and its width. Every
        arc is part of a circle at least half the line's width in radius, so
        the thick line has no corners on its inner side either, and where two
        arcs of different height meet the line is smoothed."""
        y0, wl, phase, first, heights, thick = self.halves(i, w, h)
        s = wl / 4
        pts = []
        for k, amp in enumerate(heights, first):
            xc = ((k + 0.5) / 2 + phase) * wl
            a = max(abs(amp), 1e-3)
            r = (s * s + a * a) / (2 * a)
            theta = math.asin(min(1.0, s / r))
            sign = 1 if amp >= 0 else -1
            for j in range(self.ARC):
                phi = -theta + 2 * theta * j / self.ARC
                pts.append((xc + r * math.sin(phi), y0 - sign * (r * math.cos(phi) - (r - a))))
        pts.append((((first + len(heights)) / 2 + phase) * wl, y0))
        for _ in range(3):                          # round off the joins
            pts = [pts[0]] + [(x, (pts[j - 1][1] + 2 * y + pts[j + 1][1]) / 4)
                              for j, (x, y) in enumerate(pts[1:-1], 1)] + [pts[-1]]
        return pts, thick

    def overlay_layout(self, w, h):
        """Poster style: the station logo in the top left corner, the clock in
        dark ink at the top right, the album cover small at the bottom right
        and the song lines beside it, flush right."""
        m = h * 0.045
        cover = h * 0.09
        return {"logo": (m, m, h * 0.11), "cover": (w - m - cover, h - m - cover, cover),
                "text": (w - m - cover - h * 0.02, h - m - h * 0.07, min(w * 0.4, h * 0.8)),
                "align": "right", "text_scale": 0.4, "ink": self.INK, "clock_ink": self.INK}

    def draw(self, cr, w, h, f):
        self.params(f)
        pal = self.palette
        cr.set_source_rgb(*pal.colour(0))
        cr.paint()
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for i in range(self.ROWS):
            pts, thick = self.row(i, w, h)
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.set_source_rgb(*pal.colour(i + 1))
            cr.set_line_width(thick)
            cr.stroke()
        self.name(cr, w, h, f.caption)

    def name(self, cr, w, h, text):
        """The station name at the bottom left, in ink, like a poster's title."""
        if not text:
            return
        cr.save()
        cr.select_font_face(self.font, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(max(12.0, h * 0.06))
        cr.move_to(h * 0.045, h * 0.955)
        cr.set_source_rgb(*self.INK)
        cr.show_text(text)
        cr.restore()


class RayWreath(Style):
    """Cinema of the seventies: pleated rays of light, each with a lit and a
    shaded side, fan out from a bright yellow point below the middle. Every
    ray is one part of the spectrum (the bass straight up and down, the
    treble to the sides) and shines brighter and reaches further the louder
    it is; the yellow core flares with every beat and the whole wreath turns
    slowly while music plays. In the middle the station name in slanted,
    extruded letters with an orange and gold face. The rays are blue, red or
    green, a new colour with every new song."""
    id, label = "raywreath", "Ray wreath (futura)"

    font = fonts.JOSEFIN_SANS
    CORE = rgb("#FFE45C")
    # night, deep, main, pale
    PALETTES = tuple(tuple(rgb(c) for c in p) for p in (
        ("#0A0F2A", "#161C6A", "#2F43B5", "#9CC2E4"),     # blue
        ("#1A0204", "#6A0A10", "#E0202A", "#FF7A6A"),     # red
        ("#04180D", "#0B4A24", "#1F9A48", "#A8E2A0"),     # green
    ))
    FACE = (rgb("#FFE08A"), rgb("#FF9A2E"), rgb("#E0451A"))
    DEPTH = (rgb("#5A1406"), rgb("#B0380E"))
    RAYS = 44
    CENTRE = (0.5, 0.62)

    keeps_caption = True

    def __init__(self, seed=3):
        self.spectrum = _Spectrum(rise=12.0, fall=2.5, blur=1)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.turn = 0.0
        rng = random.Random(seed)          # the fixed, uneven shape of the wreath
        self.offsets = [rng.uniform(-0.075, 0.075) for _ in range(self.RAYS)]
        self.widths = [rng.uniform(0.55, 0.95) for _ in range(self.RAYS)]
        self.palette = _SongPalettes(self.PALETTES)

    def params(self, f):
        """Advance the state; returns [(a0, a1, level)] for the rays and the
        overall level."""
        self.spectrum.update(f)
        self.palette.update(f)
        _ease(self.energy, f, 5)
        level = sum(self.energy) / 3
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 8)
        if not f.silent:
            self.turn += f.dt * (0.01 + 0.03 * level)
        rays = []
        n = self.RAYS
        for k in range(n):
            a0 = TAU * ((k + self.offsets[k]) / n + self.turn)
            a1 = a0 + TAU / n * self.widths[k]
            m = 1.0 - abs(math.sin((a0 + a1) / 2))     # bass up and down, treble to the sides
            rays.append((a0, a1, min(1.0, self.spectrum.at(0.03 + 0.94 * m) * 1.25)))
        return rays, level

    def overlay_layout(self, w, h):
        """The station logo in the top left corner, the clock as usual at the
        top right, the album cover at the bottom left and the song lines
        beside it, flush left."""
        m = h * 0.045
        cover = h * 0.2
        text_h = h * 0.1
        return {"logo": (m, m, h * 0.12), "cover": (m, h - m - cover, cover),
                "text": (m + cover + h * 0.03, h - m - cover / 2 - text_h / 2, min(w * 0.5, h)),
                "align": "left", "text_scale": 0.6}

    def draw(self, cr, w, h, f):
        rays, level = self.params(f)
        night, deep, main, pale = (self.palette.colour(k) for k in range(4))
        cx, cy = w * self.CENTRE[0], h * self.CENTRE[1]
        cr.set_source_rgb(*night)
        cr.paint()
        reach = math.hypot(w, h)
        for a0, a1, v in rays:
            r1 = reach * (0.55 + 0.45 * v)
            light = 0.35 + 0.65 * v
            g = cairo.RadialGradient(cx, cy, 0, cx, cy, r1)
            g.add_color_stop_rgba(0.0, *self.CORE, 0.0)
            g.add_color_stop_rgba(0.06, *self.CORE, 0.9 * light)
            g.add_color_stop_rgba(0.22, *_mix(pale, self.CORE, 0.3 * light), 0.85 * light + 0.1)
            g.add_color_stop_rgba(0.5, *_mix(main, pale, 0.5 * light), 0.9)
            g.add_color_stop_rgba(1.0, *deep, 0.0)
            cr.move_to(cx, cy)
            cr.arc(cx, cy, r1, a0, a1)
            cr.close_path()
            cr.set_source(g)
            cr.fill()
            # the pleat: a shaded side and a thin lit edge
            cr.move_to(cx, cy)
            cr.arc(cx, cy, r1, a0, a0 + (a1 - a0) * 0.4)
            cr.close_path()
            cr.set_source_rgba(*night, 0.45)
            cr.fill()
            cr.move_to(cx, cy)
            cr.arc(cx, cy, r1, a1 - (a1 - a0) * 0.12, a1)
            cr.close_path()
            cr.set_source_rgba(1, 1, 1, 0.10 * light)
            cr.fill()
        r = h * (0.10 + 0.12 * level + 0.18 * self.pulse)
        _glow(cr, cx, cy, r, ((0, (1.0, 0.98, 0.8), 0.95), (0.4, self.CORE, 0.4), (1, self.CORE, 0.0)))
        g = cairo.RadialGradient(cx, cy, h * 0.3, cx, cy, reach * 0.6)
        g.add_color_stop_rgba(0, 0, 0, 0, 0)
        g.add_color_stop_rgba(1, 0, 0, 0.05, 0.6)
        cr.set_source(g)
        cr.paint()
        self.title(cr, w, h, f.caption, self.title_scale())

    TITLE_Y = 0.36

    def title_scale(self):
        """The station name swells a little with the beat."""
        return 1.0 + 0.04 * self.pulse

    def title(self, cr, w, h, text, scale=1.0):
        """The station name in slanted, extruded letters above the core."""
        if not text:
            return
        y = h * self.TITLE_Y
        cr.save()
        cr.select_font_face(self.font, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        size = min(h * 0.2, w * 1.5 / max(4, len(text)))
        cr.set_font_size(size * scale)
        ext = cr.text_extents(text)
        cr.translate(0, y)
        cr.transform(cairo.Matrix(1, 0, -0.22, 1, 0, 0))      # slanted
        cr.translate(0, -y)
        x = w / 2 - ext.width / 2 - ext.x_bearing
        base = y + ext.height / 2
        depth = size * 0.16
        steps = 16
        for s in range(steps, 0, -1):
            t = s / steps
            cr.move_to(x + depth * 0.15 * t, base + depth * 1.2 * t)
            cr.text_path(text)
            cr.set_source_rgb(*_mix(self.DEPTH[0], self.DEPTH[1], 1 - t))
            cr.fill()
        # the light rim first and the face over it: the letters of variable
        # fonts are made of overlapping parts, whose inner outlines must not show
        cr.move_to(x, base)
        cr.text_path(text)
        cr.set_source_rgba(*rgb("#FFF1C4"), 0.8)
        cr.set_line_width(max(2.0, size * 0.024))
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke_preserve()
        g = cairo.LinearGradient(0, base + ext.y_bearing, 0, base)
        for stop, colour in zip((0.0, 0.45, 1.0), self.FACE):
            g.add_color_stop_rgb(stop, *colour)
        cr.set_source(g)
        cr.fill()
        cr.restore()


def _smooth(e0, e1, x):
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3 - 2 * t)


# -- the ornaments of the mandala, drawn in a cell of a ring: u across (cell
#    widths, -0.5..0.5), w outwards (cell widths from the ring's inner edge) --
def _bezier(p0, p1, p2, p3, steps=14):
    out = []
    for i in range(steps + 1):
        t = i / steps
        a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3
        out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def _spiral(cx, cy, r0, r1, a0, a1, steps=28):
    """From radius r0 at angle a0 to radius r1 at angle a1 (radians, w up)."""
    return [(cx + (r0 + (r1 - r0) * i / steps) * math.cos(a0 + (a1 - a0) * i / steps),
             cy + (r0 + (r1 - r0) * i / steps) * math.sin(a0 + (a1 - a0) * i / steps)) for i in range(steps + 1)]


def _ribbon(pts, w0, w1):
    """A brush stroke along ``pts``, ``w0`` wide at the start and ``w1`` at the end."""
    lengths = [0.0]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        lengths.append(lengths[-1] + math.hypot(x1 - x0, y1 - y0))
    total = lengths[-1] or 1.0
    left, right = [], []
    for i, (x, y) in enumerate(pts):
        (xa, ya), (xb, yb) = pts[max(0, i - 1)], pts[min(len(pts) - 1, i + 1)]
        dx, dy = xb - xa, yb - ya
        d = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / d, dx / d
        half = (w0 + (w1 - w0) * lengths[i] / total) / 2
        left.append((x + nx * half, y + ny * half))
        right.append((x - nx * half, y - ny * half))
    return left + right[::-1]


def _leaf(p0, p1, width, steps=14):
    """A pointed leaf from p0 to p1."""
    (x0, y0), (x1, y1) = p0, p1
    d = math.hypot(x1 - x0, y1 - y0) or 1.0
    nx, ny = -(y1 - y0) / d, (x1 - x0) / d
    side = [(math.sin(math.pi * i / steps) ** 0.8 * width / 2, i / steps) for i in range(steps + 1)]
    return [(x0 + (x1 - x0) * t + nx * h, y0 + (y1 - y0) * t + ny * h) for h, t in side] + \
           [(x0 + (x1 - x0) * t - nx * h, y0 + (y1 - y0) * t - ny * h) for h, t in reversed(side)]


def _oval(cx, cy, rx, ry, steps=20):
    return [(cx + rx * math.cos(i * TAU / steps), cy + ry * math.sin(i * TAU / steps)) for i in range(steps)]


def _mirror(pts):
    return [(-x, y) for x, y in reversed(pts)]


def _band(top, bottom=0.0):
    """A cell's piece of the ring the ornaments sit on."""
    return [(-0.52, bottom), (0.52, bottom), (0.52, top), (-0.52, top)]


def _ornaments():
    """name: (repeats around the ring, [(outline, tone)]), tone 0 dark, 0.5
    the ring's colour, 1 light, below 0 black; the parts are drawn in this
    order. Every ornament sits on a ring of its own, as in the original."""
    scroll = _bezier((0.04, 0.18), (0.1, 0.55), (0.35, 0.82), (0.42, 0.6)) + \
        _spiral(0.32, 0.56, 0.108, 0.02, math.atan2(0.04, 0.1), math.atan2(0.04, 0.1) - 1.4 * math.pi)[1:]
    heart = _bezier((0.02, 0.22), (0.3, 0.3), (0.5, 0.7), (0.36, 0.95)) + \
        _spiral(0.2, 0.88, 0.175, 0.04, math.atan2(0.07, 0.16), math.atan2(0.07, 0.16) + 1.25 * math.pi)[1:]
    wave = _bezier((-0.3, 0.25), (-0.3, 0.65), (-0.1, 0.95), (0.12, 0.95)) + \
        _spiral(0.12, 0.72, 0.23, 0.05, math.pi / 2, math.pi / 2 - 2.0 * math.pi)[1:]
    tendril = _bezier((-0.2, 0.05), (-0.2, 0.3), (0.0, 0.38), (0.1, 0.3)) + \
        _spiral(0.1, 0.22, 0.08, 0.02, math.pi / 2, math.pi / 2 - 1.5 * math.pi)[1:]
    ray = _bezier((0.32, 0.25), (0.25, 0.6), (0.1, 1.0), (0.0, 1.45))
    return {
        # a ring with pairs of big scrolls curling outwards and spikes between them
        "frame": (10, [(_band(0.28), 0.5), (_ribbon(scroll, 0.13, 0.035), 0.5),
                       (_mirror(_ribbon(scroll, 0.13, 0.035)), 0.5), (_leaf((0.5, 0.1), (0.5, 0.62), 0.13), 0.8),
                       (_leaf((0, 0.18), (0, 0.52), 0.11), 0.85), (_oval(0.32, 0.56, 0.035, 0.035), -1)]),
        # a lattice of hearts, each of two scrolls, with dark eyes between
        "lattice": (12, [(_band(0.36), 0.5), (_oval(0.5, 0.6, 0.09, 0.14), -1),
                         (_ribbon(heart, 0.17, 0.05), 0.35), (_mirror(_ribbon(heart, 0.17, 0.05)), 0.35),
                         (_leaf((0, 0.45), (0, 1.05), 0.17), 0.7)]),
        # a sun of curling waves, with light petals between
        "sun": (12, [(_leaf((0.5, 0.05), (0.5, 1.06), 0.42), 0.75), (_band(0.42), 0.5),
                     (_oval(0.12, 0.72, 0.08, 0.08), -1), (_ribbon(wave, 0.22, 0.07), 0.55)]),
        # a crown of trefoils with black dots
        "crown": (12, [(_band(0.36), 0.5), (_leaf((0.5, 0.2), (0.5, 0.78), 0.11), 0.85),
                       (_oval(0, 0.32, 0.12, 0.12), 0.6), (_oval(0.22, 0.47, 0.14, 0.14), 0.6),
                       (_oval(-0.22, 0.47, 0.14, 0.14), 0.6), (_oval(0, 0.66, 0.2, 0.27), 0.7),
                       (_oval(0, 0.66, 0.06, 0.06), -1)]),
        # a flower of many pointed petals, light tendrils on its ring
        "flower": (20, [(_leaf((0, 0.2), (0, 1.7), 0.7), 0.55), (_leaf((0, 0.45), (0, 1.4), 0.12), 0.35),
                        (_band(0.5), 0.5), (_ribbon(tendril, 0.07, 0.02), 0.95)]),
        # a star of sharp rays with black wedges between them
        "star": (16, [(_band(0.42), 0.5), (ray + _mirror(ray), 0.55),
                      ([(0.39, 0.3), (0.61, 0.3), (0.5, 0.9)], -1)]),
    }


def tone_colour(c, t):
    """The ring's colour ``c`` at tone ``t``: 0 dark, 0.5 itself, 1 light,
    below 0 black."""
    if t < 0.0:
        return (c[0] * 0.06, c[1] * 0.06, c[2] * 0.06)
    if t < 0.5:
        k = 0.25 + 1.5 * t
        return (c[0] * k, c[1] * k, c[2] * k)
    return _mix(c, (1.0, 1.0, 1.0), (t - 0.5) * 0.9)


class Mandala(Style):
    """A colour television teaser of the late sixties: rings of ornaments
    come out of a dark elliptical hole in the middle and drift steadily
    outwards as through a kaleidoscope. Every ornament sits on a ring of
    its own: pairs of big scrolls with spikes between them, a lattice of
    hearts, a crown of trefoils, a sun of curling waves, a star of sharp
    rays and a flower of pointed petals, each repeated ten to twenty times
    around. The rings come in the original's order of ornaments and
    colours: magenta, navy, teal, yellow, orange, pink, light pink, green,
    cream, red, and again. The zoom keeps one steady pace; new rings come
    only while there is sound, so the first one appears with the first
    sound, every new ring fades in and when the sound stops all of them
    fade out while they drift on. The bass and
    every beat light the colours up and flash the hole's rim; every ring
    shines a little with its part of the spectrum (bass inside, treble
    outside). Without sound and rings the picture stands still."""
    id, label = "mandala", "Mandala (futura)"
    font = fonts.JOST

    ASPECT = 1.3                   # the hole and the rings are this much wider than high
    CORE = 0.2                     # radius of the hole, 1: half the shorter side
    SPACING = 1.25                 # a new ring when the last one is this much bigger
    GROW = 1.8                     # a ring's ornaments reach this many times its inner radius
    FAR = 3.6                      # rings beyond this are gone
    RATE = 0.28                    # the steady zoom: growth of the log of the radius per second
    ALPHA = 0.75                   # the ornaments are transparent, the rings beneath shine through
    FILL = 0.32                    # every ring fills its inside thinly with its colour, as in the original
    FADE_IN, FADE_OUT = 1.0, 2.5   # seconds a new ring takes to appear, the rings to go when the sound stops
    ORNAMENTS = _ornaments()
    # the rings as they come out, ornament and colour, after the original:
    # magenta, navy, teal, yellow, orange, pink, light pink, green, cream, red
    SEQUENCE = tuple((name, rgb(c)) for name, c in (
        ("frame", "#D82C7C"), ("lattice", "#28348A"), ("crown", "#1E8C84"), ("sun", "#F0C44C"),
        ("star", "#F08A3A"), ("flower", "#E8407E"), ("lattice", "#F2BCD4"), ("crown", "#2A9A78"),
        ("sun", "#F4DC8C"), ("frame", "#E0403C")))

    def __init__(self, seed=None):
        self.spectrum = _Spectrum(rise=8.0, fall=2.0, blur=2)
        self.energy = [0.0, 0.0, 0.0]
        self.pulse = 0.0
        self.count = 0
        self.rings = []                 # outermost first; the first comes with the first sound

    def _ring(self, s):
        name, colour = self.SEQUENCE[self.count % len(self.SEQUENCE)]
        self.count += 1
        return {"s": s, "name": name, "n": self.ORNAMENTS[name][0], "turn": 0.0, "shown": 0.0,
                "spin": 0.012 * (1 if self.count % 2 else -1), "colour": colour}

    def unit(self, w, h):
        return min(w, h) * 0.5

    def overlay_layout(self, w, h):
        """The mandala keeps the middle: the station logo small in the top left
        corner, the clock as usual at the top right, the album cover in the
        bottom left corner with the song lines beside it, flush left, on a
        soft dark shade so they read over the bright rings."""
        m = h * 0.045
        cover = h * 0.22
        text_h = h * 0.1
        return {"logo": (m, m, h * 0.12), "cover": (m, h - m - cover, cover),
                "text": (m + cover + h * 0.03, h - m - cover / 2 - text_h / 2, min(w * 0.5, h)),
                "align": "left", "text_scale": 0.6,
                "backdrop": (m + cover * 0.9, h - m - cover / 2, h * 0.62)}

    def params(self, f):
        """Advance the state; returns (rings, core). rings, outermost first,
        as dicts: s (inner radius, 1: half the shorter side, before the
        aspect), name and n (repeats) of the ornament, turn, colour, bright
        (with the fade at the edge), light (how much the bright parts are
        lightened), opacity (with the fade in and out) and fill (opacity
        of the ring's colour inside it, over the rings beneath).
        core: (radius, rim colour, rim brightness)."""
        self.spectrum.update(f)
        _ease(self.energy, f, 4)
        bass, mid, treble = self.energy
        self.pulse += (f.beat - self.pulse) * min(1.0, f.dt * 8)
        # the zoom never stops while there are rings; new ones come only with sound
        grow = math.exp(f.dt * self.RATE) if self.rings else 1.0
        for ring in self.rings:
            ring["s"] *= grow
            ring["turn"] += f.dt * ring["spin"]
            # new rings fade in; when the sound stops, all of them fade out
            if f.silent:
                ring["shown"] = max(0.0, ring["shown"] - f.dt / self.FADE_OUT)
            else:
                ring["shown"] = min(1.0, ring["shown"] + f.dt / self.FADE_IN)
        self.rings = [r for r in self.rings if r["s"] < self.FAR and (r["shown"] > 0 or not f.silent)]
        birth = self.CORE * 0.85
        if not f.silent:
            if not self.rings:
                self.count = 0                            # from the start of the order again
            if not self.rings or self.rings[-1]["s"] > birth * self.SPACING ** 2:
                self.rings.append(self._ring(birth))      # the first, or the first after a pause
            while self.rings[-1]["s"] >= birth * self.SPACING:
                self.rings.append(self._ring(self.rings[-1]["s"] / self.SPACING))
        span = math.log(self.FAR / birth)
        out = []
        for ring in self.rings:
            s = ring["s"]
            v = min(1.0, self.spectrum.at(math.log(s / birth) / span) * 1.3)
            fade = 1.0 - _smooth(2.4, self.FAR, s)          # the outermost fade into the dark
            # the bass and the beat light the colours up, the treble a little too
            out.append({"s": s, "name": ring["name"], "n": ring["n"], "turn": ring["turn"],
                        "colour": ring["colour"], "light": 0.25 * bass + 0.25 * self.pulse + 0.1 * treble,
                        "bright": fade * (0.9 + 0.15 * v + 0.1 * bass),
                        "opacity": self.ALPHA * _smooth(0, 1, ring["shown"]),
                        "fill": self.FILL * _smooth(0, 1, ring["shown"])})
        newest = self.rings[-1]["colour"] if self.rings else self.SEQUENCE[0][1]
        rim = _mix(newest, (0.95, 0.25, 0.15), 0.5)
        return out, (self.CORE, rim, 0.5 + 0.2 * mid + 0.6 * self.pulse)

    @classmethod
    def depth(cls, n):
        """Height of a ring's cell in cell widths."""
        return math.log(cls.GROW) * n / TAU

    def draw(self, cr, w, h, f):
        rings, (core, rim, rim_bright) = self.params(f)
        u = self.unit(w, h)
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        cr.save()
        cr.translate(w / 2, h / 2)
        cr.scale(u * self.ASPECT, u)
        ln = math.log(self.GROW)
        for ring in rings:
            if ring["bright"] <= 0.01 or ring["opacity"] <= 0.003:
                continue
            n = ring["n"]
            cw, height = TAU / n, self.depth(n)
            s, turn = ring["s"], ring["turn"]
            step = 1 if s * cw * u > 40 else 2 if s * cw * u > 12 else 4      # fewer points for tiny cells
            # the ring's colour thinly inside it, over the rings beneath
            cr.arc(0, 0, s, 0, TAU)
            cr.set_source_rgba(*(min(1.0, x * ring["bright"]) for x in ring["colour"]), ring["fill"])
            cr.fill()
            cr.push_group()
            for outline, t in self.ORNAMENTS[ring["name"]][1]:
                c = tone_colour(ring["colour"], min(1.0, t + ring["light"] * t))
                cr.set_source_rgb(*(min(1.0, x * ring["bright"]) for x in c))
                pts = outline[::step]
                for i in range(n):
                    a0 = turn + (i + 0.5) * cw
                    for j, (x, y) in enumerate(pts):
                        rr = s * math.exp(y / height * ln)
                        (cr.line_to if j else cr.move_to)(math.cos(a0 + x * cw) * rr, math.sin(a0 + x * cw) * rr)
                    cr.close_path()
                cr.fill()
            cr.pop_group_to_source()
            cr.paint_with_alpha(ring["opacity"])
        # the hole: almost black, with a dark red rim that flashes on the beat
        g = cairo.RadialGradient(0, 0, core * 0.8, 0, 0, core * 1.25)
        g.add_color_stop_rgba(0.0, 0.03, 0.0, 0.02, 1.0)
        g.add_color_stop_rgba(0.42, 0.03, 0.0, 0.02, 1.0)
        g.add_color_stop_rgba(0.62, *rim, min(1.0, rim_bright))
        g.add_color_stop_rgba(1.0, *rim, 0.0)
        cr.arc(0, 0, core * 1.25, 0, TAU)
        cr.set_source(g)
        cr.fill()
        cr.restore()
        footer(cr, w, h, f.caption, family=self.font)


class GoomHD(Style):
    """GOOM 2k4 at the screen's own resolution.

    The logic is GOOM's own, ported to Python in :mod:`lindvb.goom` and run at
    GOOM's 30 frames per second: sound and goom detection, the eight states,
    the zoom filter modes and transitions, scope lines, 3D tentacles,
    fireworks and the IFS fractal. The GPU renderer
    (``lindvb.ui.gpuvisuals.GoomRenderer``) computes GOOM's displacement field
    and draws everything at full resolution. Without OpenGL a small cairo
    version is drawn instead.
    """
    id, label = "goomhd", "Goom HD (GPU)"

    def __init__(self, seed=None):
        self.seed = seed
        self.core = None
        self._acc = 0.0
        self._buf = None
        self._field = None

    def steps(self, f, w, h, max_steps=2):
        """Advance GOOM by the frames due since the last call (at most ``max_steps``)."""
        from .goom import VH, STEP_RATE, GoomCore, pcm_to_goom
        width = max(16, int(round(VH * w / max(1, h))))
        if self.core is None:
            self.core = GoomCore(width, self.seed)
        else:
            self.core.set_width(width)
        period = 1.0 / STEP_RATE
        self._acc = min(self._acc + f.dt, max_steps * period)
        left, right = f.pcm if f.pcm else ([], [])
        d0, d1 = pcm_to_goom(left), pcm_to_goom(right or left)
        out = []
        while self._acc >= period - 1e-4:
            self._acc -= period
            out.append(self.core.update(d0, d1))
        return out

    # -- without OpenGL: GOOM's frames drawn small with cairo ---------------------------
    def draw(self, cr, w, h, f):
        frames = self.steps(f, w, h)
        if self.core is None:
            return
        gw, gh = self.core.w, self.core.h
        buf = self._buf
        if buf is None or buf.get_width() != gw:
            buf = self._buf = cairo.ImageSurface(cairo.FORMAT_RGB24, gw, gh)
        for fr in frames:
            if fr.new_field is not None:
                self._field = fr.new_field
            fd = self._field
            new = cairo.ImageSurface(cairo.FORMAT_RGB24, gw, gh)
            c = cairo.Context(new)
            if fd is not None:
                mx, my = fd.middle[0] * gw, fd.middle[1] * gh
                zoom = 1.0 / max(0.5, 1.0 - (1.0 + fd.speed) / 50.0)
                c.translate(mx, my)
                c.scale(zoom, zoom)
                c.translate(-mx, -my)
            c.set_source_surface(buf, 0, 0)
            c.paint_with_alpha(0.97)
            c.identity_matrix()
            c.set_operator(cairo.OPERATOR_ADD)
            c.set_line_width(1.0)
            for pts, col in fr.lines:
                c.set_source_rgb(*(v / 255 for v in col))
                c.move_to(*pts[0])
                for p in pts[1:]:
                    c.line_to(*p)
                c.stroke()
            for x, y, col in fr.points:
                c.set_source_rgb(*(v / 255 for v in col))
                c.rectangle(x, y, 2, 2)
                c.fill()
            for x0, y0, x1, y1, col in fr.stars:
                c.set_source_rgb(*(v / 255 for v in col))
                c.move_to(x0, y0)
                c.line_to(x1, y1)
                c.stroke()
            buf = self._buf = new
        cr.save()
        cr.scale(w / gw, h / gh)
        cr.set_source_surface(buf, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_BILINEAR)
        cr.paint()
        cr.restore()
        footer(cr, w, h, f.caption)


STYLES = [GlowWaves, Nebula, LightRibbons, Pulsar, Spirograph, Supernova, OccasusSolis, AuroraBorealis,
          OpArt, RadioTower, StationClock, WorldClock, StripeFan, Resonance,
          Kaleidoscope, TileFlight, Wave, RayWreath, Mandala, GoomHD,
          SpectrumBars, VUMeters, Oscilloscope, Blank]
DEFAULT_STYLE = GlowWaves.id


def style_by_id(style_id):
    return next((s for s in STYLES if s.id == style_id), None)
