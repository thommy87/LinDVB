# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine in the style of a US newspaper's TV grid.

Channels are rows (number plate, call letters), half hours the columns
under a black head, a programme a cell as wide as it runs: titles bold,
movies shaded and in italics with their stars, sports in capitals, and the
marks a US guide prints (CC, a stereo S, (R), New, TV-PG). Beside the grid
"Tonight's Pick" and the evening's movies.

What it shows comes from the guide: closed captions, sound, the rating
label and the live, premiere and repeat genres of the ATSC EIT
(lindvb.atsc), or XMLTV's <subtitles>, <audio>, <rating system="VCHIP">,
<previously-shown> and <new>. Nobody picks "Tonight's Pick" for us: it is
the evening programme of the page with the best rating, else a new
programme with a picture, else the longest one with a picture."""

import time

from gi.repository import Pango

from .. import progfeatures
from ..i18n import N_, _
from .guidebook import (
    FAMILY, INK, RED, Hit, Item, Page, _esc, _flow, _put_symbols, _Text, display_title,
    plaque, star_rating)

PAPER = (0.937, 0.925, 0.890)
ROW_ALT = (0.902, 0.886, 0.843)
CHANNEL_BG = (0.886, 0.871, 0.824)
PICK_BG = (0.969, 0.910, 0.784)
NOTE_BG = (1.0, 0.973, 0.902)
SMALL = (0.2, 0.2, 0.2)
SLOTS = 12                          # half hours on a page
PAGE_SIZES = (8, 12)
# the parts of the day: (hour the grid starts, name)
WINDOWS = ((6, N_("Morning")), (12, N_("Afternoon")), (18, N_("Prime Time")),
           (24, N_("Late Night")))
DEFAULT_WINDOW = 2
PICK_FROM, PICK_TO = 20, 23
MOVIES_LISTED = 8


def ampm(t, suffix=False):
    """6:30, 8 PM: the time as a US paper prints it."""
    lt = time.localtime(t)
    h = lt.tm_hour % 12 or 12
    text = f"{h}:{lt.tm_min:02d}" if (lt.tm_min or not suffix) else str(h)
    if suffix:
        text += " AM" if lt.tm_hour < 12 else " PM"
    return text


def at_hour(day_start, hour):
    """The time at *hour* (24 and more: the next night) of the day starting at *day_start*."""
    lt = time.localtime(day_start)
    return int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, 0, 0, 0, 0, -1)))


def stars(ev):
    """The rating as a US paper prints it, out of four: '★★★½', or ''."""
    m = star_rating(ev)
    raw = (getattr(ev, "star_rating", "") or "").replace(",", ".")
    if not m or "/" not in raw:
        return ""
    value, best = (float(x) for x in raw.split("/"))
    four = round(value / best * 8) / 2
    if four < 0.5:
        return ""
    return "★" * int(four) + ("½" if four % 1 else "")


def rating_value(ev):
    raw = (getattr(ev, "star_rating", "") or "").replace(",", ".")
    try:
        value, best = (float(x) for x in raw.split("/"))
        return value / best if best > 0 else 0
    except ValueError:
        return 0


def tonights_pick(channels, day_start):
    """(channel, event) of tonight's pick, or None: an evening programme
    (starting 8 to 11 PM) with the best rating, else a new one with a
    picture, else the longest one with a picture."""
    t0, t1 = at_hour(day_start, PICK_FROM), at_hour(day_start, PICK_TO)
    cands = [(c, e) for c, evs in channels for e in evs if t0 <= e.start <= t1]
    rated = [ce for ce in cands if rating_value(ce[1]) > 0]
    if rated:
        return max(rated, key=lambda ce: (rating_value(ce[1]), ce[1].duration))
    pictured = [ce for ce in cands if getattr(ce[1], "image", "")]
    new = [ce for ce in pictured if "new" in progfeatures.event_flags(ce[1])]
    pool = new or pictured
    return max(pool, key=lambda ce: ce[1].duration) if pool else None


def channel_number(c):
    return str(getattr(c, "vchannel", "") or getattr(c, "number", "") or "")


def us_marks(tx, ev, size):
    """The printed marks of a programme as blocks [(kind, w, h, data)]."""
    s = tx.s
    out = []
    feats = set(progfeatures.event_features(ev))
    flags = progfeatures.event_flags(ev)
    h = size * 1.25 * s

    def text_block(kind, text, pad, weight=Pango.Weight.HEAVY, style=Pango.Style.NORMAL, k=0.72):
        lay = tx.layout(text, size * k, weight, style=style)
        w, lh = tx.size(lay)
        return (kind, max(h, w + pad * s) if kind == "circlemark" else w + pad * s,
                h if kind != "textmark" else lh, lay)

    if "new" in flags:
        out.append(text_block("invmark", _("NEW"), 5))
    if progfeatures.SUBTITLES in feats:
        out.append(text_block("roundmark", "CC", 5))
    if feats & {progfeatures.STEREO}:
        out.append(text_block("circlemark", "S", 0))
    if feats & {progfeatures.SURROUND, progfeatures.SURROUND_71}:
        out.append(text_block("roundmark", "5.1", 5))
    if progfeatures.DESCRIPTION in feats:
        out.append(text_block("roundmark", "DVS", 5))
    if progfeatures.HD in feats:
        out.append(text_block("roundmark", "HD", 5))
    label = getattr(ev, "rating_label", "")
    if label:
        out.append(text_block("boxmark", label, 4))
    if progfeatures.BW in feats:
        out.append(text_block("textmark", "(B&W)", 0, Pango.Weight.NORMAL, Pango.Style.ITALIC, 0.85))
    if "live" in flags:
        out.append(text_block("textmark", _("(Live)"), 0, Pango.Weight.NORMAL,
                              Pango.Style.ITALIC, 0.85))
    if "repeat" in flags:
        out.append(text_block("textmark", "(R)", 0, Pango.Weight.NORMAL, Pango.Style.ITALIC, 0.85))
    return out


def _cell_markup(ev, cont):
    kind = plaque(ev)
    title = display_title(ev)
    if kind == "SPORT":
        title = title.upper()
    head = f"<b>{_esc(title)}</b>"
    if kind == "MOVIE":
        head = f"<b><i>{_esc(_('MOVIE'))}: {_esc(title)}</i></b>"
    if cont:
        head += f" <b>{_esc(_('(cont’d)'))}</b>"
    small = []
    if kind == "MOVIE":
        st = stars(ev)
        if st:
            small.append(st)
        if getattr(ev, "year", 0):
            small.append(f"({ev.year})")
        actors = [c[1] for c in (getattr(ev, "credits", None) or []) if c[0] == "actor"][:2]
        if actors:
            small.append(", ".join(actors) + ".")
    elif ev.subtitle:
        small.append(ev.subtitle)
    elif getattr(ev, "categories", None) and \
            ev.categories[0].casefold() not in ("sports", "sport", "news", "movie", "movies"):
        small.append(ev.categories[0])
    if getattr(ev, "episode", "") and kind != "MOVIE":
        small.append(ev.episode)
    if small:
        head += f" <span size='88%'>{_esc(' '.join(small))}</span>"
    return head


def layout_page(pctx, width, channels, day_start, per_page=8, now=None, selected=None,
                logo=None, image=None, title="", window=DEFAULT_WINDOW):
    """Lay out the grid: *channels* is [(channel, events of the day)],
    *window* the part of the day (an index of :data:`WINDOWS`)."""
    now = time.time() if now is None else now
    s = max(0.75, min(1.3, width / 1600))
    tx = _Text(pctx, s, FAMILY)
    page = Page(width, paper=PAPER)
    it = page.items
    m = 14 * s
    hour, wname = WINDOWS[window % len(WINDOWS)]
    w0 = at_hour(day_start, hour)
    w1 = w0 + SLOTS * 1800
    # masthead: SATURDAY PRIME TIME ... DECEMBER 12 · EVENING GRID
    day = time.strftime("%A", time.localtime(day_start + 12 * 3600)).upper()
    mast = tx.layout(f"{_esc(day)} <span foreground='#c8202a'>{_esc(_(wname).upper())}</span>",
                     44, Pango.Weight.HEAVY, markup=True)
    mw, mh = tx.size(mast)
    it.append(Item("text", m, m, data=mast))
    date = tx.layout(time.strftime("%B %d", time.localtime(day_start + 12 * 3600)).upper(),
                     17, Pango.Weight.HEAVY)
    dw, dh = tx.size(date)
    it.append(Item("text", width - m - dw, m + mh - dh - 4 * s, data=date))
    y = m + mh + 2 * s
    it.append(Item("rect", m, y, width - 2 * m, 4 * s, colour=INK))
    y += 6 * s
    note_l = tx.layout(_("All times local · Subject to change"), 11.5)
    note_r = tx.layout(_("Shaded: movies · Red frame: tonight's pick"), 11.5)
    it.append(Item("text", m, y, data=note_l))
    it.append(Item("text", width - m - tx.size(note_r)[0], y, data=note_r))
    y += tx.size(note_l)[1] + 3 * s
    it.append(Item("rect", m, y, width - 2 * m, 1, colour=INK))
    y += 8 * s
    side = width >= 1100
    side_w = 300 * s if side else 0
    gx, gw = m, width - 2 * m - (side_w + 12 * s if side else 0)
    chan_w = 78 * s
    col_w = (gw - chan_w) / SLOTS
    pick = tonights_pick(channels, day_start)
    top = y
    # the head: times on black
    head_h = 30 * s
    it.append(Item("rect", gx, y, gw, head_h, colour=INK))
    corner = tx.layout("AM" if hour % 24 < 12 else "PM", 11, Pango.Weight.HEAVY)
    it.append(Item("text", gx + 6 * s, y + 7 * s, data=corner, colour=(1, 1, 1)))
    for k in range(SLOTS):
        cx = gx + chan_w + k * col_w
        it.append(Item("rect", cx, y, 1, head_h, colour=(0.33, 0.33, 0.33)))
        lay = tx.layout(ampm(w0 + k * 1800), 15, Pango.Weight.HEAVY)
        it.append(Item("text", cx + 6 * s, y + (head_h - tx.size(lay)[1]) / 2, data=lay,
                       colour=(1, 1, 1)))
    y += head_h
    for i, (c, evs) in enumerate(channels):
        y = _row(page, tx, gx, y, gw, chan_w, col_w, w0, w1, i, c, evs, selected, pick, logo)
    # now: a red line through the grid
    if w0 <= now < w1:
        nx = gx + chan_w + (now - w0) / 1800 * col_w
        it.append(Item("rect", nx - 1, top + head_h, 2, y - top - head_h, colour=RED + (0.45,)))
        it.append(Item("rect", nx - 3 * s, top + head_h - 5 * s, 6 * s, 5 * s, colour=RED))
    it.append(Item("frame", gx, top, gw, y - top, data=2 * s))
    bottom = y
    if side:
        sy = _sidebar(page, tx, gx + gw + 12 * s, top, side_w, channels, day_start, pick,
                      selected, image)
        bottom = max(bottom, sy)
    page.height = bottom + m
    return page


def _row(page, tx, gx, y, gw, chan_w, col_w, w0, w1, i, c, evs, selected, pick, logo):
    s = tx.s
    it = page.items
    cells = []
    for ev in evs:
        if ev.end <= w0 or ev.start >= w1:
            continue
        a, b = max(ev.start, w0), min(ev.end, w1)
        cx = gx + chan_w + (a - w0) / 1800 * col_w
        cw = max(6 * s, (b - a) / 1800 * col_w)
        inner = cw - 12 * s
        lay = tx.layout(_cell_markup(ev, ev.start < w0), 14, width=max(10, inner), markup=True)
        lw, lh = tx.size(lay)
        marks = us_marks(tx, ev, 11)
        placed, mb = _flow(marks, 0, lh + 2 * s, max(10, inner), 2 * s, right=False) \
            if marks else ([], lh)
        cells.append((ev, cx, cw, lay, placed, mb + 8 * s))
    row_h = max([58 * s] + [c_[5] for c_ in cells])
    bg = ROW_ALT if i % 2 else PAPER
    it.append(Item("rect", gx, y, gw, row_h, colour=bg))
    it.append(Item("rect", gx, y, chan_w, row_h, colour=CHANNEL_BG if i % 2 == 0 else
                   tuple(v - 0.02 for v in CHANNEL_BG)))
    it.append(Item("rect", gx, y, gw, 1, colour=INK))
    it.append(Item("rect", gx + chan_w - 1, y, 1, row_h, colour=INK))
    # the channel: its number plate (or logo) and its call letters
    num = channel_number(c)
    size = logo(c) if logo else None
    name = tx.layout(c.name.upper(), 10.5, Pango.Weight.HEAVY, width=chan_w - 6 * s, lines=1,
                     align=Pango.Alignment.CENTER)
    nw, nh = tx.size(name)
    if size:
        lw_, lh_ = size
        ph = 30 * s
        pw = min(chan_w - 10 * s, ph * 0.82 * lw_ / max(1, lh_) + 10 * s)
        plate = Item("plate", gx + (chan_w - pw) / 2, 0, pw, ph, data=("logo", c))
    else:
        lay = tx.layout(num or c.name[:4].upper(), 20 if len(num) <= 4 else 14, Pango.Weight.HEAVY)
        pw_, ph_ = tx.size(lay)
        pw, ph = min(chan_w - 8 * s, max(40 * s, pw_ + 10 * s)), ph_ + 2 * s
        plate = Item("numplate", gx + (chan_w - pw) / 2, 0, pw, ph, data=lay, colour=INK)
    show_name = bool(num) or bool(size)
    total = plate.h + (nh + 2 * s if show_name else 0)
    plate.y = y + (row_h - total) / 2
    it.append(plate)
    if show_name:
        it.append(Item("text", gx + 3 * s, plate.y + plate.h + 2 * s, data=name))
    for ev, cx, cw, lay, placed, _h in cells:
        is_pick = pick is not None and pick[1] is ev
        is_sel = selected is not None and selected == (c.key, ev.start)
        if is_pick:
            it.append(Item("rect", cx, y, cw, row_h, colour=PICK_BG))
        if plaque(ev) == "MOVIE":
            it.append(Item("hatch", cx, y, cw, row_h, colour=(0, 0, 0, 0.07)))
        if is_sel:
            it.append(Item("rect", cx, y, cw, row_h, colour=(0, 0, 0, 0.09)))
        if is_pick:
            it.append(Item("frame", cx + 1, y + 1, cw - 1, row_h - 1, data=3 * s, colour=RED))
        it.append(Item("rect", cx, y, 1, row_h, colour=INK))
        it.append(Item("text", cx + 6 * s, y + 5 * s, data=lay))
        _put_symbols(page, [(cx + 6 * s + px, y + 5 * s + py, b) for px, py, b in placed])
        page.hits.append(Hit(cx, y, cw, row_h, c, ev))
    return y + row_h


def _duration(ev):
    mins = ev.duration // 60
    if mins >= 60 and mins % 30 == 0:
        hrs = mins / 60
        return _("{n} hrs").format(n=f"{hrs:g}") if hrs != 1 else _("1 hr")
    return _("{n} min.").format(n=mins)


def _sidebar(page, tx, x, y, w, channels, day_start, pick, selected, image):
    s = tx.s
    it = page.items
    if pick is not None:
        c, ev = pick
        start = y
        it.append(Item("rect", x, y, w, 0, colour=NOTE_BG))
        bg = it[-1]
        head = tx.layout("★ " + _("Tonight's Pick").upper(), 19, Pango.Weight.HEAVY)
        hh = tx.size(head)[1] + 8 * s
        it.append(Item("rect", x, y, w, hh, colour=RED))
        it.append(Item("text", x + 9 * s, y + 4 * s, data=head, colour=(1, 1, 1)))
        y += hh + 9 * s
        ix, iw = x + 11 * s, w - 22 * s
        when = tx.layout(ampm(ev.start, True), 13, Pango.Weight.HEAVY)
        ww, wh = tx.size(when)
        it.append(Item("numplate", ix, y, ww + 10 * s, wh + 2 * s, data=when, colour=INK))
        num = channel_number(c) or c.name
        nl = tx.layout(num, 13, Pango.Weight.HEAVY)
        nw, nh = tx.size(nl)
        it.append(Item("numplate", ix + ww + 16 * s, y, nw + 10 * s, nh + 2 * s, data=nl,
                       colour=INK))
        y += wh + 6 * s
        title = tx.layout(_esc(display_title(ev)), 22, Pango.Weight.HEAVY, width=iw, markup=True)
        it.append(Item("text", ix, y, data=title))
        y += tx.size(title)[1] + 3 * s
        meta = [x_ for x_ in (ev.categories[0] if getattr(ev, "categories", None) else ev.genre,
                              stars(ev), str(ev.year) if getattr(ev, "year", 0) else "",
                              _duration(ev)) if x_]
        ml = tx.layout(" · ".join(meta), 12, Pango.Weight.BOLD, width=iw)
        it.append(Item("text", ix, y, data=ml))
        y += tx.size(ml)[1] + 3 * s
        placed, my = _flow(us_marks(tx, ev, 11), ix, y, iw, 3 * s, right=False)
        if placed:
            _put_symbols(page, placed)
            y = my + 2 * s
        if getattr(ev, "image", ""):
            size = image(ev.image) if image else None
            ph = iw * 9 / 16
            if size and size[0] > 0:
                ph = min(iw * 1.1, iw * size[1] / size[0])
            it.append(Item("picture", ix, y, iw, ph, data=ev.image))
            page.images.append((ev.image, bool(getattr(ev, "programme_id", ""))))
            y += ph + 6 * s
        if ev.description:
            dl = tx.layout(ev.description, 13, width=iw, lines=9)
            it.append(Item("text", ix, y, data=dl))
            y += tx.size(dl)[1]
        y += 9 * s
        bg.h = y - start
        if selected is not None and selected == (c.key, ev.start):
            it.append(Item("rect", x, start, w, y - start, colour=(0, 0, 0, 0.07)))
        it.append(Item("frame", x, start, w, y - start, data=3 * s))
        page.hits.insert(0, Hit(x, start, w, y - start, c, ev))
        y += 12 * s
    # the evening's movies
    t0 = at_hour(day_start, 18)
    movies = sorted(((c, e) for c, evs in channels for e in evs
                     if plaque(e) == "MOVIE" and t0 <= e.start < t0 + 8 * 3600),
                    key=lambda ce: ce[1].start)[:MOVIES_LISTED]
    if movies:
        start = y
        it.append(Item("rect", x, y, w, 0, colour=(1, 1, 1)))
        bg = it[-1]
        head = tx.layout(_("Movies Tonight").upper(), 19, Pango.Weight.HEAVY)
        hh = tx.size(head)[1] + 8 * s
        it.append(Item("rect", x, y, w, hh, colour=INK))
        it.append(Item("text", x + 9 * s, y + 4 * s, data=head, colour=(1, 1, 1)))
        y += hh + 7 * s
        for c, e in movies:
            bits = [f"<b>{_esc(display_title(e))}</b>"]
            st = stars(e)
            if st:
                bits.append(st)
            if getattr(e, "year", 0):
                bits.append(f"({e.year})")
            bits.append(_esc(f"{channel_number(c) or c.name}, {ampm(e.start, True)}."))
            lay = tx.layout(" ".join(bits), 12.5, width=w - 22 * s, markup=True)
            lh = tx.size(lay)[1]
            it.append(Item("text", x + 11 * s, y, data=lay))
            page.hits.append(Hit(x, y, w, lh, c, e))
            y += lh + 2 * s
        y += 7 * s
        bg.h = y - start
        it.append(Item("frame", x, start, w, y - start, data=3 * s))
        y += 12 * s
    # what the marks mean
    it.append(Item("rect", x, y, w, 2 * s, colour=INK))
    y += 7 * s
    legend = []
    for kind, mark, text in (("roundmark", "CC", _("Closed captioned")),
                             ("circlemark", "S", _("Stereo")),
                             ("textmark", "(R)", _("Repeat")),
                             ("boxmark", "TV-PG", _("Parental rating")),
                             ("invmark", _("NEW"), _("New episode"))):
        lay = tx.layout(mark, 8, Pango.Weight.HEAVY, style=Pango.Style.ITALIC if kind == "textmark"
                        else Pango.Style.NORMAL)
        mw, mh = tx.size(lay)
        bh = 13.5 * s
        legend.append((kind, max(bh, mw + 5 * s) if kind != "textmark" else mw, bh, lay))
        tl = tx.layout(text, 11.5)
        tw, th = tx.size(tl)
        legend.append(("textmark", tw + 8 * s, th, tl))
    placed, y = _flow(legend, x, y, w, 3 * s, right=False)
    _put_symbols(page, placed)
    return y
