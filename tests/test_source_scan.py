"""The OSD names the scan the broadcaster sends (576i), not the one at the sink."""

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from lindvb.player import source_scan  # noqa: E402
from lindvb.media_info import video_class  # noqa: E402

Gst.init(None)


def test_source_scan_reads_raw_caps():
    caps = Gst.Caps.from_string(
        "video/x-raw,format=I420,width=720,height=576,interlace-mode=interleaved,"
        "field-order=top-field-first")
    assert source_scan(caps) == {"interlace-mode": "interleaved",
                                 "field-order": "top-field-first"}
    assert source_scan(Gst.Caps.from_string("video/x-raw,width=720,height=576")) == {}
    assert source_scan(Gst.Caps.from_string("video/mpeg,mpegversion=2")) == {}
    assert source_scan(None) == {}


def test_scan_in_front_of_the_deinterlacer_stays_interlaced():
    if Gst.ElementFactory.find("deinterlace") is None:
        pytest.skip("no deinterlace element")
    pipe = Gst.parse_launch(
        "videotestsrc num-buffers=3 ! video/x-raw,format=I420,width=720,height=576,"
        "framerate=25/1,interlace-mode=interleaved ! deinterlace name=d ! fakesink name=s")
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    try:
        assert msg is not None and msg.type == Gst.MessageType.EOS
        before = pipe.get_by_name("d").get_static_pad("sink").get_current_caps()
        after = pipe.get_by_name("s").get_static_pad("sink").get_current_caps()
        assert video_class(720, 576, source_scan(before).get("interlace-mode")) == ("SD", "576i")
        assert source_scan(after).get("interlace-mode", "progressive") == "progressive"
    finally:
        pipe.set_state(Gst.State.NULL)
