# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme magazine in the style of a Japanese newspaper's TV page.

The channels are columns under their number in a black square, the time
runs down both sides, and every programme is a block as high as it lasts
(the whole broadcast day, the page opens at the evening or now): the
start minute, the title in bold, its marks in small boxes (字 二 解 手 S
デ 再, 新 and 終 white on black) and a line of details.

The marks come from the guide: Japanese guides (ISDB, ARIB STD-B24) put
them into the title as enclosed ideographs (🈑) or, in XMLTV, in brackets
("[字]"); lindvb.descriptors takes them out of the title. Subtitles, sound,
audio description, repeat, new and final from any other guide (XMLTV,
DVB-I, the EIT) give the same marks."""

import bisect
import time

from gi.repository import Pango

from ..descriptors import features, styles
from ..i18n import _, strftime as ui_strftime
from .guidebook import INK, RED, Hit, Item, Page, _esc, _flow, _put_symbols, _Text, mark_block

FAMILY = ("Noto Sans CJK JP, Noto Sans JP, Source Han Sans JP, IPAGothic, TakaoGothic, "
          "VL Gothic, Roboto Condensed, Sans")
PAPER = (0.965, 0.957, 0.933)
AXIS = (0.890, 0.875, 0.827)
LONG_BG = (1.0, 0.992, 0.965)
SATURDAY = (0.114, 0.310, 0.627)
SUNDAY = (0.784, 0.125, 0.165)
PAGE_SIZES = (5, 7)
PX_PER_MIN = 2.7
LONG = 90 * 60                      # a long programme: bigger title, lighter paper
EVENING = 17                        # where a page of another day opens

def jp_marks(ev):
    """The marks of a programme in their order (lindvb.descriptors.styles,
    the Japanese style): [Mark]."""
    return styles.marks("jpn", ev, "JPN")


def _mark_blocks(tx, marks, size):
    return [mark_block(tx, m, size, k=0.82 if len(m.text) == 1 else 0.66, pad=4, square=True)
            for m in marks]


def layout_page(pctx, width, channels, day_start, per_page=5, now=None, selected=None,
                logo=None, image=None, title=""):
    """Lay out the page: *channels* is [(channel, events of the day)]."""
    from .guidebook import day_bounds
    now = time.time() if now is None else now
    s = max(0.75, min(1.3, width / 1600))
    tx = _Text(pctx, s, FAMILY)
    page = Page(width, paper=PAPER)
    it = page.items
    m = 12 * s
    ds, de = day_bounds(day_start + 3600)
    lt = time.localtime(ds + 12 * 3600)
    # head: 12月12日 (土) TV listings ... note
    date = tx.layout(_("{month}/{day}").format(month=lt.tm_mon, day=lt.tm_mday), 30,
                     Pango.Weight.HEAVY)
    dw, dh = tx.size(date)
    it.append(Item("text", m, m, data=date))
    dow = tx.layout(ui_strftime("%a", lt)[:2], 20, Pango.Weight.HEAVY)
    d = dh * 0.95
    colour = SATURDAY if lt.tm_wday == 5 else SUNDAY if lt.tm_wday == 6 else INK
    it.append(Item("circlemark", m + dw + 10 * s, m + (dh - d) / 2, d, d, data=dow, colour=colour))
    head = tx.layout(_("TV listings"), 19, Pango.Weight.BOLD)
    hw, hh = tx.size(head)
    it.append(Item("text", m + dw + d + 22 * s, m + (dh - hh) / 2, data=head))
    note = tx.layout(_("Programmes are subject to change"), 11.5)
    nw, nh = tx.size(note)
    it.append(Item("text", width - m - nw, m + (dh - nh) / 2, data=note))
    y = m + dh + 5 * s
    it.append(Item("rect", m, y, width - 2 * m, 3 * s, colour=INK))
    y += 9 * s
    # the grid: time axis, channel columns, time axis
    axis_w = 34 * s
    n = max(1, len(channels))
    gx, gw = m, width - 2 * m
    col_w = (gw - 2 * axis_w) / n
    head_h = 56 * s
    ppm = PX_PER_MIN * s
    body_y = y + head_h
    # a fixed height per minute, but a stretch where a programme would not
    # have room for its title line grows (and with it the whole row)
    probe = tx.layout("Xg", 13.5, Pango.Weight.HEAVY)
    min_h = tx.size(probe)[1] + 5 * s
    ty = time_axis(ds, de, [ev for _c, evs in channels for ev in evs], ppm / 60, min_h,
                   body_y)
    body_h = ty(de) - body_y

    for ax in (gx, gx + gw - axis_w):
        it.append(Item("rect", ax, y, axis_w, head_h + body_h, colour=AXIS))
    t = ds
    while t < de:
        hour = time.localtime(t).tm_hour
        lay = tx.layout(str(hour), 21, Pango.Weight.HEAVY)
        lw, _lh = tx.size(lay)
        for ax in (gx, gx + gw - axis_w):
            it.append(Item("text", ax + (axis_w - lw) / 2, ty(t) + 2 * s, data=lay))
        if t > ds:
            it.append(Item("hline", gx, ty(t), gw, 1, data=False, colour=(0, 0, 0, 0.6)))
        t += 3600
    for i, (c, evs) in enumerate(channels):
        cx = gx + axis_w + i * col_w
        for ev in evs:
            _block(page, tx, cx, col_w, ev, c, ds, de, ty, selected)
        if i:
            it.append(Item("rect", cx - 0.5, y, 1, head_h + body_h, colour=INK))
    for ax in (gx + axis_w - 0.75, gx + gw - axis_w - 0.75):
        it.append(Item("rect", ax, y, 1.5, head_h + body_h, colour=INK))
    # the column heads stay at the top while the day scrolls by
    first = len(it)
    for ax in (gx, gx + gw - axis_w):
        it.append(Item("rect", ax, y, axis_w, head_h, colour=AXIS))
    it.append(Item("rect", gx + axis_w, y, gw - 2 * axis_w, head_h, colour=(1, 1, 1)))
    for i, (c, _evs) in enumerate(channels):
        cx = gx + axis_w + i * col_w
        _column_head(page, tx, cx, y, col_w, head_h, c, logo)
        if i:
            it.append(Item("rect", cx - 0.5, y, 1, head_h, colour=INK))
    for ax in (gx + axis_w - 0.75, gx + gw - axis_w - 0.75):
        it.append(Item("rect", ax, y, 1.5, head_h, colour=INK))
    it.append(Item("rect", gx, y, gw, 2 * s, colour=INK))
    it.append(Item("rect", gx, body_y - 2 * s, gw, 2 * s, colour=INK))
    for ax in (gx, gx + gw - 2 * s):
        it.append(Item("rect", ax, y, 2 * s, head_h, colour=INK))
    for item in it[first:]:
        item.top = True
    page.pin_y = y
    page.top_covers.append((gx, y, gw, head_h))
    if ds <= now < de:
        it.append(Item("rect", gx + axis_w, ty(now) - 1, gw - 2 * axis_w, 2, colour=RED))
        page.anchor = max(0, ty(now) - 60 * ppm - head_h)
    else:
        page.anchor = max(0, ty(ds + (EVENING - time.localtime(ds).tm_hour) * 3600) - head_h)
    it.append(Item("frame", gx, y, gw, head_h + body_h, data=2 * s))
    y += head_h + body_h + 7 * s
    # what the marks mean
    legend = []
    for mk in styles.legend("jpn"):
        legend += [tuple(b) + (True,) for b in _mark_blocks(tx, [mk], 11)]
        lay = tx.layout(_(mk.legend), 11.5)
        tw, th = tx.size(lay)
        legend.append(("textmark", tw + 12 * s, th, lay))
    placed, y = _flow(legend, m, y, width - 2 * m, 3 * s, right=False)
    _put_symbols(page, placed)
    page.height = y + m
    return page


def time_axis(ds, de, events, px_per_s, min_h, y0):
    """The y of a time between *ds* and *de*: *px_per_s* apart, but every
    programme of *events* gets at least *min_h* (the rows it shares stretch)."""
    cuts = {ds, de}
    for ev in events:
        for t in (ev.start, ev.end):
            if ds < t < de:
                cuts.add(t)
    cuts = sorted(cuts)
    index = {t: i for i, t in enumerate(cuts)}
    extra = [0.0] * len(cuts)           # added to the stretch that starts at cut i
    for ev in sorted(events, key=lambda e: e.end):
        a, b = max(ev.start, ds), min(ev.end, de)
        if b <= a:
            continue
        i, j = index[a], index[b]
        have = sum((cuts[k + 1] - cuts[k]) * px_per_s + extra[k] for k in range(i, j))
        if have < min_h:
            extra[j - 1] += min_h - have
    ys = [y0]
    for k in range(len(cuts) - 1):
        ys.append(ys[-1] + (cuts[k + 1] - cuts[k]) * px_per_s + extra[k])

    def ty(t):
        t = min(max(t, ds), de)
        k = max(0, bisect.bisect_right(cuts, t) - 1)
        if k >= len(cuts) - 1:
            return ys[-1]
        return ys[k] + (ys[k + 1] - ys[k]) * (t - cuts[k]) / (cuts[k + 1] - cuts[k])
    return ty


def _column_head(page, tx, x, y, w, h, c, logo):
    s = tx.s
    it = page.items
    num = str(getattr(c, "vchannel", "") or getattr(c, "number", "") or "")
    size = logo(c) if logo else None
    parts = []
    if size:
        lw, lh = size
        ph = h * 0.62
        parts.append(Item("plate", 0, y + (h - ph) / 2, min(w * 0.45, ph * 0.82 * lw / max(1, lh)
                                                                + 10 * s), ph, data=("logo", c)))
    elif num:
        lay = tx.layout(num, 21, Pango.Weight.HEAVY)
        nw, nh = tx.size(lay)
        side = max(nh, nw + 8 * s)
        parts.append(Item("numplate", 0, y + (h - nh) / 2, side, nh, data=lay, colour=INK))
    used = sum(p.w + 6 * s for p in parts)
    name = tx.layout(c.name, 16, Pango.Weight.HEAVY, width=max(10, w - used - 10 * s), lines=1)
    nw, nh = tx.size(name)
    xx = x + (w - used - nw) / 2
    for p in parts:
        p.x = xx
        it.append(p)
        xx += p.w + 6 * s
    it.append(Item("text", xx, y + (h - nh) / 2, data=name))


def _block(page, tx, x, w, ev, c, ds, de, ty, selected):
    s = tx.s
    it = page.items
    a, b = max(ev.start, ds), min(ev.end, de)
    if b <= a:
        return
    top, bottom = ty(a), ty(b)
    h = bottom - top
    long = ev.duration >= LONG
    it.append(Item("rect", x, top, w, h, colour=LONG_BG if long else PAPER))
    if selected is not None and selected == (c.key, ev.start):
        it.append(Item("rect", x, top, w, h, colour=(0, 0, 0, 0.09)))
    it.append(Item("rect", x, bottom - 1, w, 1, colour=INK))
    minute = tx.layout(f"{time.localtime(ev.start).tm_min:02d}", 11.5, Pango.Weight.HEAVY)
    it.append(Item("text", x + 3 * s, top + 2 * s, data=minute))
    text_x = x + 24 * s
    text_w = w - 28 * s
    avail = h - 3 * s
    title_text = features.title_marks(ev.title)[0] or ev.title
    title = tx.layout(_esc(title_text), 16.5 if long else 13.5, Pango.Weight.HEAVY,
                      width=text_w, markup=True, height=max(1, avail))
    tw, th = tx.size(title)
    it.append(Item("text", text_x, top + 1 * s, data=title))
    yy = top + 1 * s + th
    marks = _mark_blocks(tx, jp_marks(ev), 11)
    if marks and yy - top + marks[0][2] <= avail:
        placed, my = _flow(marks, text_x, yy + 1 * s, text_w, 2 * s, right=False)
        _put_symbols(page, placed)
        yy = my
    detail = ev.subtitle or (ev.description or "")
    rest = top + avail - yy
    if detail and rest >= 12 * s:
        lay = tx.layout(detail, 11, width=text_w, height=rest)
        it.append(Item("text", text_x, yy, data=lay, colour=(0.2, 0.2, 0.2)))
    page.hits.append(Hit(x, top, w, h, c, ev))
