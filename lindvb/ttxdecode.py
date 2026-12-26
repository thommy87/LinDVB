# SPDX-License-Identifier: GPL-2.0-or-later
"""Teletext page decoder for the text of a page (ETS 300 706, EN 300 472).

The teletext window shows the pages as libzvbi draws them (GStreamer's
teletextdec, Level 2.5/3.5 with colours, mosaics and enhancements). This
decoder keeps the text of every page that went by: for copy, save and
search, the page numbers to click on, the Fastext links and the page list
for stepping. It also shows the pages as text where teletextdec is missing.
"""

import threading

ROWS, COLS = 25, 40

# Hamming 8/4 codewords of 0..15, in the order of the bits after reversing
# each byte (EN 300 472 sends teletext LSB first).
_HAM84 = (0x15, 0x02, 0x49, 0x5E, 0x64, 0x73, 0x38, 0x2F,
          0xD0, 0xC7, 0x8C, 0x9B, 0xA1, 0xB6, 0xFD, 0xEA)


def _unham_table():
    table = [-1] * 256
    for byte in range(256):
        for value, word in enumerate(_HAM84):
            if bin(byte ^ word).count("1") <= 1:   # one bit error is corrected
                table[byte] = value
                break
    return table


UNHAM = _unham_table()
REVERSE = [int(f"{b:08b}"[::-1], 2) for b in range(256)]
# 7-bit character with odd parity, -1 on a parity error
PARITY = [(b & 0x7F) if bin(b).count("1") % 2 else -1 for b in range(256)]

# G0 Latin national option subsets (ETS 300 706 table 36), for the positions
# 0x23 0x24 0x40 0x5B 0x5C 0x5D 0x5E 0x5F 0x60 0x7B 0x7C 0x7D 0x7E.
_NATIONAL_POS = (0x23, 0x24, 0x40, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x60, 0x7B, 0x7C, 0x7D, 0x7E)
_NATIONAL = {
    "en": "£$@←½→↑#―¼‖¾÷",
    "fr": "éïàëêùî#èâôûç",
    "sv": "#¤ÉÄÖÅÜ_éäöåü",
    "cs": "#ůčťžýířéáěúš",
    "de": "#$§ÄÖÜ^_°äöüß",
    "es": "ç$¡áéíóú¿üñèà",
    "it": "£$é°ç→↑#ùàòèì",
}
# Option bits C12 C13 C14 of the page header, in the order they are sent
NATIONAL_OPTIONS = ("en", "fr", "sv", "cs", "de", "es", "it", "en")


def _charset(lang):
    table = {c: chr(c) for c in range(0x20, 0x7F)}
    table[0x7F] = "■"
    for pos, ch in zip(_NATIONAL_POS, _NATIONAL.get(lang, _NATIONAL["en"])):
        table[pos] = ch
    return table


_CHARSETS = {lang: _charset(lang) for lang in _NATIONAL}


def page_label(magazine, tens, units):
    """Decimal page number 100..899, or None for hex pages (not for display)."""
    if tens > 9 or units > 9:
        return None
    return (magazine or 8) * 100 + tens * 10 + units


class TtxPage:
    """One received teletext page (one subpage)."""

    __slots__ = ("number", "subcode", "rows", "header", "national", "links", "flags")

    def __init__(self, number, subcode=0, national="en", flags=0):
        self.number = number
        self.subcode = subcode
        self.national = national
        self.flags = flags
        self.header = [0x20] * 32           # columns 8..39 of row 0
        self.rows = [None] * ROWS           # rows 1..24: 40 character codes
        self.links = [None] * 6             # Fastext: red green yellow blue, -, index

    def copy(self):
        """The page as it is now (the rows themselves are never changed in place)."""
        page = TtxPage(self.number, self.subcode, self.national, self.flags)
        page.header, page.rows, page.links = list(self.header), list(self.rows), list(self.links)
        return page

    def clear(self):
        self.rows = [None] * ROWS
        self.links = [None] * 6

    def row_text(self, row):
        """The text of a row: control codes and mosaics as spaces."""
        if row == 0:
            codes = [0x20] * 8 + self.header
        else:
            codes = self.rows[row]
            if codes is None:
                return ""
        chars = _CHARSETS.get(self.national, _CHARSETS["en"])
        out, graphics = [], False
        for c in codes:
            if c < 0x20:
                if c <= 0x07:
                    graphics = False
                elif 0x10 <= c <= 0x17:
                    graphics = True
                out.append(" ")
            elif graphics and not 0x40 <= c <= 0x5F:
                out.append(" ")              # block mosaic
            else:
                out.append(chars.get(c, " "))
        if row == 0:
            out[1:4] = f"{self.number:03d}"
        return "".join(out)

    def text_rows(self):
        rows = [self.row_text(r) for r in range(ROWS)]
        # the row under a double height row is not shown
        for r in range(1, ROWS - 1):
            codes = self.rows[r]
            if codes and 0x0D in codes:
                rows[r + 1] = ""
        return rows

    def text(self):
        rows = [r.rstrip() for r in self.text_rows()]
        while rows and not rows[-1]:
            rows.pop()
        return "\n".join(rows)

    def number_at(self, col, row):
        """The page number 100..899 written at (col, row), or None."""
        if not 0 <= row < ROWS:
            return None
        text = self.text_rows()[row]
        if not 0 <= col < len(text) or not text[col].isdigit():
            return None
        a = b = col
        while a > 0 and text[a - 1].isdigit():
            a -= 1
        while b + 1 < len(text) and text[b + 1].isdigit():
            b += 1
        digits = text[a:b + 1]
        if len(digits) == 3 and 100 <= int(digits) <= 899:
            return int(digits)
        return None


class TeletextDecoder:
    """Collects the pages of a teletext stream from its PES payloads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pages = {}                     # number -> {subcode: TtxPage}
        self.latest = {}                    # number -> subcode received last
        self._current = [None] * 8          # page being received per magazine
        self.rolling_header = ""            # header of the last page that started
        self.finished = {}                  # number -> copy of each page whose
                                            # transmission ended in feed()

    def feed(self, pes):
        """Read one PES payload (data identifier first). Returns the page
        numbers that changed."""
        changed = set()
        self.finished = {}
        if not pes or not 0x10 <= pes[0] <= 0x1F:
            return changed
        with self.lock:
            i = 1
            while i + 2 <= len(pes):
                unit_id, length = pes[i], pes[i + 1]
                unit = pes[i + 2:i + 2 + length]
                i += 2 + length
                if unit_id in (0x02, 0x03) and length == 0x2C and len(unit) == 0x2C:
                    page = self._packet(bytes(REVERSE[b] for b in unit[2:]))
                    if page is not None:
                        changed.add(page.number)
        return changed

    def _packet(self, data):
        """One teletext packet: 2 address bytes and 40 data bytes."""
        a, b = UNHAM[data[0]], UNHAM[data[1]]
        if a < 0 or b < 0:
            return None
        magazine, row = a & 7, (a >> 3) | (b << 1)
        body = data[2:]
        if row == 0:
            return self._header(magazine, body)
        page = self._current[magazine]
        if page is None:
            return None
        if 1 <= row <= 24:
            old = page.rows[row] or [0x20] * COLS
            page.rows[row] = [c if c >= 0 else o for c, o in zip((PARITY[x] for x in body), old)]
        elif row == 27:
            self._links(page, magazine, body)
        else:
            return None
        return page if page.number else None

    def _header(self, magazine, body):
        # a header ends the page its magazine sent so far (in serial mode the
        # page of any magazine): that page is complete now
        n = [UNHAM[x] for x in body[:8]]
        serial = min(n) >= 0 and n[7] & 1   # C11 serial mode: one page at a time
        for m in range(8) if serial else (magazine,):
            if self._current[m] is not None:
                self.finished[self._current[m].number] = self._current[m].copy()
        if min(n) < 0:
            self._current[magazine] = None
            return None
        units, tens, s1, s2, s3, s4, c7_10, c11_14 = n
        if serial:
            self._current = [None] * 8
        number = page_label(magazine, tens, units)
        if number is None:                  # time filling or hex page
            self._current[magazine] = None
            return None
        subcode = s1 | (s2 & 7) << 4 | s3 << 8 | (s4 & 3) << 12
        flags = (s2 >> 3) | (s4 >> 2) << 1 | c7_10 << 3 | c11_14 << 7    # C4..C14
        national = NATIONAL_OPTIONS[(c11_14 >> 1) & 7]
        subs = self.pages.setdefault(number, {})
        page = subs.get(subcode)
        if page is None:
            page = subs[subcode] = TtxPage(number, subcode, national, flags)
        page.national, page.flags = national, flags
        if flags & 1:                       # C4 erase page
            page.clear()
        page.header = [c if c >= 0 else 0x20 for c in (PARITY[x] for x in body[8:])]
        self._current[magazine] = page
        self.latest[number] = subcode
        self.rolling_header = page.row_text(0)[8:]
        return page

    @staticmethod
    def _links(page, magazine, body):
        n = [UNHAM[x] for x in body[:37]]
        if n[0] != 0:                       # only designation 0: the Fastext links
            return
        for k in range(6):
            units, tens, _s1, s2, _s3, s4 = n[1 + 6 * k:7 + 6 * k]
            if min(units, tens, s2, s4) < 0:
                page.links[k] = None
                continue
            mag = magazine ^ ((s2 >> 3) | (s4 >> 2) << 1)
            page.links[k] = page_label(mag, tens, units)

    # -- queries ----------------------------------------------------------------

    def page(self, number, subcode=None):
        with self.lock:
            subs = self.pages.get(number)
            if not subs:
                return None
            if subcode is None:
                subcode = self.latest.get(number)
            return subs.get(subcode) or next(iter(subs.values()))

    def numbers(self):
        with self.lock:
            return sorted(self.pages)

    def subpages(self, number):
        with self.lock:
            return sorted(self.pages.get(number, {}))

    def step(self, number, direction):
        """The next (direction 1) or previous (-1) page that went by, or
        simply the neighbour when no such page is known."""
        known = self.numbers()
        if direction > 0:
            later = [n for n in known if n > number]
            return later[0] if later else min(899, number + 1)
        earlier = [n for n in known if n < number]
        return earlier[-1] if earlier else max(100, number - 1)

    def find(self, query, after):
        """The first page after *after* (wrapping) whose text has *query*."""
        q = query.casefold()
        if not q:
            return None
        known = self.numbers()
        order = [n for n in known if n > after] + [n for n in known if n <= after]
        for n in order:
            with self.lock:
                subs = list(self.pages.get(n, {}).values())
            if any(q in p.text().casefold() for p in subs):
                return n
        return None
