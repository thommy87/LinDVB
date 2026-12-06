"""A timer's recording of an internet stream that is only just starting.

The timer opens a stream of its own, so its recording begins with the very
first bytes of the buffer. Two things happen there that a recording of a
running stream never sees (3sat HD over DASH, a timer at 09:00 on 06.12.):

* the PMT names the picture only, the sound joins a moment later: the
  muxer kept the streams of the first PMT only (lindvb.recformat.SettledStart);
* the player takes a better variant in its first seconds, so the picture
  changes its format: mp4mux wrote its grown header over the first fragment
  at the end, and no player found a stream in the file ("Diese Datei enthält
  keine abspielbaren Ströme", lindvb.remux.Remuxer._not_seekable).
"""

import threading

import pytest

from lindvb.epgsources import mpeg_crc
from lindvb.recformat import SettledStart

PMT_PID = 0x20


def _packet(pid, payload, pusi=True):
    head = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10])
    body = (b"\x00" + payload) if pusi else payload
    return head + body + b"\xff" * (188 - 4 - len(body))


def _section(table, ext, version, body):
    length = 5 + len(body) + 4
    sec = bytes([table, 0xB0 | (length >> 8), length & 0xFF, ext >> 8, ext & 0xFF,
                 0xC1 | (version << 1), 0, 0]) + body
    return sec + mpeg_crc(sec).to_bytes(4, "big")


def pat():
    return _packet(0, _section(0x00, 1, 0, bytes([0, 1, 0xE0 | (PMT_PID >> 8), PMT_PID & 0xFF])))


def pmt(version, streams):
    body = bytes([0xE0, 0x41, 0xF0, 0])
    for stype, pid in streams:
        body += bytes([stype, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0, 0])
    return _packet(PMT_PID, _section(0x02, 1, version, body))


def es(pid, n=1):
    return _packet(pid, b"\x00\x00\x01\xe0") + _packet(pid, b"x" * 10, pusi=False) * (n - 1)


VIDEO = [(0x1B, 0x41)]
BOTH = [(0x1B, 0x41), (0x0F, 0x1CD)]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_data_waits_until_the_streams_stay_the_same():
    clock = Clock()
    s = SettledStart(settle=2.0, clock=clock)
    data = pat() + pmt(0, BOTH) + es(0x41, 3)
    assert s.feed(data) is None
    clock.t = 1.0
    assert s.feed(es(0x1CD)) is None
    clock.t = 2.5
    out = s.feed(es(0x41))
    assert out == data + es(0x1CD) + es(0x41)
    assert s.done and s.cuts == 0
    assert s.feed(b"later") == b"later"          # then the data passes straight on


def test_the_start_before_a_grown_pmt_goes():
    """Sound joins: what came before the PAT in front of the new PMT goes,
    so the muxer sees the picture and the sound from its first data."""
    clock = Clock()
    s = SettledStart(settle=2.0, clock=clock)
    assert s.feed(pat() + pmt(0, VIDEO) + es(0x41, 4)) is None
    clock.t = 0.2
    rest = pat() + pmt(1, BOTH) + es(0x41) + es(0x1CD)
    assert s.feed(rest) is None
    clock.t = 1.9                                 # settle counts from the change
    assert s.feed(b"") is None
    clock.t = 2.3
    assert s.feed(b"") == rest
    assert s.cuts == 1 and s.dropped == 188 * 6


def test_the_same_pmt_again_changes_nothing():
    clock = Clock()
    s = SettledStart(settle=1.0, clock=clock)
    s.feed(pat() + pmt(0, BOTH) + es(0x41))
    clock.t = 0.9
    assert s.feed(pat() + pmt(0, BOTH)) is None
    clock.t = 1.1
    assert s.feed(b"") is not None and s.cuts == 0


def test_limits_release_the_data():
    clock = Clock()
    s = SettledStart(settle=2.0, limit_s=6.0, clock=clock)
    assert s.feed(es(0x41, 10)) is None           # no PMT at all
    clock.t = 6.0
    assert len(s.feed(b"")) == 188 * 10
    s = SettledStart(settle=2.0, limit_bytes=188 * 8, clock=Clock())
    assert len(s.feed(pat() + pmt(0, BOTH) + es(0x41, 6))) == 188 * 8


def test_release_hands_on_what_is_held():
    s = SettledStart(clock=Clock())
    assert s.feed(pat() + pmt(0, BOTH)) is None
    assert s.release() == pat() + pmt(0, BOTH)


# -- with GStreamer -------------------------------------------------------------

def _gst():
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gst
    Gst.init(None)
    aac = next((n for n in ("avenc_aac", "voaacenc", "fdkaacenc")
                if Gst.ElementFactory.find(n)), None)
    need = ("x264enc", "mpegtsmux", "mp4mux", "parsebin", "qtdemux", "avdec_h264", "avdec_aac")
    missing = [n for n in need if Gst.ElementFactory.find(n) is None]
    if missing or aac is None:
        pytest.skip("GStreamer elements missing: " + ", ".join(missing or ["an AAC encoder"]))
    return GLib, Gst, aac


VIDEO_SRC = ("videotestsrc is-live={live} num-buffers={n} ! videoscale ! "
             "capsfilter name=cf caps=video/x-raw,width=320,height=180,framerate=25/1 ! "
             "x264enc key-int-max=25 tune=zerolatency ! h264parse config-interval=-1 ! "
             "video/x-h264,stream-format=byte-stream,alignment=au ! queue")
AUDIO_SRC = ("audiotestsrc is-live={live} num-buffers={n} samplesperbuffer=1024 ! "
             "audio/x-raw,rate=48000 ! {aac} ! aacparse ! queue")


def _make_ts(path, seconds=6, bigger_at=None, sound_late=False):
    """A transport stream as the buffer of an internet stream has it: with
    *bigger_at* the picture grows to 640x360 after that many frames (a better
    variant), with *sound_late* the sound joins after 0.6 s (a new PMT)."""
    GLib, Gst, aac = _gst()
    pl = Gst.Pipeline()
    mux = Gst.ElementFactory.make("mpegtsmux")
    mux.set_property("alignment", 7)
    sink = Gst.ElementFactory.make("filesink")
    sink.set_property("location", str(path))
    for e in (mux, sink):
        pl.add(e)
    mux.link(sink)
    live = "true" if sound_late else "false"

    def branch(desc):
        b = Gst.parse_bin_from_description(desc, True)
        pl.add(b)
        b.link(mux)
        b.sync_state_with_parent()
        return b

    video = branch(VIDEO_SRC.format(live=live, n=seconds * 25))
    sound = AUDIO_SRC.format(live=live, n=seconds * 48000 // 1024, aac=aac)
    if bigger_at:
        cf = video.get_by_name("cf")
        seen = [0]

        def probe(_pad, _info):
            seen[0] += 1
            if seen[0] == bigger_at:
                GLib.idle_add(lambda: cf.set_property("caps", Gst.Caps.from_string(
                    "video/x-raw,width=640,height=360,framerate=25/1")))
            return Gst.PadProbeReturn.OK
        cf.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, probe)
    loop = GLib.MainLoop()
    if sound_late:
        GLib.timeout_add(600, lambda: (branch(sound), False)[1])
        GLib.timeout_add_seconds(seconds + 3, lambda: (pl.send_event(Gst.Event.new_eos()),
                                                       False)[1])
    else:
        branch(sound)
    bus = pl.get_bus()
    bus.add_signal_watch()
    bus.connect("message::eos", lambda *_a: loop.quit())
    bus.connect("message::error", lambda *_a: loop.quit())
    GLib.timeout_add_seconds(seconds + 20, loop.quit)
    pl.set_state(Gst.State.PLAYING)
    loop.run()
    pl.set_state(Gst.State.NULL)
    bus.remove_signal_watch()
    return path.read_bytes()


def _record(data, path, settle=False):
    """Push *data* into an MP4 recording as lindvb.recorder.Recording does."""
    GLib, Gst, _aac = _gst()
    from lindvb.remux import Remuxer
    loop = GLib.MainLoop()
    rec = Remuxer("MP4", path, all_audio=False, on_done=lambda _r: loop.quit())
    rec.start()
    clock = Clock()
    start = SettledStart(clock=clock) if settle else None
    step = 188 * 64

    def feed():
        for i in range(0, len(data), step):
            piece = data[i:i + step]
            if start is not None and not start.done:
                clock.t += 0.05
                piece = start.feed(piece)
            if piece:
                rec.push(piece)
        if start is not None and not start.done:
            rec.push(start.release())
        GLib.idle_add(rec.stop)
    threading.Thread(target=feed, daemon=True).start()
    GLib.timeout_add_seconds(60, loop.quit)
    loop.run()
    return rec


def _play(path):
    """(error message or "", {picture width: frames}, sound buffers) of the file."""
    _GLib, Gst, _aac = _gst()
    pl = Gst.parse_launch(f'filesrc location="{path}" ! qtdemux name=d '
                          "d.video_0 ! queue ! h264parse ! avdec_h264 ! fakesink name=v "
                          "d.audio_0 ! queue ! avdec_aac ! fakesink name=a")
    widths, sound = {}, [0]

    def picture(pad, _info):
        w = pad.get_current_caps().get_structure(0).get_int("width")[1]
        widths[w] = widths.get(w, 0) + 1
        return Gst.PadProbeReturn.OK

    def heard(_pad, _info):
        sound[0] += 1
        return Gst.PadProbeReturn.OK
    pl.get_by_name("v").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, picture)
    pl.get_by_name("a").get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, heard)
    pl.set_state(Gst.State.PLAYING)
    msg = pl.get_bus().timed_pop_filtered(30 * Gst.SECOND,
                                          Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pl.set_state(Gst.State.NULL)
    err = msg.parse_error()[0].message if msg and msg.type == Gst.MessageType.ERROR else ""
    return err, widths, sound[0]


def test_mp4_stays_playable_when_the_picture_grows(tmp_path):
    data = _make_ts(tmp_path / "in.ts", seconds=6, bigger_at=40)
    _record(data, tmp_path / "out.mp4")
    err, widths, sound = _play(tmp_path / "out.mp4")
    assert err == ""
    assert widths.get(320) and widths.get(640), widths
    assert sum(widths.values()) == 150
    assert sound > 200


def test_mp4_keeps_the_sound_that_joins_late(tmp_path):
    data = _make_ts(tmp_path / "in.ts", seconds=5, sound_late=True)
    _record(data, tmp_path / "out.mp4", settle=True)
    err, widths, sound = _play(tmp_path / "out.mp4")
    assert err == ""
    assert sum(widths.values()) > 75
    assert sound > 100
