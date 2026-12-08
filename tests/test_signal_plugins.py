# SPDX-License-Identifier: GPL-2.0-or-later
"""Plugin API 1.2: the read-only signal figures of the live channel."""

import os
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
os.environ["LINDVB_NO_BUNDLED_PLUGINS"] = "1"

from lindvb import plugins as plugmod  # noqa: E402
from lindvb.channels import Channel  # noqa: E402
from lindvb.plugins import API_VERSION, SIGNAL_FIELDS, PluginManager  # noqa: E402


def manager_with(tmp_path, monkeypatch, code):
    d = tmp_path / "plugins"
    d.mkdir()
    (d / "sig.py").write_text(code)
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(d))
    logs = []
    mgr = PluginManager({}, log=logs.append)
    mgr.load_all()
    assert not mgr.failed, mgr.failed
    return mgr, logs, mgr.plugins[0].module


LISTENER = """
MIN_API = (1, 2)
seen = []
latest = []
def register(api):
    api.add_signal_listener(seen.append)
    api.add_hook("signal-stats", lambda s: latest.append(api.signal_stats()))
"""


def test_api_version_and_listener_gets_a_read_only_copy(tmp_path, monkeypatch):
    assert API_VERSION >= (1, 2)
    mgr, _logs, mod = manager_with(tmp_path, monkeypatch, LISTENER)
    assert mgr.wants_signal()
    src = {"time": 1.0, "channel": "Das Erste HD", "channel_key": "k", "lock": True,
           "cnr_db": 11.5, "secret": "not for plugins"}
    mgr.emit_signal(src)
    s = mod.seen[0]
    assert s["cnr_db"] == 11.5 and s["lock"] is True and s["level_dbm"] is None
    assert set(s) == set(SIGNAL_FIELDS) and "secret" not in s
    with pytest.raises(TypeError):
        s["lock"] = False                                # read only
    src["cnr_db"] = 0.0
    assert s["cnr_db"] == 11.5                           # a copy, not the caller's dict
    assert mod.latest[0] is s                            # signal_stats() is the same
    # a new channel or stopping clears the figures
    mgr.emit("channel-tuned", None, None)
    assert mgr.last_signal is None
    mgr.emit_signal({"time": 2.0, "lock": False})
    mgr.emit("playback-stopped", None)
    assert mgr.last_signal is None
    mgr.emit_signal(None)
    assert mgr.last_signal is None


def test_no_listener_no_work_and_no_scripts(tmp_path, monkeypatch):
    mgr = PluginManager({}, log=lambda m: None)
    assert not mgr.wants_signal()
    started = []
    monkeypatch.setattr("lindvb.hooks.run", lambda *a, **k: started.append(a))
    mgr.emit_signal({"time": 1.0, "lock": True})
    assert started == []                                 # never a script every second


def test_failing_listener_is_reported_once(tmp_path, monkeypatch):
    mgr, logs, _mod = manager_with(tmp_path, monkeypatch, """
calls = []
def register(api):
    def bad(stats):
        calls.append(1)
        raise ValueError("boom")
    api.add_signal_listener(bad)
""")
    for i in range(5):
        mgr.emit_signal({"time": float(i), "lock": True})
    assert len(mgr.plugins[0].module.calls) == 5         # still called
    assert sum("boom" in m for m in logs) == 1           # logged once
    assert "boom" in mgr.runtime_errors["sig"] if "sig" in mgr.runtime_errors else \
        any("boom" in v for v in mgr.runtime_errors.values())


def test_too_old_lindvb_does_not_load_a_1_2_plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(plugmod, "API_VERSION", (1, 1))
    d = tmp_path / "p"
    d.mkdir()
    (d / "sig.py").write_text(LISTENER)
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(d))
    mgr = PluginManager({}, log=lambda m: None)
    mgr.load_all()
    assert mgr.failed


def test_reception_monitor_feeds_the_plugins(tmp_path, monkeypatch):
    from lindvb.analysis import ReceptionMonitor
    monkeypatch.setenv("LINDVB_TEST_TS", "1")            # no frontend device
    mgr, _logs, mod = manager_with(tmp_path, monkeypatch, LISTENER)
    settings = {"reception_log": False, "analysis_warn": False, "frontend": 0}
    app = types.SimpleNamespace(settings=settings, plugins=mgr)
    mon = ReceptionMonitor(app)
    assert mon.active                                    # because a plugin listens
    ch = Channel(name="ZDF HD", delsys="dvb-s2", frequency=11_362_000, polarity="h",
                 modulation="8psk", fec="2/3")
    cap = types.SimpleNamespace(adapter=0, frontend=0, channel=ch)
    mon.feed(cap, {"lock": True, "signal": 50000, "snr": 120, "ber": 0, "unc": 3}, None)
    s = mod.seen[-1]
    assert s["channel"] == "ZDF HD" and s["channel_key"] == ch.key and s["adapter"] == 0
    assert s["lock"] is True and s["unc"] == 3 and s["source"] == "driver"
    assert s["cnr_db"] == pytest.approx(12.0) and s["required_cn"] is not None
    assert s["margin"] == pytest.approx(s["cnr_db"] - s["required_cn"])
    # without a listener and without log/warnings the monitor does nothing
    mgr.hooks.clear()
    assert not mon.active
    mon.feed(cap, {"lock": True}, None)
    assert len(mod.seen) == 1


def test_example_signal_watch(tmp_path, monkeypatch):
    monkeypatch.setenv("LINDVB_PLUGIN_PATH", str(ROOT / "plugins" / "examples"))
    mgr = PluginManager({}, log=lambda m: None)
    mgr.load_all()
    assert not mgr.failed, mgr.failed
    mod = next(p.module for p in mgr.plugins if p.module_name == "signal_watch")
    monkeypatch.setattr(mod, "LOG", tmp_path / "w.log")
    monkeypatch.setattr(mod, "WEBHOOK", "")
    base = {"time": 1.0, "channel": "arte HD", "lock": True, "margin": 5.0, "unc": 0}
    mgr.emit_signal(base)
    mgr.emit_signal({**base, "time": 2.0, "margin": 1.0})
    mgr.emit_signal({**base, "time": 3.0, "margin": 1.2})
    mgr.emit_signal({**base, "time": 4.0, "unc": 7, "margin": 6.0})
    mgr.emit_signal({**base, "time": 5.0, "unc": 7, "margin": 6.0})
    lines = (tmp_path / "w.log").read_text().splitlines()
    assert len(lines) == 2
    assert "weak reception (only 1.0 dB margin)" in lines[0]
    assert "good again" in lines[1]
    assert mod.problem({"lock": False}, None) == "no lock"
    assert mod.problem({**base, "unc": 9}, 7) == "2 uncorrectable blocks"
    shown = []
    win = types.SimpleNamespace(set_status=shown.append)
    action = next(cb for _p, label, cb in mgr.menu_actions if label == "Example: signal figures")
    action(types.SimpleNamespace(window=win))
    assert shown and "arte HD" in shown[0]
