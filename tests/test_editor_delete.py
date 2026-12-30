# SPDX-License-Identifier: GPL-2.0-or-later
"""Deleting a channel in the channel editor selects the next one, so the list
stays where it was instead of jumping back to the top (issue #378)."""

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
    from lindvb.ui.dialogs import EditorWindow
    app = windowsmoke.headless_app()
    app.settings.save = lambda: None
    app.db.save = lambda: None
    app.window = types.SimpleNamespace(reload_channels=lambda: None)
    app.db.channels = [Channel(f"Channel {i}", delsys="dvb-s", frequency=11953000,
                               polarity="h", sid=i + 1) for i in range(5)]
    ed = EditorWindow(app, None)
    names = lambda: [ed.store.get_item(i).data.name for i in range(ed.store.get_n_items())]
    shown = lambda: ed.current.name if ed.current else None
    ed.sel.set_selected(1)
    assert shown() == "Channel 1", shown()
    ed.on_delete()
    assert shown() == "Channel 2" and ed.sel.get_selected() == 1, (shown(), names())
    ed.on_delete()                       # the next one goes at once
    assert shown() == "Channel 3", shown()
    ed.sel.set_selected(2)               # the last row: the one above follows
    assert shown() == "Channel 4", shown()
    ed.on_delete()
    assert shown() == "Channel 3", shown()
    assert names() == ["Channel 0", "Channel 3"], names()
    ed._close_ok = True
    ed.destroy()
    print("OK")
""")


def test_delete_selects_the_next_channel(tmp_path):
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
