# SPDX-License-Identifier: GPL-2.0-or-later
"""The preferences window opens with every page (0.22.0 could not open it:
the timeshift rows used a helper they were not given)."""

import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from lindvb.channels import ChannelDB  # noqa: E402
from lindvb.config import Settings  # noqa: E402
from lindvb.favourites import FavouriteLists  # noqa: E402
from lindvb.plugins import PluginManager  # noqa: E402
from lindvb.ui.dialogs import PrefsWindow  # noqa: E402


@pytest.fixture
def prefs():
    # what the pages read of the app (lindvb.app.App._load)
    settings = Settings()
    db = ChannelDB()
    app = types.SimpleNamespace(settings=settings, db=db, favs=FavouriteLists(db),
                                plugins=PluginManager(settings), _dvbi_busy=False)
    win = PrefsWindow(app, None)
    yield win
    win.destroy()


def test_the_preferences_open_with_every_page(prefs):
    pages = [p.get_name() for p in prefs.stack.get_pages()]
    assert len(pages) > 5
    for name in pages:
        prefs.stack.set_visible_child_name(name)


@pytest.mark.parametrize("key", ["recording_dir", "screenshot_dir", "timeshift_dir"])
def test_folder_settings_have_a_folder_chooser(prefs, key):
    ent = prefs.w[key][0]
    assert ent.get_text()
    buttons = []
    child = ent.get_parent().get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Button):
            buttons.append(child.get_icon_name())
        child = child.get_next_sibling()
    assert "folder-open-symbolic" in buttons


def test_timeshift_is_a_switch_and_brings_the_buffer_subtitles_back(prefs):
    """Timeshift on and off with a switch, the buffer in memory or on disk
    beside it; switched on again (also for internet channels), the
    subtitles in the buffer come back on, and stay off on their own."""
    ts, subs = prefs._ts_switch, prefs.w["subtitles_in_buffer"][0]
    iptv = prefs.w["iptv_timeshift"][0]
    ts.set_active(True)
    store = prefs._ts_modes[prefs._ts_mode_drop.get_selected()]
    assert prefs._timeshift_mode() == store and store in ("ram", "disk")
    subs.set_active(False)                      # off on its own: stays off
    assert not subs.get_active() and prefs._timeshift_mode() == store
    ts.set_active(False)
    assert prefs._timeshift_mode() == "off"
    assert not prefs._ts_mode_drop.get_parent().get_sensitive()
    assert not subs.get_parent().get_sensitive()
    ts.set_active(True)
    assert subs.get_active() and prefs._timeshift_mode() == store
    assert prefs._ts_mode_drop.get_parent().get_sensitive()
    subs.set_active(False)
    iptv.set_active(False)
    iptv.set_active(True)
    assert subs.get_active()


def test_update_switch_on_the_general_page(monkeypatch):
    """Preferences > General > Updates: the switch is always there, but works
    only for the packages that look for new versions themselves
    (lindvb.updatecheck); elsewhere it is greyed out and says why."""
    from lindvb import updatecheck
    from lindvb.i18n import _
    settings = Settings()
    db = ChannelDB()
    app = types.SimpleNamespace(settings=settings, db=db, favs=FavouriteLists(db),
                                plugins=PluginManager(settings), _dvbi_busy=False)
    for info in ({"checks": True, "package": "appimage", "channel": "release"},
                 {"checks": False, "package": "appimage", "channel": "nightly"},
                 {"checks": False, "package": "snap", "channel": ""}):
        monkeypatch.setattr(updatecheck, "install", lambda info=info: info)
        win = PrefsWindow(app, None)
        try:
            assert win.stack.get_pages()[0].get_name() == "general"
            if info["checks"]:
                sw = win.w["update_check"][0]
                assert sw.get_sensitive() and sw.get_active() == bool(settings["update_check"])
            else:
                # off and greyed out, and not saved over the setting
                assert "update_check" not in win.w
                assert not win._update_switch.get_sensitive()
                assert not win._update_switch.get_active()
            labels = _labels(win.stack.get_pages()[0].get_child())
            assert _("Updates") in labels and _("Appearance") in labels
            if not info["checks"]:
                assert _(updatecheck.why_not(info)) in labels
        finally:
            win.destroy()


def _labels(widget):
    """All label texts below *widget*."""
    out = []
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Label):
            out.append(child.get_label())
        out.extend(_labels(child))
        child = child.get_next_sibling()
    return out


def test_the_buffer_profile_shows_its_values_and_a_change_makes_them_own(prefs):
    """Stage G: a profile fills the size and limit rows; changing one of
    them by hand chooses the custom profile; only that saves own values."""
    from lindvb import timeshift
    s = prefs.app.settings
    s["timeshift_max_mb"], s["timeshift_minutes"] = 3333, 15
    before = dict(s)
    drop, profiles = prefs._ts_profile_drop, prefs._ts_profiles
    drop.set_selected(profiles.index("lean"))
    assert int(prefs.w["timeshift_max_mb"][0].get_value()) == 2048
    assert prefs._ts_limits[prefs._ts_limit_drop.get_selected()] == 30
    drop.set_selected(profiles.index("standard"))
    assert int(prefs.w["timeshift_max_mb"][0].get_value()) == timeshift.DISK_DEFAULT_MB
    s["timeshift_max_mb"] = int(prefs.w["timeshift_max_mb"][0].get_value())  # as on_save does
    prefs._save_ts_profile(s, before)
    assert s["timeshift_profile"] == "standard" and s["timeshift_max_mb"] == 3333
    drop.set_selected(profiles.index("custom"))
    assert int(prefs.w["timeshift_max_mb"][0].get_value()) == 3333        # the own values
    assert prefs._ts_limits[prefs._ts_limit_drop.get_selected()] == 15
    drop.set_selected(profiles.index("generous"))
    prefs.w["timeshift_max_mb"][0].set_value(5000)
    assert profiles[drop.get_selected()] == "custom"
    prefs._ts_limit_drop.set_selected(prefs._ts_limits.index(60))
    prefs._save_ts_profile(s, before)
    assert s["timeshift_profile"] == "custom" and s["timeshift_minutes"] == 60


def test_lean_switches_the_buffer_extras_off_and_keeps_the_own_choice(prefs):
    s = prefs.app.settings
    s["timeshift_extra_teletext"] = False
    prefs.w["timeshift_extra_teletext"][0].set_active(False)   # the user's own choice
    before = dict(s)
    drop, profiles = prefs._ts_profile_drop, prefs._ts_profiles
    sw = prefs.w["timeshift_extra_audio"][0]
    drop.set_selected(profiles.index("standard"))
    assert sw.get_active() and sw.get_parent().get_sensitive() or not prefs._ts_switch.get_active()
    assert not prefs.w["timeshift_extra_teletext"][0].get_active()
    drop.set_selected(profiles.index("lean"))
    assert not sw.get_active() and not sw.get_parent().get_sensitive()
    s["timeshift_extra_audio"] = sw.get_active()            # as on_save's loop does
    prefs._save_ts_profile(s, before)
    assert s["timeshift_extra_audio"] is True and s["timeshift_extra_teletext"] is False


def test_picture_quality_profile_on_the_playback_page(prefs):
    """Preferences ▸ Playback: the picture quality profile of internet
    streams, Automatic … UHD, showing the saved one."""
    from lindvb import streamquality
    drop = prefs._sq_drop
    assert prefs._sq_profiles == ["auto", "low", "mid", "hd", "uhd"]
    model = drop.get_model()
    assert model.get_n_items() == 5
    assert prefs._sq_profiles[drop.get_selected()] == streamquality.profile(prefs.app.settings)


def test_sound_quality_profile_of_radio(prefs):
    from lindvb import streamquality
    assert prefs._rq_profiles == ["auto", "low", "mid", "high"]
    assert prefs._rq_drop.get_model().get_n_items() == 4
    assert prefs._rq_profiles[prefs._rq_drop.get_selected()] == \
        streamquality.radio_profile(prefs.app.settings)


def test_network_page(prefs):
    """Preferences ▸ Network: the proxy entries only count for a manual
    proxy, a wrong address keeps the window open on the page (issue #207)."""
    assert "network" in [p.get_name() for p in prefs.stack.get_pages()]
    assert prefs._proxy_drop.get_selected() == 0
    assert not prefs._proxy_url.get_sensitive()
    vals = prefs._network_values()
    assert vals["network_proxy"] == "system" and vals["network_interface"] == ""
    prefs._proxy_drop.set_selected(2)
    assert prefs._proxy_url.get_sensitive() and prefs._proxy_ignore.get_sensitive()
    prefs._proxy_url.set_text("no such thing://x")
    assert prefs._network_values() is None
    assert prefs._proxy_error.get_visible()
    assert prefs.stack.get_visible_child_name() == "network"
    prefs._proxy_url.set_text("proxy.lan:3128")
    prefs._proxy_ignore.set_text("tv.lan; 192.168.0.0/16")
    vals = prefs._network_values()
    assert vals["network_proxy"] == "manual"
    assert vals["network_proxy_url"] == "http://proxy.lan:3128"
    assert vals["network_proxy_ignore"] == "tv.lan, 192.168.0.0/16"
    assert "hbbtv_companion_port" in prefs.w
