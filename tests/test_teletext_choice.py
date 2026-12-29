# SPDX-License-Identifier: GPL-2.0-or-later
"""The teletext button held down: a menu with the HbbTV and the classic
teletext on channels that have both (lindvb.ui.window)."""

import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from lindvb.ui.hbbtv import HbbTV  # noqa: E402
from lindvb.ui.window import MainWindow  # noqa: E402

METHODS = ("_teletext_choice", "on_teletext", "on_teletext_hbbtv", "on_teletext_classic",
           "_show_classic_teletext")


class Gesture:
    state = None

    def set_state(self, state):
        self.state = state


def _window(app=True, classic=True, decoder=True):
    calls = []
    hbbtv = types.SimpleNamespace(
        has_teletext_app=app,
        teletext_button=lambda: calls.append("txt key") or app,
        open_teletext_app=lambda: calls.append("open app"),
        close_teletext_app=lambda: calls.append("close app"))
    win = types.SimpleNamespace(
        hbbtv=hbbtv, _ttx_menu=None, ttx_btn=Gtk.Button(), capture=object(), current="ch",
        _classic_teletext=lambda: (classic, decoder),
        app=types.SimpleNamespace(show_teletext=lambda _cap, _ch: calls.append("classic")))
    for name in METHODS:
        setattr(win, name, types.MethodType(getattr(MainWindow, name), win))
    return win, calls


def test_holding_the_button_offers_both():
    win, calls = _window()
    top = Gtk.Window(child=win.ttx_btn)
    top.present()
    gesture = Gesture()
    win._teletext_choice(gesture, 0, 0)
    assert gesture.state == Gtk.EventSequenceState.CLAIMED      # no click on release
    model = win._ttx_menu.get_menu_model()
    assert [model.get_item_attribute_value(i, "action", None).get_string()
            for i in range(model.get_n_items())] == ["win.teletext-hbbtv", "win.teletext-classic"]
    assert calls == []
    win._teletext_choice(gesture, 0, 0)                         # again: one menu only
    win._ttx_menu.unparent()
    top.destroy()


@pytest.mark.parametrize("has", [{"app": False}, {"classic": False}, {"decoder": False}])
def test_no_menu_where_there_is_nothing_to_choose(has):
    win, _calls = _window(**has)
    gesture = Gesture()
    win._teletext_choice(gesture, 0, 0)
    assert gesture.state == Gtk.EventSequenceState.DENIED       # the click goes on
    assert win._ttx_menu is None


def test_a_click_works_as_before():
    win, calls = _window()
    win.on_teletext()
    assert calls == ["txt key"]
    win, calls = _window(app=False)
    win.on_teletext()
    assert calls == ["txt key", "classic"]


def test_the_choices():
    win, calls = _window()
    win.on_teletext_hbbtv()
    assert calls == ["open app"]
    calls.clear()
    win.on_teletext_classic()
    assert calls == ["close app", "classic"]        # the HbbTV teletext makes room


def _hbbtv(running=None):
    txt, other = types.SimpleNamespace(key=2), types.SimpleNamespace(key=1)
    calls = []
    life = types.SimpleNamespace(
        ait=types.SimpleNamespace(teletext=lambda: txt), active=running is not None,
        running={"txt": txt, "other": other}.get(running),
        stop=lambda by_user=False: calls.append("stop"),
        teletext_button=lambda: calls.append("start") or True)
    hbb = types.SimpleNamespace(life=life, has_teletext_app=True, _notify=lambda: None)
    for name in ("_teletext_app_runs", "open_teletext_app", "close_teletext_app"):
        setattr(hbb, name, types.MethodType(getattr(HbbTV, name), hbb))
    return hbb, calls


def test_open_keeps_a_running_teletext_and_replaces_another_application():
    for running, expected in ((None, ["start"]), ("other", ["start"]), ("txt", [])):
        hbb, calls = _hbbtv(running)
        assert hbb.open_teletext_app() is True
        assert calls == expected


def test_close_ends_only_the_teletext():
    for running, closed in ((None, False), ("other", False), ("txt", True)):
        hbb, calls = _hbbtv(running)
        assert hbb.close_teletext_app() is closed
        assert calls == (["stop"] if closed else [])
