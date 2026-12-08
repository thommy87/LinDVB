# SPDX-License-Identifier: GPL-2.0-or-later
"""Spectrum window (☰ ▸ Spectrum…, or the channel analysis menu).

Sweeps a free tuner across a band (lindvb.spectrum) and draws the signal
level over the frequency: satellite H/V in two colours, cable and
terrestrial with the locked multiplexes marked. The transponders of the
channel list are ticked below the curve, peaks are listed, the sweep can
repeat (with a peak hold) and the result can be saved as CSV.
"""

import threading
import time

from gi.repository import Gdk, GLib, Gtk

from .. import diseqc, spectrum, tunerprofiles
from ..i18n import _
from . import charts
from .analysis import Table, _install_css, card, label, num
from .charts import GOOD, PALETTE, TEXT_DIM, _text, rgb

KIND_LABELS = {"sat": _("Satellite"), "cab": _("Cable"), "ter": _("Terrestrial")}
RASTERS = [("ter-eu", _("Europe (VHF 7 MHz, UHF 8 MHz up to 694 MHz)")),
           ("ter-eu-full", _("Europe up to 862 MHz")),
           ("ter-au", _("Australia (7 MHz)")),
           ("ter-us", _("Americas, Asia (6 MHz)"))]
POLS = [(("h", "v"), _("H and V")), (("h",), _("Horizontal")), (("v",), _("Vertical"))]
BANDS = [(("low", "high"), _("Low and high band")), (("low",), _("Low band")),
         (("high",), _("High band"))]
COLOURS = {"h": "#64D2FF", "v": "#FF9F0A", "": "#64D2FF"}


def _once(fn, *args):
    """Run *fn* from a GLib idle or timeout source, once."""
    fn(*args)
    return GLib.SOURCE_REMOVE


class SpectrumChart(Gtk.DrawingArea):
    """Level over frequency, one line per polarisation (or one for the raster)."""

    def __init__(self):
        super().__init__(hexpand=True, vexpand=True, content_height=320)
        self.points = []             # spectrum.Point
        self.hold = {}               # (segment, freq) -> best level (peak hold)
        self.marks = set()           # (freq kHz, pol)
        self.range = None            # (lo kHz, hi kHz) of the plan
        self.hover = None
        self.set_draw_func(self._draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", lambda *_: (setattr(self, "hover", None), self.queue_draw()))
        self.add_controller(motion)

    def _pol(self, p):
        return p.segment[:1].lower() if p.segment[:1] in ("H", "V") else ""

    def _geom(self, width, height):
        left, right, top, bottom = 52, 14, 10, 34
        return left, top, max(10, width - left - right), max(10, height - top - bottom)

    def _yrange(self):
        vals = [p.level for p in self.points if p.level is not None] + list(self.hold.values())
        unit = next((p.unit for p in self.points if p.unit), "")
        if unit == "%" or not vals:
            return 0.0, 100.0, unit or "%"
        lo, hi = min(vals), max(vals)
        span = max(6.0, hi - lo)
        return lo - span * 0.1, hi + span * 0.15, unit

    def _xrange(self):
        if self.range:
            return self.range
        fs = [p.freq_khz for p in self.points]
        return (min(fs), max(fs)) if fs else (0, 1)

    def _on_motion(self, _c, x, _y):
        if not self.points:
            return
        left, _top, w, _h = self._geom(self.get_width(), self.get_height())
        lo, hi = self._xrange()
        f = lo + (x - left) / w * (hi - lo)
        best = min(self.points, key=lambda p: abs(p.freq_khz - f))
        if best is not self.hover:
            self.hover = best
            self.queue_draw()

    def _draw(self, _a, cr, width, height):
        left, top, w, h = self._geom(width, height)
        lo, hi = self._xrange()
        ylo, yhi, unit = self._yrange()

        def tx(f):
            return left + (f - lo) / max(1, hi - lo) * w

        def ty(v):
            return top + h - (v - ylo) / max(1e-9, yhi - ylo) * h
        cr.set_line_width(1)
        for i in range(5):
            y = top + h * i / 4
            cr.set_source_rgba(*charts.GRID)
            cr.move_to(left, y + 0.5)
            cr.line_to(left + w, y + 0.5)
            cr.stroke()
            v = yhi - (yhi - ylo) * i / 4
            _text(cr, self, left - 6, y, f"{v:.0f}", align="right")
        _text(cr, self, left - 6, top + h + 22, unit, align="right", colour=TEXT_DIM)
        # frequency axis: about 8 labels on round MHz values
        span_mhz = max(1, (hi - lo) / 1000)
        step = next((s for s in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500) if span_mhz / s <= 9), 1000)
        f = (int(lo / 1000 / step) + 1) * step
        while f * 1000 < hi:
            x = tx(f * 1000)
            cr.set_source_rgba(*charts.GRID)
            cr.move_to(x + 0.5, top)
            cr.line_to(x + 0.5, top + h)
            cr.stroke()
            _text(cr, self, x, top + h + 22, f"{f:g}", align="center")
            f += step
        _text(cr, self, left + w, top + h + 22, "MHz", align="right")
        # the channel list's transponders
        for freq, pol in self.marks:
            if lo <= freq <= hi:
                cr.set_source_rgb(*rgb(COLOURS.get(pol, GOOD)))
                cr.rectangle(tx(freq) - 1, top + h + 3, 2, 7)
                cr.fill()
        # peak hold, then the curves
        by_line = {}
        for p in sorted(self.points, key=lambda p: p.freq_khz):
            by_line.setdefault((self._pol(p), p.segment), []).append(p)
        if self.hold:
            for (pol, seg), pts in by_line.items():
                cr.set_source_rgba(*rgb(COLOURS.get(pol, GOOD)), 0.35)
                cr.set_dash([3, 3])
                first = True
                for p in pts:
                    v = self.hold.get((p.segment, p.freq_khz))
                    if v is None:
                        first = True
                        continue
                    if first:
                        cr.move_to(tx(p.freq_khz), ty(v))
                        first = False
                    else:
                        cr.line_to(tx(p.freq_khz), ty(v))
                cr.stroke()
                cr.set_dash([])
        cr.set_line_width(1.6)
        for (pol, _seg), pts in by_line.items():
            cr.set_source_rgb(*rgb(COLOURS.get(pol, PALETTE[1])))
            first = True
            for p in pts:
                if p.level is None:
                    first = True
                    continue
                if first:
                    cr.move_to(tx(p.freq_khz), ty(p.level))
                    first = False
                else:
                    cr.line_to(tx(p.freq_khz), ty(p.level))
            cr.stroke()
            for p in pts:
                if p.lock and p.level is not None:
                    cr.set_source_rgb(*rgb(GOOD))
                    cr.arc(tx(p.freq_khz), ty(p.level), 3.5, 0, 6.3)
                    cr.fill()
        p = self.hover
        if p is not None:
            x = tx(p.freq_khz)
            cr.set_source_rgba(1, 1, 1, 0.35)
            cr.set_line_width(1)
            cr.move_to(x + 0.5, top)
            cr.line_to(x + 0.5, top + h)
            cr.stroke()
            text = f"{p.freq_khz / 1000:g} MHz"
            if p.segment:
                text += f" · {p.segment}"
            if p.level is not None:
                text += f" · {p.level:.1f} {p.unit}"
            if p.lock:
                text += " · " + _("lock") + (f" · C/N {p.cnr_db:.1f} dB" if p.cnr_db is not None else "")
            _text(cr, self, min(max(x, left + 120), left + w - 120), top + 8, text,
                  colour=charts.TEXT, align="center", bold=True)


class SpectrumWindow(Gtk.Window):
    def __init__(self, app, parent=None):
        super().__init__(title=_("Spectrum"), transient_for=None, default_width=1180,
                         default_height=780)
        _install_css()
        self.add_css_class("lindvb")
        self.add_css_class("lv-analysis")
        self.app = app
        self.hold = None
        self.sweeper = None
        self.plan = None
        self._stopping = False
        self._profiles = [p for p in app.tuners.profiles()]
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-an-body"])
        bar = Gtk.Box(spacing=10, css_classes=["lv-an-bar"])
        bar.append(label(_("Tuner"), ["lv-dim"]))
        self.tuner_dd = Gtk.DropDown.new_from_strings(
            [tunerprofiles.display_name(p) for p in self._profiles] or [_("No tuner")])
        self.tuner_dd.connect("notify::selected", lambda *_: self._tuner_changed())
        bar.append(self.tuner_dd)
        self.kind_dd = Gtk.DropDown.new_from_strings(["–"])
        self.kind_dd.connect("notify::selected", lambda *_: self._kind_changed())
        bar.append(self.kind_dd)
        # satellite
        self.port_dd = Gtk.DropDown.new_from_strings(["–"])
        self.port_dd.set_tooltip_text(_("DiSEqC switch port"))
        self.pol_dd = Gtk.DropDown.new_from_strings([t for _v, t in POLS])
        self.band_dd = Gtk.DropDown.new_from_strings([t for _v, t in BANDS])
        self.step_dd = Gtk.DropDown.new_from_strings(
            [_("{n} MHz steps").format(n=s) for s in spectrum.SAT_STEPS_MHZ])
        self.step_dd.set_selected(1)
        # terrestrial
        self.raster_dd = Gtk.DropDown.new_from_strings([t for _v, t in RASTERS])
        for w in (self.port_dd, self.pol_dd, self.band_dd, self.step_dd, self.raster_dd):
            bar.append(w)
        self.lock_cb = Gtk.CheckButton(label=_("Check lock"))
        self.lock_cb.set_tooltip_text(_("Wait at each frequency for a lock and mark the ones "
                                        "that carry a multiplex (slower)"))
        bar.append(self.lock_cb)
        bar.append(Gtk.Box(hexpand=True))
        self.repeat_cb = Gtk.CheckButton(label=_("Repeat"))
        self.repeat_cb.set_tooltip_text(_("Sweep again and again, with a peak hold"))
        bar.append(self.repeat_cb)
        self.start_btn = Gtk.Button(label=_("Start"), css_classes=["suggested-action"])
        self.start_btn.connect("clicked", lambda *_: self.start())
        bar.append(self.start_btn)
        self.stop_btn = Gtk.Button(label=_("Stop"), sensitive=False)
        self.stop_btn.connect("clicked", lambda *_: self.stop())
        bar.append(self.stop_btn)
        save = Gtk.Button(icon_name="document-save-symbolic", tooltip_text=_("Save as CSV…"))
        save.connect("clicked", lambda *_: self._save())
        bar.append(save)
        outer.append(bar)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=14,
                       margin_end=14, margin_top=12, margin_bottom=12, vexpand=True)
        self.note = label("", ["lv-dim"], wrap=True)
        body.append(self.note)
        c = card(_("Signal level over the frequency"))
        self.chart = SpectrumChart()
        c.append(self.chart)
        legend = Gtk.Box(spacing=14)
        self.legend_pol = []
        for key, text in (("h", _("horizontal")), ("v", _("vertical"))):
            b = Gtk.Box(spacing=5)
            sw = Gtk.DrawingArea(content_width=14, content_height=3, valign=Gtk.Align.CENTER)
            sw.set_draw_func(lambda _a, cr, w, h, k=key: (cr.set_source_rgb(*rgb(COLOURS[k])),
                                                          cr.rectangle(0, 0, w, h), cr.fill()))
            b.append(sw)
            b.append(label(text, ["lv-dim"]))
            legend.append(b)
            self.legend_pol.append(b)
        legend.append(label(_("● lock   ▮ transponder in the channel list   ┄ peak hold"), ["lv-dim"]))
        c.append(legend)
        self.progress = Gtk.ProgressBar(show_text=False)
        c.append(self.progress)
        self.status = label("", ["lv-dim"], wrap=True)
        c.append(self.status)
        body.append(c)
        c = card(_("Peaks"))
        self.peaks = Table([(_("Frequency"), "text", 0, False), (_("Polarisation"), "text", 0, False),
                            (_("Level"), "text", 1, False), (_("Lock"), "text", 0, False),
                            ("C/N", "text", 1, False), (_("Channel list"), "text", 0, True)])
        sc = Gtk.ScrolledWindow(min_content_height=150, vexpand=True)
        sc.set_child(self.peaks)
        c.append(sc)
        body.append(c)
        outer.append(body)
        self.set_child(outer)
        self.connect("close-request", self._on_close)
        key = Gtk.EventControllerKey()
        key.connect("key-pressed", lambda _c, kv, _k, _s: kv == Gdk.KEY_Escape and (self.close() or True))
        self.add_controller(key)
        self._kinds = []
        self._unsupported = ""
        self._tuner_changed()

    # -- choices -----------------------------------------------------------------
    @property
    def profile(self):
        i = self.tuner_dd.get_selected()
        return self._profiles[i] if 0 <= i < len(self._profiles) else None

    @property
    def kind(self):
        i = self.kind_dd.get_selected()
        return self._kinds[i] if 0 <= i < len(self._kinds) else None

    def _tuner_changed(self):
        p = self.profile
        reason = spectrum.unsupported_reason(p) if p is not None else \
            _("No tuner found. Connect a DVB tuner or set one up in the preferences.")
        self._kinds = [] if reason else spectrum.kinds(p)
        self._unsupported = reason
        self.kind_dd.set_model(Gtk.StringList.new([KIND_LABELS[k] for k in self._kinds] or ["–"]))
        self.kind_dd.set_sensitive(len(self._kinds) > 1)
        if p is not None and not reason:
            n = diseqc.max_ports(p)
            self.port_dd.set_model(Gtk.StringList.new(diseqc.port_labels(n)))
        self._unsupported = reason
        self._kind_changed()

    def _kind_changed(self):
        k = self.kind
        sat = k == "sat"
        for w in (self.port_dd, self.pol_dd, self.band_dd, self.step_dd):
            w.set_visible(sat)
        for w in self.legend_pol:
            w.set_visible(sat)
        self.raster_dd.set_visible(k == "ter")
        self.lock_cb.set_active(k in ("ter", "cab"))
        self.lock_cb.set_visible(k is not None)
        self.start_btn.set_sensitive(k is not None and self.hold is None)
        if self._unsupported:
            self.note.set_text(self._unsupported)
        elif sat:
            self.note.set_text(_("The tuner is stepped across the LNB's intermediate frequencies "
                                 "and reads the signal level at each step. A free tuner is needed; "
                                 "it is given back at once when you watch or record."))
        elif k:
            self.note.set_text(_("The tuner is tuned to each channel of the raster and reads the "
                                 "signal level; with \"Check lock\" the channels that carry a "
                                 "multiplex are marked. A free tuner is needed; it is given back "
                                 "at once when you watch or record."))
        self.chart.marks = spectrum.channel_marks(getattr(self.app.db, "channels", []), k,
                                                  self._port()) if k else set()
        self.chart.queue_draw()

    def _port(self):
        return self.port_dd.get_selected() - 1 if self.kind == "sat" else -1

    # -- the sweep -------------------------------------------------------------------
    def _make_plan(self):
        k = self.kind
        if k == "sat":
            return spectrum.make_plan(
                self.profile, self.app.settings, "sat", port=self._port(),
                polarities=POLS[self.pol_dd.get_selected()][0],
                bands=BANDS[self.band_dd.get_selected()][0],
                step_mhz=spectrum.SAT_STEPS_MHZ[self.step_dd.get_selected()],
                lock_check=self.lock_cb.get_active())
        raster = RASTERS[self.raster_dd.get_selected()][0] if k == "ter" else None
        return spectrum.make_plan(self.profile, self.app.settings, k, raster=raster,
                                  lock_check=self.lock_cb.get_active())

    def start(self, again=False):
        if self.hold is not None:
            return
        try:
            plan = self._make_plan()
            sweeper = spectrum.Sweeper(self.profile["adapter"],
                                       int(self.profile.get("frontend", 0) or 0), plan)
            hold = spectrum.hold_tuner(self.app.tuners, self.profile, plan.kind, sweeper,
                                       on_preempt=self._preempted)
        except spectrum.SweepError as e:
            self.status.set_text(str(e))
            return
        self.plan, self.sweeper, self.hold = plan, sweeper, hold
        self._stopping = False
        if not again:
            self.chart.hold = {}
        self._prev_points = list(self.chart.points) if again else []
        self.chart.points = []
        segs = [p for s in plan.segments for p in s.points]
        self.chart.range = (min(p[0] for p in segs), max(p[0] for p in segs)) if segs else None
        self.chart.marks = spectrum.channel_marks(getattr(self.app.db, "channels", []), plan.kind,
                                                  plan.port)
        self.progress.set_fraction(0)
        self.status.set_text(_("Sweeping…"))
        self.start_btn.set_sensitive(False)
        self.stop_btn.set_sensitive(True)
        self._t0 = time.monotonic()

        def work():
            err = ""
            try:
                sweeper.run(on_point=lambda p, d, t: GLib.idle_add(_once, self._point, sweeper, p, d, t))
            except spectrum.SweepError as e:
                err = str(e)
            except Exception as e:          # noqa: BLE001 - shown, never a crash
                err = _("The sweep stopped: {err}").format(err=e)
            GLib.idle_add(_once, self._finished, sweeper, err)
        hold.thread = threading.Thread(target=work, daemon=True, name="spectrum-sweep")
        hold.thread.start()

    def _point(self, sweeper, p, done, total):
        if sweeper is not self.sweeper:
            return
        self.chart.points.append(p)
        if p.level is not None:
            k = (p.segment, p.freq_khz)
            if self.repeat_cb.get_active() or self.chart.hold:
                self.chart.hold[k] = max(self.chart.hold.get(k, p.level), p.level)
        self.progress.set_fraction(done / max(1, total))
        self.chart.queue_draw()

    def _finished(self, sweeper, err):
        if sweeper is not self.sweeper:
            return
        cancelled = sweeper.cancelled          # (giving the tuner back cancels it too)
        hold = self.hold
        self.hold = None
        if hold is not None:
            spectrum.release_tuner(self.app.tuners, hold)
        self.start_btn.set_sensitive(self.kind is not None)
        self.stop_btn.set_sensitive(False)
        pts = self.chart.points
        if err:
            self.status.set_text(err)
        elif getattr(self, "_preempt_msg", ""):
            self.status.set_text(self._preempt_msg)
            self._preempt_msg = ""
        elif cancelled:
            self.status.set_text(_("Stopped after {n} of {total} frequencies.").format(
                n=len(pts), total=self.plan.total))
        else:
            known = [p for p in pts if p.level is not None]
            if not known:
                self.status.set_text(_("The tuner reports no signal level, so it cannot show a "
                                       "spectrum."))
            else:
                locks = sum(1 for p in pts if p.lock)
                msg = _("{n} frequencies in {s} s.").format(
                    n=len(pts), s=round(time.monotonic() - self._t0))
                if self.plan.lock_check:
                    msg += " " + _("{n} with a lock.").format(n=locks)
                self.status.set_text(msg)
        self._fill_peaks()
        if not err and not cancelled and not self._stopping and self.repeat_cb.get_active():
            GLib.timeout_add(300, _once, self.start, True)

    def _preempted(self):
        self._preempt_msg = _("The tuner was needed for watching or recording; the sweep stopped.")
        self.repeat_cb.set_active(False)

    def stop(self):
        self._stopping = True
        if self.sweeper is not None:
            self.sweeper.cancel()

    def _fill_peaks(self):
        pts = self.chart.points
        peaks = spectrum.find_peaks(pts)
        locked = [p for p in pts if p.lock and p not in peaks]
        marks = self.chart.marks
        rows = []
        for i, p in enumerate(sorted(peaks + locked, key=lambda p: (p.segment[:1], p.freq_khz))):
            pol = p.segment[:1].lower() if p.segment[:1] in ("H", "V") else ""
            tol = tunerprofiles.SAT_TOLERANCE_KHZ * 2 if pol else tunerprofiles.TOLERANCE_KHZ * 4
            known = any(abs(f - p.freq_khz) <= tol and (q == pol or not pol) for f, q in marks)
            rows.append((i, [f"{p.freq_khz / 1000:g} MHz", pol.upper() or "–",
                             num(p.level, 1, p.unit) if p.level is not None else "–",
                             "✓" if p.lock else ("–" if p.lock is None else "✗"),
                             num(p.cnr_db, 1, "dB") if p.cnr_db is not None else "–",
                             _("yes") if known else _("no")]))
        self.peaks.set_rows(rows)

    # -- saving ------------------------------------------------------------------------
    def _save(self):
        if not self.chart.points:
            self.status.set_text(_("Nothing to save yet."))
            return
        dlg = Gtk.FileDialog(title=_("Save spectrum"),
                             initial_name=time.strftime("spectrum-%Y%m%d-%H%M.csv"))
        dlg.save(self, None, self._save_done)

    def _save_done(self, dlg, res):
        try:
            f = dlg.save_finish(res)
        except GLib.Error:
            return
        try:
            with open(f.get_path(), "w", encoding="utf-8") as fh:
                fh.write(spectrum.to_csv(self.chart.points))
            self.status.set_text(_("Saved to {path}").format(path=f.get_path()))
        except OSError as e:
            self.status.set_text(str(e))

    def _on_close(self, *_):
        self._stopping = True
        self.repeat_cb.set_active(False)
        if self.hold is not None:
            hold, self.hold = self.hold, None
            spectrum.release_tuner(self.app.tuners, hold)
        self.sweeper = None
        return False


def open_spectrum(app):
    for w in Gtk.Window.list_toplevels():
        if isinstance(w, SpectrumWindow):
            w.present()
            return w
    w = SpectrumWindow(app, app.window)
    w.present()
    return w


__all__ = ["SpectrumChart", "SpectrumWindow", "open_spectrum"]
