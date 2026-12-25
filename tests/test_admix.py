# SPDX-License-Identifier: GPL-2.0-or-later
"""Audio description mixed by the receiver (lindvb.admix)."""

import time
from types import SimpleNamespace

import pytest

import broadcastkit as bk
import streamkit as sk

from lindvb import admix
from lindvb.media_info import AudioTrack
from test_recformat import _lang, _pmt

# supplementary audio descriptor: audio description, mix_type 0 (the narration alone)
NARRATION = bytes([0x7F, 2, 0x06, 0b0_00001_1_0])


def test_fade_byte():
    assert admix.fade_gain(0) == 1.0
    assert admix.fade_gain(0xFF) == 0.0
    assert admix.fade_gain(20) == pytest.approx(10 ** (-6 / 20))       # 20 steps of 0.3 dB


def _pes(private):
    """A PES header with a PTS and the 16 bytes of PES_private_data."""
    ext = bytes([0x80]) + private
    body = bytes([0x80, 0x81, 5 + len(ext)]) + bytes([0x21, 0, 1, 0, 1]) + ext
    return b"\0\0\1\xc0" + (len(body)).to_bytes(2, "big") + body


def test_ad_descriptor_in_the_pes_header():
    private = bytes([0xF8]) + b"DTGAD" + bytes([0x31, 40, 0x80]) + bytes(7)
    assert admix.pes_private_data(_pes(private)) == private
    assert admix.ad_descriptor(private) == (40, 0x80)
    assert admix.ad_descriptor(bytes(16)) is None
    assert admix.pes_private_data(b"\0\0\1\xc0\0\x08\x80\x80\x05" + bytes(5)) is None


def test_fades_from_the_transport_stream():
    private = bytes([0xF8]) + b"DTGAD" + bytes([0x31, 0xFF, 0]) + bytes(7)
    pes = _pes(private)
    packet = bytes([0x47, 0x41, 0x02, 0x10]) + pes + b"\xff" * (184 - len(pes))
    other = bytes([0x47, 0x41, 0x01, 0x10]) + pes + b"\xff" * (184 - len(pes))
    got = []
    headers = admix.PesHeaders(0x102, got.append)
    headers.feed(other + packet[:100])
    headers.feed(packet[100:])
    assert got == [0.0]


def test_fades_in_time():
    f = admix.Fades()
    assert f.gain_at(5) == 1.0
    f.at(10, 0.5)
    f.at(20, 1.0)
    assert (f.gain_at(9), f.gain_at(10), f.gain_at(15), f.gain_at(25)) == (1.0, 0.5, 0.5, 1.0)
    f.clear()
    assert f.gain_at(15) == 1.0


def test_main_sound_under_the_narration():
    tracks = [AudioTrack("eng"), AudioTrack("deu"), AudioTrack("deu", description=True),
              AudioTrack("fra", description=True)]
    assert admix.main_for(tracks, 2) == 1          # same language
    assert admix.main_for(tracks, 3) == 0          # none in French: the first plain one
    assert admix.main_for([AudioTrack("deu", description=True)], 0) is None


def test_player_mixes_the_narration_in(tmp_path, monkeypatch):
    """A DVB channel whose second sound is the narration alone: chosen with
    the setting on, the main sound plays and the narration beside it."""
    GLib, Gst = sk.gst("playbin", "tsdemux", "h264parse", "avdec_h264", "avdec_mp2float",
                       "avdec_ac3", "fakesink")
    gi = pytest.importorskip("gi")
    try:
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    if not Gtk.init_check():
        pytest.skip("no display")
    from lindvb import contentguide
    from lindvb.config import DEFAULTS
    from lindvb.player import Player
    from lindvb.tuner import SegmentStore
    monkeypatch.setattr(contentguide, "INTERNET_SUBTITLES", contentguide.INTERNET_SUBTITLES)
    monkeypatch.setattr(admix.AdMix.__init__, "__defaults__", ("fakesink",))
    folder = tmp_path / "store"
    folder.mkdir()
    path = folder / "seg00000.ts"
    channel = bk.make(path, "dvb-hd", 12)
    data = bytearray(path.read_bytes())
    bk._set_pmt(data, channel.pmt_pid, [
        (0x1B, bk.VIDEO_PID, b""),
        (0x03, bk.FIRST_AUDIO, _lang("deu")),
        (0x06, bk.FIRST_AUDIO + 1, bytes([0x6A, 1, 0]) + NARRATION + _lang("deu"))])
    path.write_bytes(bytes(data))
    player = Player(Gtk.Picture(), dict(DEFAULTS, deinterlace=False, video_decoder="software",
                                        ad_receiver_mix=True))

    def run(seconds, until):
        loop, end = GLib.MainLoop(), time.monotonic() + seconds

        def tick():
            if time.monotonic() > end or until():
                loop.quit()
                return False
            return True
        GLib.timeout_add(20, tick)
        loop.run()
    try:
        store = SegmentStore(folder)
        capture = SimpleNamespace(store=store, channel=channel, adapter=0, pids=[],
                                  byte_rate=lambda: path.stat().st_size / 12)
        capture.add_pid = capture.pids.append
        player.play_capture(capture, 1, 0)
        run(10, lambda: any(t.receiver_mix for t in player.audio_track_info()[0]))
        tracks, _cur = player.audio_track_info()
        assert [t.receiver_mix for t in tracks] == [False, True]
        player.select_audio(1)
        assert player._admix is not None and player._duck_probe
        run(3, lambda: player._admix is None or player._admix.linked)
        assert player._admix.linked
        # the narration is the choice; the main sound is what playbin plays
        assert player.audio_track_info()[1] == 1
        assert player.playbin.get_property("current-audio") == 0
        player.select_audio(0)
        assert player._admix is None and not player._duck_probe
    finally:
        player.stop()
    assert player._admix is None
