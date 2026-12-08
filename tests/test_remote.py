# SPDX-License-Identifier: GPL-2.0-or-later
"""Remote controls (lindvb.remote): receivers, lircd, bindings and the presses."""

import types

import pytest

gi = pytest.importorskip("gi")

from lindvb import remote  # noqa: E402


def test_key_names_follow_the_kernel():
    assert remote.key_name(402) == "KEY_CHANNELUP"
    assert remote.key_name(398) == "KEY_RED"
    assert remote.key_name(0x200) == "KEY_NUMERIC_0"
    assert remote.key_name(0x7fff) == ""
    # GDK's hardware key code is the Linux code + 8 (X11 and Wayland)
    assert remote.keycode_name(164 + 8) == "KEY_PLAYPAUSE"
    assert remote.keycode_name(0) == ""


def test_find_receivers_from_proc_and_sysfs(tmp_path):
    proc = tmp_path / "devices"
    proc.write_text(
        'I: Bus=0003 Vendor=046d\nN: Name="Logitech Keyboard"\n'
        'S: Sysfs=/devices/pci0000:00/usb1/1-1/input/input3\nH: Handlers=sysrq kbd event3\n\n'
        'I: Bus=0001\nN: Name="Hauppauge WinTV"\n'
        'S: Sysfs=/devices/pci0000:00/0000:02:00.0/rc/rc0/input7\nH: Handlers=kbd event7\n')
    sysfs = tmp_path / "rc"
    (sysfs / "rc1" / "input9" / "event11").mkdir(parents=True)
    (sysfs / "rc1" / "input9" / "name").write_text("Media Center Ed. eHome IR\n")
    assert remote.find_receivers(str(proc), str(sysfs)) == [
        ("/dev/input/event11", "Media Center Ed. eHome IR"),
        ("/dev/input/event7", "Hauppauge WinTV")]
    assert remote.find_receivers(str(tmp_path / "none"), str(tmp_path / "none")) == []


def _ev(typ, code, value):
    return remote.EVENT.pack(0, 0, typ, code, value)


def test_event_device_reads_keys_and_unmapped_scan_codes(tmp_path):
    keys, scans = [], []
    d = remote.EventDevice(str(tmp_path / "event99"), "IR", lambda k, r: keys.append((k, r)),
                           lambda s, n: scans.append((s, n)))
    assert not d.ok and d.error is not None
    data = (_ev(remote.EV_MSC, remote.MSC_SCAN, 0x0f041e) + _ev(remote.EV_KEY, 402, 1)
            + _ev(0, 0, 0) + _ev(remote.EV_KEY, 402, 2) + _ev(0, 0, 0)
            + _ev(remote.EV_KEY, 402, 0) + _ev(0, 0, 0)
            + _ev(remote.EV_MSC, remote.MSC_SCAN, 0x1234) + _ev(0, 0, 0))
    d.feed(data[:30])                     # split in the middle of an event
    d.feed(data[30:])
    assert keys == [("KEY_CHANNELUP", False), ("KEY_CHANNELUP", True)]
    assert scans == [(0x1234, "IR")]


def test_lircd_lines():
    assert remote.parse_lirc_line("000000037ff07bee 00 KEY_OK mceusb") == ("KEY_OK", False)
    assert remote.parse_lirc_line("000000037ff07bee 0a vol+ myremote") == ("LIRC:vol+", True)
    assert remote.parse_lirc_line("BEGIN") is None
    assert remote.parse_lirc_line("SIGHUP") is None
    got = []
    c = remote.LircClient.__new__(remote.LircClient)
    c._buf, c.on_key = b"", lambda k, r: got.append((k, r))
    c.feed(b"0000 00 KEY_PLAY rc\nBEGIN\nLIST\nEND\n0000 01 KEY_PL")
    c.feed(b"AY rc\n")
    assert got == [("KEY_PLAY", False), ("KEY_PLAY", True)]


def test_bindings_keep_only_the_changes():
    s = {"remote_bindings": {}}
    b = remote.bindings(s)
    assert b["KEY_CHANNELUP"] == "ch-next" and b == remote.DEFAULT_BINDINGS
    b["KEY_RED"] = "record"
    del b["KEY_EPG"]
    s["remote_bindings"] = remote.overrides(b)
    assert s["remote_bindings"] == {"KEY_RED": "record", "KEY_EPG": ""}
    b2 = remote.bindings(s)
    assert b2["KEY_RED"] == "record" and "KEY_EPG" not in b2
    s["remote_bindings"]["KEY_X"] = "no-such-action"
    assert "KEY_X" not in remote.bindings(s)
    assert remote.keys_for(b2, "epg") == ["KEY_PROGRAM"]


class FakeHbbTV:
    def __init__(self, running=False):
        self.app_running = running
        self.keys = []

    def handle_key(self, name):
        self.keys.append(name)
        return self.app_running and name in ("Return", "XF86Red", "Up")


class FakeWindow:
    def __init__(self):
        self.actions, self.names = [], []
        self.hbbtv = FakeHbbTV()
        self.active = True
        self.status = "Playing"
        self.audio = self.subs = 0

    def activate_action(self, name, _param):
        self.actions.append(name)

    def handle_key_name(self, name):
        self.names.append(name)
        return name not in ("Escape",)

    def is_active(self):
        return self.active

    def mpris_status(self):
        return self.status

    def player_pause(self):
        self.actions.append("toggle")

    def next_audio_track(self):
        self.audio += 1

    def next_subtitle(self):
        self.subs += 1


@pytest.fixture
def disp():
    settings = {"remote_evdev": False, "remote_lirc": False, "remote_bindings": {},
                "remote_background": True}
    win = FakeWindow()
    d = remote.RemoteDispatcher(win, settings)
    yield d
    d.close()


def test_presses_run_actions(disp, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(remote.time, "monotonic", lambda: clock[0])
    w = disp.win
    assert disp.press("KEY_CHANNELUP", "evdev")
    assert w.actions == ["win.ch-next"]
    clock[0] += 0.1
    assert disp.press("KEY_CHANNELUP", "evdev", repeat=True)      # held: zaps on
    assert w.actions == ["win.ch-next"] * 2
    clock[0] += 1
    assert disp.press("KEY_EPG", "evdev") and disp.press("KEY_EPG", "evdev", repeat=True)
    assert w.actions[-1] == "win.epg" and w.actions.count("win.epg") == 1
    # play only plays, pause only pauses
    disp.press("KEY_PLAY", "lirc")
    assert w.actions[-1] == "win.epg"
    w.status = "Paused"
    clock[0] += 1
    disp.press("KEY_PLAY", "lirc")
    assert w.actions[-1] == "toggle"
    disp.press("KEY_AUDIO", "lirc")
    disp.press("KEY_SUBTITLE", "lirc")
    assert (w.audio, w.subs) == (1, 1)
    # digits and arrows go the way of the keyboard
    disp.press("KEY_NUMERIC_7", "evdev")
    disp.press("KEY_OK", "evdev")
    assert w.names == ["7", "Return"]
    assert not disp.press("KEY_F24", "evdev")


def test_one_press_on_two_ways_runs_once(disp, monkeypatch):
    clock = [50.0]
    monkeypatch.setattr(remote.time, "monotonic", lambda: clock[0])
    w = disp.win
    code = 402 + 8
    assert disp.press("KEY_CHANNELUP", "evdev")
    assert disp.keyboard(code)                  # the desktop's copy: swallowed
    assert w.actions == ["win.ch-next"]
    clock[0] += 1
    assert disp.keyboard(code)                  # the window first this time
    assert disp.press("KEY_CHANNELUP", "evdev")
    assert w.actions == ["win.ch-next"] * 2
    # a key nobody took is left to the window's own handling
    clock[0] += 1
    assert not disp.press("KEY_ESC", "evdev")   # Escape outside full screen
    assert not disp.duplicate(1 + 8)
    # a plain keyboard key without a binding: the window handles it itself
    assert not disp.keyboard(18 + 8)            # KEY_E


def test_hbbtv_gets_its_keys_first(disp):
    w = disp.win
    w.hbbtv.app_running = True
    assert disp.press("KEY_OK", "evdev")
    assert w.hbbtv.keys == ["Return"] and w.names == []


def test_background_switch(disp):
    w = disp.win
    w.active = False
    disp.settings["remote_background"] = False
    assert not disp.press("KEY_CHANNELUP", "evdev")
    disp.settings["remote_background"] = True
    assert disp.press("KEY_CHANNELUP", "evdev")


def test_learning_takes_the_press(disp):
    got = []
    disp.learner = (got.append, None)
    assert disp.press("KEY_RED", "evdev")
    assert disp.press("KEY_RED", "evdev", repeat=True)
    assert not disp.keyboard(398 + 8)
    assert got == ["KEY_RED"] and disp.win.actions == []


def test_window_has_the_new_methods():
    """The dispatcher's calls exist on the real main window."""
    from lindvb.ui import window
    for name in ("handle_key_name", "next_audio_track", "next_subtitle", "mpris_status",
                 "player_pause"):
        assert callable(getattr(window.MainWindow, name, None)), name


def test_prefs_page(monkeypatch):
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    from lindvb.channels import ChannelDB
    from lindvb.config import Settings
    from lindvb.favourites import FavouriteLists
    from lindvb.plugins import PluginManager
    from lindvb.ui.dialogs import PrefsWindow
    settings = Settings()
    db = ChannelDB()
    app = types.SimpleNamespace(settings=settings, db=db, favs=FavouriteLists(db),
                                plugins=PluginManager(settings), _dvbi_busy=False)
    win = PrefsWindow(app, None, "remote")
    try:
        assert win.stack.get_visible_child_name() == "remote"
        rp = win._remote
        rp._rows["record"][1].set_active(True)
        assert rp._learning == "record"
        rp.learnt("KEY_RED")
        assert rp._learning is None and not rp._rows["record"][1].get_active()
        rp._clear("epg")
        rp.lirc_sw.set_active(True)
        rp.save(settings)
        assert settings["remote_lirc"] is True
        assert settings["remote_bindings"] == {"KEY_RED": "record", "KEY_EPG": "",
                                               "KEY_PROGRAM": ""}
    finally:
        win.destroy()
