# SPDX-License-Identifier: GPL-2.0-or-later
"""The programme details of the EPG show what the programme offers (black
and white, 5.1, original language, clear speech ...) with its symbol."""

import time
import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from windowsmoke import headless_app  # noqa: E402

from lindvb.descriptors import features as pf  # noqa: E402
from lindvb.channels import Channel  # noqa: E402
from lindvb.contentguide import SIGN_LANGUAGE  # noqa: E402
from lindvb.epg import Event  # noqa: E402
from lindvb.i18n import _  # noqa: E402


def _chips(box):
    out = []
    child = box.get_first_child()
    while child is not None:
        chip = child.get_child()
        if isinstance(chip, Gtk.Label):
            out.append((None, chip.get_label()))
        else:
            icon = chip.get_first_child()
            name = icon.get_icon_name() if isinstance(icon, Gtk.Image) else None
            out.append((name, chip.get_last_child().get_label()))
        child = child.get_next_sibling()
    return out


def test_details_show_the_features_with_their_symbols():
    from lindvb.ui.epg import EPGWindow
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    win = EPGWindow(app, None)
    try:
        ch = Channel(name="Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h", sid=1)
        ev = Event(int(time.time()), 5400, "Casablanca", genre="Spielfilm", bw=True,
                   access=[SIGN_LANGUAGE], features=[pf.HD, pf.STEREO, pf.SURROUND, pf.ORIGINAL,
                                                     pf.CLEAR_SPEECH])
        win._select((ch, ev))
        chips = _chips(win.chips)
        assert (None, "Das Erste HD") in chips and (None, "Spielfilm") in chips
        features = chips[-6:]
        assert features == [(pf.ICONS.get(f), _(pf.LABELS[f]))
                            for f in (pf.BW, pf.HD, pf.SURROUND, pf.ORIGINAL, pf.CLEAR_SPEECH, pf.SIGN)]
        assert features[3][0] == "lindvb-original-language-symbolic"
        assert features[4][0] == "lindvb-clear-speech-symbolic"
        # the sign language of the DVB-I guide is no second chip
        sign = _(pf.LABELS[pf.SIGN])
        assert [c for c in chips if c[1] == sign] == [(None, sign)]
        # a programme without any: the facts alone
        win._select((ch, Event(int(time.time()), 600, "Nachrichten")))
        assert all(name is None for name, _label in _chips(win.chips))
    finally:
        win.destroy()


def test_details_show_rec_for_a_planned_recording(tmp_path, monkeypatch):
    from lindvb.recorder import TimerManager
    from lindvb.ui.epg import EPGWindow
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    win = EPGWindow(app, None)
    try:
        ch = Channel(name="3sat HD", delsys="dvb-s2", frequency=11954000, polarity="h", sid=2)
        now = int(time.time())
        ev = Event(now + 3600, 1500, "Vorboten des Christkinds")
        win._select((ch, ev))
        assert (None, "Rec") not in _chips(win.chips)
        app.timers.add_from_event(ch, ev, edit=False)     # "changed" refreshes the details
        chips = _chips(win.chips)
        assert chips[0] == (None, "3sat HD") and chips[1] == (None, "Rec")
        rec = win.chips.get_first_child().get_next_sibling().get_child()
        assert rec.get_first_child().get_label() == "●"
        assert "epg-rec-dot" in rec.get_first_child().get_css_classes()
    finally:
        win.destroy()


def test_details_show_the_series_symbol_for_a_series_recording(tmp_path, monkeypatch):
    from lindvb.recorder import TimerManager
    from lindvb.ui.epg import EPGWindow
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    win = EPGWindow(app, None)
    try:
        ch = Channel(name="ZDF HD", delsys="dvb-s2", frequency=11361000, polarity="h", sid=3)
        ev = Event(int(time.time()) + 3600, 5400, "Der Bergdoktor")
        win._select((ch, ev))
        app.timers.add_from_event(ch, ev, series=True)
        rec = win.chips.get_first_child().get_next_sibling().get_child()
        assert rec.get_last_child().get_label() == "Rec"
        assert isinstance(rec.get_first_child(), Gtk.DrawingArea)
        assert "epg-rec-series" in rec.get_first_child().get_css_classes()
    finally:
        win.destroy()


def _rec_window(tmp_path, monkeypatch):
    from lindvb.recorder import TimerManager
    from lindvb.ui.epg import EPGWindow
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    asked = []
    app.window = types.SimpleNamespace(
        set_status=lambda text: None,
        _confirm_stop_recordings=lambda keys, parent=None: asked.append((keys, parent)))
    return app, EPGWindow(app, None), asked


def test_record_button_cancels_a_planned_timer(tmp_path, monkeypatch):
    app, win, _asked = _rec_window(tmp_path, monkeypatch)
    try:
        ch = Channel(name="3sat HD", delsys="dvb-s2", frequency=11954000, polarity="h", sid=2)
        ev = Event(int(time.time()) + 3600, 1500, "Vorboten des Christkinds")
        win._select((ch, ev))
        assert win.rec_btn.label.get_text() == _("Record")
        win.on_record_button()
        assert len(app.timers.timers) == 1
        assert win.rec_btn.label.get_text() == _("Cancel Recording")
        win.on_record()                     # a double click sets no second timer
        assert len(app.timers.timers) == 1
        win.on_record_button()
        assert app.timers.timers == []
        assert win.rec_btn.label.get_text() == _("Record")
        assert (None, "Rec") not in _chips(win.chips)
    finally:
        win.destroy()


def test_record_button_skips_one_episode_of_a_series(tmp_path, monkeypatch):
    app, win, _asked = _rec_window(tmp_path, monkeypatch)
    try:
        ch = Channel(name="ZDF HD", delsys="dvb-s2", frequency=11361000, polarity="h", sid=3)
        ev = Event(int(time.time()) + 3600, 5400, "Der Bergdoktor")
        app.timers.add_series("Der Bergdoktor", ch.key)
        t = app.timers.add_from_event(ch, ev, series=True)
        win._select((ch, ev))
        assert win.rec_btn.label.get_text() == _("Skip This Episode")
        assert win.cancel_series_action.get_enabled()
        win.on_record_button()
        # the episode stays, switched off, so the series rule does not set it again
        assert app.timers.timers == [t] and not t.enabled and app.timers.rules
        assert win.rec_btn.label.get_text() == _("Record")
        assert not win.cancel_series_action.get_enabled()
        win.on_record_button()              # recorded again after all
        assert app.timers.timers == [t] and t.enabled
    finally:
        win.destroy()


def test_record_button_stops_a_running_recording_after_asking(tmp_path, monkeypatch):
    app, win, asked = _rec_window(tmp_path, monkeypatch)
    try:
        ch = Channel(name="3sat HD", delsys="dvb-s2", frequency=11954000, polarity="h", sid=2)
        now = int(time.time())
        ev = Event(now - 600, 1800, "Kulturzeit")
        t = app.timers.add_from_event(ch, ev, edit=False)
        t.status = "Recording"
        app.timers.active[t.id] = (types.SimpleNamespace(channel=ch, title=ev.title), None)
        win._select((ch, ev))
        assert win.rec_btn.label.get_text() == _("Stop Recording")
        win.on_record_button()
        assert asked == [([t.id], win)]
        assert app.timers.timers == [t]     # nothing stopped before the answer
        app.timers.active.clear()
    finally:
        win.destroy()
