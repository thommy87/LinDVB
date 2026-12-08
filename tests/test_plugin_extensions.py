"""Plugin API 1.1: API version, stream observers, stream filters, playback
effects and plugin GPU shaders (docs/PLUGIN_DEVELOPMENT.md)."""

import os
import sys
import textwrap
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["LINDVB_NO_BUNDLED_PLUGINS"] = "1"

from lindvb import plugins as plugins_mod  # noqa: E402
from lindvb.plugins import API_VERSION, PluginManager  # noqa: E402

EXAMPLES = ROOT / "plugins" / "examples"
NULL_PID = 0x1FFF


def _packet(pid, cc=0, fill=0):
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x10 | cc]) + bytes([fill]) * 184


def _pids(data):
    return [((data[o + 1] & 0x1F) << 8) | data[o + 2] for o in range(0, len(data), 188)]


def _manager(tmp_path, monkeypatch, source, settings=None):
    d = tmp_path / "plugins"
    d.mkdir(exist_ok=True)
    (d / "p.py").write_text(textwrap.dedent(source))
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(d))
    logs = []
    mgr = PluginManager({} if settings is None else settings, log=logs.append)
    mgr.load_all()
    return mgr, logs


# -- API version --------------------------------------------------------------------

def test_api_version_and_min_api(tmp_path, monkeypatch):
    mgr, _ = _manager(tmp_path, monkeypatch, f'''
        MIN_API = {API_VERSION}
        seen = []
        def register(api):
            seen.append(api.version)
    ''')
    assert not mgr.failed
    assert mgr.plugins[0].module.seen == [API_VERSION] and API_VERSION >= (1, 1)


def test_too_new_min_api_is_not_loaded(tmp_path, monkeypatch):
    mgr, logs = _manager(tmp_path, monkeypatch, '''
        MIN_API = (99, 0)
        def register(api):
            raise AssertionError("must not be called")
    ''')
    assert not mgr.plugins
    assert "needs plugin API 99.0" in mgr.failed["p"]


# -- stream observers ---------------------------------------------------------------

class Recorder:
    def __init__(self, fail=False):
        self.data, self.closed, self.fail = b"", False, fail

    def feed(self, data):
        if self.fail:
            raise RuntimeError("boom")
        self.data += data

    def close(self):
        self.closed = True


def test_observer_gets_whole_packets_and_only_its_pids(tmp_path, monkeypatch):
    mgr, _ = _manager(tmp_path, monkeypatch, "def register(api): pass")
    rec, only = Recorder(), Recorder()
    mgr.stream_observers += [("P", "all", lambda ch: rec, None),
                             ("P", "video", lambda ch: only, frozenset({100})),
                             ("P", "none", lambda ch: None, None)]
    taps = mgr.make_stream_observers(types.SimpleNamespace(name="x"))
    assert len(taps) == 2
    stream = b"\x00\x01" + _packet(100) + _packet(0) + _packet(100, 1) + _packet(NULL_PID)
    for i in range(0, len(stream), 100):            # buffers cut anywhere
        for tap in taps:
            tap(stream[i:i + 100])
    assert _pids(rec.data) == [100, 0, 100, NULL_PID]
    assert rec.data == stream[2:]
    assert _pids(only.data) == [100, 100]
    for tap in taps:
        tap.close()
    assert rec.closed and only.closed


def test_failing_observer_is_detached_and_reported(tmp_path, monkeypatch):
    mgr, logs = _manager(tmp_path, monkeypatch, "def register(api): pass")
    bad = Recorder(fail=True)
    mgr.stream_observers.append(("Bad plugin", "obs", lambda ch: bad, None))
    (tap,) = mgr.make_stream_observers(None)
    tap(_packet(1))
    assert tap.dead and "boom" in mgr.runtime_errors["Bad plugin"]
    tap(_packet(1))                                 # no second call
    mgr.stream_observers.append(("Worse", "obs", lambda ch: 1 / 0, None))
    assert len(mgr.make_stream_observers(None)) == 1
    assert "division" in mgr.runtime_errors["Worse"]


# -- stream filters -----------------------------------------------------------------

class DropPid:
    def __init__(self, pid, log=None):
        self.pid, self.log, self.closed = pid, log, False

    def process(self, packet):
        if self.log is not None:
            self.log.append(self.pid)
        return False if ((packet[1] & 0x1F) << 8 | packet[2]) == self.pid else None

    def close(self):
        self.closed = True


class Stamp:
    def process(self, packet):
        packet[187] = 0xAB
        return True


def test_filters_are_made_in_order_and_can_be_switched_off(tmp_path, monkeypatch):
    settings = {}
    mgr, _ = _manager(tmp_path, monkeypatch, '''
        def register(api):
            api.add_stream_filter("late", lambda ch, s: ("late", ch), order=900)
            api.add_stream_filter("early", lambda ch, s: ("early", ch), order=10)
            api.add_stream_filter("nothing", lambda ch, s: None)
    ''', settings)
    slots = mgr.make_stream_filters("CH", settings)
    assert [s.filter for s in slots] == [("early", "CH"), ("late", "CH")]
    mgr.set_stream_filter_enabled("early", False)
    assert settings["stream_filters_off"] == ["early"]
    assert [s.name for s in mgr.make_stream_filters("CH", settings)] == ["late"]
    mgr.set_stream_filter_enabled("early", True)
    assert settings["stream_filters_off"] == []


def _stand_in(ca=None, filters=()):
    """The parts of a Capture its CA probe uses (as in test_ca_pipeline)."""
    from lindvb.tuner import Capture
    c = types.SimpleNamespace(ca=ca, _filters=list(filters), _pmt_pid=0x1fff, _pat_asm=None,
                              _pmt_asm=None, channel=types.SimpleNamespace(sid=1),
                              _ca_pushing=False)
    c._process_ts = types.MethodType(Capture._process_ts, c)
    c._sync_offsets = Capture._sync_offsets
    return c


def _slot(mgr, flt, name="f"):
    return plugins_mod.FilterSlot(mgr, "P", name, flt)


def test_process_ts_unchanged_returns_none():
    pytest.importorskip("gi")
    c = _stand_in(filters=[_slot(None, DropPid(999))])
    assert c._process_ts(bytearray(_packet(1) + _packet(2))) is None


def test_process_ts_drops_and_changes_packets():
    pytest.importorskip("gi")
    order = []
    c = _stand_in(filters=[_slot(None, DropPid(NULL_PID, order)), _slot(None, Stamp())])
    data = bytearray(_packet(1) + _packet(NULL_PID) + _packet(2))
    out = c._process_ts(data)
    assert _pids(out) == [1, 2] and out[187] == 0xAB and out[375] == 0xAB
    assert order == [NULL_PID] * 3                  # the dropped packet skipped the rest
    everything = _stand_in(filters=[_slot(None, DropPid(NULL_PID))])
    assert everything._process_ts(bytearray(_packet(NULL_PID) * 3)) == b""


def test_process_ts_unaligned_buffer():
    pytest.importorskip("gi")
    c = _stand_in(filters=[_slot(None, DropPid(NULL_PID))])
    out = c._process_ts(bytearray(b"\x11\x22" + _packet(5) + _packet(NULL_PID) + _packet(6)))
    assert _pids(out) == [5, 6]


class ClearCA:
    """Clears the scrambling bits (stand-in for a softcam)."""
    def __init__(self):
        self.seen = 0

    def process_packet(self, packet):
        if not packet[3] & 0xC0:
            return False
        self.seen += 1
        packet[3] &= 0x3F
        return True


def test_filters_see_the_descrambled_packets():
    pytest.importorskip("gi")
    seen = []

    class Look:
        def process(self, packet):
            seen.append(packet[3] & 0xC0)

    ca = ClearCA()
    c = _stand_in(ca=ca, filters=[_slot(None, Look())])
    scrambled = bytearray(_packet(7))
    scrambled[3] |= 0x80
    out = c._process_ts(bytearray(_packet(6)) + scrambled)
    assert ca.seen == 1 and seen == [0, 0] and out[188 + 3] & 0xC0 == 0


def test_failing_filter_is_switched_off_for_the_capture(tmp_path, monkeypatch):
    pytest.importorskip("gi")
    mgr, _ = _manager(tmp_path, monkeypatch, "def register(api): pass")

    class Bad:
        calls = 0

        def process(self, packet):
            Bad.calls += 1
            raise ValueError("bad filter")

    c = _stand_in(filters=[_slot(mgr, Bad(), "bad")])
    assert c._process_ts(bytearray(_packet(1) * 3)) is None
    assert Bad.calls == 1 and "bad filter" in mgr.runtime_errors["P"]


# -- in a real capture ----------------------------------------------------------------

def _gst():
    try:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
    except (ImportError, ValueError):
        pytest.skip("no GStreamer")
    Gst.init(None)
    for name in ("tsparse", "mpegtsmux", "lamemp3enc", "clocksync"):
        if Gst.ElementFactory.find(name) is None:
            pytest.skip(f"no {name}")
    return Gst


def _ts_with_nulls(Gst, path):
    p = Gst.parse_launch(
        "audiotestsrc num-buffers=40 ! audioconvert ! lamemp3enc ! mpegaudioparse ! "
        f"mpegtsmux bitrate=1000000 ! filesink location={path}")
    p.set_state(Gst.State.PLAYING)
    msg = p.get_bus().timed_pop_filtered(10 * Gst.SECOND,
                                         Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS
    return path.read_bytes()


def _capture_output(tmp_path, monkeypatch, plugins):
    """Run the test stream through a real Capture (LINDVB_TEST_TS); returns
    (what it wrote to its buffer, the capture after destroy)."""
    import time
    from gi.repository import GLib
    from lindvb import timeshift, tuner
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    monkeypatch.setattr(timeshift, "_meminfo", lambda: (16000, 15000))
    monkeypatch.setenv("LINDVB_TEST_TS", str(tmp_path / "in.ts"))
    s = dict(DEFAULTS, timeshift_dir=str(tmp_path / "ts"), timeshift_mode="disk")
    ch = Channel("Test", delsys="dvb-t2", frequency=538000, sid=1, pmt_pid=0x20)
    cap = tuner.Capture(ch, 0, 0, s, plugins=plugins)
    cap.start()
    ctx = GLib.MainContext.default()
    last, still, deadline = -1, 0, time.monotonic() + 15
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.05)
        size = sum(p.stat().st_size for p in cap.store.dir.glob("seg*.ts"))
        still = still + 1 if size == last and size > 0 else 0
        last = size
        if still > 30:                              # 1.5 s without growth: the file is done
            break
    out = b"".join(p.read_bytes() for p in sorted(cap.store.dir.glob("seg*.ts")))
    descr = cap.pipeline.get_by_name("descramble")
    cap.destroy()
    return out, descr


def test_capture_without_plugins_is_unchanged(tmp_path, monkeypatch):
    Gst = _gst()
    data = _ts_with_nulls(Gst, tmp_path / "in.ts")
    mgr = PluginManager({}, log=lambda m: None)     # no plugins at all
    out, descr = _capture_output(tmp_path, monkeypatch, mgr)
    assert descr is None                            # the pipeline is the one of 0.24
    assert out == data


def test_capture_runs_example_filter_and_observer(tmp_path, monkeypatch):
    Gst = _gst()
    data = _ts_with_nulls(Gst, tmp_path / "in.ts")
    assert NULL_PID in _pids(data)
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(EXAMPLES))
    mgr = PluginManager({}, log=lambda m: None)
    mgr.load_all()
    assert not mgr.failed
    ts_monitor = next(p.module for p in mgr.plugins if p.module_name == "ts_monitor")
    ts_monitor._counters.clear()
    out, descr = _capture_output(tmp_path, monkeypatch, mgr)
    assert descr is not None
    expected = b"".join(data[o:o + 188] for o in range(0, len(data), 188)
                        if _pids(data[o:o + 188]) != [NULL_PID])
    assert out == expected                          # only the null packets are gone
    (counter,) = ts_monitor._counters
    assert NULL_PID not in counter.packets          # observers see the filtered stream
    assert sum(counter.packets.values()) == len(out) // 188
    assert not mgr.runtime_errors


# -- playback effects -------------------------------------------------------------------

def test_effects_switch_on_and_off(tmp_path, monkeypatch):
    settings = {}
    mgr, _ = _manager(tmp_path, monkeypatch, '''
        def register(api):
            api.add_audio_filter("Loud", lambda: "loud-element")
            api.add_video_filter("Grey", lambda: "grey-element")
            api.add_video_filter("Broken", lambda: None)
    ''', settings)
    assert mgr.make_effects("audio") == [] and mgr.make_effects("video") == []
    mgr.set_effect_enabled("audio", "Loud", True)
    mgr.set_effect_enabled("video", "Broken", True)
    assert settings["audio_effects_on"] == ["Loud"]
    assert mgr.make_effects("audio") == ["loud-element"]
    assert mgr.make_effects("video") == [] and "no element" in mgr.runtime_errors["p"]
    mgr.set_effect_enabled("audio", "Loud", False)
    assert mgr.make_effects("audio") == []


def _player(Gst, effects):
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    if not Gtk.init_check():
        pytest.skip("no display")
    from lindvb.config import DEFAULTS
    from lindvb.player import Player
    settings = dict(DEFAULTS, deinterlace=False, video_decoder="software")
    player = Player(Gtk.Picture(), settings)
    player.effects = effects
    return player


def _elements(bin_):
    """The factory names of all elements in a bin, nested bins included."""
    out = []
    if bin_ is None:
        return out
    it = bin_.iterate_recurse()
    while True:
        ok, element = it.next()
        if ok != 1:                      # Gst.IteratorResult.OK
            return out
        if element.get_factory() is not None:
            out.append(element.get_factory().get_name())


def test_player_puts_switched_on_effects_into_its_filters(tmp_path, monkeypatch):
    Gst = _gst()
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(EXAMPLES))
    mgr = PluginManager({}, log=lambda m: None)
    mgr.load_all()
    player = _player(Gst, mgr)
    pb = player._build()
    base_audio = _elements(pb.get_property("audio-filter"))
    base_video = _elements(pb.get_property("video-filter"))
    assert "audiodynamic" not in base_audio            # effects start switched off
    player._teardown()
    mgr.set_effect_enabled("audio", "Night mode", True)
    mgr.set_effect_enabled("video", "Black and white", True)
    pb = player._build()
    audio = _elements(pb.get_property("audio-filter"))
    video = _elements(pb.get_property("video-filter"))
    assert audio.count("audiodynamic") == 1 and len(audio) == len(base_audio) + 2
    assert video.count("videobalance") == base_video.count("videobalance") + 1
    player._teardown()


def test_player_plays_a_file_with_effects(tmp_path, monkeypatch):
    Gst = _gst()
    if Gst.ElementFactory.find("matroskamux") is None:
        pytest.skip("no matroskamux")
    import time
    from gi.repository import GLib
    path = tmp_path / "av.mkv"
    p = Gst.parse_launch(
        "videotestsrc num-buffers=60 ! video/x-raw,width=160,height=120,framerate=25/1 ! "
        "theoraenc ! mux. audiotestsrc num-buffers=120 ! audioconvert ! vorbisenc ! mux. "
        f"matroskamux name=mux ! filesink location={path}")
    if p is None or Gst.ElementFactory.find("theoraenc") is None:
        pytest.skip("no theora")
    p.set_state(Gst.State.PLAYING)
    msg = p.get_bus().timed_pop_filtered(20 * Gst.SECOND,
                                         Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    assert msg.type == Gst.MessageType.EOS
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(EXAMPLES))
    mgr = PluginManager({}, log=lambda m: None)
    mgr.load_all()
    mgr.set_effect_enabled("audio", "Night mode", True)
    mgr.set_effect_enabled("video", "Black and white", True)
    player = _player(Gst, mgr)
    errors, states = [], []
    player.connect("error", lambda _p, m: errors.append(m))
    player.connect("state", lambda _p, s: states.append(s))
    player.play_uri(path.as_uri())
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not errors:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.02)
        ok, pos = player.playbin.query_position(Gst.Format.TIME)
        if ok and pos > Gst.SECOND:
            break
    try:
        assert not errors, errors
        assert ok and pos > Gst.SECOND, states
        assert "audiodynamic" in _elements(player.playbin.get_property("audio-filter"))
    finally:
        player.stop()


# -- GPU shaders ------------------------------------------------------------------------

def test_renderer_class_for_plugin_shaders():
    pytest.importorskip("cairo")
    from lindvb import visuals
    from lindvb.ui.gpuvisuals import RENDERERS, ShaderRenderer, renderer_class

    class Plain(visuals.Style):
        pass

    class Shaded(visuals.Style):
        shader = "void main() { fragColor = vec4(1.0); }"

    assert renderer_class(Plain()) is None
    s = Shaded()
    assert renderer_class(s) is ShaderRenderer
    s.shader_failed = True
    assert renderer_class(s) is None
    for cls, renderer in RENDERERS.items():           # the built-in ones are untouched
        assert renderer_class(cls.__new__(cls)) is renderer


def test_plugin_shader_draws_on_the_gpu_and_a_broken_one_falls_back(tmp_path):
    """Needs a display with OpenGL 3.3 / GLES 3.0 (Mesa llvmpipe under Xvfb does)."""
    pytest.importorskip("cairo")
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    if not Gtk.init_check():
        pytest.skip("no display")
    import time
    from lindvb import audioviz, visuals
    from lindvb.ui.visualizer import VisualizerArea
    sys.path.insert(0, str(EXAMPLES))
    try:
        import ring_spectrum
    finally:
        sys.path.remove(str(EXAMPLES))
    ring = ring_spectrum._style_class()
    broken_cls = type("Broken", (ring,), {"shader": "void main() { not glsl }"})
    win = Gtk.Window(default_width=320, default_height=200)
    area = VisualizerArea(audioviz.AudioAnalysis())
    win.set_child(area)
    win.present()
    ctx = GLib.MainContext.default()

    def run(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            while ctx.pending():
                ctx.iteration(False)
            time.sleep(0.01)

    try:
        area.set_style(visuals.Blank())
        run(1.0)
        if area._ctx is None:
            pytest.skip(f"no OpenGL: {area.gpu_error}")
        style = ring()
        area.set_style(style)
        run(0.8)
        assert area.uses_gpu and type(area._renderer).__name__ == "ShaderRenderer"
        assert area.gpu_error is None
        broken = broken_cls()
        area.set_style(broken)
        run(0.8)
        assert broken.shader_failed and not area.uses_gpu
        assert area.gpu_error is None                # only this style went back to cairo
        area.set_style(visuals.SpectrumBars())
        run(0.8)
        assert area.uses_gpu
    finally:
        win.destroy()


# -- user interface ---------------------------------------------------------------------

def _gtk():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gst", "1.0")
        from gi.repository import Gtk
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    if not Gtk.init_check():
        pytest.skip("no display")
    return Gtk


class _Settings(dict):
    saved = 0

    def save(self):
        self.saved += 1


def test_effect_menu_and_toggle(tmp_path, monkeypatch):
    _gtk()
    from gi.repository import GLib, Gio
    from lindvb.ui.window import MainWindow
    settings = _Settings()
    mgr, _ = _manager(tmp_path, monkeypatch, '''
        def register(api):
            api.add_audio_filter("Night_mode", lambda: None)
    ''', settings)
    restarts = []
    fake = types.SimpleNamespace(app=types.SimpleNamespace(plugins=mgr), settings=settings,
                                 player=types.SimpleNamespace(restart=lambda: restarts.append(1)))
    assert MainWindow._effects_menu(fake, "video") is None
    menu = MainWindow._effects_menu(fake, "audio")
    assert menu.get_n_items() == 1
    assert menu.get_item_attribute_value(0, "label").get_string() == "Night__mode"
    assert menu.get_item_attribute_value(0, "action").get_string() == "win.effect-audio-0"
    action = Gio.SimpleAction.new_stateful("effect-audio-0", None, GLib.Variant.new_boolean(False))
    MainWindow._toggle_effect(fake, action, None, "audio", "Night_mode")
    assert action.get_state().get_boolean() and settings["audio_effects_on"] == ["Night_mode"]
    assert restarts == [1] and settings.saved == 1
    MainWindow._toggle_effect(fake, action, None, "audio", "Night_mode")
    assert settings["audio_effects_on"] == [] and restarts == [1, 1]


def test_plugins_window_lists_stream_filters_and_errors(tmp_path, monkeypatch):
    _gtk()
    from lindvb.ui.dialogs import PluginsWindow
    settings = _Settings()
    mgr, _ = _manager(tmp_path, monkeypatch, '''
        NAME = "Filters"
        def register(api):
            api.add_stream_filter("Drop nulls", lambda ch, s: None)
    ''', settings)
    mgr.runtime_error("Filters", "stream filter 'Drop nulls'", "oops")
    app = types.SimpleNamespace(plugins=mgr, settings=settings,
                                tuners=types.SimpleNamespace(ca_factory=None),
                                show_cam_menu=lambda: None)
    win = PluginsWindow(app, None)
    texts = []

    def walk(w):
        if hasattr(w, "get_label") and isinstance(w.get_label(), str):
            texts.append(w.get_label())
        child = w.get_first_child()
        while child is not None:
            walk(child)
            child = child.get_next_sibling()
    walk(win)
    assert "Stream filters" in texts and "Drop nulls" in texts
    assert any("oops" in t for t in texts)
    win._filter_toggled(types.SimpleNamespace(get_active=lambda: False), None, "Drop nulls")
    assert settings["stream_filters_off"] == ["Drop nulls"] and win.filter_note.get_visible()
    win.destroy()


# -- EPG sources ------------------------------------------------------------------------

def test_epg_source_validates_what_the_plugin_returns(tmp_path, monkeypatch):
    from lindvb.channels import Channel
    from lindvb.epg import Event
    mgr, logs = _manager(tmp_path, monkeypatch, '''
        def register(api):
            api.add_epg_source("fast", lambda chs: [], interval=5)
    ''')
    assert mgr.epg_sources[0][3] == 300                    # at least five minutes
    a = Channel("A", delsys="dvb-t2", tsid=1, sid=2)
    b = Channel("B", delsys="iptv", url="http://example.invalid/b", xmltv_id="b.de")
    good = Event(0, 60, "Good")

    def fetch(channels):
        assert channels == [a, b]
        return [(a, good), (b.key, Event(60, 60, "By key")), (Channel("Other"), good),
                (a, "not an event"), (a, Event(0, 0, "No length")), (a, Event(0, 60, ""))]
    items = mgr.fetch_epg(("P", "src", fetch, 300), [a, b])
    assert items == [("1:2", good), ("xmltv:b.de", Event(60, 60, "By key"))]
    assert any("4 entries left out" in m for m in logs)
    assert mgr.fetch_epg(("P", "broken", lambda chs: 1 / 0, 300), [a]) == []
    assert "EPG source 'broken'" in mgr.runtime_errors["P"]


def test_plugin_guide_fills_gaps_and_comes_last():
    from lindvb import epgmerge
    from lindvb.epg import EPGStore, Event
    store = EPGStore(persist=False)
    store.add("1:2", Event(1000, 600, "EIT"), "eit")
    store.add("1:2", Event(1000, 600, "Plugin same slot"), "plugin")
    store.add("1:2", Event(1600, 600, "Plugin later"), "plugin")
    assert [e.title for e in store.merged("1:2")] == ["EIT", "Plugin later"]
    assert epgmerge.auto_order({"plugin": [Event(0, 9e6, "x", description="d")],
                                "api": [], "eit": []}, 0)[-1] == "plugin"
    assert "plugin" in epgmerge.SOURCE_LABELS


def test_app_fetches_plugin_guides_in_the_background(monkeypatch):
    pytest.importorskip("gi")
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gst", "1.0")
        from lindvb import app as app_mod
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    import threading
    from lindvb.epg import EPGStore, Event
    store = EPGStore(persist=False)
    idle, timeouts = [], []
    monkeypatch.setattr(app_mod.GLib, "idle_add", lambda fn, *a: idle.append((fn, a)))
    monkeypatch.setattr(app_mod.GLib, "timeout_add_seconds",
                        lambda s, fn, *a: timeouts.append((s, fn, a)))
    done = threading.Event()
    fake = types.SimpleNamespace(db=types.SimpleNamespace(channels=["A"]), epg=store,
                                 _epg_dirty=False)
    fake.plugins = types.SimpleNamespace(
        fetch_epg=lambda src, chs: (done.set(), [("1:2", Event(0, 60, "From plugin"))])[1])
    fake._apply_plugin_epg = types.MethodType(app_mod.LinDVBApp._apply_plugin_epg, fake)
    fake._plugin_epg = types.MethodType(app_mod.LinDVBApp._plugin_epg, fake)
    source = ("P", "src", None, 900)
    assert app_mod.LinDVBApp._plugin_epg(fake, source, True) is False
    assert timeouts and timeouts[0][0] == 900               # then at its interval
    assert done.wait(5)
    for _ in range(50):
        if idle:
            break
        threading.Event().wait(0.05)
    fn, args = idle[0]
    fn(*args)
    assert [e.title for e in store.merged("1:2")] == ["From plugin"] and fake._epg_dirty
    assert app_mod.LinDVBApp._plugin_epg(fake, source) is True


def test_tuner_manager_hands_the_plugins_to_its_captures(monkeypatch):
    pytest.importorskip("gi")
    try:
        from lindvb import tuner
    except (ImportError, ValueError):
        pytest.skip("GStreamer is missing")
    from lindvb.channels import Channel
    made = []

    class FakeCapture:
        def __init__(self, channel, adapter, frontend, settings, provider=None, tuner=None,
                     live=True, **kw):
            made.append(kw)
            self.channel, self.adapter, self.tuner = channel, adapter, tuner
            self.channels, self.users = {channel.key: channel}, set()

        def set_live(self):
            pass

        def start(self):
            pass

    monkeypatch.setattr(tuner, "Capture", FakeCapture)
    marker = object()
    tm = tuner.TunerManager({}, probe=lambda a, f: [], plugins=marker)
    tm._acquire_stream(Channel("S", delsys="iptv", url="http://example.invalid/s"), "live")
    tm2 = tuner.TunerManager({}, probe=lambda a, f: [])
    tm2._acquire_stream(Channel("T", delsys="iptv", url="http://example.invalid/t"), "live")
    assert made == [{"plugins": marker}, {}]
