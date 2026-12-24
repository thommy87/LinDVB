# SPDX-License-Identifier: GPL-2.0-or-later
"""XDS programme data in field 2 of CEA-608 (lindvb.xds)."""

import calendar

from lindvb import xds
from lindvb.analysis import caption_lines
from lindvb.captions import CaptionCount

NOW = calendar.timegm((2026, 12, 24, 20, 30, 0, 0, 0, 0))


def _odd(c):
    return c | (0x80 if bin(c).count("1") % 2 == 0 else 0)


def packet(cls, kind, data):
    """The byte pairs of one XDS packet, checksum included."""
    data = list(data.encode("latin-1") if isinstance(data, str) else data)
    if len(data) % 2:
        data.append(0)
    body = [cls, kind] + data + [0x0F]
    pairs = [body[i:i + 2] for i in range(0, len(body) - 1, 2)]
    pairs.append([0x0F, (-sum(body)) & 0x7F])
    return [(a, b) for a, b in pairs]


def cc_data(pairs, field=2):
    """cc_data triplets of *pairs* in field 1 or 2."""
    out = bytearray()
    for a, b in pairs:
        out += bytes([0xFC | 0x04 | (field - 1), _odd(a), _odd(b)])
    return bytes(out)


def _decoder(*packets):
    d = xds.XdsDecoder(clock=lambda: NOW)
    for p in packets:
        d.feed(cc_data(p))
    return d


def test_programme_and_channel():
    d = _decoder(
        packet(0x01, 0x03, "Jeopardy!"),
        packet(0x01, 0x02, [0x40 | 30, 0x40 | 0, 0x40 | 10, 0x40 | 0]),    # 30 min, 10 in
        packet(0x01, 0x04, [0x23, 0x48]),                                  # News, Game/Quiz
        packet(0x01, 0x05, [0x48, 0x40 | 0x04 | 0x08]),                    # TV-PG-L
        packet(0x01, 0x10, "America's favorite quiz show"),
        packet(0x03, 0x03, "Wheel of Fortune"),
        packet(0x05, 0x01, "ABC"),
        packet(0x05, 0x02, "WABC07"))
    i = d.snapshot()
    assert i.title == "Jeopardy!" and i.length == 1800 and i.elapsed == 600
    assert i.genres == ["News", "Game/Quiz"]
    assert i.rating == "TV-PG-L"
    assert i.description == ["America's favorite quiz show"]
    assert (i.next_title, i.network, i.call_letters, i.channel) == \
        ("Wheel of Fortune", "ABC", "WABC", 7)
    ev = xds.event(i, NOW)
    assert (ev.title, ev.start, ev.duration) == ("Jeopardy!", NOW - 600, 1800)
    assert ev.ratings == [["USA", 10, "TV-PG-L"]] and ev.genre == "News, Game/Quiz"
    assert d.take_changed() and not d.take_changed()


def test_bad_checksum_and_field_1_are_ignored():
    p = packet(0x01, 0x03, "Wrong")
    p[-1] = (0x0F, (p[-1][1] + 1) & 0x7F)
    d = _decoder(p)
    d.feed(cc_data(packet(0x01, 0x03, "Field one"), field=1))
    assert d.snapshot().title == "" and d.snapshot().packets == 0


def test_captions_interrupt_and_continue():
    """A caption command in field 2 pauses the packet; class + 1 resumes it."""
    p = packet(0x01, 0x03, "Late Show")
    pairs = p[:2] + [(0x15, 0x2C), (0x02, 0x03)] + p[2:]
    assert _decoder(pairs).snapshot().title == "Late Show"


def test_new_title_forgets_the_old_programme():
    d = _decoder(packet(0x01, 0x03, "One"), packet(0x01, 0x05, [0x48, 0x46]),
                 packet(0x01, 0x03, "Two"))
    assert (d.snapshot().title, d.snapshot().rating) == ("Two", "")


def test_ratings():
    assert xds.rating(0x40 | 0x03, 0x40) == "MPAA PG-13"
    assert xds.rating(0x40 | 0x08, 0x40 | 0x02 | 0x20) == "TV-Y7-FV"
    assert xds.rating(0x40 | 0x08 | 0x20, 0x40 | 0x05 | 0x10 | 0x20) == "TV-14-DSV"
    assert xds.rating(0x40 | 0x18 | 0x05, 0x40) == "14+"                # Canadian English
    assert xds.rating(0x40 | 0x18 | 0x03, 0x40 | 0x08) == "13 ans +"    # Canadian French


def test_time_of_day_and_programme_start():
    d = _decoder(packet(0x07, 0x01, [0x40 | 30, 0x40 | 20, 0x40 | 24, 0x40 | 12, 0x44, 0x40 | 36]),
                 packet(0x01, 0x01, [0x40 | 0, 0x40 | 20, 0x40 | 24, 0x40 | 12]),
                 packet(0x01, 0x03, "Evening News"))
    i = d.snapshot()
    assert i.clock == NOW
    assert i.start == NOW - 1800 and xds.event(i, NOW).start == NOW - 1800


def test_ended_programme_gives_no_event():
    i = _decoder(packet(0x01, 0x03, "Over"),
                 packet(0x01, 0x02, [0x40 | 30, 0x40, 0x40 | 29, 0x40])).snapshot()
    assert xds.event(i, NOW + 3600) is None


def test_channel_analysis_lists_xds():
    count = CaptionCount()
    count.feed(cc_data(packet(0x01, 0x03, "Jeopardy!") + packet(0x05, 0x01, "ABC")))
    lines = caption_lines({"seen": True, **count.summary()})
    assert any("Jeopardy!" in line for line in lines)
    assert any("ABC" in line for line in lines)
