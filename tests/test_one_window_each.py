# SPDX-License-Identifier: GPL-2.0-or-later
"""Each window of the menu opens once: asked for again, the open one comes
to the front (lindvb.app.LinDVBApp.present_one)."""

import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from windowsmoke import headless_app  # noqa: E402

from lindvb.app import LinDVBApp  # noqa: E402
from lindvb.channels import Channel  # noqa: E402


def _app():
    app = headless_app()
    app.present_one = LinDVBApp.present_one
    for name in ("show_epg", "show_timers", "show_prefs", "show_editor", "show_favourites",
                 "show_stats", "show_plugins"):
        setattr(app, name, types.MethodType(getattr(LinDVBApp, name), app))
    return app


def _open(cls):
    return [w for w in Gtk.Window.list_toplevels() if type(w) is cls]


@pytest.mark.parametrize("name", ["show_epg", "show_timers", "show_prefs", "show_editor",
                                  "show_favourites", "show_stats", "show_plugins"])
def test_a_window_opens_once(name):
    app = _app()
    first = getattr(app, name)()
    try:
        assert getattr(app, name)() is first
        assert len(_open(type(first))) == 1
    finally:
        first.destroy()
    again = getattr(app, name)()
    assert again is not first           # closed: a new one opens
    again.destroy()


def test_the_open_guide_shows_the_channel_asked_for():
    app = _app()
    a = Channel(name="A", sid=1)
    b = Channel(name="B", sid=2)
    app.db.channels[:] = [a, b]
    win = app.show_epg(a)
    try:
        assert app.show_epg(b) is win
        assert win.nb.get_current_page() == 1
        assert win.chans[win.ch_dd.get_selected()] is b
    finally:
        win.destroy()


def test_the_open_preferences_go_to_the_page_asked_for():
    app = _app()
    win = app.show_prefs()
    try:
        assert app.show_prefs("internet") is win
        assert win.stack.get_visible_child_name() == "internet"
    finally:
        win.destroy()
