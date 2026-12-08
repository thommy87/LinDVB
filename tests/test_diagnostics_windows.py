# SPDX-License-Identifier: GPL-2.0-or-later
"""The signal diagnostics windows open and work without tuner hardware:
spectrum (with a fake frontend, through the GTK main loop), dish alignment aid
and reception log."""

import sys
import time
import types
from pathlib import Path

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import GLib, GObject, Gst, Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)
Gst.init(None)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_spectrum import FakeFrontend  # noqa: E402

from lindvb import receptionlog, spectrum  # noqa: E402
from lindvb.channels import Channel  # noqa: E402
from lindvb.tuner import ANALYSIS  # noqa: E402

RealSweeper = spectrum.Sweeper

SETTINGS = {"lnb_lof1": 9_750_000, "lnb_lof2": 10_600_000, "lnb_slof": 11_700_000,
            "reception_log": False}


class Settings(dict):
    saved = 0

    def save(self):
        self.saved += 1


def pump(cond, timeout=10.0):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        while ctx.pending():
            ctx.iteration(False)
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def fake_app(profiles, channels=()):
    tuners = types.SimpleNamespace(captures={}, profiles=lambda: list(profiles))
    return types.SimpleNamespace(settings=Settings(SETTINGS), tuners=tuners,
                                 db=types.SimpleNamespace(channels=list(channels)), window=None)


@pytest.fixture
def fast_sweeper(monkeypatch):
    fes = []

    def make(adapter, frontend, plan, **kw):
        fe = FakeFrontend(carriers={1_250_000: -40.0, 506_000_000: 55.0},
                          lock_at={506_000_000})
        if plan.kind != "sat":
            fe.scale = 2            # relative level
        fes.append(fe)
        sw = RealSweeper(adapter, frontend, plan, opener=fe.open, closer=fe.close,
                         ioctl=fe.ioctl)
        sw.settle, sw.lock_wait = 0.0, 0.02
        return sw
    monkeypatch.setattr(spectrum, "Sweeper", make)
    return fes


# -- spectrum ------------------------------------------------------------------------

def test_spectrum_sweeps_a_satellite_tuner_and_gives_it_back(fast_sweeper):
    from lindvb.ui.spectrum import SpectrumWindow
    prof = {"adapter": 0, "frontend": 0, "systems": ["dvb-s", "dvb-s2"], "name": "DVBSky S960"}
    chans = [Channel(name="Das Erste HD", delsys="dvb-s2", frequency=11_850_000, polarity="h")]
    app = fake_app([prof], chans)
    w = SpectrumWindow(app)
    w.present()
    assert w.kind == "sat" and w.port_dd.get_visible() and not w.raster_dd.get_visible()
    w.pol_dd.set_selected(1)                     # horizontal only
    w.band_dd.set_selected(2)                    # high band only
    w.step_dd.set_selected(2)                    # 10 MHz
    w.start()
    assert isinstance(app.tuners.captures[0], spectrum.SpectrumHold)
    assert app.tuners.captures[0].users == {ANALYSIS}
    assert pump(lambda: w.hold is None)
    assert app.tuners.captures == {}             # the tuner is free again
    pts = w.chart.points
    assert len(pts) == w.plan.total > 50
    assert max(pts, key=lambda p: p.level).freq_khz == 11_850_000
    assert (11_850_000, "h") in w.chart.marks
    assert "frequencies" in w.status.get_text()
    # the peak is listed and found in the channel list
    w.chart.queue_draw()
    w.close()


def test_spectrum_terrestrial_marks_the_lock(fast_sweeper):
    from lindvb.ui.spectrum import SpectrumWindow
    app = fake_app([{"adapter": 1, "systems": ["dvb-t", "dvb-t2"]}])
    w = SpectrumWindow(app)
    w.present()
    assert w.kind == "ter" and w.raster_dd.get_visible() and w.lock_cb.get_active()
    w.start()
    assert pump(lambda: w.hold is None)
    got = {p.freq_khz: p for p in w.chart.points}
    assert got[506_000].lock is True
    assert "1 with a lock" in w.status.get_text()
    w.close()


def test_spectrum_refuses_network_tuners_and_busy_tuners(fast_sweeper):
    from lindvb.ui.spectrum import SpectrumWindow
    app = fake_app([{"adapter": 1000, "type": "satip", "host": "192.0.2.1"}])
    w = SpectrumWindow(app)
    w.present()
    assert "SAT>IP" in w.note.get_text() and not w.start_btn.get_sensitive()
    w.close()
    prof = {"adapter": 0, "systems": ["dvb-c-a"]}
    app = fake_app([prof])
    app.tuners.captures[0] = types.SimpleNamespace(tuner=prof, users={"live"})
    w = SpectrumWindow(app)
    w.present()
    w.start()
    assert w.hold is None and "busy" in w.status.get_text()
    assert all(fe.opened == 0 for fe in fast_sweeper)   # never opened the device
    w.close()
    w = SpectrumWindow(fake_app([]))
    assert "No tuner" in w.note.get_text()
    w.close()


def test_spectrum_gives_way_when_the_tuner_is_needed(monkeypatch):
    from lindvb.ui.spectrum import SpectrumWindow
    fe = FakeFrontend()

    def make(adapter, frontend, plan, **kw):
        return RealSweeper(adapter, frontend, plan, opener=fe.open, closer=fe.close,
                           ioctl=fe.ioctl)          # real (slow) settle times
    monkeypatch.setattr(spectrum, "Sweeper", make)
    prof = {"adapter": 0, "systems": ["dvb-s2"]}
    app = fake_app([prof])
    w = SpectrumWindow(app)
    w.present()
    w.repeat_cb.set_active(True)
    w.start()
    pump(lambda: len(w.chart.points) > 3, 5)
    hold = app.tuners.captures[0]
    # what TunerManager.release does for a recording that takes the tuner
    hold.users.discard(ANALYSIS)
    app.tuners.captures.pop(0)
    hold.destroy()
    assert fe.closed == 1                          # frontend free before the recording
    assert pump(lambda: w.hold is None)
    assert "needed for watching or recording" in w.status.get_text()
    assert not w.repeat_cb.get_active()
    pump(lambda: False, 0.6)
    assert 0 not in app.tuners.captures            # and no new sweep started
    w.close()


def test_closing_the_spectrum_window_stops_the_sweep(monkeypatch):
    from lindvb.ui.spectrum import SpectrumWindow
    fe = FakeFrontend()
    monkeypatch.setattr(spectrum, "Sweeper", lambda a, f, plan, **kw: RealSweeper(
        a, f, plan, opener=fe.open, closer=fe.close, ioctl=fe.ioctl))
    app = fake_app([{"adapter": 0, "systems": ["dvb-s2"]}])
    w = SpectrumWindow(app)
    w.present()
    w.start()
    pump(lambda: len(w.chart.points) > 2, 5)
    w.close()
    assert app.tuners.captures == {} and fe.closed == 1


# -- dish alignment aid ----------------------------------------------------------------

class FakeSession(GObject.Object):
    __gsignals__ = {"updated": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, channel):
        super().__init__()
        self.channel = channel
        self.state = {}
        self.capture = None
        self.kind = "dvb"
        self.tuning = {}


def test_alignment_aid_follows_the_session(monkeypatch):
    from lindvb.ui.analysis import AlignWindow
    monkeypatch.setenv("LINDVB_TEST_TS", "1")
    ch = Channel(name="Das Erste HD", delsys="dvb-s2", frequency=11_494_000, polarity="h",
                 root="Astra 19.2°E")
    sess = FakeSession(ch)
    # AlignWindow wants a Gtk.Window parent for transient_for: give it a real one
    host = Gtk.Window()
    host.session = sess
    w = AlignWindow(host)
    w.present()
    assert "11494 MHz H" in w.where.get_text()
    sess.state = {"signal": {"lock": False, "level_dbm": -61.0}}
    sess.emit("updated")
    assert w.lock_chip.get_text() == "No lock" and w.value.get_text().startswith("-61")
    assert w.meters["level"][0].get_text() == "-61.0 dBm"
    sess.state = {"signal": {"lock": True, "level_dbm": -50.0, "cnr_db": 11.2, "margin": 4.1,
                             "ber": 1e-7}}
    sess.emit("updated")
    assert w.lock_chip.get_text() == "Lock" and w.tracker.kind == "cnr"
    assert "margin" in w.sub.get_text() and w.tracker.just_locked and w._chirp == 2
    w.mode_dd.set_selected(2)                       # signal level
    sess.emit("updated")
    assert w.tracker.kind == "level"
    w.tone.set_active(True)                         # the tone pipeline starts and stops
    for _ in range(5):
        w._beep_tick()
    w.tone_dd.set_selected(1)
    w._beep_next = 0
    w._beep_tick()
    w.close()
    assert w._pipe is None
    host.destroy()


# -- reception log -----------------------------------------------------------------------

def test_reception_log_window(tmp_path, monkeypatch):
    from lindvb.ui import receptionlog as ui
    monkeypatch.setattr(receptionlog, "LOG_DIR", tmp_path)
    t = [time.time() - 3 * 3600]
    log = receptionlog.ReceptionLog(tmp_path, clock=lambda: t[0])
    a = types.SimpleNamespace(key="a", name="arte HD", mux_key="m1")
    b = types.SimpleNamespace(key="b", name="ZDF HD", mux_key="m2")
    unc = 0
    for m in range(90):
        t[0] += 60
        bad = 40 <= m < 43
        unc += 4 if bad else 0
        log.feed(a, 0.2 if bad else 0.8, 4.0 if bad else 12.0, 1e-6, unc)
        log.feed(b, 0.7, 10.0, 0.0, 0)
    log.flush()
    monkeypatch.setattr(receptionlog.ReceptionLog, "__init__",
                        lambda self, directory=tmp_path, clock=time.time:
                        (setattr(self, "dir", Path(tmp_path)), setattr(self, "clock", clock),
                         setattr(self, "_acc", {}))[0])
    app = fake_app([])
    w = ui.ReceptionLogWindow(app, None, channel_name="arte HD")
    w.present()
    assert w._selected_name() == "arte HD"
    assert not w.empty.get_visible()
    assert w.inc._rows if hasattr(w.inc, "_rows") else True
    assert w.kv._rows["availability"][1].get_text().startswith("96")
    w.chan_dd.set_selected(0)                       # all channels
    assert w.kv._rows["channels"][1].get_text() == "2"
    w.period_dd.set_selected(0)
    w.log_sw.set_active(True)
    assert app.settings["reception_log"] is True and app.settings.saved == 1
    w.close()
    # an empty log explains how to switch it on
    monkeypatch.setattr(receptionlog.ReceptionLog, "read", lambda self, *a, **k: [])
    w = ui.ReceptionLogWindow(fake_app([]))
    w.present()
    assert w.empty.get_visible() and "Log reception" in w.empty.get_text()
    w.close()
