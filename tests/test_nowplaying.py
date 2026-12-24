"""Tests for RDS RadioText, song parsing, cover search hits and logo lookup (no GTK)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb.nowplaying import (RadioTextDecoder, ancillary_tail, find_logo,  # noqa: E402
                               pick_itunes_result, rds_to_str, song_from, split_song)


def _uecp_rt(text_bytes, mec=0x0A):
    """A UECP RadioText frame with byte stuffing, as sent by the station."""
    mel = len(text_bytes) + 1
    body = [0x00, 0x00, 0x00, mel + 4, mec, 0x00, 0x00, mel, 0x01] + list(text_bytes) + [0x12, 0x34]
    stuffed = []
    for b in body:
        if b in (0xFD, 0xFE, 0xFF):
            stuffed += [0xFD, b - 0xFD]
        else:
            stuffed.append(b)
    return [0xFE] + stuffed + [0xFF]


def _pes_payloads(frame, chunk=20):
    """Split the frame over several PES packets, reversed, with 0xFD at the end."""
    out = []
    for i in range(0, len(frame), chunk):
        part = frame[i:i + chunk]
        out.append(bytes([0x55] * 100) + bytes(reversed(part)) + bytes([len(part), 0xFD]))
    return out


def test_radiotext_over_several_packets():
    dec = RadioTextDecoder()
    got = [dec.feed_tail(p) for p in _pes_payloads(_uecp_rt(b"Queen - Bohemian Rhapsody   "))]
    assert got[-1] == "Queen - Bohemian Rhapsody"
    assert all(g is None for g in got[:-1])


def test_radiotext_charset_and_stuffing():
    # 0x91 = ä, 0x99 = ü in the RDS character set; 0xFE inside is stuffed
    text = bytes([0x4D, 0x91, 0x64, 0x63, 0x68, 0x65, 0x6E, 0x20, 0x99, 0x62, 0x65, 0x72])
    dec = RadioTextDecoder()
    got = [dec.feed_tail(p) for p in _pes_payloads(_uecp_rt(text), chunk=7)]
    assert got[-1] == "Mädchen über"
    assert rds_to_str(bytes([0xD7, 0x8D])) == "Öß"


def test_radiotext_ignores_other_messages_and_repeats():
    dec = RadioTextDecoder()
    for p in _pes_payloads(_uecp_rt(b"Programme Service", mec=0x02)):
        assert dec.feed_tail(p) is None
    frames = _pes_payloads(_uecp_rt(b"Artist - Song"))
    assert [dec.feed_tail(p) for p in frames][-1] == "Artist - Song"
    assert [dec.feed_tail(p) for p in frames][-1] is None      # same text again
    assert dec.feed_tail(bytes(200)) is None                    # no RDS at all


def test_ancillary_tail_reads_only_the_end():
    payload = bytes(range(50)) + bytes([9, 8, 7, 3, 0xFD])
    calls = []

    def extract(off, n):
        calls.append((off, n))
        return payload[off:off + n]
    assert ancillary_tail(len(payload), extract) == bytes([9, 8, 7, 3, 0xFD])
    assert sum(n for _o, n in calls) < 10
    assert ancillary_tail(10, lambda o, n: bytes(n)) is None


def test_split_song():
    assert split_song("Within Temptation - All I Need") == ("Within Temptation", "All I Need")
    assert split_song("Jetzt läuft: Adele – Hello") == ("Adele", "Hello")
    assert split_song("Hello von Adele") == ("Adele", "Hello")
    assert split_song("Die Morningshow") == ("", "Die Morningshow")
    assert split_song("") == ("", "")


def test_song_from_sources():
    s = song_from({"title": "Muse - Uprising"})                       # ICY
    assert (s["artist"], s["title"]) == ("Muse", "Uprising")
    s = song_from({"radiotext": "Muse - Uprising"})                   # DVB RDS
    assert (s["artist"], s["title"]) == ("Muse", "Uprising")
    s = song_from({"title": "All I Need", "artist": "Within Temptation",   # file tags
                   "album": "All I Need (maxi)", "year": 2007, "track": 1})
    assert s == {"artist": "Within Temptation", "title": "All I Need",
                 "album": "All I Need (maxi)", "year": "2007", "track": 1}


def test_pick_itunes_result():
    results = [
        {"artistName": "Some Cover Band", "trackName": "Uprising", "artworkUrl100": "x"},
        {"artistName": "Muse", "trackName": "Uprising", "collectionName": "The Resistance",
         "releaseDate": "2009-09-07T07:00:00Z", "trackNumber": 1,
         "artworkUrl100": "https://a/100x100bb.jpg"},
    ]
    got = pick_itunes_result(results, "MUSE", "Uprising")
    assert got == {"album": "The Resistance", "year": "2009", "track": 1,
                   "artwork": "https://a/600x600bb.jpg"}
    assert pick_itunes_result(results, "Adele", "Hello") is None


def test_find_logo(tmp_path):
    (tmp_path / "Bayern 3.PNG").write_bytes(b"x")
    (tmp_path / "Das Erste.svg").write_bytes(b"x")
    (tmp_path / "readme.txt").write_bytes(b"x")
    assert find_logo("bayern 3", [str(tmp_path)]).endswith("Bayern 3.PNG")
    assert find_logo("Das Erste HD", [str(tmp_path)]).endswith("Das Erste.svg")
    assert find_logo("readme", [str(tmp_path)]) is None
    assert find_logo("Bayern 3", ["/nonexistent"]) is None


def test_content_box_cuts_plain_border():
    from lindvb.nowplaying import content_box
    w, h, ch = 160, 90, 3
    data = bytearray([255, 255, 255] * w * h)          # white board
    for y in range(40, 50):                              # dark logo in the middle
        for x in range(60, 100):
            o = (y * w + x) * ch
            data[o:o + 3] = b"\x10\x20\x30"
    x, y, bw, bh = content_box(bytes(data), w, h, w * ch, ch)
    assert x <= 60 and y <= 40 and x + bw >= 100 and y + bh >= 50
    assert bw < 60 and bh < 20
    # transparent RGBA border
    data = bytearray([0, 0, 0, 0] * w * h)
    o = (45 * w + 80) * 4
    data[o:o + 4] = b"\xff\x00\x00\xff"
    x, y, bw, bh = content_box(bytes(data), w, h, w * 4, 4)
    assert x <= 80 < x + bw and y <= 45 < y + bh and bw < 20
    # nothing to cut
    assert content_box(bytes([9, 9, 9] * 4), 2, 2, 6, 3) == (0, 0, 2, 2)


def _uecp_rtplus(tag1, tag2, running=True, toggle=False):
    """A UECP ODA frame (0x46) of RT+ with two (content type, start,
    length - 1) tags."""
    (t1, s1, l1), (t2, s2, l2) = tag1, tag2
    b = (0x10 if toggle else 0) | (0x08 if running else 0) | (t1 >> 3)
    c = ((t1 & 0x07) << 13) | (s1 << 7) | (l1 << 1) | (t2 >> 5)
    d = ((t2 & 0x1F) << 11) | (s2 << 5) | l2
    body = [0x00, 0x00, 0x00, 10, 0x46, 0x08, 0x4B, 0xD7, 0x00, b,
            c >> 8, c & 0xFF, d >> 8, d & 0xFF, 0x12, 0x34]
    stuffed = []
    for v in body:
        stuffed += [0xFD, v - 0xFD] if v in (0xFD, 0xFE, 0xFF) else [v]
    return [0xFE] + stuffed + [0xFF]


def _feed_all(dec, frame):
    out = {}
    for p in _pes_payloads(frame):
        out.update(dec.feed(p) or {})
    return out


def test_rtplus_marks_artist_and_title():
    dec = RadioTextDecoder()
    text = b"Jetzt: Queen mit Bohemian Rhapsody"
    assert _feed_all(dec, _uecp_rt(text)) == {"radiotext": text.decode()}
    # artist (4) at 7, 5 characters; title (1) at 17, 17 characters
    frame = _uecp_rtplus((4, 7, 4), (1, 17, 16))
    got = _feed_all(dec, frame)
    assert got == {"artist": "Queen", "title": "Bohemian Rhapsody", "album": ""}
    assert _feed_all(dec, frame) == {}                        # repeats change nothing
    # the station says no song runs now (news): the song goes away
    got = _feed_all(dec, _uecp_rtplus((4, 7, 4), (1, 17, 16), running=False))
    assert got == {"artist": "", "title": "", "album": ""}


def test_rtplus_waits_for_the_tags_of_a_new_text():
    dec = RadioTextDecoder()
    _feed_all(dec, _uecp_rt(b"Queen - Bohemian Rhapsody"))
    _feed_all(dec, _uecp_rtplus((4, 0, 4), (1, 8, 16)))
    # a new text: the old tags would cut it wrong, so nothing until its own
    assert _feed_all(dec, _uecp_rt(b"ABBA - Waterloo")) == {"radiotext": "ABBA - Waterloo"}
    got = _feed_all(dec, _uecp_rtplus((4, 0, 3), (1, 7, 7)))
    assert got == {"artist": "ABBA", "title": "Waterloo", "album": ""}
    assert song_from({"radiotext": "ABBA - Waterloo", **got})["title"] == "Waterloo"


def test_rtplus_song_lasts_over_texts_without_tags():
    dec = RadioTextDecoder()
    _feed_all(dec, _uecp_rt(b"Queen - Bohemian Rhapsody"))
    song, none = _uecp_rtplus((4, 0, 4), (1, 8, 16)), _uecp_rtplus((0, 0, 0), (0, 0, 0))
    _feed_all(dec, song)
    # the hotline in between: the item still runs, its toggle bit stays
    assert _feed_all(dec, _uecp_rt(b"Call us")) == {"radiotext": "Call us"}
    assert _feed_all(dec, none) == {}
    # the toggle bit flips: another item, which has no title yet
    got = _feed_all(dec, _uecp_rtplus((0, 0, 0), (0, 0, 0), toggle=True))
    assert got == {"artist": "", "title": "", "album": ""}


def test_rtplus_song_goes_when_the_station_stops_sending_tags():
    dec = RadioTextDecoder()
    _feed_all(dec, _uecp_rt(b"Queen - Bohemian Rhapsody"))
    _feed_all(dec, _uecp_rtplus((4, 0, 4), (1, 8, 16)))
    assert "title" not in _feed_all(dec, _uecp_rt(b"Text one"))
    assert "title" not in _feed_all(dec, _uecp_rt(b"Text two"))
    assert _feed_all(dec, _uecp_rt(b"Text three"))["title"] == ""
