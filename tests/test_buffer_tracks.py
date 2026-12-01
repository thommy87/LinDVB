# SPDX-License-Identifier: GPL-2.0-or-later
"""Only the tracks that play go into the buffer (stage G, lean profile)."""

import types
from collections import Counter

import pytest

from lindvb import timeshift
from lindvb.channels import Channel


def _pids(data):
    return Counter(((data[i + 1] & 0x1F) << 8) | data[i + 2] for i in range(0, len(data), 188))


def _packet(pid):
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x10]) + bytes(184)


def test_drop_pids():
    from lindvb.tuner import drop_pids
    data = b"".join(_packet(p) for p in (0, 66, 67, 67, 66, 32, 67))
    out = drop_pids(data, {67})
    assert _pids(out) == Counter({0: 1, 66: 2, 32: 1})
    assert drop_pids(data, {99}) is None
    assert drop_pids(_packet(67), {67}) == b""
    assert drop_pids(data[1:], {67}) is None             # not whole packets: left alone


def test_extras_follow_the_profile():
    assert timeshift.extras({"timeshift_profile": "lean"}) == frozenset()
    s = {"timeshift_profile": "standard", "timeshift_extra_teletext": False}
    assert timeshift.extras(s) == {"audio", "subtitles"}


def _capture(extras, users=("live",)):
    from lindvb import tuner
    c = tuner.Capture.__new__(tuner.Capture)
    c._extras = frozenset(extras)
    c._playing, c._teletext_wanted, c._drop = None, 0, frozenset()
    c.users = set(users)
    ch = Channel(name="Das Erste", delsys="dvb-s2", sid=1, pmt_pid=32, pcr_pid=65,
                 video_pid=65, audio_pids=[66, 67, 68], subtitle_pids=[70, 71],
                 teletext_pid=80)
    c.channels = {ch.key: ch}
    return c


def test_lean_leaves_out_what_does_not_play():
    c = _capture(())
    assert c._drop == frozenset()                        # nothing known yet: all of it
    c.set_playing({66}, set(), False)
    assert c._drop == {67, 68, 70, 71, 80}
    c.set_playing({67}, {70}, True)                      # another sound, subtitles, teletext
    assert c._drop == {66, 68, 71}
    c.set_playing({67}, set(), False)
    c.want_teletext(True)                                # the teletext window is open
    assert 80 not in c._drop
    c.want_teletext(False)
    assert 80 in c._drop
    c.set_playing(None)
    assert c._drop == frozenset()


def test_extras_switched_on_stay_in_the_buffer():
    c = _capture(("audio",))
    c.set_playing({66}, set(), False)
    assert c._drop == {70, 71, 80}


def test_the_probe_filters_a_real_capture_pipeline(tmp_path):
    """tsparse, the tracks filter and multifilesink, as in Capture: the packets of the tracks
    that do not play are not in the segments; a recording keeps them."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    for e in ("mpegtsmux", "avenc_mp2", "tsparse", "multifilesink"):
        if Gst.ElementFactory.find(e) is None:
            pytest.skip(f"no {e}")
    src = tmp_path / "two.ts"
    mux = Gst.parse_launch(
        f"mpegtsmux name=m ! filesink location={src} "
        "audiotestsrc num-buffers=100 ! avenc_mp2 ! mpegaudioparse ! m. "
        "audiotestsrc num-buffers=100 freq=880 ! avenc_mp2 ! mpegaudioparse ! m.")
    mux.set_state(Gst.State.PLAYING)
    mux.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS)
    mux.set_state(Gst.State.NULL)
    have = _pids(src.read_bytes())
    audio = sorted(p for p in have if p >= 64)
    assert len(audio) == 2

    def run(users):
        out = tmp_path / "-".join(users)
        out.mkdir()
        c = _capture((), users)
        ch = next(iter(c.channels.values()))
        ch.audio_pids, ch.pmt_pid = audio, 32
        c.set_playing({audio[0]}, set(), False)
        p = Gst.parse_launch(f"filesrc location={src} ! tsparse set-timestamps=true ! "
                             "identity name=tracks ! "
                             f"multifilesink name=s location={out}/seg%05d.ts "
                             "next-file=max-size max-file-size=20000")
        p.get_by_name("tracks").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER,
                                                                c._drop_probe)
        p.set_state(Gst.State.PLAYING)
        p.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS)
        p.set_state(Gst.State.NULL)
        return _pids(b"".join(f.read_bytes() for f in sorted(out.glob("seg*.ts"))))

    live = run(("live",))
    assert live[audio[0]] == have[audio[0]] and audio[1] not in live
    assert live[0] == have[0]                               # the tables stay
    rec = run(("live", "rec"))
    assert rec[audio[1]] == have[audio[1]]


def test_the_player_tells_the_capture_its_tracks():
    """Player._tell_capture_tracks hands what plays to the capture; nothing
    known yet means everything is kept."""
    pytest.importorskip("gi")
    from lindvb.player import Player
    calls = []
    p = types.SimpleNamespace(capture=types.SimpleNamespace(set_playing=lambda *a: calls.append(a)),
                              tracks_in_use=lambda: ({66}, {70}, False))
    Player._tell_capture_tracks(p)
    p.tracks_in_use = lambda: None
    Player._tell_capture_tracks(p)
    assert calls == [({66}, {70}, False), (None,)]


@pytest.mark.parametrize("engine", ["playbin", "playbin3"])
def test_the_player_knows_the_pids_of_its_tracks(tmp_path, engine, monkeypatch):
    """tracks_in_use names the PID of the audio track that plays, and the
    other one after switching: what the capture keeps in a lean buffer."""
    from lindvb import contentguide
    # a Player switches the internet subtitles of the guide on (enable_ttml):
    # back as it was afterwards, for the guide's own tests
    monkeypatch.setattr(contentguide, "INTERNET_SUBTITLES", contentguide.INTERNET_SUBTITLES)
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    gi.require_version("Gtk", "4.0")
    from gi.repository import GLib, Gst, Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    Gst.init(None)
    for e in ("mpegtsmux", "avenc_mp2", "x264enc", "tsdemux"):
        if Gst.ElementFactory.find(e) is None:
            pytest.skip(f"no {e}")
    import time
    from lindvb.config import DEFAULTS
    from lindvb.player import Player
    src = tmp_path / "av.ts"
    mux = Gst.parse_launch(
        f"mpegtsmux name=m ! filesink location={src} "
        "videotestsrc num-buffers=250 ! video/x-raw,framerate=25/1,width=160,height=90 ! "
        "x264enc tune=zerolatency key-int-max=25 ! h264parse ! m. "
        "audiotestsrc num-buffers=470 ! avenc_mp2 ! mpegaudioparse ! m. "
        "audiotestsrc num-buffers=470 freq=880 ! avenc_mp2 ! mpegaudioparse ! m.")
    mux.set_state(Gst.State.PLAYING)
    mux.get_bus().timed_pop_filtered(60 * Gst.SECOND, Gst.MessageType.EOS)
    mux.set_state(Gst.State.NULL)
    have = _pids(src.read_bytes())
    audio = [66, 67]                     # mpegtsmux: the video on 65, then the sounds
    assert all(have[p] for p in [65] + audio)

    def run(seconds, until):
        loop, end = GLib.MainLoop(), time.monotonic() + seconds

        def tick():
            if time.monotonic() > end or until():
                loop.quit()
                return False
            return True
        GLib.timeout_add(50, tick)
        loop.run()

    settings = dict(DEFAULTS, deinterlace=False, video_decoder="software", stream_engine=engine)
    player = Player(Gtk.Picture(), settings)
    try:
        player.play_uri(src.as_uri())
        run(15, lambda: (player.tracks_in_use() or ((),))[0] and
            len(player.audio_tracks()[0]) == 2)
        used = player.tracks_in_use()
        assert used is not None and len(used[0]) == 1 and next(iter(used[0])) in audio
        other = 1 if next(iter(used[0])) == audio[0] else 0
        labels, cur = player.audio_tracks()
        player.select_audio(1 - cur)
        run(10, lambda: player.tracks_in_use()[0] == {audio[other]})
        assert player.tracks_in_use()[0] == {audio[other]}
    finally:
        player.stop()
