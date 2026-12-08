"""The example plugins in plugins/examples load and do what docs/PLUGIN_DEVELOPMENT.md says."""

import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["LINDVB_NO_BUNDLED_PLUGINS"] = "1"

from lindvb.plugins import PluginManager  # noqa: E402

EXAMPLES = ROOT / "plugins" / "examples"


@pytest.fixture
def manager(monkeypatch, tmp_path):
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(EXAMPLES))
    logs = []
    mgr = PluginManager({}, log=logs.append)
    mgr.load_all()
    assert not mgr.failed, mgr.failed
    # the event logger writes next to itself: not into the source tree
    monkeypatch.setattr(_module(mgr, "event_logger"), "LOG", tmp_path / "events.txt")
    return mgr


def _module(mgr, name):
    return next(p.module for p in mgr.plugins if p.module_name == name)


def test_all_examples_load(manager):
    names = {p.module_name for p in manager.plugins}
    assert {"hello_importer", "ring_spectrum", "wavescope_styles", "event_logger",
            "ts_monitor", "ca_skeleton"} <= names
    assert all(p.version for p in manager.plugins)


def test_importer(manager, tmp_path):
    path = tmp_path / "list.example"
    path.write_text("# comment\nOne,http://example.invalid/1\n\nTwo, http://example.invalid/2\n")
    channels = manager.importer_for(str(path))(str(path))
    assert [(c.name, c.url, c.delsys) for c in channels] == [
        ("One", "http://example.invalid/1", "iptv"), ("Two", "http://example.invalid/2", "iptv")]


def test_ring_spectrum_draws(manager):
    cairo = pytest.importorskip("cairo")
    from lindvb.audioviz import Frame
    (factory,) = [f for _p, name, kind, f in manager.visualizers if name == "Ring spectrum (example)"]
    style = factory()
    assert hasattr(style, "overlay_layout")
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 200)
    frame = Frame(bands=[i / 48 for i in range(48)], peaks=[1.0] * 48, beat=0.5, caption="Radio")
    style.draw(cairo.Context(surface), 320, 200, frame)
    assert any(surface.get_data())


def test_wavescope_registration(manager):
    kinds = {name: kind for _p, name, kind, _f in manager.visualizers}
    assert kinds["Wavescope (example)"] == "element"
    assert manager.visualizer_choices["Wavescope (example)"]() == [
        "dots", "lines", "color-dots", "color-lines"]


def test_wavescope_element():
    try:
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
    except (ImportError, ValueError):
        pytest.skip("no GStreamer")
    Gst.init(None)
    if Gst.ElementFactory.find("wavescope") is None:
        pytest.skip("no wavescope element")
    sys.path.insert(0, str(EXAMPLES))
    try:
        import wavescope_styles
    finally:
        sys.path.remove(str(EXAMPLES))
    assert wavescope_styles._make("dots").get_factory().get_name() == "wavescope"


def test_event_logger_hooks(manager, tmp_path):
    channel = types.SimpleNamespace(name="Das Erste", number=1)
    reminder = types.SimpleNamespace(title="News", channel_name="Das Erste", start=0)
    info = {"title": "News", "file": "/tmp/news.ts"}
    manager.emit("startup")
    manager.emit("channel-tuned", channel, None)
    manager.emit("playback-stopped", None)
    manager.emit("recording-started", channel, info)
    manager.emit("recording-stopped", channel, info)
    manager.emit("reminder", reminder)
    manager.emit("shutdown")
    lines = (tmp_path / "events.txt").read_text().splitlines()
    assert len(lines) == 7
    assert lines[1].endswith("tuned 1 Das Erste")
    assert lines[2].endswith("stopped (file)")
    status = []
    app = types.SimpleNamespace(window=types.SimpleNamespace(set_status=status.append))
    (cb,) = [cb for p, label, cb in manager.menu_actions if label == "Example: last event"]
    cb(app)
    assert status == ["Last event: shutdown"]


def _packet(pid, cc, payload=True):
    return bytes([0x47, pid >> 8, pid & 0xFF, (0x10 if payload else 0x20) | cc]) + bytes(184)


def test_ts_monitor_taps_capture(manager):
    class FakeCapture:
        def __init__(self):
            self.taps = []

        def add_tap(self, fn):
            self.taps.append(fn)

        def remove_tap(self, fn):
            self.taps.remove(fn)

    cap = FakeCapture()
    manager.emit("channel-tuned", types.SimpleNamespace(name="x", number=1), cap)
    (tap,) = cap.taps
    stream = _packet(100, 0) + _packet(100, 1) + _packet(100, 3) + _packet(0x1FFF, 0)
    tap(stream[:300])                   # buffers need not end on a packet boundary
    tap(stream[300:])
    assert tap.packets == {100: 3, 0x1FFF: 1}
    assert tap.cc_errors == {100: 1}
    assert "PID 100: 3 pkts, 1 CC err" in tap.summary()
    manager.emit("playback-stopped", None)
    assert cap.taps == []


def test_ca_skeleton(manager):
    _plugin, factory = manager.ca_providers["example-skeleton"]
    manager.settings["ca_provider"] = "example-skeleton"
    provider = manager.make_ca_provider()
    from lindvb.ca import CAProvider
    assert isinstance(provider, CAProvider) and factory is not None
    provider.start(types.SimpleNamespace(name="Pay"))
    data = bytearray(_packet(200, 0)) + bytearray(_packet(200, 1))
    data[3] |= 0x80                     # first packet scrambled (even key)
    before = bytes(data)
    for off in (0, 188):
        assert provider.process_packet(memoryview(data)[off:off + 188]) is False
    assert bytes(data) == before
    assert provider.scrambled == 1
    assert "1 scrambled" in provider.status


def test_window_import_uses_plugin_importer(manager, tmp_path):
    """Import Channel List… hands a file to the plugin importer for its suffix
    (up to 0.24.0 only `lindvb --import` did)."""
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Gst", "1.0")
        from lindvb.ui.window import MainWindow
    except (ImportError, ValueError):
        pytest.skip("no GTK 4")
    path = tmp_path / "list.example"
    path.write_text("One,http://example.invalid/1\n")
    merged = []
    db = types.SimpleNamespace(merge=lambda chans: (merged.extend(chans), (len(chans), 0))[1],
                               save=lambda: None)
    app = types.SimpleNamespace(plugins=manager, db=db, settings={})
    fake = types.SimpleNamespace(app=app, set_status=lambda text: None,
                                 reload_channels=lambda: None)
    text = MainWindow.import_files(fake, [str(path)])
    assert "1" in text
    assert [(c.name, c.url) for c in merged] == [("One", "http://example.invalid/1")]
