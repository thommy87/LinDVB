# SPDX-License-Identifier: GPL-2.0-or-later
"""Channel search (dvbv5-scan; single-cable tuners: lindvb.scscan).

The dialog shows what fits the chosen tuner: a satellite tuner gets orbital
positions with a DiSEqC port each and the LNB, a cable tuner country and
provider, a terrestrial tuner country and region. Lists and blind scans come
from lindvb.scanlists.
"""

import re
import tempfile
import threading
import time
from pathlib import Path

from gi.repository import Gio, GLib, Gtk

from .. import satedit
from .. import scanlists as sl
from ..channels import parse_dvbv5
from ..scan import (EncryptionReader, count_kinds, find_adapters, is_table_line,
                    is_virtual_adapter, repair_sat_channels, scan_command, signal_meter,
                    status_bits, status_stats, without_dvbs2,
                    write_scan_file)
from .charts import BAD, GOOD, OTHER, Bar, level_colour
from . import scanview
from .common import dropdown
from ..i18n import _

# dvbv5-scan's lines: the frequency searched and the C/N it reports
_SCANNING = re.compile(r"Scanning frequency #\d+\s+(\d{6,})")
_CN = re.compile(r"C/N\s*=\s*(-?\d+(?:[.,]\d+)?)\s*dB")

def NO_SIGNAL_HINT():       # noqa: N802 - a translated text, looked up when shown
    return _("The tuner did not see a signal on any frequency. Check the antenna and its "
             "cable. If they are fine, the firmware of the tuner is probably missing: the "
             "kernel log then says “firmware file … not found” (see “sudo dmesg | grep -i "
             "firmware”). Install that file into /lib/firmware and plug the tuner in again.")


# "Universal" covers today's universal LNB with the whole band of 10.7 to
# 12.75 GHz (lindvb.scan.scan_command hands dvbv5-scan libdvbv5's "EXTENDED"
# for it); libdvbv5's own narrower "UNIVERSAL" is not offered, as the LNB is
# the same and only the software would leave transponders out.
LNB_TYPES = [(_("Universal (9750/10600, 11700)"), "UNIVERSAL"), (_("Single 10750"), "L10750"),
             (_("Single 10700"), "L10700"), (_("Single 11300"), "L11300"), ("C-Band", "C-BAND")]
# the oscillators (low, high, switch in kHz) of the LNB types, to preselect the tuner's one
LNB_LOF = {"UNIVERSAL": (9750000, 10600000, 11700000), "L10750": (10750000, 0, 0),
           "L10700": (10700000, 0, 0), "L11300": (11300000, 0, 0), "C-BAND": (5150000, 0, 0)}
DISEQC = [_("None"), _("Port 1 (A/A)"), _("Port 2 (B/A)"), _("Port 3 (A/B)"), _("Port 4 (B/B)")]
GROUP_BY = [_("Provider"), _("Frequency"), _("Initial letter")]
FAMILY_LABELS = {sl.SAT: _("Satellite"), sl.CABLE: _("Cable"), sl.TERR: _("Terrestrial")}
DEFAULT_POSITION = 192          # 19.2°E
# a new satellite row starts at the next of the common European positions
NEXT_POSITIONS = (192, 130, 282, 235, 50, 160, 70, 90, 360, 420)
# the signal meter of a local tuner: how often it is read (seconds)
METER_INTERVAL = 0.25


def _search_dropdown(strings):
    d = Gtk.DropDown.new_from_strings(strings)
    d.set_enable_search(True)
    d.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
    d.set_hexpand(True)
    return d


def found_text(chans):
    """The line of the channel search that tells how many TV and radio channels it found."""
    tv, radio = count_kinds(chans)
    return _("Found: {tv} TV and {radio} radio channels").format(tv=tv, radio=radio)


def _net_kind(profile):
    """"SAT>IP" or "HDHomeRun": the kind of a network tuner, for the log and the list."""
    return "HDHomeRun" if (profile or {}).get("type") == "hdhomerun" else "SAT>IP"


class ScanEngine:
    """What the channel search and the tuning of a single frequency (lindvb.ui.tune)
    share: the tuners to choose from, the three ways to search (dvbv5-scan, a
    single-cable tuner, SAT>IP), the log and the signal meter.

    The window provides the widgets ``adapter``, ``systems_label``, ``recep``,
    ``recep_label``, ``lnb``, ``lnb_label``, ``uc_label``, ``start_btn``, ``stop_btn``,
    ``progress`` and ``log``, the methods ``_family_changed()`` and
    ``_search_done(channels)``, and calls ``_begin(jobs, adapter, frontend)``."""

    max_ports = 4                # DiSEqC ports the tuner tells apart (lindvb.diseqc)
    switch_text = ""
    unicable = None              # the tuner's single-cable setup
    satip = None                 # the SAT>IP server profile

    def _list_adapters(self, configured=True):
        """Fill ``adapters`` [(adapter, frontend, name)] and ``satip_profiles``: the
        tuners found and one entry per SAT>IP server (the server picks a free tuner).
        *configured*: without any tuner, offer the adapters of the settings.
        Tuners switched off in the tuner settings are left out."""
        from .. import tunerprofiles
        app = self.app
        adapters = find_adapters()
        self.satip_profiles = {}         # SAT>IP servers and HDHomeRun devices
        for p in tunerprofiles.configured_profiles(app.settings):
            if tunerprofiles.is_network(p) and p.get("enabled", True) and \
                    (p["type"], p.get("server")) not in \
                    {(q["type"], q.get("server")) for q in self.satip_profiles.values()}:
                self.satip_profiles[p["adapter"]] = p
        net = [(a, 0, f"{_net_kind(p)} {p.get('server_label') or p['host']}")
               for a, p in self.satip_profiles.items()]
        local = adapters
        if not adapters and not net and configured:
            local = [(a, app.settings["frontend"], f"Adapter {a}")
                     for a in app.settings["adapters"]]
        off = tunerprofiles.disabled_frontends(app.settings)
        local = [t for t in local if t[:2] not in off]     # switched off under "Tuners"
        self.adapters = local + net
        return [n if a in self.satip_profiles else f"{n} (adapter{a}/frontend{f})"
                for a, f, n in self.adapters]

    def _build_meter(self):
        """The signal of the transponder being searched (shown while searching)."""
        self.meter = Gtk.Box(spacing=8, margin_start=12, margin_end=12, visible=False)
        self.lock_label = Gtk.Label(xalign=0, width_chars=12)
        self.meter.append(self.lock_label)
        self.meter_bars = {}
        for key, title in (("level", _("Signal")), ("quality", _("Signal quality"))):
            self.meter.append(Gtk.Label(label=title, css_classes=["dim-label"]))
            meter_bar = Bar(height=8)
            meter_bar.set_valign(Gtk.Align.CENTER)
            value = Gtk.Label(xalign=1, width_chars=10)
            self.meter.append(meter_bar)
            self.meter.append(value)
            self.meter_bars[key] = (meter_bar, value)
        self._meter_source = None
        self._meter_fe = None
        self._meter_timer = 0
        return self.meter

    def _begin(self, jobs, a, f):
        """Search *jobs* on the tuner: dicts with "file" (the initial tuning file),
        "out", "total", "diseqc", "root", "tpl" (satellite: the TransponderList),
        "nit" and "file_only" (only the frequencies of the file)."""
        # Live TV on the same adapter would block the frontend.
        win = self.app.window
        if win.capture and win.capture.adapter == a:
            win.stop_playback()
        self._status_seen = self._status_any = 0     # dvbv5-scan's frontend status lines
        self._scan_started(jobs)
        if self.satip is not None:
            self._start_satip(jobs)
            return
        self._meter_start_frontend(a, f)
        setup = self._direct_setup(jobs)
        if setup is not None:
            self._start_single_cable(jobs, a, f, setup)
            return
        self.jobs = jobs
        self.total = sum(j["total"] for j in jobs)
        self.done = 0
        self.found = []
        self._run_next()

    def _direct_setup(self, jobs):
        """The setup lindvb.directtune tunes with: the single-cable one, or a
        DiSEqC 1.1 switch (also for a port above 4 on a DiSEqC 1.0 tuner).
        None when dvbv5-scan can search."""
        if self.family != sl.SAT:
            return None
        if self.unicable is not None:
            return self.unicable
        from .. import diseqc
        a, f = self._current_adapter()
        top = max((j["diseqc"] for j in jobs), default=-1)
        setup = diseqc.config(self._profile(a, f), top)
        if setup is None and top >= 2:
            # dvbv5-scan (libdvbv5) sends ports 3 and 4 with 13 V and no 22 kHz
            # tone, the polarisation and band only in the DiSEqC command: behind
            # a plain committed switch the LNB then gives the low band vertical
            # whatever is searched, and the channels of 11766 V were stored as
            # 12616 H. LinDVB switches and tunes those ports itself, as it plays.
            setup = {"switch": "1.0"}
        return setup

    def _current_adapter(self):
        if not self.adapters:
            return (0, 0)
        return self.adapters[self.adapter.get_selected()][:2]

    def _profile(self, adapter, frontend):
        from .. import tunerprofiles
        if adapter in self.satip_profiles:
            return self.satip_profiles[adapter]
        for p in tunerprofiles.configured_profiles(self.app.settings):
            if p["adapter"] == adapter and p.get("frontend", 0) == frontend:
                return p
        return None

    def _tuner_changed(self):
        from .. import diseqc, tunerprofiles, unicable
        a, f = self._current_adapter()
        prof = self._profile(a, f)
        # how many satellites the tuner's switch or single cable tells apart
        self.max_ports = diseqc.max_ports(prof)
        self.switch_text = diseqc.describe(prof)
        # what the frontend reports now wins over the stored systems: another
        # stick can sit at the same adapter number than when it was saved
        systems = tunerprofiles.current_systems(prof) if prof else \
            tunerprofiles.probe_delivery_systems(a, f)
        self.systems = systems
        self.virtual = is_virtual_adapter(a, f)
        self.systems_label.set_text(_("Receives: {systems}").format(
            systems=tunerprofiles.systems_label(systems)) if systems else
            _("The tuner does not say what it receives, so every list is offered."))
        fams = sl.families_for(systems)
        use = (prof or {}).get("use") or ""
        if use in fams and len(fams) > 1:
            fams = [use] + [x for x in fams if x != use]
        self.recep_families = fams
        self.recep.set_model(Gtk.StringList.new([FAMILY_LABELS[x] for x in fams]))
        self.recep.set_selected(0)
        many = len(fams) > 1
        self.recep.set_visible(many)
        self.recep_label.set_visible(many)
        # satellite: the tuner's own reception path wins over asking again
        self.satip = prof if a in self.satip_profiles else None
        self.unicable = unicable.config(prof) if prof and self.satip is None else None
        own_lnb = (prof or {}).get("lnb")
        lof = tuple(own_lnb) if own_lnb and len(own_lnb) == 3 and all(own_lnb) else \
            tunerprofiles.tuner_lnb(None, self.app.settings)
        for i, (_n, code) in enumerate(LNB_TYPES):
            if LNB_LOF[code] == lof:
                self.lnb.set_selected(i)
                break
        local = self.unicable is None and self.satip is None
        self.lnb.set_visible(local)
        self.lnb_label.set_visible(local)
        self.uc_label.set_visible(not local)
        self._lnb_local = local
        self._update_lnb_rows()
        if self.satip is not None and self.satip.get("type") == "hdhomerun":
            self.uc_label.set_text(_("The HDHomeRun tunes each frequency of the list itself."))
        elif self.satip is not None:
            self.uc_label.set_text(_("The SAT>IP server controls the LNB and the DiSEqC switch; "
                                     "the DiSEqC port chooses its source (1 to 4)."))
        elif self.unicable is not None:
            self.uc_label.set_text(_("Single-cable setup of this tuner: {setup}").format(
                setup=unicable.describe(self.unicable)))
        self._family_changed()

    def _usable(self):
        """The lists for this tuner; the vidtv test lists only for the virtual tuner."""
        return [x for x in self.lists if self.virtual or x.country != sl.VIRTUAL]

    def _update_lnb_rows(self):
        """The window's LNB rows: only for satellite reception (lindvb.ui.scan.ScanWindow)."""
        sat = getattr(self, "family", None) == sl.SAT
        local = getattr(self, "_lnb_local", True)
        for name, show in (("lnb_row", sat and local), ("uc_row", sat and not local)):
            if getattr(self, name, None) is not None:
                getattr(self, name).set_visible(show)

    def _stop(self):
        self._cancel = True                  # single-cable search (thread)
        self.jobs = []
        self._debug_flush()
        if self.proc:
            self.proc.force_exit()

    def _reload_lists(self):
        self.lists = sl.all_lists(self.app.settings.get("transponder_dirs", []))

    def log_line(self, text):
        buf = self.log.get_buffer()
        buf.insert(buf.get_end_iter(), text)
        self.log.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 0)

    def _run_next(self):
        if not self.jobs:
            self._all_done()
            return
        job = self.jobs[0]
        a, f = self._current_adapter()
        lnb = LNB_TYPES[self.lnb.get_selected()][1] if self.family == sl.SAT else ""
        try:
            cmd = scan_command(a, f, str(job["file"]), str(job["out"]), lnb, job["diseqc"],
                               job["nit"], job.get("file_only", False))
        except FileNotFoundError as e:
            self.log_line(f"{e}\n")
            self.jobs = []
            self._meter_stop()
            return
        if job["tpl"] is not None:
            self.log_line(f"\n== {job['root']} ==\n")
        self._scan_section(job)
        self.log_line("$ " + " ".join(cmd) + "\n")
        self._debug_start(job, a, f, cmd)
        # the meter shows the figures dvbv5-scan prints: LinDVB's own reads of
        # the frontend would wait for the driver's tuning and slow it down
        # (the STB0899 of the SkyStar USB 2 HD CI, issue #378)
        if self._meter_fe is not None:
            self._meter_stop()
            self._meter_start(lambda: self._log_stats)
        self._log_stats = {}
        self._encryption = EncryptionReader()
        self.proc = Gio.Subprocess.new(cmd, Gio.SubprocessFlags.STDOUT_PIPE |
                                       Gio.SubprocessFlags.STDERR_MERGE)
        self.stream = Gio.DataInputStream.new(self.proc.get_stdout_pipe())
        self.stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_line)
        self.start_btn.set_sensitive(False)
        self.stop_btn.set_sensitive(True)

    def _start_single_cable(self, jobs, a, f, setup):
        """Unicable / JESS and DiSEqC 1.1: LinDVB tunes each transponder itself
        (lindvb.scscan)."""
        import threading
        from .. import diseqc, directtune, scscan, tunerprofiles, unicable
        from ..festats import Frontend
        work = [(scscan.transponders(j["tpl"]), j) for j in jobs]
        work = [(tps, j) for tps, j in work if tps]
        if not work:
            self._meter_stop()
            self.log_line(_("This transponder list has no satellite transponders.\n"))
            return
        if a in self.app.tuners.captures:
            self._meter_stop()
            self.log_line(_("The tuner is busy (recording or channel analysis).\n"))
            return
        uc = setup
        self.total, self.done = sum(len(tps) for tps, _j in work), 0
        self._cancel = False
        self.log_line((f"DiSEqC {uc['switch']}" if diseqc.is_switch(uc)
                       else unicable.describe(uc)) + "\n")
        lnb = tunerprofiles.tuner_lnb(self._profile(a, f), self.app.settings)
        self.start_btn.set_sensitive(False)
        self.stop_btn.set_sensitive(True)

        def log(text):
            def show():
                self.log_line(text + "\n")
                self._scan_line(text)
                if text.startswith("  NIT: "):
                    self.total += int(text.split()[1])
                if text.startswith("Scanning frequency"):
                    self.done += 1
                    self.progress.set_fraction(min(1, self.done / self.total))
                    self.progress.set_text(f"{self.done} / {self.total}")
                return False
            GLib.idle_add(show)

        def run():
            tuner = directtune.DirectTuner(a, f)
            fe = Frontend(a, f)
            chans = []
            try:
                tuner.open()
                for tps, job in work:
                    if self._cancel:
                        break
                    log(f"== {job['root']} ==")
                    chans += scscan.scan(tuner, fe.status, uc, lnb, tps, max(job["diseqc"], 0),
                                         job["root"], log, cancelled=lambda: self._cancel,
                                         nit=bool(job.get("nit")),
                                         dvbs2=job.get("dvbs2", True),
                                         on_channels=self._thread_channels,
                                         frontend_stats=fe.read)
            except OSError as e:
                log(f"Could not open the tuner: {e.strerror}")
            finally:
                fe.close()
                tuner.close()
            GLib.idle_add(lambda: (self._single_cable_done(chans), False)[1])

        threading.Thread(target=run, daemon=True, name="single-cable-scan").start()

    def _start_satip(self, jobs):
        """SAT>IP and HDHomeRun: LinDVB asks the server for each transponder
        (lindvb.satip, lindvb.hdhomerun)."""
        import threading
        from .. import satip, scscan
        work = []
        for j in jobs:
            if j["tpl"] is not None:
                tps = scscan.transponders(j["tpl"])
            else:
                try:
                    tps = satip.entry_transponders(parse_dvbv5(j["file"].read_text()))
                except OSError:
                    tps = []
            if tps:
                work.append((tps, j))
        if not work:
            self.log_line(_("This transponder list has no transponders for this tuner.\n"))
            return
        prof = self.satip
        hdhr = prof.get("type") == "hdhomerun"
        if hdhr:
            from .. import hdhomerun
        self._satip_status = {}
        self._meter_start(lambda: self._satip_status)
        self.total, self.done = sum(len(tps) for tps, _j in work), 0
        self._cancel = False
        self.log_line(f"{_net_kind(prof)} {prof.get('server_label') or prof['host']}\n")
        if any(j["nit"] for j in jobs) and not hdhr:
            self.log_line(_("SAT>IP: the search uses the frequencies of the list "
                            "(no NIT search).") + "\n")
        self.start_btn.set_sensitive(False)
        self.stop_btn.set_sensitive(True)
        log = self._thread_log

        def run():
            chans = []
            for tps, job in work:
                if self._cancel:
                    break
                log(f"== {job['root']} ==")
                status = lambda st: setattr(self, "_satip_status", st)  # noqa: E731
                if hdhr:
                    chans += hdhomerun.scan(prof, [t for t in tps if not t.is_sat], job["root"],
                                            log, cancelled=lambda: self._cancel,
                                            on_status=status,
                                            on_channels=self._thread_channels)
                else:
                    chans += satip.scan(prof, tps, job["diseqc"], job["root"], log,
                                        cancelled=lambda: self._cancel, on_status=status,
                                        on_channels=self._thread_channels)
            GLib.idle_add(lambda: (self._single_cable_done(chans), False)[1])

        threading.Thread(target=run, daemon=True, name="netscan").start()

    def _thread_log(self, text):
        """A log line from a search thread; counts the frequencies for the progress."""
        def show():
            self.log_line(text + "\n")
            self._scan_line(text)
            if text.startswith("Scanning frequency"):
                self.done += 1
                self.progress.set_fraction(min(1, self.done / max(1, self.total)))
                self.progress.set_text(f"{self.done} / {self.total}")
            return False
        GLib.idle_add(show)

    def _thread_channels(self, chans):
        """The channels of one transponder, from a search thread."""
        GLib.idle_add(lambda: (self._scan_channels(chans), False)[1])

    def _meter_start_frontend(self, adapter, frontend):
        """Read the signal of a local tuner; read-only, so the search keeps the frontend."""
        from ..festats import Frontend
        self._meter_stop()
        fe = Frontend(adapter, frontend)
        if not fe.available:
            return
        # the frontend is read in a thread: while the search tunes, a driver
        # can hold every ioctl for up to a minute (issue #378)
        self._meter_fe = fe.poller(METER_INTERVAL)
        self._meter_start(self._meter_fe.latest)

    def _meter_start(self, source):
        if self._meter_timer:
            GLib.source_remove(self._meter_timer)
        self._meter_source = source
        self._meter_show({})
        self.meter.set_visible(True)
        self._meter_timer = GLib.timeout_add(int(METER_INTERVAL * 1000), self._meter_tick)

    def _meter_tick(self):
        if self._meter_source is None:
            self._meter_timer = 0
            return False
        try:
            stats = self._meter_source()
        except OSError:
            stats = {}
        self._meter_last = stats
        self._meter_show(stats)
        return True

    def _meter_show(self, stats):
        m = signal_meter(stats)
        lock = m["lock"]
        if lock is None:
            colour, text = OTHER, "–"
        elif lock:
            colour, text = GOOD, _("Lock")
        else:
            colour, text = BAD, _("No signal")
        self.lock_label.set_markup(f'<span foreground="{colour}">\u25cf</span> '
                                   f'{GLib.markup_escape_text(text)}')
        for key, (meter_bar, value) in self.meter_bars.items():
            fraction, label = m[key] or (0.0, "–")
            if key == "quality":
                colour = level_colour(fraction) if lock is not False else OTHER
            else:
                colour = "#119CFF" if lock is not False else OTHER
            meter_bar.set_value(fraction, colour)
            value.set_text(label)

    def _meter_stop(self):
        """Stop reading the signal; the last values stay on screen."""
        self._meter_source = None
        if self._meter_timer:
            GLib.source_remove(self._meter_timer)
            self._meter_timer = 0
        if self._meter_fe is not None:
            self._meter_fe.stop()         # the poller closes the frontend
            self._meter_fe = None

    def _single_cable_done(self, chans):
        self._meter_stop()
        self.start_btn.set_sensitive(True)
        self.stop_btn.set_sensitive(False)
        self._search_done(chans)

    def _on_line(self, stream, res):
        try:
            line, _len = stream.read_line_finish_utf8(res)
        except GLib.Error:
            line = None
        if line is None:
            self.proc.wait_async(None, self._finished)
            return
        self._encryption.feed(line)
        if is_table_line(line):
            # the tables of -v only tell which channels are encrypted and their ids
            stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_line)
            return
        self.log_line(line + "\n")
        self._scan_line(line)
        self._debug_line(line)
        bits = status_bits(line)
        if bits is not None:
            self._status_seen += 1
            self._status_any |= bits
            stats = status_stats(line)
            if stats is not None:
                self._log_stats = stats
        self._note_quality(line)
        if line.lstrip().startswith(("Scanning frequency", "Scanning")):
            self.done += 1
            if self.total:
                self.progress.set_fraction(min(1, self.done / self.total))
                self.progress.set_text(f"{min(self.done, self.total)} / {self.total}")
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, self._on_line)

    def _finished(self, proc, res):
        self.proc = None
        if self.jobs:
            job = self.jobs.pop(0)
            try:
                text = job["out"].read_text(errors="replace")
            except OSError:
                text = ""
            found = parse_dvbv5(text, root=job["root"]) if text else []
            self._encryption.apply(found)
            ids = self._encryption.correct_ids(found)
            if ids:
                from .. import debuglog
                debuglog.write("Scan", f"{ids} channels got the transport stream id of their "
                                       "own transponder (dvbv5-scan wrote the network's first)")
            tpl = job.get("tpl")
            if found and tpl is not None and tpl.kind == "sat":
                fixed = repair_sat_channels(found, tpl.transponders)
                if fixed:
                    from .. import debuglog
                    debuglog.write("Scan", f"{fixed} channels had a symbol rate the tuner "
                                           "cannot tune; took the one of the list instead")
            self._scan_section_done(found)
            self.found += found
            self._debug_end(proc, len(found))
        self._run_next()

    # -- debug log --------------------------------------------------------------------

    def _debug_start(self, job, a, f, cmd):
        """The tuner, the first frequency and the call, so that a search that finds
        nothing can be followed in the debug log."""
        from .. import debuglog
        if not debuglog.enabled():
            return
        from ..tunernames import describe_device, frontend_info
        chip = (frontend_info(a, f) or {}).get("chip", "?")
        try:
            text = job["file"].read_text()
        except OSError:
            text = ""
        first = text.split("[CHANNEL]")[1].split() if text.count("[CHANNEL]") else []
        debuglog.write("Scan", f"adapter{a}/frontend{f}: {chip}; {describe_device(a, f)}")
        debuglog.write("Scan", f"{text.count('[CHANNEL]')} frequencies, the first: "
                       + " ".join(first))
        debuglog.write("Scan", "$ " + " ".join(cmd))
        self._debug_prev, self._debug_count = None, 0

    def _debug_line(self, line):
        """One line of dvbv5-scan; the same status line many times is written once
        with a count."""
        from .. import debuglog
        if not debuglog.enabled():
            return
        if line == getattr(self, "_debug_prev", None):
            self._debug_count += 1
            return
        self._debug_flush()
        debuglog.write("Scan", line)
        self._debug_prev = line

    def _debug_flush(self):
        from .. import debuglog
        if getattr(self, "_debug_count", 0):
            debuglog.write("Scan", f"(the line above {self._debug_count} more times)")
        self._debug_count = 0

    def _debug_end(self, proc, found):
        from .. import debuglog
        if not debuglog.enabled():
            return
        self._debug_flush()
        self._debug_prev = None
        code = proc.get_exit_status() if proc.get_if_exited() else "signal"
        stats = getattr(self, "_meter_last", None) or {}
        debuglog.write("Scan", f"dvbv5-scan ended ({code}), {found} channels; signal meter "
                       f"last read: {stats or 'nothing'}")

    # what the channel search window shows of the search (lindvb.ui.scanview);
    # the tuning of a single frequency shows none of it

    def _scan_started(self, jobs):
        pass

    def _scan_section(self, job):
        pass

    def _scan_line(self, line):
        pass

    def _scan_section_done(self, found):
        pass

    def _scan_channels(self, chans):
        """The channels of one transponder of LinDVB's own searches, as soon as
        they are read."""
        pass

    def _note_quality(self, line):
        """The C/N of each frequency dvbv5-scan reports: the better signal
        wins when two services ask for one programme number (lindvb.netinfo)."""
        m = _SCANNING.search(line)
        if m:
            self._scan_khz = int(m.group(1)) // 1000
            return
        m = _CN.search(line)
        khz = getattr(self, "_scan_khz", 0)
        if m and khz:
            q = getattr(self, "quality", None)
            if q is None:
                q = self.quality = {}
            q[khz] = max(q.get(khz, 0.0), float(m.group(1).replace(",", ".")))

    def _all_done(self):
        self._meter_stop()
        found, self.found = getattr(self, "found", []), []
        if self._read_networks(found):
            return
        self.start_btn.set_sensitive(True)
        self.stop_btn.set_sensitive(False)
        self._search_done(found)

    def _read_networks(self, found):
        """After dvbv5-scan: listen to the NIT of the frequencies found, on a
        thread, then go on with the search's end. False when there is nothing
        to read (no source whose numbers apply)."""
        from .. import netinfo, nitprobe
        sources = set(self.app.settings.get("lcn_sources", netinfo.DEFAULT_SOURCES) or ())
        mine = [c for c in found if netinfo.numbered_family(c) in sources]
        if not mine:
            return False
        a, f = self._current_adapter()
        self.log_line(_("\nReading the programme numbers of the networks…\n"))
        info, settings = self.app.networks.info, dict(self.app.settings)
        self._nit_stop = False

        def log(text):
            GLib.idle_add(self._debug_note, text)

        def work():
            try:
                nitprobe.read(mine, settings, a, f, info, log=log,
                              cancelled=lambda: self._nit_stop)
            except Exception as e:  # noqa: BLE001 - the channels found stay found
                log(f"NIT: {e}")
            GLib.idle_add(self._networks_read, found)

        threading.Thread(target=work, name="lindvb-nit", daemon=True).start()
        return True

    def _debug_note(self, text):
        from .. import debuglog
        debuglog.write("Scan", text)
        return False

    def _networks_read(self, found):
        self.app.networks.save()
        self.start_btn.set_sensitive(True)
        self.stop_btn.set_sensitive(False)
        self._search_done(found)
        return False


    # -- programme numbers from the networks (lindvb.netinfo) ---------------------------

    def _number_from_networks(self):
        """Number the channels as their networks say; ask once for the region
        or the NorDig channel list when the networks offer several."""
        info, st = self.app.networks.info, self.app.settings
        conflicts = self.app.apply_networks(getattr(self, "quality", None)) or []
        for _group, number, winner, losers in conflicts:
            self.log_line(_("Programme number {n}: {winner}; moved: {losers}\n").format(
                n=number, winner=winner.name,
                losers=", ".join(f"{c.name} ({c.lcn})" for c in losers)))
        regions = [(k, n) for k, n in info.regions() if n]
        if len(regions) > 1 and st.get("lcn_region", "") not in dict(regions):
            self._ask_choice(_("Region"), _("The network sends regional channels. "
                                            "Which region do you watch?"),
                             regions, self._region_chosen)
        lists = info.lists()
        nets = {nid for nid, *_r in lists}
        chosen = st.get("lcn_lists", {}) or {}
        for nid in sorted(nets):
            mine = [(lid, f"{name} ({country})") for n, lid, name, country in lists if n == nid]
            if len(mine) > 1 and str(chosen.get(str(nid), "")) not in dict(mine):
                self._ask_choice(_("Channel list"), _("The network offers several channel "
                                                      "lists. Which one should number "
                                                      "the channels?"),
                                 mine, lambda key, nid=nid: self._list_chosen(nid, key))
        if conflicts:
            self.log_line(_("Channels that lost a programme number to another one can "
                            "be given it in the channel editor.\n"))

    def _ask_choice(self, title, text, items, on_chosen):
        """A small window with *text* and a choice of *items* [(key, label)]."""
        win = Gtk.Window(title=title, transient_for=self, modal=True, default_width=420)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        label = Gtk.Label(label=text, wrap=True, xalign=0)
        drop = dropdown([lbl for _k, lbl in items])
        ok = Gtk.Button(label=_("OK"), halign=Gtk.Align.END)
        ok.add_css_class("suggested-action")

        def done(_b):
            on_chosen(items[drop.get_selected()][0])
            win.close()

        ok.connect("clicked", done)
        for w in (label, drop, ok):
            box.append(w)
        win.set_child(box)
        win.present()

    def _region_chosen(self, key):
        self.app.settings["lcn_region"] = key
        self.app.settings.save()
        self._renumber_after_choice()

    def _list_chosen(self, nid, key):
        lists = dict(self.app.settings.get("lcn_lists", {}) or {})
        lists[str(nid)] = key
        self.app.settings["lcn_lists"] = lists
        self.app.settings.save()
        self._renumber_after_choice()

    def _renumber_after_choice(self):
        if self.app.apply_networks(getattr(self, "quality", None)) is not None:
            self.app.window.reload_channels()


class ScanWindow(ScanEngine, Gtk.Window):
    def __init__(self, app, parent):
        super().__init__(title=_("Channel Search"), transient_for=parent,
                         default_width=1320, default_height=800)
        scanview.install_css()
        self.add_css_class("lindvb")
        self.add_css_class("lv-scan")
        self.app = app
        self.proc = None
        self._cancel = False
        self.jobs = []
        self.lists = []
        self.systems = []
        self.family = sl.TERR
        self.sat_rows = []
        self.region_choices = []
        self.position_choices = []
        self.memory = dict(app.settings.get("scan_choice") or {})

        sv = scanview
        side_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_start=14, margin_end=14,
                           margin_bottom=8)

        # reception: the tuner, what it receives, the LNB
        group, rows = sv.settings_group(_("Reception"))
        self.adapter = sv.compact_dropdown(dropdown(self._list_adapters() or [_("(no tuner)")]), 22)
        self.systems_label = Gtk.Label(wrap=True)
        sv.settings_row(rows, _("Device"), self.adapter, sub=self.systems_label,
                        icon="media-removable-symbolic")
        self.recep_label = Gtk.Label(label=_("Reception"))
        self.recep = sv.compact_dropdown(Gtk.DropDown.new_from_strings([""]))
        sv.follow_visible(self.recep_label, sv.settings_row(
            rows, self.recep_label, self.recep, icon="network-transmit-receive-symbolic"))
        self.recep_families = []
        self.lnb_label = Gtk.Label(label=_("LNB type"))
        self.lnb = sv.compact_dropdown(dropdown([n for n, _unused in LNB_TYPES]), 20)
        self.lnb_row = sv.settings_row(rows, self.lnb_label, self.lnb, icon="emblem-system-symbolic")
        self.uc_label = Gtk.Label(wrap=True, css_classes=["lv-dim"])
        self.uc_row = sv.settings_row(rows, self.uc_label, icon="emblem-system-symbolic")
        side_box.append(group)

        # satellite: one row per dish position, each with its DiSEqC port
        self.stack = Gtk.Stack(vhomogeneous=False, hhomogeneous=False)
        add_sat = Gtk.Button(label="+ " + _("Add satellite"), css_classes=["lv-link", "flat"],
                             tooltip_text=_("Search several dish positions behind a DiSEqC "
                                            "switch in one go"))
        add_sat.connect("clicked", lambda *_a: self._add_sat_row())
        sat, self.sat_box = sv.settings_group(_("Satellites"), add_sat)
        # how many satellites the tuner's DiSEqC switch or single cable supports
        self.switch_label = Gtk.Label(xalign=0, wrap=True, css_classes=["lv-set-note"])
        sat.append(self.switch_label)
        self.stack.add_named(sat, sl.SAT)

        # cable and terrestrial: country, then provider or region
        self.country_dd, self.region_dd = {}, {}
        for fam, second in ((sl.CABLE, _("Provider")), (sl.TERR, _("Region"))):
            pg, prow = sv.settings_group(_("Area"))
            self.country_dd[fam] = sv.compact_dropdown(_search_dropdown([""]), 20)
            self.region_dd[fam] = sv.compact_dropdown(_search_dropdown([""]), 20)
            sv.settings_row(prow, _("Country"), self.country_dd[fam])
            sv.settings_row(prow, second, self.region_dd[fam])
            self.country_dd[fam].connect("notify::selected",
                                         lambda *_a, f=fam: self._fill_regions(f))
            self.region_dd[fam].connect("notify::selected", lambda *_a: self._show_info())
            self.stack.add_named(pg, fam)
        side_box.append(self.stack)
        self.info = Gtk.Label(xalign=0, wrap=True, css_classes=["lv-set-note"])
        side_box.append(self.info)

        # options: the common ones as switches, the rest under "More options"
        group, rows = sv.settings_group(_("Options"))
        self.fta = Gtk.Switch()
        self.upd_names = Gtk.Switch(active=True)
        self.nit = Gtk.Switch(active=True)
        self.upd_only = Gtk.Switch()
        sv.settings_row(rows, _("Only add free-to-air channels"), self.fta)
        sv.settings_row(rows, _("Update channel names"), self.upd_names)
        # off for tuners whose driver locks no DVB-S2 (the STB0899 of the SkyStar
        # USB 2 HD CI, issue #378): each such transponder costs a long wait
        self.dvbs2 = Gtk.Switch(active=self.app.settings.get("scan_dvbs2", True))
        self.dvbs2_row = sv.settings_row(rows, _("Search DVB-S2 transponders (HD)"), self.dvbs2)
        self.dvbs2_row.set_tooltip_text(_(
            "Off: only the DVB-S transponders of the list are searched, without the "
            "frequencies the network announces. For tuners that receive no DVB-S2."))
        self.dvbs2_row.set_visible(self.family == sl.SAT)
        self.dvbs2.connect("notify::active", lambda *_a: self._show_info())
        more = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-set-card"],
                       margin_top=8)
        sv.settings_row(more, _("Search for additional frequencies (NIT)"), self.nit)
        sv.settings_row(more, _("Only update existing channels"), self.upd_only)
        self.root = Gtk.Entry()
        row = sv.settings_row(more, _("Group in the channel list"), self.root, below=True)
        row.set_tooltip_text(_(
            "The group the channels found are stored under (the column “Group” of the "
            "channel editor). Empty: the name of the satellite or region. With several "
            "satellites this text goes in front of each satellite's name."))
        self.group_by = sv.compact_dropdown(dropdown(GROUP_BY), 14)
        sv.settings_row(more, _("Group by"), self.group_by)
        add = Gtk.Button(label=_("Add folder…"),
                         tooltip_text=_("Folder with transponder lists "
                                        "(dtv-scan-tables or DVBViewer style .ini)"))
        add.connect("clicked", lambda *_a: self.on_add_folder())
        sv.settings_row(more, _("Own lists"), add)
        expander = Gtk.Expander(label=_("More options"), child=more, css_classes=["lv-set-more"])
        exp_row = Gtk.Box(css_classes=["lv-set-row"])
        exp_row.append(expander)
        expander.set_hexpand(True)
        rows.append(exp_row)
        side_box.append(group)

        self.start_btn = Gtk.Button(label=_("Start Search"), css_classes=["suggested-action"],
                                    hexpand=True)
        self.start_btn.connect("clicked", lambda *_a: self.on_start())
        self.stop_btn = Gtk.Button(label=_("Stop"), sensitive=False, hexpand=True,
                                   css_classes=["lv-stop"])
        self.stop_btn.connect("clicked", lambda *_a: self._stop())
        bar = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=10, margin_bottom=12)
        bar.append(self.start_btn)
        bar.append(self.stop_btn)
        # the engine counts the frequencies on a progress bar; the ring shows them here
        self.progress = Gtk.ProgressBar()

        self._build_meter()
        self.connect("close-request", lambda *_a: self._meter_stop() or False)
        self.log = Gtk.TextView(editable=False, monospace=True, cursor_visible=False)

        # left: what to search; right: before, during and after the search
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["lv-scan-side"])
        side_scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         child=side_box)
        side_scroll.set_size_request(440, -1)
        side.append(side_scroll)
        side.append(bar)
        accent = scanview.resolve_accent(app.settings)
        self.ready_view = scanview.ReadyView()
        self.run_view = scanview.RunView(accent, self.meter)
        self.log_panel = scanview.LogPanel(self.log)
        self.summary_view = scanview.SummaryView(self._new_search, self._to_channel_list)
        self.view = Gtk.Stack(hexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.view.add_named(self.ready_view, "ready")
        self.view.add_named(Gtk.ScrolledWindow(child=self.run_view,
                                               hscrollbar_policy=Gtk.PolicyType.NEVER), "run")
        self.view.add_named(Gtk.ScrolledWindow(child=self.summary_view,
                                               hscrollbar_policy=Gtk.PolicyType.NEVER), "done")
        self.view.add_css_class("lv-scan-main")
        self.info.connect("notify::label", lambda *_a: self.ready_view.info.set_text(
            self.info.get_text()))
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                        css_classes=["lv-scan-main"])
        self.view.set_vexpand(True)
        right.append(self.view)
        right.append(self.log_panel)
        box = Gtk.Box()
        box.append(side)
        box.append(right)
        self.set_child(box)
        self.prog = None
        self.adapter.connect("notify::selected", lambda *_a: self._tuner_changed())
        self.recep.connect("notify::selected", lambda *_a: self._family_changed())
        self._reload_lists()
        self._tuner_changed()

    # -- the tuner and what it receives ------------------------------------------------

    def _family_changed(self):
        i = self.recep.get_selected()
        if not self.recep_families:
            return
        self.family = self.recep_families[min(i, len(self.recep_families) - 1)]
        self.stack.set_visible_child_name(self.family)
        if getattr(self, "dvbs2_row", None) is not None:
            self.dvbs2_row.set_visible(self.family == sl.SAT)
        self._update_lnb_rows()
        if self.family == sl.SAT:
            self._fill_positions()
        else:
            self._fill_countries(self.family)
        self._show_info()

    # -- satellites -------------------------------------------------------------------

    def _fill_positions(self):
        self.switch_label.set_text(self.switch_text)
        self.position_choices = sl.positions(self._usable(), self.systems)
        labels = [c.label for c in self.position_choices] or [_("(no lists found)")]
        for row in list(self.sat_rows):
            self._remove_sat_row(row, keep_one=False)
        saved = self.memory.get(sl.SAT) or [[-1, DEFAULT_POSITION]]
        if self.virtual:
            saved = [[-1, DEFAULT_POSITION]]
        for item in saved:          # [port, position] or [port, position, searched]
            self._add_sat_row(item[0], item[1], labels, bool(item[2]) if len(item) > 2 else True)

    def _add_sat_row(self, port=None, pos=None, labels=None, active=True):
        if labels is None:
            labels = [c.label for c in self.position_choices] or [_("(no lists found)")]
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["lv-set-row"])
        check = Gtk.CheckButton(active=active, valign=Gtk.Align.CENTER,
                                tooltip_text=_("Search this satellite"))
        check.connect("toggled", lambda *_a: self._show_info())
        from .. import diseqc
        dd_port = dropdown(diseqc.port_labels(self.max_ports))
        dd_port.set_tooltip_text(_("DiSEqC port"))
        if port is None:                 # a new row: the next free port
            used = {r[1].get_selected() for r in self.sat_rows}
            port = next((p for p in range(self.max_ports) if p + 1 not in used), 0)
            if self.sat_rows and self.sat_rows[0][1].get_selected() == 0:
                self.sat_rows[0][1].set_selected(1)
                port = 1
        port = min(port, self.max_ports - 1)
        dd_port.set_selected(port + 1)
        dd_pos = scanview.compact_dropdown(_search_dropdown(labels), 24)
        if pos is None:
            taken = {r[2].get_selected() for r in self.sat_rows}
            pos = next((p for p in NEXT_POSITIONS
                        if sl.find_position(self.position_choices, p) not in taken),
                       DEFAULT_POSITION)
        i = sl.find_position(self.position_choices, pos)
        dd_pos.set_selected(max(i, 0))
        rm = Gtk.Button(label=_("Remove"), css_classes=["flat"], halign=Gtk.Align.FILL)
        tps = Gtk.Button(label=_("Transponders…"), css_classes=["flat"],
                         tooltip_text=_("Transponders: search single ones, add, change "
                                        "or remove them"))
        # "only": the transponders (lindvb.satedit.key) to search, None: all
        entry = (row, dd_port, dd_pos, rm, check, {"only": None})
        rm.connect("clicked", lambda *_a: self._remove_sat_row(entry))
        tps.connect("clicked", lambda *_a: self._open_transponders(entry))
        dd_port.connect("notify::selected", lambda *_a: self._show_info())
        dd_pos.connect("notify::selected", lambda *_a: self._pos_changed(entry))
        # first line: tick, satellite, menu; second line: the DiSEqC port
        menu_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for w in (tps, rm):
            w.get_child().set_xalign(0)
            menu_box.append(w)
        popover = Gtk.Popover(child=menu_box)
        tps.connect("clicked", lambda *_a: popover.popdown())
        rm.connect("clicked", lambda *_a: popover.popdown())
        menu = Gtk.MenuButton(icon_name="view-more-symbolic", popover=popover,
                              css_classes=["flat"], valign=Gtk.Align.CENTER)
        line = Gtk.Box(spacing=8)
        dd_pos.set_hexpand(True)
        for w in (check, dd_pos, menu):
            line.append(w)
        port_line = Gtk.Box(spacing=8, margin_start=4)
        port_line.append(Gtk.Label(label=_("DiSEqC port"), css_classes=["lv-set-sub"],
                                   hexpand=True, xalign=0))
        port_line.append(dd_port)
        row.append(line)
        row.append(port_line)
        self.sat_box.append(row)
        self.sat_rows.append(entry)
        self._update_sat_rows()

    def _pos_changed(self, entry):
        entry[5]["only"] = None          # a choice of transponders belongs to its position
        self._show_info()

    def _row_choice(self, entry):
        i = entry[2].get_selected()
        return self.position_choices[i] if i < len(self.position_choices) else None

    def _row_list(self, entry, systems=None):
        """The transponders the row searches: the position's (edited) list, or the ticked ones."""
        choice = self._row_choice(entry)
        if choice is None:
            return None
        tpl = satedit.satellite_list(choice, self.systems if systems is None else systems)
        only = entry[5]["only"]
        return satedit.only(tpl, only) if only is not None else tpl

    def _with_dvbs2(self):
        switch = getattr(self, "dvbs2", None)    # built after the first _show_info
        return switch is None or switch.get_active()

    def _searched_list(self, entry):
        """What the row searches: _row_list without the DVB-S2 transponders when the
        switch "Search DVB-S2 transponders" is off (a hand-ticked one stays)."""
        tpl = self._row_list(entry)
        if entry[5]["only"] is None and not self._with_dvbs2():
            tpl = without_dvbs2(tpl)
        return tpl

    def _open_transponders(self, entry):
        from .transponders import TransponderWindow
        choice = self._row_choice(entry)
        if choice is None or choice.position is None:
            return
        # the whole list, also the DVB-S2 transponders a DVB-S tuner leaves out
        whole = satedit.satellite_list(choice, ())

        def done(edited, only):
            if edited == "reset":
                satedit.reset(choice.position)
                only = None
            entry[5]["only"] = only
            self._show_info()
        TransponderWindow(self, choice.position, sl.format_position(choice.position), whole,
                          entry[5]["only"], satedit.is_edited(choice.position), done).present()

    def _remove_sat_row(self, entry, keep_one=True):
        if keep_one and len(self.sat_rows) <= 1:
            return
        self.sat_box.remove(entry[0])
        self.sat_rows.remove(entry)
        self._update_sat_rows()

    def _update_sat_rows(self):
        many = len(self.sat_rows) > 1
        for r in self.sat_rows:
            r[3].set_visible(many)
            r[4].set_visible(many)      # with one satellite there is nothing to choose
        self._show_info()

    # -- cable and terrestrial ----------------------------------------------------------

    def _fill_countries(self, fam):
        self.country_codes = sl.countries(self._usable(), fam, self.systems)
        if not self.virtual:
            self.country_codes = [c for c in self.country_codes if c[0] != sl.VIRTUAL]
        dd = self.country_dd[fam]
        dd.set_model(Gtk.StringList.new([n for _c, n in self.country_codes]))
        want = (self.memory.get(fam) or [None])[0]
        if self.virtual:
            want = sl.VIRTUAL
        if want is None:
            want = self._desktop_country()
        codes = [c for c, _n in self.country_codes]
        dd.set_selected(codes.index(want) if want in codes else 0)
        self._fill_regions(fam)

    @staticmethod
    def _desktop_country():
        import os
        for var in ("LC_ALL", "LC_TIME", "LANG"):
            val = os.environ.get(var, "")
            if "_" in val:
                cc = val.split("_", 1)[1][:2].lower()
                return "uk" if cc == "gb" else cc
        return ""

    def _fill_regions(self, fam):
        dd = self.country_dd[fam]
        codes = getattr(self, "country_codes", [])
        i = dd.get_selected()
        if fam != self.family or not codes or i >= len(codes):
            return
        country = codes[i][0]
        self.region_choices = sl.regions(self._usable(), fam, self.systems, country)
        rd = self.region_dd[fam]
        rd.set_model(Gtk.StringList.new([c.label for c in self.region_choices]
                                        or [_("(no lists found)")]))
        mem = self.memory.get(fam) or [None, None]
        labels = [c.label for c in self.region_choices]
        rd.set_selected(labels.index(mem[1]) if mem[0] == country and mem[1] in labels else 0)
        self._show_info()

    # -- what will be searched --------------------------------------------------------

    def _sat_jobs(self, searched_only=False):
        """(position choice, DiSEqC port) of every satellite row, or of the ticked ones."""
        jobs = []
        single = len(self.sat_rows) == 1
        for entry in self.sat_rows:
            _row, dd_port, dd_pos, _rm, check, _state = entry
            if searched_only and not (single or check.get_active()):
                continue
            i = dd_pos.get_selected()
            if i < len(self.position_choices):
                jobs.append((self.position_choices[i], dd_port.get_selected() - 1, entry))
        return jobs

    def _ports_clash(self):
        ports = [p for _c, p, _e in self._sat_jobs()]
        return len(ports) > 1 and (-1 in ports or len(set(ports)) < len(ports))

    def _region_choice(self):
        i = self.region_dd[self.family].get_selected()
        return self.region_choices[i] if i < len(self.region_choices) else None

    def _show_info(self):
        text = ""
        if self.family == sl.SAT:
            jobs = self._sat_jobs(searched_only=True)
            if self._ports_clash():
                text = _("Each satellite needs a DiSEqC port of its own.")
            elif not jobs and self.sat_rows:
                text = _("Tick the satellites to search.")
            elif jobs:
                n = sum(len(self._searched_list(e).transponders) for _c, _p, e in jobs)
                if any(e[5]["only"] is not None for _c, _p, e in jobs):
                    text = _("{n} transponders; where only some are ticked, just those "
                             "are searched.").format(n=n)
                elif not self._with_dvbs2():
                    text = _("{n} DVB-S transponders from the lists of these positions, "
                             "without DVB-S2.").format(n=n)
                else:
                    text = _("{n} transponders from the lists of these positions; "
                             "the search adds the ones the network announces (NIT).").format(n=n)
                edited = [sl.format_position(c.position) for c, _p, _e in jobs
                          if satedit.is_edited(c.position)]
                if edited:
                    text += " " + _("Own transponder list: {positions}.").format(
                        positions=", ".join(edited))
        else:
            c = self._region_choice()
            if c is not None:
                n = len(sl.scan_entries(c, self.systems))
                if c.blind:
                    text = _("Blind scan: tries {n} frequencies, about {minutes} min.").format(
                        n=n, minutes=sl.estimate_minutes(n))
                else:
                    text = _("{n} frequencies from the list.").format(n=n)
                    title = c.lists[0].title if c.lists else ""
                    if title:
                        text += f" {title}"
        self.info.set_text(text)
        self.info.set_visible(bool(text))
        if hasattr(self, "root"):
            self.root.set_placeholder_text(self._default_target() or _("e.g. Astra 19.2°E"))

    def _default_target(self):
        if self.family == sl.SAT:
            jobs = self._sat_jobs(searched_only=True)
            return sl.default_target(jobs[0][0], sl.SAT) if len(jobs) == 1 else ""
        c = self._region_choice()
        return sl.default_target(c, self.family) if c else ""

    def _remember(self):
        mem = dict(self.memory)
        if self.virtual:
            return
        if self.family == sl.SAT:
            mem[sl.SAT] = []
            for _row, dd_port, dd_pos, _rm, check, _state in self.sat_rows:
                i = dd_pos.get_selected()
                if i < len(self.position_choices):
                    mem[sl.SAT].append([dd_port.get_selected() - 1,
                                        self.position_choices[i].position, check.get_active()])
        else:
            codes = getattr(self, "country_codes", [])
            i = self.country_dd[self.family].get_selected()
            c = self._region_choice()
            if i < len(codes) and c is not None:
                mem[self.family] = [codes[i][0], c.label]
        self.memory = mem
        self.app.settings["scan_choice"] = mem
        self.app.settings.save()

    # -- lists ------------------------------------------------------------------------

    def on_add_folder(self):
        dlg = Gtk.FileDialog(title=_("Folder with transponder lists"))
        dlg.select_folder(self, None, self._folder_chosen)

    def _folder_chosen(self, dlg, res):
        try:
            path = dlg.select_folder_finish(res).get_path()
        except GLib.Error:
            return
        dirs = self.app.settings.get("transponder_dirs", [])
        if path not in dirs:
            dirs.append(path)
        self.app.settings["transponder_dirs"] = dirs
        self.app.settings.save()
        self._reload_lists()
        self._family_changed()

    # -- searching --------------------------------------------------------------------

    def on_start(self):
        a, f = self._current_adapter()
        tmp = Path(tempfile.mkdtemp(prefix="lindvb-scan-"))
        root = self.root.get_text().strip()
        jobs = []
        if self.family == sl.SAT:
            if not self._sat_jobs():
                self.log_line(_("No transponder list selected. Install dtv-scan-tables or add a folder.\n"))
                return
            if self._ports_clash():
                self.log_line(_("Each satellite needs a DiSEqC port of its own.") + "\n")
                return
            sat_jobs = self._sat_jobs(searched_only=True)
            if not sat_jobs:
                self.log_line(_("Tick the satellites to search.") + "\n")
                return
            dvbs2 = self.dvbs2.get_active()
            self.app.settings["scan_dvbs2"] = dvbs2
            for n, (choice, port, entry) in enumerate(sat_jobs):
                tpl = self._searched_list(entry)
                whole = entry[5]["only"] is None
                if not tpl.transponders:
                    continue
                path = tmp / f"initial-{n}.conf"
                path.write_text(write_scan_file(tpl))
                target = root if root and len(sat_jobs) == 1 else \
                    (f"{root} {tpl.name}".strip() if root else tpl.name)
                # single transponders: only these, not the ones the network announces
                jobs.append({"file": path, "total": len(tpl.transponders), "diseqc": port,
                             "root": target, "tpl": tpl, "out": tmp / f"channels-{n}.conf",
                             "nit": self.nit.get_active() and whole, "dvbs2": dvbs2,
                             # dvbv5-scan would add the DVB-S2 transponders the
                             # network announces: without DVB-S2 it keeps to the file
                             "file_only": not whole or not dvbs2})
        else:
            choice = self._region_choice()
            entries = sl.scan_entries(choice, self.systems) if choice else []
            if not entries:
                self.log_line(_("No transponder list selected. Install dtv-scan-tables or add a folder.\n"))
                return
            path = tmp / "initial.conf"
            path.write_text(sl.write_entries(entries))
            jobs.append({"file": path, "total": len(entries), "diseqc": -1,
                         "root": root or self._default_target(), "tpl": None,
                         "out": tmp / "channels.conf", "nit": self.nit.get_active()})
        if not jobs:
            self.log_line(_("This transponder list has no satellite transponders.\n"))
            return
        self._remember()
        self._begin(jobs, a, f)

    # -- the right side: progress and summary ------------------------------------------

    def _build_meter(self):
        """The signal of the frequency being searched, as rows under the lock state
        (the same widgets the engine fills, laid out for the card above the cells)."""
        from .charts import Bar
        self.meter = Gtk.Grid(column_spacing=10, row_spacing=4, hexpand=True, visible=False)
        self.lock_label = Gtk.Label(xalign=0)
        self.meter.attach(self.lock_label, 0, 0, 3, 1)
        self.meter_bars = {}
        for row, (key, title) in enumerate((("level", _("Signal")),
                                            ("quality", _("Signal quality"))), start=1):
            self.meter.attach(Gtk.Label(label=title, xalign=0, css_classes=["lv-dim"]), 0, row, 1, 1)
            bar = Bar(height=6)
            bar.set_valign(Gtk.Align.CENTER)
            value = Gtk.Label(xalign=1, width_chars=10)
            self.meter.attach(bar, 1, row, 1, 1)
            self.meter.attach(value, 2, row, 1, 1)
            self.meter_bars[key] = (bar, value)
        self._meter_source = None
        self._meter_fe = None
        self._meter_timer = 0
        return self.meter

    def _scan_started(self, jobs):
        from ..scanprogress import ScanProgress
        sections = []
        for j in jobs:
            tpl = j.get("tpl")
            pols = {round(t.frequency / 1000): t.polarity.upper()[:1]
                    for t in (tpl.transponders if tpl is not None else ()) if t.polarity}
            sections.append((j["root"], j["total"], pols))
        self.prog = ScanProgress(sections)
        self._known = {c.key for c in self.app.db.channels}
        self._started = time.monotonic()
        self.found = []
        self._live = []
        self.view.set_visible_child_name("run")
        self._refresh_run()

    def _scan_section(self, job):
        if self.prog is not None:
            self.prog.start_section(job["root"])
            self._refresh_run()

    def _scan_line(self, line):
        if self.prog is not None and self.prog.feed(line):
            self._refresh_run()

    def _scan_section_done(self, found):
        if self.prog is not None:
            self.prog.finish()
            self.prog.apply_channels(found)
            self._refresh_run(found_extra=found)

    def _scan_channels(self, chans):
        if self.prog is not None:
            self._live = getattr(self, "_live", []) + list(chans)
            self._refresh_run()

    def _refresh_run(self, found_extra=()):
        prog = self.prog
        live = getattr(self, "_live", [])
        found = list(getattr(self, "found", [])) + list(found_extra) + live
        tv, radio = count_kinds(found)
        # LinDVB's own searches hand over their channels as they go (_live);
        # for dvbv5-scan only the service lines of its log tell them
        live_tv, live_radio = (0, 0) if live else prog.live_counts()
        new = sum(1 for c in found if c.key not in self._known)
        encrypted = sum(1 for c in found if c.encrypted)
        s = prog.current
        name = (s.name if s else "") or self._default_target() or ""
        what = _("Transponders") if self.family == sl.SAT else _("Frequencies")
        title = f"{what} · {name}" if name else what
        self.run_view.update(prog, (tv + live_tv, radio + live_radio, new, encrypted), title)

    def _summary_sections(self, chans):
        out = []
        for s in self.prog.sections if self.prog else []:
            mine = [c for c in chans if c.root == s.name] if len(self.prog.sections) > 1 else chans
            if not s.done_searching:
                self.prog.index = self.prog.sections.index(s)
                self.prog.finish()
                self.prog.apply_channels(mine)
            tv, radio = count_kinds(mine)
            out.append((s.name, s.searched, s.with_signal, tv, radio))
        return out

    def _show_summary(self, chans, added=0, updated=0, hint=""):
        if self.prog is not None:
            self.prog.finish()
        tv, radio = count_kinds(chans)
        seconds = time.monotonic() - getattr(self, "_started", time.monotonic())
        self.summary_view.show(self._summary_sections(chans), (tv, radio, added, updated),
                               seconds, self.family == sl.SAT, hint)
        self.view.set_visible_child_name("done")

    def _new_search(self):
        self.prog = None
        self.view.set_visible_child_name("ready")

    def _remember_result(self, chans, before):
        """The keys of the channels this search added and updated, for the
        filters of the channel editor."""
        kept = {c.key for c in self.app.db.channels}
        keys = list(dict.fromkeys(c.key for c in chans if c.key in kept))
        self.app.settings["last_scan"] = {
            "new": [k for k in keys if k not in before],
            "updated": [k for k in keys if k in before]}
        self.app.settings.save()

    def _to_channel_list(self):
        """The channel editor, with the channels the search added (or else updated)."""
        last = self.app.settings.get("last_scan") or {}
        self.close()
        key = "scan_new" if last.get("new") else "scan_updated" if last.get("updated") else None
        self.app.show_editor(filter_key=key)

    def _search_done(self, chans):
        if not chans:
            self.log_line(_("\nNo channels found.\n"))
            hint = ""
            if getattr(self, "_status_seen", 0) and not self._status_any:
                hint = NO_SIGNAL_HINT()
                self.log_line(hint + "\n")
            self.app.settings["last_scan"] = {}
            self.app.settings.save()
            self._show_summary([], hint=hint)
            return
        added, updated = self._merge(chans)
        self._show_summary(chans, added, updated)

    def _merge(self, chans):
        grp = self.group_by.get_selected()
        for c in chans:
            if grp == 1:
                c.category = f"{c.frequency // 1000} MHz {c.polarity.upper()}"
            elif grp == 2:
                c.category = c.name[:1].upper()
        before = {c.key for c in self.app.db.channels}
        added, updated = self.app.db.merge(chans, update_only=self.upd_only.get_active(),
                                           fta_only=self.fta.get_active(),
                                           update_names=self.upd_names.get_active())
        self._remember_result(chans, before)
        self.app.db.save()
        self._number_from_networks()
        self.app.window.reload_channels()
        self.progress.set_fraction(1)
        self.log_line("\n" + found_text(chans))
        self.log_line(_("\nDone: {added} new, {updated} updated channels.\n").format(added=added, updated=updated))
        return added, updated
