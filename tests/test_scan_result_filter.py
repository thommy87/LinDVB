# SPDX-License-Identifier: GPL-2.0-or-later
"""After a channel search, "Show in the channel editor" opens the channel
editor with the channels the search added (or else updated)."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytest.importorskip("gi")

SCRIPT = textwrap.dedent("""
    import sys, types
    from gi.repository import Gst, Gtk
    Gst.init(None)
    if not Gtk.init_check():
        print("SKIP no display")
        sys.exit(0)
    import windowsmoke
    from lindvb.channels import Channel
    from lindvb.ui import scan
    from lindvb.ui.dialogs import EditorWindow
    app = windowsmoke.headless_app()
    app.settings.save = lambda: None
    old = Channel("Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h", sid=1)
    other = Channel("Arte", delsys="dvb-s2", frequency=10744000, polarity="h", sid=2)
    app.db.channels = [old, other]
    found = [Channel("Das Erste HD", delsys="dvb-s2", frequency=11494000, polarity="h", sid=1),
             Channel("ZDF HD", delsys="dvb-s2", frequency=11953000, polarity="h", sid=3)]
    before = {c.key for c in app.db.channels}
    app.db.merge(found)
    win = types.SimpleNamespace(app=app)
    scan.ScanWindow._remember_result(win, found, before)
    last = app.settings["last_scan"]
    assert last == {"new": [found[1].key], "updated": [old.key]}, last
    shown = {}
    app.show_editor = lambda **kw: shown.update(kw)
    win.close = lambda: None
    scan.ScanWindow._to_channel_list(win)
    assert shown == {"filter_key": "scan_new"}, shown
    for key, names in (("scan_new", ["ZDF HD"]), ("scan_updated", ["Das Erste HD"]),
                       (None, ["Arte", "Das Erste HD", "ZDF HD"])):
        ed = EditorWindow(app, None, filter_key=key)
        got = sorted(ed.store.get_item(i).data.name for i in range(ed.store.get_n_items()))
        assert got == names, (key, got)
        ed._close_ok = True
        ed.destroy()
    print("OK")
""")


def test_editor_shows_the_result_of_the_last_search(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SNAP")}
    env.update(HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / ".config"),
               XDG_DATA_HOME=str(tmp_path / ".local/share"),
               XDG_CACHE_HOME=str(tmp_path / ".cache"),
               PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))))
    out = subprocess.run([sys.executable, "-c", SCRIPT], env=env, cwd=tmp_path,
                         capture_output=True, text=True, timeout=120)
    if out.stdout.startswith("SKIP"):
        pytest.skip(out.stdout.strip())
    assert out.returncode == 0 and "OK" in out.stdout, out.stdout + out.stderr
