# SPDX-License-Identifier: GPL-2.0-or-later
"""Teletext pages for the tests: packets (ETS 300 706) in EBU PES payloads
(EN 300 472), and a TS with them."""

from lindvb.ttxdecode import _HAM84, REVERSE

NATIONAL_BITS = {"en": 0, "fr": 1, "sv": 2, "cs": 3, "de": 4, "es": 5, "it": 6}
# spacing attributes (Level 1)
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = range(1, 8)
MOSAIC_RED, MOSAIC_WHITE = 0x11, 0x17
DOUBLE_HEIGHT, NEW_BACKGROUND = 0x0D, 0x1D


def _odd(c):
    c &= 0x7F
    return c | (0x80 if bin(c).count("1") % 2 == 0 else 0)


def encode(text):
    """Character codes of *text* in the German G0 set (ints pass through)."""
    de = dict(zip("§ÄÖÜ°äöüß", (0x40, 0x5B, 0x5C, 0x5D, 0x60, 0x7B, 0x7C, 0x7D, 0x7E)))
    out = []
    for part in text if isinstance(text, list) else [text]:
        if isinstance(part, int):
            out.append(part)
        else:
            out += [de.get(ch, ord(ch)) for ch in part]
    return (out + [0x20] * 40)[:40]


def unit(mag, row, data40, unit_id=0x02):
    """One EBU teletext data unit (46 bytes)."""
    addr = [_HAM84[(mag & 7) | ((row & 1) << 3)], _HAM84[row >> 1]]
    return bytes([unit_id, 0x2C, 0xE7, 0xE4] + [REVERSE[b] for b in addr + list(data40)])


def header(page, subcode=0, header_text="LinDVB Text", erase=True, lang="de", serial=False):
    mag, units = page // 0x100 % 8, page & 0xFF
    s1, s2, s3, s4 = subcode & 0xF, (subcode >> 4) & 7, (subcode >> 8) & 0xF, (subcode >> 12) & 3
    control = [_HAM84[units & 0xF], _HAM84[units >> 4], _HAM84[s1],
               _HAM84[s2 | (8 if erase else 0)], _HAM84[s3], _HAM84[s4],
               _HAM84[0], _HAM84[(NATIONAL_BITS[lang] << 1) | int(serial)]]
    return unit(mag, 0, control + [_odd(c) for c in encode(header_text)[:32]])


def row(page, number, text):
    return unit(page // 0x100 % 8, number, [_odd(c) for c in encode(text)])


def links(page, targets):
    """Packet X/27/0 with the Fastext links (hex page numbers, None: no link)."""
    mag = page // 0x100 % 8
    nibbles = [0]
    for t in (list(targets) + [None] * 6)[:6]:
        t = 0x8FF if t is None else t
        rel = (t // 0x100 % 8) ^ mag
        nibbles += [t & 0xF, (t >> 4) & 0xF, 0xF, 7 | (rel & 1) << 3, 0xF, 3 | (rel >> 1) << 2]
    nibbles += [0] * 3
    return unit(mag, 27, [_HAM84[n] for n in nibbles])


def pes(units):
    return bytes([0x10]) + b"".join(units)


def page_units(page, rows, subcode=0, fastext=None, lang="de", header_text="LinDVB Text"):
    """The units of one page: header, *rows* {number: text}, Fastext links."""
    out = [header(page, subcode, header_text, lang=lang)]
    out += [row(page, n, t) for n, t in sorted(rows.items())]
    if fastext:
        out.append(links(page, fastext))
    return out


def make_ts(path, payloads, seconds_each=0.2):
    """A TS file with the PES *payloads* on teletext PID 0x42 of program 1."""
    import streamkit as sk
    _GLib, Gst = sk.gst("mpegtsmux")

    def feed(pl):
        src = pl.get_by_name("ttx")
        for i, data in enumerate(payloads):
            buf = Gst.Buffer.new_wrapped(data)
            buf.pts = int(i * seconds_each * Gst.SECOND)
            buf.duration = int(seconds_each * Gst.SECOND)
            src.emit("push-buffer", buf)
        src.emit("end-of-stream")
    sk._pipeline("appsrc name=ttx format=time caps=application/x-teletext ! queue ! mux.sink_66 "
                 f"mpegtsmux name=mux ! filesink location={path}", feed=feed)
    data = bytearray(path.read_bytes())
    sk._set_pmt(data, [(0x06, 0x42, bytes([0x56, 5]) + b"deu" + bytes([(1 << 3) | 1, 0x00]))])
    path.write_bytes(bytes(data))
    return path
