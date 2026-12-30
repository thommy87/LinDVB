"""gtk4paintablesink in the AppImage and the Snap (concept §10).

The packages that bring the element themselves use it unless switched off;
the system packages use it whenever it is installed. In those packages it
needs OpenGL, and when it fails while playing the rest of the session copies
the frames again (the appsink path every package has used so far).
"""

import time
import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

Gst.init(None)

try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gtk  # noqa: E402

    from lindvb import player as player_mod  # noqa: E402
except (ValueError, ImportError):
    pytest.skip("GTK 4 missing", allow_module_level=True)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(player_mod, "_gl_output_failed", False)
    monkeypatch.delenv(player_mod.VIDEO_OUTPUT_ENV, raising=False)
    for var in ("FLATPAK_ID", "SNAP", "APPIMAGE", "APPDIR"):
        monkeypatch.delenv(var, raising=False)
    if player_mod.compat.bundled():
        pytest.skip("runs inside a package")


def _with_element(monkeypatch, present=True):
    real = Gst.ElementFactory.find
    monkeypatch.setattr(player_mod.Gst.ElementFactory, "find", lambda name: (
        (object() if present else None) if name == "gtk4paintablesink" else real(name)))


@pytest.mark.parametrize("package", ["", "Flatpak"])
def test_system_packages_use_the_element_as_before(monkeypatch, package):
    _with_element(monkeypatch)
    if package:
        monkeypatch.setenv("FLATPAK_ID", "io.github.lindvb")
    assert player_mod.gtk4_sink_wanted({"video_output_gl": False}) is True


@pytest.mark.parametrize("env, var", [("APPIMAGE", "/x.AppImage"), ("SNAP", "/snap/lindvb/1")])
def test_appimage_and_snap_unless_switched_off(monkeypatch, env, var):
    _with_element(monkeypatch)
    monkeypatch.setenv(env, var)
    assert player_mod.gtk4_sink_wanted({}) is True                      # the default
    assert player_mod.gtk4_sink_wanted({"video_output_gl": False}) is False
    assert player_mod.gtk4_sink_wanted({"video_output_gl": True}) is True
    monkeypatch.setenv(player_mod.VIDEO_OUTPUT_ENV, "gl")
    assert player_mod.gtk4_sink_wanted({}) is True
    monkeypatch.setenv(player_mod.VIDEO_OUTPUT_ENV, "copy")
    assert player_mod.gtk4_sink_wanted({"video_output_gl": True}) is False


def test_never_without_the_element_or_after_it_failed(monkeypatch):
    _with_element(monkeypatch, present=False)
    assert player_mod.gtk4_sink_wanted({"video_output_gl": True}) is False
    _with_element(monkeypatch)
    player_mod.gl_output_failed()
    assert player_mod.gtk4_sink_wanted({"video_output_gl": True}) is False


def test_switched_off_copies_the_frames():
    if not Gtk.init_check():
        pytest.skip("no display")
    vb = player_mod.VideoBin(Gtk.Picture(), False)
    assert vb.kind == "copy" and not vb.guarded
    assert any(e.get_factory().get_name() == "appsink" for e in player_mod._sink_candidates(vb.sink)
               if e.get_factory() is not None)


def test_copying_a_frame_is_fast_with_gst_python_too(monkeypatch):
    """With gst-python, a mapped buffer's data is a memoryview, which
    GLib.Bytes.new() took 129 ms per 720p frame to read."""
    if not Gtk.init_check():
        pytest.skip("no display")
    vb = player_mod.VideoBin(Gtk.Picture(), False)
    frame = bytes(1280 * 720 * 4)
    caps = Gst.Caps.from_string("video/x-raw,format=RGBx,width=1280,height=720,framerate=50/1")
    sample = Gst.Sample.new(Gst.Buffer.new_wrapped(frame), caps, None, None)
    real_map = Gst.Buffer.map

    def map_as_memoryview(buf, flags):
        ok, info = real_map(buf, flags)
        return ok, types.SimpleNamespace(data=memoryview(bytes(info.data)), info=info)
    monkeypatch.setattr(Gst.Buffer, "map", map_as_memoryview)
    monkeypatch.setattr(Gst.Buffer, "unmap", lambda buf, mi: None)
    monkeypatch.setattr(player_mod.GLib, "idle_add", lambda *a: 0)
    sink = types.SimpleNamespace(emit=lambda sig: sample)
    t0 = time.perf_counter()
    for _ in range(10):
        vb._on_sample(sink)
    assert (time.perf_counter() - t0) / 10 < 0.02
    data, w, h, _stride = vb._pending
    assert (w, h) == (1280, 720) and data.get_size() == len(frame)


def _fake_gtk4(monkeypatch, gl_context):
    """gtk4paintablesink stand-in: an identity whose paintable has *gl-context*."""
    paintable = types.SimpleNamespace(
        find_property=lambda name: name == "gl-context",
        get_property=lambda name: gl_context)
    real_make = Gst.ElementFactory.make

    def make(factory, name=None):
        if factory != "gtk4paintablesink":
            return real_make(factory, name)
        el = real_make("fakesink", name)
        return types.SimpleNamespace(
            el=el, get_property=lambda prop: paintable if prop == "paintable" else None)
    monkeypatch.setattr(player_mod.Gst.ElementFactory, "make", make)


def test_without_opengl_copies_the_frames(monkeypatch):
    if not Gtk.init_check():
        pytest.skip("no display")
    monkeypatch.setenv("APPIMAGE", "/x.AppImage")
    _fake_gtk4(monkeypatch, None)
    vb = player_mod.VideoBin(Gtk.Picture(), True)
    assert vb.kind == "copy" and not vb.guarded


def test_the_guarded_sink_needs_a_gl_context(monkeypatch):
    if not Gtk.init_check():
        pytest.skip("no display")
    if Gst.ElementFactory.find("glsinkbin") is None:
        pytest.skip("glsinkbin missing")
    monkeypatch.setenv("APPIMAGE", "/x.AppImage")
    _fake_gtk4(monkeypatch, object())
    vb = player_mod.VideoBin.__new__(player_mod.VideoBin)
    vb.guarded = False
    sink = Gst.ElementFactory.make("gtk4paintablesink")
    assert vb._guarded_sink(sink) is sink and vb.guarded


def _error_from(el, dbg="some error"):
    return Gst.Message.new_error(el, GLib.Error("failed"), dbg)


def _video(guarded):
    sink = Gst.Bin.new("glsinkbin-like")
    inner = Gst.ElementFactory.make("fakesink", "inner")
    sink.add(inner)
    return types.SimpleNamespace(guarded=guarded, sink=sink, picture=None), inner


def test_errors_of_the_gl_output_are_recognised():
    video, inner = _video(True)
    other = Gst.ElementFactory.make("identity", "decoder")
    assert player_mod.gl_output_error(video, _error_from(inner), "x")
    assert player_mod.gl_output_error(video, _error_from(video.sink), "x")
    # a picture it refused shows as not-negotiated from upstream
    assert player_mod.gl_output_error(
        video, _error_from(other), "streaming stopped, reason not-negotiated (-4)")
    assert not player_mod.gl_output_error(video, _error_from(other), "x")
    video.guarded = False                  # the output every package had: unchanged
    assert not player_mod.gl_output_error(video, _error_from(inner), "x")


def test_player_falls_back_to_copying_once(monkeypatch):
    video, inner = _video(True)
    later = []
    monkeypatch.setattr(player_mod.GLib, "idle_add", lambda *a: later.append(a))
    made = []
    monkeypatch.setattr(player_mod, "VideoBin", lambda pic, gtk4: made.append(gtk4) or
                        types.SimpleNamespace(guarded=False, sink=None, picture=pic))
    stub = types.SimpleNamespace(video=video, _token=3, _video_error_token=-1,
                                 video_decoder=None,
                                 _video_fallback=lambda token: None)
    msg = _error_from(inner)
    assert player_mod.Player._video_output_failed(stub, msg, GLib.Error("x"), "x")
    assert made == [False] and stub._video_error_token == 3 and player_mod._gl_output_failed
    assert len(later) == 1 and later[0][1] == 3
    # more errors of the pipeline being replaced are swallowed, not reported
    assert player_mod.Player._video_output_failed(stub, msg, GLib.Error("x"), "x")
    assert len(later) == 1
    # the next pipeline (copying) reports its errors as before
    stub._token = 4
    assert not player_mod.Player._video_output_failed(stub, msg, GLib.Error("x"), "x")


def test_the_fallback_plays_on_and_says_so():
    calls = []
    stub = types.SimpleNamespace(_token=5, capture=None, uri="https://x/a.m3u8",
                                 restart=lambda: calls.append("restart"),
                                 emit=lambda *a: calls.append(a[0]))
    assert player_mod.Player._video_fallback(stub, 5) is False
    assert calls == ["restart", "notice"]
    calls.clear()
    player_mod.Player._video_fallback(stub, 4)         # another channel meanwhile
    assert calls == []


def test_the_real_element_shows_pictures_with_opengl(monkeypatch):
    """With the element built (packaging/build-gtk4sink.sh) and OpenGL: the
    guarded path is glsinkbin and the paintable gets the frames' size."""
    if Gst.ElementFactory.find("gtk4paintablesink") is None:
        pytest.skip("gtk4paintablesink is not installed")
    if not Gtk.init_check():
        pytest.skip("no display")
    monkeypatch.setenv("APPIMAGE", "/x.AppImage")
    picture = Gtk.Picture()
    vb = player_mod.VideoBin(picture, True)
    if not vb.guarded:
        pytest.skip("no OpenGL here")
    assert vb.kind == "gtk4paintablesink (OpenGL)"
    pipe = Gst.parse_launch("videotestsrc num-buffers=3 ! video/x-raw,width=160,height=120 "
                            "! identity name=last")
    pipe.add(vb.sink)
    pipe.get_by_name("last").link(vb.sink)
    pipe.set_state(Gst.State.PLAYING)
    paintable = picture.get_paintable()
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and paintable.get_intrinsic_width() <= 0:
        ctx.iteration(False)
        time.sleep(0.01)
    size = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
    pipe.set_state(Gst.State.NULL)
    assert size == (160, 120)


def test_self_check_shows_the_sample_through_it():
    """--self-check decodes its H.264 sample into the element with OpenGL
    (the AppImage has no videotestsrc); its CI requires the OK line."""
    if Gst.ElementFactory.find("gtk4paintablesink") is None:
        pytest.skip("gtk4paintablesink is not installed")
    if not Gtk.init_check():
        pytest.skip("no display")
    import io
    from lindvb import selfcheck
    out = io.StringIO()
    selfcheck.check_video_output(selfcheck.Report(out))
    if out.getvalue().startswith("WARN"):
        pytest.skip("no OpenGL here")
    assert out.getvalue().startswith(
        "OK    video output through the graphics card (gtk4paintablesink, OpenGL): 320x180"), \
        out.getvalue()


def test_the_analyser_names_the_video_output():
    """Alex could not tell from the analyser whether the switched-on output
    was used: the decoder (vah264dec) is the same either way."""
    assert player_mod.output_label("copy") == "frame by frame copied"
    assert player_mod.output_label("gtk4paintablesink (OpenGL)") == \
        "through the graphics card (gtk4paintablesink, OpenGL)"
    assert player_mod.output_label("gtk4paintablesink") == "gtk4paintablesink"


def test_the_player_sink_takes_frames_in_system_memory_only():
    """playbin asks the video sink alone which frames it takes while it picks
    the decoder. glsinkbin takes DMABuf, so vah264dec chose it on Intel, and
    the player's video filter, which hands on system memory, failed with
    not-negotiated. The player's sink takes system memory only."""
    if Gst.ElementFactory.find("glsinkbin") is None:
        pytest.skip("glsinkbin missing")
    glsink = Gst.ElementFactory.make("glsinkbin")
    glsink.set_property("sink", Gst.ElementFactory.make("fakesink"))
    wrapped = player_mod._system_memory_bin(glsink)
    caps = wrapped.get_static_pad("sink").query_caps(None)
    assert not caps.is_empty()
    for i in range(caps.get_size()):
        feats = caps.get_features(i)
        assert feats.is_any() is False and feats.contains("memory:SystemMemory"), caps.to_string()
    assert glsink in player_mod._sink_candidates(wrapped)



def test_a_damaged_picture_does_not_switch_the_output_off(monkeypatch):
    """A picture the graphics card could not decode (bad reception) cannot be
    uploaded: the frames are copied until the next channel only (log of
    30.12.: "vaSyncSurface: internal decoding error", then "Failed to upload
    buffer", and the output stayed off until the restart)."""
    if Gst.ElementFactory.find("gluploadelement") is None:
        pytest.skip("gluploadelement missing")
    monkeypatch.setattr(player_mod, "_gl_output_failed", False)
    monkeypatch.setattr(player_mod.GLib, "idle_add", lambda *a: later.append(a))
    monkeypatch.setattr(player_mod, "gtk4_sink_wanted", lambda _s: True)
    later, made = [], []
    monkeypatch.setattr(player_mod, "VideoBin", lambda pic, gtk4, **_k: made.append(gtk4) or
                        types.SimpleNamespace(guarded=gtk4, sink=None, picture=pic))
    upload = Gst.ElementFactory.make("gluploadelement")
    dbg = "gstgluploadelement.c(313): gst_gl_upload_element_prepare_output_buffer ():"
    video = types.SimpleNamespace(guarded=True, sink=upload, picture=None)
    stub = types.SimpleNamespace(
        video=video, _token=3, _video_error_token=-1, video_decoder=("vah265dec", "vaapi"),
        settings={}, _video_fallback=None, _teardown=lambda: None, emit=lambda *_a: None,
        _cancel_reconnect=lambda: None, _reset_metadata=lambda: None, _copy_until_stop=False)
    fail = player_mod.Player._video_output_failed
    assert fail(stub, _error_from(upload, dbg), GLib.Error("x"), dbg)
    assert made == [False] and not player_mod._gl_output_failed and len(later) == 1
    player_mod.Player.stop(stub)                       # the next channel
    assert made == [False, True] and stub.video.guarded and not stub._copy_until_stop
    # decoded by the processor: the graphics card's output itself failed
    stub.video, stub._video_error_token, stub.video_decoder = video, -1, ("avdec_h265", "software")
    assert fail(stub, _error_from(upload, dbg), GLib.Error("x"), dbg)
    assert player_mod._gl_output_failed
