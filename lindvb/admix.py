# SPDX-License-Identifier: GPL-2.0-or-later
"""Audio description mixed by the receiver (concept section 11, extension of
sections 2 and 4).

In the UK, Ireland, the Nordic countries, Australia and New Zealand the
audio description track is often the narration alone (supplementary audio
descriptor, mix_type 0). The receiver plays it together with the main sound
and turns the main sound down while the narrator speaks, as the broadcaster
says in an AD descriptor in the PES header of the narration (TS 101 154
annex E: "DTGAD", then a revision byte, the fade byte and the pan byte).

The player keeps playing the main sound as before. :class:`AdMix` plays the
narration in a small pipeline of its own beside it, from the same timeshift
buffer and on the same clock, so the two stay in step; the sound server
mixes them. The fades go to the player (:meth:`AdMix.gain_at`), which turns
its main sound down. Nothing of this runs unless the narration is chosen
with the setting on; passthrough of the main sound switches it off.

The parts without GStreamer (:func:`ad_descriptor`, :func:`fade_gain`,
:func:`main_for`, :class:`Fades`) are tested on their own."""

import threading
from collections import deque

TS_PACKET = 188
AD_TAG = b"DTGAD"
FADE_STEP_DB = 0.3               # the fade byte counts in 0.3 dB steps; 0xFF: silent
FADES_KEPT = 256                 # fades remembered (a few seconds of narration)


def fade_gain(fade):
    """The gain (0..1) the main sound gets for an AD fade byte."""
    if fade >= 0xFF:
        return 0.0
    return 10 ** (-FADE_STEP_DB * fade / 20)


def ad_descriptor(private):
    """(fade byte, pan byte) of the AD descriptor in the 16 bytes of
    PES_private_data, or None when there is none."""
    i = bytes(private).find(AD_TAG)
    if i < 0 or i + len(AD_TAG) + 3 > len(private):
        return None
    k = i + len(AD_TAG) + 1                      # after the revision byte
    return private[k], private[k + 1]


def pes_private_data(pes):
    """The 16 bytes of PES_private_data of a PES header, or None."""
    if len(pes) < 9 or pes[:3] != b"\0\0\1" or not pes[7] & 0x01:
        return None                              # no PES extension
    k = 9
    flags = pes[7]
    if flags & 0x80:
        k += 5                                   # PTS
    if flags & 0xC0 == 0xC0:
        k += 5                                   # DTS
    if flags & 0x20:
        k += 6                                   # ESCR
    if flags & 0x10:
        k += 3                                   # ES rate
    if flags & 0x08:
        k += 1                                   # trick mode
    if flags & 0x04:
        k += 1                                   # additional copy info
    if flags & 0x02:
        k += 2                                   # previous PES CRC
    if k >= len(pes) or not pes[k] & 0x80:
        return None                              # no PES_private_data
    return bytes(pes[k + 1:k + 17]) if len(pes) >= k + 17 else None


def main_for(tracks, narration):
    """The index of the main sound to play under the narration *narration*
    (an index into *tracks*, lindvb.media_info.AudioTrack): the one in its
    language that describes nothing, else the first that describes nothing."""
    lang = tracks[narration].language
    plain = [i for i, t in enumerate(tracks) if not t.description and i != narration]
    same = [i for i in plain if lang and tracks[i].language == lang]
    return (same or plain or [None])[0]


class Fades:
    """The fades of the narration in the order they come, each at the
    running time (ns) of the narration buffer that brought it. Bounded."""

    def __init__(self):
        self._lock = threading.Lock()
        self._list = deque(maxlen=FADES_KEPT)
        self.pending = deque(maxlen=FADES_KEPT)  # read in the PES headers, not yet timed

    def at(self, running_time, gain):
        with self._lock:
            self._list.append((running_time, gain))

    def gain_at(self, running_time):
        """The gain for the main sound at *running_time*: the last fade due
        then; 1.0 before the first."""
        with self._lock:
            g = 1.0
            for t, gain in self._list:
                if t > running_time:
                    break
                g = gain
            return g

    def clear(self):
        with self._lock:
            self._list.clear()
        self.pending.clear()


class PesHeaders:
    """Finds the PES headers of one PID in transport stream bytes and hands
    on their AD fades (streaming thread)."""

    def __init__(self, pid, on_fade):
        self.pid = pid
        self._on_fade = on_fade
        self._rest = b""

    def feed(self, data):
        data = self._rest + bytes(data)
        i, n = data.find(b"\x47"), len(data)
        while 0 <= i and i + TS_PACKET <= n:
            if data[i] != 0x47:
                i = data.find(b"\x47", i + 1)
                continue
            if data[i + 1] & 0x40 and ((data[i + 1] & 0x1F) << 8 | data[i + 2]) == self.pid:
                start = 4 + (1 + data[i + 4] if data[i + 3] & 0x20 else 0)
                if data[i + 3] & 0x10 and start < TS_PACKET:
                    private = pes_private_data(data[i + start:i + TS_PACKET])
                    ad = ad_descriptor(private) if private else None
                    self._on_fade(fade_gain(ad[0]) if ad else None)
            i += TS_PACKET
        self._rest = data[i:] if i >= 0 else b""


class AdMix:
    """Plays the narration on PID *pid* of service *sid* beside the main
    pipeline *main*, from the bytes *make_feeder(appsrc)* pushes (the same
    buffer, from the same place). *sink*: the audio sink element name."""

    def __init__(self, main, sid, pid, make_feeder, sink="autoaudiosink"):
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        self.Gst = Gst
        self.main, self.sid, self.pid = main, sid, pid
        self.fades = Fades()
        self._headers = PesHeaders(pid, self.fades.pending.append)
        self.pipeline = pl = Gst.Pipeline.new("admix")
        src = Gst.ElementFactory.make("appsrc")
        src.set_property("caps", Gst.Caps.from_string(
            "video/mpegts,systemstream=(boolean)true,packetsize=(int)188"))
        Gst.util_set_object_arg(src, "stream-type", "stream")
        src.set_property("format", Gst.Format.BYTES)
        src.set_property("block", True)
        src.set_property("max-bytes", TS_PACKET * 512 * 4)
        demux = Gst.ElementFactory.make("tsdemux")
        if sid:
            demux.set_property("program-number", sid)
        self._tail = [Gst.ElementFactory.make(n) for n in
                      ("queue", "decodebin", "audioconvert", "audioresample", sink)]
        if None in self._tail or demux is None:
            raise RuntimeError("GStreamer elements for the audio description are missing")
        for e in (src, demux, *self._tail):
            pl.add(e)
        src.link(demux)
        self._tail[2].link(self._tail[3])
        self._tail[3].link(self._tail[4])
        self._tail[0].link(self._tail[1])
        self._tail[1].connect("pad-added", self._decoded)
        demux.connect("pad-added", self._demuxed)
        demux.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self._ts)
        self.feeder = make_feeder(src)
        self.linked = False

    # -- streaming threads ------------------------------------------------------------

    def _ts(self, _pad, info):
        try:
            buf = info.get_buffer()
            ok, m = buf.map(self.Gst.MapFlags.READ)
            if ok:
                data = bytes(m.data)
                buf.unmap(m)
                self._headers.feed(data)
        except Exception:  # noqa: BLE001 - a fade lost must never cost the sound
            pass
        return self.Gst.PadProbeReturn.OK

    def _demuxed(self, _demux, pad):
        name = pad.get_name()
        if not name.startswith("audio") or self.linked:
            return
        try:
            pid = int(name.rsplit("_", 1)[-1], 16)
        except ValueError:
            return
        if pid != self.pid:
            return
        if pad.link(self._tail[0].get_static_pad("sink")) == self.Gst.PadLinkReturn.OK:
            self.linked = True
            pad.add_probe(self.Gst.PadProbeType.BUFFER, self._narration)

    def _narration(self, pad, info):
        """A PES of the narration leaves tsdemux: its fade is due at its time."""
        try:
            gain = self.fades.pending.popleft() if self.fades.pending else None
            buf = info.get_buffer()
            seg = pad.get_sticky_event(self.Gst.EventType.SEGMENT, 0)
            if gain is not None and seg is not None and buf.pts != self.Gst.CLOCK_TIME_NONE:
                t = seg.parse_segment().to_running_time(self.Gst.Format.TIME, buf.pts)
                if t != self.Gst.CLOCK_TIME_NONE:
                    self.fades.at(t, gain)
        except Exception:  # noqa: BLE001
            pass
        return self.Gst.PadProbeReturn.OK

    def _decoded(self, _dec, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        if caps and caps.get_size() and caps.get_structure(0).get_name().startswith("audio/"):
            pad.link(self._tail[2].get_static_pad("sink"))

    # -- main loop --------------------------------------------------------------------

    def start(self):
        """Play in step with the main pipeline (its clock and base time)."""
        self._follow()
        self.feeder.start()
        self.pipeline.set_state(self.Gst.State.PLAYING)

    def _follow(self):
        clock = self.main.get_clock()
        if clock is not None:
            self.pipeline.use_clock(clock)
        self.pipeline.set_start_time(self.Gst.CLOCK_TIME_NONE)
        self.pipeline.set_base_time(self.main.get_base_time())

    def pause(self):
        self.pipeline.set_state(self.Gst.State.PAUSED)

    def resume(self):
        """The main pipeline plays again (with a new base time)."""
        self._follow()
        self.pipeline.set_state(self.Gst.State.PLAYING)

    def gain_at(self, running_time):
        return self.fades.gain_at(running_time)

    def stop(self):
        feeder, self.feeder = self.feeder, None
        if feeder is not None:
            feeder.stop()
        from .pipestop import stop_pipeline
        pl, self.pipeline = self.pipeline, None
        if pl is not None:
            stop_pipeline(pl, what="audio description pipeline")
        self.fades.clear()
