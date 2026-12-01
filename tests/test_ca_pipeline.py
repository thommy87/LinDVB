"""Descrambling in a real GStreamer pipeline (filesrc -> identity -> tsparse ->
multifilesink, as in a capture). The CA probe used to write into the probe's
buffer with buf.fill(); from Python that buffer is never writable, GStreamer
refused ("gst_buffer_fill: assertion 'gst_buffer_is_writable (buffer)'
failed") and the stream stayed scrambled. And the probe sat behind tsparse,
which drops scrambled packets of the services in the PMT. Needs GStreamer with tsparse
(gst-plugins-bad), skipped otherwise. No CA hardware or softcam: a stand-in
provider "descrambles" by clearing the scrambling bits and inverting the
payload."""

import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst  # noqa: E402
except (ValueError, ImportError):
    pytest.skip("GStreamer missing", allow_module_level=True)
Gst.init(None)
if Gst.ElementFactory.find("tsparse") is None:
    pytest.skip("tsparse (gst-plugins-bad) missing", allow_module_level=True)

from lindvb.tuner import Capture  # noqa: E402

def _payload_start(packet):
    """Offset of the payload in a TS packet (after the adaptation field)."""
    if packet[3] & 0x20:
        return 5 + packet[4]
    return 4


def _invert(packet):
    for i in range(_payload_start(packet), 188):
        packet[i] ^= 0xFF


def _clear_stream(path):
    """A real transport stream (MP3 audio, mpegtsmux): PAT, PMT, PCR, PES."""
    p = Gst.parse_launch(
        "audiotestsrc num-buffers=200 ! audioconvert ! lamemp3enc ! mpegaudioparse ! "
        f"mpegtsmux ! filesink location={path}")
    p.set_state(Gst.State.PLAYING)
    msg = p.get_bus().timed_pop_filtered(10 * Gst.SECOND,
                                         Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS
    return path.read_bytes()


def _audio_pid(data):
    """The PID with the most packets that carry a payload, besides PAT/PMT."""
    counts = {}
    for off in range(0, len(data) - 187, 188):
        pid = ((data[off + 1] & 0x1F) << 8) | data[off + 2]
        if pid > 0x20 and data[off + 3] & 0x10:
            counts[pid] = counts.get(pid, 0) + 1
    return max(counts, key=counts.get)


def _scramble(data, pid):
    """Mark the packets of *pid* as scrambled (even key) and invert their payload."""
    out = bytearray(data)
    n = 0
    for off in range(0, len(out) - 187, 188):
        packet = memoryview(out)[off:off + 188]
        if ((packet[1] & 0x1F) << 8) | packet[2] == pid and packet[3] & 0x10 \
                and _payload_start(packet) < 188:
            packet[3] |= 0x80
            _invert(packet)
            n += 1
    return bytes(out), n


class FakeCA:
    """Clears the scrambling bits and inverts the payload back."""
    packets = 0

    def process_packet(self, packet):
        if not packet[3] & 0xC0:
            return False
        self.packets += 1
        packet[3] &= 0x3F
        _invert(packet)
        return True


def _stand_in():
    """The parts of a Capture that its CA probe uses."""
    c = types.SimpleNamespace(ca=FakeCA(), _pmt_pid=0x1fff, _pat_asm=None, _pmt_asm=None,
                              channel=types.SimpleNamespace(sid=1), _ca_pushing=False)
    c._process_ts = types.MethodType(Capture._process_ts, c)
    c._sync_offsets = Capture._sync_offsets
    c._ca_probe = types.MethodType(Capture._ca_probe, c)
    return c


def _run(tmp_path, data):
    src_file = tmp_path / "in.ts"
    src_file.write_bytes(data)
    pipe = Gst.Pipeline.new("t")
    src = Gst.ElementFactory.make("filesrc")
    src.set_property("location", str(src_file))
    src.set_property("blocksize", 188 * 7)
    parse = Gst.ElementFactory.make("tsparse")
    Gst.util_set_object_arg(parse, "set-timestamps", "true")
    # dvbsrc and appsrc push; filesrc would let tsparse pull, so a queue
    queue = Gst.ElementFactory.make("queue")
    descr = Gst.ElementFactory.make("identity", "descramble")
    sink = Gst.ElementFactory.make("multifilesink")
    sink.set_property("location", str(tmp_path / "seg%05d.ts"))
    for e in (src, queue, descr, parse, sink):
        pipe.add(e)
    src.link(queue)
    queue.link(descr)
    descr.link(parse)
    parse.link(sink)
    cap = _stand_in()
    descr.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, cap._ca_probe)
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(10 * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    assert msg is not None and msg.type == Gst.MessageType.EOS
    out = b"".join(p.read_bytes() for p in sorted(tmp_path.glob("seg*.ts")))
    return cap, out


def test_stream_is_written_descrambled(tmp_path):
    clear = _clear_stream(tmp_path / "clear.ts")
    scrambled, n = _scramble(clear, _audio_pid(clear))
    assert n > 50 and scrambled != clear
    cap, out = _run(tmp_path, scrambled)
    assert cap.ca.packets == n          # every packet once, not again when pushed on
    assert out == clear


def test_tsparse_drops_scrambled_packets(tmp_path):
    """Why the probe sits in front of tsparse: behind it, the scrambled
    packets were already gone."""
    clear = _clear_stream(tmp_path / "clear.ts")
    pid = _audio_pid(clear)
    scrambled, _n = _scramble(clear, pid)
    (tmp_path / "in.ts").write_bytes(scrambled)
    p = Gst.parse_launch(f"filesrc location={tmp_path}/in.ts ! tsparse ! "
                         f"filesink location={tmp_path}/out.ts")
    p.set_state(Gst.State.PLAYING)
    p.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    assert _audio_pid(clear) not in _pids((tmp_path / "out.ts").read_bytes())


def _pids(data):
    return {((data[o + 1] & 0x1F) << 8) | data[o + 2] for o in range(0, len(data) - 187, 188)}
