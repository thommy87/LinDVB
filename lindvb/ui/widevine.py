# SPDX-License-Identifier: GPL-2.0-or-later
"""The Widevine section of Preferences › Internet: which Widevine module
LinDVB uses for protected internet channels, and downloading it from Google
when no browser brings one (lindvb.widevine)."""

import threading

from gi.repository import GLib, Gtk

from .. import widevine
from ..i18n import _


class WidevinePanel(Gtk.Box):
    """Status of the Widevine module, with Download and Remove."""

    def __init__(self, app, row):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-group"])
        self.app = app
        self.append(Gtk.Label(label=_(
            "Some internet channels are protected with Google's Widevine DRM. LinDVB plays "
            "them with Google's Widevine module, the one Chrome and Firefox use. It is not part "
            "of LinDVB: LinDVB uses the one of an installed Chrome, Chromium or Firefox, or "
            "downloads it from Google once if you agree. On Linux the module only gets the "
            "keys services allow for software playback (Widevine L3), often SD or 720p."),
            xalign=0, wrap=True, css_classes=["lv-hint"], margin_top=8, margin_bottom=4))
        box = Gtk.Box(spacing=6)
        self.download_btn = Gtk.Button(label=_("Download from Google…"))
        self.download_btn.connect("clicked", lambda *_: self._ask_download())
        self.remove_btn = Gtk.Button(label=_("Remove"))
        self.remove_btn.connect("clicked", lambda *_: self._remove())
        box.append(self.download_btn)
        box.append(self.remove_btn)
        self.state = Gtk.Label(xalign=0, wrap=True, css_classes=["lv-hint"])
        holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        holder.append(box)
        row(self, _("Widevine module"), holder, None)
        self.append(self.state)
        self._busy = False
        self.refresh()

    def refresh(self):
        st = widevine.status()
        cdm = st["cdm"]
        if not st["element"]:
            text = _("This LinDVB package has no Widevine decryptor, so protected channels "
                     "cannot play.")
        elif not st["arch"]:
            text = _("Google offers no Widevine module for this processor.")
        elif cdm is None:
            text = _("No Widevine module found. Install Chrome or Firefox, or download it "
                     "from Google.")
        else:
            path, where, version = cdm
            text = _("In use: version {v} ({where})").format(
                v=version or "?", where=where) + f"\n{path}"
        self.state.set_text(text)
        self.download_btn.set_sensitive(st["element"] and st["arch"] and not self._busy)
        self.download_btn.set_label(_("Update from Google…") if st["own"]
                                    else _("Download from Google…"))
        self.remove_btn.set_visible(st["own"])
        self.remove_btn.set_sensitive(not self._busy)

    def _ask_download(self):
        dlg = Gtk.AlertDialog(
            message=_("Download Google's Widevine module?"),
            detail=_("LinDVB downloads the Widevine Content Decryption Module (about 22 MB) "
                     "from Google's update server, the same file Chrome and Firefox download. "
                     "It is proprietary software by Google, under Google's terms, and not part "
                     "of LinDVB. LinDVB keeps it in your personal data folder and loads it only "
                     "for channels protected with Widevine."),
            buttons=[_("Cancel"), _("Download")], cancel_button=0, default_button=1)
        dlg.choose(self.get_root(), None, self._answered)

    def _answered(self, dlg, res):
        try:
            if dlg.choose_finish(res) != 1:
                return
        except GLib.Error:
            return
        self._busy = True
        self.refresh()
        self.state.set_text(_("Downloading…"))

        def progress(done, total):
            if total:
                GLib.idle_add(self.state.set_text, _("Downloading… {p} %").format(
                    p=min(100, done * 100 // total)))

        def work():
            try:
                widevine.download(progress)
                error = None
            except (OSError, widevine.WidevineError) as e:
                error = str(e)
            GLib.idle_add(self._done, error)
        threading.Thread(target=work, name="lindvb-widevine", daemon=True).start()

    def _done(self, error):
        self._busy = False
        self.refresh()
        if error:
            self.state.set_text(_("The download failed: {e}").format(e=error))
        return False

    def _remove(self):
        widevine.remove_own()
        self.refresh()
