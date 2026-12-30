# SPDX-License-Identifier: GPL-2.0-or-later
"""Deleting a channel in the channel editor selects the next one, so the list
stays where it was instead of jumping back to the top (issue #378)."""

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
    windowsmoke.run_script(SCRIPT, tmp_path)
