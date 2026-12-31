# SPDX-License-Identifier: GPL-2.0-or-later
"""DVB capture with GStreamer's dvbsrc (Linux DVB API v5).

A Capture tunes one service and writes the transport stream into a rolling
set of segment files. The live player, the timeshift function and the
recorder all read from those segments, so one tuner feeds all of them.
"""

import os
import collections
import random
import shutil
import tempfile
import threading
import time
import weakref
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, GObject, Gst  # noqa: E402

from .epg import section_bytes  # noqa: E402
from .tsanalysis import apply_pmt, parse_pmt_full, sdt_service_type  # noqa: E402
from .epgsources import EITCollector, ProviderEPG, provider_pids, provider_types_for  # noqa: E402
from . import debuglog, delivery, demuxtap, diseqc, directtune, dvbfds, hdhomerun, ipstream, pmtfollow, satip, scramblewatch, streamquality, timeshift, tunerprofiles, tvheadend, unicable  # noqa: E402

try:
    gi.require_version("GstMpegts", "1.0")
    from gi.repository import GstMpegts
    GstMpegts.initialize()
except (ImportError, ValueError):
    GstMpegts = None

SEGMENT_BYTES = timeshift.SEGMENT_BYTES
# Unicable / JESS: seconds to wait for a lock before the command is sent again,
# and how often it is sent at most
UNICABLE_LOCK_WAIT = 4
UNICABLE_TRIES = 3
TS_PACKET = 188
TS_BLOCK = TS_PACKET * 348         # bytes per buffer read from LINDVB_TEST_TS
# seconds between the signal figures passed on from dvbsrc (see Capture._frontend_stats)
STATS_INTERVAL = 0.5
# With a demux tap (lindvb.demuxtap) dvbsrc only tunes and passes the PAT.
# Only with LINDVB_CAPTURE_READER=tap: on Alex's Cinergy S2 it cut the reads
# from about 1,150 to 86 a second and the capture thread from 22 to 19 % of a
# core, but LinDVB as a whole used 93-96 % instead of 85 % (29.12.2026), so
# dvbsrc reads by default until that is understood
TAP_DVBSRC_PIDS = "0"
TAP_ENV = "LINDVB_CAPTURE_READER"


def pat_programs(raw):
    """[(program_number, PMT PID)] of a raw PAT section.

    Read from the bytes: GstMpegtsSection.get_pat() empties the section's
    list of programs when called from Python (a binding bug), see
    lindvb.epg.parse_eit_section."""
    if len(raw) < 12 or raw[0] != 0x00:
        return []
    end = min(len(raw), 3 + (((raw[1] & 0x0F) << 8) | raw[2])) - 4      # without CRC
    return [((raw[i] << 8) | raw[i + 1], ((raw[i + 2] & 0x1F) << 8) | raw[i + 3])
            for i in range(8, end - 3, 4)]


def dvbsrc_properties(ch, settings, adapter, frontend, lnb=None):
    """Map a Channel onto dvbsrc properties (string values, set via util_set_object_arg).

    *lnb* is the tuner's (LOF low, LOF high, switch frequency), else the global one.
    """
    p = {"adapter": adapter, "frontend": frontend, "delsys": ch.delsys}
    if ch.is_sat:
        lof1, lof2, slof = lnb or tunerprofiles.tuner_lnb(None, settings)
        p.update({"frequency": ch.frequency, "polarity": ch.polarity.upper() or "H",
                  "symbol-rate": ch.symbol_rate,
                  "lnb-lof1": lof1, "lnb-lof2": lof2, "lnb-slof": slof})
        if ch.diseqc >= 0:
            p["diseqc-source"] = ch.diseqc
    else:
        p["frequency"] = ch.frequency * 1000
        if ch.symbol_rate:
            p["symbol-rate"] = ch.symbol_rate
        if ch.bandwidth_hz:
            p["bandwidth-hz"] = ch.bandwidth_hz
    if ch.modulation and ch.modulation != "auto":
        p["modulation"] = ch.modulation
    elif ch.delsys.startswith("dvb-c") or ch.delsys.startswith("dvb-t"):
        p["modulation"] = "auto"
    elif ch.delsys == "dvb-s2":
        # dvbsrc would send its default QAM 16, which a DVB-S2 demodulator that
        # needs the constellation (NXP TDA10071) refuses; 8PSK is the common one
        p["modulation"] = "8psk"
    if ch.delsys == "dvb-s2":
        # dvbsrc sends roll-off AUTO by default, which the NXP TDA10071 (PCTV 460e)
        # refuses without a word; demodulators that detect it themselves ignore it
        p["rolloff"] = "35"
    if ch.fec and ch.fec != "auto":
        p["code-rate-hp"] = ch.fec
    if ch.stream_id >= 0:
        p["stream-id"] = ch.stream_id
    software_ca = ch.encrypted and settings.get("ca_provider", "none") not in ("none", "ci", "")
    # ATSC: the PSIP guide PIDs are only known from the MGT, so take the whole stream
    if settings["full_transponder"] or not ch.pmt_pid or not ch.has_stream_pids() \
            or software_ca or delivery.info(ch.delsys).full_ts:
        # whole transponder: also when a softcam descrambles, so that the ECM
        # PIDs (not in the channel list) reach it
        p["pids"] = "8192"
    else:
        # also receive the PIDs of a provider EPG (MediaHighway / Freesat)
        # when this transponder is in the user's list
        extra = provider_pids(provider_types_for(ch, settings.get("epg_provider_freqs", [])))
        p["pids"] = ":".join(map(str, sorted(set(ch.pids()) | set(extra))))
    return p


def drop_pids(data, drop):
    """*data* (whole TS packets) without the packets of the PIDs in *drop*;
    None when it has none of them (or is not aligned to whole packets)."""
    n = len(data)
    if not n or n % TS_PACKET or data[0] != 0x47:
        return None
    out, start, cut = [], 0, False
    for off in range(0, n, TS_PACKET):
        if ((data[off + 1] & 0x1F) << 8 | data[off + 2]) in drop:
            if off > start:
                out.append(data[start:off])
            start, cut = off + TS_PACKET, True
    if not cut:
        return None
    out.append(data[start:])
    return b"".join(out)


class SegmentStore:
    """Rolling TS segments written by multifilesink (seg00000.ts, seg00001.ts...)."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.starts = {}            # segment index -> absolute byte offset
        self.finished = False

    def path(self, idx):
        return self.dir / f"seg{idx:05d}.ts"

    def indices(self):
        return sorted(int(p.stem[3:]) for p in self.dir.glob("seg*.ts"))

    def _update(self):
        idx = self.indices()
        if not idx:
            return idx
        if idx[0] not in self.starts:
            self.starts[idx[0]] = 0 if not self.starts else max(self.starts.values())
        for a, b in zip(idx, idx[1:]):
            if b not in self.starts and a in self.starts:
                try:
                    self.starts[b] = self.starts[a] + self.path(a).stat().st_size
                except OSError:
                    pass
        return idx

    def bounds(self):
        """(first absolute offset still on disk, absolute end offset)."""
        idx = self._update()
        if not idx:
            return 0, 0
        last = idx[-1]
        try:
            size = self.path(last).stat().st_size
        except OSError:
            size = 0
        return self.starts.get(idx[0], 0), self.starts.get(last, 0) + size

    def locate(self, offset):
        idx = self._update()
        for i in reversed(idx):
            if i in self.starts and self.starts[i] <= offset:
                return i, offset - self.starts[i]
        return (idx[0], 0) if idx else (0, 0)

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


STREAM_PID_FIELDS = ("pcr_pid", "video_pid", "audio_pids", "teletext_pid",
                     "subtitle_pids", "ait_pid", "data_pids", "encrypted")


def learn_stream_pids(channel, pmt_section):
    """Fill the stream PIDs of *channel* from its PMT section when the channel
    list has none. Returns the fields set (STREAM_PID_FIELDS), or None when
    the channel already has them or the section is not its PMT."""
    if channel.has_stream_pids() or not channel.sid or not pmt_section:
        return None
    try:
        pmt = parse_pmt_full(pmt_section)
    except IndexError:
        return None
    if pmt["sid"] != channel.sid or not pmt["streams"]:
        return None
    apply_pmt(channel, pmt)
    if not channel.has_stream_pids():
        return None
    return {k: getattr(channel, k) for k in STREAM_PID_FIELDS}


class SegmentReader:
    """Reads a SegmentStore sequentially, following it while it grows."""

    def __init__(self, store, offset):
        self.store = store
        self.offset = offset - offset % TS_PACKET
        self.idx, pos = store.locate(self.offset)
        self.file = None
        self._open(pos)

    def _open(self, pos=0):
        if self.file:
            self.file.close()
            self.file = None
        try:
            self.file = open(self.store.path(self.idx), "rb")
            self.file.seek(pos)
        except OSError:
            self.file = None

    def read(self, n=TS_PACKET * 512):
        """Return data, b"" if none available yet, or None at the end of stream."""
        if self.file is None:
            if self.idx not in self.store.indices():
                nxt = [i for i in self.store.indices() if i > self.idx]
                if nxt:
                    self.idx = nxt[0]
                    self.offset = self.store.starts.get(self.idx, self.offset)
            self._open()
            if self.file is None:
                return None if self.store.finished else b""
        data = self.file.read(n)
        if data:
            self.offset += len(data)
            return data
        if self.idx + 1 in self.store.indices():
            # The writer may have appended the tail of this segment between
            # the empty read above and the appearance of the next segment.
            # Drain it first, or those bytes are lost and the demuxer sees a
            # continuity break (blocky picture until the next I-frame).
            data = self.file.read(n)
            if data:
                self.offset += len(data)
                return data
            self.idx += 1
            self._open()
            return b""
        return None if self.store.finished else b""

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


class ServiceView(GObject.Object):
    """HbbTV's view of one more service on a shared capture: the AIT of a
    channel watched while the tuner is tuned for another (a recording)."""

    __gsignals__ = {
        "ait": (GObject.SignalFlags.RUN_LAST, None, (object,)),
    }

    def __init__(self, capture, channel):
        super().__init__()
        from .ait import AitMonitor
        self.capture = capture
        self.channel = channel
        self.ait = None
        self.ait_monitor = AitMonitor(channel.sid, channel.pmt_pid, self._on_ait,
                                      self._on_pids)

    def add_pid(self, pid):
        self.capture.add_pid(pid)

    def _on_ait(self, ait):
        def deliver():
            self.ait = ait
            self.emit("ait", ait)
            return False
        GLib.idle_add(deliver)

    def _on_pids(self, pids):
        GLib.idle_add(lambda: (self.add_pid(pids[0] if pids else 0), False)[1])


class Capture(GObject.Object):
    """One tuned service written to a SegmentStore."""

    __gsignals__ = {
        "stats": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        "error": (GObject.SignalFlags.RUN_LAST, None, (str,)),
        "eit": (GObject.SignalFlags.RUN_LAST, None, (str, object)),
        # the private guide of a platform (MediaHighway 1/2, Freesat), keyed like "eit"
        "provider-epg": (GObject.SignalFlags.RUN_LAST, None, (str, object)),
        # the transport stream id from the PAT, when the channel list lacks it
        "tsid": (GObject.SignalFlags.RUN_LAST, None, (int,)),
        # the service type of the channel from the SDT, when it is new to the channel
        "service-type": (GObject.SignalFlags.RUN_LAST, None, (int,)),
        # a network information table section (raw bytes) with what the network
        # says about its channel list (lindvb.netinfo); repeats are dropped there
        "nit": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # HbbTV: a new version of the service's AIT (lindvb.ait.Ait)
        "ait": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # HbbTV: the AIT PID from the PMT, when it is not yet in the channel list
        "ait-pid": (GObject.SignalFlags.RUN_LAST, None, (int,)),
        # the stream PIDs of the channel from its PMT, when the channel list
        # knows only its PMT PID (a search that gave up before the PMT came):
        # a dict of the Channel fields, kept so the next tuning filters them
        "stream-pids": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # the PIDs a PMT of the channel moved its streams to (regional windows,
        # lindvb.pmtfollow), when they are new to the channel list: a sorted
        # list, kept so the next tuning filters them from the start
        "alt-pids": (GObject.SignalFlags.RUN_LAST, None, (object,)),
        # internet streams and Tvheadend: (kind, message) while the connection
        # is opened again; kind "reconnecting" or "reconnected"
        "connection": (GObject.SignalFlags.RUN_LAST, None, (str, str)),
        # the tracks of the watched channel stay scrambled (True: nothing
        # descrambles them) or became clear again (lindvb.scramblewatch)
        "scrambled": (GObject.SignalFlags.RUN_LAST, None, (bool,)),
    }

    def __init__(self, channel, adapter, frontend, settings, ca_provider=None, tuner=None,
                 live=True, plugins=None):
        super().__init__()
        self.channel = channel
        self.settings = settings
        self.adapter = adapter
        self.frontend = frontend
        # the tuner profile (lindvb.tunerprofiles), and the keys of all channels
        # this capture carries (more than one when they share the transponder)
        self.tuner = tuner or tunerprofiles.new_profile(adapter, frontend)
        self.channels = {channel.key: channel}
        # Unicable / JESS: LinDVB tunes the frontend itself (lindvb.directtune)
        # and reads the stream from the DVR device instead of dvbsrc.
        # A DiSEqC 1.1 switch (lindvb.diseqc) is driven the same way.
        self._uc = None
        if channel.is_sat:
            self._uc = unicable.config(self.tuner) or diseqc.config(self.tuner, channel.diseqc)
        # SAT>IP: a server on the network tunes; the stream comes over RTP
        self._satip = None
        # HDHomeRun: the device tunes; the whole frequency comes over HTTP
        self._hdhr = None
        self._hdhr_status = None
        # Tvheadend: the server tunes; LinDVB reads the service's stream over HTTP
        self._tvh = None
        # Tvheadend: the service id the stream's PAT names (None until it came)
        self._tvh_sid = None
        # internet streams (lindvb.ipstream) and Tvheadend: the reader of the stream
        self._net = None
        # internet radio: the song titles go into the buffer (ipstream.META_PID)
        self.meta_titles = bool(channel.radio and ipstream.is_stream(self.tuner))
        # internet TV: the WebVTT subtitles of HLS into the buffer (lindvb.cuebuffer)
        self.subtitles = bool(not channel.radio and ipstream.is_stream(self.tuner) and
                              settings.get("subtitles_in_buffer", False))
        if tunerprofiles.is_network(self.tuner) or tvheadend.is_tvheadend(self.tuner) or \
                ipstream.is_stream(self.tuner):
            self._uc = None
        self._lnb = tunerprofiles.tuner_lnb(self.tuner, settings)
        self._direct = None
        self._tap = None                 # demuxtap.DemuxTap: reads the stream instead of dvbsrc
        self._tap_src = None             # ... into this appsrc
        self._uc_tries = 0
        # Conditional access for the user's own encrypted channels: a provider
        # supplies control words (from an external softcam or a CI module) and
        # descrambles the captured transport stream in place.
        self.ca = ca_provider if (ca_provider and channel.encrypted) else None
        # plugin stream filters (lindvb.plugins.FilterSlot): run on every packet
        # after the CA provider, in the same place (see _process_ts)
        self._filters = plugins.make_stream_filters(channel, settings) if plugins else []
        self._pmt_asm = None
        self._pat_asm = None
        self._pmt_pid = channel.pmt_pid
        self.epg_language = settings.get("epg_language", "")
        self.tsid = channel.tsid
        # ATSC carries its guide in PSIP tables instead of DVB EIT
        self._atsc = None
        if delivery.info(channel.delsys).guide == "psip":
            from .atsc import AtscGuide
            self._atsc = AtscGuide(self.epg_language)
        # the buffer (lindvb.timeshift): disk, RAM or the small one
        self.reception = timeshift.reception(channel, settings, self.tuner)
        self.plan = timeshift.plan(settings, live=live, reception=self.reception)
        # the time limit of the buffer (stage G), on top of its size
        self._limit_s = timeshift.limit_minutes(settings, radio=channel.radio) * 60
        self._time_limit = None
        self._trim_id = None
        # what goes into the buffer beside the tracks that play (stage G)
        self._extras = frozenset(timeshift.EXTRAS)
        self._playing = None             # (audio PIDs, subtitle PIDs, teletext) that play
        self._teletext_wanted = 0        # teletext windows open on this capture
        self._drop = frozenset()         # PIDs not written into the buffer
        base = self.plan.dir
        try:
            base.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.mkdtemp(prefix=timeshift.buffer_prefix(adapter), dir=base)
        except OSError:
            # e.g. no /dev/shm in this sandbox: fall back to the timeshift folder
            base = timeshift.disk_dir(settings)
            base.mkdir(parents=True, exist_ok=True)
            tmp = tempfile.mkdtemp(prefix=timeshift.buffer_prefix(adapter), dir=base)
        self.store = SegmentStore(tmp)
        self.users = set()
        self.started_at = time.time()
        self.stats = {}
        self._stats_at = 0.0             # when dvbsrc's figures were passed on last
        self._stats_lock = None          # ... and the lock then
        self._v5_fe = None               # festats.Frontend, False: not needed (see _v5_stats)
        self._v3_refused = set()         # dvbsrc figures read from the v5 statistics

        self.pipeline = Gst.Pipeline.new(f"capture{adapter}")
        self._probes = []                # (pad, probe id): taken off in stop()
        self._bus_handler = 0
        self._src = None                 # dvbsrc, whose PID filter may grow (AIT)
        self._pids = ""                  # the PIDs set on it ("8192" = all)
        self.ait = None                  # the latest AIT of the service (HbbTV)
        test_ts = os.environ.get("LINDVB_TEST_TS")
        if test_ts:
            # Development aid: replay a recorded transport stream instead of a tuner.
            # A softcam descrambles in front of this tsparse (it drops the
            # scrambled packets, as the one after the descrambler would), and
            # clocksync holds the file back to real time, so that the ECMs
            # come after the softcam has asked for them. (The queue keeps the
            # descrambler in push mode: tsparse would pull from the file.)
            # Whole packets per buffer, as dvbsrc reads them: the descrambler
            # passes a packet split across two buffers on as it is.
            # Only with a softcam or stream filters; else the file goes straight in.
            descramble = f"blocksize={TS_BLOCK} ! identity name=descramble ! queue" \
                if self.ca is not None or self._filters else ""
            src = Gst.parse_bin_from_description(
                f'filesrc location="{test_ts}" {descramble} '
                '! tsparse set-timestamps=true ! clocksync sync-to-first=true', True)
            self._test_descr = src.get_by_name("descramble")
        else:
            props = dvbsrc_properties(channel, settings, adapter, frontend, self._lnb)
            reconnect = bool(settings.get("stream_reconnect", True))
            if tvheadend.is_tvheadend(self.tuner):
                src = self._appsrc()
                self._tvh = self._net = tvheadend.StreamReader(
                    channel.url, on_data=self._push_direct, on_error=self._on_tvh_error,
                    on_status=self._on_net_status, reconnect=reconnect)
            elif ipstream.is_stream(self.tuner):
                src = self._appsrc()
                self._net = ipstream.StreamSource(
                    streamquality.play_url(channel, settings), on_data=self._push_direct,
                    on_error=self._on_net_error, on_status=self._on_net_status,
                    reconnect=reconnect,
                    quality=streamquality.choice_for(settings, channel.key,
                                                     radio=bool(channel.radio)),
                    meta=self.meta_titles, subtitles=self.subtitles)
            elif satip.is_satip(self.tuner):
                src = self._appsrc()
                self._satip = satip.Session(self.tuner["host"], self.tuner.get("port"),
                                            self.tuner.get("transport", "udp"),
                                            on_data=self._push_direct,
                                            on_status=self._on_satip_status)
            elif hdhomerun.is_hdhomerun(self.tuner):
                # the device sends the whole frequency: no PID filter to set
                src = self._appsrc()
                props = {"pids": "8192"}
                try:
                    url = hdhomerun.stream_url(self.tuner, channel.frequency, channel.delsys)
                except hdhomerun.HDHomeRunError as e:
                    url, self._hdhr_error = "", str(e)
                self._hdhr = hdhomerun.StreamReader(
                    url, on_data=self._push_direct, on_error=self._on_hdhr_error,
                    on_status=self._on_net_status, reconnect=reconnect)
                self._hdhr_status = hdhomerun.StatusPoller(
                    self.tuner["host"], self.tuner.get("tuner", 0), self._on_satip_status)
            elif self._uc is not None:
                # the DVR device is read by a thread (see _start_direct)
                src = self._appsrc()
                self._direct = directtune.DirectTuner(adapter, frontend)
            else:
                src = Gst.ElementFactory.make("dvbsrc", "src")
                if src is None:
                    raise RuntimeError("GStreamer element 'dvbsrc' is missing (gst-plugins-bad).")
                self._tap = self._open_tap(adapter, frontend, props.get("pids", ""))
                for k, v in props.items():
                    if k == "pids" and self._tap is not None:
                        v = TAP_DVBSRC_PIDS      # dvbsrc only tunes; the tap reads
                    Gst.util_set_object_arg(src, k, str(v))
            self._src = src
            self._pids = str(props.get("pids", ""))
        parse = Gst.ElementFactory.make("tsparse", "parse")
        Gst.util_set_object_arg(parse, "set-timestamps", "true")
        sink = Gst.ElementFactory.make("multifilesink", "sink")
        sink.set_property("location", str(self.store.dir / "seg%05d.ts"))
        Gst.util_set_object_arg(sink, "next-file", "max-size")
        sink.set_property("max-file-size", self.plan.segment_bytes)
        sink.set_property("max-files", self.plan.max_files)
        self._sink = sink
        sink.set_property("sync", False)
        sink.set_property("async", False)
        # With a CA module or OSCam, the packets are descrambled on the src pad of
        # an identity element in front of tsparse (see _ca_probe): tsparse drops
        # the scrambled packets of the services in the PMT, so after it there
        # was nothing left to descramble.
        test_descr = getattr(self, "_test_descr", None)
        descr = Gst.ElementFactory.make("identity", "descramble") \
            if (self.ca is not None or self._filters) and test_descr is None else None
        # only the tracks that play go into the buffer (lean profile, or extras
        # switched off): a pass-through element whose output leaves the others out
        self._extras = timeshift.extras(settings)
        filt = None
        if self._extras != frozenset(timeshift.EXTRAS):
            filt = Gst.ElementFactory.make("identity", "tracks")
        head = src
        if self._tap is not None:
            # dvbsrc tunes and passes the PAT to nowhere; the stream comes from the tap
            self._tap_src = head = self._appsrc("tap")
            idle = Gst.ElementFactory.make("fakesink", "tune-only")
            idle.set_property("sync", False)
            idle.set_property("async", False)
            self.pipeline.add(src)
            self.pipeline.add(idle)
            src.link(idle)
        # a service whose PMT moves its streams to other PIDs (the regional
        # windows of SAT.1): the buffer keeps the PIDs of its first PMT
        # (lindvb.pmtfollow), so the player never sees the program change
        self._follow = None
        self._following = False
        follow = None
        if self._net is None and channel.sid and channel.pmt_pid:
            self._follow = self._new_follower(channel)
            follow = Gst.ElementFactory.make("identity", "follow")
        chain = [e for e in (head, descr, parse, follow, filt, sink) if e is not None]
        for e in chain:
            self.pipeline.add(e)
        for a, b in zip(chain, chain[1:]):
            a.link(b)
        if follow is not None:
            self._probe(follow.get_static_pad("src"), self._follow_probe)
        if filt is not None:
            self._probe(filt.get_static_pad("src"), self._drop_probe)
        # scrambled tracks after the descrambler (lindvb.scramblewatch): the
        # live view then offers no timeshift over a buffer without a picture
        self.scrambled = False
        self._scramble = None
        if not ipstream.is_stream(self.tuner):
            self.watch_scrambling(channel)
            self._probe(parse.get_static_pad("sink"), self._scramble_probe)

        if self.ca is not None:
            # Descramble the stream before it is parsed and written to disk, so
            # the live view, timeshift, recordings and the EPG get the clear stream.
            from .ca import SectionAssembler
            self._pmt_asm = SectionAssembler()
            if not self._pmt_pid:
                self._pat_asm = SectionAssembler()     # find the PMT PID in the PAT
            self.ca.start(channel)
        descr = descr or test_descr
        if descr is not None:
            # the same probe runs the plugin stream filters (also without CA)
            self._ca_pushing = False
            self._probe(descr.get_static_pad("src"), self._ca_probe)

        # EPG of other providers (MediaHighway 1/2, Freesat) on this transponder
        self.provider_epg = None
        kinds = provider_types_for(channel, settings.get("epg_provider_freqs", []))
        if kinds:
            self.provider_epg = ProviderEPG(kinds, self._on_provider_events, self.epg_language)
            self._probe(parse.get_static_pad("src"), self._epg_probe)

        # DVB EIT, reassembled from the packets (see lindvb.epgsources.EITCollector)
        self.eit = None
        # sections waiting for the main loop, handed over in batches
        self._eit_queue = collections.deque()
        self._eit_lock = threading.Lock()
        self._eit_pending = False
        # the running status of the programmes now and next (timers with VPS/PDC)
        self.pf = None
        if self._atsc is None:
            from .vps import PresentFollowing
            self.pf = PresentFollowing(self.epg_language)
            self.eit = EITCollector(self._on_eit_events, self.epg_language,
                                    delivery.info(channel.delsys).descriptors or "dvb",
                                    on_pf=self.pf.feed_section)
            self._probe(parse.get_static_pad("src"), self._eit_probe)

        # HbbTV: watch the PMT for the AIT and the AIT for applications
        self.ait_monitor = None
        self._views = {}                 # channel key -> ServiceView (shared services)
        # (a Tvheadend or internet stream has one service: its id comes with the PAT)
        if settings.get("hbbtv_enabled", True) and (channel.sid or self._net is not None) and \
                delivery.info(channel.delsys).hbbtv:
            from .ait import AitMonitor
            self.ait_monitor = AitMonitor(channel.sid, self._pmt_pid, self._on_ait, self._on_ait_pids)
            self._probe(parse.get_static_pad("src"), self._ait_probe)

        # channel analysis (lindvb.analysis): callables that get every buffer of
        # the transport stream; the list is replaced, never changed in place
        self._taps = ()
        self._tap_probe = None
        self._parse = parse
        # plugin stream observers (lindvb.plugins.ObserverTap) read the stream as taps
        self._observers = plugins.make_stream_observers(channel) if plugins else []
        for tap in self._observers:
            self.add_tap(tap)
        self._saved_pids = None          # PID filter while the whole TS is measured

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        self._bus_handler = bus.connect("message", self._on_message)

    def _probe(self, pad, fn):
        """A buffer probe of the capture, taken off again when it stops."""
        self._probes.append((pad, pad.add_probe(Gst.PadProbeType.BUFFER, fn)))

    def _let_go(self):
        """Undo what ties the pipeline to this capture: the bus handler and the
        probes hold its methods, and it holds the pipeline. Python cannot see
        that cycle through GStreamer, so a stopped capture stayed in memory with
        its sockets and pipes, a few with every channel change, until LinDVB
        ran out of files ("Too many open files")."""
        bus = self.pipeline.get_bus()
        bus.remove_signal_watch()
        if self._bus_handler:
            bus.disconnect(self._bus_handler)
            self._bus_handler = 0
        if self._tap_probe is not None:
            self._parse.get_static_pad("src").remove_probe(self._tap_probe)
            self._tap_probe = None
        for pad, probe in self._probes:
            pad.remove_probe(probe)
        self._probes = []

    @staticmethod
    def _open_tap(adapter, frontend, pids):
        """A DemuxTap for the capture's PIDs with LINDVB_CAPTURE_READER=tap,
        else None: dvbsrc then reads (also on a kernel or driver without
        multi-PID demux filters)."""
        if os.environ.get(TAP_ENV, "").strip().lower() != "tap" or \
                not demuxtap.parse_pids(pids):
            return None
        tap = demuxtap.DemuxTap(adapter, frontend)
        try:
            tap.open(pids)
        except OSError as e:
            debuglog.write("Capture", f"adapter{adapter}: reading through dvbsrc "
                                      f"(own demux filter refused: {e.strerror or e})")
            return None
        debuglog.write("Capture", f"adapter{adapter}: reading the stream in large chunks "
                                  "from a demux filter of its own; dvbsrc tunes")
        return tap

    def _push_tap(self, data):
        """Tap thread: hand a chunk of the stream to the pipeline."""
        if not self.store.finished:
            self._tap_src.emit("push-buffer", Gst.Buffer.new_wrapped(data))

    def _start_tap(self):
        threading.Thread(target=self._tap.read_loop, args=(self._push_tap,),
                         daemon=True, name=f"tap{self.adapter}").start()
        from .festats import Frontend
        fe = Frontend(self.adapter, self.frontend)

        def read():
            st = directtune.dvb_stats(fe.read())
            if "signal" not in st or "snr" not in st:
                for k, v in fe.v3_read().items():
                    st.setdefault(k, v)
            return st
        # read in a thread: a frontend ioctl can wait up to a minute while the
        # driver tunes, which would freeze the window (issue #378)
        self._tap_fe = fe.poller(STATS_INTERVAL, read)
        GLib.timeout_add(int(STATS_INTERVAL * 1000), self._poll_tap_stats)

    def _poll_tap_stats(self):
        """The signal figures dvbsrc would post every 100 buffers: it gets
        only the PAT now, so they are read here (in a thread, see _start_tap)."""
        poller = getattr(self, "_tap_fe", None)
        if self.store.finished or poller is None:
            if poller is not None:
                poller.stop()
                self._tap_fe = None
            return False
        if poller.updated is None:
            return True
        st = poller.latest()
        if st != self.stats:
            self.stats = st
            self.emit("stats", st)
        return True

    @staticmethod
    def _appsrc(name="src"):
        """The source for a stream LinDVB reads itself (single cable, SAT>IP)."""
        src = Gst.ElementFactory.make("appsrc", name)
        src.set_property("caps", Gst.Caps.from_string(
            "video/mpegts,systemstream=true,packetsize=188"))
        Gst.util_set_object_arg(src, "format", "bytes")
        src.set_property("is-live", True)
        src.set_property("do-timestamp", True)
        return src

    @property
    def source_label(self):
        """Where the stream comes from, for the user."""
        if satip.is_satip(self.tuner):
            return f"SAT>IP {self.tuner.get('host', '')}"
        if hdhomerun.is_hdhomerun(self.tuner):
            return f"HDHomeRun {self.tuner.get('host', '')} tuner{self.tuner.get('tuner', 0)}"
        if tvheadend.is_tvheadend(self.tuner):
            return self.tuner.get("name", "Tvheadend")
        if ipstream.is_stream(self.tuner):
            return self.tuner.get("name", "")
        return f"adapter{self.adapter}/frontend{self.frontend}"

    # -- channel analysis ---------------------------------------------------
    def add_tap(self, fn):
        """Hand every buffer of the transport stream (bytes) to fn, in the
        streaming thread, until remove_tap(fn)."""
        self._taps = tuple(self._taps) + (fn,)
        if self._tap_probe is None:
            pad = self._parse.get_static_pad("src")
            self._tap_probe = pad.add_probe(Gst.PadProbeType.BUFFER, self._run_taps)

    def remove_tap(self, fn):
        self._taps = tuple(t for t in self._taps if t is not fn)
        if not self._taps and self._tap_probe is not None:
            self._parse.get_static_pad("src").remove_probe(self._tap_probe)
            self._tap_probe = None

    def _run_taps(self, pad, info):
        taps = self._taps
        buf = info.get_buffer()
        if buf is not None and taps:
            data = buf.extract_dup(0, buf.get_size())
            for fn in taps:
                try:
                    fn(data)
                except Exception as e:           # noqa: BLE001 - never stop the capture
                    print(f"Stream analysis: {e}")
        return Gst.PadProbeReturn.OK

    @property
    def pid_filter(self):
        """The PIDs dvbsrc passes ("8192" = the whole transponder), or None (file)."""
        return self._pids if self._src is not None else None

    def set_full_ts(self, on):
        """Receive the whole transponder (on) or go back to the service PIDs."""
        if self._src is None:
            return False
        if on and self._saved_pids is None and "8192" not in self._pids.split(":"):
            self._saved_pids = self._pids
            self._pids = "8192"
            self._dvbsrc_pids("8192")
            return True
        if not on and self._saved_pids is not None:
            self._pids, self._saved_pids = self._saved_pids, None
            self._dvbsrc_pids(self._pids)
            return True
        return False

    # -- the tracks in the buffer (stage G) ------------------------------------------
    def set_playing(self, audio=(), subtitles=(), teletext=False):
        """The live view's tracks (main loop): the audio and subtitle PIDs that
        play, and whether teletext subtitles show. With extras switched off
        (lean profile), only these go into the buffer from now on; a track
        chosen later is in it from the moment it was chosen. *audio* None:
        not known (yet), everything is kept."""
        self._playing = None if audio is None else \
            (frozenset(audio), frozenset(subtitles), bool(teletext))
        self._update_drop()

    def want_teletext(self, on):
        """A teletext window opened (on) or closed on this capture: while one
        is open, teletext goes into the buffer even when it is left out."""
        self._teletext_wanted = max(0, self._teletext_wanted + (1 if on else -1))
        self._update_drop()

    def _update_drop(self):
        drop = set()
        if self._playing is not None:
            audio, subs, ttx = self._playing
            keep = set()
            for ch in self.channels.values():
                keep |= {ch.pmt_pid, ch.pcr_pid, ch.video_pid, ch.ait_pid}
                if "audio" not in self._extras:
                    drop |= set(ch.audio_pids) - audio
                if "subtitles" not in self._extras:
                    drop |= set(ch.subtitle_pids) - subs
                if "teletext" not in self._extras and not ttx and not self._teletext_wanted \
                        and ch.teletext_pid:
                    drop.add(ch.teletext_pid)
            if "subtitles" not in self._extras:
                # the subtitle cues of an internet channel (stage H): only
                # the rendition that is shown (lean profile)
                drop |= set(self._cue_pids_or_none().values()) - subs
            drop -= keep | {0}
        drop = frozenset(p for p in drop if 0 < p < 8191)
        if drop != self._drop:
            debuglog.write("Timeshift", "left out of the buffer: "
                           + (", ".join(map(str, sorted(drop))) or "nothing"))
        self._drop = drop

    def _drop_probe(self, pad, info):
        """Streaming thread, on the src pad of the "tracks" element: send on a
        copy of the buffer without the TS packets of self._drop (and drop the
        original; the copy comes through here again, with nothing to leave
        out). Only while the live view alone uses the capture: a recording
        gets every track its settings ask for."""
        drop = self._drop
        if not drop or self.users != {"live"}:
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if buf is None:
            return Gst.PadProbeReturn.OK
        kept = drop_pids(buf.extract_dup(0, buf.get_size()), drop)
        if kept is None:
            return Gst.PadProbeReturn.OK
        if kept:
            out = Gst.Buffer.new_wrapped(kept)
            out.pts, out.dts, out.duration = buf.pts, buf.dts, buf.duration
            pad.push(out)
        return Gst.PadProbeReturn.DROP

    # -- services that move their streams (lindvb.pmtfollow) --------------------------
    def _new_follower(self, channel):
        sid = channel.sid
        return pmtfollow.PmtFollower(
            sid, channel.pmt_pid,
            on_layout=lambda pids: GLib.idle_add(self._learn_layout, sid, pids))

    def _follow_enabled(self):
        """A recording of another service on this transponder needs the stream
        as it is broadcast: the follower would take PIDs that service shares
        (the national picture of all regional SAT.1 variants)."""
        sids = {c.sid for c in self.channels.values()}
        return len(sids) <= 1 or self.users <= {"live"}

    def _follow_probe(self, pad, info):
        """Streaming thread, on the src pad of the "follow" element: the
        stream of the service on the PIDs of its first PMT. A changed buffer
        goes on as a new one (see _ca_probe), which comes through here again."""
        follow = self._follow
        if follow is None or self._following:
            return Gst.PadProbeReturn.OK
        follow.enabled = self._follow_enabled()
        buf = info.get_buffer()
        if buf is None:
            return Gst.PadProbeReturn.OK
        out = follow.process(buf.extract_dup(0, buf.get_size()))
        if out is None:
            return Gst.PadProbeReturn.OK
        if not out:
            return Gst.PadProbeReturn.DROP
        new = Gst.Buffer.new_wrapped(out)
        new.pts, new.dts, new.duration = buf.pts, buf.dts, buf.duration
        self._following = True
        try:
            pad.push(new)
        finally:
            self._following = False
        return Gst.PadProbeReturn.DROP

    def _learn_layout(self, sid, pids):
        """Main loop: a PMT of the service named *pids*. The new ones join the
        PID filter at once; the channel keeps them (alt_pids) for the next
        tuning, so the next switch finds them already coming."""
        follow = self._follow
        if follow is None or follow.sid != sid or self.store.finished:
            return False
        for pid in pids:
            self.add_pid(pid)
        if not follow.switches or follow.canonical is None:
            return False                 # the first PMT: the channel's own streams
        ch = self.channel
        canon = follow.canonical.pids
        new = sorted(set(pids) - canon - set(ch.pids()))
        debuglog.write("Channel", f"{ch.name}: the PMT moved its streams to "
                                  f"{', '.join(map(str, sorted(pids)))}; the buffer keeps "
                                  f"them on {', '.join(map(str, sorted(canon)))}")
        if new:
            ch.alt_pids = sorted(set(ch.alt_pids) | set(new))
            self.emit("alt-pids", list(ch.alt_pids))
        return False

    def _epg_probe(self, pad, info):
        buf = info.get_buffer()
        if buf is not None and self.provider_epg is not None:
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    self.provider_epg.feed_buffer(bytes(mapinfo.data))
                finally:
                    buf.unmap(mapinfo)
        return Gst.PadProbeReturn.OK

    def _eit_probe(self, pad, info):
        buf = info.get_buffer()
        if buf is not None and self.eit is not None:
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    self.eit.feed_buffer(bytes(mapinfo.data))
                finally:
                    buf.unmap(mapinfo)
        return Gst.PadProbeReturn.OK

    EIT_SLICE = 0.006       # s of the main loop per batch of EIT sections

    def _on_eit_events(self, key, events, table_id, sid):
        """Streaming thread: events of an EIT section; the store gets them in
        the main loop. Right after tuning a busy carousel (the full schedule
        of a cable network) brings thousands of sections in a few seconds:
        they are queued and handed over in short batches, so the guide fills
        at once without making the window stutter."""
        self._eit_queue.append((key, events, table_id, sid))
        with self._eit_lock:
            if self._eit_pending:
                return
            self._eit_pending = True
        GLib.idle_add(self._deliver_eit)

    def _deliver_eit(self):
        end = time.monotonic() + self.EIT_SLICE
        queue = self._eit_queue
        while queue and time.monotonic() < end:
            batch = {}
            for _i in range(64):
                if not queue:
                    break
                key, events, table_id, sid = queue.popleft()
                if self._tvh is not None:
                    key = self._tvh_eit_key(table_id, sid)
                if key:
                    batch.setdefault(key, []).extend(events)
            for key, events in batch.items():
                self.emit("eit", key, events)
        with self._eit_lock:
            if queue:
                return True              # more: in the next round of the main loop
            self._eit_pending = False
            return False

    def _ait_probe(self, pad, info):
        buf = info.get_buffer()
        if buf is not None and self.ait_monitor is not None:
            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if ok:
                try:
                    data = bytes(mapinfo.data)
                    self.ait_monitor.feed_buffer(data)
                    for view in tuple(self._views.values()):
                        view.ait_monitor.feed_buffer(data)
                finally:
                    buf.unmap(mapinfo)
        return Gst.PadProbeReturn.OK

    def _on_ait(self, ait):
        # streaming thread -> main loop
        def deliver():
            self.ait = ait
            self.emit("ait", ait)
            return False
        GLib.idle_add(deliver)

    def add_pid(self, pid):
        """Add *pid* to the demux filter while running (main loop): the AIT,
        and object carousels and stream events for HbbTV."""
        if not pid or self._src is None:
            return
        have = {int(x) for x in self._pids.split(":") if x.isdigit()}
        if have and 8192 not in have and pid not in have:
            self._set_pids(":".join(map(str, sorted(have | {pid}))))

    def _set_pids(self, pids):
        self._pids = pids
        if self._satip is not None:
            self._satip.set_pids(pids)
        elif self._hdhr is not None:
            return                           # the whole frequency comes anyway
        elif self._direct is not None:
            if self._direct.fe is not None:
                try:
                    self._direct.set_pids([int(x) for x in pids.split(":") if x.isdigit()])
                except OSError as e:
                    self.emit("error", f"Could not set the PID filter: {e.strerror}")
        else:
            self._dvbsrc_pids(pids)
            dvbfds.protect()                 # the new demux filters (lindvb.dvbfds)

    def _dvbsrc_pids(self, pids):
        """The PID filter of a local tuner: the tap's, else dvbsrc's."""
        if self._tap is None:
            self._src.set_property("pids", pids)
            return
        try:
            self._tap.set_pids(pids)
        except OSError as e:
            self.emit("error", f"Could not set the PID filter: {e.strerror}")

    def add_channel(self, channel):
        """Carry *channel* too: it is on this transponder (main loop)."""
        self.channels[channel.key] = channel
        if self._src is None:
            return
        have = {int(x) for x in self._pids.split(":") if x.isdigit()}
        if not have or 8192 in have:
            return                       # whole transponder already
        want = have | set(channel.pids())
        if not channel.pmt_pid:
            want = {8192}                # stream layout unknown: take everything
        if want != have:
            self._set_pids(":".join(map(str, sorted(want))))

    def can_switch_to(self, channel):
        """True if live TV may move this capture to *channel* without
        retuning: same transponder, clear, no descrambler, only live TV."""
        return (self.users == {"live"} and self.ca is None and not channel.encrypted
                and channel.key != self.channel.key
                and tunerprofiles.same_transponder(self.channel, channel))

    def service_view(self, channel):
        """HbbTV signalling of *channel*, another service this capture
        carries: a ServiceView, or None (HbbTV off, ATSC, no service id)."""
        if self.ait_monitor is None or not channel.sid or channel.key not in self.channels:
            return None
        view = self._views.get(channel.key)
        if view is None:
            view = ServiceView(self, channel)
            self._views = dict(self._views, **{channel.key: view})
        return view

    def drop_service_view(self, key):
        if key in self._views:
            self._views = {k: v for k, v in self._views.items() if k != key}

    def switch_service(self, channel):
        """Make *channel* (on this transponder) the service of the capture
        (main loop): its PIDs join the filter, HbbTV follows its AIT."""
        self.add_channel(channel)
        self.channel = channel
        self._pmt_pid = channel.pmt_pid
        if self._follow is not None:
            self._follow = self._new_follower(channel) if channel.sid and channel.pmt_pid \
                else None
        self.ait = None
        self._views = {}
        if self.ait_monitor is not None and channel.sid:
            from .ait import AitMonitor
            self.ait_monitor = AitMonitor(channel.sid, self._pmt_pid, self._on_ait,
                                          self._on_ait_pids)

    def _on_ait_pids(self, pids):
        def deliver():
            pid = pids[0] if pids else 0
            self.add_pid(pid)
            if pid and pid != self.channel.ait_pid:
                self.emit("ait-pid", pid)
            return False
        GLib.idle_add(deliver)

    def _on_provider_events(self, key, events):
        # called from the streaming thread; hand over to the main loop
        GLib.idle_add(lambda: (self.emit("provider-epg", key, events), False)[1])

    def start(self):
        if self._net is not None:
            self._net.start()
        elif self._satip is not None:
            self._start_satip()
        elif self._hdhr is not None:
            if not self._hdhr.url:
                msg = getattr(self, "_hdhr_error", "") or "HDHomeRun: no stream address"
                GLib.idle_add(lambda: (self.emit("error", msg), False)[1])
                return
            self._hdhr.start()
            self._hdhr_status.start()
        elif self._direct is not None and not self._start_direct():
            return
        if self._tunes_in_start():
            self._start_in_thread()
            return
        self._started(self.pipeline.set_state(Gst.State.PLAYING))

    def _tunes_in_start(self):
        """True for dvbsrc: it tunes inside the state change and waits there
        up to its tuning timeout (10 s) for a lock."""
        f = self._src.get_factory() if self._src is not None else None
        return f is not None and f.get_name() == "dvbsrc"

    def _start_in_thread(self):
        """Start dvbsrc in a thread, so the window keeps answering while a
        weak signal takes long to lock or never does (the main loop stood
        still for up to 10 s, and dvbsrc's messages piled up on the bus)."""
        done = self._tune_done = threading.Event()

        def protect():
            # the frontend, demux and DVR are open from the start of the tune
            dvbfds.protect()
            return not done.is_set()

        def work():
            ret = self.pipeline.set_state(Gst.State.PLAYING)
            done.set()
            GLib.idle_add(lambda: (self._started(ret), False)[1])

        GLib.timeout_add(200, protect)
        threading.Thread(target=work, daemon=True, name=f"tune-adapter{self.adapter}").start()

    def _end_tuning(self):
        """Let a dvbsrc that still waits for a lock give up now. The state
        change to NULL waits for the one to PLAYING, and dvbsrc waits there up
        to its tuning timeout (10 s) for a lock that may never come (no signal,
        a satellite the switch does not reach): zapping away from such a
        channel froze the window that long. dvbsrc reads the timeout on every
        round of its lock loop, so a timeout of 1 ends the loop at once."""
        done = getattr(self, "_tune_done", None)
        if done is None or done.is_set() or self._src is None:
            return
        try:
            self._src.set_property("tuning-timeout", 1)
        except TypeError:
            pass

    def _started(self, ret):
        # dvbsrc has opened the frontend, demux and DVR now: keep them out of
        # the HbbTV browser's processes (lindvb.dvbfds)
        dvbfds.protect()
        if self.store.finished:          # stopped while it was tuning
            return
        if ret == Gst.StateChangeReturn.FAILURE:
            self._log_busy()
            self.emit("error", f"Could not open DVB adapter {self.adapter}.")
        elif self._tap is not None:
            self._start_tap()
        self._start_time_limit()

    def _log_busy(self):
        """Debug log: who keeps the frontend open when dvbsrc cannot open it."""
        if not debuglog.enabled() or self._net is not None or self._satip is not None \
                or self._hdhr is not None:
            return
        path = f"/dev/dvb/adapter{self.adapter}/frontend{self.frontend}"
        held = dvbfds.holders(path)
        debuglog.write("Tuner", f"{path} is open in: " + (", ".join(
            f"{comm} (pid {pid}{', LinDVB' if pid == os.getpid() else ''})"
            for pid, comm in held) or "no process of this user"))

    TRIM_SECONDS = 5

    def _start_time_limit(self):
        """Keep the full buffer to the time limit: the segment count follows
        the bitrate (a radio channel needs few, a whole transponder many)."""
        if not self._limit_s or not self.plan.full or self._time_limit is not None:
            return
        self._time_limit = timeshift.TimeLimit(self._limit_s, self.plan.segment_bytes,
                                               self.plan.max_files)
        # through a weak reference, and removed in stop(): the timer must not
        # keep a released capture (and its pipeline and files) alive
        ref = weakref.ref(self)
        self._trim_id = GLib.timeout_add_seconds(
            self.TRIM_SECONDS, lambda: (lambda c: c is not None and c._trim())(ref()))

    def _trim(self):
        tl = self._time_limit
        if self.store.finished or tl is None:
            self._trim_id = None
            return False
        _, end = self.store.bounds()
        n = tl.feed(time.monotonic(), end)
        if n is not None:
            self._sink.set_property("max-files", n)
            debuglog.write("Timeshift", f"time limit {self._limit_s // 60} min: "
                           f"{n} segments of {self.plan.segment_bytes // timeshift.MB} MB")
        return True

    def _start_direct(self):
        """Single cable: open the frontend, send the command, tune the user band."""
        try:
            self._direct.open()
            self._direct.tune(self._uc, self.channel, self._lnb)
            self._direct.set_pids([int(x) for x in self._pids.split(":") if x.isdigit()])
        except (OSError, ValueError) as e:
            self._direct.close()
            msg = e.strerror if isinstance(e, OSError) else str(e)
            kind = "DiSEqC 1.1" if diseqc.is_switch(self._uc) else "single cable"
            self.emit("error", f"Could not tune adapter {self.adapter} ({kind}): {msg}")
            return False
        self._uc_tries = 1
        import threading
        threading.Thread(target=self._direct.read_loop, args=(self._push_direct,),
                         daemon=True, name=f"dvr{self.adapter}").start()
        from .festats import Frontend
        # read in a thread: a frontend ioctl can wait while the driver tunes
        self._fe_stats = Frontend(self.adapter, self.frontend).poller(1.0)
        GLib.timeout_add_seconds(1, self._poll_direct)
        return True

    def _start_satip(self):
        """SAT>IP: SETUP and PLAY on the server, in a thread (network)."""
        import threading
        pids = self._pids
        try:
            query = satip.tuning_query(self.channel, pids or "all")
        except satip.SatipError as e:
            msg = str(e)
            GLib.idle_add(lambda: (self.emit("error", msg), False)[1])
            return
        sess = self._satip

        def run():
            try:
                sess.open(query)
            except satip.SatipError as e:
                msg = str(e)
                if not self.store.finished:
                    GLib.idle_add(lambda: (self.emit("error", msg), False)[1])
                return
            if self.store.finished:
                sess.close()
                return
            if self._pids != pids:           # the filter changed meanwhile
                sess.set_pids(self._pids)
            GLib.timeout_add_seconds(2, self._watch_satip)
        threading.Thread(target=run, daemon=True, name=f"satip{self.adapter}").start()

    def _watch_satip(self):
        """Report a lost connection to the SAT>IP server."""
        if self.store.finished or self._satip is None:
            return False
        if self._satip.dead:
            self.emit("error", f"SAT>IP {self._satip.host}: "
                      f"{self._satip.error or 'the connection was lost'}")
            return False
        return True

    def _on_satip_status(self, st):
        """Receiving thread: the signal figures from RTCP."""
        def deliver():
            if not self.store.finished:
                self.stats = st
                self.emit("stats", st)
            return False
        GLib.idle_add(deliver)

    def _on_hdhr_error(self, msg):
        """Reader thread: the device refused the stream or the connection broke."""
        def deliver():
            if not self.store.finished:
                self.emit("error", f"HDHomeRun {msg}")
            return False
        GLib.idle_add(deliver)

    def _on_tvh_error(self, msg):
        """Reader thread: the server refused the stream or the connection broke."""
        def deliver():
            if not self.store.finished:
                self.emit("error", f"Tvheadend: {msg}")
            return False
        GLib.idle_add(deliver)

    def _on_net_error(self, msg):
        """Reader: the stream could not be opened, or reconnecting gave up."""
        def deliver():
            if not self.store.finished:
                self.emit("error", msg)
            return False
        GLib.idle_add(deliver)

    def _on_net_status(self, kind, msg):
        """Reader: the connection broke and is opened again, or is back."""
        def deliver():
            if not self.store.finished:
                self.emit("connection", kind, msg)
            return False
        GLib.idle_add(deliver)

    @property
    def received(self):
        """Bytes read from the network (internet streams and Tvheadend)."""
        return self._net.received if self._net is not None else 0

    @property
    def reconnects(self):
        """How often the connection of an internet stream was opened again."""
        return getattr(self._net, "reconnects", 0) if self._net is not None else 0

    def source_state(self):
        """(event, resolved, gave_up) of the reader of an internet stream or
        Tvheadend (lindvb.sourcestate), or None for a tuner."""
        net = self._net
        if net is None:
            return None
        return (getattr(net, "event", ""), bool(getattr(net, "resolved", False)),
                bool(getattr(net, "gave_up", False)))

    def _learn_service(self, section):
        """Tvheadend: the PAT names the one service of the stream. Keep its ids
        on the channel, so the broadcast EIT finds it (Channel.epg_links)."""
        programs = [n for n, _pid in pat_programs(section_bytes(section)) if n]
        tsid = section.subtable_extension
        if programs:
            self._tvh_sid = programs[0]
        if programs and (self.channel.sid, self.channel.tsid) != (programs[0], tsid):
            self.channel.sid, self.channel.tsid = programs[0], tsid
            self.tsid = tsid
            self.emit("tsid", tsid)

    def _learn_service_type(self, section):
        """The SDT of the transport stream gives the channel's service type
        (lindvb.chansort.quality): the channel search with dvbv5-scan keeps none."""
        stype = sdt_service_type(section_bytes(section), self.channel.sid)
        if stype and stype != self.channel.service_type:
            self.channel.service_type = stype
            self.emit("service-type", stype)

    def _learn_stream_pids(self, section):
        """A channel the list knows only by its PMT PID makes LinDVB take the
        whole transponder (Channel.has_stream_pids): with its PMT, keep the
        stream PIDs on the channel, so the next tuning filters only them."""
        learnt = learn_stream_pids(self.channel, section_bytes(section))
        if learnt:
            self.emit("stream-pids", learnt)

    def _tvh_eit_key(self, table_id, sid):
        """Tvheadend: the store key of an EIT section of the stream, or None to drop it.

        The server can rewrite the service and transport stream ids of the
        stream (its pass profile does so with "Rewrite Service ID"), so many
        channels of one server send the same tsid:sid. Keyed by those ids, the
        guide of the first channel watched showed on all of them (issue 126).
        The present/following and schedule of the stream's own service are
        kept under the channel's own key (Channel.tvh_eit_key), the rest is
        dropped: its ids say nothing reliable about which channel it is."""
        actual = table_id == 0x4E or 0x50 <= table_id <= 0x5F
        if not actual or (self._tvh_sid is not None and sid != self._tvh_sid):
            return None
        return self.channel.tvh_eit_key

    def _push_direct(self, data):
        """Reader thread: hand a chunk of the DVR stream to the pipeline."""
        if not self.store.finished:
            self._src.emit("push-buffer", Gst.Buffer.new_wrapped(data))

    def _poll_direct(self):
        """Signal figures for the single-cable tuner (dvbsrc would post them),
        and the command again without a lock: another receiver on the cable may
        have sent at the same moment and the command got lost."""
        if self.store.finished:
            self._fe_stats.stop()
            return False
        st = directtune.dvb_stats(self._fe_stats.latest())
        self.stats = st
        self.emit("stats", st)
        waited = time.time() - self.started_at
        if not st.get("lock") and self._uc_tries < UNICABLE_TRIES and \
                waited >= UNICABLE_LOCK_WAIT * self._uc_tries:
            time.sleep(random.uniform(0.05, 0.3))
            try:
                self._direct.tune(self._uc, self.channel, self._lnb)
            except (OSError, ValueError):
                pass
            self._uc_tries += 1
        return True

    def _ca_probe(self, pad, info):
        """Streaming thread, on the src pad of the "descramble" element (between
        the source and tsparse): run the CA provider over every TS packet. A changed buffer goes on as a new
        buffer and the original is dropped: the probe's buffer cannot be written
        to from Python (PyGObject holds a reference of its own, so it is never
        writable and gst_buffer_fill() failed; the stream stayed scrambled)."""
        if self._ca_pushing:             # our own buffer, coming through again
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if buf is None:
            return Gst.PadProbeReturn.OK
        size = buf.get_size()
        if size < TS_PACKET:
            return Gst.PadProbeReturn.OK
        data = self._process_ts(bytearray(buf.extract_dup(0, size)))
        if data is None:
            return Gst.PadProbeReturn.OK
        if not data:                     # a stream filter dropped every packet
            return Gst.PadProbeReturn.DROP
        out = Gst.Buffer.new_wrapped(bytes(data))
        out.pts, out.dts, out.duration = buf.pts, buf.dts, buf.duration
        out.offset, out.offset_end = buf.offset, buf.offset_end
        try:
            out.set_flags(buf.get_flags())
        except (AttributeError, TypeError):
            pass
        self._ca_pushing = True
        try:
            pad.push(out)
        finally:
            self._ca_pushing = False
        return Gst.PadProbeReturn.DROP

    def _process_ts(self, data):
        """Descramble the packets in ``data`` (a bytearray) in place, then run
        the plugin stream filters over them. Returns ``None`` if nothing
        changed, else what goes on: ``data`` itself, or the packets the filters
        did not drop."""
        from .ca import TS_SYNC, pat_pmt_pid, ts_pid
        ca = self.ca
        filters = getattr(self, "_filters", ())
        n = len(data)
        pmt_pid = self._pmt_pid
        changed = False
        dropped = set()
        aligned = (n % TS_PACKET == 0 and data[0] == TS_SYNC)
        offsets = range(0, n - TS_PACKET + 1, TS_PACKET) if aligned else \
            self._sync_offsets(data)
        view = memoryview(data)
        for off in offsets:
            packet = view[off:off + TS_PACKET]
            if packet[0] != TS_SYNC:
                continue
            if ca is not None:
                if not pmt_pid and self._pat_asm is not None and ts_pid(packet) == 0:
                    for section in self._pat_asm.feed(packet):
                        found = pat_pmt_pid(section, self.channel.sid) if section else 0
                        if found:
                            pmt_pid = self._pmt_pid = found
                            ca.pmt_pid = found
                            self._pat_asm = None
                            break
                if pmt_pid and self._pmt_asm is not None and ts_pid(packet) == pmt_pid:
                    for section in self._pmt_asm.feed(packet):
                        if section and section[0] == 0x02:
                            ca.set_pmt(section)
                            self._pmt_asm = None
                            break
                if ca.process_packet(packet):
                    changed = True
            for flt in filters:
                result = flt.process(packet)
                if result is False:
                    dropped.add(off)
                    changed = True
                    break
                if result is True:
                    changed = True
        if not changed:
            return None
        if dropped:
            return b"".join(bytes(view[o:o + TS_PACKET]) for o in offsets
                            if o not in dropped and data[o] == TS_SYNC)
        return data

    @staticmethod
    def _sync_offsets(data):
        from .ca import TS_SYNC
        offs, i, n = [], data.find(TS_SYNC), len(data)
        while 0 <= i and i + TS_PACKET <= n:
            offs.append(i)
            i += TS_PACKET if data[i] == TS_SYNC else 1
        return offs

    @property
    def timeshift(self):
        """Can the live view pause and jump back in this capture's buffer?
        Not while the watched channel stays scrambled: nothing in the buffer
        could be shown."""
        return self.plan.full and not self.scrambled

    def watch_scrambling(self, channel):
        """Watch the tracks of *channel* (the one the live view plays, which
        can be another service of this transponder) for scrambling."""
        if getattr(self, "_scramble", None) is not None and \
                self._scramble.pids == scramblewatch.track_pids(channel):
            return
        self._scramble_channel = channel
        self._scramble = scramblewatch.ScrambleWatch(scramblewatch.track_pids(channel))
        if self.scrambled:
            self.scrambled = False
            self.emit("scrambled", False)

    def _scramble_probe(self, _pad, info):
        """Streaming thread, on tsparse's sink pad (after the descrambler)."""
        watch = self._scramble
        now = time.monotonic()
        if watch is None or not watch.due(now):
            return Gst.PadProbeReturn.OK
        buf = info.get_buffer()
        if buf is None or buf.get_size() < TS_PACKET:
            return Gst.PadProbeReturn.OK
        state = watch.feed(buf.extract_dup(0, buf.get_size()), now)
        if state is not None:
            GLib.idle_add(self._scramble_changed, watch, state)
        return Gst.PadProbeReturn.OK

    def _scramble_changed(self, watch, state):
        if watch is self._scramble and state != self.scrambled:
            self.scrambled = state
            name = getattr(self._scramble_channel, "name", "?")
            debuglog.write("Timeshift", f"{name}: the picture and sound stay scrambled, "
                                        "timeshift is off" if state else
                                        f"{name}: the picture and sound are clear again, "
                                        "timeshift is on")
            self.emit("scrambled", state)
        return False

    def set_live(self):
        """The live view joined a capture that so far only recorded: give it
        the full buffer of the RAM mode (the new size applies from the next
        segment; multifilesink reads both properties at each new file)."""
        if self.plan.full or timeshift.mode(self.settings) != "ram":
            return
        p = timeshift.plan(self.settings, live=True, reception=getattr(self, "reception", None))
        if not p.full or p.dir != self.plan.dir:
            return
        self.plan = p
        self._sink.set_property("max-file-size", p.segment_bytes)
        self._sink.set_property("max-files", p.max_files)
        self._start_time_limit()

    def stop(self):
        if getattr(self, "_trim_id", None):
            GLib.source_remove(self._trim_id)
            self._trim_id = None
        self._time_limit = None
        if self.ca is not None:
            self.ca.stop()
        self._end_tuning()
        self.pipeline.set_state(Gst.State.NULL)
        self._let_go()
        for ext in getattr(self, "_observers", []) + getattr(self, "_filters", []):
            ext.close()
        self._observers, self._filters = [], []
        self.store.finished = True
        if self._v5_fe:
            self._v5_fe.stop()
            self._v5_fe = False
        if self._direct is not None:
            self._direct.close()
        if self._tap is not None:
            self._tap.close()
        if self._satip is not None:
            self._satip.close()
        if self._hdhr is not None:
            self._hdhr.close()
            self._hdhr_status.close()
        if self._net is not None:
            self._net.close()

    def destroy(self):
        self.stop()
        self.store.cleanup()

    @property
    def cue_pids(self):
        """{subtitle rendition: PID} of the cues in the buffer (stage H)."""
        return getattr(self._net, "cue_pids", {}) if self.writes_cues else {}

    def _cue_pids_or_none(self):
        """cue_pids, or {} on a capture without a reader (yet)."""
        try:
            return self.cue_pids
        except AttributeError:
            return {}

    @property
    def cue_languages(self):
        """{subtitle rendition: language} of the cues in the buffer."""
        return getattr(self._net, "cue_languages", {}) if self.writes_cues else {}

    @property
    def writes_cues(self):
        """The reader writes subtitle cues into the buffer, or is about to
        (an HLS channel whose playlist it is still reading for them)."""
        reader = getattr(self._net, "reader", None) if self.subtitles else None
        return getattr(reader, "cues", None) is not None

    def byte_rate(self):
        _, end = self.store.bounds()
        dt = max(1.0, time.time() - self.started_at)
        return max(1.0, end / dt) if end else 1_000_000.0

    def _frontend_stats(self, s):
        """The figures of a dvb-frontend-stats message of dvbsrc, or None to skip it.

        While it waits for a lock, dvbsrc posts one every few milliseconds;
        they are passed on at most every STATS_INTERVAL seconds, and at once
        when the lock comes or goes. Drivers that only fill the DVB API v5
        statistics (Sony CXD28xx of Digital Devices cards, ...) answer dvbsrc's
        old FE_READ_SIGNAL_STRENGTH & co. with ENOTSUPP (error 524): dvbsrc
        then posts whatever was on its stack, so signal, SNR, BER and UNC are
        read here from the v5 statistics instead."""
        st = {k: s.get_value(k) for k in ("signal", "snr", "ber", "unc", "lock", "status")
              if s.has_field(k)}
        now = time.monotonic()
        lock = st.get("lock")
        if lock == self._stats_lock and now - self._stats_at < STATS_INTERVAL:
            return None
        self._stats_at, self._stats_lock = now, lock
        v5 = self._v5_stats()
        if v5 is not None:
            refused = self._v3_refused
            for k in refused:
                st.pop(k, None)
            # signal and SNR from v5 whenever the driver gives them there: it
            # names their scale (dB or relative), where dvbsrc's v3 values come
            # in steps of the driver's choosing (0.1 dB on the M88DS3103)
            take = set(refused) | set(v5.get("scaled", ())) | {"post_ber"}
            st.update((k, v5[k]) for k in take if k in v5)
            st["scaled"] = v5.get("scaled", ())
        return st

    def _v5_stats(self):
        """The frontend's DVB API v5 statistics (lindvb.directtune.dvb_stats),
        None until they are read or when the frontend cannot be opened.

        Signal and SNR come from them when the driver gives them there, and so
        do the figures whose old v3 ioctl it refuses (self._v3_refused, checked
        once per capture). A thread checks and reads the frontend
        (lindvb.feasync.Poller): this runs in the main loop, and a frontend
        ioctl can wait up to a minute while the driver tunes (issue #378).
        Until the first figures are read, dvbsrc's own are used."""
        if self._v5_fe is None:
            from .festats import Frontend
            fe = Frontend(self.adapter, self.frontend)
            if not fe.available:
                fe.close()
                self._v5_fe = False
                return None
            checked = []

            def read():
                if not checked:
                    refused = fe.v3_refused()
                    checked.append(refused)
                    if refused:
                        debuglog.write("Capture", f"adapter{self.adapter}/frontend{self.frontend}: "
                                                  f"no DVB API v3 {', '.join(sorted(refused))}, "
                                                  "reading the v5 statistics for them")
                return {"refused": checked[0], "v5": directtune.dvb_stats(fe.read())}
            self._v5_fe = fe.poller(STATS_INTERVAL, read)
        poller = self._v5_fe
        if not poller or poller.updated is None:
            return None
        got = poller.latest()
        if not got:
            return None
        self._v3_refused = got["refused"]
        return got["v5"]

    def _on_message(self, bus, msg):
        t = msg.type
        if t == Gst.MessageType.ELEMENT:
            s = msg.get_structure()
            if s and s.get_name() == "dvb-frontend-stats":
                st = self._frontend_stats(s)
                if st is not None:
                    self.stats = st
                    self.emit("stats", st)
            elif GstMpegts is not None:
                section = GstMpegts.message_parse_mpegts_section(msg)
                if section is not None:
                    if section.section_type == GstMpegts.SectionType.PAT and \
                            self._tvh is not None:
                        self._learn_service(section)
                    elif section.section_type == GstMpegts.SectionType.PAT and \
                            section.subtable_extension and \
                            section.subtable_extension != self.tsid:
                        # a channel without a transport stream id, or with a wrong
                        # one (dvbv5-scan wrote the network's first transponder's
                        # for every channel): the PAT tells the real one
                        self.tsid = section.subtable_extension
                        self.emit("tsid", self.tsid)
                    elif section.section_type == GstMpegts.SectionType.SDT and \
                            section.table_id == 0x42:
                        self._learn_service_type(section)
                    elif section.section_type == GstMpegts.SectionType.PMT:
                        self._learn_stream_pids(section)
                    elif section.table_id in (0x40, 0x41) and self._tvh is None:
                        self.emit("nit", section_bytes(section))
                    if self._atsc is not None:
                        for key, events in self._atsc.feed(section, GstMpegts):
                            self.emit("eit", key, events)
                        return
                    # the DVB EIT comes from self.eit, not from these messages
        elif t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            self.emit("error", f"{err.message}")


class IPTVRecorder:
    """Record an internet stream by remuxing it to MPEG-TS."""

    def __init__(self, url, path):
        self.pipeline = Gst.Pipeline.new("iptvrec")
        self.src = Gst.ElementFactory.make("urisourcebin")
        self.src.set_property("uri", url)
        from .tvheadend import set_login
        from . import network
        self.src.connect("source-setup", lambda _b, el: (network.setup_source(el), set_login(el, url)))
        self.parse = Gst.ElementFactory.make("parsebin")
        self.mux = Gst.ElementFactory.make("mpegtsmux")
        sink = Gst.ElementFactory.make("filesink")
        sink.set_property("location", str(path))
        for e in (self.src, self.parse, self.mux, sink):
            self.pipeline.add(e)
        self.mux.link(sink)
        self.src.connect("pad-added", lambda _e, pad: pad.link(self.parse.get_static_pad("sink")))
        self.parse.connect("pad-added", self._parsed_pad)

    def _parsed_pad(self, _e, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        name = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
        if name == "video/mpegts":
            return
        q = Gst.ElementFactory.make("queue")
        self.pipeline.add(q)
        q.sync_state_with_parent()
        pad.link(q.get_static_pad("sink"))
        mpad = self.mux.request_pad_simple("sink_%d")
        if mpad is not None:
            q.get_static_pad("src").link(mpad)

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop(self):
        self.pipeline.send_event(Gst.Event.new_eos())
        GLib.timeout_add_seconds(2, lambda: self.pipeline.set_state(Gst.State.NULL) and False)


ANALYSIS = tunerprofiles.ANALYSIS   # TunerManager user of a channel analysis


def free_tuners(manager):
    """Adapters a channel analysis could tune without taking one from anybody."""
    test = bool(os.environ.get("LINDVB_TEST_TS"))
    out = []
    profiles = manager.profiles() if hasattr(manager, "profiles") else \
        tunerprofiles.active_profiles(manager.settings)
    for p in profiles:
        a = p["adapter"]
        if a not in manager.captures and a not in out and \
                (test or tunerprofiles.is_network(p) or os.path.exists(f"/dev/dvb/adapter{a}")):
            out.append(a)
    return out


class TunerManager(GObject.Object):
    """Hands out Captures on the user's tuners (see lindvb.tunerprofiles).

    One tuner serves live viewing and recordings of the same channel, and of
    other channels on the same transponder.
    """

    __gsignals__ = {
        # emitted when the live view must give up its tuner for a recording
        "preempt-live": (GObject.SignalFlags.RUN_LAST, None, ()),
        # a channel analysis on a tuner of its own gave it up (the Capture)
        "preempt-analysis": (GObject.SignalFlags.RUN_LAST, None, (object,)),
    }

    def __init__(self, settings, ca_factory=None, probe=None, plugins=None):
        super().__init__()
        self.settings = settings
        # Called with no arguments to build a fresh CA provider for an
        # encrypted channel, or None for no descrambling.
        self.ca_factory = ca_factory
        # the PluginManager: plugin stream observers and filters for each capture
        self.plugins = plugins
        self.captures = {}           # adapter -> Capture
        self._probe = probe or tunerprofiles.probe_delivery_systems
        self._systems = {}           # (adapter, frontend, device node) -> delivery systems
        # the tuners chosen in the preferences are kept by where they are
        # connected: Linux may number the adapters in another order after a restart
        try:
            if tunerprofiles.remember_ports(settings, detect=self._detect):
                debuglog.write("Tuner", "tuner ports: " + ", ".join(
                    f"adapter {p['adapter']}.{p.get('frontend', 0)} at {p['port']}"
                    for p in settings.get("tuners") or [] if p.get("port")))
                if hasattr(settings, "save"):
                    settings.save()
        except OSError:
            pass
        # buffers a crashed or killed LinDVB left (on the disk gigabytes, in
        # RAM they would stay until a reboot)
        for folder, size in timeshift.cleanup_stale(settings):
            debuglog.write("Tuner", f"removed a left over timeshift buffer: {folder} "
                                    f"({size // timeshift.MB} MB)")

    def _plugin_args(self):
        """The plugins argument of a new Capture (left out without plugins)."""
        return {"plugins": self.plugins} if self.plugins is not None else {}

    def _systems_for(self, adapter, frontend):
        # the device node is made anew when a stick is plugged in, so another
        # stick at the same adapter number is asked again
        try:
            st = os.stat(f"/dev/dvb/adapter{adapter}/frontend{frontend}")
            node = (st.st_ino, st.st_ctime_ns)
        except OSError:
            node = None
        key = (adapter, frontend, node)
        if key not in self._systems:
            self._systems[key] = self._probe(adapter, frontend)
        return self._systems[key]

    def profiles(self):
        """The enabled tuners, in the order they are used."""
        return tunerprofiles.active_profiles(self.settings, self._systems_for, self._detect)

    def _detect(self):
        return [tunerprofiles.new_profile(a, f, name) for a, f, name in self._find()]

    @staticmethod
    def _find():
        from .scan import find_adapters
        return find_adapters()

    def _needs_own_descrambler(self, channel):
        return (channel.encrypted and self.ca_factory is not None and
                self.settings.get("ca_provider", "none") not in ("none", ""))

    @staticmethod
    def _connected(profile):
        """True if the tuner is there now. Network tuners count as connected:
        only tuning them shows whether the server answers."""
        return tunerprofiles.is_network(profile) or bool(os.environ.get("LINDVB_TEST_TS")) or \
            os.path.exists(f"/dev/dvb/adapter{profile['adapter']}/"
                           f"frontend{int(profile.get('frontend', 0) or 0)}")

    def connected_profiles(self):
        """profiles() without the tuners that are not plugged in or that
        Linux has not recognised."""
        return [p for p in self.profiles() if self._connected(p)]

    def why_unreachable(self, channel, profiles=None):
        """Why the live view cannot switch to *channel* now: "" (it can),
        "missing" (no connected tuner receives its kind of channel) or "busy"
        (recordings hold the tuners that do, on other transponders).

        Internet and Tvheadend channels need no tuner here. The live view and
        a channel analysis give their tuner up, so they keep nothing busy.
        *profiles*: connected_profiles(), when it is known already."""
        if delivery.family(channel.delsys) == "ip" or channel.tvh_server:
            return ""
        profiles = self.connected_profiles() if profiles is None else profiles
        try:
            tunerprofiles.choose(channel, "live", profiles, self.captures, self.settings,
                                 can_share=not self._needs_own_descrambler(channel))
        except tunerprofiles.NoTuner:
            return "busy" if any(tunerprofiles.supports(p, channel.delsys)
                                 for p in profiles) else "missing"
        return ""

    def reach_state(self, profiles):
        """What why_unreachable() depends on besides the channel, to compare:
        while it stays the same, so do the answers."""
        return (repr(profiles), self.settings.get("ca_provider", "none"),
                tuple(self.settings.get(k) for k in ("lnb_lof1", "lnb_lof2", "lnb_slof")),
                # a tuner only the live view or an analysis uses is given up
                # for another channel, so zapping alone changes nothing
                tuple((a, tuple(sorted(getattr(cap, "channels", None) or (cap.channel.key,))))
                      for a, cap in sorted(self.captures.items())
                      if set(cap.users) - {"live", ANALYSIS}))

    def _choice_profiles(self, channel):
        """The tuners to choose from for *channel*: the connected ones, or all
        when none of these receives it (tuning then reports the error)."""
        profiles = self.profiles()
        there = [p for p in profiles if self._connected(p)]
        return there if any(tunerprofiles.supports(p, channel.delsys) for p in there) \
            else profiles

    def acquire(self, channel, user):
        debuglog.write("Tuner", f"acquire for {user}: {debuglog.describe_channel(channel)}")
        try:
            cap = self._acquire(channel, user)
        except Exception as e:
            debuglog.write("Tuner", f"no tuner for {user}: {e}")
            raise
        if debuglog.enabled() and not getattr(cap, "_debug_traced", False):
            cap._debug_traced = True
            a = cap.adapter
            cap.connect("error", lambda _c, m: debuglog.write("Tuner", f"adapter {a} error: {m}"))
            cap.connect("connection", lambda _c, kind, m: debuglog.write(
                "Tuner", f"adapter {a} connection {kind}: {m}"))
        debuglog.write("Tuner", f"{user} uses adapter {cap.adapter} "
                                f"({getattr(cap, 'source_label', '') or '?'}), "
                                f"users now {sorted(cap.users)}")
        return cap

    def _acquire(self, channel, user):
        if channel.tvh_server:
            return self._acquire_tvheadend(channel, user)
        if channel.is_iptv:
            return self._acquire_stream(channel, user)
        try:
            how = tunerprofiles.choose(channel, user, self._choice_profiles(channel),
                                       self.captures,
                                       self.settings,
                                       can_share=not self._needs_own_descrambler(channel))
        except tunerprofiles.NoTuner as e:
            raise RuntimeError(str(e)) from None
        if how[0] in ("join", "share"):
            cap = how[1]
            if how[0] == "share":
                cap.add_channel(channel)
            cap.users.add(user)
            if user == "live":
                cap.set_live()
            return cap
        _tune, profile, preempt = how
        if preempt is not None:
            if preempt.users == {ANALYSIS}:
                self.emit("preempt-analysis", preempt)
                gone = ANALYSIS
            else:
                if user != "live":
                    self.emit("preempt-live")
                gone = "live"
            if preempt.adapter in self.captures:
                self.release(preempt, gone)
        provider = None
        if channel.encrypted and self.ca_factory is not None:
            try:
                provider = self.ca_factory()
            except Exception:
                provider = None
        a = profile["adapter"]
        cap = Capture(channel, a, int(profile.get("frontend", 0) or 0), self.settings, provider,
                      tuner=profile, live=user == "live", **self._plugin_args())
        cap.users.add(user)
        self.captures[a] = cap
        cap.start()
        return cap

    def _acquire_tvheadend(self, channel, user):
        """A Tvheadend channel: one stream (capture) per channel, shared by the
        live view and recordings of that channel. The server decides whether
        it has a tuner free; it refuses the stream otherwise."""
        for cap in self.captures.values():
            if tvheadend.is_tvheadend(cap.tuner) and cap.channel.key == channel.key:
                cap.users.add(user)
                if user == "live":
                    cap.set_live()
                return cap
        a = tvheadend.free_adapter(self.captures)
        cap = Capture(channel, a, 0, self.settings, tuner=tvheadend.stream_profile(a, channel),
                      live=user == "live", **self._plugin_args())
        cap.users.add(user)
        self.captures[a] = cap
        cap.start()
        return cap

    def _acquire_stream(self, channel, user):
        """An internet channel read into a capture (lindvb.ipstream): one
        capture per channel, shared by the live view and its recordings."""
        for cap in self.captures.values():
            if ipstream.is_stream(cap.tuner) and cap.channel.key == channel.key:
                cap.users.add(user)
                if user == "live":
                    cap.set_live()
                return cap
        a = ipstream.free_adapter(self.captures)
        cap = Capture(channel, a, 0, self.settings, tuner=ipstream.stream_profile(a, channel),
                      live=user == "live", **self._plugin_args())
        cap.users.add(user)
        self.captures[a] = cap
        cap.start()
        return cap

    def release(self, cap, user):
        debuglog.write("Tuner", f"{user} releases adapter {cap.adapter}, "
                                f"left: {sorted(set(cap.users) - {user}) or 'none'}")
        cap.users.discard(user)
        if not cap.users:
            self.captures.pop(cap.adapter, None)
            cap.destroy()

    def shutdown(self):
        for cap in list(self.captures.values()):
            try:
                cap.destroy()
            except Exception as e:
                # the buffer goes in any case: it can take gigabytes of the disk
                debuglog.write("Tuner", f"adapter {cap.adapter} did not stop cleanly: {e}")
                cap.store.cleanup()
        self.captures.clear()


def check_dvb_tools():
    """Report which optional Linux DVB components are present."""
    return {
        "dvbsrc": Gst.ElementFactory.find("dvbsrc") is not None,
        "teletextdec": Gst.ElementFactory.find("teletextdec") is not None,
        "gtk4paintablesink": Gst.ElementFactory.find("gtk4paintablesink") is not None,
        "dvbv5-scan": shutil.which("dvbv5-scan") is not None,
        "devices": os.path.isdir("/dev/dvb"),
    }
