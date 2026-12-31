# SPDX-License-Identifier: GPL-2.0-or-later
"""``lindvb --self-check``: is this installation of LinDVB able to play TV?

Every package (AppImage, Flatpak, .deb, Snap) runs this in CI before it is
released. It starts GTK and lays out text (this is where a wrong HarfBuzz or
Pango shows up), opens the preferences with every page, looks for the
GStreamer elements live TV needs and plays a short MPEG-TS sample (H.264
video, MPEG-1 Layer II audio, as on DVB) through playbin into fake sinks, so the decoders are not only installed but work.

Then it does what an IPTV channel does: it checks that GIO has a TLS backend
and plays a public HTTPS HLS stream (H.264 and AAC) until enough frames are
decoded. Last it takes the way LinDVB really plays such a channel: the
stream is read into a transport stream (lindvb.ipstream, as for the
timeshift buffer) and that is played back. ``--offline`` leaves the network
checks out.

It also has the stored guide read by a second Python process, as LinDVB
does at every start (lindvb.epgreader).

Decoded sound is measured too: a test stream whose sound comes out silent
fails, so a decoder or remuxer that only produces buffers of silence is
noticed, not just one that produces none.

It needs a display (CI uses xvfb-run) but no sound server or tuner. The exit
status is 0 when everything works and 1 otherwise; WARN lines do not fail it.
"""

import os
import sys
import time
from pathlib import Path

SAMPLE = Path(__file__).with_name("selfcheck.ts")
# 2 s at 25 fps; a few frames may be dropped at the start of a stream
MIN_VIDEO_FRAMES = 40
TIMEOUT = 60

# Elements live TV needs beyond compat.PLUGINS
ELEMENTS = ["h264parse", "mpegaudioparse", "aacparse", "videoconvert", "audioconvert",
            "decodebin3",
            "level",           # loudness meter (gst-plugins-good)
            "capssetter",      # AAC and subtitles in MP4/MKV recordings (good)
            "videocrop"]       # the edges of deinterlaced pictures (good)
# Closed captions (CEA-608/708, gst-plugins-bad "closedcaption"): ccextractor
# takes them off the frames and LinDVB's renderer draws them (lindvb.captions).
# The packages that bring their own GStreamer must have them; elsewhere a
# missing element is only a warning.
CC_ELEMENTS = ("ccextractor", "ccconverter")
# the old path, only with LINDVB_CC708OVERLAY=1; GStreamer 1.28 of the
# distributions (Ubuntu 26.04, Arch) no longer has it, and nothing needs it
CC_OVERLAY = "cc708overlay"
# Elements without which LinDVB still plays, but worse: missing, they are a
# warning, with what the user loses ...
OPTIONAL_ELEMENTS = {
    # playbin draws text subtitles (WebVTT, TTML, SRT) with it
    # (gst-plugins-base "pango", Debian/Ubuntu package gstreamer1.0-x)
    "textoverlay": "text subtitles (WebVTT, TTML, SRT) are not shown",
    # the picture goes to GTK without a copy of each frame in Python
    # (gst-plugins-rs "gtk4", package gstreamer1.0-gtk4 / gst-plugin-gtk4;
    # Ubuntu 24.04, which the Snap and the AppImage are built from, has only
    # its sources: both build it, packaging/build-gtk4sink.sh)
    "gtk4paintablesink": "each video frame is copied on its way to the screen (more CPU)",
}
# ... except in the packages that bring these themselves: there a missing one
# is a packaging mistake and fails the check
REQUIRED_WHEN_BUNDLED = {"textoverlay": ("Snap", "AppImage"),
                         "gtk4paintablesink": ("Snap", "AppImage")}
# check_video_output: seconds to wait for a picture
GL_TIMEOUT = 15
# Audio output: one of these must exist; it only plays when a sound server runs
AUDIO_SINKS = ["pulsesink", "pipewiresink", "alsasink"]

# Public HTTPS HLS test streams (H.264 + AAC in MPEG-TS segments, like most
# IPTV). One of them has to play; LINDVB_SELFCHECK_STREAM replaces the list.
STREAMS = [
    "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8",
    "https://devstreaming-cdn.apple.com/videos/streaming/examples/bipbop_4x3/bipbop_4x3_variant.m3u8",
]
STREAM_FRAMES = 50
STREAM_TIMEOUT = 45
# the IPTV path: seconds of stream read into the transport stream
IPTV_SECONDS = 8
# decoded sound quieter than this (peak, dBFS) counts as silence; the test
# streams have tones and speech far above it
SILENCE_DB = -60.0


class Report:
    def __init__(self, out):
        self.out = out
        self.failed = False

    def ok(self, what):
        self.out.write(f"OK    {what}\n")

    def fail(self, what):
        self.failed = True
        self.out.write(f"FAIL  {what}\n")

    def warn(self, what):
        self.out.write(f"WARN  {what}\n")


def check_gtk(report):
    from gi.repository import GLib, Gtk
    version = f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}"
    if not Gtk.init_check():
        report.fail(f"GTK {version}: no display (run under xvfb-run)")
        return
    win = Gtk.Window(title="LinDVB self-check")
    label = Gtk.Label(label="LinDVB · ÄÖÜ · 中文 · العربية")
    win.set_child(label)
    win.present()
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and label.get_allocated_width() <= 0:
        ctx.iteration(False)
        time.sleep(0.01)
    width = label.get_allocated_width()
    win.destroy()
    if width > 0:
        report.ok(f"GTK {version}: window shown, text laid out ({width} px)")
    else:
        report.fail(f"GTK {version}: the window was not laid out")


def check_icons(report, names=("media-playback-start-symbolic",
                                "lindvb-audio-description-symbolic")):
    """Draw symbolic icons (the theme's and LinDVB's own) with the renderer
    LinDVB uses: GTK 4.14's new renderer left them out on the graphics cards
    of virtual machines (lindvb.renderer)."""
    from pathlib import Path
    from gi.repository import Gdk, GLib, Gtk
    from . import renderer
    if not Gtk.init_check():
        report.fail("icons: no display")
        return
    theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
    theme.add_search_path(str(Path(__file__).resolve().parent / "icons"))
    win = Gtk.Window(title="LinDVB self-check")
    box = Gtk.Box()
    images = []
    for name in names:
        img = Gtk.Image.new_from_icon_name(name)
        img.set_pixel_size(32)
        box.append(img)
        images.append(img)
    win.set_child(box)
    win.present()
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and images[-1].get_allocated_width() <= 0:
        ctx.iteration(False)
        time.sleep(0.01)
    gsk = win.get_renderer()
    used = gsk.__gtype__.name if gsk else "none"
    try:
        empty = []
        for name, img in zip(names, images):
            if not theme.has_icon(name):
                empty.append(f"{name} (not found)")
                continue
            snap = Gtk.Snapshot()
            Gtk.WidgetPaintable.new(img).snapshot(snap, 32, 32)
            node = snap.to_node()
            if node is None or gsk is None:
                empty.append(f"{name} (nothing drawn)")
                continue
            down = Gdk.TextureDownloader.new(gsk.render_texture(node, None))
            down.set_format(Gdk.MemoryFormat.R8G8B8A8)
            data = down.download_bytes()[0].get_data()
            if not any(data[i] for i in range(3, len(data), 4)):
                empty.append(f"{name} (empty)")
    finally:
        win.destroy()
    extra = f", {renderer.describe()}" if renderer.describe() else ""
    if empty:
        report.fail(f"icons with {used}{extra}: " + ", ".join(empty))
    else:
        report.ok(f"icons drawn with {used}{extra} ({len(names)})")


def check_guide_reader(report, timeout=30):
    """The stored guide is read by a second Python process
    (lindvb.epgreader); where it cannot be started, the guide is read in
    LinDVB and the window stops answering for seconds at every start."""
    import tempfile
    from . import epg, epgreader
    with tempfile.TemporaryDirectory() as tmp:
        store = epg.EPGStore(persist=False)
        store.path = Path(tmp) / "epg.json"
        start = int(time.time()) + 3600
        store.add_many("xmltv:check", [epg.Event(start + i * 600, 600, f"Show {i}")
                                       for i in range(3)], "xmltv")
        store._write(store._snapshot())
        calls, result, failed = [], {}, []
        if not epgreader.load(store.path, calls.append,
                              lambda found, _version: result.update(found) or False,
                              lambda: failed.append(1)):
            report.fail(f"guide reader: no Python process could be started ({sys.executable!r})")
            return
        deadline = time.monotonic() + timeout
        while not result and not failed and time.monotonic() < deadline:
            if calls:
                fn = calls.pop(0)
                if fn():
                    calls.append(fn)
            else:
                time.sleep(0.01)
    shows = len(result.get("xmltv:check", {}).get("xmltv", {}))
    if shows == 3:
        report.ok("guide reader: the stored guide is read in a separate process")
    else:
        report.fail("guide reader: the separate process " +
                    ("failed" if failed else "gave no guide" if result else "did not answer"))


def check_preferences(report):
    """Build the preferences window with every page, as opening it does (0.22.0
    was released with preferences that did not open). Reads the settings and
    the channel list, writes nothing."""
    from gi.repository import Gtk
    if not Gtk.init_check():
        report.fail("preferences: no display")
        return
    import types
    from .channels import ChannelDB
    from .config import Settings
    from .favourites import FavouriteLists
    from .plugins import PluginManager
    from .ui.dialogs import PrefsWindow
    settings = Settings()
    db = ChannelDB()
    app = types.SimpleNamespace(settings=settings, db=db, favs=FavouriteLists(db),
                                plugins=PluginManager(settings), _dvbi_busy=False, window=None)
    win = PrefsWindow(app, None)
    try:
        pages = [p.get_name() for p in win.stack.get_pages()]
        for name in pages:
            win.stack.set_visible_child_name(name)
    finally:
        win.destroy()
    report.ok(f"preferences open ({len(pages)} pages)")


def check_elements(report):
    from gi.repository import Gst
    from . import compat
    for name in list(compat.PLUGINS) + ELEMENTS:
        if Gst.ElementFactory.find(name):
            report.ok(f"GStreamer element {name}")
        else:
            report.fail(f"GStreamer element {name} is missing")
    missing = [e for e in CC_ELEMENTS if not Gst.ElementFactory.find(e)]
    if not missing:
        report.ok("GStreamer elements " + ", ".join(CC_ELEMENTS))
    elif compat.bundled():
        report.fail("GStreamer element " + ", ".join(missing) + " is missing")
    else:
        report.warn(f"closed captions unavailable: GStreamer {Gst.version_string().split()[-1]} "
                    f"has no " + ", ".join(missing))
    for name, without in OPTIONAL_ELEMENTS.items():
        if Gst.ElementFactory.find(name):
            report.ok(f"GStreamer element {name}")
        elif compat.bundled() in REQUIRED_WHEN_BUNDLED.get(name, ()):
            report.fail(f"GStreamer element {name} is missing: {without}")
        else:
            report.warn(f"GStreamer element {name} is missing: {without}")
    sinks = [s for s in AUDIO_SINKS if Gst.ElementFactory.find(s)]
    if sinks:
        report.ok("audio output: " + ", ".join(sinks))
    else:
        report.fail("no audio output element (" + ", ".join(AUDIO_SINKS) + ")")


def check_video_output(report, sample=SAMPLE):
    """Pictures through gtk4paintablesink with OpenGL (glsinkbin), the way
    VideoBin shows them when it may use it: the paintable must get the size of
    the frames. Without OpenGL (no GPU, no Mesa) LinDVB copies the frames, so
    that is only a warning; the AppImage's CI requires the OK line."""
    from gi.repository import GLib, Gst, Gtk
    if Gst.ElementFactory.find("gtk4paintablesink") is None:
        return                      # check_elements reported it
    if not Gtk.init_check():
        report.fail("video output: no display")
        return
    sink = Gst.ElementFactory.make("gtk4paintablesink")
    paintable = sink.get_property("paintable")
    if paintable is None or paintable.get_property("gl-context") is None:
        report.warn("video output through the graphics card: no OpenGL here, "
                    "the frames are copied")
        return
    try:
        # the H.264 sample, decoded as live TV is (the AppImage has no videotestsrc)
        pipe = Gst.parse_launch(f'filesrc location="{sample}" ! tsdemux ! h264parse '
                                '! avdec_h264 ! glsinkbin name=out')
    except GLib.Error as e:
        report.fail(f"video output through the graphics card: {e.message}")
        return
    pipe.get_by_name("out").set_property("sink", sink)
    bus = pipe.get_bus()
    pipe.set_state(Gst.State.PLAYING)
    ctx = GLib.MainContext.default()
    error, ended = None, None
    deadline = time.monotonic() + GL_TIMEOUT
    while time.monotonic() < deadline and error is None and \
            paintable.get_intrinsic_width() <= 0:
        if ended is not None and time.monotonic() > ended + 1:
            break                   # the frames had a second to reach GTK
        ctx.iteration(False)
        msg = bus.timed_pop_filtered(10 * Gst.MSECOND,
                                     Gst.MessageType.ERROR | Gst.MessageType.EOS)
        if msg is not None and msg.type == Gst.MessageType.ERROR:
            error = msg.parse_error()[0].message
        elif msg is not None and ended is None:
            ended = time.monotonic()
    width, height = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
    pipe.set_state(Gst.State.NULL)
    if error is None and width > 0 and height > 0:
        report.ok(f"video output through the graphics card (gtk4paintablesink, OpenGL): "
                  f"{width}x{height} shown")
    else:
        report.fail("video output through the graphics card: "
                    + (error or f"no picture within {GL_TIMEOUT} s"))


def _factories(bin_):
    from gi.repository import Gst
    names = []
    it = bin_.iterate_recurse()
    while True:
        res, el = it.next()
        if res != Gst.IteratorResult.OK:
            break
        f = el.get_factory()
        if f:
            names.append(f.get_name())
    return names


def _play(uri, enough=None, timeout=TIMEOUT, drm=False):
    """Play ``uri`` through playbin into fake sinks; with *drm* the Widevine
    decryptor gets its licence (lindvb.widevine).

    Stops at the end of the stream or, with ``enough``, once that many video
    frames and some audio were decoded. Returns (error or None, counts, decoders).
    """
    from gi.repository import GLib, Gst
    counts = {"video": 0, "audio": 0, "peak": 0}

    def sink(kind):
        s = Gst.ElementFactory.make("fakesink", f"{kind}sink")
        s.set_property("sync", False)
        s.set_property("signal-handoffs", True)
        s.connect("handoff", lambda *a: counts.__setitem__(kind, counts[kind] + 1))
        return s

    def audio_sink():
        """The sound as 16-bit samples into a fakesink that keeps the peak."""
        conv = Gst.ElementFactory.make("audioconvert")
        caps = Gst.ElementFactory.make("capsfilter")
        if conv is None or caps is None:
            return sink("audio")
        caps.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=S16LE"))
        s = sink("audio")
        s.connect("handoff", lambda _s, buf, _p: counts.__setitem__(
            "peak", max(counts["peak"], _peak(buf))))
        b = Gst.Bin.new("audiocheck")
        for e in (conv, caps, s):
            b.add(e)
        conv.link(caps)
        caps.link(s)
        b.add_pad(Gst.GhostPad.new("sink", conv.get_static_pad("sink")))
        return b

    play = Gst.ElementFactory.make("playbin", None)
    if play is None:
        return "playbin cannot be created", counts, []
    play.set_property("uri", uri)
    if drm:
        from . import widevine

        def added(_bin, _sub, element):
            f = element.get_factory()
            if f is not None and f.get_name() == widevine.ELEMENT:
                widevine.attach(element, uri)
        play.connect("deep-element-added", added)
    play.set_property("video-sink", sink("video"))
    play.set_property("audio-sink", audio_sink())
    bus = play.get_bus()
    play.set_state(Gst.State.PLAYING)
    error = None
    deadline = time.monotonic() + timeout
    while True:
        if enough and counts["video"] >= enough and counts["audio"] > 0:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            error = f"not enough decoded within {timeout} s"
            break
        msg = bus.timed_pop_filtered(int(min(left, 0.2) * Gst.SECOND),
                                     Gst.MessageType.EOS | Gst.MessageType.ERROR |
                                     Gst.MessageType.ELEMENT)
        if msg is None:
            continue
        if msg.type == Gst.MessageType.ELEMENT:
            from . import widevine
            if widevine.failure(msg) is None:
                continue
            error = widevine.failure(msg)
            break
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            error = f"{err.message} ({dbg})" if dbg else err.message
        break
    if drm and error is None and enough and counts["video"] < enough:
        error = "not enough decoded"
    used = [n for n in _factories(play) if "dec" in n and "decodebin" not in n]
    play.set_state(Gst.State.NULL)
    GLib.MainContext.default().iteration(False)
    return error, counts, list(dict.fromkeys(used))


def _peak(buf):
    """The highest sample of a buffer of 16-bit samples."""
    import array
    data = array.array("h", buf.extract_dup(0, buf.get_size() & ~1))
    return max(max(data, default=0), -min(data, default=0))


def peak_db(counts):
    """The peak of the decoded sound in dBFS (-inf for digital silence)."""
    import math
    p = counts.get("peak", 0)
    return 20 * math.log10(p / 32768) if p else float("-inf")


def silent(counts):
    return counts["audio"] > 0 and peak_db(counts) < SILENCE_DB


def _detail(counts, used):
    detail = f"{counts['video']} video frames, {counts['audio']} audio buffers"
    if counts["audio"]:
        detail += f" (peak {peak_db(counts):.0f} dBFS)"
    if used:
        detail += ", decoders: " + ", ".join(used)
    return detail


def check_playback(report, sample=SAMPLE):
    if not sample.is_file():
        report.fail(f"test stream {sample} is missing")
        return
    error, counts, used = _play(sample.resolve().as_uri())
    detail = _detail(counts, used)
    if error:
        report.fail(f"playing the H.264 test stream: {error}; {detail}")
    elif counts["video"] < MIN_VIDEO_FRAMES or counts["audio"] == 0:
        report.fail(f"playing the H.264 test stream: too little decoded; {detail}")
    elif silent(counts):
        report.fail(f"playing the H.264 test stream: the sound is silent; {detail}")
    else:
        report.ok(f"played the H.264/MPEG audio test stream: {detail}")


# an ARIB STD-B24 caption as a Japanese station sends it, and its text
ARIB_CAPTION = bytes.fromhex(
    "80fff0040000004e3f00004a1f200000010c1f2000003f9b3720539b3137303b333020"
    "5f9b3632303b34383020561d619b33363b333620579b3420589b323420598a87902044"
    "90519b3137303b35303920617d7a21414ff1")
ARIB_TEXT = "\u266c\u301c"


def check_arib(report):
    """The ARIB caption decoder (native/aribcaption) is there and decodes."""
    from . import aribcap
    try:
        text = (aribcap.Decoder().decode(ARIB_CAPTION) or ("",))[0]
    except RuntimeError as e:
        report.fail(f"ARIB captions (ISDB): {e}")
        return
    if text == ARIB_TEXT:
        report.ok("ARIB captions (ISDB) decode")
    else:
        report.fail(f"ARIB captions (ISDB): decoded {text!r}")


# DVB-CSA (softcam descrambling, lindvb.ca): a TS packet scrambled with the
# even control word below by libdvbcsa; its clear payload is bytes 0..183
CSA_CW = bytes.fromhex("11223366445566FF")
CSA_PACKET = bytes.fromhex("4700a090") + bytes.fromhex(
    "985e8b4540247369706acb30a50e6405da8d731d072740e2d6d459a4c004fe3170eec371"
    "bdce6422c4eeb57c8e9dd240006d390193aec065b09d2d11618c3cc76c815b719f710bd9"
    "03d5818589c62c7c9ee4d391d8458fa083715da45b04cdd63a612081604353d8773d5e93"
    "3d7ea9937acdb4286883d8c3d8e05fd1b43f25a8d951cd4d26b1c3b6f8f68ed7d3ec0b2d"
    "a0b5388ca5f6cfdbdd242170ec8d0a2b276b1e5306912fa38ead2610d59f4b619f87d32e"
    "6ce30280")


def check_csa(report):
    """libdvbcsa loads and descrambles: without it a softcam (OSCam) hands
    over its control words and the picture stays scrambled."""
    from . import ca, compat
    d = ca.CSADescrambler()
    if not d.available:
        what = "libdvbcsa is missing: softcam channels stay scrambled"
        if compat.bundled():
            report.fail(f"DVB-CSA descrambling: {what}")
        else:
            report.warn(f"DVB-CSA descrambling: {what} (install libdvbcsa1)")
        return
    d.set_control_word(0, CSA_CW)
    packet = bytearray(CSA_PACKET)
    if d.descramble_packet(packet) and packet[4:] == bytes(range(184)) and not packet[3] & 0xC0:
        report.ok("DVB-CSA descrambling (libdvbcsa)")
    else:
        report.fail("DVB-CSA descrambling: libdvbcsa loads but descrambles wrongly")


def check_tls(report):
    """GIO needs a TLS backend (glib-networking) for souphttpsrc and HTTPS."""
    from gi.repository import Gio
    backend = Gio.TlsBackend.get_default()
    if backend.supports_tls():
        report.ok("GIO TLS backend: " + type(backend).__gtype__.name)
    else:
        extra = os.environ.get("GIO_EXTRA_MODULES", "")
        report.fail("GIO has no TLS backend (glib-networking): every https:// stream fails"
                    f" (GIO_MODULE_DIR={os.environ.get('GIO_MODULE_DIR', '')!r},"
                    f" GIO_EXTRA_MODULES={extra!r})")


def check_proxy(report, uri="https://example.com/"):
    """Every HTTP request first asks GIO's proxy resolver. If that fails
    (in a snap: the desktop portal refusing the question), every stream fails
    at once with souphttpsrc's bare "Internal data stream error"."""
    from gi.repository import Gio, GLib
    from . import compat
    resolver = Gio.ProxyResolver.get_default()
    name = type(resolver).__gtype__.name
    if compat.bundled() == "Snap" and "Portal" in name:
        report.fail(f"proxy resolver {name}: the desktop portal refuses it to snaps without"
                    " network-status; GIO_USE_PROXY_RESOLVER is not in effect")
        return
    try:
        proxies = resolver.lookup(uri, None)
    except GLib.Error as e:
        report.fail(f"proxy resolver {name} fails, so every stream fails: {e.message}")
        return
    report.ok(f"proxy resolver {name}: {', '.join(proxies)}")


def check_stream(report, streams=None):
    """Play an HTTPS HLS stream the way an IPTV channel plays."""
    env = os.environ.get("LINDVB_SELFCHECK_STREAM")
    streams = streams or ([env] if env else STREAMS)
    problems = []
    for uri in streams:
        error, counts, used = _play(uri, enough=STREAM_FRAMES, timeout=STREAM_TIMEOUT)
        if not error and silent(counts):
            error = "the sound is silent"
        if not error:
            report.ok(f"played the HTTPS HLS stream {uri}: {_detail(counts, used)}")
            return
        problems.append(f"{uri}: {error}; {_detail(counts, used)}")
    report.fail("no HTTPS HLS stream played: " + " | ".join(problems))


def read_stream(uri, seconds=IPTV_SECONDS, timeout=STREAM_TIMEOUT):
    """(transport stream bytes, error or None, reader): *uri* read the way an
    IPTV channel is read into the timeshift buffer (lindvb.ipstream)."""
    from gi.repository import GLib
    from . import ipstream
    got, errors = [], []
    reader = ipstream.StreamSource(uri, got.append, errors.append, reconnect=False)
    loop = GLib.MainLoop()
    start = time.monotonic()
    first = []

    def tick():
        now = time.monotonic()
        if got and not first:
            first.append(now)
        if errors or (first and now - first[0] >= seconds) or now - start > timeout:
            loop.quit()
            return False
        return True
    GLib.timeout_add(100, tick)
    reader.start()
    loop.run()
    reader.close()
    data = b"".join(got)
    if not data:
        return data, errors[0] if errors else f"nothing arrived within {timeout} s", reader
    return data, None, reader


def check_iptv(report, streams=None):
    """Read an HTTPS HLS stream into a transport stream the way LinDVB records
    an IPTV channel into the timeshift buffer, and play that back: picture
    and sound that is not silent."""
    import tempfile
    env = os.environ.get("LINDVB_SELFCHECK_STREAM")
    streams = streams or ([env] if env else STREAMS)
    problems = []
    for uri in streams:
        data, error, reader = read_stream(uri)
        how = "passed on" if getattr(reader.reader, "passthrough", None) else "remuxed"
        if error:
            problems.append(f"{uri}: reading: {error}")
            continue
        with tempfile.NamedTemporaryFile(suffix=".ts") as f:
            f.write(data)
            f.flush()
            error, counts, used = _play(Path(f.name).as_uri())
        detail = f"{len(data) // 1024} KiB {how}, {_detail(counts, used)}"
        if not error and (counts["video"] < MIN_VIDEO_FRAMES or counts["audio"] == 0):
            error = "too little decoded"
        if not error and silent(counts):
            error = "the sound is silent"
        if not error:
            report.ok(f"IPTV path (timeshift buffer) for {uri}: {detail}")
            return
        problems.append(f"{uri}: {error}; {detail}")
    report.fail("IPTV path (timeshift buffer): " + " | ".join(problems))


# Widevine (lindvb.widevine): Google's public test stream, its first 8 s
# clear, then protected, and the licence server of Google's Shaka player
WIDEVINE_STREAM = "https://storage.googleapis.com/shaka-demo-assets/angel-one-widevine/dash.mpd"
WIDEVINE_LICENSE = "https://cwip-shaka-proxy.appspot.com/no_auth"
WIDEVINE_FRAMES = 400            # 16 s at 25 fps: well into the protected part
WIDEVINE_TIMEOUT = 90
WIDEVINE_SECONDS = 20           # read into the timeshift buffer
WIDEVINE_FPS = 24               # of the test stream
# Less picture than this share of the time read means the connection is
# slower than the stream: a warning about the line, not a broken package
SLOW_LINE_SHARE = 0.6


def slow_line(size, frames, seconds, fps):
    """A note on a connection slower than the stream, or None: *frames*
    decoded (at *fps*) from *size* bytes read in *seconds* are too few, but
    enough to show the package decodes the stream."""
    if frames < MIN_VIDEO_FRAMES or frames / fps >= seconds * SLOW_LINE_SHARE:
        return None
    kbits = size * 8 // 1000 // max(1, seconds)
    return (f"the connection is slower than the stream ({kbits} kbit/s: "
            f"{frames / fps:.1f} s of picture in {seconds} s)")


def check_widevine(report, online=True):
    """The Widevine decryptor is there; online, a protected DASH stream plays
    with Google's module (the installed one, else downloaded into a
    temporary folder), directly and the way the timeshift buffer reads it."""
    import tempfile
    from . import compat, widevine
    if not widevine.element_available():
        why = "; ".join(widevine.plugin_problems)
        if compat.bundled():
            report.fail(f"Widevine decryptor element {widevine.ELEMENT} is missing"
                        + (f" ({why})" if why else ""))
        else:
            report.warn(f"Widevine decryptor element {widevine.ELEMENT} is missing: "
                        "protected internet channels cannot play (native/widevine)")
        return
    report.ok(f"Widevine decryptor element {widevine.ELEMENT}")
    if not online:
        return
    if widevine.arch() is None:
        report.warn("Widevine: Google has no module for this processor")
        return
    tmp = None
    found = widevine.find_cdm()
    if found is not None:
        path, where = found[0], found[1]
    else:
        tmp = tempfile.TemporaryDirectory(prefix="lindvb-widevine-")
        path, where = widevine.download(root=tmp.name), "Google (downloaded for this check)"
    os.environ["LINDVB_WIDEVINE_CDM"] = path
    widevine.register(WIDEVINE_STREAM, WIDEVINE_LICENSE)
    try:
        error, counts, used = _play(WIDEVINE_STREAM, enough=WIDEVINE_FRAMES,
                                    timeout=WIDEVINE_TIMEOUT, drm=True)
        if error:
            report.fail(f"Widevine stream did not play with the module from {where}: {error}; "
                        f"{_detail(counts, used)}")
            return
        report.ok(f"Widevine stream played with the module {widevine.cdm_version(path) or '?'} "
                  f"from {where}: {_detail(counts, used)}")
        data, error, _reader = read_stream(WIDEVINE_STREAM, seconds=WIDEVINE_SECONDS,
                                           timeout=WIDEVINE_TIMEOUT)
        if error and not data:
            report.fail(f"Widevine stream through the timeshift buffer: {error}")
            return
        with tempfile.NamedTemporaryFile(suffix=".ts") as f:
            f.write(data)
            f.flush()
            error, counts, used = _play(Path(f.name).as_uri())
        if not error and counts["video"] < WIDEVINE_FRAMES:
            error = "too little decoded"
        slow = slow_line(len(data), counts["video"], WIDEVINE_SECONDS, WIDEVINE_FPS)
        if error == "too little decoded" and slow:
            report.warn(f"Widevine stream through the timeshift buffer: {slow}; "
                        f"{len(data) // 1024} KiB, {_detail(counts, used)}")
        elif error:
            report.fail(f"Widevine stream through the timeshift buffer: {error}; "
                        f"{_detail(counts, used)}")
        else:
            report.ok(f"Widevine stream through the timeshift buffer: {len(data) // 1024} KiB, "
                      f"{_detail(counts, used)}")
    finally:
        widevine.register(WIDEVINE_STREAM, "")
        if tmp is not None:
            tmp.cleanup()


def check_widevine_offline(report):
    check_widevine(report, online=False)


def check_hbbtv(report):
    """HbbTV needs WebKitGTK 6 and a web process that starts.

    Snap and Flatpak bring WebKit, so there it is required; elsewhere it is
    optional (the .deb only recommends it) and its absence is a warning.
    """
    import gi
    from . import compat
    required = compat.bundled() in ("Snap", "Flatpak")
    try:
        gi.require_version("WebKit", "6.0")
        from gi.repository import WebKit
    except (ImportError, ValueError) as e:
        (report.fail if required else report.warn)(f"HbbTV unavailable: no WebKitGTK 6 ({e})")
        return
    version = "{}.{}.{}".format(WebKit.get_major_version(), WebKit.get_minor_version(),
                                WebKit.get_micro_version())
    from . import hbbtv
    if not hbbtv.sandbox_ok():
        report.warn(f"WebKitGTK {version}: its sandbox cannot start here, HbbTV is off")
        return
    error, result = _run_page(WebKit)
    if error:
        report.fail(f"WebKitGTK {version}: a page does not run: {error}")
    else:
        report.ok(f"WebKitGTK {version} for HbbTV: page loaded, JavaScript returned {result}")


def _run_page(WebKit, timeout=30):
    """Load a page in a WebView and evaluate JavaScript in its web process."""
    from gi.repository import GLib
    state = {"done": False, "error": None, "result": None}
    view = WebKit.WebView()

    def evaluated(v, res):
        try:
            state["result"] = v.evaluate_javascript_finish(res).to_string()
        except GLib.Error as e:
            state["error"] = e.message
        state["done"] = True

    def changed(v, event):
        if event == WebKit.LoadEvent.FINISHED and not state["done"]:
            v.evaluate_javascript("6 * 7", -1, None, None, None, evaluated)

    def failed(v, event, uri, err):
        state["error"], state["done"] = err.message, True
        return True

    def crashed(v):
        state["error"], state["done"] = "the web process crashed", True
        return True

    view.connect("load-changed", changed)
    view.connect("load-failed", failed)
    view.connect("web-process-terminated", lambda v, reason: crashed(v))
    view.load_html("<!doctype html><title>LinDVB</title><p>self-check</p>", "about:blank")
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not state["done"] and time.monotonic() < deadline:
        ctx.iteration(False)
        time.sleep(0.01)
    if not state["done"]:
        state["error"] = f"no answer within {timeout} s"
    if state["result"] != "42" and not state["error"]:
        state["error"] = f"JavaScript returned {state['result']!r}"
    return state["error"], state["result"]


def run(argv=None, out=None):
    """Run all checks, print one line each, return the exit status."""
    argv = sys.argv[1:] if argv is None else argv
    out = out or sys.stdout
    report = Report(out)
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("Gtk", "4.0")
    from . import __version__, compat
    from gi.repository import Gst, Gtk
    Gst.init(None)
    from . import renderer       # as LinDVB starts, see main()
    renderer.choose((Gtk.get_major_version(), Gtk.get_minor_version()))
    where = compat.bundled() or "system packages"
    out.write(f"LinDVB {__version__} self-check ({where}, {Gst.version_string()})\n")
    checks = [check_gtk, check_icons, check_preferences, check_elements, check_video_output,
              check_playback, check_hbbtv, check_arib, check_csa, check_guide_reader]
    if "--offline" not in argv:
        checks += [check_tls, check_proxy, check_stream, check_iptv, check_widevine]
    else:
        checks.append(check_widevine_offline)
    for check in checks:
        try:
            check(report)
        except Exception as e:  # a crash in one check must not hide the others
            report.fail(f"{check.__name__}: {type(e).__name__}: {e}")
    out.write("self-check " + ("FAILED" if report.failed else "passed") + "\n")
    out.flush()
    return 1 if report.failed else 0
