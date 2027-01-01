"""Hardware video decoding: decoder ranking after the setting, fallback, detection."""

import pytest

from lindvb import hwaccel
from lindvb.hwaccel import RANK_HW_TOP, RANK_NONE, RANK_PRIMARY

DECODERS = [
    ("avdec_h264", "software", RANK_PRIMARY),
    ("mpeg2dec", "software", RANK_PRIMARY - 1),
    ("vah264dec", "vaapi", RANK_NONE),
    ("nvh264sldec", "nvdec", RANK_PRIMARY + 1),
    ("nvh264dec", "nvdec", RANK_PRIMARY),
    ("vulkanh264dec", "vulkan", RANK_NONE),
    ("v4l2slh264dec", "v4l2", RANK_PRIMARY + 1),
    ("vaapih264dec", "legacy", RANK_PRIMARY),
]


def test_klass_and_plugin():
    assert hwaccel.is_video_decoder("Codec/Decoder/Video/Hardware")
    assert hwaccel.is_video_decoder("Codec/Decoder/Video")
    assert not hwaccel.is_video_decoder("Codec/Decoder/Audio")
    assert not hwaccel.is_video_decoder("Filter/Effect/Video/Deinterlace")
    assert hwaccel.backend_of("va") == "vaapi"
    assert hwaccel.backend_of("nvcodec") == "nvdec"
    assert hwaccel.backend_of("libav") == "software"
    assert hwaccel.backend_of(None) == "software"


def test_auto_order_and_fallback():
    assert hwaccel.order("auto") == ("vaapi", "nvdec", "v4l2")
    assert hwaccel.order("bogus") == ("vaapi", "nvdec", "v4l2")
    assert hwaccel.order("auto", {"vaapi"}) == ("nvdec", "v4l2")
    assert hwaccel.order("vulkan") == ("vulkan",)
    assert hwaccel.order("nvdec", {"nvdec"}) == ()
    assert hwaccel.order("software") == ()


def test_auto_puts_gpu_above_software():
    r = hwaccel.ranks(DECODERS, "auto")
    assert r["avdec_h264"] == RANK_PRIMARY and r["mpeg2dec"] == RANK_PRIMARY - 1
    assert r["vah264dec"] > r["nvh264sldec"] > r["nvh264dec"] > r["v4l2slh264dec"] > RANK_PRIMARY
    assert r["vah264dec"] == RANK_HW_TOP
    # Vulkan Video only when chosen; the old gstreamer-vaapi never
    assert r["vulkanh264dec"] == RANK_NONE and r["vaapih264dec"] == RANK_NONE


def test_failed_interface_drops_out():
    r = hwaccel.ranks(DECODERS, "auto", {"vaapi"})
    assert r["vah264dec"] == RANK_NONE
    assert r["nvh264sldec"] > RANK_PRIMARY


def test_interface_whose_plugin_no_longer_loads_is_broken():
    # after an NVIDIA driver update without a restart the registry still
    # lists nvh264dec, but the plugin no longer makes it
    found = [(n, b) for n, b, _r in DECODERS]
    working, broken = hwaccel.usable(found, lambda f: not f.startswith("nv"))
    assert working == ["vaapi", "vulkan", "v4l2"] and broken == ["nvdec"]
    # one decoder of the interface that loads is enough
    working, broken = hwaccel.usable(found, lambda f: f != "nvh264sldec")
    assert "nvdec" in working and broken == []
    assert hwaccel.usable([("avdec_h264", "software"), ("vaapih264dec", "legacy")],
                          lambda f: False) == ([], [])


def test_broken_interface_is_switched_off(monkeypatch):
    monkeypatch.setattr(hwaccel, "_available", None)
    monkeypatch.setattr(hwaccel, "_disabled", set())
    monkeypatch.setattr(hwaccel, "_broken", set())
    monkeypatch.setattr(hwaccel, "_decoder_factories",
                        lambda: iter([("nvh264dec", "nvdec"), ("avdec_h264", "software")]))
    monkeypatch.setattr(hwaccel, "_loads", lambda f: False)
    assert hwaccel.available() == []
    assert hwaccel.disabled() == {"nvdec"}
    assert hwaccel.preferred("nvdec", hwaccel.available()) is None
    assert hwaccel.preferred("auto", ["nvdec"]) is None
    assert hwaccel.broken() == {"nvdec"}


def test_preferences_show_software_while_no_gpu_works(monkeypatch):
    monkeypatch.setattr(hwaccel, "_available", ["vaapi"])
    monkeypatch.setattr(hwaccel, "_broken", {"nvdec"})
    monkeypatch.setattr(hwaccel, "_disabled", {"nvdec"})
    assert hwaccel.shown_mode("nvdec") == "software"
    assert hwaccel.shown_mode("auto") == "auto"            # VA-API still decodes
    assert hwaccel.shown_mode("vaapi") == "vaapi"
    assert hwaccel.shown_mode("vulkan") == "vulkan"        # not on this machine: untouched
    assert hwaccel.shown_mode("software") == "software"
    monkeypatch.setattr(hwaccel, "_available", [])
    assert hwaccel.shown_mode("auto") == "software"


def test_manual_choice_and_software():
    r = hwaccel.ranks(DECODERS, "vulkan")
    assert r["vulkanh264dec"] > RANK_PRIMARY
    assert all(r[n] == RANK_NONE for n in ("vah264dec", "nvh264dec", "v4l2slh264dec"))
    r = hwaccel.ranks(DECODERS, "software")
    assert all(r[n] == RANK_NONE for n, b, _r in DECODERS if b != "software")
    assert r["avdec_h264"] == RANK_PRIMARY


def test_describe():
    assert hwaccel.describe(("vah264dec", "vaapi")) == "vah264dec (VA-API)"
    assert hwaccel.describe(None) == ""


class _Factory:
    def __init__(self, plugin, klass="Codec/Decoder/Video/Hardware", name="x"):
        self.plugin, self.klass, self.name = plugin, klass, name

    def get_plugin_name(self):
        return self.plugin

    def get_metadata(self, _key):
        return self.klass

    def get_name(self):
        return self.name


class _Element:
    def __init__(self, factory, parent=None):
        self.factory, self.parent = factory, parent

    def get_factory(self):
        return self.factory

    def get_parent(self):
        return self.parent


def test_failed_backend_walks_up_to_the_gpu_element():
    dec = _Element(_Factory("va", name="vah264dec"))
    child = _Element(None, parent=dec)
    assert hwaccel.failed_backend(child) == "vaapi"
    deint = _Element(_Factory("va", "Filter/Effect/Video/Deinterlace", "vadeinterlace"))
    assert hwaccel.failed_backend(deint) == "vaapi"
    assert hwaccel.failed_backend(_Element(_Factory("libav", "Codec/Decoder/Video"))) is None
    assert hwaccel.failed_backend(_Element(_Factory("vaapi"))) is None    # legacy
    assert hwaccel.failed_backend(None) is None
    assert hwaccel.factory_backend(dec) == ("vah264dec", "vaapi")
    assert hwaccel.factory_backend(deint) is None


def test_apply_on_the_real_registry():
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    soft = Gst.ElementFactory.find("avdec_h264")
    vk = Gst.ElementFactory.find("vulkanh264dec")
    soft_rank = soft.get_rank() if soft else None
    try:
        hwaccel.apply("software")
        if vk is not None:
            assert vk.get_rank() == RANK_NONE
            hwaccel.apply("vulkan")
            assert vk.get_rank() > RANK_PRIMARY
        hwaccel.apply("auto")
        if vk is not None:
            assert vk.get_rank() == RANK_NONE
        if soft is not None:
            assert soft.get_rank() == soft_rank
        assert set(hwaccel.available()) <= {"vaapi", "nvdec", "vulkan", "v4l2"}
        deint = hwaccel.make_deinterlacer(None)
        if Gst.ElementFactory.find("deinterlace"):
            assert deint.get_factory().get_name() == "deinterlace"
        # NVDEC: its CUDA frames go to system memory before the deinterlacer
        assert hwaccel.make_download("vaapi") is None and hwaccel.make_download(None) is None
        if Gst.ElementFactory.find("cudadownload"):
            down = hwaccel.make_download("nvdec")
            names = [down.get_child_by_index(i).get_factory().get_name()
                     for i in range(down.get_children_count())]
            assert sorted(names) == ["capsfilter", "cudadownload"]
    finally:
        hwaccel.apply("auto")


@pytest.mark.parametrize("size,method", [((720, 576), "yadif"), ((1920, 1080), "linear")])
def test_sd_gets_the_better_deinterlacing(size, method):
    """GStreamer's default shows half of the lines at a time: round logos in
    576i had steps. In HD YADIF would take much more processor time."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    if not Gst.ElementFactory.find("deinterlace") or not Gst.ElementFactory.find("videotestsrc"):
        pytest.skip("no deinterlace or videotestsrc")
    pipe = Gst.Pipeline.new(None)
    src = Gst.parse_bin_from_description(
        "videotestsrc num-buffers=10 ! capsfilter caps=\"video/x-raw,format=NV12,"
        f"framerate=25/1,interlace-mode=interleaved,width={size[0]},height={size[1]}\"", True)
    deint = hwaccel.make_deinterlacer(None)
    sink = Gst.ElementFactory.make("fakesink")
    for e in (src, deint, sink):
        pipe.add(e)
    assert src.link(deint) and deint.link(sink)
    try:
        pipe.set_state(Gst.State.PLAYING)
        msg = pipe.get_bus().timed_pop_filtered(
            10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        assert msg is not None and msg.type == Gst.MessageType.EOS
        assert deint.get_property("method").value_nick == method
        caps = deint.get_static_pad("src").get_current_caps()
        if caps is not None:
            assert caps.get_structure(0).get_fraction("framerate")[1:] == (50, 1)
    finally:
        pipe.set_state(Gst.State.NULL)


def _through_edge_trim(mode, height):
    """Twelve times the same picture with a black line at both edges, through the
    deinterlacer and EdgeTrim: (rows of each picture, caps, trim)."""
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    if not all(Gst.ElementFactory.find(f) for f in
               ("deinterlace", "videocrop", "capssetter", "appsrc", "appsink")):
        pytest.skip("GStreamer elements missing")
    width = 64
    pipe = Gst.Pipeline.new(None)
    src, sink = Gst.ElementFactory.make("appsrc"), Gst.ElementFactory.make("appsink")
    src.set_property("format", Gst.Format.TIME)
    src.set_property("caps", Gst.Caps.from_string(
        f"video/x-raw,format=I420,width={width},height={height},framerate=25/1,"
        f"pixel-aspect-ratio=64/45,interlace-mode={mode}"
        + (",field-order=top-field-first" if mode == "interleaved" else "")))
    sink.set_property("sync", False)
    deint, trim = hwaccel.make_deinterlacer(None), hwaccel.EdgeTrim()
    trim.watch(deint)
    for e in (src, deint, trim.element, sink):
        pipe.add(e)
    assert src.link(deint) and deint.link(trim.element) and trim.element.link(sink)
    picture = (bytes(width) + bytes([200]) * width * (height - 2) + bytes(width)
               + bytes([128]) * (width * height // 2))
    pictures, caps = [], None
    try:
        pipe.set_state(Gst.State.PLAYING)
        for i in range(12):
            buf = Gst.Buffer.new_wrapped(picture)
            buf.pts, buf.duration = i * 40 * Gst.MSECOND, 40 * Gst.MSECOND
            src.emit("push-buffer", buf)
        src.emit("end-of-stream")
        while (sample := sink.emit("try-pull-sample", 5 * Gst.SECOND)) is not None:
            caps = sample.get_caps().get_structure(0)
            data = sample.get_buffer().extract_dup(0, sample.get_buffer().get_size())
            rows = caps.get_int("height")[1]            # the brightness only
            pictures.append([data[i * width:(i + 1) * width] for i in range(rows)])
    finally:
        pipe.set_state(Gst.State.NULL)
    assert len(pictures) >= 12
    return pictures, caps, trim


@pytest.mark.parametrize("height", [576, 1080])
def test_edges_of_a_deinterlaced_picture_stand_still(height):
    """The outermost lines jumped up and down with every field."""
    pictures, caps, trim = _through_edge_trim("interleaved", height)
    assert caps.get_int("height")[1] == height - 4 and trim.height == height
    for rows in pictures[4:-4]:
        assert rows[0] == rows[1] == rows[-1] == rows[height // 2]
    # the picture keeps its shape: height times 45/64 before and after
    _ok, n, d = caps.get_fraction("pixel-aspect-ratio")
    assert n * height * 45 == d * (height - 4) * 64


def test_progressive_pictures_keep_all_lines():
    pictures, caps, trim = _through_edge_trim("progressive", 576)
    assert caps.get_int("height")[1] == 576 and trim.height is None
    assert caps.get_fraction("pixel-aspect-ratio")[1:] == (64, 45)
    assert not any(pictures[5][0]) and not any(pictures[5][-1])


# The stream of HotBird 4K1: HEVC 10 bit in 2160p, which NVDEC hands out as
# P010. "deinterlace" lets it pass untouched, but none of its methods can
# work on it, and setting "method" then aborts the whole program.
_TEN_BIT_SCRIPT = r"""
import sys
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
from lindvb import hwaccel
Gst.init(None)
if not all(Gst.ElementFactory.find(f) for f in ("deinterlace", "appsrc", "fakesink")):
    print("SKIP")
    sys.exit(0)
pipe = Gst.Pipeline.new(None)
src = Gst.ElementFactory.make("appsrc")
src.set_property("format", Gst.Format.TIME)
deint = hwaccel.follow_picture_size(Gst.ElementFactory.make("deinterlace"))
sink = Gst.ElementFactory.make("fakesink")
for e in (src, deint, sink):
    pipe.add(e)
assert src.link(deint) and deint.link(sink)
pipe.set_state(Gst.State.PLAYING)
w, h = int(sys.argv[1]), int(sys.argv[2])
size = w * h * 3              # P010: 2 bytes a pixel, chroma half of that
for i, rate in enumerate((25, 50, 25)):   # each new caps is a new caps event
    src.set_property("caps", Gst.Caps.from_string(
        f"video/x-raw,format=P010_10LE,width={w},height={h},"
        f"framerate={rate}/1,interlace-mode=progressive"))
    buf = Gst.Buffer.new_allocate(None, size, None)
    buf.pts = i * Gst.SECOND // 25
    buf.duration = Gst.SECOND // 25
    assert src.emit("push-buffer", buf) == Gst.FlowReturn.OK
src.emit("end-of-stream")
msg = pipe.get_bus().timed_pop_filtered(
    10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
pipe.set_state(Gst.State.NULL)
print("EOS" if msg is not None and msg.type == Gst.MessageType.EOS else "NO EOS")
"""


@pytest.mark.parametrize("size", [(3840, 2160), (720, 576)])
def test_ten_bit_video_does_not_abort(size):
    """Each new caps of a format no deinterlace method handles (P010 from
    NVDEC) must not make GStreamer's deinterlacer assert and abort LinDVB."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    pytest.importorskip("gi")
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ, PYTHONPATH=str(root))
    run = subprocess.run([sys.executable, "-c", _TEN_BIT_SCRIPT, str(size[0]), str(size[1])],
                         env=env, capture_output=True, text=True, timeout=60)
    if run.stdout.strip() == "SKIP":
        pytest.skip("no deinterlace, appsrc or fakesink")
    assert run.returncode == 0, run.stderr[-2000:]
    assert run.stdout.strip() == "EOS", run.stderr[-2000:]
