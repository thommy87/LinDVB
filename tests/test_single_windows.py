# SPDX-License-Identifier: GPL-2.0-or-later
"""One teletext window at a time (lindvb.app.LinDVBApp.show_teletext)."""
import types

import lindvb.ui.teletext as teletext_ui
from lindvb.app import LinDVBApp


class FakeTeletext:
    made = []

    def __init__(self, app, parent, capture, channel):
        self.capture, self.channel = capture, channel
        self.presented = 0
        self.closed = False
        self._on_close = None
        FakeTeletext.made.append(self)

    def connect(self, signal, handler):
        assert signal == "close-request"
        self._on_close = handler

    def present(self):
        self.presented += 1

    def close(self):
        self.closed = True
        self._on_close(self)


def make_app(monkeypatch):
    FakeTeletext.made = []
    monkeypatch.setattr(teletext_ui, "TeletextWindow", FakeTeletext)
    app = types.SimpleNamespace(window=None, _teletext_window=None)
    app._teletext_closed = types.MethodType(LinDVBApp._teletext_closed, app)
    return app


def test_teletext_opens_once_and_comes_to_the_front(monkeypatch):
    app = make_app(monkeypatch)
    cap, ch = object(), object()
    LinDVBApp.show_teletext(app, cap, ch)
    LinDVBApp.show_teletext(app, cap, ch)
    assert len(FakeTeletext.made) == 1
    assert FakeTeletext.made[0].presented == 2


def test_teletext_of_another_channel_replaces_the_window(monkeypatch):
    app = make_app(monkeypatch)
    LinDVBApp.show_teletext(app, object(), object())
    LinDVBApp.show_teletext(app, object(), object())
    old, new = FakeTeletext.made
    assert old.closed and not new.closed
    assert app._teletext_window is new


def test_a_closed_teletext_window_opens_again(monkeypatch):
    app = make_app(monkeypatch)
    cap, ch = object(), object()
    LinDVBApp.show_teletext(app, cap, ch)
    FakeTeletext.made[0].close()
    assert app._teletext_window is None
    LinDVBApp.show_teletext(app, cap, ch)
    assert len(FakeTeletext.made) == 2
