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


def test_stream_reader_does_not_hang_on_a_stuck_pipeline(monkeypatch):
    """The timeshift reader of internet streams stops through stop_pipeline
    too: its fallback to the old hlsdemux can hang the same way."""
    from lindvb import ipstream, pipestop
    monkeypatch.setattr(pipestop, "STOP_TIMEOUT", 0.3)
    r = ipstream.GstReader("http://127.0.0.1:9/live.m3u8", lambda b: None, reconnect=False)
    stuck = StuckPipeline()
    r.pipeline = stuck
    t = time.monotonic()
    r.close()
    assert time.monotonic() - t < 2
    assert stuck.watch_removed and r.pipeline is None
    assert stuck in pipestop.stuck
    stuck.release.set()
    stuck.stopped.wait(2)
    _drain(0.3)
    assert stuck not in pipestop.stuck


def test_too_many_stuck_pipelines_ask_for_a_restart(monkeypatch):
    from lindvb import pipestop
    told = []
    monkeypatch.setattr(pipestop, "on_too_many", [told.append])
    # without the pipelines earlier tests left behind for good (the old
    # hlsdemux of test_refused_hls_segments_do_not_hang_the_stop)
    monkeypatch.setattr(pipestop, "stuck", [])
    pipes = [StuckPipeline() for _ in range(pipestop.STUCK_LIMIT)]
    try:
        for i, p in enumerate(pipes, 1):
            assert pipestop.stop_pipeline(p, timeout=0.1) is False
            assert told == ([pipestop.STUCK_LIMIT] if i == pipestop.STUCK_LIMIT else [])
        assert pipestop.too_many()
    finally:
        for p in pipes:
            p.release.set()
            p.stopped.wait(2)
        _drain(0.3)
    assert not pipestop.too_many()


class _Hls(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_GET(self):
        if self.path == "/master.m3u8":
            body, ctype = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv/index.m3u8\n", "application/x-mpegurl"
        elif self.path == "/v/index.m3u8":
            body, ctype = b"#EXTM3U\n#EXTINF:4,\nseg1.ts\n", "application/x-mpegurl"
        elif self.path == "/v/seg1.ts":
            body, ctype = bytes([0x47, 0x40, 0x00, 0x10]) + bytes(200), "video/mp2t"
        else:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_segment_sample_for_the_debug_log():
    from lindvb import ipstream

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
    server = Server(("127.0.0.1", 0), _Hls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        sample = ipstream.segment_sample(base + "/master.m3u8")
        assert sample.startswith("video/mp2t, 47 40 00 10") and "/v/seg1.ts" in sample
        assert ipstream.segment_sample(base + "/gone.m3u8").startswith("HTTP 403")
    finally:
        server.shutdown()
