# SPDX-License-Identifier: GPL-2.0-or-later
"""The "Remote control" page of the preferences: the receivers LinDVB reads,
lircd, the desktop media controls (MPRIS) and the buttons of the remote with
an action each, learnt by pressing them (like the .remote files of DVBViewer)."""

import os
import time

from gi.repository import Gtk

from .. import remote
from ..i18n import _


def _sandbox_hint():
    """What gives a sandboxed LinDVB the receivers' event devices."""
    if os.environ.get("SNAP"):
        return _("In the Snap: sudo snap connect lindvb:raw-input")
    return ""


class RemotePrefs:
    """Builds the remote control settings into a preferences page and saves them.

    *row(group, label, widget, hint)* and *group(page, heading)* are the
    preferences window's own helpers, so the page looks like the others.
    """

    def __init__(self, app, window, page, group, row):
        self.app = app
        self.window = window
        s = app.settings
        self.binds = remote.bindings(s)
        self._learning = None            # action id while a button is learnt
        self._rows = {}                  # action id -> (keys box, learn button)
        self._learnt_at = 0.0

        g = group(page, _("Receivers"))
        self.evdev_sw = row(g, _("Read the receivers directly"), Gtk.Switch(
            active=bool(s.get("remote_evdev", True))),
            _("IR and radio receivers of TV cards and USB sticks driven by the kernel "
              "(rc-core). Every button arrives, also while another window is active. "
              "Needs read access to /dev/input (group \"input\")."))
        self.background_sw = row(g, _("Also while another window is active"), Gtk.Switch(
            active=bool(s.get("remote_background", True))),
            _("Off: the remote only works while LinDVB is the active window."))
        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=["lv-hint"],
                                margin_start=12, margin_end=12, margin_top=6, margin_bottom=8)
        g.append(self.status)
        self.lirc_sw = row(g, _("Receive from lircd"), Gtk.Switch(
            active=bool(s.get("remote_lirc", False))),
            _("For receivers the kernel does not drive."))
        self.lirc_entry = row(g, _("lircd socket"), Gtk.Entry(
            text=s.get("remote_lirc_socket", ""), placeholder_text="/run/lirc/lircd"),
            _("Empty: $LIRC_SOCKET_PATH or /run/lirc/lircd."))
        self.mpris_sw = row(g, _("Desktop media controls (MPRIS)"), Gtk.Switch(
            active=bool(s.get("mpris", True))),
            _("Play, pause, next and previous from the desktop's media controls and the "
              "keyboard's media keys, also while LinDVB is in the background. Takes "
              "effect after a restart."))
        self._update_status()

        intro = Gtk.Label(
            label=_("Click \"Learn\" and press the button on the remote. Digits, arrows, "
                    "OK, Back and the colour keys work without being learnt. A button that "
                    "does nothing has no key code yet: set up the key map with ir-keytable "
                    "(\"ir-keytable -t\" shows the scan codes)."),
            xalign=0, wrap=True, css_classes=["lv-hint"], margin_top=8)
        page.append(intro)
        for heading, actions in remote.ACTION_GROUPS:
            g = group(page, _(heading))
            for aid, label in actions:
                self._action_row(g, aid, _(label))
        reset = Gtk.Button(label=_("Default Buttons"), halign=Gtk.Align.START,
                           tooltip_text=_("Reset all buttons to the defaults"))
        reset.connect("clicked", lambda _b: self._reset())
        page.append(reset)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_window_key)
        window.add_controller(keys)
        self._refresh()

    # -- rows -----------------------------------------------------------------
    def _action_row(self, g, aid, label):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-row"])
        row = Gtk.Box(spacing=12)
        outer.append(row)
        row.append(Gtk.Label(label=label, xalign=0, wrap=True, hexpand=True,
                             valign=Gtk.Align.CENTER))
        caps = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        row.append(caps)
        learn = Gtk.ToggleButton(label=_("Learn"), valign=Gtk.Align.CENTER)
        learn.connect("toggled", lambda b: self._on_learn(aid, b.get_active()))
        row.append(learn)
        clear = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER,
                           css_classes=["flat"], tooltip_text=_("Remove the buttons"))
        clear.connect("clicked", lambda _b: self._clear(aid))
        row.append(clear)
        hint = Gtk.Label(xalign=0, wrap=True, visible=False, css_classes=["lv-hint"],
                         margin_top=4)
        outer.append(hint)
        g.append(outer)
        self._rows[aid] = (caps, learn, hint)

    def _refresh(self):
        for aid, (caps, _learn, _hint) in self._rows.items():
            while (child := caps.get_first_child()) is not None:
                caps.remove(child)
            keys = remote.keys_for(self.binds, aid)
            if not keys:
                caps.append(Gtk.Label(label="—", css_classes=["lv-hint"]))
            for k in keys:
                caps.append(Gtk.Label(label=remote.key_label(k), css_classes=["lv-keycap"]))

    def _clear(self, aid):
        self.binds = {k: a for k, a in self.binds.items() if a != aid}
        self._refresh()

    def _reset(self):
        self._stop_learning()
        self.binds = dict(remote.DEFAULT_BINDINGS)
        self._refresh()

    # -- learning -------------------------------------------------------------
    def _dispatcher(self):
        return getattr(getattr(self.app, "window", None), "remote", None)

    def _on_learn(self, aid, active):
        if not active:
            if self._learning == aid:
                self._stop_learning()
            return
        if self._learning and self._learning != aid:
            self._rows[self._learning][1].set_active(False)
        self._learning = aid
        _caps, learn, hint = self._rows[aid]
        learn.set_label(_("Press a button…"))
        hint.set_text(_("Press the button for \"{action}\" on the remote, or click again "
                        "to cancel.").format(action=_(remote.ACTIONS[aid])))
        hint.set_visible(True)
        d = self._dispatcher()
        if d is not None:
            d.learner = (self.learnt, self._unmapped)

    def _stop_learning(self):
        aid, self._learning = self._learning, None
        d = self._dispatcher()
        if d is not None and d.learner is not None and d.learner[0] == self.learnt:
            d.learner = None
        if aid:
            _caps, learn, hint = self._rows[aid]
            learn.set_active(False)
            learn.set_label(_("Learn"))
            hint.set_visible(False)

    def learnt(self, key):
        """A button pressed while learning: it runs the action being learnt
        (and no other one any more)."""
        aid = self._learning
        if not aid or not key:
            return
        self.binds[key] = aid
        self._learnt_at = time.monotonic()
        self._stop_learning()
        self._refresh()

    def _unmapped(self, scan, name):
        if self._learning:
            self._rows[self._learning][2].set_text(
                _("{receiver} sent scan code {code:#x} without a key code. Assign one with "
                  "ir-keytable, then learn it here.").format(receiver=name, code=scan))

    def _on_window_key(self, _ctl, _keyval, code, _state):
        if not self._learning:
            # the same press once more, from the desktop: not for the buttons
            return time.monotonic() - self._learnt_at < remote.SAME_PRESS
        key = remote.keycode_name(code)
        if key:
            self.learnt(key)
        return True

    # -- status ---------------------------------------------------------------
    def _update_status(self):
        d = self._dispatcher()
        found = d.status() if d is not None and d.devices else \
            [(name, path, None) for path, name in remote.find_receivers()]
        lines = []
        for name, path, error in found:
            if isinstance(error, PermissionError):
                state = _("no access")
            elif error is not None:
                state = str(error)
            elif d is not None and d.devices:
                state = _("in use")
            else:
                state = _("found")
            lines.append(f"{name} ({path}): {state}")
        if not lines:
            lines.append(_("No receiver of the kernel (rc-core) found."))
        if any(isinstance(e, PermissionError) for _n, _p, e in found):
            lines.append(_("For access: sudo usermod -aG input $USER, then log in again."))
            if _sandbox_hint():
                lines.append(_sandbox_hint())
        lirc = getattr(d, "lirc", None)
        if lirc is not None:
            lines.append(_("lircd: connected ({path})").format(path=lirc.path) if lirc.ok
                         else _("lircd: not reachable"))
        self.status.set_text("\n".join(lines))

    # -- save -----------------------------------------------------------------
    def close(self):
        self._stop_learning()

    def save(self, s):
        self._stop_learning()
        s["remote_evdev"] = self.evdev_sw.get_active()
        s["remote_background"] = self.background_sw.get_active()
        s["remote_lirc"] = self.lirc_sw.get_active()
        s["remote_lirc_socket"] = self.lirc_entry.get_text().strip()
        s["mpris"] = self.mpris_sw.get_active()
        s["remote_bindings"] = remote.overrides(self.binds)

    def apply(self, _s):
        d = self._dispatcher()
        if d is not None:
            d.reload()
