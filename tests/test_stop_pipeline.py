"""Stopping a pipeline never hangs the UI (hang.log of 15.12.2026).

GStreamer 1.24's old hlsdemux (classic playbin) can deadlock inside itself
when a segment download is refused; setting that pipeline to NULL then never
returned and switching the channel froze LinDVB for good."""

import http.server
import socketserver
import threading
import time

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
try:
    gi.require_version("Gtk", "4.0")
except ValueError:
    pytest.skip("GTK 4 missing", allow_module_level=True)
from gi.repository import GLib, Gst, Gtk  # noqa: E402

from lindvb import player as player_mod  # noqa: E402

Gst.init(None)


class StuckPipeline:
    """Stands in for a pipeline whose change to NULL hangs until released."""

    def __init__(self):
        self.release = threading.Event()
        self.stopped = threading.Event()
        self.watch_removed = False
        bus = self

        class _Bus:
            def remove_signal_watch(self):
                bus.watch_removed = True
        self._bus = _Bus()

    def get_bus(self):
        return self._bus

    def set_state(self, state):
        assert state == Gst.State.NULL
        self.release.wait(10)
        self.stopped.set()
        return Gst.StateChangeReturn.SUCCESS


def _drain(seconds):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.01)


def test_stop_pipeline_returns_for_a_normal_pipeline():
    pipe = Gst.parse_launch("fakesrc ! fakesink")
    pipe.set_state(Gst.State.PLAYING)
    assert player_mod.stop_pipeline(pipe, timeout=2) is True
    assert pipe.get_state(0)[1] == Gst.State.NULL
    assert pipe not in player_mod._stuck_pipelines


def test_stop_pipeline_leaves_a_stuck_pipeline_behind():
    stuck = StuckPipeline()
    t = time.monotonic()
    assert player_mod.stop_pipeline(stuck, timeout=0.3) is False
    assert time.monotonic() - t < 2
    assert stuck in player_mod._stuck_pipelines
    # it stops after all: forgotten again, on the main loop
    stuck.release.set()
    assert stuck.stopped.wait(2)
    _drain(0.3)
    assert stuck not in player_mod._stuck_pipelines


def test_player_stop_does_not_hang_and_gets_a_new_video_sink(monkeypatch):
    if not Gtk.init_check():
        pytest.skip("no display")
    from lindvb.config import DEFAULTS
    p = player_mod.Player(Gtk.Picture(), dict(DEFAULTS, deinterlace=False,
                                              video_decoder="software"))
    monkeypatch.setattr(player_mod, "STOP_TIMEOUT", 0.3)
    stuck = StuckPipeline()
    old_video = p.video
    p.playbin = stuck
    t = time.monotonic()
    p.stop()
    assert time.monotonic() - t < 2
    assert stuck.watch_removed
    assert p.playbin is None
    assert p.video is not old_video         # the stuck pipeline keeps the old sink
    assert p.video.picture is old_video.picture
    stuck.release.set()
    stuck.stopped.wait(2)
    _drain(0.3)


class _RefusingHls(http.server.BaseHTTPRequestHandler):
    """A live HLS playlist whose segments are all refused (403)."""
    protocol_version = "HTTP/1.1"
    start = time.time()

    def log_message(self, *_a):
        pass

    def do_GET(self):
        if self.path.endswith(".m3u8"):
            n = int((time.time() - self.start) / 4) + 100
            body = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
                    f"#EXT-X-MEDIA-SEQUENCE:{n}\n"
                    + "".join(f"#EXTINF:4.0,\nseg{n + i}.ts\n" for i in range(5))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        else:
            body = b""
            self.send_response(403)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_refused_hls_segments_do_not_hang_the_stop():
    """The real case: classic playbin, old hlsdemux, every segment refused.
    On GStreamer 1.24.2 the pipeline deadlocks after a few seconds; whether
    it does or not, stop_pipeline comes back in time."""
    for name in ("playbin", "hlsdemux", "souphttpsrc", "fakesink"):
        if Gst.ElementFactory.find(name) is None:
            pytest.skip(f"{name} missing")

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
    server = Server(("127.0.0.1", 0), _RefusingHls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        pb = Gst.ElementFactory.make("playbin")
        pb.set_property("uri", f"http://127.0.0.1:{server.server_address[1]}/live.m3u8")
        pb.set_property("video-sink", Gst.ElementFactory.make("fakesink"))
        pb.set_property("audio-sink", Gst.ElementFactory.make("fakesink"))
        pb.set_state(Gst.State.PLAYING)
        _drain(6)
        t = time.monotonic()
        player_mod.stop_pipeline(pb, timeout=1)
        assert time.monotonic() - t < 3
    finally:
        server.shutdown()
