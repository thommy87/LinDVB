# SPDX-License-Identifier: GPL-2.0-or-later
"""Read the network information tables after a channel search.

dvbv5-scan keeps no programme numbers (it reads the logical channel
descriptor only from the network loop, where networks do not send it), so
after the search LinDVB listens to the NIT on the frequencies found
(lindvb.netinfo). A frequency whose transport stream a NIT already named is
skipped, so a network with one NIT for all its multiplexes costs one
frequency. Runs on a thread of its own; nothing here touches GTK.
"""

import threading
import time

from .ca import SectionAssembler, ts_pid

NIT_PID = 0x10
TS = 188


def frequencies(channels):
    """One channel per frequency (the first), in the order found."""
    seen, out = set(), []
    for c in channels:
        if c.frequency and (c.frequency, c.stream_id) not in seen:
            seen.add((c.frequency, c.stream_id))
            out.append(c)
    return out


class _Collector:
    """The NIT sections of one frequency: done once every section of the
    actual NIT came (or none comes)."""

    def __init__(self):
        self.asm = SectionAssembler()
        self.sections = []
        self._got = set()
        self._last = None

    def feed(self, data):
        for off in range(0, len(data) - TS + 1, TS):
            pkt = data[off:off + TS]
            if pkt[0] != 0x47 or ts_pid(pkt) != NIT_PID:
                continue
            for sec in self.asm.feed(pkt):
                if len(sec) > 8 and sec[0] in (0x40, 0x41):
                    self.sections.append(bytes(sec))
                    if sec[0] == 0x40:
                        self._got.add(sec[6])
                        self._last = sec[7]

    @property
    def complete(self):
        return self._last is not None and len(self._got) > self._last


def read(channels, settings, adapter, frontend, info, timeout=12.0, log=print,
         cancelled=lambda: False):
    """Tune each frequency of *channels* (with GStreamer's dvbsrc) and feed the
    NIT sections into *info* (lindvb.netinfo.NetInfo). Returns the number of
    frequencies listened to."""
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    from .tuner import dvbsrc_properties
    Gst.init(None)
    done = 0
    for c in frequencies(channels):
        if cancelled():
            break
        if c.onid and c.tsid and info.covers(c.onid, c.tsid):
            continue
        props = dvbsrc_properties(c, settings, adapter, frontend)
        props["pids"] = str(NIT_PID)
        src = Gst.ElementFactory.make("dvbsrc")
        sink = Gst.ElementFactory.make("appsink")
        if src is None or sink is None:
            log("NIT: dvbsrc is missing")
            return done
        for k, v in props.items():
            Gst.util_set_object_arg(src, k, str(v))
        sink.set_property("sync", False)
        sink.set_property("max-buffers", 64)
        sink.set_property("drop", True)
        pipe = Gst.Pipeline.new("nitprobe")
        pipe.add(src)
        pipe.add(sink)
        src.link(sink)
        col = _Collector()
        try:
            if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                log(f"NIT: {c.frequency // 1000} MHz could not be tuned")
                continue
            end = time.monotonic() + timeout
            while time.monotonic() < end and not col.complete and not cancelled():
                sample = sink.emit("try-pull-sample", 200 * Gst.MSECOND)
                if sample is None:
                    continue
                buf = sample.get_buffer()
                ok, m = buf.map(Gst.MapFlags.READ)
                if ok:
                    col.feed(bytes(m.data))
                    buf.unmap(m)
        finally:
            _stop(pipe, Gst)
        for sec in col.sections:
            info.feed(sec)
        done += 1
        log(f"NIT: {c.frequency // 1000} MHz, {len(col.sections)} sections")
    return done


def _stop(pipe, Gst):
    """Stop the pipeline without waiting forever for a stuck frontend."""
    t = threading.Thread(target=pipe.set_state, args=(Gst.State.NULL,), daemon=True)
    t.start()
    t.join(5)
