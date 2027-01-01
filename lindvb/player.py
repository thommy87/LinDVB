# SPDX-License-Identifier: GPL-2.0-or-later
"""Playback with GStreamer playbin.

DVB channels are played from the capture segments through an appsrc, which
gives pause-and-resume timeshift and jumping back and forth for free. Files
and internet streams go to playbin directly.
"""

import os
import re
import threading
import time
import urllib.parse
from fractions import Fraction

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gdk, GLib, GObject, Gst, GstVideo  # noqa: E402

from .nowplaying import RadioTextDecoder, ancillary_tail  # noqa: E402
from .media_info import (AudioTrack, audio_track_labels, hls_has_alternate_audio,  # noqa: E402
                         language_name, preferred_track, AUDIO_LANGUAGE_AUTO,
                         language_track, playback_language, is_audio_description)
from .audioviz import AudioAnalysis, parse_spectrum  # noqa: E402
from .loudness import LoudnessMeter, k_weighting  # noqa: E402
from . import (admix, aribcap, captions, compat, dashlive, debuglog,  # noqa: E402
               flowwatch, hwaccel, passthrough, subrender, trackcatalog, tsclock, vttdraw,
               vttload, widevine, xds)
from .teletext import (DEFAULT_SUBTITLE_PAGES, TeletextPage, subtitle_pages_from_pmt,  # noqa: E402
                       teletext_in_pmt)
from .ca import parse_pmt  # noqa: E402
from .recformat import pmt_described_pids  # noqa: E402
from .tuner import SegmentReader, TS_PACKET  # noqa: E402
from .tvheadend import set_login  # noqa: E402

try:
    gi.require_version("GstMpegts", "1.0")
    from gi.repository import GstMpegts  # noqa: E402
    GstMpegts.initialize()
except (ImportError, ValueError):
    GstMpegts = None

PLAY_FLAGS_VIDEO = 1
PLAY_FLAGS_AUDIO = 2
PLAY_FLAGS_TEXT = 4
# the demuxers whose output the debug log notes when the picture stands
# still with subtitles on (lindvb.flowwatch)
FLOW_DEMUXERS = ("hlsdemux2", "dashdemux2", "hlsdemux", "dashdemux")
# LinDVB's WebVTT drawer: how often it looks whether the video clock has its
# offset, and after how many looks with the picture going on it gives up
VTT_CLOCK_LOOK_MS = 250
VTT_CLOCK_LOOKS = 40
BUFFER_CUE_WINDOW = 12          # s read before the start for the cues running there
BUFFER_CUE_PIDS_MS = 1000       # how often, and how many times, the player looks
BUFFER_CUE_PIDS_LOOKS = 30      # whether the renditions in the buffer became known
PLAY_FLAGS_VIS = 8
# DASH subtitles switched on during playback are fetched again with a seek
# (Player._fetch_subtitles_again) once the subtitle overlay stands: it is
# looked for this often (ms), for this long (s)
SUBTITLE_OVERLAY_POLL_MS = 50
SUBTITLE_OVERLAY_WAIT_S = 1.0

SPECTRUM_BINS = 256
SPECTRUM_INTERVAL = 33_333_333      # ns, 30 updates per second
# hlsdemux2 / dashdemux2: start on a good quality (see lindvb.ipstream)
from .ipstream import (adaptive_demux_settings, META_REPEAT, REFUSED_CODES, Retry,  # noqa: E402
                       fetch_manifest, find_meta, host_addresses, rendition_for_pid,
                       resolve_redirects, setup_http_source)
from .streaminfo import (handover_master, hls_stream_name, parse_dash_audio, parse_hls,  # noqa: E402
                         without_variant_sound)
from . import i18n, streamquality  # noqa: E402
from .i18n import _  # noqa: E402

EQ_BANDS = ["29 Hz", "59 Hz", "119 Hz", "237 Hz", "474 Hz",
            "947 Hz", "1.9 kHz", "3.8 kHz", "7.5 kHz", "15 kHz"]


def subtitle_font_desc(settings, base_points=18):
    """Pango font for the text subtitles GStreamer draws into the video, or
    None to keep GStreamer's own choice (both preferences untouched)."""
    family = str(settings.get("subtitle_font") or "").strip()
    try:
        scale = max(50, min(300, int(settings.get("subtitle_scale", 100))))
    except (TypeError, ValueError):
        scale = 100
    if not family and scale == 100:
        return None
    return f"{family or 'Sans'} {max(6, round(base_points * scale / 100))}"


_DECODERS = {}


def _has_decoder(caps):
    """A GStreamer decoder takes *caps* (cached: the registry is asked once
    per format)."""
    if caps not in _DECODERS:
        try:
            factories = Gst.ElementFactory.list_get_elements(
                Gst.ELEMENT_FACTORY_TYPE_DECODER, Gst.Rank.MARGINAL)
            _DECODERS[caps] = bool(Gst.ElementFactory.list_filter(
                factories, Gst.Caps.from_string(caps), Gst.PadDirection.SINK, False))
        except Exception:  # noqa: BLE001 - an odd registry: rather list it than hide it
            _DECODERS[caps] = True
    return _DECODERS[caps]


trackcatalog.has_decoder = _has_decoder


def _codec_from_caps(st):
    """A codec name from caps alone (a stream without codec tag): MPEG audio
    by its version and layer, so the OSD says AAC or MP2 and not "mpeg"."""
    name = st.get_name()
    if name == "audio/mpeg":
        ok, version = st.get_int("mpegversion")
        if ok and version in (2, 4):
            return "MPEG-4 AAC"
        ok, layer = st.get_int("layer")
        if ok and layer in (1, 2, 3):
            return f"MPEG-1 Layer {layer}"
    return name.split("/")[-1]


def _describes_video(media):
    """An HLS rendition (EXT-X-MEDIA) marked as audio description."""
    return "public.accessibility.describes-video" in ((media or {}).get("characteristics") or "")


# the debug log's name for the track catalog lines (stage D, shadow mode)
_TRACKS_LOG = "Tracks"


def _pid_of(stream_id):
    """The PID at the end of a tsdemux stream id (".../00000101"), or -1."""
    tail = (stream_id or "").rsplit("/", 1)[-1].split(":")[-1]
    try:
        return int(tail, 16) if 1 <= len(tail) <= 8 else -1
    except ValueError:
        return -1


def _has_playbin3():
    return Gst.ElementFactory.find("playbin3") is not None


def _is_dash_url(uri):
    return ".mpd" in (uri or "").split("?")[0].lower()


def _is_hls_url(uri):
    return uri.startswith(("http://", "https://")) and "m3u8" in uri.lower()


def _fetch_text(url, limit=256 * 1024, timeout=4, quality="auto"):
    """(text, data: address to play instead or None, why) of an HLS
    playlist; the data: address when GStreamer cannot start from the address
    itself (lindvb.streaminfo.handover_master)."""
    text, final, compressed = fetch_manifest(url, limit, timeout)
    return (text, *handover_master(text, final, compressed, quality))


def _recording_subtitles(uri):
    """The URI of the subtitle file LinDVB wrote beside the recording *uri*
    (the first one), or None."""
    if not uri.startswith("file://"):
        return None
    try:
        from .library import subtitle_files
        files = subtitle_files(Gst.uri_get_location(uri))
    except (OSError, ValueError, TypeError):
        return None
    return Gst.filename_to_uri(str(files[0])) if files else None


def _recording_subtitles_label(uri, sub):
    """The menu entry of the .srt beside a recording: the rendition's name
    in it (``Film.Untertitel deutsch.srt``), else "Subtitles (SRT)"."""
    try:
        rec = Gst.uri_get_location(uri)
        name = Gst.uri_get_location(sub).rsplit("/", 1)[-1][:-len(".srt")]
        stem = rec.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    except (TypeError, ValueError):
        return _("Subtitles (SRT)")
    extra = name[len(stem) + 1:] if name.startswith(stem + ".") else ""
    return extra or _("Subtitles (SRT)")


def enable_ttml():
    """EBU-TT-D subtitles in DASH (DTVP IT-3, IT-16). GStreamer's TTML parser
    and renderer have rank "none", so playbin leaves TTML subtitle streams
    out; with a rank they are found and drawn over the video. Returns whether
    both elements are installed."""
    ok = True
    for name in ("ttmlparse", "ttmlrender"):
        f = Gst.ElementFactory.find(name)
        if f is None:
            ok = False
        elif f.get_rank() < Gst.Rank.PRIMARY:
            f.set_rank(Gst.Rank.PRIMARY)
    if ok:
        from . import contentguide
        contentguide.INTERNET_SUBTITLES = True
    return ok


def _caption_renderer(key):
    """(renderer, format, track origin, name) of the closed captions *key*
    of the subtitle menu: a CEA-708 service, or minus a CEA-608 channel."""
    if key > 0:
        return subrender.Cea708Renderer, subrender.CEA708, f"cc:{key}", f"service {key}"
    return subrender.Cea608Renderer, subrender.CEA608, f"cc:CC{-key}", f"CC{-key}"


def _inside_demuxer(element):
    """Is *element* inside an adaptive demuxer (hlsdemux2 puts a tsdemux
    in a parsebin of its own)?"""
    parent = element.get_parent()
    while parent is not None:
        f = parent.get_factory() if hasattr(parent, "get_factory") else None
        if f is not None and f.get_name() in FLOW_DEMUXERS:
            return True
        parent = parent.get_parent()
    return False


def _track_gpu_element(_bin, _sub, element):
    """deep-element-added in debug mode: count the GPU elements (decoders,
    vapostproc, ... of any GPU interface) until they are finalized."""
    f = element.get_factory()
    if f is not None and hwaccel.backend_of(f.get_plugin_name()) != "software":
        debuglog.track(element, f.get_name())


# GPU connections the GPU elements share through a GstContext (the VA-API
# display, the GL display, ...): the object that holds the driver's resources
_GPU_CONTEXTS = {"gst.va.display.handle": ("gst-display", "VA display"),
                 "gst.vulkan.device": ("device", "Vulkan device"),
                 "gst.gl.GLDisplay": ("gst.gl.GLDisplay", "GL display")}


def _track_gpu_context(_bus, msg):
    """have-context in debug mode: count the GPU connection in it until it
    is finalized (does one stay while the pipelines go?)."""
    ctx = msg.parse_have_context()
    field, kind = _GPU_CONTEXTS.get(ctx.get_context_type() if ctx else "", (None, None))
    if field is None:
        return
    try:
        obj = ctx.get_structure().get_value(field)
    except (TypeError, ValueError):
        return
    if isinstance(obj, GObject.Object):
        debuglog.track(obj, kind)


def held_contexts(sink):
    """The GstContext types the video sink (kept from pipeline to pipeline)
    and the sinks inside it hold, for the debug log."""
    types = set()
    for el in _sink_candidates(sink):
        if hasattr(el, "get_contexts"):
            types.update(c.get_context_type() for c in el.get_contexts())
    return sorted(types)


def source_scan(caps):
    """{'interlace-mode': ..., 'field-order': ...} of raw video ``caps`` as
    the decoder hands them on; empty without caps or the fields."""
    out = {}
    if caps is None or not caps.get_size():
        return out
    s = caps.get_structure(0)
    if not s.get_name().startswith("video/x-raw"):
        return out
    for k in ("interlace-mode", "field-order"):
        if s.has_field(k):
            v = s.get_value(k)
            out[k] = v if isinstance(v, str) else str(v)
    return out


def output_label(kind):
    """How the picture reaches the screen (VideoBin.kind), for the analyser."""
    if kind == "copy":
        return _("frame by frame copied")
    if "OpenGL" in kind:
        return _("through the graphics card (gtk4paintablesink, OpenGL)")
    return kind


def gl_output_error(video, msg, dbg):
    """The error *msg* (debug text *dbg*) is one of the guarded GPU video
    output in VideoBin *video*: from inside it, or a picture it refused."""
    return video.guarded and (_inside(msg.src, video.sink) or "not-negotiated" in (dbg or ""))


def damaged_picture_error(msg, dbg, decoder):
    """The error *msg* of the GPU video output is a picture it could not read
    because the graphics card had failed to decode it (bad reception:
    "vaSyncSurface: internal decoding error"). *decoder*: Player.video_decoder.
    The output itself works; copying skips such a picture."""
    f = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
    return f is not None and f.get_name() == "gluploadelement" and \
        "prepare_output_buffer" in (dbg or "") and \
        decoder is not None and decoder[1] not in (None, "", "software")


def _inside(el, container):
    """*el* is *container* or one of the elements in it (at any depth)."""
    while el is not None:
        if el is container:
            return True
        el = el.get_parent()
    return False


def _sink_candidates(sink):
    """The video sink and the sinks inside it (glsinkbin's "sink", appsink in a
    bin, glsinkbin in the bin of VideoBin's *system_memory*)."""
    out = [sink]
    if sink.find_property("sink"):
        inner = sink.get_property("sink")
        if inner is not None:
            out.append(inner)
    if isinstance(sink, Gst.Bin):
        it = sink.iterate_sinks()
        while True:
            res, el = it.next()
            if res != Gst.IteratorResult.OK:
                break
            out += [e for e in _sink_candidates(el) if e not in out]
    return out


def _system_memory_bin(sink):
    """*sink* behind a capsfilter for frames in system memory, in a bin."""
    bin_ = Gst.Bin.new("videoout")
    caps = Gst.ElementFactory.make("capsfilter")
    caps.set_property("caps", Gst.Caps.from_string("video/x-raw"))
    bin_.add(caps)
    bin_.add(sink)
    caps.link(sink)
    bin_.add_pad(Gst.GhostPad.new("sink", caps.get_static_pad("sink")))
    return bin_


def black_borders(data, w, h, stride, threshold=24):
    """(top, bottom, left, right) fractions of rows/columns darker than *threshold*
    (luma 0..255) at the edges of a grey picture: letterbox and pillarbox bars."""
    if w <= 0 or h <= 0 or len(data) < stride * h:
        return None

    def row_dark(y):
        row = data[y * stride:y * stride + w]
        return max(row) < threshold + 16 and sum(row) / w < threshold

    def col_dark(x):
        col = data[x:stride * h:stride]
        return max(col) < threshold + 16 and sum(col) / h < threshold

    if all(row_dark(y) for y in range(0, h, max(1, h // 8))):
        return None                     # a black picture says nothing about bars
    top = 0
    while top < h // 2 and row_dark(top):
        top += 1
    bottom = 0
    while bottom < h // 2 and row_dark(h - 1 - bottom):
        bottom += 1
    left = 0
    while left < w // 2 and col_dark(left):
        left += 1
    right = 0
    while right < w // 2 and col_dark(w - 1 - right):
        right += 1
    return top / h, bottom / h, left / w, right / w


def http_status(err, debug=""):
    """The HTTP status in a GStreamer error, or None."""
    m = re.search(r"\((40[134]|410|451)\)", f"{err.message} {debug or ''}")
    return int(m.group(1)) if m else None


def refused_host(debug=""):
    """The host of the address a GStreamer HTTP error names, or None."""
    m = re.search(r"URL:\s*(\S+?)(?:,|\s|$)", debug or "")
    return urllib.parse.urlsplit(m.group(1)).hostname if m else None


def redirect_target(debug=""):
    """The address souphttpsrc names in "Redirect to: …", or None."""
    m = re.search(r"Redirect to:\s*(\S+?)\)?\s*$", (debug or "").strip(), re.M)
    return m.group(1) if m else None


def describe_error(err, debug=""):
    """A readable text for a GStreamer error; HTTP refusals get their reason."""
    code = http_status(err, debug)
    if code is not None:
        if code in REFUSED_CODES:
            host = refused_host(debug)
            who = host or "The server"
            return (f"{who} refused the stream (HTTP {code}). It may be "
                    "limited to certain countries or devices.")
        return f"The stream was not found on the server (HTTP {code})."
    if widevine.is_decrypt_error(err):
        return widevine.describe(err.message)
    return err.message


def ssm_rtp_to_udp(url):
    """rtp://source@group:port (source-specific multicast) -> (udp uri, source)."""
    m = re.match(r"(rtp|udp)://(?:([^@/]+)@)?([^:/]+):(\d+)", url)
    if not m:
        return url, None
    return f"udp://{m.group(3)}:{m.group(4)}", m.group(2)


# bytes read from the start of a TS recording for its track catalog
# (lindvb.catalogbuffer): it comes every 2 s, so a few seconds are enough
FILE_CATALOG_READ = TS_PACKET * 4096 * 16


def _held_catalog(buf, pmt):
    """The track catalog of *buf* ((PMT CRC, [Track]) from the buffer or a
    recording) while the PMT section *pmt* it was built with plays, else None."""
    if buf is None or not pmt:
        return None
    from .catalogbuffer import pmt_crc
    return list(buf[1]) if buf[0] == pmt_crc(pmt) else None


class Feeder(threading.Thread):
    """Pushes TS data from a SegmentReader into an appsrc, blocking when full.

    *on_meta(offset, fields)* gets the song title packets of internet radio
    (lindvb.ipstream.META_PID) with their byte offset in the capture.
    *on_cue(pid, start, end, text, epoch)* the subtitle cues in the buffer
    (lindvb.cuebuffer); *before* is a SegmentReader a little before the
    start, read for the cues that began there (and closed) first.
    *on_catalog(pmt_crc, tracks)* gets the track catalogs in the buffer
    (lindvb.catalogbuffer)."""

    def __init__(self, reader, appsrc, on_meta=None, on_cue=None, before=None,
                 on_catalog=None):
        super().__init__(daemon=True)
        self.reader, self.appsrc = reader, appsrc
        self.on_meta = on_meta
        self.on_cue = on_cue
        self.on_catalog = on_catalog
        self._catalogs = None
        if on_catalog is not None:
            from .catalogbuffer import CatalogReader
            self._catalogs = CatalogReader()
        self._before = before
        self._cues = None
        if on_cue is not None:
            from .cuebuffer import CueFinder
            self._cues = CueFinder()
        self.running = True

    def _read_before(self):
        """The bytes before the start, for the cues running there."""
        before, self._before = self._before, None
        try:
            while self.running and before.offset < self.reader.offset:
                data = before.read(min(TS_PACKET * 512, self.reader.offset - before.offset))
                if not data:
                    break
                self._cues.before(data)
        finally:
            before.close()

    def _find_cues(self, data):
        try:
            for cue in self._cues.feed(data):
                self.on_cue(*cue)
        except Exception as e:  # noqa: BLE001 - the subtitles must never cost the picture
            self._cues = None
            debuglog.write("Player", f"subtitles from the buffer: {e}")

    def _find_catalogs(self, data):
        try:
            for _pos, crc, tracks in self._catalogs.feed(data):
                self.on_catalog(crc, tracks)
        except Exception as e:  # noqa: BLE001 - the catalog must never cost the picture
            self._catalogs = None
            debuglog.write("Player", f"track catalog from the buffer: {e}")

    def run(self):
        if self._before is not None and self._cues is not None:
            try:
                self._read_before()
            except Exception as e:  # noqa: BLE001
                debuglog.write("Player", f"subtitles from the buffer: {e}")
        while self.running:
            data = self.reader.read()
            if data is None:
                self.appsrc.emit("end-of-stream")
                break
            if not data:
                time.sleep(0.03)
                continue
            if self.on_meta is not None:
                start = self.reader.offset - len(data)
                for pos, fields in find_meta(data):
                    self.on_meta(start + pos, fields)
            if self._cues is not None:
                self._find_cues(data)
            if self._catalogs is not None:
                self._find_catalogs(data)
            if self.appsrc.emit("push-buffer", Gst.Buffer.new_wrapped(data)) != Gst.FlowReturn.OK:
                break
        self.reader.close()
        if self._before is not None:
            self._before.close()

    def stop(self):
        self.running = False


def capture_buffer(end, read_offset, level, limit, byte_rate):
    """Buffer of an internet channel played from its capture: the bytes in the
    capture not yet read by the Feeder plus those waiting in the appsrc.
    *percent* is that against the appsrc's size (a full appsrc = 100 %),
    *left_ms* the playing time it holds at the stream's byte rate."""
    ahead = max(0, int(end) - int(read_offset)) + max(0, int(level or 0))
    out = {"ahead_bytes": ahead}
    if limit:
        out["percent"] = min(100, round(ahead * 100 / limit))
    if byte_rate and byte_rate > 0:
        out["left_ms"] = int(ahead * 1000 / byte_rate)
        out["out"] = byte_rate
    return out


# An internet channel played from its capture (lindvb.ipstream) whose stream
# comes in slower than it plays (issue 205: a 1080p stream over a slow line,
# 8.7 s of picture in 10.7 s) ran dry while the pipeline clock went on: the
# sound came late and was dropped, and it stayed silent. The player now
# waits, paused, once the buffer ahead is empty and goes on when it holds
# DRY_RESUME_SECONDS again, as a player of a plain HLS address does.
DRY_LOOK_MS = 200
DRY_EMPTY_BYTES = TS_PACKET * 64         # about 12 KB: nothing left ahead
DRY_RESUME_SECONDS = 3.0
# A line that cannot carry the stream runs dry again and again (every 15 s
# with 3 s waits). Each time it runs dry within DRY_AGAIN_SECONDS of going
# on, the reserve to wait for doubles, up to DRY_RESUME_MAX: fewer, longer
# waits. After DRY_CALM_SECONDS without running dry it is back to the start.
DRY_RESUME_MAX = 24.0
DRY_AGAIN_SECONDS = 60.0
DRY_CALM_SECONDS = 120.0


def dry_reserve(reserve, since_going_on, start=DRY_RESUME_SECONDS, most=DRY_RESUME_MAX,
                again=DRY_AGAIN_SECONDS, calm=DRY_CALM_SECONDS):
    """The reserve (s) to wait for when the stream ran dry once more,
    *since_going_on* s after playback last went on (None: the first time)."""
    if since_going_on is None or since_going_on >= calm:
        return start
    if since_going_on < again:
        return min(most, reserve * 2)
    return reserve


def dry_step(holding, ahead, byte_rate, empty=DRY_EMPTY_BYTES, resume=DRY_RESUME_SECONDS):
    """One look at the buffer of an internet channel played from its capture.
    *holding*: playback waits for data; *ahead*: the bytes ready ahead of it
    (capture_buffer); *byte_rate*: the stream's bytes per second. Returns
    (holding, percent): whether to wait (now), and how full the reserve to
    go on with is (100 when playing)."""
    target = max(1.0, resume * max(1.0, byte_rate or 0))
    if not holding and ahead > empty:
        return False, 100
    if ahead >= target:
        return False, 100
    return True, min(99, int(ahead * 100 / target))


def display_size(s):
    """(width, height) of a video caps structure as it is shown: the width
    stretched by the pixel aspect ratio, so 720x576 at 64/45 (SD 16:9) is
    1024x576. Without a pixel-aspect-ratio field the pixels count as square."""
    w, h = s.get_int("width")[1], s.get_int("height")[1]
    ok, n, d = s.get_fraction("pixel-aspect-ratio")
    if ok and n > 0 and d > 0 and n != d:
        w = round(w * n / d)
    return w, h


# Packages that bring gtk4paintablesink themselves, built from Ubuntu's Rust
# sources for them (concept §10). It can be switched off there; the system
# packages use it whenever it is installed.
SINK_PACKAGES = ("AppImage", "Snap")
# LINDVB_VIDEO_OUTPUT=gl or =copy overrides the setting (for tests and bug reports)
VIDEO_OUTPUT_ENV = "LINDVB_VIDEO_OUTPUT"
_gl_output_failed = False       # the GPU video output failed in this session


# stopping pipelines without hanging the UI: lindvb.pipestop (the names stay
# here for the callers and tests that use them)
from .pipestop import STOP_TIMEOUT, stuck as _stuck_pipelines  # noqa: E402,F401
from . import pipestop  # noqa: E402


def stop_pipeline(pipeline, timeout=None, what="pipeline"):
    """lindvb.pipestop.stop_pipeline with this module's STOP_TIMEOUT."""
    return pipestop.stop_pipeline(pipeline, STOP_TIMEOUT if timeout is None else timeout, what)


def gtk4_sink_wanted(settings):
    """Whether VideoBin may use gtk4paintablesink: never without it, never after
    it failed in this session, not when switched off in SINK_PACKAGES, else
    always (as before)."""
    if _gl_output_failed or Gst.ElementFactory.find("gtk4paintablesink") is None:
        return False
    forced = os.environ.get(VIDEO_OUTPUT_ENV, "").strip().lower()
    if forced in ("gl", "copy"):
        return forced == "gl"
    if compat.bundled() in SINK_PACKAGES:
        return bool(settings.get("video_output_gl", True))
    return True


def gl_output_failed():
    """The GPU video output failed: the rest of the session copies."""
    global _gl_output_failed
    _gl_output_failed = True


class VideoBin:
    """Video sink for GTK 4: gtk4paintablesink if present (and *gtk4*), else
    appsink -> GdkTexture.

    In SINK_PACKAGES gtk4paintablesink is guarded (``guarded``): it is used only
    with OpenGL (glsinkbin) and goes back to the appsink when GDK has no GL
    context; Player falls back to the appsink when it fails while playing.

    *system_memory*: the sink takes frames in system memory only. The player
    needs it: its video filter (lindvb.player.Player._build) hands on frames
    in system memory, but playbin asks the video sink alone which frames it
    takes while it picks the decoder. glsinkbin takes graphics buffers
    (DMABuf), so vah264dec chose them, the filter could not pass them on and
    the picture failed (not-negotiated) on Intel graphics."""

    def __init__(self, picture, gtk4=True, system_memory=False):
        self.picture = picture
        self.guarded = False
        self.kind = "copy"          # how the picture reaches GTK, for the log
        sink = Gst.ElementFactory.make("gtk4paintablesink") if gtk4 else None
        if sink is not None and compat.bundled() in SINK_PACKAGES:
            sink = self._guarded_sink(sink)
        if sink is not None:
            self.kind = "gtk4paintablesink"
            picture.set_paintable(sink.get_property("paintable"))
            glsink = Gst.ElementFactory.make("glsinkbin")
            if glsink is not None:
                glsink.set_property("sink", sink)
                self.sink = glsink
                self.kind += " (OpenGL)"
            else:
                self.sink = sink
            if system_memory:
                self.sink = _system_memory_bin(self.sink)
            return
        bin_ = Gst.Bin.new("videoout")
        conv = Gst.ElementFactory.make("videoconvert")
        # A GdkMemoryTexture has square pixels. Anamorphic pictures (SD 16:9
        # as 720x576 with pixel-aspect-ratio 64/45, HD as 1440x1080 with 4/3)
        # would be shown squeezed, so videoscale stretches them to square
        # pixels first (720x576 16:9 -> 1024x576). gtk4paintablesink above
        # applies the pixel aspect ratio itself.
        scale = Gst.ElementFactory.make("videoscale")
        appsink = Gst.ElementFactory.make("appsink")
        # Opaque formats: visualisers such as GOOM leave junk in the padding
        # byte, which RGBA would turn into transparency.
        if hasattr(Gdk.MemoryFormat, "R8G8B8X8"):
            self._format, caps = Gdk.MemoryFormat.R8G8B8X8, "RGBx"
        else:
            self._format, caps = Gdk.MemoryFormat.R8G8B8, "RGB"
        appsink.set_property("caps", Gst.Caps.from_string(
            f"video/x-raw,format={caps},pixel-aspect-ratio=1/1"))
        appsink.set_property("emit-signals", True)
        appsink.set_property("max-buffers", 2)
        appsink.set_property("drop", True)
        appsink.connect("new-sample", self._on_sample)
        chain = [conv] + ([scale] if scale is not None else []) + [appsink]
        for e in chain:
            bin_.add(e)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        bin_.add_pad(Gst.GhostPad.new("sink", conv.get_static_pad("sink")))
        self.sink = bin_
        self._pending = None

    def _guarded_sink(self, sink):
        """*sink* when GDK gave it an OpenGL context (it then gets the frames
        as GL textures, decoded on the GPU without a copy), else None: the
        appsink, which every system has used so far."""
        paintable = sink.get_property("paintable")
        if paintable is None or not paintable.find_property("gl-context") or \
                paintable.get_property("gl-context") is None or \
                Gst.ElementFactory.find("glsinkbin") is None:
            debuglog.write("Player", "video output through the graphics card: "
                                     "no OpenGL, the frames are copied")
            return None
        self.guarded = True
        return sink

    def _on_sample(self, appsink):
        sample = appsink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        caps = sample.get_caps()
        info = GstVideo.VideoInfo.new_from_caps(caps)
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            # bytes() first: with gst-python installed, mapinfo.data is a
            # memoryview, which GLib.Bytes.new() reads element by element
            # (129 ms for one 720p frame instead of 0.5 ms, so the picture
            # stuttered and one core was busy; without gst-python it is bytes
            # already and bytes() keeps it as it is)
            data = GLib.Bytes.new(bytes(mapinfo.data))
            buf.unmap(mapinfo)
            first = self._pending is None
            self._pending = (data, info.width, info.height, info.stride[0])
            if first:
                GLib.idle_add(self._show)
        return Gst.FlowReturn.OK

    def _show(self):
        pending, self._pending = self._pending, None
        if pending:
            data, w, h, stride = pending
            tex = Gdk.MemoryTexture.new(w, h, self._format, data, stride)
            self.picture.set_paintable(tex)
        return False


class Player(GObject.Object):
    cc = None                    # captions.CaptionOverlay of the current pipeline
    xds = None                   # xds.XdsDecoder: programme data in field 2 of the captions
    __gsignals__ = {
        "state": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "error": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        # a GStreamer visualiser failed (message); playback goes on without it
        "vis-error": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "tracks": (GObject.SignalFlags.RUN_LAST, None, ()),
        "eos": (GObject.SignalFlags.RUN_LAST, None, ()),
        # a GPU video decoder failed and was switched off (interface name, e.g.
        # "VA-API"); playback goes on with the next one or in software
        "hw-fallback": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        # teletext subtitle text to show over the video ("" clears it)
        "subtitle-text": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        # closed captions (CEA-608/708) to show over the video, in rows as a
        # TV shows them: left-aligned, never wrapped ("" clears them)
        "caption-text": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        # something the user should know about what plays (status line)
        "notice": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        # what is playing (dict: title, artist, album, year, track, image,
        # organization, radiotext); sent again whenever it changes
        "metadata": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # how full the network buffer of an internet stream is (0..100)
        "buffering": (GObject.SignalFlags.RUN_LAST, None, (int,)),
        # an internet stream played directly lost its connection: (seconds
        # until it is opened again, the reason); "reconnected" when it plays
        "reconnecting": (GObject.SignalFlags.RUN_LAST, None, (int, str)),
        "reconnected": (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, picture, settings):
        super().__init__()
        self.settings = settings
        enable_ttml()
        self.apply_decoder_setting()
        self.video_decoder = None       # (factory, backend) decoding the video now
        self.video_deinterlacer = None  # factory name of the deinterlacer in use
        self._broken_told = set()       # GPU interfaces already reported as not loading
        self._vfilter = None            # the video filter bin (deinterlacer, ...)
        self._edge_trim = None          # hwaccel.EdgeTrim behind the software deinterlacer
        self.video = VideoBin(picture, gtk4_sink_wanted(settings), system_memory=True)
        debuglog.write("Player", f"video output: {self.video.kind}")
        self.playbin = None
        self.video_off = False          # "Video Off (audio only)": kept across rebuilds
        self._audio_pref_done = False   # preferred audio format applied for this stream
        self._auto_audio = -1           # the track chosen for the channel or file
        self.radio = False              # a radio channel plays: no passthrough (visualisations)
        self.passthrough_formats = ()   # formats going undecoded to the receiver now
        self.feeder = None
        self.capture = None
        self.sid = 0
        self.uri = None
        self.paused = False
        self.rate = 1.0
        self._delay, self._paused_at = 0.0, None
        self.eq_gains = [0.0] * 10
        self.balance = {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "hue": 0.0}
        self._volume = settings["volume"]
        self._mute = False
        # teletext subtitles: decoded inside playbin from tsdemux's teletext pad
        self.ttx_page = 0               # selected subtitle page, 0 = off
        self._ttx_dec = None
        self._ttx_present = False       # the stream carries teletext
        self._ttx_pages = []            # TeletextPage from the PMT
        self._ttx_in_pmt = False        # the PMT announces a teletext stream
        self._ttx_last = ""
        # stage F: the teletext renderer, in the shadow of this path while
        # debug mode is on (lindvb.subrender)
        self._ttx_shadow = None
        self._ttx_cmp = None
        self._cc_shadow = None          # (CaptionOverlay, [(renderer, CaptionShadow)]) in debug mode
        self._cc_draw = None            # (Cea708/608Renderer, CaptionDrawer, CaptionShadow or None)
        self._cue_shadow = None         # and the text cue renderer (WebVTT)
        self._cue_cmp = None
        self._cue_drawer = None         # draws its cues at their time (stage F)
        self._dvbsub_shadow = None      # and the DVB-SUB renderer: (renderer, DvbSubShadow)
        self._dvbsub_restart = False
        self._flow = None               # debug mode: what flows from the demuxer and the overlay
        self._ts_clocks = []            # debug mode: tsclock.TsClock of each tsdemux in hlsdemux2
        self._vtt = None                # debug mode: (WebVttLoader, VttShadow) beside hlsdemux2
        self._vtt_draw = None           # (WebVttLoader, VttDraw, stream id): LinDVB draws them
        self._vtt_old_path = False      # this stream's WebVTT has no MPEG-TS time: hlsdemux2's
        # the subtitles the user picked for this channel or file: None (off),
        # ("text", stream name or index), ("ttx", page) or ("cc", service).
        # Every channel starts with them off.
        self._sub_choice = None
        self._want_rendition = None     # (TYPE, NAME) to pick once playbin3 offers it
        self.renditions = {}            # HLS address -> its EXT-X-MEDIA renditions
        # HLS/DASH address -> its picture variants (lindvb.streamquality.variants)
        self.variants = {}
        # the quality choice for the stream played next (lindvb.streamquality)
        self.stream_quality = "auto"
        self._cc_pmt = {}               # caption services the PMT names {service: language}
        self._ad_pids = set()           # audio description PIDs the PMT names
        self._catalog_key = None        # what the track catalog was built from
        self._catalog = []
        self._admix = None              # lindvb.admix.AdMix: a narration mixed in
        self._admix_track = None        # the catalog id of that narration
        self._admix_choice = None       # the narration chosen (kept over jumps)
        self._duck = None               # the volume that turns the main sound down
        self._duck_probe = 0
        self._pmt_raw = b""             # the PMT section of what plays (track catalog)
        # the track catalog the buffer or recording holds (lindvb.catalogbuffer):
        # (CRC of the PMT it was built with, [Track]), or None
        self._buf_catalog = None
        self._catalog_logged = None     # what the debug log last said about the catalog
        self._catalog_timer = 0
        # Internet streams with the audio in separate HLS renditions run on
        # playbin3: the old hlsdemux in playbin lines those renditions up by
        # playlist position instead of by timestamp, which puts sound and
        # picture apart by up to a segment (seconds). hlsdemux2 syncs on PTS.
        self._pb3 = False
        self._collection = None         # playbin3: Gst.StreamCollection
        self._selected = set()          # playbin3: ids of the selected streams
        # the capture learns which tracks play (lean buffer, stage G)
        self.connect("tracks", lambda *_a: self._tell_capture_tracks())
        self._token = 0                 # bumps on every play/stop, cancels stale probes
        self._hls_alt_audio = {}        # url -> master playlist has audio renditions
        self._hls_quality = {}          # url -> the picture quality it was looked at for
        self._hls_unpacked = {}         # url -> data: address of its compressed playlist
        self._dash_local = {}           # url -> its manifest rewritten (lindvb.dashlive), or None
        self._fallback_done = False
        self._error_token = -1          # playback that already reported an error
        self._resolve_token = -1        # playback whose address was resolved once
        self._refused_token = -1        # playback whose refusal was reported
        self._hw_error_token = -1       # playback whose GPU decoder failed
        self._video_error_token = -1    # playback whose GPU video output failed
        self._copy_until_stop = False   # copy the frames of this channel (damaged picture)
        self._empty_start_capture = None  # capture started again after an empty start
        self._tracks_pending = False
        self.audio_delay_ms = 0         # + = audio later, - = audio earlier
        # radio visualisations: audio analysis tap, or a GStreamer visualiser
        self.analysis = AudioAnalysis()
        self._analyze = False
        self.spectrum = None
        self.vis_factory = None         # () -> Gst.Element for playbin's vis-plugin
        # plugin playback effects: an object with make_effects("audio"|"video")
        # (the PluginManager); their elements go into the filter bins
        self.effects = None
        self._vis_element = None
        self._vis_error_token = None
        self._pending_seek = None
        self.metadata = {}
        self.own_titles = False         # the stream names its songs (_update_metadata)
        # channel analysis (lindvb.analysis): the transport stream of internet
        # channels as it reaches tsdemux, the loudness of the sound and the
        # statistics of adaptive streams
        self._ts_taps = ()
        self.loudness = LoudnessMeter()
        self._measure_loudness = False
        self._measure_captions = False
        self._level_elements = []
        self.fragments = []              # recent (uri, bytes, seconds) of HLS/DASH
        self.rebuffers = 0
        self._played = False             # this stream reached PLAYING once
        # reconnecting an internet stream that broke (lindvb.ipstream.Retry)
        self._retry = None
        self._reconnecting = False
        self._reconnect_timer = 0
        # song titles of internet radio from the buffer: (offset, fields) the
        # feeder found ahead of what plays, shown once playback gets there
        self._meta_queue = []
        self._meta_lock = threading.Lock()
        self._meta_timer = 0
        # waiting for an internet stream that came in too slowly (dry_step)
        self._dry_timer = 0
        self._dry_since = None           # time.time() since playback waits
        self._dry_reserve = DRY_RESUME_SECONDS   # s to wait for (dry_reserve)
        self._dry_went_on = None         # time.time() playback last went on
        self._dry_capture = None         # the capture these belong to
        self._bcues = None              # the subtitle cues in the buffer (vttdraw.BufferCues)
        self._arib_tracks = []          # ARIB captions: [(PID, language number, code)]
        self._arib = None               # and their renderer (subrender.AribRenderer)
        self._arib_demux = None         # the tsdemux it reads in front of, when shown
        self._arib_probe_id = 0
        self._arib_clock = None
        self._arib_own_clock = None

    # -- pipeline -----------------------------------------------------------

    def _tell_broken_decoders(self):
        """Report once in the status bar a GPU interface the setting would use
        whose plugin no longer loads (hwaccel.available): the video is then
        decoded by the next decoder, finally in software."""
        hwaccel.available()
        use = hwaccel.order(self._decoder_mode())
        for b in sorted(hwaccel.broken() - self._broken_told):
            self._broken_told.add(b)
            if b in use:
                debuglog.write("Player", f"{hwaccel.NAMES.get(b, b)} decoders are listed "
                                         "but do not load; using the next decoder")
                self.emit("hw-fallback", hwaccel.NAMES.get(b, b))

    def _build(self, pb3=False):
        self._teardown()
        self._tell_broken_decoders()
        self.video_decoder = None
        self._pb3 = bool(pb3)
        self._dash = False              # dashdemux plays (classic playbin)
        self._collection, self._selected = None, set()
        self.fragments = []
        self.rebuffers = 0
        self._played = False
        pb = Gst.ElementFactory.make("playbin3" if pb3 else "playbin", "player")
        if debuglog.enabled():
            # do old pipelines and their GPU elements go? (graphics buffers
            # piled up with VA-API, most with vadeinterlace)
            debuglog.track(pb, "pipeline")
            pb.connect("deep-element-added", _track_gpu_element)
            self._cue_shadow_hook(pb)
            self._dvbsub_shadow_hook(pb)
            self._flow_hook(pb)
        self._ts_clock_hook(pb)
        self._arib_hook(pb)
        widevine.prepare()              # the decryptor, should the stream need it
        pb.connect("deep-element-added", self._on_drm_element)
        pb.set_property("video-sink", self.video.sink)
        # subtitles start switched off; the user turns them on in Subtitles
        if not self._text_wanted():
            pb.set_property("flags", pb.get_property("flags") & ~PLAY_FLAGS_TEXT)
        vf = Gst.Bin.new("vfilter")
        head, middle = [], [Gst.ElementFactory.make("videoconvert")]
        self.video_deinterlacer = None
        self._edge_trim = None
        if self.settings["deinterlace"]:
            gpu = hwaccel.preferred(self._decoder_mode(), hwaccel.available())
            deint = hwaccel.make_deinterlacer(gpu)
            if deint is not None:
                self.video_deinterlacer = deint.get_factory().get_name()
                _track_gpu_element(None, None, deint)
            if deint is not None and deint.get_factory().get_name() == "vadeinterlace":
                # first in the chain: it takes the VA-API decoder's frames
                # straight from the graphics card and deinterlaces them there
                head.append(deint)
            elif deint is not None:
                middle.append(deint)
                trim = hwaccel.EdgeTrim()
                if trim.element is not None:
                    trim.watch(deint)
                    middle.append(trim.element)
                    self._edge_trim = trim
                # the frames of NVDEC stay in CUDA memory, which the software
                # deinterlacer cannot read: bring them over first
                down = hwaccel.make_download(gpu)
                if down is not None:
                    head.append(down)
        self.vbal = Gst.ElementFactory.make("videobalance")
        middle += [self.vbal, Gst.ElementFactory.make("videoconvert")]
        for effect in self._plugin_effects("video"):
            middle += [effect, Gst.ElementFactory.make("videoconvert")]
        # ATSC / US cable closed captions (CEA-708 in the video stream); they
        # are offered in Subtitles once a frame really carries them and start
        # switched off on every channel (lindvb.captions). The overlay goes
        # last, so it draws into the converted frames (see lindvb.captions).
        self.cc = None
        if captions.available():
            self.cc = captions.CaptionOverlay(
                silent=True, on_found=self._tracks_changed,
                log=lambda msg: debuglog.write("Player", msg), middle=middle)
            chain = head + [self.cc.bin]
            if self._sub_choice and self._sub_choice[0] == "cc":
                self.cc.show(self._sub_choice[1])
                self._cc_draw_follow("cc", self._sub_choice[1])
                self._cc_shadow_follow("cc", self._sub_choice[1])
            self.cc.measure(self._measure_captions)
            # XDS: title, rating ... of US programmes, for the OSD of a
            # channel without a guide (lindvb.xds)
            self.xds = xds.XdsDecoder()
            self.cc.listen(lambda data, fmt, _t, dec=self.xds: dec.feed(data, fmt), "xds")
        else:
            self.xds = None
            chain = head + middle
        for e in chain:
            vf.add(e)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        first = chain[0].get_static_pad("sink") or chain[0].get_static_pad("video_sink")
        vf.add_pad(Gst.GhostPad.new("sink", first))
        vf.add_pad(Gst.GhostPad.new("src", chain[-1].get_static_pad("src")))
        pb.set_property("video-filter", vf)
        self._vfilter = vf
        asink = self._passthrough_sink()
        if asink is not None:
            # no audio filter: playsink keeps it in the chain when a track
            # changes from PCM to AC-3, and the compressed caps then fail
            self.eq = self.spectrum = None
            self._level_elements = []
            pb.set_property("audio-sink", asink)
            if pb3:
                self._passthrough_pb3(pb)
        else:
            pb.set_property("audio-filter", self._audio_filter())
        if self.vis_factory is not None:
            try:
                vis = self.vis_factory()
            except Exception as e:      # a plugin's visualiser must not stop playback
                vis = None
                self.emit("error", f"Visualisation not available: {e}")
            if vis is not None:
                self._vis_element = vis
                pb.set_property("vis-plugin", vis)
                pb.set_property("flags", pb.get_property("flags") | PLAY_FLAGS_VIS)
        pb.connect("source-setup", self._on_source_setup)
        pb.connect("element-setup", self._on_element_setup)
        if not pb3:
            pb.connect("audio-tags-changed", lambda *_: self._tracks_changed())
            pb.connect("text-tags-changed", lambda *_: self._tracks_changed())
        bus = pb.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        if debuglog.enabled():
            bus.connect("message::have-context", _track_gpu_context)
        if pb3:
            # the first choice of streams has to be made before playbin3
            # starts them: it would show a subtitle stream on its own, and
            # changing the subtitle stream while it plays is fragile
            bus.enable_sync_message_emission()
            bus.connect("sync-message::stream-collection", self._on_sync_collection)
        self.playbin = pb
        self._apply_settings()
        return pb

    def _decoder_mode(self):
        mode = self.settings.get("video_decoder", "auto")
        return mode if mode in hwaccel.BACKENDS else "auto"

    def apply_decoder_setting(self):
        """Rank the video decoders after the "video_decoder" setting; pipelines
        built from now on use it (restart() for the one playing)."""
        return hwaccel.apply(self._decoder_mode())

    def _plugin_effects(self, kind):
        """New elements of the plugin effects switched on for ``kind``."""
        if self.effects is None:
            return []
        try:
            return list(self.effects.make_effects(kind))
        except Exception as e:          # noqa: BLE001 - a plugin must not stop playback
            debuglog.write("Player", f"{kind} effects: {e}")
            return []

    def _audio_filter(self):
        """audioconvert ! equalizer ! spectrum, with a probe for the meters."""
        self.eq = Gst.ElementFactory.make("equalizer-10bands")
        self.spectrum = Gst.ElementFactory.make("spectrum")
        if self.spectrum is not None:
            self.spectrum.set_property("bands", SPECTRUM_BINS)
            self.spectrum.set_property("threshold", -80)
            self.spectrum.set_property("interval", SPECTRUM_INTERVAL)
            self.spectrum.set_property("post-messages", self._analyze)
        tee = Gst.ElementFactory.make("tee")
        effects = []
        for effect in self._plugin_effects("audio"):
            effects += [effect, Gst.ElementFactory.make("audioconvert")]
        if self.eq is None and self.spectrum is None:
            if not effects and not self.settings.get("ad_receiver_mix"):
                self._duck = None
                return None
            tee = None                   # nothing to measure: no loudness branch
        # the main sound turned down under a narration mixed in (lindvb.admix):
        # only with the setting on; its probe only while a narration plays
        self._duck = Gst.ElementFactory.make("volume", "ad-duck") \
            if self.settings.get("ad_receiver_mix") else None
        chain = [e for e in (Gst.ElementFactory.make("audioconvert"), self._duck, *effects, tee,
                             self.eq, self.spectrum) if e is not None]
        bin_ = Gst.Bin.new("afilter")
        for e in chain:
            bin_.add(e)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        if tee is not None:
            self._add_loudness_branch(bin_, tee)
        bin_.add_pad(Gst.GhostPad.new("sink", chain[0].get_static_pad("sink")))
        src = chain[-1].get_static_pad("src")
        bin_.add_pad(Gst.GhostPad.new("src", src))
        src.add_probe(Gst.PadProbeType.BUFFER, self._on_audio_buffer)
        return bin_

    def _passthrough_sink(self):
        """The audio sink for passthrough (lindvb.passthrough), or None to play
        decoded sound as usual: passthrough off, a radio channel, or a sink that
        takes none of the chosen formats."""
        self.passthrough_formats = ()
        wanted = passthrough.codecs(self.settings)
        if not wanted or self.radio:
            return None
        factory, device = passthrough.sink_spec(self.settings.get("audio_passthrough_device", ""))
        sink = Gst.ElementFactory.make(factory)
        if sink is None:
            debuglog.write("Player", f"passthrough: no {factory}")
            return None
        if device:
            sink.set_property("device", device)
        accepted = self._sink_accepts(sink, wanted)
        if not accepted:
            debuglog.write("Player", f"passthrough: {factory} {device or ''} takes none of "
                                     f"{passthrough.describe(wanted)}, decoding")
            return None
        bin_ = Gst.Bin.new("passthrough-sink")
        caps = Gst.ElementFactory.make("capsfilter")
        caps.set_property("caps", Gst.Caps.from_string(passthrough.caps_string(accepted)))
        bin_.add(caps)
        bin_.add(sink)
        caps.link(sink)
        bin_.add_pad(Gst.GhostPad.new("sink", caps.get_static_pad("sink")))
        self.passthrough_formats = tuple(accepted)
        debuglog.write("Player", f"passthrough: {passthrough.describe(accepted)} to "
                                 f"{factory} {device or ''}")
        return bin_

    @staticmethod
    def _sink_accepts(sink, wanted):
        """The formats of *wanted* the sink takes; it is asked in READY, where
        pulsesink and alsasink know what the output can do."""
        if sink.set_state(Gst.State.READY) == Gst.StateChangeReturn.FAILURE:
            sink.set_state(Gst.State.NULL)
            return []
        try:
            caps = sink.get_static_pad("sink").query_caps(None)
            return [c for c in wanted
                    if caps.can_intersect(Gst.Caps.from_string(passthrough.CAPS[c]))]
        finally:
            sink.set_state(Gst.State.NULL)

    def _passthrough_pb3(self, pb):
        """playbin3 decodes everything its uridecodebin3 is not told to stop
        at: add the passthrough formats to its caps."""
        dec = pb.get_by_name("uridecodebin3")
        if dec is None or dec.find_property("caps") is None:
            return
        caps = dec.get_property("caps")
        caps = caps.copy() if caps is not None else Gst.Caps.from_string(
            "video/x-raw(ANY); audio/x-raw(ANY); text/x-raw(ANY)")
        caps.append(Gst.Caps.from_string(passthrough.caps_string(self.passthrough_formats,
                                                                 raw=False)))
        dec.set_property("caps", caps)

    def _add_loudness_branch(self, bin_, tee):
        """tee ! queue ! audioconvert ! level (peak) ! K-weighting ! level ! fakesink:
        the loudness of the sound before the equaliser (lindvb.loudness)."""
        self._level_elements = []
        names = ("queue", "audioconvert", "capsfilter", "level", "audioiirfilter", "level",
                 "fakesink")
        els = [Gst.ElementFactory.make(n) for n in names]
        if any(e is None for e in els):
            return
        q, conv, caps, peak, iir, level, sink = els
        q.set_property("leaky", 2)
        q.set_property("max-size-buffers", 20)
        q.set_property("max-size-time", 0)
        q.set_property("max-size-bytes", 0)
        caps.set_property("caps", Gst.Caps.from_string("audio/x-raw,format=F64LE"))
        for lv, name in ((peak, "lv-peak"), (level, "lv-loudness")):
            lv.set_property("interval", 100 * Gst.MSECOND)
            lv.set_property("post-messages", self._measure_loudness)
            lv.set_name(name)
            self._level_elements.append(lv)
        sink.set_property("sync", False)
        sink.set_property("async", False)
        for e in els:
            bin_.add(e)
        for a, b in zip(els, els[1:]):
            a.link(b)
        tee.request_pad_simple("src_%u").link(q.get_static_pad("sink"))

        def on_caps(pad, info):
            ev = info.get_event()
            if ev.type == Gst.EventType.CAPS:
                ok, rate = ev.parse_caps().get_structure(0).get_int("rate")
                if ok and rate:
                    b, a = k_weighting(rate)
                    iir.set_property("b", b)
                    iir.set_property("a", a)
            return Gst.PadProbeReturn.OK
        iir.get_static_pad("sink").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_caps)

    @property
    def measure_loudness(self):
        return self._measure_loudness

    @measure_loudness.setter
    def measure_loudness(self, on):
        """Post the level messages the loudness meter needs (channel analysis)."""
        on = bool(on)
        if on != self._measure_loudness:
            self._measure_loudness = on
            self.loudness.reset()
        for lv in self._level_elements:
            lv.set_property("post-messages", on)

    @property
    def measure_captions(self):
        return self._measure_captions

    @measure_captions.setter
    def measure_captions(self, on):
        """Count what the closed captions of the video carry (channel analysis)."""
        self._measure_captions = bool(on)
        if self.cc is not None:
            self.cc.measure(self._measure_captions)

    def caption_info(self):
        """What the closed captions of the video carried since the count
        started (lindvb.captions.CaptionCount), None when not counted."""
        return self.cc.caption_info() if self.cc is not None else None

    def add_ts_tap(self, fn):
        """Hand the transport stream of internet channels to fn (streaming thread),
        as it reaches tsdemux: from the network, or from the timeshift buffer of
        a channel read into a capture (lindvb.ipstream). DVB captures are
        tapped at the capture (Capture.add_tap)."""
        self._ts_taps = tuple(self._ts_taps) + (fn,)

    def remove_ts_tap(self, fn):
        self._ts_taps = tuple(t for t in self._ts_taps if t is not fn)

    def _ts_probe(self, _pad, info):
        taps = self._ts_taps
        if taps and (not self.capture or self.plays_stream_capture()):
            buf = info.get_buffer()
            if buf is not None:
                data = buf.extract_dup(0, buf.get_size())
                for fn in taps:
                    try:
                        fn(data)
                    except Exception as e:      # noqa: BLE001 - never stop playback
                        print(f"Stream analysis: {e}")
        return Gst.PadProbeReturn.OK

    def _on_audio_buffer(self, pad, info):
        """Streaming thread: hand the decoded audio to the analysis."""
        if not self._analyze:
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        caps = pad.get_current_caps()
        if buf is None or caps is None:
            return Gst.PadProbeReturn.OK
        st = caps.get_structure(0)
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                self.analysis.feed_buffer(mapinfo.data, st.get_string("format"),
                                          st.get_int("channels")[1], st.get_int("rate")[1])
            finally:
                buf.unmap(mapinfo)
        return Gst.PadProbeReturn.OK

    @property
    def analyze(self):
        return self._analyze

    @analyze.setter
    def analyze(self, on):
        """Run the audio analysis (only while a visualisation is shown)."""
        on = bool(on)
        if on != self._analyze:
            self._analyze = on
            self.analysis.reset()
            if self.spectrum is not None:
                self.spectrum.set_property("post-messages", on)

    def _from_visualizer(self, src):
        vis = getattr(self, "_vis_element", None)
        while vis is not None and src is not None:
            if src == vis:
                return True
            src = src.get_parent()
        return False

    def _drop_visualizer(self, message):
        self.vis_factory = None
        self._vis_element = None
        self.emit("vis-error", message)
        if self.playbin:
            self.restart()
        return False

    def set_visualizer(self, factory):
        """Use a GStreamer element as visualisation (``None`` = drawn by LinDVB).

        playbin only takes a new visualiser when the pipeline is built, so a
        running audio-only stream is restarted where it is.
        """
        if factory is self.vis_factory:
            return
        self.vis_factory = factory
        if self.playbin and not self.has_video():
            self.restart()

    def _count(self, kind):
        """Number of video/audio streams, on playbin or playbin3."""
        if not self.playbin:
            return 0
        if self._pb3:
            stype = Gst.StreamType.VIDEO if kind == "video" else Gst.StreamType.AUDIO
            return len(self._streams(stype))
        return self.playbin.get_property(f"n-{kind}")

    def has_video(self):
        return self._count("video") > 0

    def is_audio_only(self):
        """True once a running stream turned out to have audio but no video."""
        if not self.playbin:
            return False
        _ret, state, _pending = self.playbin.get_state(0)
        return (state in (Gst.State.PAUSED, Gst.State.PLAYING)
                and self._count("video") == 0 and self._count("audio") > 0)

    def _empty_start(self, src, dbg):
        """True when playing from the buffer ended before the first picture
        (a parser reached the end of its stream without one valid frame):
        start once more at the live end, instead of the error.

        3sat HD (DASH) did that 35 ms after the start in 3 of 5 starts (logs
        of 24. and 25.11.2026), while switching away and back played. The
        cause lies in the buffer's first bytes; the live end is past them."""
        factory = src.get_factory() if isinstance(src, Gst.Element) else None
        if self.capture is None or self._played or factory is None or \
                "Parser" not in (factory.get_metadata("klass") or "") or \
                "gst_base_parse_sink_event_default" not in (dbg or "") or \
                self._empty_start_capture is self.capture:
            return False
        self._empty_start_capture = self.capture
        debuglog.write("Player", "the buffer's start ended before the first picture: "
                                 "starting again at the live end")
        GLib.timeout_add(500, self._start_again_live, self._token)
        return True

    def _start_again_live(self, token):
        if token == self._token and self.capture is not None:
            self.play_capture(self.capture, self.sid)
        return False

    def restart(self):
        """Rebuild the pipeline and continue at the same position."""
        if self.capture:
            self.play_capture(self.capture, self.sid, self.played_offset())
        elif self.uri:
            pos = self.position()
            self.play_uri(self.uri)
            self._pending_seek = pos[0] if pos else None

    def _look_dry(self, token):
        """Every DRY_LOOK_MS while an internet channel plays from its capture:
        wait for data when its buffer ran dry (dry_step)."""
        if token != self._token or not self.playbin or not self.capture:
            self._dry_timer = 0
            return False
        if self.paused or not self._played or not self.plays_stream_capture():
            return True
        f = self.feeder
        try:
            _start, end = self.capture.store.bounds()
            level = f.appsrc.get_property("current-level-bytes") if f else 0
        except (AttributeError, TypeError):
            return True
        if f is None:
            return True
        ahead = capture_buffer(end, f.reader.offset, level, None, None)["ahead_bytes"]
        holding = self._dry_since is not None
        now_holding, pct = dry_step(holding, ahead, self.capture.byte_rate() if end else 0,
                                    resume=self._dry_reserve if holding else DRY_RESUME_SECONDS)
        if now_holding != holding:
            self._hold_for_data(now_holding, ahead)
        if now_holding or holding:
            self.emit("buffering", pct)
        return True

    def _hold_for_data(self, hold, ahead=0):
        """Pause playback until the stream brought enough again, or go on."""
        if hold:
            self._dry_since = time.time()
            if self._dry_capture is not self.capture:
                self._dry_capture, self._dry_went_on = self.capture, None
            since = None if self._dry_went_on is None else self._dry_since - self._dry_went_on
            self._dry_reserve = dry_reserve(self._dry_reserve, since)
            self.rebuffers += 1
            debuglog.write("Player", f"the stream ran dry ({ahead} bytes ahead); "
                                     f"waiting for {self._dry_reserve:.0f} s of it")
            self.playbin.set_state(Gst.State.PAUSED)
            if self._admix is not None:
                self._admix.pause()
            return
        waited = time.time() - self._dry_since
        self._dry_since = None
        self._dry_went_on = time.time()
        self._delay += waited            # that far further behind live now
        debuglog.write("Player", f"going on after waiting {waited:.1f} s for the stream")
        self.playbin.set_state(Gst.State.PLAYING)
        if self._admix is not None:
            GLib.timeout_add(50, lambda: (self._admix is not None
                                          and self._admix.resume(), False)[1])

    def _teardown(self):
        if self._dry_timer:
            GLib.source_remove(self._dry_timer)
            self._dry_timer = 0
        self._dry_since = None
        self._end_ttx_shadow()
        self._end_cue_shadow()
        self._end_cc_shadow()
        self._end_cc_draw()
        self._end_dvbsub_shadow()
        self._end_vtt_shadow()
        self._end_vtt_draw()
        self._end_buffer_cues()
        self._end_arib()
        self._ts_clocks = []
        self._ttx_dec = None
        self._ttx_present = False
        self._ttx_pages = []
        self._ttx_in_pmt = False
        self._ttx_last = ""
        self.emit("subtitle-text", "")
        if self.feeder:
            self.feeder.stop()
            self.feeder = None
        self._stop_admix()
        self._stop_meta()
        if self.playbin:
            pb, self.playbin = self.playbin, None
            pb.get_bus().remove_signal_watch()
            if not stop_pipeline(pb):
                # the stuck pipeline keeps the video sink: a new one for the next
                self.video = VideoBin(self.video.picture, gtk4_sink_wanted(self.settings),
                                      system_memory=True)

    def _apply_settings(self):
        pb = self.playbin
        if not pb:
            return
        pb.set_property("volume", self._volume)
        pb.set_property("mute", self._mute)
        # playbin's av-offset > 0 plays the audio earlier, so it is the negated delay
        pb.set_property("av-offset", -int(self.audio_delay_ms) * Gst.MSECOND)
        self.apply_subtitle_font()
        if self.video_off:
            # set before the pipeline starts, so playbin and playbin3 both
            # leave the video out (internet streams rebuild the pipeline)
            pb.set_property("flags", pb.get_property("flags") & ~PLAY_FLAGS_VIDEO)
        for k, v in self.balance.items():
            self.vbal.set_property(k, v)
        if self.eq is not None:
            for i, g in enumerate(self.eq_gains):
                self.eq.set_property(f"band{i}", g)

    def _on_source_setup(self, _pb, src):
        name = src.get_factory().get_name() if src.get_factory() else ""
        if name == "appsrc":
            src.set_property("caps", Gst.Caps.from_string(
                "video/mpegts,systemstream=(boolean)true,packetsize=(int)188"))
            Gst.util_set_object_arg(src, "stream-type", "stream")
            src.set_property("format", Gst.Format.BYTES)
            src.set_property("block", True)
            src.set_property("max-bytes", TS_PACKET * 512 * 16)
            on_meta = None
            if getattr(self.capture, "meta_titles", False):
                token = self._token
                on_meta = lambda off, fields: self._queue_meta(off, fields, token)
            on_cue, before = self._buffer_cue_feed()
            token = self._token
            self.feeder = Feeder(SegmentReader(self.capture.store, self._start_offset), src,
                                 on_meta, on_cue, before,
                                 lambda crc, tracks: self._buffer_catalog_came(crc, tracks, token))
            self.feeder.start()
        elif name == "udpsrc":
            from . import network
            network.setup_source(src)
            if not self._ssm_source:
                return
            if src.find_property("multicast-source"):
                src.set_property("multicast-source", self._ssm_source)
            src.set_property("caps", Gst.Caps.from_string(
                "application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T"))
        else:
            # an HTTP source: our user agent (a broadcaster CDN refuses an
            # unknown client with 403) and, for Tvheadend, the server login
            setup_http_source(src)
            if src.find_property("user-id") is not None and self.uri:
                set_login(src, self.uri)

    def _on_element_setup(self, _pb, element):
        f = element.get_factory()
        dec = hwaccel.factory_backend(element)
        if dec is not None:
            self.video_decoder = dec
        if f and f.get_name() == "deinterlace" and element.get_name() == "deinterlace":
            # playbin's own in front of the video filter: with software
            # decoding it does the work, and LinDVB's gets progressive frames
            hwaccel.follow_picture_size(element)
            if self._edge_trim is not None:
                self._edge_trim.watch(element)
        if f and f.get_name() == "dashdemux":
            self._dash = True
        if f and f.get_name() in ("hlsdemux2", "dashdemux2"):
            for k, v in adaptive_demux_settings().items():
                if element.find_property(k) is not None:
                    element.set_property(k, v)
        if f and f.get_name() in ("dashdemux", "dashdemux2") and self.uri:
            # (HLS gets a playlist with the chosen variant alone, see _probe_hls)
            self._hold_variant(element, f.get_name())
        if f and f.get_name() == "tsdemux":
            element.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._ts_probe)
            if self.sid:
                element.set_property("program-number", self.sid)
            element.connect("pad-added", self._on_demux_audio_pad)
            if not self._pb3:       # teletext is linked by hand into decodebin only
                element.connect("pad-added", self._on_demux_pad)

    # -- teletext subtitles -------------------------------------------------

    def _on_demux_pad(self, demux, pad):
        """Decode the teletext stream next to decodebin, synced to the video."""
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or caps.get_structure(0).get_name() != "application/x-teletext":
            return
        if self._ttx_dec is not None or pad.is_linked():
            return
        parent = demux.get_parent()
        q = Gst.ElementFactory.make("queue")
        q.set_property("max-size-buffers", 0)
        q.set_property("max-size-time", 0)
        q.set_property("max-size-bytes", 0)
        # LinDVB's own decoder: teletextdec loses about half of the subtitles
        dec = subrender.TeletextSubtitles(self.ttx_page or DEFAULT_SUBTITLE_PAGES[0])
        sink = Gst.ElementFactory.make("appsink")
        sink.set_property("sync", True)
        sink.set_property("async", False)
        sink.set_property("emit-signals", True)
        sink.connect("new-sample", self._on_ttx_sample, dec)
        chain = (q, sink)
        for e in chain:
            parent.add(e)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        for e in reversed(chain):
            e.sync_state_with_parent()
        first = self._ttx_shadow_branch(parent, q)
        if pad.link(first.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            return
        self._ttx_dec = dec
        self._ttx_present = True
        GLib.idle_add(lambda: (self.emit("tracks"), False)[1])

    # -- now playing --------------------------------------------------------

    def _reset_metadata(self):
        self._audio_pref_done = False       # a new channel or file: choose again
        # subtitles start switched off on every channel and file
        self._sub_choice = None
        self._want_rendition = None
        self._vtt_old_path = False
        self.ttx_page = 0
        self._ttx_last = ""
        self._cc_pmt = {}
        self._ad_pids = set()
        self._pmt_raw = b""
        self._catalog_logged = None
        self._buf_catalog = None
        self.own_titles = False
        if self.metadata:
            self.metadata = {}
            self.emit("metadata", {})

    def _update_metadata(self, new, token, source="stream"):
        """Main thread: merge new song data; a new title drops the old song's.
        Songs from a broadcaster's API (*source* "api", lindvb.stationapis)
        only count while the stream itself names none: its own tags (ICY
        StreamTitle, RDS RadioText) come first (Alex, 03.12.2026)."""
        if token != self._token or (source == "api" and self.own_titles):
            return                  # also an idle callback: None ends it
        if source != "api" and ("title" in new or "radiotext" in new):
            self.own_titles = True
        md = dict(self.metadata)
        if "title" in new and new["title"] != md.get("title"):
            for k in ("artist", "album", "year", "track", "image"):
                md.pop(k, None)
        md.update(new)
        if md != self.metadata:
            self.metadata = md
            self.emit("metadata", dict(md))

    def _on_demux_audio_pad(self, _demux, pad):
        """Read the RDS RadioText (and the RT+ artist and title in it) that
        DVB radio sends with MPEG audio."""
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or caps.is_empty():
            return
        st = caps.get_structure(0)
        if st.get_name() != "audio/mpeg" or st.get_int("mpegversion")[1] != 1:
            return
        dec, token = RadioTextDecoder(), self._token

        def probe(_pad, info):
            buf = info.get_buffer()
            if buf is not None:
                tail = ancillary_tail(buf.get_size(), buf.extract_dup)
                new = dec.feed(tail) if tail else None
                if new:
                    GLib.idle_add(self._update_metadata, new, token)
            return Gst.PadProbeReturn.OK
        pad.add_probe(Gst.PadProbeType.BUFFER, probe)

    # internet radio in the buffer: the song titles at the place that plays

    def _start_meta(self, capture, offset):
        """Show the title that ran at *offset* now (the last title packet
        before it), and the later ones as playback reaches them."""
        window = int(capture.byte_rate() * (META_REPEAT + 2))
        start, _end = capture.store.bounds()
        reader = SegmentReader(capture.store, max(start, offset - window))
        last = None
        try:
            while reader.offset < offset:
                data = reader.read(min(TS_PACKET * 512, offset - reader.offset + TS_PACKET))
                if not data:
                    break
                for _pos, fields in find_meta(data):
                    last = fields
        finally:
            reader.close()
        if last:
            self._update_metadata(dict(last), self._token)
        self._meta_timer = GLib.timeout_add(250, self._apply_meta, self._token)

    # -- the subtitles of an internet channel in its buffer (stage H) --------------

    def _buffer_cues_on(self):
        """The capture writes the subtitle cues into its buffer."""
        return bool(self.capture is not None and getattr(self.capture, "writes_cues", False))

    def _start_buffer_cues(self):
        """A start from the capture: the cues the feeder finds are kept for
        the subtitle menu, the one picked is drawn at the buffer's video
        clock (lindvb.vttdraw.BufferCues)."""
        self._end_buffer_cues()
        if not self._buffer_cues_on():
            return
        self._bcues = vttdraw.BufferCues(self._video_clock, self._cue_position,
                                         lambda text: self.emit("subtitle-text", text),
                                         lambda: self.rate)
        self._bcues.set_pids(getattr(self.capture, "cue_pids", {}))
        choice = self._sub_choice
        if choice and choice[0] == "cue":
            self._bcues.show(choice[1])
        if not self._bcues.pids:
            # the reader is still reading the playlist for the renditions
            GLib.timeout_add(BUFFER_CUE_PIDS_MS, self._buffer_cue_pids, self._token, [0])

    def _buffer_cue_pids(self, token, looks):
        """Main loop, every BUFFER_CUE_PIDS_MS: the renditions in the buffer
        became known (menu). True to look again."""
        bcues = self._bcues
        if token != self._token or bcues is None:
            return False
        if bcues.set_pids(getattr(self.capture, "cue_pids", {})):
            self.emit("tracks")
        looks[0] += 1
        return not bcues.pids and looks[0] < BUFFER_CUE_PIDS_LOOKS

    def _end_buffer_cues(self):
        bcues, self._bcues = self._bcues, None
        if bcues is None:
            return
        report = bcues.off()
        if debuglog.enabled():
            debuglog.write("Player", f"{report or 'subtitles from the buffer: none drawn'}; "
                                     f"{bcues.found} cues found in it")

    def buffer_subtitles(self):
        """Names of the subtitle renditions in the buffer that plays."""
        return list(self._bcues.pids) if self._bcues is not None else []

    def _buffer_draw_follow(self, kind, key):
        """The subtitle choice changed: draw buffer rendition *key* when
        *kind* is "cue", else none."""
        if self._bcues is None:
            return
        report = self._bcues.off()
        if report and debuglog.enabled():
            debuglog.write("Player", report)
        if kind == "cue":
            self._bcues.show(key)

    def _buffer_cue_feed(self):
        """(on_cue, SegmentReader before the start) for the Feeder, or (None, None)."""
        if self._bcues is None:
            return None, None
        token, capture = self._token, self.capture
        start, _end = capture.store.bounds()
        window = int(capture.byte_rate() * BUFFER_CUE_WINDOW)
        before = None
        if self._start_offset > start:
            before = SegmentReader(capture.store, max(start, self._start_offset - window))
        return (lambda *cue: GLib.idle_add(
            lambda: (self._buffer_cue(token, *cue), False)[1])), before

    def _buffer_cue(self, token, pid, start, end, text, epoch):
        """Main loop: a cue the feeder found."""
        bcues = self._bcues
        if token != self._token or bcues is None:
            return
        if bcues.set_pids(getattr(self.capture, "cue_pids", {})):
            self.emit("tracks")                  # the renditions became known
        bcues.add(pid, text, start, end, epoch)

    def _stop_meta(self):
        if self._meta_timer:
            GLib.source_remove(self._meta_timer)
            self._meta_timer = 0
        with self._meta_lock:
            self._meta_queue = []

    def _queue_meta(self, offset, fields, token):
        """Feeder thread: a title packet ahead of what plays."""
        with self._meta_lock:
            if token != self._token:
                return                       # the feeder of an earlier start
            q = self._meta_queue
            if q and q[-1][1] == fields:
                return                       # a repeat: the title did not change
            q.append((offset, fields))
            del q[:-64]

    def _apply_meta(self, token):
        """Main thread: show the title of the place playback reached."""
        if token != self._token:
            return False                     # removed with its playback (_stop_meta)
        if not self.capture:
            self._meta_timer = 0
            return False
        now, fields = self.played_offset(), None
        with self._meta_lock:
            q = self._meta_queue
            while q and q[0][0] <= now:
                fields = q.pop(0)[1]
        if fields:
            self._update_metadata(dict(fields), token)
        return True

    def _on_tags(self, msg):
        tags = msg.parse_tag()
        new = {}
        for key, tag in (("title", Gst.TAG_TITLE), ("artist", Gst.TAG_ARTIST),
                         ("album", Gst.TAG_ALBUM), ("organization", Gst.TAG_ORGANIZATION)):
            ok, v = tags.get_string(tag)
            if ok and v and v.strip():
                new[key] = v.strip()
        ok, n = tags.get_uint(Gst.TAG_TRACK_NUMBER)
        if ok and n:
            new["track"] = n
        ok, dt = tags.get_date_time(Gst.TAG_DATE_TIME)
        if ok and dt and dt.has_year():
            new["year"] = dt.get_year()
        else:
            ok, d = tags.get_date(Gst.TAG_DATE)
            if ok and d and d.valid():
                new["year"] = d.get_year()
        for tag in (Gst.TAG_IMAGE, Gst.TAG_PREVIEW_IMAGE):
            ok, sample = tags.get_sample(tag)
            if ok and sample and sample.get_buffer():
                buf = sample.get_buffer()
                new["image"] = buf.extract_dup(0, buf.get_size())
                break
        if new:
            self._update_metadata(new, self._token)

    def _on_ttx_sample(self, sink, dec):
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            text = dec.feed(bytes(info.data))
            buf.unmap(info)
            if self.ttx_page and text is not None and text != self._ttx_last:
                self._ttx_last = text
                GLib.idle_add(self._show_subtitle, text)
        return Gst.FlowReturn.OK

    def _show_subtitle(self, text):
        if self.ttx_page:
            self.emit("subtitle-text", text)
            if self._ttx_cmp is not None:
                self._ttx_cmp.saw_old(text)
        return False

    # -- the teletext renderer in the shadow (stage F) ----------------------

    def _ttx_shadow_branch(self, parent, old_queue):
        """The element to link tsdemux's teletext pad to: the old queue, or
        with debug mode on a tee that also feeds the teletext renderer of
        stage F (behind its leaky queue, so it cannot hold the old path up)."""
        if not debuglog.enabled():
            return old_queue
        try:
            tee = Gst.ElementFactory.make("tee")
            shadow = subrender.TeletextRenderer(self._on_shadow_text, warm=True,
                                                page=DEFAULT_SUBTITLE_PAGES[0])
            parent.add(tee)
            parent.add(shadow.element)
            if not (tee.link(old_queue) and tee.link(shadow.element)):
                raise RuntimeError("could not link the tee")
            shadow.element.sync_state_with_parent()
            tee.sync_state_with_parent()
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"teletext renderer (shadow) not started: {e}")
            return old_queue
        self._ttx_shadow = shadow
        return tee

    def _on_shadow_text(self, text):
        cmp = self._ttx_cmp
        if cmp is not None:
            GLib.idle_add(lambda: (cmp.saw_new(text), False)[1])

    def _ttx_shadow_follow(self, kind, key):
        """The shadow renderer shows what the user picked, like the old path."""
        shadow = self._ttx_shadow
        if shadow is None:
            return
        self._report_ttx_shadow()
        if kind == "ttx":
            track = trackcatalog.Track(trackcatalog.SUBTITLE, subrender.TELETEXT,
                                       origin=f"ttx:{key}")
            self._ttx_cmp = subrender.Shadow(track.origin)
            shadow.show(track)
        else:
            shadow.off()

    def _report_ttx_shadow(self):
        cmp, self._ttx_cmp = self._ttx_cmp, None
        if cmp is not None and self._ttx_shadow is not None:
            line = cmp.report(self._ttx_shadow.state())
            if line:
                debuglog.write("Player", line)

    def _end_ttx_shadow(self):
        if self._ttx_shadow is not None:
            self._report_ttx_shadow()
            self._ttx_shadow.off()
        self._ttx_shadow = None

    # -- the text cue renderer in the shadow (stage F) ----------------------

    def _cue_shadow_hook(self, pb):
        """Debug mode: the text cue renderer gets a copy of what the subtitle
        overlay's own parser (subparse, ttmlparse) gets, while text subtitles
        are shown, and what that parser decoded is noted beside it. Probes
        only copy; nothing waits for the renderer."""
        try:
            self._cue_shadow = subrender.TextCueRenderer(self._on_shadow_cue)
            # in the shadow it draws nothing yet, it says how soon it would have
            self._cue_drawer = subrender.CueDrawer(self._cue_position, lambda _t, _p: None,
                                                   lambda: self.rate,
                                                   on_shown=self._on_cue_drawn)
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"text cue renderer (shadow) not started: {e}")
            return
        pb.connect("deep-element-added", self._on_cue_overlay)

    def _on_cue_overlay(self, _bin, _sub, element):
        f = element.get_factory()
        if f is not None and f.get_name() == "subtitleoverlay":
            element.connect("element-added", self._on_cue_overlay_child)

    def _on_cue_overlay_child(self, _overlay, element):
        f = element.get_factory()
        if f is not None and f.get_name() in ("subparse", "ttmlparse"):
            element.get_static_pad("sink").add_probe(
                Gst.PadProbeType.BUFFER, self._feed_cue_shadow, self._cue_shadow)
            element.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._old_cue)

    def _feed_cue_shadow(self, pad, info, shadow):
        """Streaming thread: on while playbin shows text subtitles (the old
        path draws them), off otherwise. Whatever happens in the shadow, the
        buffer goes on."""
        try:
            self._cue_shadow_buffer(pad, info, shadow)
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"text cue renderer (shadow): {e}")
        return Gst.PadProbeReturn.OK

    def _cue_shadow_buffer(self, pad, info, shadow):
        pb = self.playbin
        if shadow is not self._cue_shadow or pb is None:
            return
        caps = pad.get_current_caps()
        name = caps.get_structure(0).get_name() if caps is not None and caps.get_size() else ""
        shown = name in subrender.CUE_PARSERS and bool(pb.get_property("flags") & PLAY_FLAGS_TEXT)
        if shown and not shadow.state().on:
            self._cue_cmp = subrender.CueShadow("text")
            shadow.show(trackcatalog.Track(trackcatalog.SUBTITLE, subrender.CUE_PARSERS[name][1],
                                           origin="text"))
            GLib.idle_add(self._start_cue_drawer)
        elif not shown and shadow.state().on:
            cmp, state = self._cue_cmp, shadow.state()
            self._cue_cmp = None
            shadow.off()
            GLib.idle_add(lambda: (self._write_cue_report(cmp, state), False)[1])
        if shown:
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            shadow.feed(info.get_buffer(), caps, ev.parse_segment() if ev else None)

    def _cue_shadow_follow(self, kind):
        """Subtitles picked: text subtitles off, so the text cue renderer
        goes off too and reports, and so does the WebVTT loader."""
        if kind != "text":
            self._end_vtt_shadow()
            self._end_vtt_draw()
        shadow = self._cue_shadow
        if kind != "text" and shadow is not None and shadow.state().on:
            cmp, state = self._cue_cmp, shadow.state()
            self._cue_cmp = None
            shadow.off()
            self._write_cue_report(cmp, state)

    def _write_cue_report(self, cmp, state):
        """The shadow's lines in the debug log, for the cues due up to where
        the playback is (main loop; the cues noted from streaming threads
        are queued to it before this). The drawer stops with it."""
        until = self._cue_position()
        drawer = self._cue_drawer
        if drawer is not None:
            drawer.stop()
        if cmp is None:
            return
        for line in (cmp.report(state, until), cmp.drawing_report(state, until)):
            if line:
                debuglog.write("Player", line)

    def _cue_position(self):
        """The position of the picture shown (stream time, ns), which
        subtitles and captions go with; None when there is none. It is the
        video sink's: playbin answers with the furthest of its sinks, and the
        loudness meter's fakesink (not synced to the clock) runs ahead of the
        picture by what the audio is decoded ahead (about 1 s in the tests,
        27.11.2026), so captions counted as due as soon as they came. Without
        a picture (radio, video off) playbin's position."""
        if self.playbin is None:
            return None
        sink = getattr(self.video, "sink", None)
        for el in (sink, self.playbin):
            if el is not None:
                ok, pos = el.query_position(Gst.Format.TIME)
                if ok and pos >= 0:
                    return pos
        return None

    def _start_cue_drawer(self):
        """Main loop: the shadow went on, so the drawer draws its cues (into
        the comparison only; the old path still draws what is seen)."""
        if self._cue_drawer is not None and self._cue_cmp is not None:
            self._cue_drawer.start()
        return False

    def _on_cue_drawn(self, text, start, late):
        cmp = self._cue_cmp
        if cmp is not None:
            cmp.drew(text, start, late)

    def _old_cue(self, pad, info):
        try:
            self._note_old_cue(pad, info)
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"text cue renderer (shadow): {e}")
        return Gst.PadProbeReturn.OK

    def _note_old_cue(self, pad, info):
        buf = info.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if ok:
            text = subrender.cue_text(m.data)
            buf.unmap(m)
            ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            t = subrender.stream_time(ev.parse_segment() if ev else None, buf.pts, buf.duration)
            cmp = self._cue_cmp
            if cmp is not None and text:
                GLib.idle_add(lambda: (cmp.saw_old(text, t), False)[1])
            vtt = self._vtt
            if vtt is not None and text:
                GLib.idle_add(lambda: (vtt[1].saw_old(text, t), False)[1])

    def _on_shadow_cue(self, text, t, end):
        cmp = self._cue_cmp
        if cmp is not None:
            GLib.idle_add(self._shadow_cue_arrived, cmp, text, t, end)

    def _shadow_cue_arrived(self, cmp, text, t, end):
        cmp.saw_new(text, t)
        drawer = self._cue_drawer
        if drawer is not None and cmp is self._cue_cmp:
            drawer.add(text, t, end)
        return False

    def _end_cue_shadow(self):
        shadow, self._cue_shadow = self._cue_shadow, None
        if shadow is not None:
            cmp, state = self._cue_cmp, shadow.state()
            self._cue_cmp = None
            shadow.close()
            self._write_cue_report(cmp, state)
        self._cue_drawer = None

    # -- the WebVTT subtitles loaded by LinDVB itself, in the shadow (debug mode) --

    def _start_vtt_shadow(self, name):
        """Debug mode: while hlsdemux2 plays the subtitle rendition *name*,
        LinDVB loads its WebVTT segments on a thread of its own
        (lindvb.vttload) and says at the end what it found and how its cue
        times lie to the old path's. Nothing is drawn from it yet."""
        self._end_vtt_shadow()
        if not debuglog.enabled() or not self.uri:
            return
        media = next((m for m in self._media("SUBTITLES")
                      if m.get("name") == name and m.get("uri")), None)
        if media is None:
            debuglog.write("Player", f"WebVTT loader (shadow, {name}): no URI for the rendition")
            return
        shadow = vttload.VttShadow(name)
        loader = vttload.WebVttLoader(
            self.uri, media["uri"],
            lambda text, start, end, mapped: GLib.idle_add(
                lambda: (shadow.saw_new(text, start, end, mapped, self._position_s()), False)[1]))
        self._vtt = (loader, shadow)
        loader.start()
        debuglog.write("Player", f"WebVTT loader (shadow, {name}): loading {media['uri']}")

    def _end_vtt_shadow(self):
        vtt, self._vtt = self._vtt, None
        if vtt is not None:
            loader, shadow = vtt
            loader.stop()
            debuglog.write("Player", shadow.report(loader.state, self._video_clock()))

    # -- the WebVTT subtitles of HLS, loaded and drawn by LinDVB (stage F) ------------

    def _start_vtt_draw(self, name, key):
        """LinDVB loads the subtitle rendition *name* (stream *key*) on a
        thread of its own and draws its cues at their time over the picture
        (lindvb.vttdraw). Should the video turn out to carry no MPEG-TS time
        (no tsdemux: fragmented MP4), the stream opens again with hlsdemux2
        playing them (:meth:`_check_vtt_clock`)."""
        self._end_vtt_draw()
        media = next((m for m in self._media("SUBTITLES")
                      if m.get("name") == name and m.get("uri")), None)
        if media is None or not self.uri:
            return
        draw = vttdraw.VttDraw(name, self._video_clock, self._cue_position,
                               lambda text: self.emit("subtitle-text", text), lambda: self.rate)
        loader = vttload.WebVttLoader(
            self.uri, media["uri"],
            lambda text, start, end, mapped: GLib.idle_add(self._vtt_cue, draw, text, start, end,
                                                           mapped))
        self._vtt_draw = (loader, draw, key)
        loader.start()
        draw.start()
        GLib.timeout_add(VTT_CLOCK_LOOK_MS, self._check_vtt_clock, self._token, draw, 0)
        debuglog.write("Player", f"WebVTT subtitles (LinDVB draws, {name}): loading {media['uri']}")

    def _vtt_cue(self, draw, text, start, end, mapped):
        vtt = self._vtt_draw
        if vtt is not None and vtt[1] is draw:
            draw.cue(text, start, end, mapped)
        return False

    def _check_vtt_clock(self, token, draw, looks):
        """Main loop, every VTT_CLOCK_LOOK_MS while the clock has no offset:
        the cues waiting go to the drawer once it has. The picture went on
        for VTT_CLOCK_LOOKS looks without one: no MPEG-TS time in the video,
        so hlsdemux2 plays the subtitles of this stream (the old path)."""
        vtt = self._vtt_draw
        if token != self._token or vtt is None or vtt[1] is not draw:
            return False
        draw.flush()
        if draw.timed():
            return False
        if self._played and looks >= VTT_CLOCK_LOOKS:
            debuglog.write("Player", f"WebVTT subtitles ({draw.name}): the video carries no "
                                     "MPEG-TS time to draw them by; hlsdemux2 plays them")
            self._vtt_old_path = True
            self._start_uri(True)
            return False
        GLib.timeout_add(VTT_CLOCK_LOOK_MS, self._check_vtt_clock, token, draw,
                         looks + (1 if self._played else 0))
        return False

    def _end_vtt_draw(self):
        vtt, self._vtt_draw = self._vtt_draw, None
        if vtt is None:
            return
        loader, draw, _key = vtt
        loader.stop()
        draw.stop()                     # what shows goes
        if debuglog.enabled():
            debuglog.write("Player", draw.report(loader.state))

    def _position_s(self):
        pos = self._cue_position()
        return pos / Gst.SECOND if pos is not None else None

    # -- the MPEG-TS time of the picture against its stream time (debug mode) -----

    def _text_wanted(self):
        """Text subtitles are picked, or a subtitle rendition is to be."""
        return bool(self._sub_choice and self._sub_choice[0] == "text") or \
            bool(self._want_rendition and self._want_rendition[0] == "SUBTITLES")

    def _ts_clock_hook(self, pb):
        """Text subtitles wanted (LinDVB draws an HLS WebVTT rendition), and
        always in debug mode: each tsdemux inside the HLS or DASH demuxer
        gets a video clock (lindvb.tsclock), which ties the MPEG-TS time of
        the WebVTT cues to the picture. Played from the buffer of a capture
        that writes the subtitle cues into it, its tsdemux gets the clock."""
        self._ts_clocks = []
        if self._buffer_cues_on():
            pb.connect("deep-element-added", self._on_ts_element, self._ts_clocks, False)
        elif debuglog.enabled() or self._text_wanted():
            pb.connect("deep-element-added", self._on_ts_element, self._ts_clocks, True)

    def _on_ts_element(self, _bin, _sub, element, clocks, inside):
        try:
            f = element.get_factory()
            if f is None or f.get_name() != "tsdemux" or _inside_demuxer(element) != inside:
                return
            clock = tsclock.TsClock()
            clock.watch(element)
            clocks.append(clock)
        except Exception as e:  # noqa: BLE001 - noting must never cost the stream
            debuglog.write("Player", f"video clock: {e}")

    def _video_clock(self):
        """The clock of the tsdemux that had the picture, None without."""
        clocks = self._ts_clocks
        return next((c for c in clocks if c.offset is not None), clocks[0] if clocks else None)

    # -- what flows when the picture stands still with subtitles (debug mode) --------

    def _flow_hook(self, pb):
        """Debug mode: note what leaves the adaptive demuxer and what goes
        in and out of the subtitle overlay (lindvb.flowwatch), for the line
        the subtitle watchdog writes when the picture stands still."""
        self._flow = flowwatch.FlowWatch()
        pb.connect("deep-element-added", self._on_flow_element, self._flow)

    def _on_flow_element(self, _bin, _sub, element, flow):
        try:
            f = element.get_factory()
            name = f.get_name() if f is not None else ""
            if name in FLOW_DEMUXERS:
                element.connect("pad-added", lambda _el, pad: flow.watch(
                    pad, f"demuxer {pad.get_name()}") if pad.get_direction() == Gst.PadDirection.SRC
                    else None)
            elif name == "subtitleoverlay":
                for pad, label in (("video_sink", "overlay picture in"),
                                   ("subtitle_sink", "overlay subtitles in"), ("src", "overlay out")):
                    p = element.get_static_pad(pad)
                    if p is not None:
                        flow.watch(p, label)
        except Exception as e:  # noqa: BLE001 - noting must never cost the stream
            debuglog.write("Player", f"flow watch: {e}")

    def _write_flow(self, still, pos):
        """Debug mode, the subtitle watchdog: the picture stood still for
        2 s (the start) or 6 s (it gives up): what flowed where."""
        flow = self._flow
        start, end = 0 < still <= 2.0, still >= 6.0     # it grows by 2 s a look
        if flow is None or not (start or end) or not debuglog.enabled():
            return
        at = flowwatch.clock_text(pos if pos >= 0 else None)
        what = f"stands at {at} with the subtitles on" if start else f"stood at {at} for 6 s"
        clock = self.playbin.get_clock() if hasattr(self.playbin, "get_clock") else None
        now = flowwatch.clock_text(clock.get_time() - self.playbin.get_base_time()) \
            if clock is not None else "-"
        debuglog.write("Player", f"the picture {what} (running time {now}): {flow.summary()}")

    # -- the ARIB captions of ISDB (lindvb.aribcap, subrender.AribRenderer) ------------

    def _arib_hook(self, pb):
        """ISDB: the captions are a stream tsdemux hands on to nobody. The
        tracks come from the PMT (``_arib_pmt``); only while one is shown
        does the renderer read the stream in front of tsdemux, with a video
        clock that ties their PTS to the picture (concept section 10: only
        what is active costs)."""
        self._arib_tracks, self._arib_demux, self._arib_probe_id = [], None, 0
        self._arib_clock = None
        if not aribcap.available():
            self._arib = None
            return
        token = self._token
        self._arib = subrender.AribRenderer(
            self.sid, self._cue_position, self._arib_clock_offset,
            lambda text: self.emit("caption-text", text),
            lambda fn, *a: GLib.idle_add(lambda: token == self._token and fn(*a) and False),
            self._on_arib_tracks)
        pb.connect("deep-element-added", self._on_arib_element, token)

    def _on_arib_element(self, _bin, _sub, element, token):
        """Note the tsdemux of the programme (not one inside an adaptive
        demuxer); nothing is attached to it until captions are shown."""
        try:
            f = element.get_factory()
            if f is None or f.get_name() != "tsdemux" or _inside_demuxer(element):
                return
            GLib.idle_add(self._arib_demux_found, token, element)
        except Exception as e:  # noqa: BLE001 - captions must never cost the playback
            debuglog.write("Player", f"ARIB captions: {e}")

    def _arib_demux_found(self, token, element):
        if token == self._token and self._arib is not None:
            self._arib_demux = element
            if self._sub_choice and self._sub_choice[0] == "arib":
                self._arib_follow(*self._sub_choice)
        return False

    def _arib_pmt(self, raw, pmt):
        """Main loop: the PMT of what plays names the caption streams."""
        if self._arib is None:
            return False
        self._arib.pmt(raw)
        pids = [pid for pid, _profile in aribcap.caption_streams(pmt)]
        if set(pids) == {t[0] for t in self._arib_tracks}:
            return False                 # the same streams: keep the languages they told
        from . import channelcontext
        lang = channelcontext.arib_language(getattr(self.capture, "channel", None), self.settings)
        self._on_arib_tracks([(pid, 1, lang) for pid in pids])
        return True

    def _arib_clock_offset(self):
        clock = self._arib_clock
        return None if clock is None else clock.offset

    def _arib_attach(self):
        """Read the stream in front of tsdemux while captions are shown."""
        demux = self._arib_demux
        if demux is None or self._arib_probe_id:
            return
        clock = next((c for c in self._ts_clocks if c.offset is not None), None)
        if clock is None:
            clock = tsclock.TsClock()
            clock.watch(demux)
            self._arib_own_clock = clock
        self._arib_clock = clock
        self._arib_probe_id = demux.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM, self._arib_probe)

    def _arib_detach(self):
        demux, probe = self._arib_demux, self._arib_probe_id
        self._arib_probe_id = 0
        if demux is not None and probe:
            demux.get_static_pad("sink").remove_probe(probe)
        own, self._arib_own_clock = getattr(self, "_arib_own_clock", None), None
        if own is not None:
            own.unwatch()
        self._arib_clock = None

    def _arib_probe(self, _pad, info):
        arib = self._arib
        try:
            if arib is None:
                pass
            elif info.type & Gst.PadProbeType.BUFFER:
                buf = info.get_buffer()
                ok, m = buf.map(Gst.MapFlags.READ)
                if ok:
                    data = bytes(m.data)
                    buf.unmap(m)
                    arib.feed(data)
            elif info.get_event().type == Gst.EventType.FLUSH_STOP:
                arib.flush()
        except Exception as e:  # noqa: BLE001
            debuglog.write("Player", f"ARIB captions: {e}")
        return Gst.PadProbeReturn.OK

    def _on_arib_tracks(self, tracks):
        """The caption tracks: from the PMT, then with the languages the
        captions announce."""
        if tracks == self._arib_tracks:
            return
        self._arib_tracks = list(tracks)
        add = getattr(self.capture, "add_pid", None)
        for pid in {t[0] for t in tracks} if add is not None else ():
            add(pid)                     # a channel list without the captions' PID
        self.emit("tracks")

    def _arib_follow(self, kind, key):
        """The subtitle choice changed: show the ARIB captions *key* (PID,
        language number) when *kind* is "arib", else none."""
        arib = getattr(self, "_arib", None)
        if arib is None:
            return
        if kind == "arib":
            arib.show(trackcatalog.Track(trackcatalog.SUBTITLE, subrender.ARIB,
                                         origin=subrender.arib_origin(*key)))
            self._arib_attach()
            return
        if not arib.state().on:
            return
        self._arib_detach()
        drawer = arib.off()
        if drawer is not None and debuglog.enabled():
            debuglog.write("Player", f"ARIB captions: {arib.summary(drawer)}")

    def _arib_shown(self):
        """(PID, language number) of the captions shown, or None."""
        arib = getattr(self, "_arib", None)
        if arib is None or not arib.state().on:
            return None
        return subrender.arib_key(arib.state().track)

    def _end_arib(self):
        self._arib_follow(None, None)
        self._arib_detach()
        self._arib_tracks = []
        self._arib_demux = None

    def _arib_label(self, code):
        name = language_name(code)
        return f"{name} (ARIB)" if name else _("Closed captions ({tag})").format(tag="ARIB")

    # -- the DVB-SUB renderer in the shadow (stage F) ---------------------------------

    def _dvbsub_shadow_hook(self, pb):
        """Debug mode: the DVB-SUB renderer gets a copy of what the old path,
        dvbsuboverlay, gets while it shows DVB subtitles, and writes what it
        decoded to the debug log when they go off. The probe only copies;
        nothing waits for the renderer, nothing is drawn."""
        try:
            renderer = subrender.DvbSubRenderer(self._on_dvbsub_page)
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"DVB-SUB renderer (shadow) not started: {e}")
            return
        self._dvbsub_shadow = (renderer, None)
        pb.connect("deep-element-added", self._on_dvbsub_overlay)

    def _on_dvbsub_overlay(self, _bin, _sub, element):
        f = element.get_factory()
        if f is not None and f.get_name() == "dvbsuboverlay":
            element.get_static_pad("text_sink").add_probe(
                Gst.PadProbeType.BUFFER, self._feed_dvbsub_shadow, self._dvbsub_shadow[0])

    def _dvbsub_shown(self):
        """Text subtitles picked and on (the old path shows them)."""
        pb, choice = self.playbin, self._sub_choice
        return pb is not None and bool(pb.get_property("flags") & PLAY_FLAGS_TEXT) and \
            bool(choice) and choice[0] == "text"

    @staticmethod
    def _dvbsub_track(stream_id):
        """The name of a DVB subtitle stream: its PID ("pid:0x42"), which
        tsdemux puts at the end of the stream id."""
        tail = (stream_id or "").replace(":", "/").rsplit("/", 1)[-1]
        try:
            return f"pid:0x{int(tail, 16):X}" if 2 <= len(tail) <= 8 else "text"
        except ValueError:
            return "text"

    def _feed_dvbsub_shadow(self, pad, info, renderer):
        """Streaming thread: whatever happens in the shadow, the buffer goes on."""
        try:
            self._dvbsub_shadow_buffer(pad, info, renderer)
        except Exception as e:  # noqa: BLE001 - the shadow must never cost the subtitles
            debuglog.write("Player", f"DVB-SUB renderer (shadow): {e}")
        return Gst.PadProbeReturn.OK

    def _dvbsub_shadow_buffer(self, pad, info, r):
        if self._dvbsub_shadow is None or r is not self._dvbsub_shadow[0] or \
                not self._dvbsub_shown():
            return                      # an old pipeline, or not shown
        track = self._dvbsub_track(pad.get_stream_id())
        st = r.state()
        if st.on and st.track != track:
            if not self._dvbsub_restart:    # another stream: report, then start again
                self._dvbsub_restart = True
                GLib.idle_add(self._restart_dvbsub_shadow, r)
            return
        if not st.on:
            self._dvbsub_shadow = (r, subrender.DvbSubShadow(track))
            r.show(trackcatalog.Track(trackcatalog.SUBTITLE, subrender.DVB_SUB, origin=track))
        buf = info.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if not ok:
            return
        data = bytes(m.data)
        buf.unmap(m)
        ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        r.feed(data, subrender.stream_time(ev.parse_segment() if ev else None, buf.pts))

    def _restart_dvbsub_shadow(self, r):
        self._dvbsub_restart = False
        shadow = self._dvbsub_shadow
        if shadow is not None and shadow[0] is r and r.state().on:
            self._report_dvbsub_shadow(shadow)
        return False

    def _on_dvbsub_page(self, page, t):
        shadow = self._dvbsub_shadow
        if shadow is not None and shadow[1] is not None:
            shadow[1].saw_page(page, t)

    def _dvbsub_shadow_follow(self):
        """Main loop: subtitles picked. DVB subtitles that went off: the
        renderer decodes what is left, reports and goes off (the next buffer
        of a stream shown starts it again)."""
        shadow = self._dvbsub_shadow
        if shadow is not None and shadow[0].state().on and not self._dvbsub_shown():
            self._report_dvbsub_shadow(shadow)

    def _report_dvbsub_shadow(self, shadow):
        r, cmp = shadow
        try:
            r.decode()
            line = cmp.report(r.state()) if cmp is not None else None
        except Exception as e:  # noqa: BLE001
            line = f"DVB-SUB renderer (shadow): {e}"
        r.off()
        if line:
            debuglog.write("Player", line)

    def _end_dvbsub_shadow(self):
        shadow, self._dvbsub_shadow = self._dvbsub_shadow, None
        if shadow is not None and shadow[0].state().on:
            self._report_dvbsub_shadow(shadow)

    # -- closed captions drawn by LinDVB's CEA-608 and CEA-708 renderers (stage F) --

    def _cc_draw_follow(self, kind, key):
        """Closed captions picked: LinDVB's CEA-708 renderer decodes service
        *key* (CEA-608 renderer: channel -*key*, a stream without CEA-708)
        off the video thread and the drawer shows its text over the picture
        when the frame that brought it is shown, as teletext subtitles are.
        cc708overlay drew CEA-708 before and still does with
        LINDVB_CC708OVERLAY=1 (lindvb.captions). In debug mode the log says
        what was drawn."""
        self._end_cc_draw()
        if kind != "cc" or not isinstance(key, int) or not key or self.cc is None or \
                (key > 0 and self.cc.old):
            return
        renderer, fmt, origin, name = _caption_renderer(key)
        log = subrender.CaptionShadow(name, drawn=True) if debuglog.enabled() else None
        drawer = subrender.CaptionDrawer(self._cue_position, self._draw_caption)

        def on_text(text, t):
            if log is not None:
                log.saw_new(text, t)
            drawer.add(text, t)
        try:
            r = renderer(on_text)
            r.show(trackcatalog.Track(trackcatalog.SUBTITLE, fmt, origin=origin))
        except Exception as e:  # noqa: BLE001 - the captions must never cost the playback
            debuglog.write("Player", f"{fmt} renderer not started: {e}")
            return
        self._cc_draw = (r, drawer, log)
        self.cc.listen(r.feed, "draw")
        drawer.start()

    def _draw_caption(self, text):
        if self._cc_draw is not None:
            self.emit("caption-text", text)

    def _end_cc_draw(self):
        draw = self._cc_draw
        if draw is None:
            return
        r, drawer, log = draw
        if self.cc is not None:
            self.cc.listen(None, "draw")
        drawer.stop()                   # what shows goes
        self._cc_draw = None
        try:
            r.decode()
            line = log.report(r.state()) if log is not None else None
            if line:
                line += "; " + drawer.summary()
        except Exception as e:  # noqa: BLE001
            line = f"{r.kind} renderer: {e}"
        r.off()
        if line:
            debuglog.write("Player", line)

    # -- the CEA-608 and CEA-708 renderers in the shadow (stage F) ------------------

    def _cc_shadow_follow(self, kind, key):
        """Debug mode: closed captions picked. Beside what draws them, the
        CEA-608 renderer decodes the channel that by convention carries the
        same captions (service 1: CC1, service 2: CC3), and with the old path
        (cc708overlay) the CEA-708 renderer decodes service *key*; each
        writes what it decoded to the debug log when they go off. They only
        note; nothing is drawn."""
        self._end_cc_shadow()
        if kind != "cc" or not isinstance(key, int) or self.cc is None or not debuglog.enabled():
            return
        shadows = []
        tracks = [(subrender.Cea708Renderer, subrender.CEA708, f"cc:{key}", f"service {key}")] \
            if self.cc.old else []
        channel = {1: 1, 2: 3}.get(key)
        if channel:
            tracks.append((subrender.Cea608Renderer, subrender.CEA608, f"cc:CC{channel}",
                           f"CC{channel}"))
        for renderer, fmt, origin, name in tracks:
            try:
                cmp = subrender.CaptionShadow(name)
                r = renderer(cmp.saw_new)
                r.show(trackcatalog.Track(trackcatalog.SUBTITLE, fmt, origin=origin))
            except Exception as e:  # noqa: BLE001 - the shadow must never cost the captions
                debuglog.write("Player", f"{fmt} renderer (shadow) not started: {e}")
                continue
            shadows.append((r, cmp))
        if not shadows:
            return
        self._cc_shadow = (self.cc, shadows)
        feeds = [r.feed for r, _cmp in shadows]
        self.cc.listen(lambda data, fmt, t: [f(data, fmt, t) for f in feeds], "shadow")

    def _end_cc_shadow(self):
        shadow, self._cc_shadow = self._cc_shadow, None
        if shadow is None:
            return
        cc, shadows = shadow
        cc.listen(None, "shadow")
        for r, cmp in shadows:
            try:
                r.decode()              # what came since the last look
                line = cmp.report(r.state())
            except Exception as e:  # noqa: BLE001
                line = f"{r.kind} renderer (shadow): {e}"
            r.off()
            if line:
                debuglog.write("Player", line)

    def teletext_pages(self):
        """Teletext subtitle pages offered for the current stream."""
        if self._ttx_pages:
            return list(self._ttx_pages)
        if self._ttx_present:
            return [TeletextPage(p) for p in DEFAULT_SUBTITLE_PAGES]
        return []

    def has_teletext(self):
        """The current stream carries teletext (seen in the PMT or demuxed)."""
        return self._ttx_present or self._ttx_in_pmt or bool(self._ttx_pages)

    def _on_section(self, msg):
        if GstMpegts is None:
            return
        section = GstMpegts.message_parse_mpegts_section(msg)
        if section is None or section.section_type != GstMpegts.SectionType.PMT:
            return
        data = section.get_data()
        raw = data.get_data() if hasattr(data, "get_data") else bytes(data)
        try:
            program, pages = subtitle_pages_from_pmt(bytes(raw))
            _program, present = teletext_in_pmt(bytes(raw))
            pmt = parse_pmt(bytes(raw))
            ad = pmt_described_pids(bytes(raw))
        except ValueError:
            return
        if self.sid and program != self.sid:
            return
        if bytes(raw) != self._pmt_raw:
            self._pmt_raw = bytes(raw)
            self._shadow_catalog_later()
            self._arib_pmt(bytes(raw), pmt)
        cc = captions.caption_services_from_descriptors(pmt.program_info)
        for _st, _pid, _ca, info in pmt.streams:
            cc.update(captions.caption_services_from_descriptors(info))
        changed = present != self._ttx_in_pmt or cc != self._cc_pmt
        changed = self._described_pids(ad) or changed
        self._cc_pmt = cc
        self._ttx_in_pmt = present
        if pages and pages != self._ttx_pages:
            self._ttx_pages = pages
            changed = True
        if changed:
            self.emit("tracks")

    def _described_pids(self, ad):
        """The PMT names the audio description PIDs *ad*. True when that is new."""
        if ad == self._ad_pids:
            return False
        self._ad_pids = ad
        if self._audio_pref_done and self.audio_track_info()[1] == self._auto_audio:
            # the sound was chosen before the PMT named the audio
            # description tracks, and not by the user: choose again
            self._audio_pref_done = False
            self._tracks_changed()
        return True

    # -- sources ------------------------------------------------------------

    def play_capture(self, capture, sid, offset=None):
        """Play a DVB capture, starting at the live end or at a byte offset."""
        debuglog.write("Player", f"play adapter {getattr(capture, 'adapter', '?')} sid {sid}"
                                 f"{'' if offset is None else f' from byte {offset}'}")
        self._cancel_reconnect()
        if capture is not self.capture or sid != self.sid:
            self._reset_metadata()
        self.capture, self.sid, self.uri = capture, sid, None
        self._ssm_source = None
        self._token += 1
        _, end = capture.store.bounds()
        if offset is None:
            offset = max(0, end - int(capture.byte_rate() * 0.5))
        self._start_offset = offset
        self._delay = max(0.0, (end - offset) / capture.byte_rate())
        self._paused_at = None
        pb = self._build()
        self._start_buffer_cues()
        if getattr(capture, "meta_titles", False):
            self._start_meta(capture, offset)
        pb.set_property("uri", "appsrc://")
        self.paused = False
        pb.set_state(Gst.State.PLAYING)
        self._dry_timer = GLib.timeout_add(DRY_LOOK_MS, self._look_dry, self._token)

    def play_uri(self, uri, live=False, rendition=None):
        """Play a file or an address; *live*: a channel's stream, opened again
        when its connection breaks (files and archives play to their end).
        *rendition*: (EXT-X-MEDIA TYPE, NAME) of an HLS audio or subtitle
        rendition to pick from the start (opens the stream with playbin3)."""
        debuglog.write("Player", f"play {'live stream' if live else 'file / address'} {uri} "
                                 f"(engine {self.settings.get('stream_engine', 'auto')})")
        self._cancel_reconnect()
        self._retry = Retry() if live else None
        self.capture, self.sid = None, 0
        if "://" not in uri:
            uri = Gst.filename_to_uri(uri)
        if _is_dash_url(uri) and uri.startswith("file://"):
            uri = self._saved_dash(uri)
            if uri is None:
                return
        if uri != self.uri:
            self._reset_metadata()
        if rendition:
            self._want_rendition = tuple(rendition)
        self.uri = uri
        self._pending_seek = None
        self._token += 1
        self._fallback_done = False
        if uri.startswith("file://") and uri.lower().endswith((".ts", ".m2ts", ".mts")):
            # a TS recording of an HLS channel holds its track catalog
            try:
                path = GLib.filename_from_uri(uri)[0]
            except (GLib.Error, TypeError):
                path = None
            if path:
                threading.Thread(target=self._read_file_catalog,
                                 args=(path, self._token), daemon=True).start()
        if _is_hls_url(uri) and (uri not in self._hls_alt_audio or
                                 self._hls_quality.get(uri) != self.stream_quality):
            # look at the master playlist first (in the background): its
            # audio renditions pick the pipeline, and a playlist the server
            # sends compressed is handed to GStreamer unpacked
            self._teardown()
            self._hls_quality[uri] = self.stream_quality
            threading.Thread(target=self._probe_hls, args=(uri, self._token, self.stream_quality),
                             daemon=True).start()
        elif _is_dash_url(uri) and uri.startswith(("http://", "https://")) and \
                uri not in self._dash_local:
            # look at the manifest first (in the background): the names of
            # its audio sets, and a live manifest whose segments GStreamer
            # would count wrong is handed to it rewritten (lindvb.dashlive)
            self._teardown()
            threading.Thread(target=self._probe_dash, args=(uri, self._token),
                             daemon=True).start()
        else:
            self._start_uri(self._engine_pb3(uri))

    def _saved_dash(self, uri):
        """A DASH manifest in a file: a live one is played from the address
        it names (<Location>); without one it cannot play (GStreamer reads
        the file again for new segments and finds none), so say so and
        return None."""
        try:
            path = Gst.uri_get_location(uri) or ""
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read(dashlive.MANIFEST_LIMIT)
        except (OSError, ValueError, TypeError):
            return uri
        live, address = dashlive.saved_live(text)
        if not live:
            return uri
        if address:
            debuglog.write("Player", f"DASH: {uri} is a saved live manifest; playing {address}")
            return address
        debuglog.write("Player", f"DASH: {uri} is a saved live manifest without an address")
        self._teardown()
        self.uri = uri
        self.emit("error", dashlive.saved_live_message())
        return None

    def _probe_dash(self, uri, token):
        """Thread: the audio adaptation sets of a DASH stream with their
        labels and roles (dashdemux2 hands on only their languages), and
        whether GStreamer gets the manifest rewritten."""
        media, local, why, fetched = None, None, "", False
        try:
            text, _final, _z = fetch_manifest(uri, dashlive.MANIFEST_LIMIT, 4)
            fetched = True
            local, why = dashlive.check(uri, text)
            media = parse_dash_audio(text)
            self.variants[uri] = streamquality.variants(text)
        except (OSError, ValueError):
            pass
        GLib.idle_add(self._dash_probed, uri, token, fetched, media, local, why)

    def _dash_probed(self, uri, token, fetched, media, local, why):
        from .streaminfo import dash_audio_log_lines
        if media is not None and uri not in self.renditions:
            for line in dash_audio_log_lines(media):
                debuglog.write("Player", line)
            self.renditions.setdefault(uri, media)
        if fetched:
            self._dash_local[uri] = local
        if local:
            debuglog.write("Player", f"DASH: {why}; handing GStreamer the manifest rewritten")
        if token == self._token and self.uri == uri and not self.capture:
            self._start_uri(self._engine_pb3(uri))
        return False

    def _on_drm_element(self, _bin, _sub, element):
        """The Widevine decryptor (a protected DASH stream): its licences."""
        f = element.get_factory()
        if f is not None and f.get_name() == widevine.ELEMENT and self.uri:
            widevine.attach(element, self.uri, log=lambda t: debuglog.write("Player", t))

    def _engine_pb3(self, uri):
        """True to open *uri* with playbin3."""
        engine = self.settings.get("stream_engine", "auto")
        if not _has_playbin3() or engine not in ("auto", "playbin3"):
            return False
        if engine == "playbin3":
            return True
        # only playbin3 (hlsdemux2) plays HLS subtitle renditions
        return bool(_is_hls_url(uri) and (self._hls_alt_audio.get(uri) or self._want_rendition))

    def _probe_hls(self, uri, token, quality="auto"):
        media = []
        try:
            text, unpacked, why = _fetch_text(uri, quality=quality)
            alt = hls_has_alternate_audio(text)
            media = parse_hls(text).get("media", [])
            self.variants[uri] = streamquality.variants(text)
        except (OSError, ValueError):
            alt, unpacked, why = False, None, ""
        GLib.idle_add(self._probe_done, uri, token, alt, unpacked, media, why)

    def _probe_done(self, uri, token, alt, unpacked=None, media=None, why=""):
        self._hls_alt_audio[uri] = alt
        if media is not None:
            self.renditions[uri] = media
        if unpacked:
            debuglog.write("Player", f"{why}; handing GStreamer the playlist itself")
            self._hls_unpacked[uri] = unpacked
        else:
            self._hls_unpacked.pop(uri, None)
        if token == self._token and self.uri == uri and not self.capture:
            self._start_uri(self._engine_pb3(uri))
        return False

    def _hold_variant(self, element, factory):
        """A quality profile or a variant chosen for the channel: hold the
        adaptive demuxer on that variant (lindvb.streamquality)."""
        found = self.variants.get(self.uri) or []
        variant = streamquality.pick(found, self.stream_quality)
        settings = streamquality.demuxer_settings(factory, variant, element.find_property)
        if variant is None and self.stream_quality == "uhd":
            # the variants are unknown: the best one by a fixed, very high speed
            for prop in ("connection-bitrate", "connection-speed"):
                spec = element.find_property(prop)
                if spec is not None:
                    settings[prop] = getattr(spec, "maximum", 0) or 0
        for k, v in settings.items():
            try:
                element.set_property(k, v)
            except (TypeError, OverflowError, ValueError):
                pass
        if variant is not None:
            debuglog.write("Player", f"quality {self.stream_quality}: holding "
                                     f"{streamquality.label(variant, found)} of {len(found)} variants")

    def _start_uri(self, pb3):
        uri = self._hls_unpacked.get(self.uri) or self._dash_local.get(self.uri) or self.uri
        debuglog.write("Player", f"open with {'playbin3' if pb3 else 'playbin'}")
        real, self._ssm_source = ssm_rtp_to_udp(uri) if uri.startswith(("rtp://", "udp://")) \
            else (uri, None)
        pb = self._build(pb3)
        pb.set_property("uri", real)
        sub = _recording_subtitles(real) if not pb3 else None
        self._sub_file_hide = False
        self._sub_file_label = _recording_subtitles_label(real, sub) if sub else ""
        if sub:
            # a TS recording's subtitles are .srt files beside it (lindvb.recsubs).
            # playbin only opens the file with text switched on: switched off
            # again once it plays (unless subtitles are wanted)
            debuglog.write("Player", f"subtitles of the recording: {sub}")
            pb.set_property("suburi", sub)
            if not self._text_wanted():
                pb.set_property("flags", pb.get_property("flags") | PLAY_FLAGS_TEXT)
                self._sub_file_hide = True
        self.paused = False
        pb.set_state(Gst.State.PLAYING)

    # -- a refused stream: ask the CDN behind the gateway ------------------
    def _on_refused(self, err, debug=""):
        """401, 403 or 451 for an internet stream.

        The first refusal of a playback is answered by resolving the address
        (a DVB-I gateway redirects to the broadcaster's CDN) and playing what
        it points at. Until that answer comes, the errors that follow from the
        refusal ("Internal data stream error", "Can't typefind stream") are
        kept out of the way, so the message the user sees names the refusal
        and the host that sent it, not the noise after it.
        """
        if self.capture or not self.uri:
            return False
        if http_status(err, debug) not in REFUSED_CODES:
            return False
        if not self.uri.startswith(("http://", "https://")):
            return False
        text = describe_error(err, debug)
        if self._resolve_token != self._token:
            self._resolve_token = self._token
            self._error_token = self._token         # keep the follow-up errors quiet
            hint = redirect_target(debug)
            debuglog.write("Player", f"refused ({text}); resolving {self.uri}"
                                     + (f" (redirect to {hint})" if hint else ""))
            threading.Thread(target=self._resolve_worker, args=(self.uri, self._token, text),
                             daemon=True).start()
            return True
        # the address behind the gateway refuses us too: say so, once
        if self._refused_token != self._token:
            self._refused_token = self._token
            self.emit("error", text)
        return True

    def _resolve_worker(self, uri, token, text):
        trace = []
        try:
            target = resolve_redirects(uri, trace=trace)
        except OSError as e:
            debuglog.write("Player", f"resolving {uri} failed: {e}")
            target = uri
        if trace:
            debuglog.write("Player", f"resolve {uri}: " + "; ".join(trace))
        where = host_addresses(target)
        if where:
            debuglog.write("Player", f"addresses of {where}")
        GLib.idle_add(self._resolved, token, uri, target, text)

    def _resolved(self, token, uri, target, text):
        if token != self._token or self.uri != uri or self.capture:
            return False
        if target == uri:
            self._refused_token = self._token
            self.emit("error", text)
            return False
        debuglog.write("Player", f"playing the resolved address {target}")
        self.uri = target
        self._played = False
        self._fallback_done = False
        self._start_uri(self._pb3)
        return False

    def _fallback_to_playbin(self, token):
        if token == self._token and self.uri and not self.capture:
            self._hls_alt_audio[self.uri] = False
            self._start_uri(False)
        return False

    def _video_output_failed(self, msg, err, dbg):
        """An error of the GPU video output (VideoBin.guarded): from
        inside it, or a picture it refused (not-negotiated). The rest of the
        session shows the picture through the appsink, as before; playback
        goes on. True when the error is handled."""
        if self._video_error_token == self._token:
            return True             # more errors of the pipeline being replaced
        if not gl_output_error(self.video, msg, dbg):
            return False
        self._video_error_token = self._token
        if damaged_picture_error(msg, dbg, self.video_decoder):
            debuglog.write("Player", "the graphics card could not decode a damaged picture; "
                                     "copying the frames until the next channel")
            self._copy_until_stop = True
            self.video = VideoBin(self.video.picture, False)
            GLib.idle_add(self._video_fallback, self._token, False)
            return True
        print(f"Video output through the graphics card failed: {err.message} ({dbg}); "
              f"copying the frames again")
        debuglog.write("Player", "video output through the graphics card failed, "
                                 "back to copying the frames")
        gl_output_failed()
        self.video = VideoBin(self.video.picture, False)
        GLib.idle_add(self._video_fallback, self._token)
        return True

    def _video_fallback(self, token, tell=True):
        if token == self._token and (self.capture or self.uri):
            self.restart()
            if tell:
                self.emit("notice", _("Video output through the graphics card failed; "
                                      "the picture is shown the usual way again."))
        return False

    def _hw_fallback(self, token, gpu):
        if token == self._token and (self.capture or self.uri):
            self.restart()
            self.emit("hw-fallback", hwaccel.NAMES.get(gpu, gpu))
        return False

    # -- reconnecting -------------------------------------------------------
    def _network_stream(self):
        return bool(self.uri and not self.capture and
                    self.uri.split("://", 1)[0].lower() in ("http", "https", "udp", "rtp"))

    def _live_stream(self):
        """No duration: a live stream (an ending file plays to its end)."""
        if not self.playbin:
            return True
        ok, dur = self.playbin.query_duration(Gst.Format.TIME)
        return not ok or dur <= 0

    def _try_reconnect(self, reason):
        """The connection of a played internet stream broke: open it again
        after a while (lindvb.ipstream.Retry). False when it is not tried."""
        if not self.settings.get("stream_reconnect", True) or not self._network_stream() or \
                self._retry is None or not (self._played or self._reconnecting):
            return False
        if self._reconnect_timer:
            return True                  # more errors of the same break
        delay = self._retry.broken()
        if delay is None:
            self._reconnecting = False
            return False
        self._reconnecting = True
        token = self._token
        self._reconnect_timer = GLib.timeout_add(int(delay * 1000), self._reconnect, token)
        debuglog.write("Player", f"connection broke ({reason}), reconnecting in {delay:.0f} s")
        self.emit("reconnecting", int(delay), reason)
        return True

    def _reconnect(self, token):
        self._reconnect_timer = 0
        if token == self._token and self.uri and not self.capture:
            self._start_uri(self._pb3)
        return False

    def _cancel_reconnect(self):
        if self._reconnect_timer:
            GLib.source_remove(self._reconnect_timer)
            self._reconnect_timer = 0
        self._reconnecting = False

    def set_audio_delay(self, ms):
        """Shift the sound against the picture (ms, + = sound later)."""
        self.audio_delay_ms = int(ms)
        if self.playbin:
            self.playbin.set_property("av-offset", -self.audio_delay_ms * Gst.MSECOND)

    def stop(self):
        debuglog.write("Player", "stop")
        self._cancel_reconnect()
        self._token += 1
        self._teardown()
        if self._copy_until_stop:       # a damaged picture: see _video_output_failed
            self._copy_until_stop = False
            self.video = VideoBin(self.video.picture, gtk4_sink_wanted(self.settings),
                                  system_memory=True)
        self.capture = None
        self._reset_metadata()
        self.emit("state", "stopped")

    # -- transport ----------------------------------------------------------

    def can_timeshift(self):
        """False for live TV whose capture has no timeshift buffer (off)."""
        return not self.capture or getattr(self.capture, "timeshift", True)

    def toggle_pause(self):
        if not self.playbin or not self.can_timeshift():
            return
        if self._dry_since is not None:
            # waiting for the stream (_look_dry): the user's pause takes over
            self._delay += time.time() - self._dry_since
            self._dry_since = None
        self.paused = not self.paused
        if self.paused:
            self._paused_at = time.time()
        elif self._paused_at:
            self._delay += time.time() - self._paused_at
            self._paused_at = None
        self.playbin.set_state(Gst.State.PAUSED if self.paused else Gst.State.PLAYING)
        if self._admix is not None:
            if self.paused:
                self._admix.pause()
            else:
                # the main pipeline gets its new base time when it plays again
                GLib.timeout_add(50, lambda: (self._admix is not None
                                              and self._admix.resume(), False)[1])
        self.emit("state", "paused" if self.paused else "playing")

    def timeshift_delay(self):
        """Seconds behind live for DVB playback (grows while paused)."""
        if not self.capture:
            return 0.0
        d = self._delay
        if self._paused_at:
            d += time.time() - self._paused_at
        if self._dry_since is not None:
            d += time.time() - self._dry_since
        return d

    def played_offset(self):
        """Approximate byte offset of what is on screen in the capture."""
        if not self.capture:
            return 0
        _, end = self.capture.store.bounds()
        return max(0, end - int(self.timeshift_delay() * self.capture.byte_rate()))

    def jump(self, seconds):
        if self.capture and not self.can_timeshift():
            return
        if self.capture:
            start, end = self.capture.store.bounds()
            off = self.played_offset() + int(seconds * self.capture.byte_rate())
            off = min(max(start, off), max(start, end - int(self.capture.byte_rate())))
            self.play_capture(self.capture, self.sid, off)
        elif self.playbin:
            ok, pos = self.playbin.query_position(Gst.Format.TIME)
            if ok:
                self.playbin.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                         max(0, pos + int(seconds * Gst.SECOND)))

    def go_live(self):
        if self.capture:
            self.play_capture(self.capture, self.sid)

    def position(self):
        """(position, duration) in seconds for files, None for live."""
        if not self.playbin or self.capture:
            return None
        ok1, pos = self.playbin.query_position(Gst.Format.TIME)
        ok2, dur = self.playbin.query_duration(Gst.Format.TIME)
        if ok1 and ok2 and dur > 0:
            return pos / Gst.SECOND, dur / Gst.SECOND
        return None

    def seek_to(self, seconds):
        if self.playbin and not self.capture:
            self.playbin.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                                     int(seconds * Gst.SECOND))

    def set_rate(self, rate):
        """Play rate for files (0.5 .. 2.0)."""
        self.rate = rate
        if self.playbin and not self.capture:
            ok, pos = self.playbin.query_position(Gst.Format.TIME)
            if ok:
                self.playbin.seek(rate, Gst.Format.TIME,
                                  Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                  Gst.SeekType.SET, pos, Gst.SeekType.NONE, 0)

    # -- audio / video ------------------------------------------------------

    @property
    def volume(self):
        return self._volume

    @volume.setter
    def volume(self, v):
        self._volume = min(1.5, max(0.0, v))
        if self.playbin:
            self.playbin.set_property("volume", self._volume)

    @property
    def mute(self):
        return self._mute

    @mute.setter
    def mute(self, m):
        self._mute = m
        if self.playbin:
            self.playbin.set_property("mute", m)

    def set_balance(self, **kw):
        self.balance.update(kw)
        self._apply_settings()

    def set_eq(self, band, gain):
        self.eq_gains[band] = gain
        if self.eq is not None and self.playbin:
            self.eq.set_property(f"band{band}", gain)

    def _tracks_changed(self):
        """Tags arrive from streaming threads; tell the UI once, on the main loop."""
        if not self._tracks_pending:
            self._tracks_pending = True

            def fire():
                self._tracks_pending = False
                self._apply_audio_preference()
                self._restore_admix()
                self.emit("tracks")
                self._shadow_catalog_later()
                return False
            GLib.idle_add(fire)

    # -- track catalog in shadow mode (stage D) ------------------------------------

    def _shadow_catalog_later(self):
        """Debug mode: compare the track catalog with the menus once the
        tracks have settled (3 s after the last change)."""
        if not debuglog.enabled():
            return
        if self._catalog_timer:
            GLib.source_remove(self._catalog_timer)
        self._catalog_timer = GLib.timeout_add(3000, self._shadow_catalog, self._token)

    def _shadow_catalog(self, token):
        """Write the catalog of what plays to the debug log, and where it
        differs from the audio and subtitle menus. Only on a change."""
        self._catalog_timer = 0
        if token != self._token or not self.playbin or not debuglog.enabled():
            return False
        try:
            catalog = self.track_catalog()
            tracks, _cur = self.audio_track_info()
            kinds = [kind for kind, _key, _label in self._subtitle_entries()]
            diff = trackcatalog.compare(catalog, tracks, kinds, is_audio_description)
        except (ValueError, IndexError) as e:
            debuglog.write(_TRACKS_LOG, f"catalog not built: {e}")
            return False
        said = (tuple(t.id for t in catalog), tuple(diff))
        if catalog and said != self._catalog_logged:
            self._catalog_logged = said
            debuglog.write(_TRACKS_LOG, "catalog: " + "; ".join(
                f"{t.id} = {trackcatalog.label(t, language_name)}"
                + ("" if t.in_buffer else " (not in the buffer)") for t in catalog))
            for line in diff:
                debuglog.write(_TRACKS_LOG, "the menu differs from the catalog: " + line)
        return False

    def _pb3_tracks_changed(self):
        """playbin3 has no audio-tags-changed signal: the stream collection,
        the selection and tags tell when the sound can be chosen."""
        if not self._audio_pref_done:
            self._tracks_changed()

    def _apply_audio_preference(self):
        """Once per channel or file: switch to the preferred audio format
        (Preferences › Playback) as soon as the tracks' codecs are known."""
        if self._audio_pref_done or not self.playbin:
            return
        tracks, cur = self.audio_track_info()
        if not tracks or not any(t.codec for t in tracks):
            return                          # the codecs come with later tags
        if cur < 0 and getattr(self, "_pb3", False):
            return                          # playbin3 has not chosen yet: it would undo the choice
        renditions = self._media("AUDIO")
        default = next((m.get("name") for m in renditions if m.get("default")), "")
        if default and len(tracks) < len(renditions) and \
                not any(t.title == default for t in tracks):
            return                          # the playlist's default track is still to come
        self._audio_pref_done = True
        idx = self._starting_track(tracks, cur, default)
        self._auto_audio = cur if idx is None else idx
        if idx is not None:
            self.select_audio(idx)

    def _starting_track(self, tracks, cur, default):
        """The track a channel or file starts with (None: the current one):
        the playlist's default, then the preferred language and audio
        description choice, then the preferred format."""
        start = cur
        if default and not (0 <= cur < len(tracks) and tracks[cur].title == default):
            # the timeshift buffer lists HLS audio renditions by PID: start
            # with the one the playlist marks as default, not the first PID
            start = next((i for i, t in enumerate(tracks) if t.title == default), cur)
        s = self.settings
        lang = language_track(
            tracks, start,
            playback_language(s.get("audio_language", AUDIO_LANGUAGE_AUTO), i18n.current),
            bool(s.get("audio_description_prefer", False)))
        if lang is not None:
            start = lang
        idx = preferred_track(tracks, s.get("audio_prefer", "off"), start)
        if idx is None and start != cur:
            idx = start
        return idx

    def tracks_in_use(self):
        """(audio PIDs, subtitle PIDs, teletext subtitles on) of what plays
        from a capture, or None when the audio track is not known yet."""
        pb = self.playbin
        if pb is None:
            return None
        audio, subs = set(), set()
        kind, key = self._sub_choice or (None, None)
        if self._pb3:
            for st in self._streams(Gst.StreamType.AUDIO):
                if st.get_stream_id() in self._selected:
                    audio.add(_pid_of(st.get_stream_id()))
            if kind == "text":
                subs.add(_pid_of(key))
        else:
            pad = pb.emit("get-audio-pad", pb.get_property("current-audio"))
            if pad is not None:
                audio.add(_pid_of(pad.get_stream_id()))
            if kind == "text" and isinstance(key, int):
                tpad = pb.emit("get-text-pad", key)
                if tpad is not None:
                    subs.add(_pid_of(tpad.get_stream_id()))
        if kind == "cue" and self._bcues is not None:
            # subtitle cues of an internet channel in the buffer (stage H)
            pid = (getattr(self.capture, "cue_pids", None) or {}).get(key)
            if pid:
                subs.add(pid)
        if kind == "arib":
            subs.add(key[0])
        audio.discard(-1)
        subs.discard(-1)
        if not audio:
            return None
        return audio, subs, kind == "ttx"

    def _tell_capture_tracks(self):
        cap = self.capture
        if cap is None or not hasattr(cap, "set_playing"):
            return
        try:
            t = self.tracks_in_use()
        except Exception as e:           # never let this break the track menu
            debuglog.write("Player", f"tracks in use: {e}")
            return
        if t is None:
            cap.set_playing(None)
        else:
            cap.set_playing(*t)

    def _streams(self, stype):
        """playbin3: the streams of one type in the current collection."""
        c = self._collection
        if c is None:
            return []
        out = []
        for i in range(c.get_size()):
            st = c.get_stream(i)
            if st.get_stream_type() & stype:
                out.append(st)
        return without_variant_sound(out)

    def _select_streams(self, stype, stream):
        """playbin3: keep the other selections, put `stream` (or none) for `stype`."""
        keep = [st.get_stream_id() for st in self._streams(~stype & 0xff)
                if st.get_stream_id() in self._selected]
        if stream is not None:
            keep.append(stream.get_stream_id())
        if keep:
            self.playbin.send_event(Gst.Event.new_select_streams(keep))

    @staticmethod
    def _track_from(tags, caps, codec_tag):
        t = AudioTrack()
        if tags:
            for attr, tag in (("language", Gst.TAG_LANGUAGE_CODE), ("title", Gst.TAG_TITLE),
                              ("codec", codec_tag)):
                ok, v = tags.get_string(tag)
                if ok and v:
                    setattr(t, attr, v)
        if caps and caps.get_size():
            st = caps.get_structure(0)
            ok, ch = st.get_int("channels")
            if ok:
                t.channels = ch
            if not t.codec and not st.get_name().startswith(("audio/x-raw", "text/x-raw")):
                t.codec = _codec_from_caps(st)
        return t

    def _decoded_channels(self):
        """Channels of the audio that is actually playing (after decoding)."""
        pad = self.eq.get_static_pad("sink") if self.eq is not None else None
        caps = pad.get_current_caps() if pad else None
        if caps and caps.get_size():
            ok, ch = caps.get_structure(0).get_int("channels")
            if ok:
                return ch
        return 0

    def _media(self, kind=None):
        """The HLS renditions of what plays (EXT-X-MEDIA), optionally of one
        TYPE ("AUDIO", "SUBTITLES", "CLOSED-CAPTIONS")."""
        url = self.uri or getattr(getattr(self.capture, "channel", None), "url", "") or ""
        media = self.renditions.get(url, [])
        return [m for m in media if not kind or m.get("type") == kind]

    @staticmethod
    def _stream_name(stream_id, kind):
        """The rendition name hlsdemux2 puts at the end of its stream ids
        (".../audio-Klare Sprache", ".../text-Deutsch"), or ""."""
        return hls_stream_name(stream_id, kind)

    def audio_track_info(self):
        """([AudioTrack], index of the current one or -1)."""
        if not self.playbin:
            return [], -1
        tracks, cur, pids = [], -1, []
        if self._pb3:
            for i, st in enumerate(self._streams(Gst.StreamType.AUDIO)):
                t = self._track_from(st.get_tags(), st.get_caps(), Gst.TAG_AUDIO_CODEC)
                sname = self._stream_name(st.get_stream_id(), "audio")
                if not t.title:
                    t.title = sname
                m = next((m for m in self._media("AUDIO") if m.get("name") == t.title), None)
                if m is None and sname:
                    # a DASH adaptation set (dashdemux2 names it by position)
                    m = next((m for m in self._media("AUDIO") if m.get("stream") == sname), None)
                    if m is not None and t.title == sname:
                        t.title = m.get("name", "")
                t.description = _describes_video(m) or \
                    _pid_of(st.get_stream_id()) in self._ad_pids
                tracks.append(t)
                pids.append(_pid_of(st.get_stream_id()))
                if st.get_stream_id() in self._selected:
                    cur = i
        else:
            audio = self._media("AUDIO")
            for i in range(self.playbin.get_property("n-audio")):
                pad = self.playbin.emit("get-audio-pad", i)
                caps = pad.get_current_caps() if pad else None
                t = self._track_from(self.playbin.emit("get-audio-tags", i), caps,
                                     Gst.TAG_AUDIO_CODEC)
                if audio and pad is not None and not t.title:
                    # an HLS audio rendition the timeshift reader put on a PID
                    # of its own (lindvb.ipstream.rendition_pid): its name
                    m = rendition_for_pid(audio, _pid_of(pad.get_stream_id()))
                    if m is not None:
                        t.title = m.get("name", "")
                        t.description = _describes_video(m)
                if pad is not None and _pid_of(pad.get_stream_id()) in self._ad_pids:
                    t.description = True
                tracks.append(t)
                pids.append(_pid_of(pad.get_stream_id()) if pad is not None else -1)
            cur = self.playbin.get_property("current-audio") if tracks else -1
        if 0 <= cur < len(tracks) and not tracks[cur].channels:
            tracks[cur].channels = self._decoded_channels()
        self._with_catalog(tracks, pids)
        if self._admix is not None and self._admix_track is not None:
            # the narration is mixed into the main sound: its entry is the one chosen
            cur = next((i for i, t in enumerate(tracks)
                        if t.track_id == self._admix_track), cur)
        return tracks, cur

    # -- audio description mixed by the receiver (lindvb.admix) -----------------------

    def _admix_wanted(self, track):
        """*track* is a narration LinDVB mixes into the main sound: the setting
        is on, a second reader can follow the buffer that plays and the main
        sound is decoded."""
        return bool(track.receiver_mix and self.settings.get("ad_receiver_mix")
                    and getattr(self.capture, "store", None) is not None
                    and not self.passthrough_formats
                    and self._duck is not None)

    def _start_admix(self, track):
        """Play the narration *track* beside the main sound."""
        self._stop_admix()
        try:
            pid = int(track.track_id.rsplit("0x", 1)[1], 16)
            mix = admix.AdMix(self.playbin, self.sid, pid, lambda src: Feeder(
                SegmentReader(self.capture.store, self._start_offset), src))
            mix.start()
        except Exception as e:  # noqa: BLE001 - the main sound plays on without it
            debuglog.write("Player", f"audio description mix: {e}")
            return False
        self._admix, self._admix_track = mix, track.track_id
        self._duck_probe = self._duck.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER, self._on_duck)
        if self.paused:
            mix.pause()
        debuglog.write("Player", f"audio description mixed in: {track.track_id}")
        return True

    def _stop_admix(self):
        mix, self._admix, self._admix_track = self._admix, None, None
        probe, self._duck_probe = getattr(self, "_duck_probe", 0), 0
        if probe and self._duck is not None:
            self._duck.get_static_pad("sink").remove_probe(probe)
            self._duck.set_property("volume", 1.0)
        if mix is not None:
            mix.stop()

    def _on_duck(self, pad, info):
        """Streaming thread: the main sound at the gain the narration asks for."""
        mix = self._admix
        try:
            buf = info.get_buffer()
            seg = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
            if mix is not None and seg is not None and buf.pts != Gst.CLOCK_TIME_NONE:
                t = seg.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
                self._duck.set_property("volume", mix.gain_at(t))
        except Exception:  # noqa: BLE001
            pass
        return Gst.PadProbeReturn.OK

    def _restore_admix(self):
        """After a jump in the buffer (a new pipeline): the narration chosen
        before is mixed in again once its track is known."""
        want = getattr(self, "_admix_choice", None)
        if not want or self._admix is not None or not self.playbin:
            return
        tracks, _cur = self.audio_track_info()
        i = next((k for k, t in enumerate(tracks) if t.track_id == want), None)
        if i is not None and self._admix_wanted(tracks[i]):
            self.select_audio(i)

    def _buffer_catalog_came(self, crc, tracks, token):
        """Feeder or file thread: a track catalog in the buffer or recording."""
        if token != self._token:
            return
        new = (crc, tuple(tracks))
        if new != self._buf_catalog:
            self._buf_catalog = new
            GLib.idle_add(self._buffer_catalog_changed, token)

    def _buffer_catalog_changed(self, token):
        if token == self._token:
            self._shadow_catalog_later()
        return False

    def _catalog_from_buffer(self):
        """The buffer's catalog while the PMT it was built with plays, else None."""
        return _held_catalog(getattr(self, "_buf_catalog", None), self._pmt_raw)

    def _read_file_catalog(self, path, token):
        """Thread: the track catalog at the start of a TS recording."""
        from .catalogbuffer import CatalogReader
        reader = CatalogReader()
        try:
            with open(path, "rb") as f:
                for _k in range(FILE_CATALOG_READ // (TS_PACKET * 4096)):
                    data = f.read(TS_PACKET * 4096)
                    if not data or token != self._token:
                        return
                    found = reader.feed(data)
                    if found:
                        self._buffer_catalog_came(found[0][1], found[0][2], token)
                        return
        except OSError:
            pass

    def track_catalog(self):
        """The track catalog of what plays (lindvb.trackcatalog): [Track],
        built again only when the PMT, the renditions or the subtitles in
        the buffer change; [] when it cannot be built.

        Where the buffer or the recording holds the catalog (an HLS stream
        with renditions, lindvb.catalogbuffer) and the PMT it was built with
        plays, that catalog is the one: it knows which rendition is on
        which PID, and a recording played later still names its tracks."""
        held_catalog = _held_catalog(getattr(self, "_buf_catalog", None), self._pmt_raw)
        if held_catalog is not None:
            return held_catalog
        if not (self._pmt_raw or self._media()):
            return []
        media = self._media()
        held = tuple(self.buffer_subtitles())
        # _media() gives a new list each time: the renditions themselves are the key
        key = (self._pmt_raw, tuple(id(m) for m in media), held, bool(self.capture))
        if self._catalog_key != key:
            self._catalog_key = key
            try:
                self._catalog = trackcatalog.catalog_for(
                    self._pmt_raw, media, rendition_for_pid,
                    buffered=True if self.capture else None, held_subtitles=held)
            except (ValueError, IndexError):
                self._catalog = []
        return self._catalog

    def _catalog_by(self, kind):
        """The tracks of *kind* in the catalog, by origin ("pid:0x1F5")."""
        return {t.origin: t for t in self.track_catalog() if t.kind == kind}

    def _with_catalog(self, tracks, pids):
        """Stage D: the sound menu takes what the track catalog knows of a
        track (its id, the audio description role, a narration to mix in)
        rather than working it out again; tracks the catalog does not know
        keep what the stream says."""
        by = self._catalog_by(trackcatalog.AUDIO)
        if not by:
            return
        for t, pid in zip(tracks, pids):
            cat = by.get(f"pid:0x{pid:X}") if pid is not None and pid >= 0 else None
            if cat is None:
                continue
            t.track_id = cat.id
            if cat.name:
                t.title = cat.name
            t.description = cat.described or t.description
            t.receiver_mix = cat.receiver_mix
            t.roles = cat.roles

    def _text_streams(self):
        """[(key, label)] of the text and DVB subtitle streams: the key is the
        stream id (playbin3) or the index (playbin)."""
        if not self.playbin:
            return []
        if self._pb3:
            streams = self._streams(Gst.StreamType.TEXT)
            items = [(st.get_stream_id(), st.get_tags(),
                      self._stream_name(st.get_stream_id(), "text")) for st in streams]
        else:
            n = self.playbin.get_property("n-text")
            ext = getattr(self, "_sub_file_label", "")
            # the .srt beside a recording comes as the last text stream
            items = [(i, self.playbin.emit("get-text-tags", i),
                      ext if ext and i == n - 1 else "") for i in range(n)]
        out = []
        for i, (key, tags, name) in enumerate(items):
            label = name or f"Subtitles {i + 1}"
            if tags:
                ok, lang = tags.get_string(Gst.TAG_LANGUAGE_CODE)
                ok2, codec = tags.get_string(Gst.TAG_SUBTITLE_CODEC)
                lname = language_name(lang) if ok else None
                if lname and not name:
                    label = lname
                if ok2 and codec:
                    label += f" ({codec})"
            out.append((key, label))
        return out

    def _text_labels(self):
        """Labels of the text streams and the index of the one shown (-1 = none)."""
        streams = self._text_streams()
        keys = [k for k, _l in streams]
        cur = -1
        if self._pb3:
            drawn = self._vtt_draw[2] if self._vtt_draw is not None else None
            cur = next((i for i, k in enumerate(keys) if k in self._selected or k == drawn), -1)
        elif self.playbin and self.playbin.get_property("flags") & PLAY_FLAGS_TEXT and keys:
            cur = self.playbin.get_property("current-text")
        return [lab for _k, lab in streams], cur

    def caption_label(self, service):
        """'English (CC1)': the closed caption service with the name and language
        the HLS playlist (CLOSED-CAPTIONS) or the PMT (caption_service_descriptor)
        gives for it. A CEA-608 channel comes as minus its number."""
        if service < 0:
            return self._caption_label_608(-service)
        hls = next((m for m in self._media("CLOSED-CAPTIONS")
                    if captions.instream_service(m.get("instream_id")) == service), None)
        iid = (hls or {}).get("instream_id", "").upper()
        tag = iid if iid.startswith("CC") else f"CC{service}" if service == 1 else \
            _("service {n}").format(n=service)
        name = (hls or {}).get("name", "") or \
            language_name((hls or {}).get("language", "")) or \
            language_name(self._cc_pmt.get(service, "") or self._cc_pmt.get(-service, ""))
        return f"{name} ({tag})" if name else _("Closed captions ({tag})").format(tag=tag)

    def _caption_label_608(self, channel):
        """'English (CC1)' for CEA-608 channel *channel* (1-4): the HLS
        playlist names it by INSTREAM-ID, the PMT by field (CC1, CC3)."""
        tag = f"CC{channel}"
        hls = next((m for m in self._media("CLOSED-CAPTIONS")
                    if (m.get("instream_id") or "").strip().upper() == tag), None) or {}
        pmt = {1: -1, 3: -2}.get(channel)
        name = hls.get("name", "") or language_name(hls.get("language", "")) or \
            language_name(self._cc_pmt.get(pmt, "") if pmt else "")
        return f"{name} ({tag})" if name else _("Closed captions ({tag})").format(tag=tag)

    def _subtitle_entries(self):
        """[(kind, key, label)]: text/DVB subtitle streams, teletext subtitle
        pages, the closed caption services of the video and the subtitle
        renditions in the buffer of an internet channel.

        Stage D: an entry the track catalog knows is named by the catalog
        (language, roles such as hard of hearing, format, teletext page);
        the others keep the name the stream gives. Only the names come from
        the catalog: the entries, their order and what choosing one does
        stay as they are."""
        out = [("text", k, lab) for k, lab in self._text_streams()]
        if self._bcues is not None:
            out += [("cue", name, name) for name in self._bcues.pids]
        out += [("ttx", p.page, p.label) for p in self.teletext_pages()]
        out += [("arib", (pid, number), self._arib_label(code))
                for pid, number, code in self._arib_tracks]
        if self.cc is not None and self.cc.present:
            out += [("cc", svc, self.caption_label(svc)) for svc in self.cc.services]
            out += [("cc", -ch, self.caption_label(-ch)) for ch in self.cc.channels]
        by = self._catalog_by(trackcatalog.SUBTITLE)
        if not by:
            return out
        return [(kind, key, self._catalog_label(by, kind, key) or lab) for kind, key, lab in out]

    def _catalog_label(self, by, kind, key):
        """The catalog's name of subtitle entry (*kind*, *key*), or "" when the
        catalog does not know it."""
        origin = None
        if kind == "ttx":
            origin = f"ttx:{key}"
        elif kind == "cue":
            origin = f"rendition:{key}"
        elif kind == "text":
            origin = self._text_origin(key)
        track = by.get(origin) if origin else None
        if track is None:
            return ""
        return trackcatalog.label(track, language_name, _)

    def _text_origin(self, key):
        """Where text stream *key* (a stream id with playbin3, else an index)
        comes from, as the catalog writes it: "rendition:Deutsch" for an HLS
        rendition, "pid:0x1F6" for DVB subtitles, None when not known."""
        if self._pb3:
            name = self._stream_name(key, "text")
            if name:
                return f"rendition:{name}"
            pid = _pid_of(key)
        else:
            if getattr(self, "_sub_file_label", "") and \
                    key == self.playbin.get_property("n-text") - 1:
                return None             # the subtitle file beside a recording
            pad = self.playbin.emit("get-text-pad", key)
            pid = _pid_of(pad.get_stream_id()) if pad is not None else -1
        return f"pid:0x{pid:X}" if pid is not None and pid >= 0 else None

    def audio_tracks(self):
        """Readable labels ('German, Stereo', ...) and the index of the current track."""
        tracks, cur = self.audio_track_info()
        return audio_track_labels(tracks), cur

    def subtitle_tracks(self):
        """Labels of the subtitle streams, teletext subtitle pages and closed
        caption services, and the index of the one shown (-1 = off)."""
        entries = self._subtitle_entries()
        labels = [lab for _k, _key, lab in entries]
        cur = -1
        if self._bcues is not None and self._bcues.name:
            cur = next((i for i, e in enumerate(entries) if e[:2] == ("cue", self._bcues.name)),
                       -1)
        elif self._arib_shown() is not None:
            cur = next((i for i, e in enumerate(entries)
                        if e[:2] == ("arib", self._arib_shown())), -1)
        elif self.ttx_page:
            cur = next((i for i, e in enumerate(entries) if e[:2] == ("ttx", self.ttx_page)), -1)
        elif self.cc is not None and self.cc.service:
            cur = next((i for i, e in enumerate(entries) if e[:2] == ("cc", self.cc.service)), -1)
        else:
            _labels, text_cur = self._text_labels()
            cur = text_cur
        return labels, cur

    def has_subtitles(self):
        """Subtitles other than closed captions are offered: text and DVB
        subtitle streams, teletext subtitle pages, subtitle renditions."""
        return any(kind != "cc" for kind, _key, _lab in self._subtitle_entries())

    def has_closed_captions(self):
        """The video of the current stream carries closed captions LinDVB
        offers (CEA-708, or CEA-608 alone)."""
        return self.cc is not None and self.cc.present

    def select_audio(self, i):
        if not self.playbin:
            return
        # a track chosen ends the automatic choice (Preferences › Playback):
        # its late codec tags must not switch away from it, nor stop a
        # narration mixed in
        self._audio_pref_done = True
        tracks, _cur = self.audio_track_info()
        if 0 <= i < len(tracks) and self._admix_wanted(tracks[i]):
            main = admix.main_for(tracks, i)
            if main is not None and self._start_admix(tracks[i]):
                self._admix_choice = tracks[i].track_id
                i = main
        else:
            self._admix_choice = None
            self._stop_admix()
        if self._pb3:
            streams = self._streams(Gst.StreamType.AUDIO)
            if 0 <= i < len(streams):
                self._select_streams(Gst.StreamType.AUDIO, streams[i])
        else:
            self.playbin.set_property("current-audio", i)
            self._tracks_changed()

    def _text_off(self):
        if not self.playbin:
            return
        self.playbin.set_property("flags", self.playbin.get_property("flags") & ~PLAY_FLAGS_TEXT)

    def select_subtitle(self, i):
        """Show entry *i* of subtitle_tracks(); -1 (Off) switches all of them off:
        text and DVB subtitles, teletext subtitles and closed captions."""
        if not self.playbin:
            return
        entries = self._subtitle_entries()
        kind, key = entries[i][:2] if 0 <= i < len(entries) else (None, None)
        if self._pb3 and self.uri and not self.capture:
            # playbin3 (1.24) hangs or crashes when its subtitle stream changes
            # while it plays: open the stream again with the new choice
            # (_on_sync_collection makes it before anything starts)
            shown = self._text_shown_pb3()
            if (key if kind == "text" else None) != shown:
                self._want_rendition = ("SUBTITLES", self._stream_name(key, "text")) \
                    if kind == "text" else None
                self._sub_choice = (kind, key) if kind in ("cc", "ttx") else None
                if self.cc is not None:
                    self.cc.show(key if kind == "cc" else 0)
                self.ttx_page = key if kind == "ttx" else 0
                self._ttx_last = ""
                self.emit("subtitle-text", "")
                debuglog.write("Player", "subtitles changed: opening the stream again")
                self._start_uri(True)
                return
        # whatever showed so far goes off
        self.ttx_page = 0
        self._ttx_last = ""
        self.emit("subtitle-text", "")
        self._sub_choice = (kind, key) if kind else None
        if self.cc is not None and kind != "cc":
            self.cc.show(0)
        if kind != "text":
            self._text_off()
        if kind == "ttx":
            self.ttx_page = key
            if self._ttx_dec is not None:
                self._ttx_dec.page = key
        elif kind == "cc":
            self.cc.show(key)
        elif kind == "text":
            shown = self._text_shown()
            self.playbin.set_property("flags", self.playbin.get_property("flags") | PLAY_FLAGS_TEXT)
            if self._pb3:
                st = next((st for st in self._streams(Gst.StreamType.TEXT)
                           if st.get_stream_id() == key), None)
                if st is not None and key not in self._selected:
                    self._select_streams(Gst.StreamType.TEXT, st)
            else:
                self.playbin.set_property("current-text", key)
                self._fetch_subtitles_again(shown, key)
        self._ttx_shadow_follow(kind, key)
        self._cue_shadow_follow(kind)
        self._cc_draw_follow(kind, key)
        self._buffer_draw_follow(kind, key)
        self._arib_follow(kind, key)
        self._cc_shadow_follow(kind, key)
        self._dvbsub_shadow_follow()
        self.emit("tracks")

    def _text_shown_pb3(self):
        """playbin3: the text stream shown, by playbin3 or LinDVB's WebVTT
        drawer; None when none is."""
        if self._vtt_draw is not None:
            return self._vtt_draw[2]
        return next((st.get_stream_id() for st in self._streams(Gst.StreamType.TEXT)
                     if st.get_stream_id() in self._selected), None)

    def _text_shown(self):
        """Classic playbin: the text stream shown (current-text), None when
        text subtitles are off."""
        if not self.playbin.get_property("flags") & PLAY_FLAGS_TEXT:
            return None
        return self.playbin.get_property("current-text")

    def _fetch_subtitles_again(self, shown, key):
        """Classic playbin with DASH, text stream *key* picked where *shown*
        was (None: off): subtitle data that came while it was not shown is
        gone, and TTML that comes as one file for the whole stream never
        comes again. A seek to where the picture is makes dashdemux fetch it
        again.

        The seek waits until the subtitle overlay stands: switching
        subtitles on makes playsink build it (subtitleoverlay plugs a parser
        and a renderer, the pipeline prerolls again), and a flushing seek in
        the middle of that left the playback standing in preroll now and
        then (1 in 8 in the tests; never with the seek after it)."""
        if key == shown or not self._dash or self.capture or self.uri is None:
            return
        pb = self.playbin
        if self._subtitle_overlay_ready(pb):
            self._seek_for_subtitles(pb)
            return
        GLib.timeout_add(SUBTITLE_OVERLAY_POLL_MS, self._fetch_when_overlay_ready, pb,
                         time.monotonic() + SUBTITLE_OVERLAY_WAIT_S)

    def _fetch_when_overlay_ready(self, pb, deadline):
        """Main loop: seek once the overlay stands; nothing when the stream or
        the subtitles changed meanwhile."""
        if pb is not self.playbin or not pb.get_property("flags") & PLAY_FLAGS_TEXT:
            return False
        if self._subtitle_overlay_ready(pb):
            self._seek_for_subtitles(pb)
            return False
        if time.monotonic() < deadline:
            return True
        # no data came to build it with (TTML as one file was read to its end
        # while the subtitles were off): only the seek brings it
        self._seek_for_subtitles(pb)
        return False

    @staticmethod
    def _subtitle_overlay_ready(pb):
        """playsink's subtitle overlay has its renderer and the playback is
        settled (no state change on its way)."""
        if pb.get_state(0)[0] != Gst.StateChangeReturn.SUCCESS:
            return False
        overlay = pb.get_by_name("suboverlay")
        if overlay is None:
            return False
        return any(overlay.get_by_name(n) is not None for n in ("overlay", "renderer"))

    def _seek_for_subtitles(self, pb):
        q = Gst.Query.new_seeking(Gst.Format.TIME)
        ok, pos = pb.query_position(Gst.Format.TIME)
        if not (pb.query(q) and q.parse_seeking()[1] and ok and pos >= 0):
            debuglog.write("Player", "subtitles on: the stream cannot seek, "
                                     "they come with the next segments")
            return
        debuglog.write("Player", f"subtitles on: fetching the stream again at {pos / Gst.SECOND:.1f} s "
                                 "for its subtitle data")
        pb.seek(self.rate, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                Gst.SeekType.SET, pos, Gst.SeekType.NONE, 0)

    def _on_sync_collection(self, _bus, msg):
        """Streaming thread: playbin3 offers its streams. Take the first video,
        the default (or first) audio rendition and a subtitle stream only when
        the user picked one."""
        f = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
        # the adaptive demuxer (what it downloads; a subtitle track nobody
        # shows can hold picture and sound back, see lindvb.ipstream) and
        # decodebin3 (what it decodes)
        if not (msg.src is self.playbin or
                (f and f.get_name() in ("decodebin3", "hlsdemux2", "dashdemux2"))):
            return
        coll = msg.parse_stream_collection()
        streams = [coll.get_stream(i) for i in range(coll.get_size())]
        want = self._want_rendition
        want_audio = want[1] if want and want[0] == "AUDIO" else ""
        want_text = want[1] if want and want[0] == "SUBTITLES" else \
            self._stream_name(self._sub_choice[1], "text") \
            if self._sub_choice and self._sub_choice[0] == "text" else ""
        pick = []
        for kind, prefix, wanted in ((Gst.StreamType.VIDEO, "video", ""),
                                     (Gst.StreamType.AUDIO, "audio", want_audio),
                                     (Gst.StreamType.TEXT, "text", want_text)):
            of_kind = without_variant_sound([st for st in streams if st.get_stream_type() & kind])
            if not of_kind or (kind == Gst.StreamType.VIDEO and self.video_off):
                continue
            match = next((st for st in of_kind
                          if wanted and self._stream_name(st.get_stream_id(), prefix) == wanted), None)
            if kind == Gst.StreamType.TEXT and (match is None or not self._text_picked(match, wanted)):
                continue                # subtitles off, or LinDVB draws them
            if match is None and kind == Gst.StreamType.AUDIO and not wanted:
                match = self._preferred_audio_stream(of_kind)
            if match is None:
                # what the demuxer marks as its default (HLS DEFAULT=YES), else the first
                match = next((st for st in of_kind
                              if st.get_stream_flags() & Gst.StreamFlags.SELECT), of_kind[0])
            pick.append(match.get_stream_id())
        if pick:
            msg.src.send_event(Gst.Event.new_select_streams(pick))

    def _preferred_audio_stream(self, streams):
        """Of the audio streams playbin3 offers, the one to start with when it
        is not the demuxer's default: the preferred language, audio
        description only when it is wanted (see language_track). None keeps
        the default."""
        media = self._media("AUDIO")
        tracks, start = [], -1
        for i, st in enumerate(streams):
            t = self._track_from(st.get_tags(), None, Gst.TAG_AUDIO_CODEC)
            if not t.title:
                t.title = self._stream_name(st.get_stream_id(), "audio")
            m = next((m for m in media if m.get("name") == t.title), None)
            if m is not None and not t.language:
                t.language = m.get("language", "")
            t.description = _describes_video(m)
            tracks.append(t)
            if start < 0 and st.get_stream_flags() & Gst.StreamFlags.SELECT:
                start = i
        s = self.settings
        idx = language_track(
            tracks, max(start, 0),
            playback_language(s.get("audio_language", AUDIO_LANGUAGE_AUTO), i18n.current),
            bool(s.get("audio_description_prefer", False)))
        return streams[idx] if idx is not None else None

    def _text_picked(self, match, wanted):
        """Streaming thread: the subtitle stream *match* (rendition *wanted*)
        is picked. True when playbin3 is to play it; False when LinDVB loads
        and draws the rendition itself (lindvb.vttdraw), so that hlsdemux2
        never gets the subtitle track it holds picture and sound back for."""
        own = self._vtt_own(wanted)
        if self._sub_choice != ("text", match.get_stream_id()):
            self._sub_choice = ("text", match.get_stream_id())
            GLib.idle_add(self._hls_subtitles_on, self._token, wanted, match.get_stream_id(), own)
        return not own

    def _vtt_own(self, name):
        """LinDVB draws the HLS subtitle rendition *name*: it has a playlist
        of its own, the stream plays directly with playbin3, its video
        segments did not turn out to lack the MPEG-TS time, and the old path
        was not asked for (LINDVB_WEBVTT_HLSDEMUX=1, lindvb.vttdraw)."""
        if vttdraw.old_path():
            return False
        return bool(name) and self._pb3 and not self.capture and not self._vtt_old_path and \
            any(m.get("name") == name and m.get("uri") for m in self._media("SUBTITLES"))

    def _hls_subtitles_on(self, token, name, key=None, own=False):
        """Main loop: the subtitle rendition *name* is picked. LinDVB draws
        it (*own*), or hlsdemux2 plays it: then the watchdog looks after the
        picture and, in debug mode, the WebVTT loader runs in the shadow."""
        if token != self._token:
            return False
        if own:
            self._start_vtt_draw(name, key)
            return False
        self._start_vtt_shadow(name)
        return self._watch_subtitle_stall(token)

    def _watch_subtitle_stall(self, token, last=None, still=0.0, checks=0):
        """A subtitle rendition whose segments carry no usable time stamps
        (PBS's WebVTT) makes hlsdemux2 hold picture and sound back: when the
        picture stands still with subtitles on, open the stream again without."""
        if token != self._token or not self.playbin or not self._sub_choice or \
                self._sub_choice[0] != "text" or checks > 15:
            return False
        ok, pos = self.playbin.query_position(Gst.Format.TIME)
        if not ok or pos < 0:
            pos = -1
        if checks and not self.paused:
            moved = pos >= 0 and last is not None and last >= 0 and pos - last >= Gst.SECOND // 2
            still = 0.0 if moved else still + 2.0
        self._write_flow(still, pos)
        if still >= 6.0:
            debuglog.write("Player", "the picture stands still with the subtitles on: "
                                     "opening the stream again without them")
            self._sub_choice = None
            # a subtitle rendition picked from the start would be picked again
            # on the reopened stream, and stall it again
            if self._want_rendition and self._want_rendition[0] == "SUBTITLES":
                self._want_rendition = None
            self.emit("notice", _("The subtitles of this stream hold the picture back, "
                                  "so they were switched off."))
            self._start_uri(True)
            return False
        GLib.timeout_add(2000, self._watch_subtitle_stall, token, pos, still, checks + 1)
        return False

    def play_rendition(self, uri, kind, name):
        """Play the HLS stream *uri* directly with the audio or subtitle
        rendition (EXT-X-MEDIA TYPE, NAME) picked from the start."""
        self.play_uri(uri, live=True, rendition=(kind, name))

    def apply_subtitle_font(self):
        """Font of the text subtitles (files, streams) from the preferences."""
        if self.playbin:
            # None: GStreamer's own font and size
            self.playbin.set_property("subtitle-font-desc", subtitle_font_desc(self.settings))

    def disable_video(self, off):
        self.video_off = bool(off)
        if not self.playbin:
            return
        flags = self.playbin.get_property("flags")
        flags = flags & ~PLAY_FLAGS_VIDEO if off else flags | PLAY_FLAGS_VIDEO
        self.playbin.set_property("flags", flags)
        if self._pb3 and self._collection is not None:
            # playbin3 does not follow the flag while playing: select the streams
            video = self._streams(Gst.StreamType.VIDEO)
            self._select_streams(Gst.StreamType.VIDEO, None if off or not video else video[0])

    def screenshot(self, path):
        if not self.playbin:
            return False
        sample = self.playbin.emit("convert-sample", Gst.Caps.from_string("image/png"))
        if sample is None:
            return False
        buf = sample.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if not ok:
            return False
        with open(path, "wb") as f:
            f.write(m.data)
        buf.unmap(m)
        return True

    def video_size(self):
        if not self.playbin:
            return None
        sample = self.playbin.get_property("sample")
        caps = sample.get_caps() if sample else None
        if caps is None and not self._pb3:
            pad = self.playbin.emit("get-video-pad", 0)
            caps = pad.get_current_caps() if pad else None
        if caps:
            return display_size(caps.get_structure(0))
        return None

    # -- channel analysis ---------------------------------------------------

    def _level_message(self, src, st):
        if not self._measure_loudness or src is None:
            return
        name = src.get_name()
        try:
            if name == "lv-loudness":
                rms = list(st.get_value("rms"))
                self.loudness.feed([10 ** (r / 10) if r > -200 else 0.0 for r in rms])
            elif name == "lv-peak":
                peaks = list(st.get_value("peak"))
                if peaks:
                    self.loudness.feed_peak(max(peaks))
        except (TypeError, ValueError):
            pass

    def _fragment_message(self, st):
        def get(k, conv):
            return conv(st.get_value(k)) if st.has_field(k) else None
        try:
            frag = {"uri": get("uri", str) or "", "bytes": get("fragment-size", int) or 0,
                    "seconds": (get("fragment-download-time", int) or 0) / Gst.SECOND,
                    "time": time.monotonic()}
        except (TypeError, ValueError):
            return
        self.fragments = (self.fragments + [frag])[-30:]

    def audio_bitrate(self):
        """Bit rate of the audio track playing, from its tags (bit/s), or None.

        Internet radio sends it (e.g. icy-br, or the MP3/AAC headers); it is
        what the stream needs, unlike the download rate of the network buffer.
        """
        if not self.playbin:
            return None
        tags = None
        if self._pb3:
            for st in self._streams(Gst.StreamType.AUDIO):
                if st.get_stream_id() in self._selected or tags is None:
                    tags = st.get_tags()
        else:
            cur = max(0, self.playbin.get_property("current-audio"))
            if self.playbin.get_property("n-audio") > cur:
                tags = self.playbin.emit("get-audio-tags", cur)
        if not tags:
            return None
        for tag in (Gst.TAG_NOMINAL_BITRATE, Gst.TAG_BITRATE):
            ok, br = tags.get_uint(tag)
            if ok and 1000 <= br <= 2_000_000:
                return br
        return None

    def video_info(self):
        """What the picture on screen is: codec, size, rate, scan, colour, decoder."""
        if not self.playbin:
            return {}
        out = {}
        caps = None
        tags = None
        if self._pb3:
            for stv in self._streams(Gst.StreamType.VIDEO):
                if stv.get_stream_id() in self._selected or caps is None:
                    caps, tags = stv.get_caps(), stv.get_tags()
        else:
            if self.playbin.get_property("n-video") > 0:
                tags = self.playbin.emit("get-video-tags", 0)
                pad = self.playbin.emit("get-video-pad", 0)
                caps = pad.get_current_caps() if pad else None
        sample = self.playbin.get_property("sample")
        raw = sample.get_caps() if sample else None
        if tags:
            for key, tag in (("codec", Gst.TAG_VIDEO_CODEC), ("container", Gst.TAG_CONTAINER_FORMAT)):
                ok, v = tags.get_string(tag)
                if ok and v:
                    out[key] = v
            ok, br = tags.get_uint(Gst.TAG_BITRATE)
            if ok and br:
                out["bitrate"] = br
            ok, br = tags.get_uint(Gst.TAG_NOMINAL_BITRATE)
            if ok and br:
                out["nominal_bitrate"] = br
        for c in (caps, raw):
            if c is None or not c.get_size():
                continue
            s = c.get_structure(0)
            if not s.get_name().startswith("video/x-raw"):
                out.setdefault("codec_caps", s.get_name())
                for k in ("profile", "level", "tier"):
                    if s.has_field(k):
                        out.setdefault(k, s.get_string(k))
                continue
            ok, w = s.get_int("width")
            ok2, h = s.get_int("height")
            if ok and ok2:
                out["width"], out["height"] = w, h
            ok, n, d = s.get_fraction("framerate")
            if ok and d:
                out["fps"] = n / d
            ok, n, d = s.get_fraction("pixel-aspect-ratio")
            if ok and d:
                out["par"] = (n, d)
            full = self._edge_trim.height if self._edge_trim is not None else None
            if full and ok and d and ok2 and h:
                # what the channel sends, not what is left after hwaccel.EdgeTrim
                out["height"] = full
                if n == d:                      # already scaled to square pixels
                    out["width"] = round(w * full / h)
                else:
                    par = Fraction(n * full, d * h)
                    out["par"] = (par.numerator, par.denominator)
            for k in ("interlace-mode", "field-order", "colorimetry", "format", "chroma-site",
                      "mastering-display-info", "content-light-level", "multiview-mode"):
                if s.has_field(k):
                    v = s.get_value(k)
                    out[k] = v if isinstance(v, str) else str(v)
        # the frame at the sink has passed the deinterlacer and is progressive
        # by then: the scan the broadcaster sends (576i) is read in front of it
        pad = self._vfilter.get_static_pad("sink") if self._vfilter else None
        out.update(source_scan(pad.get_current_caps() if pad else None))
        if self.video_decoder:
            out["decoder"] = hwaccel.describe(self.video_decoder)
            out["hardware"] = self.video_decoder[1] not in (None, "", "software")
        out["output"] = output_label(self.video.kind)
        stats = None
        for el in _sink_candidates(self.video.sink):
            if el.find_property("stats"):
                stats = el.get_property("stats")
                break
        if stats is not None:
            for k in ("rendered", "dropped"):
                ok, v = stats.get_uint64(k)
                if ok:
                    out[k] = v
        return out

    def picture_bars(self):
        """(top, bottom, left, right) black borders of the picture as fractions,
        from a small grey copy of the frame on screen; None when there is none."""
        if not self.playbin or not self.has_video():
            return None
        w, h = 160, 90
        caps = Gst.Caps.from_string(
            f"video/x-raw,format=GRAY8,width={w},height={h},pixel-aspect-ratio=1/1")
        sample = self.playbin.emit("convert-sample", caps)
        if sample is None:
            return None
        buf = sample.get_buffer()
        ok, m = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
            stride = info.stride[0]
            data = bytes(m.data)
        finally:
            buf.unmap(m)
        return black_borders(data, info.width, info.height, stride)

    def buffer_info(self):
        """Buffering of an internet stream: dict percent, in/out rates (bytes/s), left (ms).

        An internet channel buffered for timeshift plays from its capture
        (lindvb.ipstream) through the appsrc: its buffer is what lies ready
        ahead of the playback there (capture_buffer). Adaptive streams
        (hlsdemux, hlsdemux2) answer no buffering query; the percentage of
        their last buffering message stands in for it."""
        if not self.playbin:
            return {}
        if self.capture:
            f = self.feeder
            if f is None or not self.plays_stream_capture():
                return {}
            try:
                _start, end = self.capture.store.bounds()
                level = f.appsrc.get_property("current-level-bytes")
                limit = f.appsrc.get_property("max-bytes")
            except (AttributeError, TypeError):
                return {}
            # nothing received yet: byte_rate() is only a guess (8 Mbit/s),
            # which the channel analysis would show as the stream's rate
            return capture_buffer(end, f.reader.offset, level, limit,
                                  self.capture.byte_rate() if end else None)
        q = Gst.Query.new_buffering(Gst.Format.TIME)
        if self.playbin.query(q):
            _busy, pct = q.parse_buffering_percent()
            _mode, avg_in, avg_out, left = q.parse_buffering_stats()
            return {"percent": pct, "in": avg_in, "out": avg_out, "left_ms": left}
        pct = getattr(self, "_last_buffering", None)
        if pct is None and self._played:
            pct = 100           # playing and never asked to wait: nothing missing
        return {"percent": pct} if pct is not None else {}

    def plays_stream_capture(self):
        """The capture played is an internet stream (or Tvheadend) read by LinDVB."""
        return getattr(self.capture, "_net", None) is not None

    # -- bus ----------------------------------------------------------------

    def _on_message(self, bus, msg):
        t = msg.type
        if t == Gst.MessageType.ELEMENT and widevine.failure(msg) is not None:
            # the Widevine decryptor failed inside the adaptive demuxer
            # (which keeps the error itself): say why, once per playback
            text = widevine.describe(widevine.failure(msg), self.uri or "")
            debuglog.write("Player", f"Widevine: {text}")
            if self._error_token != self._token:
                self._error_token = self._token
                self.emit("error", text)
            return
        if t == Gst.MessageType.ERROR:
            err, _dbg = msg.parse_error()
            debuglog.write("Player", f"error from {msg.src.get_name() if msg.src else '?'}: "
                                     f"{err.message} ({_dbg})")
            if self._from_visualizer(msg.src):
                # the visualiser (e.g. one without a usable OpenGL) must not
                # stop the radio: drop it and play on
                if self._vis_error_token != self._token:
                    self._vis_error_token = self._token
                    print(f"Visualisation failed: {err.message} ({_dbg})")
                    GLib.idle_add(self._drop_visualizer, err.message)
                return
            if self._video_output_failed(msg, err, _dbg):
                return
            gpu = hwaccel.failed_backend(msg.src)
            if gpu is not None and self._hw_error_token == self._token:
                return              # more errors of the pipeline being replaced
            if gpu is not None and gpu not in hwaccel.disabled():
                self._hw_error_token = self._token
                # a GPU decoder (driver bug, unsupported profile): switch that
                # interface off for this session and play again without it
                print(f"{hwaccel.NAMES.get(gpu, gpu)} video decoding failed: "
                      f"{err.message} ({_dbg}); trying the next decoder")
                hwaccel.disable(gpu, self._decoder_mode())
                GLib.idle_add(self._hw_fallback, self._token, gpu)
                return
            if self._pb3 and self.uri and not self.capture and not self._fallback_done and \
                    not self._played and not self._reconnecting:
                # e.g. hlsdemux2 refusing a stream: try the classic pipeline once
                self._fallback_done = True
                GLib.idle_add(self._fallback_to_playbin, self._token)
                return
            if self._empty_start(msg.src, _dbg):
                return
            if self._on_refused(err, _dbg):
                return
            if self._try_reconnect(describe_error(err, _dbg)):
                return
            # one error per playback: the first one names the cause, the ones
            # after it ("not enough data", "can't typefind") only follow from it
            if self.uri and not self.capture:
                if self._error_token == self._token:
                    return
                self._error_token = self._token
            self.emit("error", describe_error(err, _dbg))
        elif t == Gst.MessageType.EOS:
            debuglog.write("Player", "end of stream")
            if self._network_stream() and self._live_stream() and \
                    self._try_reconnect(_("the server ended the stream")):
                return
            self.emit("eos")
        elif t == Gst.MessageType.STATE_CHANGED and msg.src == self.playbin:
            _old, new, _p = msg.parse_state_changed()
            if new in (Gst.State.PAUSED, Gst.State.PLAYING) and \
                    getattr(self, "_sub_file_hide", False):
                self._sub_file_hide = False
                self._text_off()
            if new == Gst.State.PLAYING:
                debuglog.write("Player", "playing")
                self._played = True
                if self._retry is not None:
                    self._retry.running()
                if self._reconnecting:
                    self._reconnecting = False
                    self.emit("reconnected")
                if self._pending_seek is not None:
                    target, self._pending_seek = self._pending_seek, None
                    self.seek_to(target)
                self.emit("state", "playing")
                self.emit("tracks")
        elif t == Gst.MessageType.STREAMS_SELECTED:
            if self._pb3:
                self._collection = msg.parse_streams_selected()
                self._selected = {msg.streams_selected_get_stream(i).get_stream_id()
                                  for i in range(msg.streams_selected_get_size())}
                self._pb3_tracks_changed()
            self.emit("tracks")
        elif t == Gst.MessageType.STREAM_COLLECTION:
            if self._pb3:
                f = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
                if msg.src is self.playbin or (f and f.get_name() in ("decodebin3", "uridecodebin3")):
                    self._collection = msg.parse_stream_collection()
                self._pb3_tracks_changed()
            self.emit("tracks")
        elif t == Gst.MessageType.ELEMENT:
            st = msg.get_structure()
            if st is not None and st.get_name() == "spectrum":
                if self._analyze:
                    self.analysis.feed_spectrum(parse_spectrum(st.to_string()))
                return
            if st is not None and st.get_name() == "level":
                self._level_message(msg.src, st)
                return
            if st is not None and st.get_name() == "adaptive-streaming-statistics":
                self._fragment_message(st)
                return
            self._on_section(msg)
        elif t == Gst.MessageType.TAG:
            self._on_tags(msg)
            if self._pb3:
                self._pb3_tracks_changed()      # a codec may now be known
        elif t == Gst.MessageType.BUFFERING:
            pct = msg.parse_buffering()
            if pct < 100 and self._played and not self.capture and self.uri and \
                    getattr(self, "_last_buffering", 100) >= 100:
                self.rebuffers += 1
            self._last_buffering = pct
            if not self.capture and self.uri:
                self.emit("buffering", pct)
            if not self.capture and self.uri and not self.paused:
                self.playbin.set_state(Gst.State.PAUSED if pct < 100 else Gst.State.PLAYING)
