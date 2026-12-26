# SPDX-License-Identifier: GPL-2.0-or-later
"""The "Report a Problem" window (☰ ▸ Report a Problem…).

Title, what happened, what was expected, an optional GitHub user name and the
diagnostics, shown in full and editable. Nothing leaves the computer before
the user presses a button, and then only what the window shows:

* Send report: the mail program opens with the report to the project's
  feedback address (without a mail program: the text is copied).
* Open on GitHub: the report is saved in a file to attach, and the issue form
  opens with title and description filled in.

The text and addresses are built in lindvb.problemreport.
"""

from pathlib import Path

from gi.repository import Gdk, Gio, GLib, Gtk

from .. import debuglog
from .. import problemreport as pr
from ..i18n import _

CSS = """
.lv-report-preview { font-family: monospace; font-size: 0.9em; }
.lv-report-field { border: 1px solid alpha(currentColor, 0.25); border-radius: 6px; }
"""
_css_done = False


def _install_css():
    global _css_done
    if _css_done:
        return
    provider = Gtk.CssProvider()
    if hasattr(provider, "load_from_string"):       # GTK 4.12
        provider.load_from_string(CSS)
    else:
        provider.load_from_data(CSS.encode())
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _css_done = True


def _label(text, classes=(), **kw):
    lbl = Gtk.Label(label=text, xalign=0, wrap=True, css_classes=list(classes), **kw)
    lbl.set_max_width_chars(80)
    return lbl


def _text_field(height):
    view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=6, bottom_margin=6,
                        left_margin=8, right_margin=8, accepts_tab=False)
    sw = Gtk.ScrolledWindow(child=view, min_content_height=height,
                            hscrollbar_policy=Gtk.PolicyType.NEVER,
                            css_classes=["lv-report-field"])
    return view, sw


def _text(view):
    buf = view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)


class ProblemReportWindow(Gtk.Window):
    def __init__(self, app, parent=None):
        super().__init__(title=_("Report a Problem"), transient_for=parent, modal=True,
                         default_width=680, default_height=820)
        _install_css()
        self.add_css_class("lindvb")
        self.app = app
        self.settings = app.settings
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_start=16,
                      margin_end=16, margin_top=12, margin_bottom=12)
        box.append(_label(_("Describe what went wrong. Nothing is sent until you choose "
                            "\u201cSend Report\u201d, and then only what this window shows.")))

        box.append(_label(_("Title"), margin_top=6))
        self.title_entry = Gtk.Entry()
        self.title_entry.connect("changed", lambda *_: self._update_buttons())
        box.append(self.title_entry)

        box.append(_label(_("What happened"), margin_top=6))
        self.what_view, sw = _text_field(90)
        self.what_view.get_buffer().connect("changed", lambda *_: self._update_buttons())
        box.append(sw)

        box.append(_label(_("What you expected (optional)"), margin_top=6))
        self.expected_view, sw = _text_field(50)
        box.append(sw)

        box.append(_label(_("GitHub user name (optional)"), margin_top=6))
        self.user_entry = Gtk.Entry(text=self.settings.get("report_github_user", ""),
                                    width_chars=30, halign=Gtk.Align.START,
                                    placeholder_text="@")
        self.user_entry.connect("changed", lambda *_: self._update_buttons())
        box.append(self.user_entry)
        box.append(_label(_("Only to mention you if the report is published on GitHub."),
                          ["dim-label", "caption"]))

        self.diag_check = Gtk.CheckButton(label=_("Include diagnostics"), active=True,
                                          margin_top=6)
        self.diag_check.connect("toggled", lambda *_: self._on_diag_toggled())
        box.append(self.diag_check)

        # debug mode off: offer it, a log of what LinDVB does helps the most
        self.debug_bar = Gtk.Box(spacing=8)
        self.debug_bar.append(_label(_("Debug mode is off, so only the last messages of this "
                                       "run are included. For a fuller report, turn it on, "
                                       "repeat what went wrong and report it then."),
                                     ["dim-label"], hexpand=True))
        on = Gtk.Button(label=_("Turn On Debug Mode"), valign=Gtk.Align.CENTER)
        on.connect("clicked", lambda *_: self._debug_on())
        self.debug_bar.append(on)
        box.append(self.debug_bar)

        self.diag_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8,
                                      bottom_margin=8, left_margin=8, right_margin=8,
                                      css_classes=["lv-report-preview"])
        self.diag_sw = Gtk.ScrolledWindow(child=self.diag_view, vexpand=True,
                                          min_content_height=220,
                                          hscrollbar_policy=Gtk.PolicyType.NEVER,
                                          css_classes=["lv-report-field"])
        box.append(self.diag_sw)
        box.append(_label(_("\u201cSend Report\u201d sends the details as shown; you can edit "
                            "or delete anything in them. \u201cOpen on GitHub\u201d saves them in "
                            "a file to attach there; they are never put into the link."),
                          ["dim-label", "caption"]))
        box.append(_label(_("The report goes privately to the LinDVB team by e-mail. If it is "
                            "a real problem, we may publish it on GitHub together with your "
                            "description and the diagnostics to keep track of it, so leave out "
                            "anything confidential."), margin_top=8))

        buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=10)
        self.github_btn = Gtk.Button(label=_("Open on GitHub"))
        self.github_btn.connect("clicked", lambda *_: self._open_github())
        self.send_btn = Gtk.Button(label=_("Send Report"), css_classes=["suggested-action"])
        self.send_btn.connect("clicked", lambda *_: self._send())
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect("clicked", lambda *_: self.close())
        for b in (self.github_btn, self.send_btn, cancel):
            buttons.append(b)
        box.append(buttons)

        self.set_child(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER))
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        self._fill_diagnostics()
        self._update_buttons()
        self.title_entry.grab_focus()

    # -- contents ---------------------------------------------------------------
    def _fill_diagnostics(self):
        win = getattr(self.app, "window", None)
        channel = getattr(win, "current", None)
        player = getattr(win, "player", None)
        playing = "" if channel is not None else (getattr(player, "uri", None) or "")
        self.diag_view.get_buffer().set_text(pr.diagnostics(channel=channel, playing=playing))
        self.debug_bar.set_visible(not debuglog.enabled() and self.diag_check.get_active())

    def report(self):
        """The report as the window shows it now."""
        return pr.Report(title=self.title_entry.get_text(), what=_text(self.what_view),
                         expected=_text(self.expected_view),
                         github_user=self.user_entry.get_text(),
                         diagnostics=_text(self.diag_view) if self.diag_check.get_active() else "")

    def _update_buttons(self):
        r = self.report()
        typed = r.github_user.strip()
        ok_user = not typed or bool(pr.github_user(typed))
        if ok_user:
            self.user_entry.remove_css_class("error")
        else:
            self.user_entry.add_css_class("error")
        ready = r.ready() and ok_user
        self.send_btn.set_sensitive(ready)
        self.github_btn.set_sensitive(ready)

    def _on_diag_toggled(self):
        on = self.diag_check.get_active()
        self.diag_sw.set_sensitive(on)
        self.debug_bar.set_visible(on and not debuglog.enabled())

    def _debug_on(self):
        self.settings["debug_mode"] = True
        self.settings.save()
        debuglog.configure(self.settings)
        self._fill_diagnostics()

    def _remember_user(self):
        user = pr.github_user(self.user_entry.get_text())
        if user != self.settings.get("report_github_user", ""):
            self.settings["report_github_user"] = user
            self.settings.save()

    def _on_key(self, _ctl, keyval, _code, _state):
        if keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    # -- sending -------------------------------------------------------------------
    def _send(self):
        report = self.report()
        self._remember_user()
        debuglog.log("problem report: opening the mail program")

        def launched(launcher, res):
            try:
                launcher.launch_finish(res)
            except GLib.Error:
                self._copy_instead(report)
                return
            self._sent(_("Your e-mail program has the report"),
                       _("Send the prepared message to {address} to finish. LinDVB sends "
                         "nothing by itself.").format(address=pr.mail(report)[0]))
        Gtk.UriLauncher.new(pr.mailto(report)).launch(self, None, launched)

    def _copy_instead(self, report):
        address, subject, body = pr.mail(report)
        self.get_display().get_clipboard().set(body)
        self._sent(_("No e-mail program could be opened"),
                   _("The report is copied. Paste it into a message to {address} with the "
                     "subject \u201c{subject}\u201d.").format(address=address, subject=subject))

    def _open_github(self):
        report = self.report()
        self._remember_user()
        if not report.diagnostics.strip():
            self._launch_issue(report, "")
            return
        dlg = Gtk.FileDialog(title=_("Save the report to attach"),
                             initial_name=pr.file_name())

        def chosen(d, res):
            try:
                target = d.save_finish(res).get_path()
            except GLib.Error:
                return
            try:
                pr.save(report, target)
            except OSError as e:
                from .common import message
                message(self, _("Could not save {name}").format(name=Path(target).name), str(e))
                return
            self._launch_issue(report, Path(target).name)
        dlg.save(self, None, chosen)

    def _launch_issue(self, report, attachment):
        Gtk.UriLauncher.new(pr.github_url(report, attachment)).launch(self, None, None)
        detail = (_("Attach {name} to the issue (drag it into the Diagnostics box), "
                    "then submit it.").format(name=attachment) if attachment else
                  _("Check the issue and submit it."))
        self._sent(_("The issue form opens in your browser"), detail)

    def _sent(self, text, detail):
        dlg = Gtk.AlertDialog(message=text, detail=detail, buttons=[_("Close")])
        parent = self.get_transient_for()
        dlg.show(parent)
        self.close()


def show(app, parent=None):
    win = ProblemReportWindow(app, parent)
    win.present()
    return win
