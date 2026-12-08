# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: playback effects.

Adds "Night mode" (a compressor that evens out loud and quiet passages) to the
Audio Effects menu and "Black and white" to the Video Effects menu. They only
change what you see and hear, not the buffer or recordings.
"""

NAME = "Example playback effects"
VERSION = "1.0"
MIN_API = (1, 1)                # add_audio_filter / add_video_filter


def _gst():
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    return Gst


def _night_mode():
    Gst = _gst()
    comp = Gst.ElementFactory.make("audiodynamic")       # gst-plugins-good
    if comp is None:
        raise RuntimeError("GStreamer element 'audiodynamic' is missing")
    Gst.util_set_object_arg(comp, "mode", "compressor")
    Gst.util_set_object_arg(comp, "characteristics", "soft-knee")
    comp.set_property("threshold", 0.25)
    comp.set_property("ratio", 0.3)
    return comp


def _black_and_white():
    Gst = _gst()
    balance = Gst.ElementFactory.make("videobalance")    # gst-plugins-base
    balance.set_property("saturation", 0.0)
    return balance


def register(api):
    api.add_audio_filter("Night mode", _night_mode)
    api.add_video_filter("Black and white", _black_and_white)
