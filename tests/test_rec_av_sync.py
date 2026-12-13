"""Picture and sound of a recording stay together (lindvb.remux.StartGate).

A recording starts anywhere in a transport stream, and in the buffer of an
internet channel the sound of a moment can lie seconds before or after its
picture. MP4 used to start both tracks at 0, so the sound ran up to a few
seconds late or early for the whole recording (ONE HD over DASH, 13.12.).

The source flashes the picture white and beeps at the same moments; the
recordings are decoded again and every flash must come with its beep.

Needs x264enc, an AAC encoder and the muxers; skipped otherwise.
"""

import struct
import threading

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

AAC = next((n for n in ("avenc_aac", "voaacenc", "fdkaacenc") if Gst.ElementFactory.find(n)), None)
NEEDED = ("x264enc", "mpegtsmux", "mp4mux", "matroskamux", "parsebin", "decodebin",
          "h264parse", "aacparse")
pytestmark = pytest.mark.skipif(
    AAC is None or any(Gst.ElementFactory.find(n) is None for n in NEEDED),
    reason="GStreamer elements for the A/V sync test are missing")

FPS = 25
SECONDS = 24
RATE = 48000
FLASH_EVERY = 2.0               # seconds
FLASH = 0.04                    # one frame
W, H = 160, 96
TOLERANCE = 0.045               # a bit more than one picture


def _source(path):
    """MPEG-TS: black picture, white for one frame every FLASH_EVERY s, and
    a beep at the same moments; two-second GOPs with B-frames."""
    pipe = Gst.parse_launch(
        f"appsrc name=v format=time caps=video/x-raw,format=GRAY8,width={W},height={H},"
        f"framerate={FPS}/1 ! videoconvert ! x264enc key-int-max={FPS * 2} bframes=2 "
        f"speed-preset=ultrafast ! h264parse ! queue ! mpegtsmux name=m ! filesink location={path} "
        f"appsrc name=a format=time caps=audio/x-raw,format=S16LE,rate={RATE},channels=1,"
        f"layout=interleaved ! audioconvert ! {AAC} ! aacparse ! queue ! m.")
    vsrc, asrc = pipe.get_by_name("v"), pipe.get_by_name("a")
    pipe.set_state(Gst.State.PLAYING)
    black, white = bytes(W * H), bytes([235]) * (W * H)
    for i in range(SECONDS * FPS):
        t = i / FPS
        buf = Gst.Buffer.new_wrapped(white if (t % FLASH_EVERY) < FLASH / 2 else black)
        buf.pts, buf.duration = round(t * Gst.SECOND), Gst.SECOND // FPS
        vsrc.emit("push-buffer", buf)
    vsrc.emit("end-of-stream")
    chunk = RATE // 50
    for i in range(SECONDS * 50):
        samples = []
        for k in range(chunk):
            t = (i * chunk + k) / RATE
            on = (t % FLASH_EVERY) < FLASH
            samples.append(int(12000 * ((k // 12) % 2 * 2 - 1)) if on else 0)
        buf = Gst.Buffer.new_wrapped(struct.pack(f"<{chunk}h", *samples))
        buf.pts, buf.duration = round(i * chunk / RATE * Gst.SECOND), Gst.SECOND // 50
        asrc.emit("push-buffer", buf)
    asrc.emit("end-of-stream")
    msg = pipe.get_bus().timed_pop_filtered(60 * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS


def _skewed(data, shift, cut):
    """The packets of the sound moved *shift* seconds' worth of stream
    against the picture (as an internet channel's buffer has them), cut
    at *cut* (0..1) of the file."""
    packets = [data[i:i + 188] for i in range(0, len(data) - len(data) % 188, 188)]
    pids = {}
    for p in packets:
        pid = ((p[1] & 0x1F) << 8) | p[2]
        pids[pid] = pids.get(pid, 0) + 1
    big = sorted((n, pid) for pid, n in pids.items() if pid not in (0, 0x11, 0x1000, 0x1FFF))
    audio = big[-2][1]
    k = int(shift / SECONDS * len(packets))
    order = sorted(range(len(packets)), key=lambda i: (
        i + (k if ((packets[i][1] & 0x1F) << 8 | packets[i][2]) == audio else 0), i))
    out = b"".join(packets[i] for i in order)
    start = int(len(packets) * cut) * 188
    return out[start:]


def _record(data, fmt, path):
    from lindvb.remux import Remuxer
    loop = GLib.MainLoop()
    r = Remuxer(fmt, str(path), on_done=lambda _r: loop.quit())
    r.start()

    def feed():
        for i in range(0, len(data), 188 * 100):
            r.push(data[i:i + 188 * 100])
        GLib.idle_add(r.stop)
    threading.Thread(target=feed, daemon=True).start()
    GLib.timeout_add_seconds(60, loop.quit)
    loop.run()
    assert r.finished
    return r


def _events(path):
    """(flash times, beep onsets) of a file, on its own timeline."""
    pipe = Gst.parse_launch(
        f"filesrc location={path} ! decodebin name=d "
        f"d. ! queue ! videoconvert ! video/x-raw,format=GRAY8 ! appsink name=v sync=false "
        f"d. ! queue ! audioconvert ! audio/x-raw,format=S16LE,channels=1 ! appsink name=a sync=false")
    flashes, beeps = [], []
    state = {"v": False, "a": False}

    def video(sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        bright = info.data[len(info.data) // 2] > 128
        buf.unmap(info)
        if bright and not state["v"]:
            flashes.append(buf.pts / Gst.SECOND)
        state["v"] = bright
        return Gst.FlowReturn.OK

    def audio(sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        rate = s.get_caps().get_structure(0).get_int("rate")[1]
        ok, info = buf.map(Gst.MapFlags.READ)
        data = struct.unpack(f"<{len(info.data) // 2}h", info.data)
        buf.unmap(info)
        step = max(1, rate // 1000)
        for i in range(0, len(data), step):
            loud = max(abs(x) for x in data[i:i + step]) > 3000
            if loud and not state["a"]:
                beeps.append(buf.pts / Gst.SECOND + i / rate)
            state["a"] = loud
        return Gst.FlowReturn.OK

    for name, fn in (("v", video), ("a", audio)):
        sink = pipe.get_by_name(name)
        sink.set_property("emit-signals", True)
        sink.connect("new-sample", fn)
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(60 * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS, msg and msg.parse_error()
    return flashes, beeps


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("sync") / "flash.ts"
    _source(path)
    return path.read_bytes()


@pytest.mark.parametrize("fmt", ["MP4", "MKV"])
@pytest.mark.parametrize("shift,cut", [(0, 0.4), (1.9, 0.4), (-1.9, 0.4), (3, 0.62), (-3, 0.4)])
def test_picture_and_sound_start_together(source, tmp_path, fmt, shift, cut):
    data = _skewed(source, shift, cut)
    out = tmp_path / f"rec.{fmt.lower()}"
    r = _record(data, fmt, out)
    report = r.gate.report() if getattr(r, "gate", None) is not None else "no gate"
    flashes, beeps = _events(out)
    assert len(flashes) >= 3, (flashes, beeps, report)
    pairs = []
    for f in flashes:
        near = min(beeps, key=lambda b: abs(b - f)) if beeps else None
        assert near is not None and abs(near - f) < 1.0, (f, beeps, flashes)
        pairs.append(round(near - f, 3))
    assert all(abs(d) < TOLERANCE for d in pairs), (fmt, shift, cut, pairs, report)


def test_no_common_time_keeps_everything():
    """A picture the gate never finds a start for is not lost: after
    GIVE_UP_PICTURES it lets everything through, as before."""
    from lindvb import remux
    gate = remux.StartGate()
    gate.dropped_video = remux.GIVE_UP_PICTURES
    with gate._lock:
        pass
    assert gate.start is None
    # the next picture (whatever its time) opens the gate
    pad = Gst.Pad.new("v", Gst.PadDirection.SRC)
    gate._video.append(pad)

    class Info:
        def __init__(self, buf):
            self.buf = buf

        def get_buffer(self):
            return self.buf
    buf = Gst.Buffer.new()
    buf.pts = buf.dts = Gst.CLOCK_TIME_NONE
    assert gate._video_probe(pad, Info(buf)) == Gst.PadProbeReturn.OK
    assert gate.start == 0 and gate.sound_start == 0


def test_gate_report_names_the_start():
    from lindvb.remux import StartGate
    gate = StartGate()
    assert "not reached" in gate.report()
