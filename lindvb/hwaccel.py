# SPDX-License-Identifier: GPL-2.0-or-later
"""Hardware video decoding: which decoder playbin picks.

playbin takes the video decoder with the highest rank. Left alone, whether
that is a GPU decoder depends on the GStreamer version (the VA-API decoders
had no rank before 1.22, Vulkan ones have none at all). This module ranks the
decoders after the "video_decoder" setting:

  "auto"      VA-API, then NVDEC, then V4L2 (ARM boards), then software
  "vaapi" / "nvdec" / "vulkan" / "v4l2"
              only that interface; a codec it cannot decode is decoded in
              software
  "software"  no GPU decoding

A GPU decoder that fails while playing (a driver bug) is switched off for the
rest of the session with :func:`disable`; the player then plays again with
the next one in the order and finally in software.

The decoders of each interface are told apart by their GStreamer plugin, so
the ranking itself is plain Python and is tested without a graphics card.
"""

BACKENDS = ("auto", "vaapi", "nvdec", "vulkan", "v4l2", "software")
AUTO_ORDER = ("vaapi", "nvdec", "v4l2")

# GStreamer plugin -> interface of its decoders
PLUGIN_BACKEND = {
    "va": "vaapi",               # gst-plugins-bad VA-API (vah264dec, ...)
    "nvcodec": "nvdec",          # gst-plugins-bad NVDEC (nvh264dec, ...)
    "vulkan": "vulkan",          # gst-plugins-bad Vulkan Video (vulkanh264dec, ...)
    "v4l2codecs": "v4l2",        # stateless V4L2 (v4l2slh264dec, ...): Rockchip, Allwinner
    "video4linux2": "v4l2",      # stateful V4L2 (v4l2h264dec, ...): Raspberry Pi
    # the old gstreamer-vaapi (vaapih264dec): deprecated and dropped in
    # GStreamer 1.26; the "va" plugin replaces it, so it is never picked
    "vaapi": "legacy",
}

NAMES = {"vaapi": "VA-API", "nvdec": "NVDEC", "vulkan": "Vulkan Video", "v4l2": "V4L2",
         "software": "Software", "legacy": "gstreamer-vaapi"}

RANK_NONE = 0
RANK_PRIMARY = 256
RANK_HW_TOP = RANK_PRIMARY + 100     # above every software decoder (avdec_* are PRIMARY)

_disabled = set()                    # interfaces that failed in this session
_broken = set()                      # listed in the registry, but their plugin no longer loads
_original = {}                       # factory name -> rank before we touched it


def is_video_decoder(klass):
    """True for the klass string of a video decoder ("Codec/Decoder/Video/Hardware")."""
    parts = set((klass or "").split("/"))
    return "Decoder" in parts and "Video" in parts


def backend_of(plugin_name):
    """The interface of an element from its plugin ("software" for the rest)."""
    return PLUGIN_BACKEND.get(plugin_name or "", "software")


def order(mode, disabled=()):
    """The GPU interfaces to use, best first, for the "video_decoder" setting."""
    if mode == "software":
        return ()
    chosen = AUTO_ORDER if mode not in BACKENDS or mode == "auto" else (mode,)
    return tuple(b for b in chosen if b not in disabled)


def ranks(decoders, mode, disabled=()):
    """New ranks for the video decoders.

    decoders: iterable of (factory name, backend, original rank). Returns
    {factory name: rank}; software decoders keep their own rank, the GPU
    decoders of the chosen interfaces are put above them (the first interface
    highest) and all other GPU decoders get rank none.
    """
    use = order(mode, disabled)
    out = {}
    for name, backend, rank in decoders:
        if backend == "software":
            out[name] = rank
        elif backend in use:
            # keep the plugin's own preference between its decoders (e.g. NVDEC
            # stateless before stateful) inside the interface's band
            out[name] = RANK_HW_TOP - 10 * use.index(backend) + min(max(rank - RANK_PRIMARY, 0), 9)
        else:
            out[name] = RANK_NONE
    return out


# -- GStreamer --------------------------------------------------------------

def _decoder_factories():
    from gi.repository import Gst
    reg = Gst.Registry.get()
    for f in reg.get_feature_list(Gst.ElementFactory):
        klass = f.get_metadata("klass") or ""
        if is_video_decoder(klass):
            yield f, backend_of(f.get_plugin_name())


def apply(mode):
    """Rank the installed video decoders after the setting (see :func:`ranks`).
    Takes effect for pipelines built from now on. Returns the order used."""
    available()                         # switches off interfaces that do not load
    facs = list(_decoder_factories())
    for f, _b in facs:
        _original.setdefault(f.get_name(), f.get_rank())
    new = ranks([(f.get_name(), b, _original[f.get_name()]) for f, b in facs], mode, _disabled)
    for f, _b in facs:
        r = new[f.get_name()]
        if f.get_rank() != r:
            f.set_rank(r)
    return order(mode, _disabled)


_available = None


def _loads(factory):
    """Whether the plugin of *factory* still loads and brings the element."""
    try:
        return factory.load() is not None
    except Exception:       # noqa: BLE001 - a broken plugin must not stop playback
        return False


def usable(found, loads):
    """The GPU interfaces that work, e.g. ["vaapi"], and those that do not.

    found: iterable of (factory, backend) of the video decoders in the
    registry; loads(factory) tells whether the element can be made. An
    interface works when one of its decoders loads. Returns (working, broken),
    both in the order of BACKENDS."""
    seen, ok = set(), set()
    for f, b in found:
        if b in ("software", "legacy"):
            continue
        seen.add(b)
        if b not in ok and loads(f):
            ok.add(b)
    names = ("vaapi", "nvdec", "vulkan", "v4l2")
    return [b for b in names if b in ok], [b for b in names if b in seen - ok]


def available():
    """The GPU interfaces that have at least one working decoder here, e.g. ["vaapi"].

    GStreamer registers the VA-API, NVDEC and V4L2 decoders only when a
    device and driver for them is found, so this is what the machine can do.
    The registry is a cache, though: after a driver update without a restart
    (NVIDIA's libraries newer than the loaded kernel module) it still lists
    nvh264dec, but the plugin no longer makes it. Such an interface is
    switched off for the session like one that failed while playing, so the
    picture comes from the next decoder and finally from software."""
    global _available
    if _available is None:
        _available, broken = usable(_decoder_factories(), _loads)
        _broken.update(broken)
        _disabled.update(broken)
    return list(_available)


def broken():
    """The GPU interfaces whose plugin did not load (see :func:`available`)."""
    return set(_broken)


def shown_mode(mode):
    """The "video_decoder" choice to show for the setting *mode*: "software"
    when every GPU interface the setting could use here is switched off for
    this session (e.g. "nvdec" after an NVIDIA driver update without a
    restart), else *mode* itself. The setting is not changed by this: after a
    restart the graphics card decodes again."""
    have = set(available()) | _broken
    could = [b for b in order(mode) if b in have]
    if could and all(b in _disabled for b in could):
        return "software"
    return mode


def disable(backend, mode):
    """Switch an interface off for this session (its decoder failed) and rank again."""
    _disabled.add(backend)
    return apply(mode)


def disabled():
    return set(_disabled)


def factory_backend(element):
    """(factory name, backend) of a GStreamer element that is a video decoder, else None."""
    f = element.get_factory() if hasattr(element, "get_factory") else None
    if f is None or not is_video_decoder(f.get_metadata("klass")):
        return None
    return f.get_name(), backend_of(f.get_plugin_name())


def failed_backend(element):
    """The GPU interface an error came from: the element (a decoder, or e.g.
    vadeinterlace) or one of its parents belongs to a GPU plugin. None when
    no GPU element is involved."""
    while element is not None:
        f = element.get_factory() if hasattr(element, "get_factory") else None
        b = backend_of(f.get_plugin_name()) if f is not None else "software"
        if b not in ("software", "legacy"):
            return b
        element = element.get_parent()
    return None


def preferred(mode, have):
    """The GPU interface that will decode first: the first of :func:`order`
    that this machine has (have: :func:`available`), or None for software."""
    return next((b for b in order(mode, _disabled) if b in have), None)


def make_deinterlacer(backend):
    """The deinterlace element: VA-API's on the GPU (motion adaptive where the
    driver has it) when VA-API decodes, else GStreamer's software one."""
    from gi.repository import Gst
    if backend == "vaapi" and Gst.ElementFactory.find("vadeinterlace"):
        e = Gst.ElementFactory.make("vadeinterlace")
        if e is not None:
            _set_best_method(e)
            return e
    if Gst.ElementFactory.find("deinterlace"):
        return follow_picture_size(Gst.ElementFactory.make("deinterlace"))
    return None


# Pictures up to this height get the better software deinterlacing
SD_LINES = 576

# The formats GStreamer's software "deinterlace" can work on (its
# DEINTERLACE_VIDEO_FORMATS). It takes any other format too, but only to pass
# it on untouched, and none of its methods can be set while it holds one.
DEINTERLACE_FORMATS = frozenset((
    "AYUV", "ARGB", "ABGR", "RGBA", "BGRA", "Y444", "xRGB", "xBGR", "RGBx",
    "BGRx", "RGB", "BGR", "YUY2", "YVYU", "UYVY", "Y42B", "I420", "YV12",
    "Y41B", "NV12", "NV21",
    "Y444_16LE", "Y444_12LE", "Y444_10LE", "I422_12LE", "I422_10LE",
    "I420_12LE", "I420_10LE",
    "Y444_16BE", "Y444_12BE", "Y444_10BE", "I422_12BE", "I422_10BE",
    "I420_12BE", "I420_10BE"))


def deinterlaceable(fmt):
    """Whether GStreamer's software deinterlacer can work on video format *fmt*
    (a caps format string such as "NV12"; None for caps without one)."""
    return fmt in DEINTERLACE_FORMATS


# Lines left out at the top and at the bottom of a deinterlaced picture
EDGE_LINES = 2


class EdgeTrim:
    """Leaves out the outermost lines of a deinterlaced picture.

    Each picture is made from one field, which has only every other line. The
    first and the last line have a neighbour on one side only, so GStreamer's
    "deinterlace" fills them with a copy of the next line in every second
    picture: they jump up and down 50 times a second even when nothing moves
    (most visible where the channel sends a black line at the edge).

    *element* goes behind the deinterlacer. It takes EDGE_LINES lines off at
    the top and the bottom and corrects the pixel aspect ratio, so the picture
    keeps its shape. Progressive video passes untouched. :meth:`watch` tells
    it which deinterlacers work in front of it.
    """

    def __init__(self):
        from gi.repository import Gst
        self.height = None              # the full height while lines are left out
        self._interlaced = {}
        self._crop = Gst.ElementFactory.make("videocrop")
        self._par = Gst.ElementFactory.make("capssetter")
        self.element = None
        if self._crop is None or self._par is None:
            return
        self.element = Gst.Bin.new("edgetrim")
        self.element.add(self._crop)
        self.element.add(self._par)
        self._crop.link(self._par)
        pad = self._crop.get_static_pad("sink")
        self.element.add_pad(Gst.GhostPad.new("sink", pad))
        self.element.add_pad(Gst.GhostPad.new("src", self._par.get_static_pad("src")))
        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_event)

    def watch(self, deinterlacer):
        """Note whether *deinterlacer* gets interlaced video."""
        from gi.repository import Gst
        if self.element is not None:
            deinterlacer.get_static_pad("sink").add_probe(
                Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_source_event, id(deinterlacer))

    def _on_source_event(self, _pad, info, key):
        from gi.repository import Gst
        event = info.get_event()
        if event.type == Gst.EventType.CAPS:
            st = event.parse_caps().get_structure(0)
            self._interlaced[key] = (
                (st.get_string("interlace-mode") or "progressive") != "progressive"
                and deinterlaceable(st.get_string("format")))
        return Gst.PadProbeReturn.OK

    def _on_event(self, _pad, info):
        from gi.repository import Gst
        event = info.get_event()
        if event.type == Gst.EventType.CAPS:
            st = event.parse_caps().get_structure(0)
            ok, height = st.get_int("height")
            trim = ok and height > 8 * EDGE_LINES and any(self._interlaced.values())
            caps = "video/x-raw"
            if trim:
                ok, n, d = st.get_fraction("pixel-aspect-ratio")
                if not ok or not n or not d:
                    n = d = 1
                caps += f",pixel-aspect-ratio={n * (height - 2 * EDGE_LINES)}/{d * height}"
            self.height = height if trim else None
            self._par.set_property("caps", Gst.Caps.from_string(caps))
            for side in ("top", "bottom"):
                self._crop.set_property(side, EDGE_LINES if trim else 0)
        return Gst.PadProbeReturn.OK


def follow_picture_size(element):
    """Let GStreamer's software "deinterlace" *element* use YADIF for SD.
    Its default ("linear") shows only half of the lines at a time, also where
    nothing moves: round logos and letters get steps, plain to see when 576
    lines fill a large screen. YADIF keeps all lines of what stands still. In
    1080i it takes several times the processor time, so HD keeps the default."""
    from gi.repository import Gst
    pspec = element.find_property("method")
    nicks = {v.value_nick: v for v in pspec.enum_class.__enum_values__.values()}
    if "yadif" not in nicks:
        return element
    default = element.get_property("method")

    def on_event(pad, info):
        event = info.get_event()
        if event.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        st = event.parse_caps().get_structure(0)
        ok, height = st.get_int("height")
        want = nicks["yadif"] if ok and height <= SD_LINES else default
        if element.get_property("method") == want:
            return Gst.PadProbeReturn.OK
        # Setting "method" checks it against the format the element holds
        # now (the caps before this event): when no method can work on that
        # format, GStreamer asserts and the whole program aborts. That is
        # the case with P010 (10 bit HEVC from NVDEC, e.g. HotBird 4K1),
        # which "deinterlace" lets pass untouched.
        old = pad.get_current_caps()
        if not deinterlaceable(st.get_string("format")) or (
                old is not None and not deinterlaceable(
                    old.get_structure(0).get_string("format"))):
            return Gst.PadProbeReturn.OK
        element.set_property("method", want)
        return Gst.PadProbeReturn.OK
    element.get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)
    return element


def make_download(backend):
    """The element that brings the decoder's frames into system memory in
    front of GStreamer's software deinterlacer, or None when none is needed.
    NVDEC hands out CUDA memory, which "deinterlace" cannot read: it then
    passes interlaced frames on untouched ("Passthrough because mode=auto and
    unsupported interlaced caps"), and text and logos flicker. cudadownload
    alone keeps the CUDA memory when the next element accepts it, as
    "deinterlace" claims to: the caps filter after it asks for system memory."""
    from gi.repository import GLib, Gst
    if backend == "nvdec" and Gst.ElementFactory.find("cudadownload"):
        # the registry may list it while the CUDA driver no longer loads:
        # playing without it beats building no pipeline at all
        try:
            return Gst.parse_bin_from_description("cudadownload ! capsfilter caps=video/x-raw", True)
        except GLib.Error:
            return None
    return None


def _set_best_method(element):
    """vadeinterlace lists only the methods the driver supports."""
    pspec = element.find_property("method")
    try:
        nicks = {v.value_nick: v for v in pspec.enum_class.__enum_values__.values()}
    except AttributeError:
        return
    for nick in ("motion-adaptive", "motion-compensated"):
        if nick in nicks:
            element.set_property("method", nicks[nick])
            return


def describe(decoder):
    """"vah264dec (VA-API)" for the decoder in use, as (factory, backend)."""
    if not decoder:
        return ""
    name, backend = decoder
    return f"{name} ({NAMES.get(backend, backend)})"
