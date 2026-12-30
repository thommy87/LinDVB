# SPDX-License-Identifier: GPL-2.0-or-later
"""After a channel search, "Show in the channel editor" opens the channel
editor with the channels the search added (or else updated)."""

import textwrap

import pytest

pytest.importorskip("gi")

import windowsmoke  # noqa: E402  (needs gi)

SCRIPT = textwrap.dedent("""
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
    windowsmoke.run_script(SCRIPT, tmp_path)
