# SPDX-License-Identifier: GPL-2.0-or-later
"""Fixes from the debug log of 13.12.: a refused internet stream is not
played from its empty buffer, the Preferences only do again what changed,
a second LinDVB keeps the guide file another one is writing, and
``--import`` takes its file names."""

import os
import types

from gi.repository import GLib

from lindvb import sourcestate
from lindvb.app import option_path
from lindvb.epg import EPGStore, _pid_alive
from lindvb.ui.epgsettings import EPGPrefs
from lindvb.ui.window import MainWindow


# -- --import -------------------------------------------------------------------

def test_import_option_paths_are_decoded():
    # what Gio hands over for "--import /tmp/list.m3u" (aay)
    opts = GLib.Variant("a{sv}", {"import": GLib.Variant("aay", [b"/tmp/list.m3u\0"])}).unpack()
    assert [option_path(p) for p in opts["import"]] == ["/tmp/list.m3u"]
    assert option_path(b"/tmp/a.m3u\0") == "/tmp/a.m3u"
    assert option_path("/tmp/b.m3u") == "/tmp/b.m3u"


# -- a refused stream ------------------------------------------------------------

class FakeCapture:
    def __init__(self, state, received=0):
        self._state = state
        self.received = received

    def source_state(self):
        return self._state


def _window(cap, buffered=True):
    played, errors = [], []
    win = types.SimpleNamespace(
        _tuned=types.SimpleNamespace(buffered=buffered, tvh_server="", sid=1, name="ABC"),
        capture=cap, _direct_fallback=False, stopped=None, _failed_capture=None,
        current=None,
        player=types.SimpleNamespace(play_capture=lambda *a, **k: played.append(a)),
        _on_play_error=errors.append, set_status=lambda *_a: None)
    return win, played, errors


def test_a_refused_stream_is_not_played_from_its_empty_buffer():
    cap = FakeCapture((sourcestate.REFUSED, "403 https://x/master.m3u8", True))
    win, played, errors = _window(cap)
    MainWindow._on_capture_error(win, cap, "refused the stream (HTTP 403)")
    assert errors == ["refused the stream (HTTP 403)"]
    assert MainWindow._start_live(win, cap) is False
    assert played == []                 # before: "play adapter 3000 sid 0 from byte 0"


def test_a_stream_that_delivered_still_plays_after_an_error():
    cap = FakeCapture((sourcestate.REFUSED, "", True), received=188 * 1000)
    win, played, _errors = _window(cap)
    MainWindow._on_capture_error(win, cap, "the connection broke")
    MainWindow._start_live(win, cap)
    assert len(played) == 1


def test_a_tuner_error_keeps_the_live_start():
    cap = FakeCapture(None)             # a DVB tuner: no reader, no state
    win, played, _errors = _window(cap, buffered=False)
    MainWindow._on_capture_error(win, cap, "Could not set the PID filter")
    MainWindow._start_live(win, cap)
    assert len(played) == 1


# -- Preferences ▸ EPG -------------------------------------------------------------

def _prefs():
    calls = []
    app = types.SimpleNamespace(
        apply_epg_priority=lambda: calls.append("priority"),
        update_radiodns=lambda: calls.append("radiodns"),
        ratings=None,
        epg=types.SimpleNamespace(persist=True, save_async=lambda: calls.append("save"),
                                  notify=lambda: calls.append("notify")))
    return types.SimpleNamespace(app=app, rating_keys={"tmdb_key": None}), calls


def _settings(**kw):
    s = {"epg_save": True, "radiodns": True, "radiodns_hosts": [], "epg_tz_auto": True,
         "epg_tz_offset": 60, "epg_priority_mode": "auto", "epg_priority_order": [],
         "epg_priority_channels": {}, "ratings_online": True, "tmdb_key": ""}
    s.update(kw)
    return s


def test_ok_in_the_preferences_does_not_reload_the_whole_guide():
    page, calls = _prefs()
    EPGPrefs.apply(page, _settings(), _settings())
    assert calls == []                  # before: priority, save, notify and RadioDNS


def test_what_changed_is_applied():
    page, calls = _prefs()
    EPGPrefs.apply(page, _settings(radiodns_hosts=["radio.example"]), _settings())
    assert calls == ["radiodns"]
    page, calls = _prefs()
    EPGPrefs.apply(page, _settings(epg_priority_mode="custom"), _settings())
    assert calls == ["priority", "notify"]
    page, calls = _prefs()
    EPGPrefs.apply(page, _settings(epg_save=False), _settings())
    assert calls == ["save"]


def test_without_the_settings_before_everything_is_applied():
    page, calls = _prefs()
    EPGPrefs.apply(page, _settings())
    assert calls == ["priority", "save", "notify", "radiodns"]


# -- two LinDVB at once ------------------------------------------------------------

def test_the_guide_file_another_lindvb_writes_is_kept(tmp_path, monkeypatch):
    path = tmp_path / "epg.json"
    monkeypatch.setattr(EPGStore, "path", path)
    other = tmp_path / f"epg.json.{os.getppid()}.tmp"      # a running process
    gone = tmp_path / "epg.json.999999999.tmp"              # no such process
    for f in (other, gone):
        f.write_text("{")
    EPGStore(persist=True)
    assert other.exists()
    assert not gone.exists()


def test_pid_alive():
    assert _pid_alive(str(os.getppid()))
    assert not _pid_alive(str(os.getpid()))     # ours: left over from before
    assert not _pid_alive("999999999")
    assert not _pid_alive("x")


# -- segmentation faults of hang.log ------------------------------------------------

def _flush_idle():
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)


def test_the_iptv_list_choice_is_stored_after_the_drop_down_signal(monkeypatch):
    from lindvb.ui import epgsettings
    from lindvb.ui.epgsettings import XMLTVSources
    src = {"location": "https://epg.example/guide.xml", "iptv_list": ""}
    stored = []
    page = types.SimpleNamespace(
        sel=None, _link_busy=False, _link_values=["", "-", "https://list.example/"],
        link=types.SimpleNamespace(get_selected=lambda: 2),
        _store_link=lambda loc, value: stored.append((loc, value)) or False)
    monkeypatch.setattr(epgsettings, "selected", lambda _sel: src)
    XMLTVSources._link_changed(page)
    assert stored == []                 # not inside notify::selected of the drop-down
    _flush_idle()
    assert stored == [("https://epg.example/guide.xml", "https://list.example/")]


def test_the_drop_down_keeps_its_model_when_the_lists_did_not_change(monkeypatch):
    from lindvb.ui import epgsettings
    from lindvb.ui.epgsettings import XMLTVSources
    models = []
    page = types.SimpleNamespace(
        sel=None, _link_values=[], _link_labels=None, _link_busy=False,
        _iptv_lists=lambda: [{"root": "https://list.example/"}],
        link=types.SimpleNamespace(set_model=models.append, set_selected=lambda _i: None,
                                   set_sensitive=lambda _on: None))
    monkeypatch.setattr(epgsettings, "selected", lambda _sel: {"iptv_list": ""})
    XMLTVSources._show_link(page)
    XMLTVSources._show_link(page)
    assert len(models) == 1


def test_full_screen_waits_for_the_end_of_the_click():
    calls = []
    win = types.SimpleNamespace(toggle_fullscreen=lambda: calls.append("toggle"))
    MainWindow.request_fullscreen_toggle(win)
    assert calls == []
    _flush_idle()
    assert calls == ["toggle"]


# -- Match IPTV Channels: the guide channels ---------------------------------------

def test_the_guide_channels_are_a_filtered_list_not_a_drop_down(monkeypatch):
    """30,000 guide channels: typing filters a list in the window (the
    drop-down's popup closed while typing or scrolling, 13.12.)."""
    from lindvb import xmltvmatch as matchmod
    from lindvb import xmltvsources
    from lindvb.channels import Channel
    from lindvb.ui.xmltvmatch import XMLTVMatchWindow
    guide = {f"ch{i}.us": [f"Station {i}"] for i in range(30000)}
    guide["saudia1.sa"] = ["SA - Saudia 1"]
    monkeypatch.setattr(matchmod, "load_channels", lambda: guide)
    monkeypatch.setattr(xmltvsources, "load_channels", lambda: {})
    chan = Channel(name="Saudia", delsys="iptv", url="https://x.example/s.m3u8")
    saved = []
    app = types.SimpleNamespace(
        settings={}, db=types.SimpleNamespace(channels=[chan], save=lambda: saved.append(1)),
        epg=types.SimpleNamespace(notify=lambda: None))
    win = XMLTVMatchWindow(app, None)
    win.sel.set_selected(0)
    win.choice_search.set_text("saudia")
    win._filter_choices()
    _flush_idle()
    model = win._choice_model
    shown = [model.get_item(i).get_string() for i in range(model.get_n_items())]
    assert "saudia1.sa" in shown and len(shown) <= 2
    i = shown.index("saudia1.sa")
    win.choice.set_selected(i)
    win.on_assign()
    assert win.pending[chan.key][0] == "saudia1.sa"
    win.on_save()
    assert chan.xmltv_id == "saudia1.sa" and saved
    # the chosen one stays visible with another filter, for the next channel
    win.choice_search.set_text("station 12")
    win._select_choice("saudia1.sa")
    assert win.choice.get_selected_item().get_string() == "saudia1.sa"
    win.destroy()


def test_a_changed_row_gets_a_new_wrapper_so_gtk_binds_it_again():
    from lindvb.ui.common import fill, make_column_view, rebind
    _view, store, sel = make_column_view([("Name", lambda d: d["name"], True)])
    a, b = {"name": "a"}, {"name": "b"}
    fill(store, [a, b])
    sel.set_selected(1)
    old = store.get_item(1)
    b["name"] = "b2"
    rebind(store, 1, sel)
    assert store.get_item(1) is not old and store.get_item(1).data is b
    assert sel.get_selected() == 1
