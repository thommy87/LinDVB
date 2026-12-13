# SPDX-License-Identifier: GPL-2.0-or-later
"""Reception log window (☰ ▸ Reception Log…, or Channel Analysis ▸ Signal).

Shows what lindvb.receptionlog wrote: for the last day, week or month and for
one channel or all, the availability (minutes without picture errors, lost
lock or very weak signal), C/N and quality over time, errored minutes per
hour or day, and the incidents with their channels. Logging is switched on
here too; the CSV can be exported.
"""

import time

from gi.repository import Gdk, Gio, GLib, Gtk

from .. import receptionlog as rl
from ..i18n import _, strftime as ui_strftime
from .analysis import KV, Table, _install_css, card, duration, label, num
from .charts import BAD, FAIR, GOOD, Chart

PERIODS = [(1, 600, _("Last 24 hours")), (7, 3600, _("Last 7 days")),
           (31, 4 * 3600, _("Last 31 days"))]


class ReceptionLogWindow(Gtk.Window):
    def __init__(self, app, parent=None, channel_name=None):
        super().__init__(title=_("Reception Log"), transient_for=None, default_width=1100,
                         default_height=820)
        _install_css()
        self.add_css_class("lindvb")
        self.add_css_class("lv-analysis")
        self.app = app
        self.log = rl.ReceptionLog()
        self._channels = []
        self._want = channel_name
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-an-body"])
        bar = Gtk.Box(spacing=10, css_classes=["lv-an-bar"])
        self.period_dd = Gtk.DropDown.new_from_strings([t for _d, _b, t in PERIODS])
        self.period_dd.set_selected(1)
        self.period_dd.connect("notify::selected", lambda *_: self.refresh())
        bar.append(self.period_dd)
        self.chan_dd = Gtk.DropDown.new_from_strings([_("All channels")])
        self.chan_dd.connect("notify::selected", lambda *_: self._show())
        bar.append(self.chan_dd)
        bar.append(Gtk.Box(hexpand=True))
        bar.append(label(_("Log reception"), valign=Gtk.Align.CENTER))
        self.log_sw = Gtk.Switch(active=bool(app.settings.get("reception_log")),
                                 valign=Gtk.Align.CENTER,
                                 tooltip_text=_("One line a minute for the channel you watch, "
                                                "kept 31 days"))
        self.log_sw.connect("notify::active", self._on_switch)
        bar.append(self.log_sw)
        for icon, tip, fn in (("view-refresh-symbolic", _("Refresh"), self.refresh),
                              ("document-save-symbolic", _("Export as CSV…"), self._save),
                              ("folder-open-symbolic", _("Open log folder"), self._open_folder)):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.connect("clicked", lambda *_a, fn=fn: fn())
            bar.append(b)
        outer.append(bar)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=14,
                       margin_end=14, margin_top=12, margin_bottom=12)
        self.empty = label("", ["lv-dim"], wrap=True)
        body.append(self.empty)
        row = Gtk.Box(spacing=12)
        c = card(_("Summary"))
        self.kv = KV()
        for key, name in (("span", _("Logged")), ("availability", _("Availability")),
                          ("errored", _("Errored minutes")), ("lock_lost", _("Lock lost")),
                          ("unc", _("Uncorrectable blocks")), ("cnr", _("C/N mean / lowest")),
                          ("quality", _("Mean quality")), ("ber", _("Worst bit error rate")),
                          ("worst", _("Worst minute")), ("channels", _("Channels"))):
            self.kv.row(key, name)
        c.append(self.kv)
        c.set_size_request(340, -1)
        row.append(c)
        charts_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, hexpand=True)
        c = card(_("Carrier to noise ratio (lowest, mean, highest)"))
        self.cn_title = c.get_first_child().get_first_child()
        self.cn_chart = Chart(height=150, unit="dB")
        c.append(self.cn_chart)
        charts_box.append(c)
        c = card(_("Errored minutes"))
        self.err_chart = Chart(height=90, y_min=0)
        c.append(self.err_chart)
        charts_box.append(c)
        row.append(charts_box)
        body.append(row)
        c = card(_("Incidents"))
        self.inc = Table([(_("Start"), "text", 0, False), (_("Duration"), "text", 0, False),
                          (_("Channels"), "text", 0, True), (_("Lock lost"), "text", 1, False),
                          (_("Blocks"), "text", 1, False), (_("Lowest C/N"), "text", 1, False),
                          (_("Lowest quality"), "text", 1, False)])
        sc = Gtk.ScrolledWindow(min_content_height=180, vexpand=True)
        sc.set_child(self.inc)
        c.append(sc)
        body.append(c)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(body)
        outer.append(scroll)
        self.set_child(outer)
        key = Gtk.EventControllerKey()
        key.connect("key-pressed", lambda _c, kv, _k, _s: kv == Gdk.KEY_Escape and (self.close() or True))
        self.add_controller(key)
        self._timer = GLib.timeout_add_seconds(60, lambda: (self.refresh(), True)[1])
        self.connect("close-request", lambda *_: (GLib.source_remove(self._timer), False)[1])
        self.refresh()

    # -- data ----------------------------------------------------------------------
    @property
    def period(self):
        return PERIODS[self.period_dd.get_selected()]

    def refresh(self):
        # (the minute being counted right now is written when it is over)
        days, _b, _t = self.period
        self.rows = self.log.read(days)
        cur = self._selected_name()
        self._channels = rl.logged_channels(self.rows)
        names = []
        for name, _mux, _n in self._channels:
            if name not in names:
                names.append(name)
        self._names = names
        self.chan_dd.set_model(Gtk.StringList.new([_("All channels")] + names))
        want = self._want or cur
        self._want = None
        if want in names:
            self.chan_dd.set_selected(names.index(want) + 1)
        self._show()

    def _selected_name(self):
        i = self.chan_dd.get_selected()
        names = getattr(self, "_names", [])
        return names[i - 1] if 0 < i <= len(names) else None

    def _filtered(self):
        name = self._selected_name()
        return [r for r in self.rows if r.get("channel") == name] if name else self.rows

    def _show(self):
        rows = self._filtered()
        days, bucket, _t = self.period
        now = time.time()
        s = rl.summary(rows)
        if not rows:
            self.empty.set_text(
                _("Nothing logged in this period.") + " " +
                (_("Logging is on: a line is written every minute while a DVB channel plays.")
                 if self.app.settings.get("reception_log") else
                 _("Switch on \"Log reception\" to record the reception of the channels you watch.")))
            self.empty.set_visible(True)
        else:
            self.empty.set_visible(False)
        fmt = "%d.%m. %H:%M"
        self.kv.set("span", _("{n} minutes, {a} – {b}").format(
            n=s["minutes"], a=time.strftime(fmt, time.localtime(s["first"])),
            b=time.strftime(fmt, time.localtime(s["last"]))) if rows else "–")
        self.kv.set("availability", num(s.get("availability"), 2, "%") if rows else "–")
        self.kv.set("errored", str(s.get("errored_minutes", "–")))
        self.kv.set("lock_lost", str(s.get("lock_lost", "–")))
        self.kv.set("unc", str(s.get("unc", "–")))
        self.kv.set("cnr", f"{num(s.get('cnr_avg'), 1, 'dB')} / {num(s.get('cnr_min'), 1, 'dB')}"
                    if s.get("cnr_avg") is not None else "–")
        self.kv.set("quality", f"{round(s['quality_avg'] * 100)} %"
                    if s.get("quality_avg") is not None else "–")
        ber = s.get("ber_max")
        self.kv.set("ber", f"{ber:.1e}" if ber else ("0" if ber == 0 else "–"))
        self.kv.set("worst", (time.strftime(fmt, time.localtime(s["worst_time"])) +
                              (f" · {round(s['worst_quality'] * 100)} %"
                               if s.get("worst_quality") is not None else "")) if rows else "–")
        self.kv.set("channels", str(s.get("channels", "–")))
        agg = rl.aggregate(rows, bucket)
        seconds = days * 86400
        for ch in (self.cn_chart, self.err_chart):
            ch.seconds = seconds
        has_cn = any(a.get("cnr_avg") is not None for a in agg)
        half = bucket / 2
        if has_cn:
            self.cn_title.set_text(_("Carrier to noise ratio (lowest, mean, highest)").upper())
            self.cn_chart.unit = "dB"
            self.cn_chart.y_min = self.cn_chart.y_max = None
            series = [("min", [(a["time"] + half, a["cnr_min"]) for a in agg], BAD),
                      ("avg", [(a["time"] + half, a["cnr_avg"]) for a in agg], GOOD),
                      ("max", [(a["time"] + half, a["cnr_max"]) for a in agg], FAIR)]
        else:
            self.cn_title.set_text(_("Signal quality (lowest, mean)").upper())
            self.cn_chart.unit = "%"
            self.cn_chart.y_min, self.cn_chart.y_max = 0, 100
            series = [("min", [(a["time"] + half, a["quality_min"] * 100
                                if a["quality_min"] is not None else None) for a in agg], BAD),
                      ("avg", [(a["time"] + half, a["quality_avg"] * 100
                                if a["quality_avg"] is not None else None) for a in agg], GOOD)]
        self.cn_chart.set_data(series, now)
        self.err_chart.unit = _("min")
        self.err_chart.set_data([("err", [(a["time"] + half, a["errored"]) for a in agg], BAD)], now)
        rows_inc = []
        for i, inc in enumerate(rl.incidents(rows)[:200]):
            rows_inc.append((i, [ui_strftime("%a %d.%m. %H:%M", time.localtime(inc["start"])),
                                 duration(inc["end"] - inc["start"] + 60),
                                 ", ".join(inc["channels"]), str(inc["lock_lost"]), str(inc["unc"]),
                                 num(inc["cnr_min"], 1, "dB") if inc["cnr_min"] is not None else "–",
                                 f"{round(inc['quality_min'] * 100)} %"
                                 if inc["quality_min"] is not None else "–"]))
        self.inc.set_rows(rows_inc)

    # -- actions ------------------------------------------------------------------------
    def _on_switch(self, sw, _p):
        s = self.app.settings
        s["reception_log"] = sw.get_active()
        if hasattr(s, "save"):
            s.save()
        self._show()

    def _open_folder(self):
        rl.LOG_DIR.mkdir(parents=True, exist_ok=True)
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(rl.LOG_DIR))).launch(self, None, None)

    def _save(self):
        dlg = Gtk.FileDialog(title=_("Export reception log"),
                             initial_name=time.strftime("reception-%Y%m%d.csv"))
        dlg.save(self, None, self._save_done)

    def _save_done(self, dlg, res):
        try:
            f = dlg.save_finish(res)
        except GLib.Error:
            return
        try:
            with open(f.get_path(), "w", encoding="utf-8", newline="") as fh:
                fh.write(rl.to_csv(self._filtered()))
        except OSError as e:
            self.empty.set_text(str(e))
            self.empty.set_visible(True)


def open_reception_log(app, channel_name=None):
    for w in Gtk.Window.list_toplevels():
        if isinstance(w, ReceptionLogWindow):
            w.present()
            return w
    w = ReceptionLogWindow(app, app.window, channel_name)
    w.present()
    return w


__all__ = ["ReceptionLogWindow", "open_reception_log"]
