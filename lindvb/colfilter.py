# SPDX-License-Identifier: GPL-2.0-or-later
"""The column filters of the channel editor (no GTK).

Each column of the editor's channel list has a filter field above it; a row
stays when it matches every field that is not empty.

Text columns (name, group, category, type): the text is looked for anywhere
in the value, without regard to case. ``|`` separates alternatives
(``dvb-s|dvb-s2``), ``=`` in front asks for the whole value (``=dvb-s``),
``!`` in front keeps the rows that do *not* match (``!radio``). ``=`` alone
(or ``!=`` alone) finds the empty values (or the filled ones).

The number column: one number (``5``), a range (``100-199``), from or up to
a number (``>850``, ``>=850``, ``<10``, ``<=10``), several of them separated
by commas (``1-9, 850-999``), and ``!`` in front for the opposite. Anything
else is looked for in the number as text.
"""

import re

_RANGE = re.compile(r"^(\d+)\s*-\s*(\d+)$")
_CMP = re.compile(r"^(<=|>=|<|>)\s*(\d+)$")


def _negated(pattern):
    pattern = pattern.strip()
    if pattern.startswith("!"):
        return True, pattern[1:].strip()
    return False, pattern


def text_matches(pattern, value):
    """Whether *value* passes the text filter *pattern* ("" lets all pass)."""
    neg, pattern = _negated(pattern)
    if not pattern:
        return True
    value = (value or "").casefold()
    hit = False
    for alt in pattern.split("|"):
        alt = alt.strip().casefold()
        if alt.startswith("="):
            hit = value == alt[1:].strip()
        else:
            hit = alt in value
        if hit:
            break
    return hit != neg


def _number_part(part, n):
    m = _RANGE.match(part)
    if m:
        lo, hi = sorted((int(m[1]), int(m[2])))
        return n is not None and lo <= n <= hi
    m = _CMP.match(part)
    if m:
        if n is None:
            return False
        v = int(m[2])
        return {"<": n < v, "<=": n <= v, ">": n > v, ">=": n >= v}[m[1]]
    if part.isdigit():
        return n is not None and n == int(part)
    return part.casefold() in ("" if n is None else str(n))


def number_matches(pattern, n):
    """Whether channel number *n* (``None``: no number) passes *pattern*."""
    neg, pattern = _negated(pattern)
    if not pattern:
        return True
    parts = [p.strip() for p in pattern.split(",") if p.strip()]
    hit = any(_number_part(p, n) for p in parts)
    return hit != neg


def row_matches(filters, values, numeric=("#",)):
    """Whether a row passes all *filters* ({column: pattern}); *values* gives
    the row's value per column, the columns in *numeric* are numbers."""
    for col, pattern in filters.items():
        if not pattern or not pattern.strip():
            continue
        v = values.get(col)
        if col in numeric:
            if not number_matches(pattern, v if isinstance(v, int) else None):
                return False
        elif not text_matches(pattern, "" if v is None else str(v)):
            return False
    return True
