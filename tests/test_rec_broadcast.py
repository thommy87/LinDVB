# SPDX-License-Identifier: GPL-2.0-or-later
"""Recordings of broadcast channels, by delivery system: DVB (HD with
H.264, MP2, AC-3, teletext and DVB subtitles; SD with MPEG-2), ATSC
(MPEG-2 or H.264, AC-3, CEA-608/708 captions in the picture), ISDB (H.264,
AAC, ARIB captions) and DTMB.

Each channel's buffer (lindvb.tuner.SegmentStore) is recorded from the
middle of a GOP into TS, MP4 and MKV, with the subtitles and without. The
recordings are decoded again: every flash of the picture comes with the
beep of every sound, and the subtitles and captions are where the format
can hold them."""

import struct
import time

import pytest

import broadcastkit as bk

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

NEEDED = ("x264enc", "avenc_mpeg2video", "avenc_mp2", "avenc_ac3", "avenc_aac", "mpegtsmux",
          "mp4mux", "matroskamux", "parsebin", "decodebin", "h264parse", "mpegvideoparse",
          "aacparse", "ac3parse", "mpegaudioparse", "cccombiner", "ccextractor", "teletextdec",
          "matroskademux", "tsdemux")
pytestmark = pytest.mark.skipif(any(Gst.ElementFactory.find(n) is None for n in NEEDED),
                                reason="GStreamer elements for the broadcast recordings missing")
TOLERANCE = 0.045               # a bit more than one picture
CUT = 0.37                      # the recording starts here in the buffer: within a GOP


class _Capture:
    """What a recording takes from a capture: its buffer, here a finished one."""
    adapter = 0
    writes_cues = False
    subtitles = False

    def __init__(self, folder, data):
        from lindvb.tuner import SegmentStore
        self.store = SegmentStore(folder)
        self.store.path(0).write_bytes(data)
        self.store.finished = True


@pytest.fixture(scope="module")
def channels(tmp_path_factory):
    made = {}

    def get(system):
        if system not in made:
            path = tmp_path_factory.mktemp(system) / "source.ts"
            ch = bk.make(path, system)
            flashes, beeps, _texts = _decode(path)
            made[system] = (ch, path.read_bytes(), _offsets(flashes, beeps, (system, "source")))
        return made[system]
    return get


def _record(ch, data, fmt, folder, subtitles, **kw):
    from lindvb.recorder import Recording
    cap = _Capture(folder / "buffer", data)
    start = int(len(data) * CUT) // 188 * 188
    extras = ("teletext", "subtitles") if subtitles else ()
    rec = Recording(folder / "rec", capture=cap, start_offset=start, fmt=fmt, channel=ch,
                    extras=extras, **kw)
    loop = GLib.MainLoop()
    end = time.monotonic() + 90

    def tick():
        if time.monotonic() > end or (not rec.thread.is_alive() and
                                      (rec.remux is None or rec.remux.finished)):
            loop.quit()
            return False
        return True
    GLib.timeout_add(100, tick)
    loop.run()
    assert not rec.thread.is_alive() and (rec.remux is None or rec.remux.finished)
    return rec


def _decode(path):
    """(flash times, {sound pad: beep onsets}, captions, texts) of a file:
    the caption packets the parser of its picture finds and the texts of
    its text tracks."""
    pipe = Gst.Pipeline.new("check")
    src = Gst.ElementFactory.make("filesrc")
    src.set_property("location", str(path))
    dec = Gst.ElementFactory.make("decodebin")
    pipe.add(src)
    pipe.add(dec)
    src.link(dec)
    got = {"flashes": [], "beeps": {}, "texts": []}
    state = {}

    def video(sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        bright = info.data[len(info.data) // 2] > 128
        buf.unmap(info)
        if bright and not state.get("v"):
            got["flashes"].append(buf.pts / Gst.SECOND)
        state["v"] = bright
        return Gst.FlowReturn.OK

    def audio(sink, name):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        rate = s.get_caps().get_structure(0).get_int("rate")[1]
        ok, info = buf.map(Gst.MapFlags.READ)
        data = struct.unpack(f"<{len(info.data) // 2}h", info.data)
        buf.unmap(info)
        step = max(1, rate // 1000)
        beeps = got["beeps"].setdefault(name, [])
        for i in range(0, len(data), step):
            loud = max(abs(x) for x in data[i:i + step]) > 3000
            if loud and not state.get(name):
                beeps.append(buf.pts / Gst.SECOND + i / rate)
            state[name] = loud
        return Gst.FlowReturn.OK

    def text(sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        got["texts"].append(buf.extract_dup(0, buf.get_size()).decode("utf-8", "replace"))
        return Gst.FlowReturn.OK

    def chain(pad, desc, fn, *args):
        bin_ = Gst.parse_bin_from_description(desc, True)
        pipe.add(bin_)
        bin_.sync_state_with_parent()
        sink = bin_.get_by_name("out")
        sink.set_property("emit-signals", True)
        sink.set_property("sync", False)
        sink.connect("new-sample", fn, *args)
        pad.link(bin_.get_static_pad("sink"))

    def on_pad(_d, pad):
        name = pad.query_caps(None).get_structure(0).get_name()
        if name.startswith("video/") and "v" not in state:
            state["v"] = False
            chain(pad, "queue ! videoconvert ! video/x-raw,format=GRAY8 ! appsink name=out",
                  video)
        elif name.startswith("audio/"):
            chain(pad, "queue ! audioconvert ! audio/x-raw,format=S16LE,channels=1 ! "
                       "appsink name=out", audio, pad.get_name())
        elif name.startswith("text/"):
            chain(pad, "queue ! appsink name=out", text)
        else:
            fake = Gst.ElementFactory.make("fakesink")
            pipe.add(fake)
            fake.sync_state_with_parent()
            pad.link(fake.get_static_pad("sink"))
    dec.connect("pad-added", on_pad)
    # captions ride in the picture: parsebin's parser puts them out as meta
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(90 * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS, msg and msg.parse_error()
    return got["flashes"], got["beeps"], got["texts"]


def _sink(pipe):
    sink = Gst.ElementFactory.make("fakesink")
    sink.set_property("sync", False)
    sink.set_property("async", False)
    pipe.add(sink)
    sink.sync_state_with_parent()
    return sink


def _captions(path):
    """Caption packets (cc_data buffers) in the picture of a file."""
    pipe = Gst.parse_launch(f'filesrc location="{path}" ! parsebin name=p')
    count = [0]

    def on_pad(_p, pad):
        name = pad.query_caps(None).get_structure(0).get_name()
        if not name.startswith("video/"):
            pad.link(_sink(pipe).get_static_pad("sink"))
            return
        ex = Gst.ElementFactory.make("ccextractor")
        pipe.add(ex)
        ex.connect("pad-added", on_caption)
        ex.sync_state_with_parent()
        ex.link(_sink(pipe))
        pad.link(ex.get_static_pad("sink"))

    def on_caption(_e, cpad):
        if cpad.get_name() == "caption":
            cpad.link(_sink(pipe).get_static_pad("sink"))
            cpad.add_probe(Gst.PadProbeType.BUFFER,
                           lambda *_a: (count.__setitem__(0, count[0] + 1),
                                        Gst.PadProbeReturn.OK)[1])
    pipe.get_by_name("p").connect("pad-added", on_pad)
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(90 * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS, msg and msg.parse_error()
    return count[0]


def _offsets(flashes, beeps, what):
    """{sound: [beep minus flash, s]} for every flash."""
    assert len(flashes) >= 4, (what, flashes, beeps)
    assert beeps, (what, "no sound")
    out = {}
    for pad, onsets in beeps.items():
        offs = []
        for f in flashes:
            near = min(onsets, key=lambda b: abs(b - f)) if onsets else None
            assert near is not None and abs(near - f) < 1.0, (what, pad, f, onsets, flashes)
            offs.append(round(near - f, 3))
        out[pad] = offs
    return out


def _check_sync(flashes, beeps, source, what):
    """Every flash of the recording comes with the beep of every sound as
    it does in the source (where the encoders put them a few ms apart)."""
    want = sorted(d for offs in source.values() for d in offs)
    for pad, offs in _offsets(flashes, beeps, what).items():
        for d in offs:
            near = min(want, key=lambda w: abs(w - d))
            assert abs(d - near) < TOLERANCE, (what, pad, offs, source)


SYSTEMS = list(bk.SYSTEMS)


@pytest.mark.parametrize("subtitles", [True, False], ids=["subs", "nosubs"])
@pytest.mark.parametrize("fmt", ["TS", "MP4", "MKV"])
@pytest.mark.parametrize("system", SYSTEMS)
def test_recording(channels, tmp_path, system, fmt, subtitles):
    ch, data, source = channels(system)
    spec = bk.SYSTEMS[system]
    rec = _record(ch, data, fmt, tmp_path, subtitles)
    path = rec.path if rec.remux is None else type(rec.path)(rec.remux.path)
    what = (system, fmt, subtitles, path.name, rec.remux.gate.report()
            if rec.remux is not None and rec.remux.gate is not None else "")
    flashes, beeps, texts = _decode(path)
    _check_sync(flashes, beeps, source, what)
    # every sound (MP4 keeps one: lindvb.recformat.SINGLE_AUDIO)
    sounds = 1 if fmt == "MP4" else len(spec["audio"])
    assert len(beeps) == sounds, (what, list(beeps))
    if fmt == "TS":
        pids = bk.pids(path.read_bytes())
        for pid, on in ((bk.TELETEXT_PID, spec.get("teletext")),
                        (bk.DVBSUB_PID, spec.get("dvbsub")),
                        (bk.ARIB_PID, spec.get("arib"))):
            if on:
                assert (pid in pids) == subtitles, (what, hex(pid), pids)
    if fmt == "MKV" and spec.get("teletext"):
        if subtitles:
            assert any("Untertitel" in t for t in texts), (what, texts)
        else:
            assert texts == [], (what, texts)
    if spec.get("captions"):
        # captions are part of the picture: every format keeps them
        assert _captions(path) > 100, what
    if spec["video"] == "mpeg2" and fmt == "MP4":
        assert path.suffix == ".mkv", what         # MP4 holds no MPEG-2 video


def test_hevc_mpg_becomes_mkv(channels, tmp_path):
    """MPG holds no HEVC: the recording becomes MKV, with every sound."""
    ch, data, source = channels("dvb-hevc")
    rec = _record(ch, data, "MPG", tmp_path, False)
    path = type(rec.path)(rec.remux.path)
    assert path.suffix == ".mkv", path
    flashes, beeps, _texts = _decode(path)
    _check_sync(flashes, beeps, source, ("dvb-hevc", "MPG"))
    assert len(beeps) == 2, list(beeps)


@pytest.mark.parametrize("fmt", ["MP4", "MKV"])
@pytest.mark.parametrize("system", ["dvb-hd", "dvb-hevc"])
def test_preferred_language_not_first(channels, tmp_path, system, fmt):
    """The preferred language is the second track (AC-3, "eng"): the track
    the filter left out is still named in the PMT and must not take its
    place (MP4 came out without sound)."""
    ch, data, source = channels(system)
    rec = _record(ch, data, fmt, tmp_path, False, audio_mode="language", language="eng")
    path = type(rec.path)(rec.remux.path)
    flashes, beeps, _texts = _decode(path)
    _check_sync(flashes, beeps, source, (system, fmt, "eng"))
    assert len(beeps) == 1, list(beeps)
    caps = _audio_caps(path)
    assert caps == ["audio/x-ac3"], caps


def _audio_caps(path):
    pipe = Gst.parse_launch(f'filesrc location="{path}" ! parsebin name=p')
    names = []

    def on_pad(_p, pad):
        name = pad.query_caps(None).get_structure(0).get_name()
        if name.startswith("audio/"):
            names.append(name)
        pad.link(_sink(pipe).get_static_pad("sink"))
    pipe.get_by_name("p").connect("pad-added", on_pad)
    pipe.set_state(Gst.State.PLAYING)
    pipe.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    return names
