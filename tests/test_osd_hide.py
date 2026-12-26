"""The OSD disappears after its time although the DVB guide keeps coming in
(GTK, skipped without it)."""

from unittest import mock

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gtk
except (ValueError, ImportError):
    pytest.skip("GTK 4 is not available", allow_module_level=True)
if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from lindvb.ui.window import MainWindow  # noqa: E402


def _window():
    win = mock.MagicMock()
    win._osd_timeout = None
    win.settings = {"osd_seconds": 4}
    win.app.epg.now_next.return_value = (None, None)
    win._now_next_xds.return_value = (None, None)
    win.osd.get_visible.return_value = True
    win.show_osd.side_effect = lambda *a, **k: MainWindow.show_osd(win, *a, **k)
    return win


def test_guide_updates_leave_the_osd_time_alone():
    win = _window()
    MainWindow.show_osd(win, 3)
    first = win._osd_timeout
    assert first
    try:
        for _i in range(5):                  # the guide every 3 s (lindvb.app._flush_epg)
            MainWindow._on_epg(win)
            assert win._osd_timeout == first
        assert win._update_osd_tags.call_count == 6     # filled again each time
    finally:
        GLib.source_remove(win._osd_timeout)


def test_showing_the_osd_again_gives_it_its_time_again():
    win = _window()
    MainWindow.show_osd(win)
    first = win._osd_timeout
    MainWindow.show_osd(win)
    try:
        assert win._osd_timeout and win._osd_timeout != first
    finally:
        GLib.source_remove(win._osd_timeout)


def test_guide_update_after_the_osd_is_gone_shows_nothing():
    win = _window()
    win.osd.get_visible.return_value = False
    MainWindow._on_epg(win)
    assert win._osd_timeout is None and not win._update_osd_tags.called
