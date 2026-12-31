# SPDX-License-Identifier: GPL-2.0-or-later
"""The channel editor's column filters: a filter field per column narrows the
list, "select all" takes every row left, Delete asks and removes them."""

import textwrap

import pytest

pytest.importorskip("gi")

import windowsmoke  # noqa: E402  (needs gi)

SCRIPT = textwrap.dedent("""
    from lindvb.channels import Channel
    from lindvb.ui.dialogs import EditorWindow
    app = windowsmoke.headless_app()
    app.settings.save = lambda: None
    app.db.save = lambda: None
    app.window = types.SimpleNamespace(reload_channels=lambda: None)
    app.db.channels = (
        [Channel(f"Sky {i}", delsys="dvb-s2", frequency=11953000, polarity="h",
                 sid=i + 1, root="Astra", category="Pay") for i in range(4)] +
        [Channel(f"Radio {i}", delsys="dvb-s", frequency=12265500, polarity="h",
                 sid=20 + i, root="Astra", radio=True) for i in range(3)] +
        [Channel("Das Erste", delsys="dvb-c", frequency=330000, sid=40, root="Kabel")])
    ed = EditorWindow(app, None)
    names = lambda: [ed.store.get_item(i).data.name for i in range(ed.store.get_n_items())]
    assert len(names()) == 8, names()
    ed.colfilter["delsys"].set_text("=dvb-s2")
    ed.refresh()                                   # (the typing pause, without a main loop)
    assert names() == ["Sky 0", "Sky 1", "Sky 2", "Sky 3"], names()
    ed.colfilter["name"].set_text("!sky 0|sky 3")
    ed.refresh()
    assert names() == ["Sky 1", "Sky 2"], names()
    ed.clear_colfilters()
    ed.colfilter["category"].set_text("=")         # no category
    ed.colfilter["root"].set_text("astra")
    ed.refresh()
    assert names() == ["Radio 0", "Radio 1", "Radio 2"], names()
    ed.select_all_rows()
    assert [c.name for c in ed._marked()] == names()
    asked = []
    Gtk.AlertDialog.choose = lambda dlg, parent, cancel, cb: asked.append(dlg.props.message)
    ed.on_delete()                                 # asks first, deletes nothing yet
    assert asked == ["Delete 3 channels?"] and len(app.db.channels) == 8, asked
    ed._delete(ed._marked())                       # "Delete" in the question
    ed.clear_colfilters()
    ed.refresh()
    assert names() == ["Sky 0", "Sky 1", "Sky 2", "Sky 3", "Das Erste"], names()
    ed.colfilter["#"].set_text(">=3")              # numbers 1..5 now
    ed.refresh()
    assert names() == ["Sky 2", "Sky 3", "Das Erste"], names()
    ed._close_ok = True
    ed.destroy()
    print("OK")
""")


def test_column_filters_select_and_delete(tmp_path):
    windowsmoke.run_script(SCRIPT, tmp_path)
