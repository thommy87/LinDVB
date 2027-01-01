# SPDX-License-Identifier: GPL-2.0-or-later
"""Keep the computer (and, during playback, the screen) awake.

Every way that works is used, because desktops differ in which one they
honour:

* systemd-logind ``Inhibit("sleep:idle", ..., "block")`` on the system bus
  (recordings only): standby waits until the recording ends, whatever the
  desktop. Works for native packages (polkit lets the active session block
  sleep), in the Flatpak (``--system-talk-name=org.freedesktop.login1``) and
  in the Snap once the ``shutdown`` interface is connected.
* ``Gtk.Application.inhibit``: the GNOME session manager or the XDG desktop
  portal (also inside Flatpak and Snap).
* ``org.freedesktop.ScreenSaver.Inhibit`` on the session bus (playback only):
  KDE Plasma, Xfce, Cinnamon, MATE, LXQt and others, which do not always
  act on the GTK/portal request (Flatpak: ``--talk-name``, Snap:
  ``screen-inhibit-control``).
"""

import os

from gi.repository import Gio, GLib

LOGIND = ("org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager")
SCREENSAVER = ("org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
               "org.freedesktop.ScreenSaver")


def _debug(text):
    try:
        from . import debuglog
        debuglog.write("Power", text)
    except Exception:                   # noqa: BLE001 - logging must not fail the lock
        pass


def logind_inhibit(what, why, mode="block"):
    """File descriptor of a logind inhibitor lock, or None. Closing it ends
    the lock."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        res, fds = bus.call_with_unix_fd_list_sync(
            *LOGIND, "Inhibit", GLib.Variant("(ssss)", (what, "LinDVB", why, mode)),
            GLib.VariantType.new("(h)"), Gio.DBusCallFlags.NONE, 3000, None, None)
        return fds.get(res.unpack()[0])
    except GLib.Error as e:
        _debug(f"no logind inhibitor ({what}): {e.message}")
        return None


def screensaver_inhibit(why):
    """(connection, cookie) of an org.freedesktop.ScreenSaver lock, or None."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(*SCREENSAVER, "Inhibit", GLib.Variant("(ss)", ("LinDVB", why)),
                            GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 3000, None)
        return bus, res.unpack()[0]
    except GLib.Error as e:
        _debug(f"no org.freedesktop.ScreenSaver inhibitor: {e.message}")
        return None


def screensaver_uninhibit(lock):
    bus, cookie = lock
    try:
        bus.call_sync(*SCREENSAVER, "UnInhibit", GLib.Variant("(u)", (cookie,)),
                      None, Gio.DBusCallFlags.NONE, 3000, None)
    except GLib.Error as e:
        _debug(f"org.freedesktop.ScreenSaver UnInhibit: {e.message}")


class PowerGuard:
    """Holds the locks while :meth:`set` was last called with True.

    *screen*: also keep the screen on (playback); otherwise only standby is
    held off (recordings, which run with the screen saver on)."""

    def __init__(self, app, why, screen=False, window=None):
        self.app = app
        self.why = why
        self.screen = screen
        self.window = window
        self._fd = None
        self._cookie = 0
        self._saver = None
        self.held = False

    def set(self, on):
        if getattr(self.app, "inhibit", None) is None:
            return                      # no application (tests, command line tools)
        if on and not self.held:
            self.held = True
            if not self.screen:
                self._fd = logind_inhibit("sleep:idle", self.why)
            self._cookie = self._gtk_inhibit()
            if self.screen:
                self._saver = screensaver_inhibit(self.why)
            _debug(f"on: {self.why} (logind {self._fd is not None}, "
                   f"session {bool(self._cookie)}, screensaver {self._saver is not None})")
        elif not on and self.held:
            self.held = False
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
            if self._cookie:
                try:
                    self.app.uninhibit(self._cookie)
                except Exception:       # noqa: BLE001 - the app may be going away
                    pass
                self._cookie = 0
            if self._saver is not None:
                screensaver_uninhibit(self._saver)
                self._saver = None
            _debug(f"off: {self.why}")

    def _gtk_inhibit(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
            flags = Gtk.ApplicationInhibitFlags.SUSPEND
            if self.screen:
                flags |= Gtk.ApplicationInhibitFlags.IDLE
            return self.app.inhibit(self.window, flags, self.why) or 0
        except Exception as e:          # noqa: BLE001 - no session manager or portal
            _debug(f"no session inhibitor: {e}")
            return 0
