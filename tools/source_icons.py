#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Draws the source icons of the channel list (issue #250) and writes them as
lindvb/icons/hicolor/scalable/actions/lindvb-source-*-symbolic.svg.

The icons are drawn as strokes (1.3 wide, as the stereo and original language
rings) and turned into filled outlines: GTK recolours only the fills of a
symbolic icon. Needs shapely (pip install shapely); not used at run time.

    python3 tools/source_icons.py [output folder]
"""
import math
import os
import sys
from shapely.geometry import LineString, Polygon, Point, box
from shapely.ops import unary_union
from shapely import affinity

W = 1.3           # stroke, as the stereo / original language rings


def line(pts, w=W, cap="flat", join="mitre"):
    caps = {"flat": 2, "round": 1, "square": 3}
    joins = {"mitre": 2, "round": 1, "bevel": 3}
    return LineString(pts).buffer(w / 2, cap_style=caps[cap], join_style=joins[join], mitre_limit=3)


def arc(cx, cy, r, a0, a1, n=48):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / n)),
             cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / n))) for i in range(n + 1)]


def ring(cx, cy, r, w=W):
    return Point(cx, cy).buffer(r + w / 2, 64).difference(Point(cx, cy).buffer(r - w / 2, 64))


def rbox(x0, y0, x1, y1, r=0.5):
    return box(x0 + r, y0 + r, x1 - r, y1 - r).buffer(r, 16)


def frame(x0, y0, x1, y1, r=1.0, w=W):
    return rbox(x0, y0, x1, y1, r).difference(rbox(x0 + w, y0 + w, x1 - w, y1 - w, max(r - w, 0.05)))


def path_d(geom):
    polys = [geom] if geom.geom_type == "Polygon" else list(geom.geoms)
    out = []
    for p in polys:
        for r in [p.exterior, *p.interiors]:
            c = list(r.coords)[:-1]
            out.append("M" + " L".join(f"{x:.2f} {y:.2f}" for x, y in c) + " Z")
    return " ".join(out)


# -- the icons ---------------------------------------------------------------

def terrestrial():
    """1960s roof antenna (Yagi): a boom with elements getting shorter towards
    the front, on a mast."""
    by = 5.0
    parts = [line([(0.8, by), (15.2, by)])]                       # boom
    for x, h in [(1.5, 4.4), (4.6, 3.4), (11.4, 2.4), (14.5, 1.6)]:
        parts.append(line([(x, by - h), (x, by + h)]))            # elements
    parts.append(line([(8, by - 2.4), (8, 15.5)]))               # mast (dipole above)
    parts.append(line([(5.6, 15.5 - 0.65), (10.4, 15.5 - 0.65)]))  # roof clamp
    return unary_union(parts)


def dish(scale=1.0, dx=0.0, dy=0.0, stand=True):
    """Satellite dish, side view: a bowl looking up and to the right, the arm
    with the LNB in front of it, on a short stand."""
    # bowl: half of an ellipse (rim 11 wide, 3.6 deep), as an outline;
    # drawn with the rim horizontal, the bowl hanging below, then turned
    e = Point(0, 0).buffer(1, 96)
    bowl = affinity.scale(e, 6.0, 4.0).intersection(box(-7, 0, 7, 5))   # filled bowl
    arm = line([(0, 0.5), (0, -5.6)], w=1.1)
    lnb = rbox(-1.1, -7.2, 1.1, -5.0, 0.45)
    g = unary_union([bowl, arm, lnb])
    g = affinity.rotate(g, 40, origin=(0, 0))          # rim from lower right to upper left
    g = affinity.translate(g, 8.4, 7.6)
    parts = [g]
    if stand:
        parts.append(line([(6.6, 10.0), (6.6, 15.5)]))
        parts.append(line([(3.4, 15.5 - 0.65), (9.8, 15.5 - 0.65)]))
    g = unary_union(parts)
    return affinity.translate(affinity.scale(g, scale, scale, origin=(0, 0)), dx, dy)


def satellite():
    return dish()


def cable():
    """Coax plug (F connector) with its cable coming in from below."""
    parts = []
    # cable: from bottom left, bending to the right into the plug
    pts = [(1.4, 15.6)] + arc(6.4, 10.0, 5.0, 180, 270, 24)[0:]
    pts = [(1.4, 15.6), (1.4, 10.0)] + arc(5.4, 10.0, 4.0, 180, 270, 24)[1:] + [(6.2, 6.0)]
    parts.append(line(pts, w=2.0))
    # nut (hex, side view): a tall box with two lines
    parts.append(frame(6.0, 2.6, 10.0, 9.4, 0.6))
    parts.append(line([(6.6, 6.0), (9.4, 6.0)]))
    # sleeve + centre pin
    parts.append(box(10.0, 4.2, 12.4, 7.8).difference(box(10.0, 5.4, 12.4, 6.6)))
    parts.append(line([(12.4, 6.0), (15.4, 6.0)], w=1.0, cap="flat"))
    return unary_union(parts)


def iptv():
    """Network: a computer on top, the cable down to a bus with two below."""
    parts = [frame(5.0, 0.6, 11.0, 5.4, 0.8)]
    parts.append(line([(8, 5.4), (8, 10.4)]))
    parts.append(line([(2.6, 8.6), (13.4, 8.6)]))
    parts.append(line([(2.6, 8.6 - 0.65), (2.6, 10.4)]))
    parts.append(line([(13.4, 8.6 - 0.65), (13.4, 10.4)]))
    for x in (0.4, 5.6, 10.8):
        parts.append(rbox(x, 10.4, x + 4.8, 15.4, 0.8))
    return unary_union(parts)


def tvheadend():
    """A server (two rack units) with a small antenna: the headend in the house."""
    parts = []
    for y0 in (5.8, 10.8):
        u = rbox(0.6, y0, 15.4, y0 + 4.6, 1.0).difference(rbox(1.9, y0 + 1.3, 14.1, y0 + 3.3, 0.2))
        parts.append(u)
        parts.append(Point(4.0, y0 + 2.3).buffer(0.75, 24))
        parts.append(line([(9.0, y0 + 2.3), (12.8, y0 + 2.3)], w=1.0))
    # rabbit ears, as on the TV symbol
    parts.append(line([(8, 5.8), (4.8, 1.2)], w=1.25))
    parts.append(line([(8, 5.8), (11.2, 1.2)], w=1.25))
    return unary_union(parts)


def xtream():
    """Provider streaming: a cloud with a play triangle."""
    c = unary_union([
        Point(4.4, 10.0).buffer(3.4, 48), Point(8.4, 7.4).buffer(4.4, 48),
        Point(12.0, 10.4).buffer(3.0, 48), box(4.4, 9.0, 12.0, 13.4)])
    c = c.intersection(box(0, 0, 16, 13.4)).buffer(0)
    outline = c.difference(c.buffer(-W))
    tri = Polygon([(6.6, 7.0), (6.6, 12.0), (10.8, 9.5)])
    return unary_union([outline, tri])


def satip():
    """SAT>IP: the dish, standing on the network."""
    d = dish(0.74, 2.2, -1.0, stand=False)
    parts = [d]
    parts.append(line([(7.1, 5.6), (7.1, 10.0)]))
    parts.append(line([(2.6, 10.0), (13.4, 10.0)]))
    parts.append(line([(2.6, 10.0 - 0.65), (2.6, 11.4)]))
    parts.append(line([(13.4, 10.0 - 0.65), (13.4, 11.4)]))
    parts.append(rbox(0.4, 11.4, 4.8, 15.4, 0.7))
    parts.append(rbox(11.2, 11.4, 15.6, 15.4, 0.7))
    return unary_union(parts)


ICONS = {
    "terrestrial": (terrestrial, "terrestrial reception (DVB-T/T2, ISDB-T, ATSC, DTMB): a 1960s roof antenna"),
    "satellite": (satellite, "satellite reception (DVB-S/S2, ISDB-S): a dish with its LNB"),
    "cable": (cable, "cable reception (DVB-C, ATSC cable / QAM): a coax plug on its cable"),
    "iptv": (iptv, "internet TV / IPTV: a network"),
    "tvheadend": (tvheadend, "a Tvheadend server: two rack units with an antenna"),
    "xtream": (xtream, "an Xtream Codes provider: a cloud with a play button"),
    "satip": (satip, "SAT>IP: a dish standing on the network"),
}

if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "lindvb", "icons", "hicolor",
        "scalable", "actions")
    os.makedirs(out, exist_ok=True)
    for name, (fn, desc) in ICONS.items():
        g = fn()
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">\n'
               f'  <!-- {desc} -->\n'
               f'  <path fill="#222222" fill-rule="evenodd" d="{path_d(g)}"/>\n</svg>\n')
        open(os.path.join(out, f"lindvb-source-{name}-symbolic.svg"), "w").write(svg)
        print("wrote", f"lindvb-source-{name}-symbolic.svg")
