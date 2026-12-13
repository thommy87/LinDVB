# SPDX-License-Identifier: GPL-2.0-or-later
"""Subtitle cues of TTML documents (EBU-TT-D, "stpp" in the fragmented MP4
of DASH channels such as ONE HD) for the buffer (stage H, lindvb.cuebuffer).

qtdemux hands on each sample as one TTML document with the sample's time
as its PTS. The times in it are on the track's timeline (ISO/IEC 14496-30,
DASH-IF), though some packagers write them from the start of the sample:
:func:`sample_cues` takes whichever lies at the sample. A cue that goes on
past its sample comes again in the next one: :class:`Joiner` makes one cue
of the two."""
import re
import xml.etree.ElementTree as ET

TT = "{http://www.w3.org/ns/ttml}"
TTP = "{http://www.w3.org/ns/ttml#parameter}"
SLACK = 5.0                      # s a cue may lie outside its sample's time
JOIN = 0.05                      # s: a cue that comes again this close is the same

_CLOCK = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?$")
_OFFSET = re.compile(r"^(\d+(?:\.\d+)?)(h|m|s|ms|f|t)$")


def parse_time(text, frame_rate=30.0, tick_rate=1.0):
    """Seconds of a TTML time expression, or None."""
    text = (text or "").strip()
    m = _CLOCK.match(text)
    if m:
        h, mi, s, f = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s) + (float(f) / frame_rate if f else 0.0)
    m = _OFFSET.match(text)
    if m:
        v, unit = float(m.group(1)), m.group(2)
        return {"h": v * 3600, "m": v * 60, "s": v, "ms": v / 1000,
                "f": v / frame_rate, "t": v / tick_rate}[unit]
    return None


def _text(el):
    """The text of *el*: <br/> a new line, spaces as TTML shows them."""
    parts = []

    def walk(e):
        if e.text:
            parts.append(e.text)
        for child in e:
            if child.tag == TT + "br":
                parts.append("\n")
            else:
                walk(child)
            if child.tail:
                parts.append(child.tail)
    walk(el)
    lines = ["".join(" ".join(line.split())) for line in "".join(parts).split("\n")]
    return "\n".join(line for line in lines if line)


def parse_ttml(data):
    """[(begin s, end s, text)] of a TTML document, in its own times; []
    when it cannot be read."""
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, TypeError):
        return []
    try:
        frame_rate = float(root.get(TTP + "frameRate") or 30)
        mult = (root.get(TTP + "frameRateMultiplier") or "1 1").split()
        frame_rate *= float(mult[0]) / float(mult[1])
    except (ValueError, IndexError, ZeroDivisionError):
        frame_rate = 30.0
    try:
        tick_rate = float(root.get(TTP + "tickRate") or 0) or frame_rate
    except ValueError:
        tick_rate = frame_rate
    out = []

    def times(el, base, parent_end):
        b = parse_time(el.get("begin"), frame_rate, tick_rate)
        e = parse_time(el.get("end"), frame_rate, tick_rate)
        d = parse_time(el.get("dur"), frame_rate, tick_rate)
        begin = base + (b or 0.0)
        end = base + e if e is not None else (begin + d if d is not None else parent_end)
        if parent_end is not None and end is not None:
            end = min(end, parent_end)
        return begin, end

    def walk(el, base, parent_end):
        begin, end = times(el, base, parent_end)
        if el.tag == TT + "p":
            spans = [c for c in el.iter(TT + "span") if c.get("begin") or c.get("end")]
            if spans:
                # timed spans (EBU-TT-D allows them): a cue each
                for sp in spans:
                    sb, se = times(sp, begin, end)
                    text = _text(sp)
                    if text and se is not None and se > sb:
                        out.append((sb, se, text))
                return
            text = _text(el)
            if text and end is not None and end > begin:
                out.append((begin, end, text))
            return
        for child in el:
            walk(child, begin, end)

    body = root.find(TT + "body")
    if body is not None:
        walk(body, 0.0, None)
    out.sort()
    return out


def sample_cues(cues, start, duration):
    """*cues* of a sample from *start* s (its media time) for *duration* s,
    as (begin, end, text) from the sample's start; None when their times
    lie at neither the track's timeline nor the sample's start. Where
    both would do (a sample near the track's start), the reading that keeps
    them inside the sample wins."""
    if not cues:
        return []
    lo, hi = min(c[0] for c in cues), max(c[1] for c in cues)
    span = max(duration, 0.0)

    def outside(origin):
        # how far the cues reach out of the sample, read from *origin*
        return max(0.0, origin - lo) + max(0.0, hi - (origin + span))
    on_track, from_start = outside(start), outside(0.0)
    if min(on_track, from_start) > SLACK:
        return None
    if on_track <= from_start:
        return [(b - start, e - start, t) for b, e, t in cues]
    return list(cues)


class Joiner:
    """A cue that ends with its sample is held back until the next sample:
    when that one has the same text from where it ended, they are one cue.
    Times are on one timeline (the buffer reader's running time)."""

    def __init__(self, emit):
        self.emit = emit                  # emit(begin, end, text)
        self._open = []                   # [(begin, end, text)] ending with their sample
        self.joined = 0

    def sample(self, cues, sample_end):
        """The cues of a sample (sorted) that ends at *sample_end*."""
        held, self._open = self._open, []
        for b, e, t in cues:
            prev = next((h for h in held if h[2] == t and abs(h[1] - b) <= JOIN), None)
            if prev is not None:
                held.remove(prev)
                b = prev[0]
                self.joined += 1
            if sample_end is not None and e >= sample_end - JOIN:
                self._open.append((b, e, t))
            else:
                self.emit(b, e, t)
        for b, e, t in held:
            self.emit(b, e, t)

    def flush(self):
        held, self._open = self._open, []
        for b, e, t in held:
            self.emit(b, e, t)
