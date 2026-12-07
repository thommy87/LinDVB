# SPDX-License-Identifier: GPL-2.0-or-later
"""Remote controls: one set of buttons for every kind of receiver.

Linux has one interface for infrared and radio remotes, the kernel's rc-core:
the driver of a TV card's receiver and of a USB receiver turns each button into
a key code of the input layer (KEY_CHANNELUP, KEY_PLAY, KEY_OK, ...). The
mapping from the remote's scan codes to key codes is set up for the whole
system with ``ir-keytable``. LinDVB takes these key codes from three places,
all named the same way, so one binding works for each of them:

* the keyboard events of the main window: the desktop hands on every key of
  a receiver (and of a USB receiver that poses as a keyboard), as long as
  LinDVB is the active window. The hardware key code of a GDK event is the
  Linux key code + 8 on X11 and Wayland alike. X11 drops codes above 247
  (KEY_CHANNELUP, KEY_RED, KEY_EPG, ...), Wayland passes them on.
* the receivers' event devices themselves (/dev/input/eventN of rc-core):
  every key, also those X11 drops and also while another window is active.
  Needs read access to the device (group "input" on most systems).
* lircd, for receivers the kernel does not drive: its socket sends the
  button names of the lircd.conf of the remote.

A press that arrives on two of these ways at once (the window and the event
device) runs its action only once.
"""

import os
import socket
import struct
import time
from pathlib import Path

from gi.repository import GLib

from .i18n import N_
from .inputcodes import KEY_NAMES

# (action id, label); the ids of the window's own actions (win.<id>) where
# there is one, else handled in RemoteDispatcher.run
ACTION_GROUPS = [
    (N_("Playback"), [
        ("pause", N_("Play / pause")),
        ("play", N_("Play")),
        ("pause-only", N_("Pause")),
        ("stop", N_("Stop")),
        ("record", N_("Record")),
        ("back10", N_("Back 10 s")),
        ("fwd10", N_("Forward 10 s")),
        ("back60", N_("Back 1 min")),
        ("fwd60", N_("Forward 1 min")),
        ("live", N_("Back to live")),
        ("prev-item", N_("Previous (channel or playlist entry)")),
        ("next-item", N_("Next (channel or playlist entry)")),
        ("audio-next", N_("Next audio track")),
        ("subtitle-next", N_("Next subtitles")),
    ]),
    (N_("Sound"), [
        ("vol-up", N_("Volume up")),
        ("vol-down", N_("Volume down")),
        ("mute", N_("Mute")),
    ]),
    (N_("Channels"), [
        ("ch-next", N_("Next channel")),
        ("ch-prev", N_("Previous channel")),
        ("fav-next", N_("Next favourite")),
        ("fav-prev", N_("Previous favourite")),
        ("last-channel", N_("Last channel")),
        ("mode-tv", N_("TV")),
        ("mode-radio", N_("Radio")),
        ("toggle-mode", N_("Switch TV / radio")),
        ("mode-favourites", N_("Favourites")),
        ("mode-recordings", N_("Recordings")),
    ]),
    (N_("Guide and information"), [
        ("epg", N_("Programme guide (EPG)")),
        ("osd", N_("Programme info (OSD)")),
        ("teletext", N_("Teletext")),
        ("hbbtv", N_("HbbTV (red button)")),
        ("timers", N_("Timer recordings")),
    ]),
    (N_("View"), [
        ("fullscreen", N_("Full screen")),
        ("exit", N_("Back / leave full screen")),
        ("toggle-list", N_("Show / hide the channel list")),
        ("screenshot", N_("Screenshot")),
        ("vis-next", N_("Next radio visualisation")),
        ("prefs", N_("Preferences")),
        ("quit", N_("Quit LinDVB")),
    ]),
]
ACTIONS = {aid: label for _g, acts in ACTION_GROUPS for aid, label in acts}

# held down, the event device and lircd repeat these; the others run once
REPEATABLE = {"vol-up", "vol-down", "back10", "fwd10", "back60", "fwd60",
              "ch-next", "ch-prev", "fav-next", "fav-prev"}

# What the usual remotes' buttons do without any setup. Volume keys are left
# to the desktop (it changes the system volume with them already), digits,
# arrows, OK and the colour keys go the way of the keyboard (see GDK_NAMES).
DEFAULT_BINDINGS = {
    "KEY_PLAYPAUSE": "pause", "KEY_PLAY": "play", "KEY_PAUSE": "pause-only",
    "KEY_STOP": "stop", "KEY_RECORD": "record",
    "KEY_REWIND": "back10", "KEY_FASTFORWARD": "fwd10",
    "KEY_PREVIOUS": "prev-item", "KEY_NEXT": "next-item",
    "KEY_PREVIOUSSONG": "prev-item", "KEY_NEXTSONG": "next-item",
    "KEY_CHANNELUP": "ch-next", "KEY_CHANNELDOWN": "ch-prev",
    "KEY_LAST": "last-channel", "KEY_TV": "mode-tv", "KEY_RADIO": "mode-radio",
    "KEY_FAVORITES": "mode-favourites", "KEY_PVR": "mode-recordings",
    "KEY_EPG": "epg", "KEY_PROGRAM": "epg", "KEY_INFO": "osd", "KEY_TEXT": "teletext",
    "KEY_AUDIO": "audio-next", "KEY_LANGUAGE": "audio-next", "KEY_SUBTITLE": "subtitle-next",
    "KEY_FULL_SCREEN": "fullscreen", "KEY_ZOOM": "fullscreen",
    "KEY_EXIT": "exit", "KEY_BACK": "exit",
    "KEY_TIME": "timers",
}

# Linux key -> GDK key name: the keys the main window already handles on the
# keyboard (digits, arrows, Escape ...) and the keys HbbTV applications ask
# for, for presses from the event device and lircd
GDK_NAMES = {
    **{f"KEY_{n}": str(n) for n in range(10)},
    **{f"KEY_NUMERIC_{n}": str(n) for n in range(10)},
    **{f"KEY_KP{n}": f"KP_{n}" for n in range(10)},
    "KEY_UP": "Up", "KEY_DOWN": "Down", "KEY_LEFT": "Left", "KEY_RIGHT": "Right",
    "KEY_OK": "Return", "KEY_ENTER": "Return", "KEY_SELECT": "Return", "KEY_KPENTER": "KP_Enter",
    "KEY_ESC": "Escape", "KEY_EXIT": "Escape", "KEY_BACK": "XF86Back",
    "KEY_BACKSPACE": "BackSpace", "KEY_SPACE": "space",
    "KEY_PAGEUP": "Page_Up", "KEY_PAGEDOWN": "Page_Down",
    "KEY_RED": "XF86Red", "KEY_GREEN": "XF86Green", "KEY_YELLOW": "XF86Yellow",
    "KEY_BLUE": "XF86Blue", "KEY_F5": "F5", "KEY_F6": "F6", "KEY_F7": "F7", "KEY_F8": "F8",
    "KEY_PLAYPAUSE": "XF86AudioPlay", "KEY_PLAY": "XF86AudioPlay",
    "KEY_PAUSE": "XF86AudioPause", "KEY_STOP": "XF86AudioStop",
    "KEY_FASTFORWARD": "XF86AudioForward", "KEY_REWIND": "XF86AudioRewind",
    "KEY_NEXT": "XF86AudioNext", "KEY_PREVIOUS": "XF86AudioPrev",
    "KEY_KPPLUS": "KP_Add", "KEY_KPMINUS": "KP_Subtract",
}

# a press seen on one way swallows the same key on another for this long
SAME_PRESS = 0.3

EV_SYN, EV_KEY, EV_MSC = 0, 1, 4
MSC_SCAN = 4
EVENT = struct.Struct("llHHi")      # struct input_event: timeval, type, code, value

LIRC_SOCKETS = ("/run/lirc/lircd", "/var/run/lirc/lircd")


def key_name(code):
    """'KEY_CHANNELUP' for the Linux key code 402, or '' for an unknown code."""
    name = KEY_NAMES.get(code)
    return f"KEY_{name}" if name else ""


def keycode_name(hw_keycode):
    """The Linux key of a GDK key event's hardware key code (X11 and Wayland: + 8)."""
    return key_name(hw_keycode - 8) if hw_keycode and hw_keycode > 8 else ""


def key_label(key):
    """How a key is shown: 'CHANNELUP' for 'KEY_CHANNELUP', the lircd name as it is."""
    if key.startswith("KEY_"):
        return key[4:]
    if key.startswith("LIRC:"):
        return key[5:]
    return key


def bindings(settings):
    """Linux key / lircd button -> action id: the defaults with the user's
    changes on top (an empty action takes a default binding away)."""
    out = dict(DEFAULT_BINDINGS)
    for key, act in (settings.get("remote_bindings") or {}).items():
        if act:
            out[key] = act
        else:
            out.pop(key, None)
    return {k: a for k, a in out.items() if a in ACTIONS}


def overrides(binds):
    """The settings value for a full binding table: only what differs from
    DEFAULT_BINDINGS, so improved defaults reach everybody else."""
    out = {k: a for k, a in binds.items() if DEFAULT_BINDINGS.get(k) != a}
    out.update({k: "" for k in DEFAULT_BINDINGS if k not in binds})
    return out


def keys_for(binds, action):
    return sorted(k for k, a in binds.items() if a == action)


# -- receivers ------------------------------------------------------------------

def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return ""


def find_receivers(proc="/proc/bus/input/devices", sysfs="/sys/class/rc"):
    """The event devices of the rc-core receivers: [(device path, name)].

    /proc/bus/input/devices names each input device with its sysfs path; the
    receivers' paths run through .../rc/rcN/. /sys/class/rc is the second
    way in, where /proc is not readable (some sandboxes)."""
    found = {}
    text = _read(proc)
    for block in text.split("\n\n"):
        name, sysfs_path, handlers = "", "", []
        for line in block.splitlines():
            if line.startswith("N: Name="):
                name = line[8:].strip().strip('"')
            elif line.startswith("S: Sysfs="):
                sysfs_path = line[9:]
            elif line.startswith("H: Handlers="):
                handlers = line[12:].split()
        if "/rc/rc" not in sysfs_path:
            continue
        for h in handlers:
            if h.startswith("event"):
                found[f"/dev/input/{h}"] = name
    try:
        rcs = sorted(Path(sysfs).glob("rc*"))
    except OSError:
        rcs = []
    for rc in rcs:
        for inp in rc.glob("input*"):
            for ev in inp.glob("event*"):
                found.setdefault(f"/dev/input/{ev.name}", _read(inp / "name") or rc.name)
    return sorted(found.items())


class EventDevice:
    """Reads the key presses of one event device (non-blocking, in the main loop)."""

    def __init__(self, path, name, on_key, on_scan=None):
        self.path, self.name = path, name
        self.on_key, self.on_scan = on_key, on_scan
        self.error = None
        self._fd = None
        self._watch = 0
        self._buf = b""
        self._scan = None
        try:
            self._fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as e:
            self.error = e
            return
        self._watch = GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, self._fd,
                                            GLib.IOCondition.IN | GLib.IOCondition.HUP
                                            | GLib.IOCondition.ERR, self._on_io)

    @property
    def ok(self):
        return self._fd is not None

    def close(self):
        if self._watch:
            GLib.source_remove(self._watch)
            self._watch = 0
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def _on_io(self, _fd, cond):
        if cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._watch = 0
            self.close()
            return False
        try:
            data = os.read(self._fd, EVENT.size * 64)
        except BlockingIOError:
            return True
        except OSError:                          # unplugged
            self._watch = 0
            self.close()
            return False
        self.feed(data)
        return True

    def feed(self, data):
        self._buf += data
        while len(self._buf) >= EVENT.size:
            _s, _us, typ, code, value = EVENT.unpack_from(self._buf)
            self._buf = self._buf[EVENT.size:]
            if typ == EV_MSC and code == MSC_SCAN:
                self._scan = value
            elif typ == EV_KEY:
                self._scan = None
                name = key_name(code)
                if name and value in (1, 2):
                    self.on_key(name, value == 2)
            elif typ == EV_SYN:
                # a scan code without a key: the button has no key code yet
                if self._scan is not None and self.on_scan:
                    self.on_scan(self._scan & 0xFFFFFFFF, self.name)
                self._scan = None


class LircClient:
    """Button presses from lircd's socket ("<code> <repeat> <button> <remote>")."""

    def __init__(self, path, on_key):
        self.on_key = on_key
        self.path = path
        self.error = None
        self._sock = None
        self._watch = 0
        self._buf = b""
        paths = [path] if path else ([os.environ["LIRC_SOCKET_PATH"]]
                                     if os.environ.get("LIRC_SOCKET_PATH") else []) \
            + list(LIRC_SOCKETS)
        for p in paths:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
                s.connect(p)
            except OSError as e:
                self.error = e
                s.close()
                continue
            s.setblocking(False)
            self._sock, self.path, self.error = s, p, None
            self._watch = GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, s.fileno(),
                                                GLib.IOCondition.IN | GLib.IOCondition.HUP
                                                | GLib.IOCondition.ERR, self._on_io)
            break

    @property
    def ok(self):
        return self._sock is not None

    def close(self):
        if self._watch:
            GLib.source_remove(self._watch)
            self._watch = 0
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _on_io(self, _fd, cond):
        try:
            data = self._sock.recv(4096)
        except BlockingIOError:
            return True
        except OSError:
            data = b""
        if not data or cond & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._watch = 0
            self.close()
            return False
        self.feed(data)
        return True

    def feed(self, data):
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            press = parse_lirc_line(line.decode("utf-8", "replace"))
            if press:
                self.on_key(*press)


def parse_lirc_line(line):
    """('KEY_OK', repeat?) for a lircd line, None for anything else (replies)."""
    parts = line.split()
    if len(parts) != 4:
        return None
    try:
        repeat = int(parts[1], 16)
        int(parts[0], 16)
    except ValueError:
        return None
    button = parts[2]
    key = button.upper() if button.upper().startswith("KEY_") else f"LIRC:{button}"
    return key, repeat > 0


# -- dispatcher -------------------------------------------------------------------

class RemoteDispatcher:
    """Turns presses from every receiver into the main window's actions.

    ``win`` is the main window (lindvb.ui.window.MainWindow); tests pass any
    object with activate_action, hbbtv, handle_key_name and is_active."""

    def __init__(self, win, settings):
        self.win = win
        self.settings = settings
        self.binds = {}
        self.devices = []
        self.lirc = None
        self.learner = None              # (on_key(key), on_scan(scan, name))
        self._owner = {}                 # key -> (source, time of the last press)
        self._rescan = 0
        self.reload()

    # -- setup --------------------------------------------------------------------
    def reload(self):
        """After the preferences changed: bindings, receivers and lircd anew."""
        self.binds = bindings(self.settings)
        self.close()
        if self.settings.get("remote_evdev", True):
            self._open_devices()
            self._rescan = GLib.timeout_add_seconds(5, self._on_rescan)
        if self.settings.get("remote_lirc", False):
            self._connect_lirc()

    def close(self):
        for d in self.devices:
            d.close()
        self.devices = []
        if self._rescan:
            GLib.source_remove(self._rescan)
            self._rescan = 0
        if self.lirc is not None:
            self.lirc.close()
            self.lirc = None

    def _open_devices(self):
        have = {d.path for d in self.devices if d.ok or d.error}
        for path, name in find_receivers():
            if path not in have:
                self.devices.append(EventDevice(path, name,
                                                lambda k, r: self.press(k, "evdev", r),
                                                self._on_scan))

    def _connect_lirc(self):
        self.lirc = LircClient(self.settings.get("remote_lirc_socket", ""),
                               lambda k, r: self.press(k, "lirc", r))

    def _on_rescan(self):
        """Receivers plugged in later, a restarted lircd."""
        self.devices = [d for d in self.devices if d.ok or d.error]
        self._open_devices()
        if self.settings.get("remote_lirc", False) and (self.lirc is None or not self.lirc.ok):
            self._connect_lirc()
        return True

    def status(self):
        """[(name, path, error or None)] of the receivers found, for the preferences."""
        return [(d.name, d.path, d.error) for d in self.devices]

    def _on_scan(self, scan, name):
        if self.learner is not None and self.learner[1] is not None:
            self.learner[1](scan, name)

    # -- presses ------------------------------------------------------------------
    def _same_press(self, key, source):
        """True when another way delivered this key just now (one press, two ways)."""
        now = time.monotonic()
        owner = self._owner.get(key)
        if owner and owner[0] != source and now - owner[1] < SAME_PRESS:
            return True
        self._owner[key] = (source, now)
        return False

    def duplicate(self, hw_keycode):
        """True for a key event of the main window that the event device has
        already delivered (the same press of a receiver, a second time)."""
        key = keycode_name(hw_keycode)
        return bool(key) and self.learner is None and self._same_press(key, "keyboard")

    def keyboard(self, hw_keycode):
        """A key event of the main window. True when a binding took it (or it
        was a duplicate); False lets the window handle the key as before."""
        key = keycode_name(hw_keycode)
        if not key or self.learner is not None:
            return False                 # the preferences listen themselves
        if self._same_press(key, "keyboard"):
            return True
        act = self.binds.get(key)
        if act is None:
            return False
        self.run(act)
        return True

    def press(self, key, source, repeat=False):
        """A press from an event device or lircd. True when something took it."""
        if self.learner is not None:
            if not repeat:
                self.learner[0](key)
            return True
        if self._same_press(key, source):
            return True
        if not self._press(key, source, repeat):
            self._owner.pop(key, None)   # nobody took it: the window's own way may
            return False
        return True

    def _press(self, key, source, repeat):
        win = self.win
        if source != "keyboard" and not self.settings.get("remote_background", True) \
                and not win.is_active():
            return False
        act = self.binds.get(key)
        gdk = GDK_NAMES.get(key)
        hb = getattr(win, "hbbtv", None)
        # a running HbbTV application gets the keys it asked for first
        if gdk and hb is not None and hb.app_running and hb.handle_key(gdk):
            return True
        if act is not None:
            if repeat and act not in REPEATABLE:
                return True
            self.run(act)
            return True
        if gdk:
            if repeat and gdk not in ("Up", "Down", "Left", "Right", "Page_Up", "Page_Down"):
                return True
            return bool(win.handle_key_name(gdk))
        return False

    def run(self, act):
        win = self.win
        special = {
            "play": lambda: win.player_pause() if win.mpris_status() != "Playing" else None,
            "pause-only": lambda: win.player_pause() if win.mpris_status() == "Playing" else None,
            "audio-next": lambda: win.next_audio_track(),
            "subtitle-next": lambda: win.next_subtitle(),
            "exit": lambda: win.handle_key_name("Escape"),
            "quit": lambda: win.get_application().quit(),
        }
        fn = special.get(act)
        if fn is not None:
            fn()
        else:
            win.activate_action(f"win.{act}", None)
