# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a GStreamer element as radio visualisation.

Offers GStreamer's ``wavescope`` (gst-plugins-bad, "audiovisualizers") with a
submenu for its drawing styles. The element renders into the video area.
"""

NAME = "Example wavescope"
VERSION = "1.0"

STYLES = ["dots", "lines", "color-dots", "color-lines"]


def _choices():
    return STYLES


def _make(style="color-lines"):
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    element = Gst.ElementFactory.make("wavescope")
    if element is None:
        raise RuntimeError("GStreamer element 'wavescope' is missing (gst-plugins-bad)")
    Gst.util_set_object_arg(element, "style", style)
    return element


def register(api):
    api.add_visualizer("Wavescope (example)", element=_make, choices=_choices)
