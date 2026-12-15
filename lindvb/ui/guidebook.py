# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine: one day of four or six channels laid out like a
printed TV listings magazine of the mid-1990s.

Pastel columns per channel with a header bar (logo, name), a red day tab,
bold start times and titles, small grey details, black plaques for the
genre and the programme's symbols under the time, and for four channels a
framed 20.15 box with picture and text for the evening's main programme.
Its colours are its own (printed paper), whatever the application's theme.

Only the page on screen is laid out (one day of a few channels from the
guide in memory), with the neighbouring pages prepared when the main loop
is idle. Everything is drawn with cairo and Pango into one drawing area, so
a page costs a few milliseconds however many channels the list holds.

``layout_page`` and ``draw_page`` need no window: the tests and the
screenshots draw a page into an image."""

import hashlib
import locale
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import cairo
import gi

gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Pango, PangoCairo  # noqa: E402

from .. import debuglog, fonts  # noqa: E402
from ..descriptors import features, styles  # noqa: E402
from ..epg import GENRES, DAY_START_HOUR, day_start, programme_details  # noqa: E402
from ..i18n import N_, _, strftime as ui_strftime  # noqa: E402

FAMILY = "Roboto Condensed, Archivo Narrow, DejaVu Sans Condensed, Liberation Sans Narrow, Sans"

# printed colours: paper, the red of the day tab and gutter, ink, and the
# pastel pairs (header bar, column) given to the channels of a page in turn
PAPER = (0.984, 0.980, 0.957)
RED = (0.843, 0.149, 0.180)
INK = (0.078, 0.078, 0.078)
GREY = (0.17, 0.17, 0.17)
PASTELS = [
    ((0.663, 0.824, 0.925), (0.847, 0.922, 0.965)),   # blue
    ((0.769, 0.867, 0.541), (0.890, 0.937, 0.769)),   # green
    ((0.965, 0.718, 0.408), (0.984, 0.863, 0.690)),   # orange
    ((0.937, 0.698, 0.816), (0.973, 0.859, 0.914)),   # pink
    ((0.788, 0.722, 0.890), (0.902, 0.867, 0.949)),   # lilac
    ((0.945, 0.882, 0.439), (0.973, 0.941, 0.714)),   # yellow
]

# A broadcast day runs from 5 in the morning to 5 the next morning.
PRIME_TIME = (20, 15)
# the main programme: one starting this close to 20.15, else the one on air then
PRIME_WINDOW = 30 * 60
MIN_PRIME_DURATION = 25 * 60
PAGE_SIZES = (4, 6)
DESCRIPTION_LINES = 12

# genre plaques: words of the guide's genres (EIT content nibble names,
# XMLTV categories in English and German) -> plaque
PLAQUES = [
    (N_("MOVIE"), r"\b(movie|film|spielfilm|kinofilm|fernsehfilm|tv-?film|western|thriller)"),
    (N_("SERIES"), r"(serie|series|sitcom|soap|telenovela)"),
    (N_("SPORT"), r"(sport|fußball|fussball|football|soccer|tennis|formel|ski|handball|biathlon)"),
    (N_("KIDS"), r"(children|kinder|youth|jugend|zeichentrick|animation|cartoon)"),
    (N_("DOCU"), r"(docu|doku|documentary|reportage|nature|natur)"),
    (N_("MUSIC"), r"(music|musik|konzert|concert|ballet|ballett|dance)"),
    (N_("SHOW"), r"(show|quiz|talk|unterhaltung|entertainment)"),
    (N_("NEWS"), r"(news|nachrichten|current affairs|aktuell)"),
]
_PLAQUE_RES = [(p, re.compile(rx, re.I)) for p, rx in PLAQUES]
# a plaque too wide for the time column is set smaller, down to this share
PLAQUE_MIN_SCALE = 0.8

ICON_DIR = Path(__file__).resolve().parent.parent / "icons" / "hicolor" / "scalable" / "actions"


# -- what the guide says, as the magazine shows it -----------------------------

def plaque(ev):
    """The genre plaque of a programme ("MOVIE", "SERIES" ...), or ""."""
    words = " ".join([ev.genre or ""] + list(getattr(ev, "categories", None) or []))
    if not words.strip():
        return ""
    for name, rx in _PLAQUE_RES:
        if rx.search(words):
            if name == "MOVIE" and getattr(ev, "episode", ""):
                return "SERIES"         # a TV series filed under "Movie/Drama"
            return name
    return ""


def star_rating(ev):
    """The critics' rating as (stars text, value text): ("★", "7,2/10"), or None."""
    m = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*/\s*(\d+)\s*", getattr(ev, "star_rating", "") or "")
    if not m:
        return None
    value, best = float(m.group(1).replace(",", ".")), int(m.group(2))
    if best <= 0 or value <= 0:
        return None
    num = f"{value:g}" if value != int(value) else str(int(value))
    return "★", f"{_decimal(num)}/{best}"


# a programme without any genre in the guide is taken for a film when the
# guide gives its production year and it lasts this long
FILM_MIN_DURATION = 75 * 60


def rating_kind(ev):
    """"movie" or "series" for a programme worth a rating from the internet,
    else "". The genre plaque decides; a programme without any genre (many
    internet guides give none) is a film when the guide gives its year and
    it lasts a film's length."""
    kind = {"MOVIE": "movie", "SERIES": "series"}.get(plaque(ev))
    if kind:
        return kind
    if not (ev.genre or getattr(ev, "categories", None)) and getattr(ev, "year", 0) and \
            ev.duration >= FILM_MIN_DURATION:
        return "movie"
    return ""


def with_online_rating(ev, ratings, tally=None):
    """The programme as the magazine shows it: a film or series without a
    rating in the guide gets the one from the internet (TMDB, TheTVDB,
    OMDb; lindvb.onlineratings) once it is known. The guide's event stays
    as it is, so the other views of the guide show what the guide says.
    *tally* (a dict) counts what happened, for the debug log."""
    def count(what):
        if tally is not None:
            tally[what] = tally.get(what, 0) + 1
    if ratings is None or features.off_air(ev):
        return ev
    if getattr(ev, "star_rating", ""):
        count("rated by the guide")
        return ev
    kind = rating_kind(ev)
    if not kind:
        count("no film or series" if (ev.genre or getattr(ev, "categories", None))
              else "without genre")
        return ev
    from ..onlineratings import query_for
    found = ratings.rating(query_for(ev, kind))
    count(f"{'films' if kind == 'movie' else 'series'} rated online" if found
          else f"{'films' if kind == 'movie' else 'series'} looked up or unknown")
    return replace(ev, star_rating=found) if found else ev


def _decimal(num):
    """7.2 -> 7,2 where the locale writes a decimal comma."""
    point = locale.localeconv().get("decimal_point") or "."
    return num.replace(".", point if point in (".", ",") else ".")


def marks(ev, style=styles.LINDVB):
    """The programme's symbols, as in the OSD and the guide's details:
    [(icon name, None) or (None, Mark)]: the mark of the symbol *style*
    (lindvb.descriptors.styles), else LinDVB's symbol, else the feature's
    name in a frame."""
    out = []
    for f in features.event_features(ev):
        m = styles.mark(style, f)
        if m is None and f in features.ICONS:
            out.append((features.ICONS[f], None))
        else:
            out.append((None, m or styles.Mark(f, _(features.LABELS.get(f, f)))))
    return out


# how the page draws each shape of a mark
_KINDS = {styles.FRAME: "boxmark", styles.ROUND: "roundmark", styles.DISC: "circlemark",
          styles.INVERTED: "invmark", styles.TEXT: "textmark"}


def mark_block(tx, mark, size, k=0.72, pad=5, square=False):
    """A mark (lindvb.descriptors.styles.Mark) as a block (kind, w, h,
    layout): its text in its shape, *size* high; *square*: at least as
    wide as high."""
    s = tx.s
    if mark.shape == styles.TEXT:
        lay = tx.layout(mark.text, size * k * 1.18, style=Pango.Style.ITALIC)
        w, lh = tx.size(lay)
        return ("textmark", w, lh, lay)
    lay = tx.layout(mark.text, size * k, Pango.Weight.HEAVY)
    h = size * 1.25 * s
    w = tx.size(lay)[0] + (0 if mark.shape == styles.DISC else pad) * s
    if square or mark.shape == styles.DISC:
        w = max(h, w)
    return (_KINDS.get(mark.shape, "boxmark"), w, h, lay)


def display_title(ev):
    """The title without the marks a guide put into it ("[字]", "(Wdh.)")."""
    return features.title_marks(ev.title)[0] or ev.title


def age_text(ev):
    return _("(from {age})").format(age=ev.min_age) if getattr(ev, "min_age", 0) else ""


def credit_text(ev, actors=3):
    """"with A, B, C and others – Director: D" from the guide's credits."""
    credits = getattr(ev, "credits", None) or []
    cast = [c[1] for c in credits if c[0] in ("actor", "guest")]
    hosts = [c[1] for c in credits if c[0] in ("presenter", "commentator")]
    directors = [c[1] for c in credits if c[0] == "director"]
    parts = []
    if cast:
        names = ", ".join(cast[:actors])
        parts.append(_("with {names} and others").format(names=names) if len(cast) > actors
                     else _("with {names}").format(names=names))
    if hosts:
        parts.append(_("Presented by {names}").format(names=", ".join(hosts[:2])))
    if directors:
        parts.append(_("Director: {names}").format(names=", ".join(directors[:2])))
    return " – ".join(parts)


def origin_text(ev):
    """"Thriller, USA 1995" (genre, country, year as the guide gives them)."""
    genre, country, year, used = programme_details(ev)
    if used:
        return ""                       # the subtitle is that line already
    cats = [c for c in (getattr(ev, "categories", None) or []) if c not in GENRES.values()]
    if genre and (genre in GENRES.values() or genre == (ev.genre or "").split("/")[0].strip()):
        genre = ""                      # the guide's genre class: the plaque says it
    if cats and not genre:
        genre = cats[-1] if len(cats) > 1 else cats[0]
    head = " ".join(x for x in (country, str(year) if year else "") if x)
    if not head:
        return ""                       # the genre alone: the plaque says it
    return ", ".join(x for x in (genre, head) if x)


def clock(t):
    """20.15, as printed."""
    lt = time.localtime(t)
    return f"{lt.tm_hour}.{lt.tm_min:02d}"


def code(ev):
    """The programme's number, grouped like a programming code: 4-510-289."""
    n = getattr(ev, "event_id", 0) or 0
    if not n:
        return ""
    s = str(n)
    groups = []
    while s:
        groups.insert(0, s[-3:])
        s = s[:-3]
    return "-".join(groups)


def day_bounds(t):
    """(start, end) of the broadcast day *t* falls in (5.00 to 5.00)."""
    start = day_start(t)
    nxt = time.localtime(start + 30 * 3600)
    end = time.mktime((nxt.tm_year, nxt.tm_mon, nxt.tm_mday, DAY_START_HOUR, 0, 0, 0, 0, -1))
    return start, int(end)


def day_events(events, start, end):
    return [e for e in events if start <= e.start < end]


def prime_event(events, day_start):
    """The evening's main programme (the 20.15 box), or None."""
    lt = time.localtime(day_start)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, PRIME_TIME[0], PRIME_TIME[1], 0, 0, 0, -1))
    events = [e for e in events if not features.off_air(e)]
    near = [e for e in events if abs(e.start - t) <= PRIME_WINDOW and e.duration >= MIN_PRIME_DURATION]
    if near:
        return min(near, key=lambda e: abs(e.start - t))
    return next((e for e in events if e.start <= t < e.end and e.duration >= MIN_PRIME_DURATION), None)


# -- layout ------------------------------------------------------------------

@dataclass
class Item:
    """Something drawn: kind and its place; *data* depends on the kind."""
    kind: str
    x: float
    y: float
    w: float = 0
    h: float = 0
    data: object = None
    colour: tuple = INK
    sticky: bool = False            # stays in place when the page scrolls sideways
    top: bool = False               # stays at the top when the page scrolls down past it


@dataclass
class Hit:
    x: float
    y: float
    w: float
    h: float
    channel: object
    event: object
    what: str = "select"            # select, record
    sticky: bool = False


@dataclass
class Page:
    width: float
    height: float = 0
    items: list = field(default_factory=list)
    hits: list = field(default_factory=list)
    images: list = field(default_factory=list)      # (url, from DVB-I) of its pictures
    paper: tuple = PAPER
    anchor: float = 0               # where to scroll to on a new page (the evening)
    anchor_x: float = 0             # the same sideways (a page wider than the screen)
    covers: list = field(default_factory=list)      # sticky (x, y, w, h) over the rest
    timeline: tuple = ()            # (time at x 0 of the scrolled part, px per second)
    width_seen: float = 0           # the width on screen of a page that scrolls sideways
    pin_y: float = None             # where the "top" items start (column heads)
    top_covers: list = field(default_factory=list)  # (x, y, w, h) of the top items
    hbar: tuple = ()                # (x, y, w, h, span): the page's own sideways scrollbar

    def hbar_thumb(self, scroll_x):
        """(x, w) of the scrollbar's thumb when the page is scrolled by *scroll_x*."""
        bx, _by, bw, _bh, span = self.hbar
        seen = span - (self.width - self.width_seen)
        return bx + bw * scroll_x / span, max(8.0, bw * seen / span)

    def hbar_scroll(self, x, grab):
        """The sideways scroll that puts the thumb's point *grab* under *x*."""
        bx, _by, bw, _bh, span = self.hbar
        return max(0.0, min(self.width - self.width_seen, (x - grab - bx) / bw * span))

    def on_hbar(self, x, y, scroll_x=0):
        if not self.hbar:
            return False
        bx, by, bw, bh, _span = self.hbar
        sx = x - scroll_x
        return bx <= sx < bx + bw and by - 4 <= y < by + bh + 4

    def top_shift(self, scroll_y):
        """How far the "top" items move down to stay on screen at *scroll_y*."""
        return 0 if self.pin_y is None else max(0.0, scroll_y - self.pin_y)

    def hit(self, x, y, scroll_x=0, scroll_y=0):
        """The click target at (*x*, *y*) of the page scrolled by *scroll_x*/*scroll_y*."""
        dy = self.top_shift(scroll_y)
        if any(cx <= x < cx + cw and cy + dy <= y < cy + dy + ch
               for cx, cy, cw, ch in self.top_covers):
            return None
        sx = x - scroll_x
        for h in reversed(self.hits):
            if h.sticky and h.x <= sx < h.x + h.w and h.y <= y < h.y + h.h:
                return h
        if any(cx <= sx < cx + cw and cy <= y < cy + ch for cx, cy, cw, ch in self.covers):
            return None
        for h in reversed(self.hits):
            if not h.sticky and h.x <= x < h.x + h.w and h.y <= y < h.y + h.h:
                return h
        return None

    def x_of(self, t):
        """The sideways scroll that brings time *t* to the left edge."""
        if not self.timeline:
            return 0
        t0, per_s = self.timeline
        return max(0.0, min(self.width, (t - t0) * per_s))


class _Text:
    """Pango layouts in the magazine's type."""

    def __init__(self, pctx, scale, family=FAMILY, symbols=styles.LINDVB):
        self.pctx = pctx
        self.s = scale
        self.family = family
        self.symbols = symbols          # the symbol style of the page's marks

    def layout(self, text, size, weight=Pango.Weight.NORMAL, width=None, style=Pango.Style.NORMAL,
               justify=False, align=Pango.Alignment.LEFT, markup=False, lines=0, height=0):
        lay = Pango.Layout.new(self.pctx)
        fd = Pango.FontDescription.from_string(self.family)
        fd.set_absolute_size(size * self.s * Pango.SCALE)
        fd.set_weight(weight)
        fd.set_style(style)
        lay.set_font_description(fd)
        if width is not None:
            lay.set_width(int(max(1, width) * Pango.SCALE))
            lay.set_wrap(Pango.WrapMode.WORD)
        lay.set_alignment(align)
        lay.set_justify(justify)
        if lines:
            lay.set_height(-lines)
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        elif height:
            lay.set_height(int(max(1, height) * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        if markup:
            lay.set_markup(text, -1)
        else:
            lay.set_text(text, -1)
        return lay

    @staticmethod
    def size(lay):
        _ink, log = lay.get_pixel_extents()
        return log.width, log.height


def _esc(text):
    return GLib.markup_escape_text(text or "")


def text_context():
    """A Pango context whose measures do not depend on the screen: the page
    is laid out once and drawn at any scale (hinted metrics would wrap
    lines differently at 1x and 2x)."""
    pctx = PangoCairo.FontMap.get_default().create_context()
    fo = cairo.FontOptions()
    fo.set_hint_metrics(cairo.HINT_METRICS_OFF)
    fo.set_hint_style(cairo.HINT_STYLE_NONE)
    PangoCairo.context_set_font_options(pctx, fo)
    PangoCairo.context_set_resolution(pctx, 96)
    if hasattr(pctx, "set_round_glyph_positions"):
        pctx.set_round_glyph_positions(False)
    return pctx


def layout_page(pctx, width, channels, day_start, per_page=4, now=None, selected=None,
                logo=None, image=None, title="", symbols=styles.LINDVB):
    """Lay out a page: *channels* is [(channel, events of the day)].

    *symbols* is the symbol style of the programmes' marks
    (lindvb.descriptors.styles: the viewer's).

    *logo(channel)* gives (width, height) of its logo or None, *image(url)*
    the (width, height) of a loaded programme picture or None (then the
    picture's place stays free for it, drawn as a raster when it comes).
    *selected* is the (channel key, start) of the programme to mark."""
    now = time.time() if now is None else now
    wide = per_page <= 4
    margin, tab_w, gap = 12, 50, 6
    n = max(1, len(channels))
    cols_w = width - 2 * margin - 2 * (tab_w + gap)
    cw = max(120.0, (cols_w - gap * (n - 1) - 4) / n)
    s = max(0.8, min(1.3, cw / (360 if wide else 235)))
    tx = _Text(pctx, s, symbols=symbols)
    page = Page(width)
    it = page.items
    y0 = margin
    # running head
    head_l = tx.layout(title, 11, Pango.Weight.BOLD)
    it.append(Item("text", margin, y0, data=head_l))
    tw, th = tx.size(head_l)
    it.append(Item("text", width - margin - tw, y0, data=tx.layout(title, 11, Pango.Weight.BOLD)))
    y0 += th + 5
    head_h = 50 * s
    day_l = tx.layout(ui_strftime("%a", time.localtime(day_start))[:2].upper(), 34, Pango.Weight.HEAVY)
    dw, dh = tx.size(day_l)
    tab_h = max(head_h, dh + 6)
    for x in (margin, width - margin - tab_w):
        it.append(Item("rect", x, y0, tab_w, tab_h, colour=RED))
        it.append(Item("text", x + (tab_w - dw) / 2, y0 + (tab_h - dh) / 2, data=day_l,
                       colour=(1, 1, 1)))
    x = margin + tab_w + gap
    bottom = y0 + head_h
    for i, (c, evs) in enumerate(channels):
        head_c, body_c = PASTELS[i % len(PASTELS)]
        if i == n // 2 and n > 1:
            # the fold between the left and the right page
            it.append(Item("rect", x - gap / 2 - 1.5, margin, 3, -1, colour=RED))
            x += 4
        col_bottom = _layout_channel(page, tx, x, y0, cw, head_h, c, evs, day_start, wide,
                                     head_c, body_c, now, selected, logo, image)
        bottom = max(bottom, col_bottom)
        x += cw + gap
    # the columns reach down to the longest one
    for item in it:
        if item.kind == "column":
            item.h = bottom - item.y
        if item.kind == "rect" and item.h == -1:
            item.h = bottom + 8 - item.y
    page.height = bottom + margin + 8
    return page


def _layout_channel(page, tx, x, y, w, head_h, c, evs, day_start, wide, head_c, body_c,
                    now, selected, logo, image):
    it = page.items
    s = tx.s
    it.append(Item("rect", x, y, w, head_h, colour=head_c))
    it.append(Item("column", x, y + head_h, w, 0, colour=body_c))
    # the strip of times and symbols: between the column and its header
    strip_c = tuple((a + b) / 2 for a, b in zip(head_c, body_c))

    def strip(sx, sy, list_w):
        it.append(Item("column", sx, sy, 3 * s + _time_w(list_w - 9 * s, s) + 2.5 * s, 0,
                       colour=strip_c))
    it.append(Item("rect", x, y + head_h - 2, w, 2, colour=(0, 0, 0, 0.08)))
    # header: the logo in a white plate (or the channel number), the name
    name = tx.layout(c.name, 30 if wide else 22, Pango.Weight.BOLD, lines=1)
    nw, nh = tx.size(name)
    plate_h = head_h * 0.64
    size = logo(c) if logo else None
    if size:
        lw, lh = size
        pw = min(w * 0.4, plate_h * 0.82 * lw / max(1, lh) + 10 * s)
        plate = Item("plate", 0, y + (head_h - plate_h) / 2, pw, plate_h, data=("logo", c))
    else:
        number = str(getattr(c, "vchannel", "") or getattr(c, "number", "") or "")
        num = tx.layout(number, 18 if wide else 14, Pango.Weight.HEAVY)
        pw = max(plate_h * 1.2, tx.size(num)[0] + 12 * s) if number else 0
        plate = Item("plate", 0, y + (head_h - plate_h) / 2, pw, plate_h, data=("text", num)) \
            if number else None
    avail = w - 16 * s - (plate.w + 8 * s if plate else 0)
    if nw > avail:
        name = tx.layout(c.name, 30 if wide else 22, Pango.Weight.BOLD, width=avail, lines=1)
        nw, nh = min(nw, avail), nh
    total = (plate.w + 8 * s if plate else 0) + nw
    hx = x + (w - total) / 2
    if plate:
        plate.x = hx
        it.append(plate)
        hx += plate.w + 8 * s
    it.append(Item("text", hx, y + (head_h - nh) / 2, data=name))
    top = y + head_h + 7 * s
    prime = prime_event(evs, day_start)
    if not wide:
        strip(x, y + head_h, w + s)
        yy = top
        for e in evs:
            yy = _layout_event(page, tx, x + 3 * s, yy, w - 8 * s, c, e, now, selected, prime=e is prime)
        return yy + 6 * s
    list_w = w * 0.54
    side_x = x + list_w
    side_w = w - list_w
    it.append(Item("rect", side_x - 1, top - 4 * s, 2, -2, colour=(1, 1, 1, 0.85)))
    if prime is not None:
        before = [e for e in evs if e.start < prime.start]
        after = [e for e in evs if e.start > prime.start]
    else:                               # no main programme: the day in two columns
        half = (len(evs) + 1) // 2
        before, after = evs[:half], evs[half:]
    strip(x, y + head_h, list_w)
    yy = top
    for e in before:
        yy = _layout_event(page, tx, x + 3 * s, yy, list_w - 9 * s, c, e, now, selected)
    left_bottom = yy
    sy = top
    if prime is not None:
        sy = _layout_prime(page, tx, side_x + 7 * s, sy, side_w - 13 * s, c, prime, now,
                           selected, image)
        if after:
            it.append(Item("rect", side_x + 7 * s, sy, side_w - 13 * s, 1.5, colour=(0, 0, 0, 0.55)))
            sy += 6 * s
    if after:
        strip(side_x + 1, sy - 4 * s if prime is not None else y + head_h, side_w)
    for e in after:
        sy = _layout_event(page, tx, side_x + 3 * s, sy, side_w - 9 * s, c, e, now, selected)
    bottom = max(left_bottom, sy) + 6 * s
    for item in it:
        if item.kind == "rect" and item.h == -2:
            item.h = bottom - item.y - 4 * s
    return bottom


def _plaque_block(tx, text, size, max_w=None):
    """The genre plaque as a block; a word too long for *max_w* (a long
    translation) is set a little smaller, at worst cut with an ellipsis."""
    s = tx.s
    pad = 7 * s
    psize = size * 0.78
    lay = tx.layout(text, psize, Pango.Weight.HEAVY)
    w, h = tx.size(lay)
    if max_w is not None and w + pad > max_w:
        h0 = h
        floor = psize * PLAQUE_MIN_SCALE
        while w + pad > max_w and psize > floor:
            psize = max(floor, psize - 0.25)
            lay = tx.layout(text, psize, Pango.Weight.HEAVY)
            w, h = tx.size(lay)
        if w + pad > max_w:
            lay.set_width(int(max(1, max_w - pad) * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
            w, h = tx.size(lay)
        h = h0                          # the plaque keeps its height in the row
    return ("plaque", w + pad, h + 1 * s, lay)


def _symbols(tx, ev, size, max_w=None):
    """Plaque, rating and symbols of a programme as small blocks: [(kind, w, h, data)];
    the plaque is kept within *max_w*."""
    s = tx.s
    out = []
    p = plaque(ev)
    if p:
        out.append(_plaque_block(tx, _(p), size, max_w))
    rating = star_rating(ev)
    if rating:
        lay = tx.layout(f"<span size='115%'>{rating[0]}</span>{_esc(rating[1])}", size * 0.74,
                        Pango.Weight.BOLD, markup=True)
        w, h = tx.size(lay)
        out.append(("textmark", w, h, lay))
    for icon, mark in marks(ev, getattr(tx, "symbols", styles.LINDVB)):
        if icon:
            out.append(("icon", size * 1.1 * s, size * 1.1 * s, icon))
        else:
            out.append(mark_block(tx, mark, size, k=0.66, pad=4))
    return out


def _flow(items, x, y, width, gap, right=True):
    """Place blocks in rows of *width*, right-aligned to *x* (or left-aligned
    from *x*); returns ([(x, y, block)], bottom). A block whose fifth item
    is true stays in one row with the next (a mark and its legend)."""
    units, unit = [], []
    for b in items:
        unit.append(b[:4])
        if not (len(b) > 4 and b[4]):
            units.append(unit)
            unit = []
    if unit:
        units.append(unit)
    rows, row, row_w = [], [], 0
    for unit in units:
        uw = sum(b[1] for b in unit) + gap * (len(unit) - 1)
        if row and row_w + gap + uw > width:
            rows.append(row)
            row, row_w = [], 0
        row += unit
        row_w += (gap if row_w else 0) + uw
    if row:
        rows.append(row)
    placed = []
    for row in rows:
        rw = sum(b[1] for b in row) + gap * (len(row) - 1)
        xx = x - rw if right else x
        rh = max(b[2] for b in row)
        for b in row:
            placed.append((xx, y + (rh - b[2]) / 2, b))
            xx += b[1] + gap
        y += rh + gap
    return placed, y


def _put_symbols(page, placed):
    for px, py, (kind, w, h, data) in placed:
        page.items.append(Item(kind, px, py, w, h, data=data))


def _detail_markup(ev, wide, long=False):
    parts = []
    if ev.subtitle:
        parts.append(_esc(ev.subtitle))
    if wide:
        origin = origin_text(ev)
        if origin and origin not in (ev.subtitle or ""):
            parts.append(_esc(origin))
        if getattr(ev, "episode", ""):
            parts.append(_esc(ev.episode))
        if long:
            cr = credit_text(ev)
            if cr:
                parts.append(_esc(cr))
    text = " · ".join(parts)
    extra = []
    if features.REPEAT in features.event_flags(ev):
        extra.append(_esc(_("(rpt.)")))
    age = age_text(ev)
    if age:
        extra.append(f"<b>{_esc(age)}</b>")
    if extra:
        text = (text + " " if text else "") + " ".join(extra)
    return text


def _time_w(w, s):
    """Width of the times and symbols in a list *w* wide."""
    return 48 * s if w > 170 * s else 40 * s


def _fitting_title(tx, text, size, weight, width):
    """The title in *size*, a little smaller where its longest word would
    stick out of the column (titles are not broken inside words)."""
    longest = max((text or " ").split(), key=len, default=" ")
    while size > 11:
        word = tx.layout(_esc(longest), size, weight, markup=True)
        if tx.size(word)[0] <= width:
            break
        size -= 1
    return tx.layout(_esc(text), size, weight, width=width, markup=True)


def _layout_event(page, tx, x, y, w, c, ev, now, selected, prime=False):
    """One programme in a list: time, symbols below it, title and details."""
    s = tx.s
    wide = w > 170 * s
    size = 15.5 if wide else 14
    time_w = _time_w(w, s)
    text_x = x + time_w + (8 if prime else 5) * s
    text_w = w - (text_x - x)
    on_now = ev.start <= now < ev.end
    is_sel = selected is not None and selected == (c.key, ev.start)
    t_lay = tx.layout(clock(ev.start), size, Pango.Weight.BOLD)
    tw_, th_ = tx.size(t_lay)
    num = code(ev)
    code_lay = tx.layout(num, 10.5) if num and wide else None
    code_w = tx.size(code_lay)[0] + 6 * s if code_lay else 0
    detail = _detail_markup(ev, wide)
    title = _fitting_title(tx, display_title(ev), size, Pango.Weight.BOLD, text_w)
    title_w, title_h = tx.size(title)
    d_lay = tx.layout(detail, 12.5 if wide else 11.5, width=text_w, markup=True) \
        if detail else None
    d_h = tx.size(d_lay)[1] if d_lay else 0
    # under the time: the genre, below it the rating, below that the symbols
    # (below a framed time the gap is the one under a plain time's digits:
    # the frame ends below the text's descent)
    sym, sym_bottom = [], y + th_ + (5 if prime else 2) * s
    blocks = _symbols(tx, ev, 11, max_w=time_w)
    for group in ([b for b in blocks if b[0] == "plaque"],
                  [b for b in blocks if b[0] == "textmark"],
                  [b for b in blocks if b[0] in ("icon", "boxmark")]):
        if group:
            placed, sym_bottom = _flow(group, x + time_w, sym_bottom, time_w, 2 * s)
            sym += placed
    text_bottom = y + title_h + (1 * s + d_h if d_lay else 0)
    cy = None
    if code_lay:
        # the number at the end of the last line, as printed, else below it
        last = d_lay or title
        top = y + title_h + 1 * s if d_lay else y
        line = last.get_line_readonly(last.get_line_count() - 1)
        _ink, ext = line.get_pixel_extents()
        line_top = top + tx.size(last)[1] - (ext.height or 1)
        if ext.width + code_w <= text_w:
            cy = line_top + 2 * s
        else:
            cy = text_bottom
            text_bottom += tx.size(code_lay)[1]
    bottom = max(text_bottom, sym_bottom if sym else y + th_)
    if is_sel:
        page.items.append(Item("rect", x - 2 * s, y - 2 * s, w + 4 * s, bottom - y + 4 * s,
                               colour=(0, 0, 0, 0.09)))
    if prime:
        # in a narrow column the main programme keeps its framed time
        page.items.append(Item("timebox", x + time_w - tw_ - 4 * s, y - 1 * s, tw_ + 6 * s,
                               th_ + 2 * s, data=t_lay))
    else:
        page.items.append(Item("text", x + time_w - tw_, y, data=t_lay,
                               colour=RED if on_now else INK))
    page.items.append(Item("text", text_x, y, data=title))
    if d_lay:
        page.items.append(Item("text", text_x, y + title_h + 1 * s, data=d_lay, colour=GREY))
    if code_lay:
        page.items.append(Item("text", x + w - code_w + 6 * s, cy, data=code_lay, colour=GREY))
        page.hits.append(Hit(x + w - code_w, cy - 2 * s, code_w, 14 * s, c, ev, "record"))
    _put_symbols(page, sym)
    page.hits.insert(0, Hit(x, y, w, bottom - y, c, ev))
    return bottom + 6 * s


def _layout_prime(page, tx, x, y, w, c, ev, now, selected, image):
    """The 20.15 box: framed time, big title, symbols, details, picture, text."""
    s = tx.s
    it = page.items
    start_y = y
    t_lay = tx.layout(clock(ev.start), 20, Pango.Weight.HEAVY)
    tw_, th_ = tx.size(t_lay)
    box_w = tw_ + 10 * s
    it.append(Item("timebox", x, y, box_w, th_ + 2 * s, data=t_lay))
    title = _fitting_title(tx, display_title(ev), 21, Pango.Weight.HEAVY, w - box_w - 7 * s)
    _tw, title_h = tx.size(title)
    it.append(Item("text", x + box_w + 7 * s, y - 1 * s, data=title))
    y += max(th_ + 2 * s, title_h) + 5 * s
    placed, sy = _flow(_symbols(tx, ev, 12.5), x, y, w, 4 * s, right=False)
    _put_symbols(page, placed)
    if placed:
        y = sy + 1 * s
    detail = _detail_markup(ev, True, long=True)
    num = code(ev)
    if detail or num:
        lay = tx.layout(detail, 12.5, width=w, markup=True)
        it.append(Item("text", x, y, data=lay))
        y += tx.size(lay)[1] + 4 * s
        if num:
            cl = tx.layout(num, 10.5)
            cw_, ch_ = tx.size(cl)
            it.append(Item("text", x + w - cw_, y - 2 * s, data=cl, colour=GREY))
            page.hits.append(Hit(x + w - cw_ - 3 * s, y - 4 * s, cw_ + 6 * s, ch_ + 4 * s, c, ev,
                                 "record"))
            y += ch_ + 2 * s
    if getattr(ev, "image", ""):
        size = image(ev.image) if image else None
        ph = w * 9 / 16
        if size and size[0] > 0:
            ph = min(w * 1.1, w * size[1] / size[0])
        it.append(Item("picture", x, y, w, ph, data=ev.image))
        page.images.append((ev.image, bool(getattr(ev, "programme_id", ""))))
        y += ph + 5 * s
    if ev.description:
        mins = _("{n} min.").format(n=ev.duration // 60)
        text = f"{_esc(ev.description)} <b>{_esc(mins)}</b>"
        lay = tx.layout(text, 12.5, width=w, justify=True, markup=True, lines=DESCRIPTION_LINES)
        it.append(Item("text", x, y, data=lay))
        y += tx.size(lay)[1] + 4 * s
    if selected is not None and selected == (c.key, ev.start):
        # under the box's text, over its column
        at = max(i for i, item in enumerate(it) if item.kind == "column") + 1
        it.insert(at, Item("rect", x - 3 * s, start_y - 3 * s, w + 6 * s, y - start_y + 4 * s,
                           colour=(0, 0, 0, 0.08)))
    page.hits.insert(0, Hit(x, start_y, w, y - start_y, c, ev))
    return y + 6 * s


# -- drawing -----------------------------------------------------------------

_icon_cache = {}


def _icon_surface(name, px):
    """The symbolic icon *name* as an alpha mask *px* pixels high, or None."""
    key = (name, px)
    if key in _icon_cache:
        return _icon_cache[key]
    surf = None
    path = ICON_DIR / f"{name}.svg"
    try:
        pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), -1, px, True)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pb.get_width(), pb.get_height())
        cr = cairo.Context(surf)
        Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
        cr.paint()
    except (GLib.Error, ValueError, TypeError):
        surf = None
    _icon_cache[key] = surf
    return surf


def _rounded(cr, x, y, w, h, r):
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _rgba(cr, colour):
    if len(colour) == 4:
        cr.set_source_rgba(*colour)
    else:
        cr.set_source_rgb(*colour)


def _halftone(cr, x, y, w, h):
    """The picture's place while it loads: a raster of printed dots."""
    cr.save()
    cr.rectangle(x, y, w, h)
    cr.clip()
    cr.set_source_rgb(0.80, 0.80, 0.76)
    cr.paint()
    cr.set_source_rgba(0, 0, 0, 0.18)
    step = 3.2
    row = 0
    yy = y
    while yy < y + h + step:
        xx = x + (step / 2 if row % 2 else 0)
        while xx < x + w + step:
            cr.arc(xx, yy, 0.8, 0, 2 * math.pi)
            cr.fill()
            xx += step
        yy += step
        row += 1
    cr.restore()


def draw_page(cr, page, clip=None, logo_surface=None, image_surface=None, scale=1.0,
              scroll_x=0, scroll_y=0):
    """Draw *page* with cairo. *logo_surface(channel)* and *image_surface(url)*
    give cairo surfaces (or None). *clip* is (y0, y1), the part on screen.
    A page wider than the screen scrolls sideways by *scroll_x*; its sticky
    items (channel column, sidebar) stay in place, drawn over the rest; the
    same for its "top" items (column heads) when it scrolls down by *scroll_y*."""
    _rgba(cr, page.paper)
    cr.paint()
    y0, y1 = clip if clip else (-1e9, 1e9)
    _draw_items(cr, [i for i in page.items if not i.sticky and not i.top], y0, y1,
                logo_surface, image_surface, scale)
    sticky = [i for i in page.items if i.sticky]
    if sticky:
        cr.save()
        cr.translate(scroll_x, 0)
        _draw_items(cr, sticky, y0, y1, logo_surface, image_surface, scale)
        cr.restore()
    if page.hbar:
        bx, by, bw, bh, _span = page.hbar
        tx, tw = page.hbar_thumb(scroll_x)
        _rgba(cr, INK)
        cr.rectangle(scroll_x + tx, by + 2, tw, bh - 4)
        cr.fill()
    top = [i for i in page.items if i.top]
    if top:
        dy = page.top_shift(scroll_y)
        cr.save()
        cr.translate(0, dy)
        _draw_items(cr, top, y0 - dy, y1 - dy, logo_surface, image_surface, scale)
        cr.restore()


def _draw_items(cr, items, y0, y1, logo_surface, image_surface, scale):
    for item in items:
        if item.kind != "column" and (item.y > y1 or item.y + max(item.h, 40) < y0):
            continue
        x, y, w, h = item.x, item.y, item.w, item.h
        if item.kind in ("rect", "column"):
            _rgba(cr, item.colour)
            cr.rectangle(x, y, w, h)
            cr.fill()
        elif item.kind == "text":
            if w > 0 and h > 0:             # kept inside its box
                cr.save()
                cr.rectangle(x, y, w, h)
                cr.clip()
            _rgba(cr, item.colour)
            cr.move_to(x, y)
            PangoCairo.show_layout(cr, item.data)
            if w > 0 and h > 0:
                cr.restore()
        elif item.kind == "timebox":
            # the framed time of the main programme: centred, slightly rounded
            cr.set_source_rgb(1, 1, 1)
            _rounded(cr, x, y, w, h, 2.5)
            cr.fill_preserve()
            cr.set_source_rgb(*INK)
            cr.set_line_width(2.2)
            cr.stroke()
            lw, lh = _Text.size(item.data)
            cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "plate":
            cr.set_source_rgb(1, 1, 1)
            _rounded(cr, x, y, w, h, h * 0.24)
            cr.fill_preserve()
            cr.set_source_rgb(*INK)
            cr.set_line_width(2.2)
            cr.stroke()
            what, data = item.data
            if what == "text":
                lw, lh = _Text.size(data)
                cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
                PangoCairo.show_layout(cr, data)
            elif logo_surface:
                surf = logo_surface(data)
                if surf is not None:
                    sw, sh = surf.get_width(), surf.get_height()
                    k = min((w - 8) / sw, (h - 6) / sh)
                    cr.save()
                    cr.translate(x + (w - sw * k) / 2, y + (h - sh * k) / 2)
                    cr.scale(k, k)
                    cr.set_source_surface(surf, 0, 0)
                    cr.get_source().set_filter(cairo.FILTER_GOOD)
                    cr.paint()
                    cr.restore()
        elif item.kind == "plaque":
            cr.set_source_rgb(*INK)
            cr.rectangle(x, y, w, h)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.set_line_width(0.8)
            cr.rectangle(x + 1.2, y + 1.2, w - 2.4, h - 2.4)
            cr.stroke()
            cr.set_source_rgb(1, 1, 1)
            lw, lh = _Text.size(item.data)
            cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "boxmark":
            cr.set_source_rgb(*INK)
            cr.set_line_width(1.3)
            cr.rectangle(x + 0.65, y + 0.65, w - 1.3, h - 1.3)
            cr.stroke()
            lw, lh = _Text.size(item.data)
            cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "frame":
            _rgba(cr, item.colour)
            lw = item.data or 1
            cr.set_line_width(lw)
            cr.rectangle(x + lw / 2, y + lw / 2, w - lw, h - lw)
            cr.stroke()
        elif item.kind == "hline":
            _rgba(cr, item.colour)
            cr.set_line_width(item.h or 1)
            if item.data:
                cr.set_dash([3, 3])
            cr.move_to(x, y)
            cr.line_to(x + w, y)
            cr.stroke()
            cr.set_dash([])
        elif item.kind == "hatch":
            # shaded like a newspaper's movie cells: thin diagonal lines
            cr.save()
            cr.rectangle(x, y, w, h)
            cr.clip()
            _rgba(cr, item.colour)
            cr.set_line_width(1.1)
            k = -h
            while k < w:
                cr.move_to(x + k, y + h)
                cr.line_to(x + k + h, y)
                k += 5
            cr.stroke()
            cr.restore()
        elif item.kind in ("circlemark", "invmark", "roundmark"):
            # a letter in a black disc ("S"), white on black ("新") or in a
            # rounded frame ("CC")
            _rgba(cr, item.colour)
            if item.kind == "circlemark":
                cr.arc(x + w / 2, y + h / 2, min(w, h) / 2, 0, 2 * math.pi)
                cr.fill()
            elif item.kind == "invmark":
                cr.rectangle(x, y, w, h)
                cr.fill()
            else:
                cr.set_line_width(1.3)
                _rounded(cr, x + 0.65, y + 0.65, w - 1.3, h - 1.3, 2.5)
                cr.stroke()
            if item.kind != "roundmark":
                cr.set_source_rgb(1, 1, 1)
            lw, lh = _Text.size(item.data)
            cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "numplate":
            # a channel number white on black, slightly rounded
            _rgba(cr, item.colour)
            _rounded(cr, x, y, w, h, min(5, h / 4))
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            lw, lh = _Text.size(item.data)
            cr.move_to(x + (w - lw) / 2, y + (h - lh) / 2)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "textmark":
            cr.set_source_rgb(*INK)
            cr.move_to(x, y)
            PangoCairo.show_layout(cr, item.data)
        elif item.kind == "icon":
            px = max(8, int(round(h * scale)))
            surf = _icon_surface(item.data, px)
            if surf is not None:
                cr.save()
                k = h / surf.get_height()
                cr.translate(x + (w - surf.get_width() * k) / 2, y)
                cr.scale(k, k)
                cr.set_source_rgb(*INK)
                cr.mask_surface(surf, 0, 0)
                cr.restore()
        elif item.kind == "picture":
            surf = image_surface(item.data) if image_surface else None
            if surf is None:
                _halftone(cr, x, y, w, h)
            else:
                sw, sh = surf.get_width(), surf.get_height()
                k = max(w / sw, h / sh)
                cr.save()
                cr.rectangle(x, y, w, h)
                cr.clip()
                cr.translate(x + (w - sw * k) / 2, y + (h - sh * k) / 2)
                cr.scale(k, k)
                cr.set_source_surface(surf, 0, 0)
                cr.get_source().set_filter(cairo.FILTER_GOOD)
                cr.paint()
                cr.restore()
            cr.set_source_rgb(0.13, 0.13, 0.13)
            cr.set_line_width(1)
            cr.rectangle(x + 0.5, y + 0.5, w - 1, h - 1)
            cr.stroke()


def texture_surface(texture):
    """A Gdk.Texture as a cairo surface (through PNG: PyGObject's
    Texture.download() fills a copy of the buffer, not the buffer given)."""
    if texture is None:
        return None
    import io
    try:
        data = texture.save_to_png_bytes().get_data()
        return cairo.ImageSurface.create_from_png(io.BytesIO(bytes(data)))
    except (GLib.Error, cairo.Error, MemoryError, AttributeError):
        return None


def pixbuf_surface(pb):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pb.get_width(), pb.get_height())
    cr = cairo.Context(surf)
    Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
    cr.paint()
    return surf


# -- programme pictures --------------------------------------------------------

def image_path(url, folder):
    return os.path.join(str(folder), hashlib.sha1(url.encode(), usedforsecurity=False)
                        .hexdigest()[:20] + ".img")


class Pictures:
    """Programme pictures for the 20.15 boxes: downloaded once into the
    guide's image cache on a background thread, a few kept in memory."""

    LIMIT = 24

    def __init__(self, folder, fetch_url, on_ready):
        self.folder = folder
        self.fetch_url = fetch_url      # (url, from DVB-I, download) -> url / (url, bytes)
        self.on_ready = on_ready
        self.surfaces = {}              # url -> cairo surface or None (failed)
        self._busy = set()
        self._dvbi = {}

    def get(self, url, dvbi=None):
        """The picture's surface, or None while it loads (asked for now)."""
        if dvbi is not None:
            self._dvbi[url] = dvbi
        if url in self.surfaces:
            return self.surfaces[url]
        if url in self._busy:
            return None
        self._busy.add(url)
        threading.Thread(target=self._load, args=(url,), daemon=True,
                         name="lindvb-magazine-picture").start()
        return None

    def size(self, url):
        surf = self.surfaces.get(url)
        return (surf.get_width(), surf.get_height()) if surf is not None else None

    def _load(self, url):
        pb = None
        try:
            dvbi = self._dvbi.get(url, False)
            real = self.fetch_url(url, dvbi, False)
            path = image_path(real, self.folder)
            if not os.path.exists(path):
                _real, data = self.fetch_url(url, dvbi, True)
                os.makedirs(str(self.folder), exist_ok=True)
                with open(path + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + ".tmp", path)
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 640, 640, True)
        except Exception:               # a broken picture must not stop the page
            pb = None
        GLib.idle_add(self._deliver, url, pb)

    def _deliver(self, url, pb):
        self._busy.discard(url)
        self.surfaces[url] = pixbuf_surface(pb) if pb is not None else None
        while len(self.surfaces) > self.LIMIT:
            self.surfaces.pop(next(iter(self.surfaces)))
        self.on_ready(url)
        return False


def register_fonts():
    fonts.register()


# -- the page in the programme guide window -------------------------------------

PER_PAGE_KEY = "epg_magazine_channels"
STYLE_KEY = "epg_magazine_style"
US_WINDOW_KEY = "epg_magazine_us_window"
DAYS = 7
# the magazine's styles: a European magazine of the 1990s, a US newspaper's
# grid, a Japanese newspaper's TV page; with the settings key of their size
STYLES = (("europe", N_("Europe")), ("us", N_("US")), ("japan", N_("Japan")))
_SIZE_KEYS = {"europe": PER_PAGE_KEY, "us": "epg_magazine_rows_us",
              "japan": "epg_magazine_channels_jp"}
def default_style(settings, channels):
    """The magazine's layout for the viewer's symbol style
    (lindvb.descriptors.styles.Style.layout)."""
    return styles.layout(styles.app_style(settings, channels))


def page_sizes(style):
    from . import guidebook_jp, guidebook_us
    return {"us": guidebook_us.PAGE_SIZES, "japan": guidebook_jp.PAGE_SIZES}.get(style, PAGE_SIZES)


class MagazineView:
    """The "Programme Magazine" tab: the day, the favourites list, four or six
    channels a page and the page itself. *on_select(channel, event)* opens
    the details, *on_record(channel, event)* sets or takes back a timer."""

    def __init__(self, app, channels, focus_key, on_select, on_record):
        from gi.repository import Gtk
        register_fonts()
        self.app = app
        self.all_channels = channels
        self.focus_key = focus_key
        self.on_select = on_select
        self.on_record = on_record
        self.selected = None            # (channel key, start)
        self.start = None               # index of the page's first channel
        self.pctx = text_context()
        self._pages = {}                # cache key -> Page (this page and its neighbours)
        self._page = None
        self._width = 0
        self._logo_tries = 0
        self._logo_surfaces = {}
        self._prefetch_id = 0
        from .epg import IMAGE_DIR
        self.pictures = Pictures(IMAGE_DIR, _fetch_picture, self._picture_ready)
        now = time.time()
        self.day0 = day_bounds(now)[0]

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        top = Gtk.Box(spacing=6, margin_start=6, margin_end=6, margin_top=6)
        # the days as one row of buttons: SA 12. SO 13. ...
        days = Gtk.Box(css_classes=["linked"])
        self.day_buttons = []
        group = None
        for i in range(DAYS):
            t = self.day0 + i * 86400 + 6 * 3600
            b = Gtk.ToggleButton(label=ui_strftime("%a %d.", time.localtime(t)), group=group,
                                 active=i == 0)
            group = group or b
            b.connect("toggled", self._on_day, i)
            days.append(b)
            self.day_buttons.append(b)
        top.append(days)
        favs = app.favs
        from .common import dropdown
        self.fav_dd = dropdown([_("All channels")] + ["★ " + n for n in favs.names()])
        self.fav_dd.set_tooltip_text(_("Only the channels of a favourites list"))
        win = app.window
        i = win.current_fav_list() if win is not None and hasattr(win, "current_fav_list") \
            else None
        if i is not None and getattr(win, "_list_fav", None) is not None:
            self.fav_dd.set_selected(i + 1)
        self.fav_dd.connect("notify::selected", lambda *_a: self._on_list())
        top.append(self.fav_dd)
        style = app.settings.get(STYLE_KEY)
        if style not in dict(STYLES):
            style = default_style(app.settings, channels)
        self.style = style
        self.style_dd = dropdown([_(name) for _key, name in STYLES])
        self.style_dd.set_selected([k for k, _n in STYLES].index(style))
        self.style_dd.set_tooltip_text(_("Style of the magazine"))
        self.style_dd.connect("notify::selected", lambda *_a: self._on_style())
        top.append(self.style_dd)
        from . import guidebook_us
        self.window_dd = dropdown([_(name) for _h, name in guidebook_us.WINDOWS])
        w = app.settings.get(US_WINDOW_KEY)
        self.window_dd.set_selected(w if isinstance(w, int) and 0 <= w < len(guidebook_us.WINDOWS)
                                    else guidebook_us.DEFAULT_WINDOW)
        self.window_dd.set_tooltip_text(_("Part of the day"))
        self.window_dd.connect("notify::selected", lambda *_a: self._on_window())
        top.append(self.window_dd)
        self.size_dd = dropdown([])
        self._fill_sizes()
        self.size_dd.set_tooltip_text(_("Channels on a page"))
        self.size_dd.connect("notify::selected", lambda *_a: self._on_size())
        top.append(self.size_dd)
        top.append(Gtk.Box(hexpand=True))
        nav = Gtk.Box(css_classes=["linked"])
        self.prev_btn = Gtk.Button(icon_name="go-previous-symbolic",
                                   tooltip_text=_("Previous channels"))
        self.prev_btn.connect("clicked", lambda _b: self.turn(-1))
        self.next_btn = Gtk.Button(icon_name="go-next-symbolic", tooltip_text=_("Next channels"))
        self.next_btn.connect("clicked", lambda _b: self.turn(1))
        self.page_lbl = Gtk.Label(margin_start=8, margin_end=8)
        nav.append(self.prev_btn)
        nav.append(self.page_lbl)
        nav.append(self.next_btn)
        top.append(nav)
        box.append(top)

        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True, focusable=True)
        self.area.set_draw_func(self._draw)
        self.area.connect("resize", self._on_resize)
        click = Gtk.GestureClick()
        click.connect("pressed", self._on_click)
        self.area.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        self.area.add_controller(motion)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.area.add_controller(keys)
        self.sw = Gtk.ScrolledWindow(vexpand=True, hexpand=True,
                                     hscrollbar_policy=Gtk.PolicyType.EXTERNAL)
        self.sw.set_child(self.area)
        # a page that scrolls sideways draws its own scrollbar (right under the US grid)
        drag = Gtk.GestureDrag()
        drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-begin", self._on_hbar_begin)
        drag.connect("drag-update", self._on_hbar_update)
        self.sw.add_controller(drag)
        self._hbar_grab = None
        self.sw.get_vadjustment().connect("value-changed", lambda *_a: self.area.queue_draw())
        # the page's new height reaches the adjustment with the next allocation
        self._anchor = None
        self.sw.get_vadjustment().connect("changed", self._apply_anchor)
        # a page wider than the screen (the US grid's whole day) scrolls sideways
        self._anchor_x = None
        hadj = self.sw.get_hadjustment()
        hadj.connect("value-changed", lambda *_a: self.area.queue_draw())
        hadj.connect("changed", self._apply_anchor_x)
        hadj.connect("notify::page-size", lambda *_a: self._on_resize(None, 0, 0))
        box.append(self.sw)
        self.widget = box
        self._want_anchor = True
        self._logged_tally = {}         # page start -> what the debug log was told
        ratings = getattr(app, "ratings", None)
        if ratings is not None:
            ratings.listeners.append(self._ratings_arrived)

    def _apply_anchor(self, adj):
        """Scroll to where a new page opens (the evening, now) once the
        scrolled window knows the page's height."""
        if self._anchor is None:
            return
        if adj.get_upper() - adj.get_page_size() >= self._anchor or \
                adj.get_upper() >= self._page.height - 1:
            adj.set_value(self._anchor)
            self._anchor = None

    def _apply_anchor_x(self, adj):
        if self._anchor_x is None or self._page is None:
            return
        if adj.get_upper() - adj.get_page_size() >= self._anchor_x or \
                adj.get_upper() >= self._page.width - 1:
            value, self._anchor_x = self._anchor_x, None
            # The adjustment changes while the viewport allocates; a value set
            # right here would not move the child, so set it once that is done.
            from gi.repository import GLib

            def _set():
                adj.set_value(value)
                self.area.queue_draw()
                return False
            GLib.idle_add(_set)

    # -- style ------------------------------------------------------------------------
    def _fill_sizes(self):
        from gi.repository import Gtk
        sizes = page_sizes(self.style)
        self._filling = True
        self.size_dd.set_model(Gtk.StringList.new([_("{n} channels").format(n=n) for n in sizes]))
        per = self.app.settings.get(_SIZE_KEYS[self.style])
        self.size_dd.set_selected(sizes.index(per) if per in sizes else 0)
        self._filling = False
        self.window_dd.set_visible(self.style == "us")

    def _save(self):
        try:
            self.app.settings.save()
        except (OSError, AttributeError):
            pass

    def _on_style(self):
        i = self.style_dd.get_selected()
        if i >= len(STYLES) or STYLES[i][0] == self.style:
            return
        self.style = STYLES[i][0]
        self.app.settings[STYLE_KEY] = self.style
        self._save()
        self._fill_sizes()
        self.start = None
        self.refresh(scroll_top=True)

    def _on_window(self):
        """The US grid holds the whole day: go to the part chosen."""
        i = self.window_dd.get_selected()
        self.app.settings[US_WINDOW_KEY] = i
        self._save()
        if self._page is not None and self._page.timeline:
            from . import guidebook_us
            hour = guidebook_us.WINDOWS[i % len(guidebook_us.WINDOWS)][0]
            self._anchor_x = self._page.x_of(guidebook_us.at_hour(self.day_start(), hour))
            self._apply_anchor_x(self.sw.get_hadjustment())

    # -- the channels of the page ------------------------------------------------
    @property
    def per_page(self):
        sizes = page_sizes(self.style)
        i = self.size_dd.get_selected()
        return sizes[i] if i < len(sizes) else sizes[0]

    def channels(self):
        i = self.fav_dd.get_selected() - 1
        if self.app.favs.valid(i):
            keys = {c.key for c in self.all_channels}
            return [c for c in self.app.favs.channels(i) if c.key in keys]
        return self.all_channels

    def _first(self, chans):
        """Index of the first channel of the page with the focus channel."""
        per = self.per_page
        if self.start is None:
            i = next((i for i, c in enumerate(chans) if c.key == self.focus_key), 0)
            self.start = (i // per) * per
        self.start = max(0, min(self.start, max(0, len(chans) - 1)))
        return self.start

    def turn(self, step):
        chans = self.channels()
        per = self.per_page
        start = self._first(chans) + step * per
        if 0 <= start < len(chans):
            self.start = start
            self.refresh(scroll_top=True)

    def _on_day(self, button, _i):
        if button.get_active():
            self.refresh(scroll_top=True)

    def _on_list(self):
        self.start = None
        self.refresh(scroll_top=True)

    def _on_size(self):
        if getattr(self, "_filling", False):
            return
        per = self.per_page
        if self.start is not None:
            self.start = (self.start // per) * per
        self.app.settings[_SIZE_KEYS[self.style]] = per
        self._save()
        self.refresh()

    def day_start(self):
        i = next((i for i, b in enumerate(self.day_buttons) if b.get_active()), 0)
        return day_bounds(self.day0 + i * 86400 + 12 * 3600)[0]

    # -- layout ----------------------------------------------------------------------
    def refresh(self, scroll_top=False):
        """The guide or the choices changed: lay out the page again."""
        self._pages.clear()
        if scroll_top:
            self._want_anchor = True
        self._relayout()

    def _page_channels(self, start):
        chans = self.channels()
        ds = self.day_start()
        de = ds + 86400 + 3600
        out = []
        ratings = getattr(self.app, "ratings", None)
        if ratings is not None and not ratings.enabled:
            ratings = None
        tally = {}
        for c in chans[start:start + self.per_page]:
            evs = day_events(self.app.epg.for_key(c.epg_key, ds), ds, de)
            out.append((c, [with_online_rating(e, ratings, tally) for e in evs]))
        if ratings is not None and tally != self._logged_tally.get(start):
            self._logged_tally[start] = tally
            debuglog.write("Ratings", f"magazine page from channel {start + 1}: " + (
                ", ".join(f"{n} {what}" for what, n in sorted(tally.items())) or
                "no programmes"))
        return out

    def _ratings_arrived(self):
        """New ratings from the internet: lay out the page again."""
        self.refresh()

    def close(self):
        ratings = getattr(self.app, "ratings", None)
        if ratings is not None and self._ratings_arrived in ratings.listeners:
            ratings.listeners.remove(self._ratings_arrived)

    def _build(self, start):
        window = self.window_dd.get_selected()
        symbols = styles.app_style(self.app.settings, self.app.db.channels)
        key = (self.style, symbols, start, self.per_page, self.day_start(), self._width,
               self.selected)
        page = self._pages.get(key)
        if page is None:
            ds = self.day_start()
            title = ui_strftime("%A, %d. %B %Y", time.localtime(ds + 12 * 3600))
            title = title[:1].upper() + title[1:]           # "sabato" starts the line
            args = (self.pctx, self._width, self._page_channels(start), ds, self.per_page)
            kw = dict(selected=self.selected, logo=self._logo_size, image=self.pictures.size,
                      title=title)
            if self.style == "us":
                from . import guidebook_us
                page = guidebook_us.layout_page(*args, window=window, **kw)
            elif self.style == "japan":
                from . import guidebook_jp
                page = guidebook_jp.layout_page(*args, **kw)
            else:
                page = layout_page(*args, symbols=symbols, **kw)
            self._pages[key] = page
            while len(self._pages) > 3:
                self._pages.pop(next(iter(self._pages)))
        return page

    def _relayout(self):
        if self._width <= 0:
            return
        chans = self.channels()
        start = self._first(chans)
        self._page = self._build(start)
        n = len(chans)
        per = self.per_page
        self.page_lbl.set_text(_("{first}–{last} of {n}").format(
            first=min(n, start + 1), last=min(n, start + per), n=n) if n else "")
        self.prev_btn.set_sensitive(start > 0)
        self.next_btn.set_sensitive(start + per < n)
        self.area.set_content_height(int(math.ceil(self._page.height)))
        wide = self._page.width > self._width + 1
        # (a size request: the content width alone is only the natural width,
        # and the viewport gives its child the minimum)
        self.area.set_size_request(int(math.ceil(self._page.width)) if wide else -1, -1)
        size = (self.area.get_size_request()[0], self.area.get_content_height())
        if size != getattr(self, "_size", None):
            # a size set while the window lays itself out waits for the next
            # layout: ask for it
            self._size = size
            GLib.idle_add(lambda: self.area.queue_resize() and False)
        self.area.queue_draw()
        if self._want_anchor:
            self._want_anchor = False
            self._anchor = self._page.anchor
            self._anchor_x = self._page.anchor_x if wide else 0
            self._apply_anchor_x(self.sw.get_hadjustment())
            self._apply_anchor(self.sw.get_vadjustment())
        for url, dvbi in self._page.images:
            self.pictures.get(url, dvbi)
        if self._prefetch_id:
            GLib.source_remove(self._prefetch_id)
        self._prefetch_id = GLib.idle_add(self._prefetch)

    def _prefetch(self):
        """The pages before and after, while nothing else is to do."""
        self._prefetch_id = 0
        chans = self.channels()
        start = self._first(chans)
        for s in (start + self.per_page, start - self.per_page):
            if 0 <= s < len(chans):
                self._build(s)
        return False

    def _on_resize(self, _area, w, _h):
        # the width on screen (the area itself is wider for a page that scrolls)
        page_size = self.sw.get_hadjustment().get_page_size()
        w = int(page_size) if page_size > 0 else (w or self.area.get_width())
        if w > 0 and w != self._width:
            self._width = w
            self._pages.clear()
            self._relayout()

    # -- logos and pictures --------------------------------------------------------
    def _logo_path(self, c):
        win = self.app.window
        return win._list_logo(c) if win is not None and hasattr(win, "_list_logo") else ""

    def _logo_texture(self, c):
        path = self._logo_path(c)
        if not path:
            return None
        known, tex = self.app.window._logos.get(path)
        if not known and self._logo_tries < 20:
            self._logo_tries += 1
            GLib.timeout_add(400, self._logos_arrived)
        return tex

    def _logos_arrived(self):
        self._pages.clear()
        self._relayout()
        return False

    def _logo_size(self, c):
        tex = self._logo_texture(c)
        return (tex.get_width(), tex.get_height()) if tex is not None else None

    def _logo_surface(self, c):
        tex = self._logo_texture(c)
        if tex is None:
            return None
        surf = self._logo_surfaces.get(id(tex))
        if surf is None:
            surf = texture_surface(tex)
            self._logo_surfaces[id(tex)] = surf
        return surf

    def _picture_ready(self, _url):
        self._pages.clear()
        self._relayout()

    # -- drawing and clicks -----------------------------------------------------------
    def _draw(self, area, cr, w, h):
        if self._page is None:
            cr.set_source_rgb(*PAPER)
            cr.paint()
            return
        adj = self.sw.get_vadjustment()
        y0 = adj.get_value()
        scale = area.get_scale_factor() if hasattr(area, "get_scale_factor") else 1
        draw_page(cr, self._page, clip=(y0 - 50, y0 + adj.get_page_size() + 50),
                  logo_surface=self._logo_surface, image_surface=self.pictures.get,
                  scale=scale, scroll_x=self.sw.get_hadjustment().get_value(), scroll_y=y0)

    def _on_click(self, gesture, _n, x, y):
        self.area.grab_focus()
        hit = self._page.hit(x, y, self.sw.get_hadjustment().get_value(),
                                self.sw.get_vadjustment().get_value()) if self._page else None
        if hit is None:
            return
        self.selected = (hit.channel.key, hit.event.start)
        self._relayout()
        self.on_select(hit.channel, hit.event)
        if hit.what == "record":
            self.on_record(hit.channel, hit.event)

    def _on_hbar_begin(self, gesture, x, y):
        """A press on the page's scrollbar (in the scrolled window's coordinates)."""
        from gi.repository import Gtk
        hadj = self.sw.get_hadjustment()
        sx = hadj.get_value()
        page = self._page
        if page is None or not page.on_hbar(x + sx, y + self.sw.get_vadjustment().get_value(),
                                            sx):
            self._hbar_grab = None
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        tx, tw = page.hbar_thumb(sx)
        self._hbar_grab = (x, x - tx if tx <= x < tx + tw else tw / 2)
        hadj.set_value(page.hbar_scroll(x, self._hbar_grab[1]))

    def _on_hbar_update(self, _gesture, dx, _dy):
        if self._hbar_grab is None or self._page is None or not self._page.hbar:
            return
        x, grab = self._hbar_grab
        self.sw.get_hadjustment().set_value(self._page.hbar_scroll(x + dx, grab))

    def _on_motion(self, _ctl, x, y):
        hit = self._page.hit(x, y, self.sw.get_hadjustment().get_value(),
                                self.sw.get_vadjustment().get_value()) if self._page else None
        bar = self._page is not None and self._page.on_hbar(
            x, y, self.sw.get_hadjustment().get_value())
        self.area.set_cursor_from_name("pointer" if hit or bar else None)

    def _on_key(self, _ctl, keyval, _code, _state):
        if keyval == Gdk.KEY_Right:
            self.turn(1)
            return True
        if keyval == Gdk.KEY_Left:
            self.turn(-1)
            return True
        return False

    def clear_selection(self):
        if self.selected is not None:
            self.selected = None
            self._relayout()


def _fetch_picture(url, dvbi, download):
    """The address of a programme picture (a DVB-I guide's in the width it
    is asked for, IT-6; an XMLTV picture as it is), with *download* also
    its bytes."""
    from ..contentguide import image_url
    from ..dvbi import fetch
    real = image_url(url) if dvbi else url
    if not download:
        return real
    return real, fetch(real).data
