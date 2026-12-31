# SPDX-License-Identifier: GPL-2.0-or-later
"""Quitting stops the players: with gtk4paintablesink a pipeline that still drew
while the process exited crashed in the OpenGL driver."""

from types import SimpleNamespace

import pytest

pytest.importorskip("gi")
from lindvb import app as app_mod  # noqa: E402


def test_shutdown_stops_every_player(monkeypatch):
    calls = []

    def note(name):
        return lambda *_a: calls.append(name)

    monkeypatch.setattr(app_mod.Gtk.Application, "do_shutdown", note("gtk"), raising=False)
    monkeypatch.setattr("lindvb.en50221.close_all", note("ci"))
    monkeypatch.setattr("lindvb.watchdog.closing", lambda: None)

    class Mosaic:
        stop = staticmethod(note("mosaic"))
        set_visible = staticmethod(note("hidden"))

    monkeypatch.setattr("lindvb.ui.pip.MosaicWindow", Mosaic)
    window = SimpleNamespace(
        settings=SimpleNamespace(save=note("settings")),
        pip=SimpleNamespace(player=SimpleNamespace(stop=note("pip"))),
        player=SimpleNamespace(stop=note("player")), set_visible=note("hidden"))
    fake = SimpleNamespace(
        window=window, get_windows=lambda: [window, Mosaic()], analysis_sessions=[],
        plugins=SimpleNamespace(emit=note("plugins")),
        timers=SimpleNamespace(stop_all=note("timers")),
        reception=SimpleNamespace(shutdown=note("reception")),
        tuners=SimpleNamespace(shutdown=note("tuners")),
        ratings=SimpleNamespace(stop=note("ratings")),
        epg=SimpleNamespace(save=note("guide")))
    fake._stop_players = lambda: app_mod.LinDVBApp._stop_players(fake)
    app_mod.LinDVBApp.do_shutdown(fake)
    assert {"mosaic", "pip", "player"} <= set(calls)
    # the windows go first: writing a big guide takes seconds
    assert calls[:2] == ["hidden", "hidden"]
    # before the tuners close the captures the player reads from
    assert calls.index("player") < calls.index("tuners") < calls.index("gtk")
