# SPDX-License-Identifier: GPL-2.0-or-later
"""Remux a recording into MPG, MP4, MKV, TS or a native audio file with GStreamer.

The source is either a URL (internet TV) or MPEG-TS bytes pushed by the caller
(DVB recordings read from the capture's segment store). Nothing is re-encoded:
parsebin splits the stream, each elementary stream goes to the container's muxer
if the muxer can hold it, and the rest is dropped.

Internet TV: HLS and DASH streams often carry video and audio as separate
streams (an audio rendition per language, fragmented MP4 or TS segments), so
the URL source can expose several pads. Each one gets its own parsebin. The
muxers only accept new streams before the first data, so the parsed streams are
held until every source pad has announced its streams.
"""

import os
import re
import threading

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from .recformat import audio_extension, choose_streams  # noqa: E402

MUXERS = {"TS": "mpegtsmux", "MPG": "mpegpsmux", "MP4": "mp4mux", "MKV": "matroskamux"}
GAP_STEP = Gst.SECOND
# The text tracks of the buffer's cues (stage H, MKV) are kept moving this
# far behind the picture: a cue goes into the buffer up to a segment after
# its picture (lindvb.cuebuffer), and the muxer takes no text from before
# the time it was told the track is empty up to.
CUE_LAG = 3 * Gst.SECOND
CUE_PENDING = 64                 # cues kept while their stretch has no clock yet
CUE_CAPS = "text/x-raw,format=(string)utf8"
# Internet TV: how long the parsed streams wait for the other source pads.
SETTLE_MS = 500
SETTLE_LIMIT_S = 10
# A second parser after parsebin converts the stream format when the muxer
# needs it (H.264/HEVC byte-stream -> avc/hvc1 for MKV and MP4, ADTS/LATM -> raw AAC).
REPARSE = {"video/x-h264": "h264parse", "video/x-h265": "h265parse", "audio/mpeg": "aacparse"}
# The common start of picture and sound (StartGate): how long the picture
# waits for the first sound, and the sound for a picture, before the
# recording starts without the other.
START_WAIT = 4 * Gst.SECOND
# sound this far before the picture's start is still kept (half a frame)
START_SLACK = 10 * Gst.MSECOND
GATED = {"MP4", "MKV", "MPG"}
# pictures dropped before the gate gives up and lets everything through
GIVE_UP_PICTURES = 400
# sound kept back while the start is not known yet
HOLD_SOUND = 8 * Gst.SECOND


def available(fmt):
    """True when the GStreamer elements for this format are installed."""
    names = ["parsebin"] + ([MUXERS[fmt]] if fmt in MUXERS else [])
    return all(Gst.ElementFactory.find(n) is not None for n in names)


class Remuxer:
    """One recording pipeline. ``path`` is the output file without extension
    for "Audio" (the extension follows the stream), with extension otherwise."""

    def __init__(self, fmt, path, url=None, program=0, all_audio=True,
                 subtitle_page=0, on_done=None, audio_mode=None, language="",
                 kept_pids=None, latm_pids=None):
        self.fmt = fmt
        # DVB source: kept_pids() gives the PIDs the recording's filter lets
        # through (None: all). The PMT still names the tracks it left out, so
        # their (empty) streams are announced too and must not take the place
        # of a kept track: a single-track MP4 would get no sound otherwise.
        self.kept_pids = kept_pids
        self.latm_pids = latm_pids     # DVB source: PIDs of AAC in LATM (PMT)
        self.path = str(path)
        self.all_audio = all_audio
        self.subtitle_page = subtitle_page
        self.program = program
        self.on_done = on_done
        self.have_video = False
        self.audio_count = 0
        self.dropped = []
        self.finished = False
        self._sub_queue = None
        self._sub_ready = False
        self._sub_last = -1
        # the buffer's cues as text tracks (stage H, MKV; see cue_tracks)
        self.cue_clock = None
        self._cue_tracks = {}          # PID -> CueTrack
        self._cue_pending = []         # (pid, start s, end s, text, epoch)
        self._cue_lock = threading.Lock()
        self._cue_watched = False
        self._tsdemux = None
        self.cues_written = self.cues_late = self.cues_dropped = 0
        # Internet TV (see the module docstring)
        self.audio_mode = audio_mode or ("all" if all_audio else "first")
        self.language = language
        self.selected = None           # stream ids picked from the stream collection
        self._lock = threading.RLock()
        self._sources = []             # [source pad, has announced a stream]
        self._held = []                # (parsed pad, probe id) waiting for the others
        self._released = False
        self._stopping = False
        self.gate = StartGate() if fmt in GATED else None

        self.pipeline = Gst.Pipeline.new("recording")
        self.pipeline.connect("deep-element-added", self._element_added)
        if url:
            self.appsrc = None
            self.parse = None
            src = Gst.ElementFactory.make("urisourcebin")
            from . import dashlive
            # a live DASH manifest LinDVB already plays rewritten
            src.set_property("uri", dashlive.known(url) or url)
            # a Tvheadend stream needs the server's login
            from .tvheadend import set_login
            from . import network
            src.connect("source-setup", lambda _b, el: (network.setup_source(el), set_login(el, url)))
            self.pipeline.add(src)
            src.connect("pad-added", self._source_pad)
        else:
            self.parse = Gst.ElementFactory.make("parsebin")
            self.pipeline.add(self.parse)
            self.parse.connect("pad-added", self._parsed_pad)
            self.appsrc = Gst.ElementFactory.make("appsrc")
            self.appsrc.set_property("caps", Gst.Caps.from_string(
                "video/mpegts,systemstream=(boolean)true,packetsize=(int)188"))
            self.appsrc.set_property("block", True)
            self.appsrc.set_property("max-bytes", 8 << 20)
            self.pipeline.add(self.appsrc)
            self.appsrc.link(self.parse)
        self.mux = None
        if fmt in MUXERS:
            self.mux = Gst.ElementFactory.make(MUXERS[fmt])
            if fmt == "MP4":
                # Fragmented MP4 stays playable even if the recording is cut off.
                self.mux.set_property("fragment-duration", 2000)
                # The muxer must not go back to the start of the file: see
                # _not_seekable.
                self.mux.get_static_pad("src").add_probe(
                    Gst.PadProbeType.QUERY_DOWNSTREAM, self._not_seekable)
            sink = self.sink = Gst.ElementFactory.make("filesink")
            sink.set_property("location", self.path)
            sink.set_property("sync", False)
            self.pipeline.add(self.mux)
            self.pipeline.add(sink)
            self.mux.link(sink)
        self.fallback = ""
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)
        if url:
            bus.enable_sync_message_emission()
            bus.connect("sync-message", self._sync_message)

    @staticmethod
    def _not_seekable(_pad, info):
        """Fragmented MP4: the file is told it cannot seek. On a file it can,
        mp4mux writes the header (moov) again at the end, over the one at
        the start. When the picture's format changed on the way (an internet
        stream's player takes a better variant in its first seconds, as a
        timer's own stream does), that header has grown and covers the start
        of the first fragment: no player finds a stream in the file then
        (3sat HD over DASH). Without going back, the first header stays and
        every fragment after it is whole. (A dropped query is a failed one,
        which the muxer takes for "cannot seek".)"""
        query = info.get_query()
        if query is not None and query.type == Gst.QueryType.SEEKING:
            return Gst.PadProbeReturn.DROP
        return Gst.PadProbeReturn.OK

    # -- control --------------------------------------------------------------
    def start(self):
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("could not start the recording pipeline")

    def push(self, data):
        """Feed MPEG-TS bytes (DVB source). Blocks while the pipeline is busy."""
        if data and self.appsrc is not None and not self.finished:
            self.appsrc.emit("push-buffer", Gst.Buffer.new_wrapped(data))

    def stop(self):
        """Finish the file (muxers write their index on EOS)."""
        if self.finished:
            return
        if self.appsrc is not None:
            self.appsrc.emit("end-of-stream")
            if self._cue_tracks and not self.have_video:
                self._cues_end()       # no picture to end them with
        else:
            self._end_url()
        GLib.timeout_add_seconds(15, self._finish)

    def _end_url(self):
        """End an internet stream: the source keeps downloading, so the end of
        the stream is sent behind it (the source pads drop everything from now
        on) and the muxer finishes the file."""
        with self._lock:
            self._stopping = True
            self._release()
            sources = [pad for pad, _seen in self._sources]
        if not sources:
            self.pipeline.send_event(Gst.Event.new_eos())
        for pad in sources:
            peer = pad.get_peer()
            if peer is not None:
                peer.send_event(Gst.Event.new_eos())

    def _finish(self, *_):
        if not self.finished:
            self.finished = True
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline.get_bus().remove_signal_watch()
            if self.on_done:
                self.on_done(self)
        return False

    def _on_message(self, _bus, msg):
        if msg.type == Gst.MessageType.EOS:
            self._finish()
        elif msg.type == Gst.MessageType.ERROR:
            err, _dbg = msg.parse_error()
            print(f"LinDVB: recording error: {err.message}")
            if not self._stopping:     # while stopping, the muxer is still finishing
                self._finish()

    # -- internet TV sources --------------------------------------------------
    def _sync_message(self, _bus, msg):
        """HLS / DASH: pick the video and audio streams before the demuxer
        exposes its default choice (runs in the demuxer's thread)."""
        if msg.type != Gst.MessageType.STREAM_COLLECTION or self.selected is not None:
            return
        factory = msg.src.get_factory() if isinstance(msg.src, Gst.Element) else None
        if factory is None or "Adaptive" not in (factory.get_metadata("klass") or ""):
            return                     # only HLS / DASH demuxers choose streams this way
        coll = msg.parse_stream_collection()
        streams = []
        for i in range(coll.get_size()):
            st = coll.get_stream(i)
            kind = st.get_stream_type()
            kind = ("video" if kind & Gst.StreamType.VIDEO else
                    "audio" if kind & Gst.StreamType.AUDIO else "other")
            tags = st.get_tags()
            lang = ""
            if tags is not None:
                ok, val = tags.get_string(Gst.TAG_LANGUAGE_CODE)
                lang = val if ok else ""
            default = bool(st.get_stream_flags() & Gst.StreamFlags.SELECT)
            streams.append((st.get_stream_id(), kind, lang, default))
        if not any(k == "video" for _i, k, _l, _d in streams) and \
                not any(k == "audio" for _i, k, _l, _d in streams):
            return
        # One audio stream: a live HLS demuxer stalls with two audio
        # renditions of the same group.
        ids = choose_streams(streams, self.audio_mode, self.language, single=True)
        if not ids:
            return
        if msg.src.send_event(Gst.Event.new_select_streams(ids)):
            with self._lock:
                self.selected = ids
                # The streams are chosen here, so every audio stream that comes is kept.
                self.all_audio = True

    def _source_pad(self, _src, pad):
        """A source pad of the URL: its own queue and parsebin. The queue lets
        the demuxer go on while the parsed streams are held (see _url_parsed)."""
        with self._lock:
            entry = [pad, False]
            self._sources.append(entry)
            q = Gst.ElementFactory.make("queue")
            q.set_property("max-size-buffers", 0)
            q.set_property("max-size-time", 0)
            q.set_property("max-size-bytes", 64 << 20)
            parse = Gst.ElementFactory.make("parsebin")
            parse.connect("pad-added", lambda _e, p: self._url_parsed(entry, p))
            for e in (q, parse):
                self.pipeline.add(e)
            q.link(parse)
            for e in (q, parse):
                e.sync_state_with_parent()
            pad.add_probe(Gst.PadProbeType.DATA_DOWNSTREAM, self._source_probe)
            pad.link(q.get_static_pad("sink"))
            if len(self._sources) == 1:
                GLib.timeout_add_seconds(SETTLE_LIMIT_S, self._release_later)

    def _source_probe(self, _pad, _info):
        return Gst.PadProbeReturn.DROP if self._stopping else Gst.PadProbeReturn.OK

    def _url_parsed(self, entry, pad):
        """A parsed stream of a URL source. Until every source has announced its
        streams it is held, unlinked: a live muxer starts as soon as one of
        its pads is linked and takes no new pads after that."""
        with self._lock:
            entry[1] = True
            if self._released:
                self._add_stream(pad)
                return
            pid = pad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM,
                                lambda *_a: Gst.PadProbeReturn.OK)
            self._held.append((pad, pid))
            seen = sum(1 for _p, s in self._sources if s)
            if seen == len(self._sources) and seen >= len(self.selected or ()):
                # A source can expose several streams one after the other.
                GLib.timeout_add(SETTLE_MS, self._release_later)

    def _release_later(self):
        with self._lock:
            self._release()
        return False

    def _release(self):
        """Hand the held streams to the muxer, video first, then let them flow."""
        if self._released:
            return
        self._released = True
        held, self._held = self._held, []

        def is_video(item):
            caps = item[0].get_current_caps() or item[0].query_caps(None)
            name = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
            return name.startswith("video/")
        held.sort(key=lambda item: not is_video(item))
        for pad, _pid in held:
            self._add_stream(pad)
        for pad, pid in held:
            pad.remove_probe(pid)

    # -- pipeline building ----------------------------------------------------
    def _element_added(self, _bin, _sub, element):
        factory = element.get_factory()
        if factory and factory.get_name() == "tsdemux":
            if self.program:
                element.set_property("program-number", self.program)
            with self._cue_lock:
                # parsebin can make it from the source's caps, before any data
                self._tsdemux = element
            self._watch_cues()

    def _branch(self, pad, *elements):
        """Link pad -> elements... and return the last element's src pad."""
        prev = None
        for e in elements:
            self.pipeline.add(e)
            e.sync_state_with_parent()
            if prev is None:
                pad.link(e.get_static_pad("sink"))
            else:
                prev.link(e)
            prev = e
        return prev.get_static_pad("src")

    def _fakesink(self, pad):
        sink = Gst.ElementFactory.make("fakesink")
        sink.set_property("sync", False)
        sink.set_property("async", False)
        self._branch(pad, sink)

    def _drop(self, pad, what):
        """Streams the recording does not keep still need a sink."""
        self.dropped.append(what)
        self._fakesink(pad)

    def _to_mux(self, pad, what, *elements):
        """pad -> elements -> queue -> muxer. Returns the queue, or None if the
        muxer cannot hold the stream (it is dropped then)."""
        caps = pad.get_current_caps() or pad.query_caps(None)
        name = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
        if not elements and self._latm(pad, caps):
            # AAC in LATM/LOAS (DVB stream type 0x11, used on DVB-T2): no
            # GStreamer parser turns it into the raw AAC that MKV and MP4
            # hold, and linking it anyway stops the whole file. It is left
            # out here (TS recordings keep it as it is).
            self._drop(pad, "audio/mpeg (AAC LATM)")
            return None
        if not elements and name in REPARSE:
            if name == "audio/mpeg" and not self._is_aac(caps):
                pass
            elif self._mpeg2_aac(caps) and not self._fits(caps):
                # MPEG-2 AAC (common in ADTS streams) is the same bitstream as
                # MPEG-4 AAC; MP4 only takes the latter.
                parser = Gst.ElementFactory.make("aacparse")
                raw = Gst.ElementFactory.make("capsfilter")
                setter = Gst.ElementFactory.make("capssetter")
                if None not in (parser, raw, setter):
                    raw.set_property("caps", Gst.Caps.from_string(
                        "audio/mpeg,stream-format=(string)raw"))
                    setter.set_property("caps", Gst.Caps.from_string(
                        "audio/mpeg,mpegversion=(int)4"))
                    elements = (parser, raw, setter)
            elif not self._fits(caps):
                pass
            else:
                parser = Gst.ElementFactory.make(REPARSE[name])
                if parser is not None:
                    elements = (parser,)
        q = Gst.ElementFactory.make("queue")
        q.set_property("max-size-time", 5 * Gst.SECOND)
        q.set_property("max-size-buffers", 0)
        q.set_property("max-size-bytes", 0)
        out = self._branch(pad, *elements, q)
        mpad = self.mux.get_compatible_pad(out, out.query_caps(None))
        if mpad is not None and out.link(mpad) == Gst.PadLinkReturn.OK:
            return q
        if mpad is not None:
            self.mux.release_request_pad(mpad)
        self.dropped.append(what)
        sink = Gst.ElementFactory.make("fakesink")
        sink.set_property("sync", False)
        sink.set_property("async", False)
        self.pipeline.add(sink)
        sink.sync_state_with_parent()
        out.link(sink.get_static_pad("sink"))
        return None

    def _latm(self, pad, caps):
        """AAC in LATM/LOAS, which only a TS can hold without re-encoding.
        At pad-added the caps are not fixed yet, so the PMT's stream type
        (by the stream's PID) tells it for a DVB source."""
        if self.mux is None or self.fmt == "TS":
            return False
        if caps and caps.get_size():
            st = caps.get_structure(0)
            if st.get_name() == "audio/mpeg" and st.get_string("stream-format") == "loas":
                return True
        pid = self._pid(pad)
        return pid is not None and self.latm_pids is not None and pid in self.latm_pids()

    @staticmethod
    def _pid(pad):
        """The PID of a stream of the DVB source (the end of its stream id)."""
        m = re.search(r"/([0-9a-fA-F]{8})$", pad.get_stream_id() or "")
        return int(m.group(1), 16) if m else None

    @staticmethod
    def _mpeg2_aac(caps):
        st = caps.get_structure(0)
        ok, ver = st.get_int("mpegversion")
        return st.get_name() == "audio/mpeg" and ok and ver == 2

    @staticmethod
    def _is_aac(caps):
        ok, ver = caps.get_structure(0).get_int("mpegversion")
        if ok:
            return ver in (2, 4)
        return not caps.get_structure(0).has_field("layer")

    def _fits(self, caps):
        """Can the muxer hold this kind of stream (codec, ignoring stream format)?"""
        st = caps.get_structure(0)
        ok, ver = st.get_int("mpegversion")
        if ok and ver:
            caps = Gst.Caps.from_string(f"{st.get_name()},mpegversion=(int){ver}")
        else:
            # not fixed yet (MPEG-2 video from tsdemux, at pad-added: "{ 1, 2 }")
            m = re.search(r"mpegversion=\(int\)(\{[^}]*\}|\[[^\]]*\])", st.to_string())
            caps = Gst.Caps.from_string(st.get_name() + (f",mpegversion=(int){m.group(1)}"
                                                         if m else ""))
        for tmpl in self.mux.get_pad_template_list():
            if tmpl.direction == Gst.PadDirection.SINK and tmpl.get_caps().can_intersect(caps):
                return True
        return False

    def _switch_to_mkv(self, what):
        """MP4 cannot hold MPEG-2 video and MPG cannot hold HEVC: rather than
        losing the picture, the recording becomes MKV. This happens while the
        streams are announced, before any data reaches the muxer."""
        new = Gst.ElementFactory.make("matroskamux")
        if new is None:
            return
        old = self.mux
        self.pipeline.add(new)
        for mpad in list(old.sinkpads):
            peer = mpad.get_peer()
            if peer is not None:
                peer.unlink(mpad)
            old.release_request_pad(mpad)
            npad = new.get_compatible_pad(peer, peer.query_caps(None)) if peer else None
            if npad is not None:
                peer.link(npad)
        old.unlink(self.sink)
        for e in (old, self.sink):
            e.set_locked_state(True)
            e.set_state(Gst.State.NULL)
            self.pipeline.remove(e)
        try:
            os.unlink(self.path)
        except OSError:
            pass
        self.path = self.path.rsplit(".", 1)[0] + ".mkv"
        self.sink = Gst.ElementFactory.make("filesink")
        self.sink.set_property("location", self.path)
        self.sink.set_property("sync", False)
        self.sink.set_property("async", False)
        self.pipeline.add(self.sink)
        new.link(self.sink)
        self.mux = new
        self.fallback = f"{self.fmt} cannot hold {what}, recorded as MKV"
        self.fmt = "MKV"
        new.sync_state_with_parent()
        self.sink.sync_state_with_parent()
        print(f"LinDVB: {self.fallback}")

    def _parsed_pad(self, _e, pad):
        with self._lock:
            self._add_stream(pad)

    def _left_out(self, pad):
        """True for a stream of a PID the recording's filter does not keep."""
        kept = self.kept_pids() if self.kept_pids is not None else None
        pid = self._pid(pad) if kept is not None else None
        return pid is not None and pid not in kept

    def _add_stream(self, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        s = caps.get_structure(0) if caps and caps.get_size() else None
        name = s.get_name() if s else ""
        if self._left_out(pad):
            return self._fakesink(pad)
        if name.startswith("video/") and name != "video/mpegts" and self.mux is not None:
            if self.have_video:
                return self._drop(pad, name)
            if not self._fits(caps) and self.fmt != "MKV":
                self._switch_to_mkv(name)
            q = self._to_mux(pad, name)
            self.have_video = q is not None
            if q is not None and self.gate is not None:
                self.gate.add(pad, video=True)
            if q is not None and self.subtitle_page:
                q.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._video_probe)
            if q is not None and self._cue_tracks:
                q.get_static_pad("sink").add_probe(
                    Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM,
                    self._cue_video_probe)
        elif name.startswith("audio/"):
            if self.audio_count and (not self.all_audio or self.mux is None):
                return self._drop(pad, name)
            if self.mux is None:
                self._audio_file(pad, s, name)
            elif self._to_mux(pad, name) is not None:
                self.audio_count += 1
                if self.gate is not None:
                    self.gate.add(pad, video=False)
        elif name == "application/x-teletext" and self.fmt == "MKV" and self.subtitle_page \
                and self._sub_queue is None and Gst.ElementFactory.find("teletextdec"):
            self._teletext_subtitles(pad)
        else:
            self._drop(pad, name or "unknown")

    def _audio_file(self, pad, _s, _name):
        """Native audio file. The extension follows the codec, which is only
        known once the stream's caps arrive, so the file sink is made then."""
        self.audio_count += 1

        def on_event(p, info):
            ev = info.get_event()
            if ev.type != Gst.EventType.CAPS:
                return Gst.PadProbeReturn.OK
            st = ev.parse_caps().get_structure(0)
            ok, ver = st.get_int("mpegversion")
            ok2, layer = st.get_int("layer")
            self.path = self.path + audio_extension(st.get_name(), ver if ok else 0,
                                                    layer if ok2 else 0)
            sink = Gst.ElementFactory.make("filesink")
            sink.set_property("location", self.path)
            sink.set_property("sync", False)
            sink.set_property("async", False)
            self._branch(p, Gst.ElementFactory.make("queue"), sink)
            return Gst.PadProbeReturn.REMOVE

        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)

    def _teletext_subtitles(self, pad):
        """Teletext subtitle page -> text track (MKV)."""
        dec = Gst.ElementFactory.make("teletextdec")
        dec.set_property("page", self.subtitle_page)
        dec.set_property("subtitles-mode", True)
        want = Gst.ElementFactory.make("capsfilter")
        want.set_property("caps", Gst.Caps.from_string("text/x-raw,format=utf-8"))
        setter = Gst.ElementFactory.make("capssetter")
        setter.set_property("caps", Gst.Caps.from_string("text/x-raw,format=utf8"))
        q = self._to_mux(pad, "teletext subtitles", dec, want, setter)
        if q is None:
            return
        self._sub_queue = q
        q.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM, self._sub_probe)

    # Subtitles are sparse. Without data the muxer would wait for the subtitle
    # track and stall the recording, so GAP events keep it moving.
    def _sub_probe(self, _pad, info):
        if info.type & Gst.PadProbeType.BUFFER:
            buf = info.get_buffer()
            if buf.pts != Gst.CLOCK_TIME_NONE:
                self._sub_last = max(self._sub_last, buf.pts)
        else:
            ev = info.get_event()
            if ev.type == Gst.EventType.SEGMENT:
                self._sub_ready = True
        return Gst.PadProbeReturn.OK

    def _video_probe(self, _pad, info):
        buf = info.get_buffer()
        pts = buf.pts if buf else Gst.CLOCK_TIME_NONE
        q = self._sub_queue
        if q is not None and self._sub_ready and pts != Gst.CLOCK_TIME_NONE \
                and pts > self._sub_last + GAP_STEP:
            start = max(self._sub_last, 0) if self._sub_last >= 0 else pts - GAP_STEP
            self._sub_last = pts
            q.get_static_pad("sink").send_event(Gst.Event.new_gap(max(start, 0), pts - max(start, 0)))
        return Gst.PadProbeReturn.OK


    # -- the buffer's cues (stage H) --------------------------------------------
    def cue_tracks(self, renditions):
        """MKV of a buffer with subtitle cues (lindvb.cuebuffer): a text
        track for each (PID, name, language) in *renditions*. Called before
        the first data, as the muxer takes no new track after it. Returns
        how many tracks were made."""
        if self.fmt != "MKV" or self.mux is None or not renditions:
            return 0
        from .tsclock import TsClock
        with self._lock:
            for pid, name, language in renditions:
                track = self._cue_track(pid, name, language)
                if track is not None:
                    self._cue_tracks[pid] = track
            if self._cue_tracks:
                # frames by running time: the time the muxer writes
                self.cue_clock = TsClock(running=True)
        self._watch_cues()
        return len(self._cue_tracks)

    def _watch_cues(self):
        """The clock of the cues watches the tsdemux, once both are there."""
        with self._cue_lock:
            if self.cue_clock is None or self._tsdemux is None or self._cue_watched:
                return
            self._cue_watched = True
            demux = self._tsdemux
        self.cue_clock.watch(demux)

    def _cue_track(self, pid, name, language):
        tmpl = self.mux.get_pad_template("subtitle_%u")
        if tmpl is None or not tmpl.get_caps().can_intersect(Gst.Caps.from_string(CUE_CAPS)):
            return None
        request = getattr(self.mux, "request_pad_simple", None) or self.mux.get_request_pad
        mpad = request("subtitle_%u")
        q = Gst.ElementFactory.make("queue")
        if mpad is None or q is None:
            return None
        for prop in ("max-size-time", "max-size-buffers", "max-size-bytes"):
            q.set_property(prop, 0)            # text: small, and it must never block the picture
        self.pipeline.add(q)
        q.sync_state_with_parent()
        if q.get_static_pad("src").link(mpad) != Gst.PadLinkReturn.OK:
            self.mux.release_request_pad(mpad)
            return None
        sink = q.get_static_pad("sink")
        sink.send_event(Gst.Event.new_stream_start(f"lindvb-cues-{pid:04x}"))
        sink.send_event(Gst.Event.new_caps(Gst.Caps.from_string(CUE_CAPS)))
        seg = Gst.Segment()
        seg.init(Gst.Format.TIME)
        sink.send_event(Gst.Event.new_segment(seg))
        tags = Gst.TagList.new_empty()
        tags.add_value(Gst.TagMergeMode.REPLACE, Gst.TAG_TITLE, name)
        if language:
            tags.add_value(Gst.TagMergeMode.REPLACE, Gst.TAG_LANGUAGE_CODE, language)
        sink.send_event(Gst.Event.new_tag(tags))
        return CueTrack(sink)

    def cue(self, pid, start, end, text, epoch):
        """A cue found in the bytes pushed (lindvb.cuebuffer.CueFinder):
        it goes into its track once the picture of its stretch came."""
        if not self._cue_tracks or self.finished:
            return
        with self._cue_lock:
            self._cue_pending.append((pid, start, end, text, epoch))
            if len(self._cue_pending) > CUE_PENDING:
                del self._cue_pending[0]
                self.cues_dropped += 1

    def _cue_video_probe(self, pad, info):
        """The picture on its way to the muxer: the cues whose stretch now
        has a clock go into their tracks, and each track is said empty up
        to CUE_LAG before the picture, so the muxer goes on."""
        try:
            if info.type & Gst.PadProbeType.BUFFER:
                buf = info.get_buffer()
                ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
                if buf is not None and buf.pts != Gst.CLOCK_TIME_NONE and ev is not None:
                    rt = ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
                    if rt != Gst.CLOCK_TIME_NONE:
                        self._cues_out(rt)
            elif info.get_event().type == Gst.EventType.EOS:
                self._cues_out(None)
                self._cues_end()
        except Exception as e:  # noqa: BLE001 - the subtitles must never cost the recording
            print(f"LinDVB: recording subtitles: {e}")
        return Gst.PadProbeReturn.OK

    def _cues_out(self, rt):
        """(video streaming thread) *rt*: the running time (ns) of the
        picture, None at its end."""
        clock = self.cue_clock
        with self._cue_lock:
            pending, self._cue_pending = self._cue_pending, []
        keep = []
        near = rt / Gst.SECOND if rt is not None else None
        for cue in pending:
            pid, start, end, text, epoch = cue
            t = clock.stream_time(start, near, epoch) if clock is not None else None
            track = self._cue_tracks.get(pid)
            if track is None:
                self.cues_dropped += 1
            elif t is None:
                keep.append(cue)
            else:
                self._cue_into(track, round(t * Gst.SECOND), round((end - start) * Gst.SECOND),
                               text)
        if keep and rt is not None:
            with self._cue_lock:
                self._cue_pending[:0] = keep
                self.cues_dropped += max(0, len(self._cue_pending) - CUE_PENDING)
                del self._cue_pending[:-CUE_PENDING]
        elif keep:
            self.cues_dropped += len(keep)
        if rt is not None:
            for track in self._cue_tracks.values():
                track.gap_to(rt - CUE_LAG)

    def _cue_into(self, track, t0, dur, text):
        floor = track.floor
        if t0 < floor:
            dur -= floor - t0
            t0 = floor
            if dur <= 0:
                self.cues_dropped += 1
                return
            self.cues_late += 1
        if track.push(t0, dur, text):
            self.cues_written += 1
        else:
            self.cues_dropped += 1

    def _cues_end(self):
        for track in self._cue_tracks.values():
            track.end()

    def cue_report(self):
        clock = self.cue_clock.summary() if self.cue_clock is not None else "no clock"
        return (f"{self.cues_written} cues into {len(self._cue_tracks)} text tracks, "
                f"{self.cues_late} shortened (late), {self.cues_dropped} not; {clock}")


def _running_time(pad, buf, dts=False):
    """The running time (ns) of *buf* on *pad* (its PTS, or its DTS), or None."""
    first, second = (buf.dts, buf.pts) if dts else (buf.pts, buf.dts)
    ts = first if first != Gst.CLOCK_TIME_NONE else second
    if ts == Gst.CLOCK_TIME_NONE:
        return None
    ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
    if ev is None:
        return ts
    rt = ev.parse_segment().to_running_time(Gst.Format.TIME, ts)
    return None if rt == Gst.CLOCK_TIME_NONE else rt


class StartGate:
    """Picture and sound start together in the file.

    A recording starts anywhere in a transport stream: the sound starts at
    once, the picture only with its next key frame, and in a stream packed
    from HLS / DASH segments (the buffer of an internet channel) sound and
    picture of the same moment can lie seconds apart. MP4 written as it
    goes has no edit list, so every track starts at 0 there: the head start
    of the sound became a delay of up to a few seconds over the whole
    recording, and MKV got sound from before the picture at times that ran
    over (95441 s). So nothing goes to the muxer before a common start: the
    first key frame at or after the first sound. The pictures before it
    (and the B-frames of an open GOP that point back before it) cannot be
    decoded anyway, the sound before it is left out. Without sound (or
    picture) within START_WAIT the recording starts with what is there.

    Runs in the streaming threads of the parsed streams (pad probes)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.start = None              # the common start (running time, ns)
        self.sound_start = None        # where the sound starts: the key frame's DTS
        self._video = []
        self._audio = {}               # pad -> first running time or None
        self._video_first = None
        self._audio_first = None       # the earliest sound seen
        self._held = {}                # pad -> [(running time, buffer)] before the start
        self.dropped_video = self.dropped_audio = 0

    def add(self, pad, video):
        with self._lock:
            if video:
                self._video.append(pad)
            else:
                self._audio[pad] = None
        pad.add_probe(Gst.PadProbeType.BUFFER,
                      self._video_probe if video else self._audio_probe)

    def _video_probe(self, pad, info):
        buf = info.get_buffer()
        rt = _running_time(pad, buf) if buf is not None else None
        with self._lock:
            if self.start is None and self.dropped_video >= GIVE_UP_PICTURES:
                # no common time for picture and sound (a demuxer that put
                # the picture before its segment): as before, all of it
                self.start = self.sound_start = 0
            if rt is None:
                keep = self.start is not None
            elif self.start is not None:
                # leading pictures of an open GOP: before the start
                keep = rt >= self.start
            else:
                dts = _running_time(pad, buf, dts=True)
                keep = self._video_start(rt, min(rt, dts if dts is not None else rt),
                                         not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
            if not keep:
                self.dropped_video += 1
        return Gst.PadProbeReturn.OK if keep else Gst.PadProbeReturn.DROP

    def _video_start(self, rt, dts, key):
        """*rt*: the picture's PTS, *dts* its DTS (running time). MP4 shows
        the first picture at its PTS on a track that starts at its DTS, so
        the sound starts at the DTS."""
        if self._video_first is None:
            self._video_first = rt
        if not key:
            return False
        sounds = [t for t in self._audio.values() if t is not None]
        waited = rt - self._video_first >= START_WAIT
        if (sounds and (max(sounds) <= dts + START_SLACK or waited)) or \
                (not sounds and waited):     # no sound came: a picture alone
            self.start, self.sound_start = rt, dts
        return self.start is not None

    def _audio_probe(self, pad, info):
        buf = info.get_buffer()
        rt = _running_time(pad, buf) if buf is not None else None
        with self._lock:
            if rt is None:
                keep = self.sound_start is not None
            else:
                if self._audio.get(pad) is None:
                    self._audio[pad] = rt
                if self._audio_first is None:
                    self._audio_first = rt
                if self.start is None and not self._video and \
                        rt - self._audio_first >= START_WAIT:
                    self.start = self.sound_start = rt   # no picture came: sound alone
                if self.sound_start is None:
                    # The sound can come seconds before its picture: it is
                    # kept until the start is known.
                    held = self._held.setdefault(pad, [])
                    held.append((rt, buf.copy()))
                    while held and rt - held[0][0] > HOLD_SOUND:
                        held.pop(0)
                        self.dropped_audio += 1
                    return Gst.PadProbeReturn.DROP
                keep = rt + START_SLACK >= self.sound_start
            held = self._held.pop(pad, [])
            start = self.sound_start
        if held:
            peer = pad.get_peer()
            for t, b in held:
                if t + START_SLACK >= start and peer is not None:
                    peer.chain(b)
                else:
                    self.dropped_audio += 1
        if not keep:
            self.dropped_audio += 1
        return Gst.PadProbeReturn.OK if keep else Gst.PadProbeReturn.DROP

    def report(self):
        start = "not reached" if self.start is None else f"{self.start / Gst.SECOND:.3f} s"
        return (f"common start of picture and sound {start}: "
                f"{self.dropped_video} pictures and {self.dropped_audio} sound frames before it left out")


class CueTrack:
    """One text track of buffer cues: the sink pad of its queue to the
    muxer, fed from the picture's streaming thread only, so buffers and
    gaps keep their order."""

    def __init__(self, sink):
        self.sink = sink
        self.last = 0                  # the start (ns) of the last cue
        self.gap = 0                   # the time (ns) the track was said empty up to
        self.ended = False

    @property
    def floor(self):
        """No cue may start before this (ns)."""
        return max(self.last, self.gap)

    def push(self, t0, dur, text):
        if self.ended:
            return False
        self.gap_to(t0)
        buf = Gst.Buffer.new_wrapped(text.encode("utf-8"))
        buf.pts = t0
        buf.duration = dur
        self.last = t0
        return self.sink.chain(buf) in (Gst.FlowReturn.OK, Gst.FlowReturn.NOT_LINKED)

    def gap_to(self, t):
        start = self.floor
        if self.ended or t <= start + GAP_STEP // 2:
            return
        self.sink.send_event(Gst.Event.new_gap(start, t - start))
        self.gap = t

    def end(self):
        if not self.ended:
            self.ended = True
            self.sink.send_event(Gst.Event.new_eos())
