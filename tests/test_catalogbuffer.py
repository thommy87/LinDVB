"""The track catalog in the timeshift buffer (stage D, lindvb.catalogbuffer):
packets, the reader's side, the player's side, recordings, and that the
catalog read back from the buffer is the one the player builds live."""

import os
import types

import streamkit as sk
from lindvb import catalogbuffer as cb
from lindvb import trackcatalog as tc
from lindvb.channels import Channel
from lindvb.cuebuffer import cue_packets, strip_cue_packets
from lindvb.epgsources import mpeg_crc
from lindvb.ipstream import META_PID, meta_packet, rendition_for_pid, rendition_pid
from lindvb.media_info import AudioTrack
from lindvb.recformat import PidFilter, keep_pids
from lindvb.streaminfo import parse_hls
from test_recformat import PMT, _lang, _pmt

PMT_PID = 0x1000


def _packets(pid, section, cc=0):
    """*section* as TS packets on *pid* (pointer field, stuffing)."""
    data = b"\x00" + section
    out = []
    first = True
    while data:
        piece, data = data[:184], data[184:]
        head = bytes((0x47, (0x40 if first else 0) | pid >> 8, pid & 0xFF, 0x10 | cc))
        out.append(head + piece + b"\xff" * (184 - len(piece)))
        cc, first = (cc + 1) & 0x0F, False
    return b"".join(out)


def _pat(program=0x6DCA, pmt_pid=PMT_PID):
    body = bytes((0, 1, 0xC1, 0, 0, program >> 8, program & 0xFF,
                  0xE0 | pmt_pid >> 8, pmt_pid & 0xFF))
    sec = bytes((0x00, 0xB0, len(body) + 4)) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def _video(n=10):
    return b"".join(bytes((0x47, 0x01, 0x00, 0x10 | k % 16)) + b"\0" * 184 for k in range(n))


def _ts(pmt, n=10):
    return _packets(0, _pat()) + _packets(PMT_PID, pmt) + _video(n)


def _hls_buffer(names=("TV Ton", "Klare Sprache", "Audio-Deskription")):
    """(PMT, {PID: name}) of the buffer of an HLS stream whose audio
    renditions *names* the reader put on PIDs of their own."""
    taken, streams, by_pid = set(), [(0x1B, 0x100, b"")], {}
    for name in names:
        pid = rendition_pid(name, taken)
        taken.add(pid)
        by_pid[pid] = name
        streams.append((0x0F, pid, _lang("deu") if name != "Klare Sprache" else b""))
    return _pmt(streams), by_pid


# -- packets ---------------------------------------------------------------------------

def test_catalog_round_trip_keeps_every_field():
    tracks = [tc.Track(tc.AUDIO, "AAC", "deu", "Klare Sprache", frozenset({tc.EASY}), "pid:0x1C3"),
              tc.Track(tc.AUDIO, "AC-4", "", "", frozenset({tc.MAIN}), "pid:0x101",
                       playable=False),
              tc.Track(tc.AUDIO, "AC-3", "eng", "", frozenset({tc.DESCRIPTION}), "pid:0x102",
                       receiver_mix=True),
              tc.Track(tc.SUBTITLE, "WebVTT", "deu", "Untertitel – ä/ö", frozenset({tc.MAIN}),
                       "rendition:Untertitel – ä/ö", in_buffer=False)]
    data, cc = cb.catalog_packets(tracks, 0xDEADBEEF, cc=15)
    assert len(data) % 188 == 0 and cc == (15 + len(data) // 188) & 0x0F
    assert all(data[i] == 0x47 and ((data[i + 1] & 0x1F) << 8 | data[i + 2]) == cb.CATALOG_PID
               for i in range(0, len(data), 188))
    assert cb.find_catalog(data) == (0xDEADBEEF, tracks)


def test_long_catalog_goes_into_several_packets_and_back():
    tracks = [tc.Track(tc.AUDIO, "AAC", "deu", f"Rendition {k} {'x' * (k * 7 % 23)}",
                       frozenset({tc.MAIN}), f"pid:0x{0x1C0 + k:X}") for k in range(30)]
    data, _cc = cb.catalog_packets(tracks, 1)
    assert len(data) // 188 > 1
    # fed in odd pieces, as the buffer reader hands them on
    reader, found = cb.CatalogReader(), []
    stream = _video(3) + data + _video(3)
    for i in range(0, len(stream), 97):
        found += reader.feed(stream[i:i + 97])
    assert [(crc, t) for _pos, crc, t in found] == [(1, tracks)]


def test_broken_or_foreign_packets_are_no_catalog():
    data, _cc = cb.catalog_packets([tc.Track(tc.AUDIO, origin="pid:0x101")], 7)
    broken = bytearray(data)
    broken[30] ^= 0xFF
    assert cb.find_catalog(bytes(broken)) is None
    assert cb.find_catalog(meta_packet({"title": "Song"})) is None
    assert cb.find_catalog(_ts(PMT)) is None
    # a part missing: nothing
    many, _cc = cb.catalog_packets(
        [tc.Track(tc.AUDIO, name=os.urandom(60).hex(), origin=f"pid:0x{k:X}") for k in range(8)], 7)
    assert len(many) > 188 and cb.find_catalog(many[188:]) is None


def test_unknown_kinds_and_roles_are_left_out():
    import json
    import zlib
    doc = {"v": 1, "t": [{"k": "audio", "o": "pid:0x101", "r": ["main", "future"]},
                         {"k": "video", "o": "pid:0x100"}]}
    tracks = cb.decode(zlib.compress(json.dumps(doc).encode()))
    assert tracks == [tc.Track(tc.AUDIO, roles=frozenset({tc.MAIN}), origin="pid:0x101")]


# -- the reader's side ---------------------------------------------------------------

def test_pmt_watch_finds_the_pmt_also_over_two_packets():
    w = cb.PmtWatch()
    assert w.feed(_ts(PMT)) and w.section == PMT
    assert not w.feed(_ts(PMT))                       # the same PMT again
    long_pmt = _pmt([(0x1B, 0x100, b"")] + [(0x03, 0x101 + k, _lang("deu") + bytes(
        [0x52, 1, k])) for k in range(16)])
    assert len(long_pmt) > 183
    assert w.feed(_ts(long_pmt)) and w.section == long_pmt


def test_writer_puts_the_catalog_in_front_and_repeats_it():
    pmt, names = _hls_buffer()
    now = [100.0]
    w = cb.CatalogWriter(held=lambda: (), clock=lambda: now[0])
    for pid, name in names.items():
        w.rendition(pid, name)
    assert w.out(_ts(pmt)) == b""                     # no playlist yet: the PMT says it all
    w.set_media(parse_hls(sk.REDUNDANT_MASTER)["media"])
    first = w.out(_ts(pmt))
    assert first and cb.find_catalog(first)[0] == cb.pmt_crc(pmt)
    assert w.out(_video()) == b""                    # not due yet
    now[0] += cb.CATALOG_REPEAT
    again = w.out(_video())
    assert cb.find_catalog(again) == cb.find_catalog(first)
    # continuity counters go on from packet to packet
    assert (again[3] & 0x0F) == (first[-188 + 3] + 1) & 0x0F
    # a new rendition: at once
    w.rendition(0x1DF, "Originalton")
    assert w.out(_video())


def test_streams_without_renditions_stay_as_they_were():
    """DVB, radio, multicast and HLS without renditions get no packets."""
    w = cb.CatalogWriter()
    w.set_media([])
    assert w.out(_ts(PMT)) == b""
    w = cb.CatalogWriter()
    assert w.out(_ts(PMT)) == b""


def test_writer_knows_which_rendition_is_on_which_pid():
    """The player guessed the PID of a rendition from the playlist's order;
    the reader gives them in the order hlsdemux2 hands the streams on. With
    two names on the same first PID the guess goes wrong; the catalog in
    the buffer says what the reader did."""
    media = parse_hls(sk.REDUNDANT_MASTER)["media"]
    # the reader got "Audio-Deskription" first: it has the PID the playlist
    # order would give "TV Ton" only if their first PIDs clash; force it
    pid_ad, pid_tv = 0x1C0, 0x1C1
    pmt = _pmt([(0x1B, 0x100, b""), (0x0F, pid_ad, _lang("deu")), (0x0F, pid_tv, _lang("deu"))])
    catalog = cb.build(pmt, media, {pid_ad: "Audio-Deskription", pid_tv: "TV Ton"})
    audio = {t.origin: t for t in catalog if t.kind == tc.AUDIO and t.in_buffer}
    assert audio["pid:0x1C0"].name == "Audio-Deskription" and audio["pid:0x1C0"].described
    assert audio["pid:0x1C1"].name == "TV Ton" and tc.MAIN in audio["pid:0x1C1"].roles


# -- equivalence: buffer catalog == live catalog -------------------------------------

def _through_buffer(pmt, media, names, held=()):
    """The catalog as the player reads it from the buffer the writer filled."""
    w = cb.CatalogWriter(held=lambda: tuple(held))
    for pid, name in names.items():
        w.rendition(pid, name)
    w.set_media(media)
    data = _ts(pmt)
    buffer = w.out(data) + data
    crc, tracks = cb.find_catalog(buffer)
    assert crc == cb.pmt_crc(pmt)
    return tracks


def test_equivalence_hls_renditions_in_the_buffer():
    for master in (sk.REDUNDANT_MASTER, sk.THREESAT_MASTER):
        media = parse_hls(master)["media"]
        names = [m["name"] for m in media if m.get("type") == "AUDIO" and m.get("uri")]
        names = list(dict.fromkeys(names))
        pmt, by_pid = _hls_buffer(names)
        live = tc.catalog_for(pmt, media, rendition_for_pid, buffered=True)
        assert _through_buffer(pmt, media, by_pid) == live
        assert any(t.name for t in live if t.kind == tc.AUDIO)


def test_equivalence_with_subtitles_held_in_the_buffer():
    media = parse_hls(sk.PBS_MASTER)["media"]
    pmt = _pmt([(0x1B, 0x41, b""), (0x0F, 0x42, b"")])
    for held in ((), ("English",)):
        live = tc.catalog_for(pmt, media, rendition_for_pid, buffered=True, held_subtitles=held)
        assert _through_buffer(pmt, media, {}, held) == live


def test_equivalence_dvb_pmt_with_every_kind_of_track():
    """A PMT with sound, audio description, DVB subtitles, teletext and
    captions: the buffer's catalog is the PMT's catalog."""
    narration = bytes([0x7F, 2, 0x06, (1 << 2) | 0x80])
    pmt = _pmt([(0x1B, 0x100, bytes([0x86, 7, 0xC1]) + b"eng" + bytes([0x81, 0x3F, 0xFF])),
                (0x03, 0x101, _lang("deu")), (0x06, 0x102, bytes([0x6A, 1, 0]) + narration),
                (0x06, 0x105, bytes([0x59, 8]) + b"deu\x20\x00\x02\x00\x02"),
                (0x06, 0x104, bytes([0x56, 5]) + b"deu\x11\x50")])
    media = [{"type": "SUBTITLES", "name": "x", "language": "deu", "uri": "s.m3u8"}]
    live = tc.catalog_for(pmt, media, rendition_for_pid, buffered=True)
    assert _through_buffer(pmt, media, {}) == live
    assert {t.format for t in live} >= {"MP2", "AC-3", "DVB-SUB", "Teletext", "CEA-708"}


# -- the player's side ---------------------------------------------------------------

def _fake_player(pmt, media=(), buf=None):
    from lindvb.player import Player
    fake = types.SimpleNamespace(_pmt_raw=pmt, capture=object(), _buf_catalog=buf,
                                 _media=lambda kind=None: list(media),
                                 buffer_subtitles=lambda: [], _catalog_key=None, _catalog=[])
    fake._catalog_from_buffer = lambda: Player._catalog_from_buffer(fake)
    fake.track_catalog = lambda: Player.track_catalog(fake)
    fake._catalog_by = lambda kind: Player._catalog_by(fake, kind)
    return fake


def test_player_takes_the_buffer_catalog_only_with_its_pmt():
    from lindvb.player import Player
    pmt, by_pid = _hls_buffer()
    media = parse_hls(sk.REDUNDANT_MASTER)["media"]
    held = tuple(_through_buffer(pmt, media, by_pid))
    # a recording played as a file: no playlist, the buffer's catalog names the PIDs
    fake = _fake_player(pmt, buf=(cb.pmt_crc(pmt), held))
    assert Player.track_catalog(fake) == list(held)
    pid = next(p for p, n in by_pid.items() if n == "Klare Sprache")
    tracks = [AudioTrack(language="deu")]
    Player._with_catalog(fake, tracks, [pid])
    assert tracks[0].title == "Klare Sprache" and tracks[0].roles == {tc.EASY}
    # another PMT plays (the channel changed its streams): the player's own catalog
    other = _pmt([(0x1B, 0x100, b""), (0x03, 0x101, _lang("eng"))])
    fake = _fake_player(other, buf=(cb.pmt_crc(pmt), held))
    assert [t.origin for t in Player.track_catalog(fake) if t.kind == tc.AUDIO] == ["pid:0x101"]
    # nothing in the buffer: as before
    fake = _fake_player(pmt, media)
    assert Player.track_catalog(fake) == tc.catalog_for(pmt, media, rendition_for_pid,
                                                        buffered=True)


def test_dvb_track_names_stay_as_the_stream_gives_them():
    from lindvb.player import Player
    fake = _fake_player(PMT)
    tracks = [AudioTrack(language="deu", title="Stereo")]
    Player._with_catalog(fake, tracks, [0x13EE])
    assert tracks[0].title == "Stereo"


def test_feeder_hands_on_the_catalogs_it_feeds():
    from lindvb.player import Feeder
    pmt, by_pid = _hls_buffer()
    tracks = _through_buffer(pmt, parse_hls(sk.REDUNDANT_MASTER)["media"], by_pid)
    data = _ts(pmt) + cb.catalog_packets(tracks, cb.pmt_crc(pmt))[0] + _video()
    got = []
    feeder = Feeder(None, None, on_catalog=lambda crc, t: got.append((crc, t)))
    for i in range(0, len(data), 1000):
        feeder._find_catalogs(data[i:i + 1000])
    assert got == [(cb.pmt_crc(pmt), tracks)]


def test_player_reads_the_catalog_at_the_start_of_a_recording(tmp_path):
    from lindvb.player import Player
    pmt, by_pid = _hls_buffer()
    tracks = _through_buffer(pmt, parse_hls(sk.REDUNDANT_MASTER)["media"], by_pid)
    path = tmp_path / "rec.ts"
    path.write_bytes(_ts(pmt, 3000) + cb.catalog_packets(tracks, cb.pmt_crc(pmt))[0] + _video())
    got = []
    fake = types.SimpleNamespace(_token=4)
    fake._buffer_catalog_came = lambda crc, t, token: got.append((crc, t, token))
    Player._read_file_catalog(fake, str(path), 4)
    assert got == [(cb.pmt_crc(pmt), tracks, 4)]


# -- recordings ----------------------------------------------------------------------

def test_ts_recordings_keep_the_catalog():
    ch = Channel("ARD (HLS)", sid=1, pmt_pid=PMT_PID, video_pid=0x100, audio_pids=[0x1C3])
    assert cb.CATALOG_PID in keep_pids(ch, [], "TS")
    assert cb.CATALOG_PID not in keep_pids(ch, [], "MKV")
    pmt, _names = _hls_buffer()
    cat = cb.catalog_packets([tc.Track(tc.AUDIO, origin="pid:0x1C3")], cb.pmt_crc(pmt))[0]
    data = _ts(pmt) + cat + _video()
    f = PidFilter(keep_pids(ch, [], "TS"))
    assert cb.find_catalog(f.feed(data)) is not None
    # the cues go into .srt files, the catalog stays
    cues, _cc = cue_packets(0x1FC3, "Hallo", 1.0, 2.0)
    stripped = strip_cue_packets(data + cues)
    assert stripped == data


def test_catalog_pid_is_free():
    assert cb.CATALOG_PID != META_PID
    from lindvb import cuebuffer, ipstream
    assert not cuebuffer.is_cue_pid(cb.CATALOG_PID)
    assert not (ipstream.RENDITION_PID_BASE <= cb.CATALOG_PID <
                ipstream.RENDITION_PID_BASE + ipstream.RENDITION_PIDS)
