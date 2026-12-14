# SPDX-License-Identifier: GPL-2.0-or-later
"""A live DASH manifest saved to a file (Alex's SRF dash-master.mpd in the
snap, 14.12.): the player plays the address it names, or says it cannot."""
import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from lindvb import player as playermod  # noqa: E402

Gst.init(None)


def bare_player():
    p = playermod.Player.__new__(playermod.Player)
    p.errors, p.uri = [], None
    p.emit = lambda name, text: p.errors.append((name, text))
    p._teardown = lambda: None
    return p


def test_saved_live_manifest_without_address(tmp_path):
    f = tmp_path / "dash-master.mpd"
    f.write_text('<MPD type="dynamic"><Period start="PT24438H"/></MPD>')
    p = bare_player()
    assert p._saved_dash(f.as_uri()) is None
    assert p.errors and p.errors[0][0] == "error" and "web address" in p.errors[0][1]


def test_saved_live_manifest_with_address(tmp_path):
    f = tmp_path / "live.mpd"
    f.write_text('<MPD type="dynamic"><Location>https://h/live.mpd</Location></MPD>')
    p = bare_player()
    assert p._saved_dash(f.as_uri()) == "https://h/live.mpd" and not p.errors


def test_static_manifest_plays_from_the_file(tmp_path):
    f = tmp_path / "film.mpd"
    f.write_text('<MPD type="static"><Period/></MPD>')
    p = bare_player()
    assert p._saved_dash(f.as_uri()) == f.as_uri() and not p.errors
