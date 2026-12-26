"""Scrambled tracks of the channel that plays: no timeshift (lindvb.scramblewatch)."""

from lindvb import scramblewatch as sw
from lindvb.channels import Channel


def packet(pid, scrambled=False, payload=True):
    b3 = (0xC0 if scrambled else 0) | (0x10 if payload else 0x20)
    return bytes([0x47, pid >> 8 & 0x1F, pid & 0xFF, b3]) + bytes(184)


def chunk(scrambled, n=20, pid=0x100):
    return b"".join(packet(pid, scrambled) for _ in range(n))


def run(watch, scrambled, start, seconds, step=0.25):
    """Feed one chunk every *step* s; the verdicts that changed, with their time."""
    out, t = [], start
    while t < start + seconds - 1e-9:
        v = watch.feed(chunk(scrambled), t)
        if v is not None:
            out.append((round(t, 2), v))
        t += step
    return out


def test_track_pids_are_picture_and_sound():
    ch = Channel("X", video_pid=0x100, audio_pids=[0x101, 0x102], pmt_pid=0x50)
    assert sw.track_pids(ch) == {0x100, 0x101, 0x102}
    assert sw.track_pids(Channel("Radio", video_pid=0, audio_pids=[0x200])) == {0x200}
    assert sw.track_pids(Channel("Nothing")) == frozenset()


def test_count_looks_at_the_tracks_with_a_payload_only():
    data = b"\x00\x01" + packet(0x100, True) + packet(0x100) + packet(0x101, True) + \
        packet(0x100, True, payload=False) + packet(0x12, True)
    assert sw.count(data, {0x100}) == (1, 1)
    assert sw.count(data, {0x100, 0x101}) == (2, 1)


def test_a_channel_that_stays_scrambled_counts_as_scrambled_after_a_while():
    w = sw.ScrambleWatch({0x100})
    changes = run(w, True, 0.0, 10.0)
    assert len(changes) == 1 and changes[0][1] is True
    # the first window ends after 1 s; then SCRAMBLED_AFTER more seconds
    assert 1.0 + sw.SCRAMBLED_AFTER <= changes[0][0] <= 1.0 + sw.SCRAMBLED_AFTER + 1.0
    assert w.scrambled


def test_a_softcam_that_takes_a_moment_leaves_the_channel_clear():
    w = sw.ScrambleWatch({0x100})
    assert run(w, True, 0.0, 2.5) == []          # the first control word takes 2.5 s
    assert run(w, False, 2.5, 10.0) == []
    assert not w.scrambled


def test_keys_that_come_late_make_the_channel_clear_again():
    w = sw.ScrambleWatch({0x100})
    assert [v for _t, v in run(w, True, 0.0, 6.0)] == [True]
    assert [v for _t, v in run(w, False, 6.0, 3.0)] == [False]
    assert [v for _t, v in run(w, True, 9.0, 6.0)] == [True]


def test_clear_channels_and_unknown_tracks_give_no_verdict():
    assert run(sw.ScrambleWatch({0x100}), False, 0.0, 10.0) == []
    w = sw.ScrambleWatch({0x300})                 # the list names other PIDs
    assert run(w, True, 0.0, 10.0) == [] and not w.scrambled
    assert not sw.ScrambleWatch(()).due(0.0)


def test_only_a_few_buffers_a_second_are_looked_at():
    w = sw.ScrambleWatch({0x100})
    assert w.due(0.0)
    w.feed(chunk(True), 0.0)
    assert not w.due(0.1)
    assert w.feed(chunk(False), 0.1) is None
    assert w.due(sw.SAMPLE_S)


def test_the_capture_turns_timeshift_off_while_the_channel_stays_scrambled(tmp_path, monkeypatch):
    import pytest
    Gst = pytest.importorskip("gi.repository.Gst")
    Gst.init(None)
    from lindvb import timeshift, tuner
    from lindvb.config import DEFAULTS
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    monkeypatch.setattr(timeshift, "_meminfo", lambda: (16000, 15000))
    monkeypatch.setenv("LINDVB_TEST_TS", str(tmp_path / "none.ts"))
    s = dict(DEFAULTS, timeshift_mode="ram", timeshift_store="ram",
             timeshift_dir=str(tmp_path / "ts"))
    ch = Channel("Pay HD", delsys="dvb-s2", frequency=11494, sid=28, pmt_pid=0x50,
                 video_pid=0x100, audio_pids=[0x101], encrypted=True)
    cap = tuner.Capture(ch, 0, 0, s)
    seen = []
    cap.connect("scrambled", lambda _c, v: seen.append(v))
    try:
        assert cap.timeshift and not cap.scrambled
        cap._scramble_changed(cap._scramble, True)
        assert cap.scrambled and not cap.timeshift and seen == [True]
        # a verdict of a watch that was replaced in the meantime is dropped
        old = cap._scramble
        other = Channel("Free HD", video_pid=0x200, audio_pids=[0x201])
        cap.watch_scrambling(other)
        assert seen == [True, False] and cap.timeshift
        cap._scramble_changed(old, True)
        assert not cap.scrambled and seen == [True, False]
        cap.watch_scrambling(Channel("Free HD", video_pid=0x200, audio_pids=[0x201]))
        assert cap._scramble.pids == {0x200, 0x201}
    finally:
        cap.destroy()
