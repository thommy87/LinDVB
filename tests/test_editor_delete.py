# SPDX-License-Identifier: GPL-2.0-or-later
"""Deleting channels in the channel editor: the next one gets selected, so the
list stays where it was instead of jumping back to the top, and several rows
(Ctrl / Shift + click, Ctrl+A) go at once (issue #378)."""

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
    # several rows: Ctrl / Shift + click, then Delete asks first
    app.db.channels[:] = [Channel(f"More {i}", delsys="dvb-s", frequency=12187500,
                                  polarity="h", sid=10 + i) for i in range(6)]
    ed.order = list(app.db.channels)
    ed.refresh()
    ed.sel.set_selected(1)
    ed.sel.select_item(2, False)
    ed.sel.select_item(4, False)
    assert shown() == "More 1", shown()            # the form stays on the first one
    assert [c.name for c in ed._marked()] == ["More 1", "More 2", "More 4"]
    asked = []
    Gtk.AlertDialog.choose = lambda dlg, parent, cancel, cb: asked.append(dlg.props.message)
    ed.on_delete()
    assert asked == ["Delete 3 channels?"] and len(names()) == 6, (asked, names())
    ed._delete(ed._marked())
    assert names() == ["More 0", "More 3", "More 5"], names()
    assert shown() == "More 3", shown()
    assert [c.name for c in app.db.channels] == names()
    ed.sel.select_all()                            # Ctrl+A: the whole list
    ed._delete(ed._marked())
    assert names() == [] and app.db.channels == [] and shown() is None
    ed._close_ok = True
    ed.destroy()
    print("OK")
""")


def test_delete_keeps_the_place_and_takes_several(tmp_path):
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
