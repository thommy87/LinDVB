"""Recording container rules, PID selection and file naming (no GStreamer needed)."""

import time
from datetime import datetime

from lindvb.channels import Channel
from lindvb.recformat import (EXTRAS, PidFilter, allowed_formats, audio_extension, choose_audio,
                              choose_from_pmt, effective_format, expand_scheme, keep_pids,
                              needs_pmt, pmt_audio_tracks,
                              pmt_audio_tracks_plain)


def test_teletext_and_epg_force_ts():
    assert allowed_formats(["teletext"]) == ["TS"]
    assert allowed_formats(["epg_data"]) == ["TS"]
    assert effective_format("MKV", ["teletext"]) == "TS"
    assert effective_format("Audio", ["epg_data"], radio=True) == "TS"


def test_subtitles_allow_ts_and_mkv():
    assert allowed_formats(["subtitles"]) == ["TS", "MKV"]
    assert effective_format("MP4", ["subtitles"]) == "TS"
    assert effective_format("MKV", ["subtitles"]) == "MKV"


def test_plain_video_and_audio_allows_everything():
    assert allowed_formats([]) == ["TS", "MPG", "MP4", "MKV"]
    assert allowed_formats([], radio=True) == ["Audio", "TS"]


def _ch():
    return Channel("Das Erste HD", sid=28106, pmt_pid=5100, pcr_pid=5101, video_pid=5101,
                   audio_pids=[5102, 5103, 5106], teletext_pid=5104, subtitle_pids=[5105])


def test_keep_pids():
    ch = _ch()
    everything = keep_pids(ch, EXTRAS, "TS")
    assert {0, 0x12, 5100, 5101, 5102, 5103, 5104, 5105, 5106} <= everything
    bare = keep_pids(ch, [], "MKV", "first")
    assert 5102 in bare and 5103 not in bare and 5104 not in bare and 0x12 not in bare
    subs = keep_pids(ch, ["subtitles"], "MKV")
    assert 5104 in subs and 5105 in subs          # teletext carries the subtitle pages
    assert keep_pids(Channel("Unknown"), [], "TS") is None
    assert {5102, 5103, 5106} <= keep_pids(ch, [], "MKV", "all")
    first = keep_pids(ch, EXTRAS, "TS", "first")
    assert 5102 in first and 5103 not in first and 5106 not in first
    mp4 = keep_pids(ch, [], "MP4", "all")            # MP4 keeps one audio track
    assert 5102 in mp4 and 5103 not in mp4


def _pmt(streams):
    """A PMT section; streams are (stream_type, pid, descriptor bytes)."""
    body = bytes([0x6D, 0xCA, 0xC1, 0, 0, 0xE0 | (5101 >> 8), 5101 & 0xFF, 0xF0, 0x00])
    for st, pid, desc in streams:
        body += bytes([st, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0 | (len(desc) >> 8), len(desc) & 0xFF])
        body += desc
    length = len(body) + 4
    return bytes([0x02, 0xB0 | (length >> 8), length & 0xFF]) + body + b"\0\0\0\0"


def _lang(code, audio_type=0):
    return bytes([0x0A, 4]) + code.encode() + bytes([audio_type])


PMT = _pmt([(0x1B, 5101, b""),                                  # H.264 video
            (0x03, 5102, _lang("deu")),                         # MPEG audio, German
            (0x03, 5103, _lang("deu", 3)),                      # German audio description
            (0x06, 5106, bytes([0x6A, 1, 0]) + _lang("ger")),   # AC-3, German
            (0x04, 5107, _lang("eng")),                         # English
            (0x06, 5104, bytes([0x56, 5]) + b"deu\x09\x00")])   # teletext


# PMTs as broadcast in the countries LinDVB is used in, for the recording's
# track choice before and after stage D
_SUPPLEMENTARY_AD = bytes([0x7F, 2, 0x06, 0b1_00001_1_0])     # audio description, broadcast mix
_SAMPLE_PMTS = {
    "de": PMT,
    "uk_narration": _pmt([(0x1B, 0x100, b""), (0x03, 0x101, _lang("eng")),
                          (0x03, 0x102, _SUPPLEMENTARY_AD + _lang("eng"))]),
    "hard_of_hearing": _pmt([(0x1B, 0x100, b""), (0x03, 0x101, _lang("fra", 2)),
                             (0x03, 0x102, _lang("fra"))]),
    "codecs": _pmt([(0x24, 0x100, b""), (0x0F, 0x101, _lang("ita")), (0x11, 0x102, _lang("spa")),
                    (0x81, 0x103, _lang("eng")), (0x87, 0x104, _lang("eng")),
                    (0x06, 0x105, bytes([0x7A, 1, 0]) + _lang("deu")),
                    (0x06, 0x106, bytes([0x7B, 1, 0]) + _lang("deu")),
                    (0x06, 0x107, bytes([0x7C, 1, 0]) + _lang("pol"))]),
    "no_language": _pmt([(0x02, 0x100, b""), (0x03, 0x101, b""), (0x03, 0x102, b"")]),
    "original": _pmt([(0x1B, 0x100, b""), (0x03, 0x101, _lang("deu")), (0x03, 0x102, _lang("qaa"))]),
    "ac4": _pmt([(0x24, 0x100, b""), (0x06, 0x101, bytes([0x7A, 1, 0]) + _lang("spa")),
                 (0x06, 0x102, bytes([0x7F, 1, 0x15]) + _lang("spa"))]),
}


def test_recording_picks_the_same_tracks_with_the_catalog():
    """Stage D: the recording reads its tracks from the track catalog. On
    every sample it records what it recorded before, except the two
    corrections the catalog brings, which are spelled out here."""
    def changed(name, mode, language, single):
        # a UK narration told only by the supplementary audio descriptor is
        # an audio description: "preferred language only" leaves it out
        if (name, mode, language, single) == ("uk_narration", "language", "eng", False):
            return [0x101, 0x102], [0x101]
        # the AC-4 track is sound now (before it was not seen as sound): all
        # tracks and the Spanish ones keep it beside the E-AC-3 track
        if name == "ac4" and not single and (mode == "all" or (mode, language) == ("language", "spa")):
            return [0x101], [0x101, 0x102]
        return None
    for name, pmt in _SAMPLE_PMTS.items():
        for mode in ("all", "language", "first"):
            for language in ("", "deu", "eng", "fra", "spa", "ger"):
                for single in (False, True):
                    old = choose_audio(pmt_audio_tracks_plain(pmt), mode, language, single)
                    new = choose_audio(pmt_audio_tracks(pmt), mode, language, single)
                    key = (name, mode, language, single)
                    assert (old, new) == (changed(*key) or (old, old)), key


def test_recording_falls_back_when_the_catalog_fails(monkeypatch):
    from lindvb import trackcatalog

    def broken(_section):
        raise IndexError("broken descriptor")
    monkeypatch.setattr(trackcatalog, "from_pmt", broken)
    assert pmt_audio_tracks(PMT) == pmt_audio_tracks_plain(PMT)


def test_pmt_audio_tracks():
    # the track catalog gives the languages as ISO 639-2/T ("ger" -> "deu")
    assert pmt_audio_tracks(PMT) == [(5102, "deu", False), (5103, "deu", True),
                                     (5106, "deu", False), (5107, "eng", False)]
    assert pmt_audio_tracks_plain(PMT) == [(5102, "deu", False), (5103, "deu", True),
                                           (5106, "ger", False), (5107, "eng", False)]


def test_choose_audio():
    tracks = pmt_audio_tracks(PMT)
    assert choose_audio(tracks, "all") == [5102, 5103, 5106, 5107]
    assert choose_audio(tracks, "language", "deu") == [5102, 5106]    # no audio description
    assert choose_audio(tracks, "language", "eng") == [5107]
    assert choose_audio(tracks, "language", "eng", single=True) == [5107]
    assert choose_audio(tracks, "all", "eng", single=True) == [5107]
    assert choose_audio(tracks, "language", "fra") == [5102]          # no match: first track
    assert choose_audio(tracks, "language", "") == [5102]
    assert choose_audio(tracks, "first", "eng") == [5102]
    assert choose_audio([], "all") == []


def test_choose_from_pmt_replaces_audio_pids():
    ch = _ch()
    pids = keep_pids(ch, EXTRAS, "TS", "language")
    chosen = choose_from_pmt(PMT, pids, ch.audio_pids, "language", "eng")
    assert 5107 in chosen and 5102 not in chosen and 5103 not in chosen
    assert {5100, 5101, 5104, 5105} <= chosen
    assert choose_from_pmt(b"junk", pids, ch.audio_pids, "language", "eng") == pids
    # English is not captured (only the channel list's PIDs are): first captured track.
    only = choose_from_pmt(PMT, pids, ch.audio_pids, "language", "eng", captured=ch.audio_pids)
    assert 5102 in only and 5107 not in only
    assert needs_pmt("language", "MKV", "deu") and not needs_pmt("language", "MKV", "")
    assert needs_pmt("all", "MP4", "deu") and not needs_pmt("all", "TS", "deu")
    assert not needs_pmt("first", "MP4", "deu")


def test_pid_filter_holds_until_pmt():
    pmt = _pmt([(0x03, 300, _lang("deu")), (0x03, 400, _lang("eng"))])
    data = _pkt(300) + _pkt(400) + _pkt(100, True, b"\x00" + pmt) + _pkt(300) + _pkt(400)
    f = PidFilter({100, 300}, pmt_pid=100,
                  choose=lambda sec: choose_from_pmt(sec, {100, 300}, [300], "language", "eng"))
    out = f.feed(data[:400]) + f.feed(data[400:])
    assert out == _pkt(400) + _pkt(100, True, b"\x00" + pmt) + _pkt(400)
    # Without a PMT the held packets come out with the given PIDs at the end.
    f2 = PidFilter({300}, pmt_pid=100, choose=lambda sec: {400})
    assert f2.feed(_pkt(300) + _pkt(400)) == b""
    assert f2.flush() == _pkt(300)


def test_expand_scheme():
    start = datetime(2026, 10, 31, 21, 30).timestamp()
    end = datetime(2026, 10, 31, 22, 45).timestamp()
    assert expand_scheme("%date_%time_%station_%name", "Das Erste HD", "Tatort: Ein/Fall", start, end) \
        == "10-31_21-30_Das Erste HD_Tatort_ Ein_Fall"
    assert expand_scheme("%station/%year/%name %time-%end", "ZDF", "heute", start, end) \
        == "ZDF/2026/heute 21-30-22-45"
    assert expand_scheme("%event", "ZDF", "", start) == "Recording"
    assert expand_scheme("", "ZDF", "x", start) == "ZDF_10-31_21-30_x"


def _pkt(pid, pusi=False, payload=b""):
    head = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10])
    return (head + payload).ljust(188, b"\xff")


def test_pid_filter_drops_unwanted_and_handles_split_packets():
    pmt = bytes([0x02, 0xB0, 0x0D, 0x6D, 0xCA, 0xC1, 0, 0, 0xE0, 0x00, 0xF0, 0x00]) + b"\0\0\0\0"
    data = _pkt(0) + _pkt(100, True, b"\x00" + pmt) + _pkt(200) + _pkt(300) + _pkt(200)
    f = PidFilter({0, 100, 200}, pmt_pid=100)
    out = f.feed(data[:250]) + f.feed(data[250:600]) + f.feed(data[600:])
    assert len(out) == 4 * 188
    assert f.pmt == pmt
    # Garbage before a packet is skipped.
    f2 = PidFilter({200})
    assert f2.feed(b"\x00\x01" + _pkt(200) + _pkt(300)) == _pkt(200)


def test_audio_extension():
    assert audio_extension("audio/mpeg", 1, 2) == ".mp2"
    assert audio_extension("audio/mpeg", 1, 3) == ".mp3"
    assert audio_extension("audio/mpeg", 4) == ".aac"
    assert audio_extension("audio/x-ac3") == ".ac3"


def test_old_timers_keep_their_times():
    from lindvb.recorder import Timer
    now = int(time.time())
    t = Timer("k", "Ch", "Old", now, now + 3600)
    assert t.rec_start == now and t.rec_end == now + 3600
    t.lead, t.follow = 2, 5
    assert t.rec_start == now - 120 and t.rec_end == now + 3600 + 300
    assert t.records and not t.tunes


# -- internet streams -------------------------------------------------------------

def test_internet_streams_ignore_extras():
    from lindvb.recformat import usable_extras
    assert usable_extras(["teletext", "subtitles"], iptv=True) == []
    assert allowed_formats(["teletext", "epg_data"], iptv=True) == ["TS", "MPG", "MP4", "MKV"]
    assert effective_format("MP4", ["teletext"], iptv=True) == "MP4"
    assert effective_format("MP4", ["teletext"]) == "TS"


def test_unavailable_reason():
    from lindvb.recformat import unavailable_reason
    assert unavailable_reason("MKV", ["subtitles"]) == ""
    assert unavailable_reason("MP4", ["subtitles"]) == "MP4 cannot hold subtitles."
    assert unavailable_reason("MKV", ["teletext", "subtitles"]) == "Matroska cannot hold teletext."
    assert unavailable_reason("MP4", ["teletext"], iptv=True) == ""


def test_choose_streams_hls():
    from lindvb.recformat import choose_streams
    streams = [("v", "video", "", True), ("a-mul", "audio", "mul", False),
               ("a-deu", "audio", "deu", True), ("a-eng", "audio", "en", False),
               ("t", "other", "deu", False)]
    # the default audio stream counts as the first track
    assert choose_streams(streams, "first") == ["v", "a-deu"]
    assert choose_streams(streams, "language", "eng", single=True) == ["v", "a-eng"]
    assert choose_streams(streams, "all", "eng", single=True) == ["v", "a-eng"]
    assert choose_streams(streams, "language", "fra", single=True) == ["v", "a-deu"]
    assert choose_streams(streams, "all") == ["v", "a-deu", "a-mul", "a-eng"]
    assert choose_streams([("a", "audio", "", False)], "all", single=True) == ["a"]


def test_all_streams_and_cleaned_pat():
    from lindvb.epgsources import mpeg_crc
    from lindvb.recformat import PatCleaner, pmt_all_pids, single_program_pat
    pmt = _pmt([(0x02, 5101, b""), (0x03, 5102, _lang("deu")), (0x05, 5110, b""),
                (0x0B, 5111, b"")])                  # video, audio, AIT, DSM-CC carousel
    assert pmt_all_pids(pmt) == {5101, 5102, 5110, 5111}
    assert allowed_formats(["all_streams"]) == ["TS"]
    sec = single_program_pat(0x0437, 3, 28106, 5100)
    assert mpeg_crc(sec) == 0 and sec[8:12] == bytes([0x6D, 0xCA, 0xE0 | 0x13, 0xEC])
    # a PAT with two programs comes out with one; its continuation is dropped
    two = bytes([0x00, 0xB0, 0x11, 0x04, 0x37, 0xC7, 0, 0, 0x6D, 0xCA, 0xF3, 0xEC,
                 0x6D, 0xCB, 0xF3, 0xED]) + b"\0\0\0\0"
    data = _pkt(0, True, b"\x00" + two) + _pkt(0) + _pkt(5101)
    f = PidFilter({0, 5101}, pat=PatCleaner(28106, 5100))
    out = f.feed(data)
    assert len(out) == 2 * 188 and out[188:] == _pkt(5101)
    pat = out[5:5 + 16]
    assert pat[3:5] == bytes([0x04, 0x37]) and pat[8:10] == bytes([0x6D, 0xCA])
    assert (pat[1] & 0x0F) << 8 | pat[2] == 13 and mpeg_crc(pat) == 0


def test_pmt_described_pids():
    from lindvb.recformat import pmt_described_pids
    supplementary = bytes([0x7F, 2, 0x06, (1 << 2) | 0x80])     # audio description
    clean = bytes([0x7F, 2, 0x06, (2 << 2) | 0x80])             # clean audio: not described
    pmt = _pmt([(0x1B, 5101, b""), (0x03, 5102, _lang("deu")),
                (0x03, 5103, _lang("deu", 3)), (0x06, 5108, bytes([0x6A, 1, 0]) + supplementary),
                (0x06, 5109, bytes([0x6A, 1, 0]) + clean), (0x03, 5110, _lang("deu", 2))])
    assert pmt_described_pids(pmt) == {5103, 5108}
    assert pmt_described_pids(PMT) == {5103}


# DVB-T2 with HEVC: AAC in LATM (stream type 0x11) first, then E-AC-3
LATM_PMT = _pmt([(0x24, 5101, b""),
                 (0x11, 5102, _lang("deu")),
                 (0x06, 5103, bytes([0x7A, 1, 0]) + _lang("deu")),
                 (0x06, 5104, bytes([0x6A, 1, 0]) + _lang("eng"))])


def test_avoid_latm():
    from lindvb.recformat import avoid_latm, pmt_latm_pids
    assert pmt_latm_pids(LATM_PMT) == {5102}
    assert pmt_latm_pids(PMT) == set()
    base = {0, 0x11, 5101}
    # the one track is LATM: the next one takes its place
    assert avoid_latm(LATM_PMT, base | {5102}, single=True) == base | {5103}
    # other tracks are kept: LATM is only left out
    assert avoid_latm(LATM_PMT, base | {5102, 5104}) == base | {5104}
    # no LATM chosen, or no LATM in the PMT: unchanged
    assert avoid_latm(LATM_PMT, base | {5104}) == base | {5104}
    assert avoid_latm(PMT, base | {5102}) == base | {5102}
    # LATM is the only sound: nothing to swap it for
    only = _pmt([(0x24, 5101, b""), (0x11, 5102, _lang("deu"))])
    assert avoid_latm(only, base | {5102}) == base | {5102}
    assert avoid_latm(LATM_PMT, None) is None


# -- EIT of the recorded channel only ---------------------------------------------

def _eit_section(table_id, sid, n_events=1, filler=0):
    from lindvb.epgsources import mpeg_crc
    events = b""
    for i in range(n_events):
        desc = bytes([0x4D, 5 + filler]) + b"deu" + bytes([filler]) + b"x" * filler + b"\x00"
        events += bytes([0, i, 0xE0, 0, 0, 0, 0, 0, 0, 0, 0x80 | (len(desc) >> 8), len(desc) & 0xFF]) + desc
    body = bytes([sid >> 8, sid & 0xFF, 0xC1, 0, 0, 0x04, 0x01, 0x00, 0x01, 0x00, 0x01,
                  0, table_id]) + events
    length = len(body) + 4
    sec = bytes([table_id, 0xF0 | (length >> 8), length & 0xFF]) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def _packetize(sections, pid=0x12, pack=True):
    """TS packets of *sections*, several in one packet when *pack*."""
    pkts, cc = [], 0
    stream = b"".join(sections) if pack else None
    chunks = []
    if pack:
        data, starts, pos = stream, set(), 0
        for s in sections:
            starts.add(pos)
            pos += len(s)
        i = 0
        while i < len(data):
            nxt = min((x for x in starts if x >= i), default=None)
            room = 184
            if nxt is not None and nxt - i < room - 1:
                ptr = nxt - i
                chunk = bytes([ptr]) + data[i:i + room - 1]
                chunks.append((True, chunk))
                i += room - 1
            else:
                chunks.append((False, data[i:i + room]))
                i += room
    else:
        for s in sections:
            d = b"\x00" + s
            first = True
            while d:
                chunks.append((first, d[:184]))
                d, first = d[184:], False
    for start, chunk in chunks:
        pkts.append(bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF, 0x10 | cc])
                    + chunk + b"\xff" * (184 - len(chunk)))
        cc = (cc + 1) & 0x0F
    return b"".join(pkts)


def _sections_of(ts):
    from lindvb.recformat import EitCleaner
    got = []
    class Grab(EitCleaner):
        def _section(self, sec, out):
            got.append(sec)
    g = Grab(0)
    for i in range(0, len(ts), 188):
        if ((ts[i + 1] & 0x1F) << 8 | ts[i + 2]) == 0x12:
            g.packets(ts[i:i + 188])
    return got


def test_eit_keeps_only_the_recorded_channel():
    from lindvb.recformat import EitCleaner
    mine = [_eit_section(0x4E, 11130), _eit_section(0x50, 11130, n_events=30, filler=40),
            _eit_section(0x51, 11130, n_events=3)]
    other = [_eit_section(0x4E, 11110), _eit_section(0x50, 11110, n_events=20, filler=30),
             _eit_section(0x4F, 11130),            # same service id, other transport stream
             _eit_section(0x60, 28006, n_events=2)]
    order = [other[0], mine[0], other[1], mine[1], other[2], mine[2], other[3]]
    for pack in (True, False):
        ts = _packetize(order, pack=pack)
        c = EitCleaner(11130)
        out = b"".join(c.packets(ts[i:i + 188]) for i in range(0, len(ts), 188))
        assert len(out) % 188 == 0 and out
        assert all(out[i] == 0x47 and ((out[i + 1] & 0x1F) << 8 | out[i + 2]) == 0x12
                   for i in range(0, len(out), 188))
        ccs = [out[i + 3] & 0x0F for i in range(0, len(out), 188)]
        assert ccs == [n & 0x0F for n in range(len(ccs))]
        assert _sections_of(out) == mine
        assert (c.kept, c.dropped) == (3, 4)
        assert len(out) < len(ts)


def test_eit_section_broken_by_a_lost_packet_is_dropped():
    from lindvb.recformat import EitCleaner
    big = _eit_section(0x50, 11130, n_events=30, filler=40)      # several packets
    ts = _packetize([big, _eit_section(0x4E, 11130)], pack=False)
    pkts = [ts[i:i + 188] for i in range(0, len(ts), 188)]
    c = EitCleaner(11130)
    out = b"".join(c.packets(p) for i, p in enumerate(pkts) if i != 1)
    assert _sections_of(out) == [_eit_section(0x4E, 11130)]


def test_pid_filter_cleans_the_eit():
    from lindvb.recformat import EitCleaner
    mine, other = _eit_section(0x4E, 7), _eit_section(0x4E, 8)
    eit = _packetize([other, mine], pack=False)
    video = bytes([0x47, 0x01, 0x00, 0x10]) + b"\x00" * 184
    f = PidFilter({0x12, 0x100}, eit=EitCleaner(7))
    out = f.feed(video + eit + video)
    assert _sections_of(out) == [mine]
    assert out.startswith(video) and out.endswith(video)
    # without the option the EIT passes untouched
    assert PidFilter({0x12, 0x100}).feed(eit) == eit
