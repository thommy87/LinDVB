# SPDX-License-Identifier: GPL-2.0-or-later
"""Preferences › Internet › Radio: the playlists of internet radio stations
apart from the IPTV ones. A list imported there makes radio stations of
all its entries (many station lists do not say radio="true"); a list
imported before shows where most of its channels belong."""

import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from lindvb import iptvsources  # noqa: E402
from lindvb.channels import Channel, ChannelDB  # noqa: E402
from lindvb.ui import iptv  # noqa: E402


class _Settings(dict):
    def save(self):
        pass


def _row(box, title, widget, hint="", stacked=False):
    box.append(widget)
    return widget


def _chan(name, radio=False, root="ch"):
    """A channel as the importer makes it: its list's file name as group."""
    return Channel(name=name, delsys="iptv", url=f"http://s/{name}", radio=radio, root=root)


@pytest.fixture
def panels(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelDB, "path", tmp_path / "channels.json")
    monkeypatch.setattr(iptv, "fetch_logos", lambda app: None)
    app = types.SimpleNamespace(settings=_Settings(iptv_sources=[]), db=ChannelDB(),
                                window=None)
    tv, radio = iptv.IPTVPanel(app, _row), iptv.IPTVPanel(app, _row, radio=True)
    tv.peers = radio.peers = [tv, radio]
    return app, tv, radio


def _shown(panel):
    return [panel.store.get_item(i).data["root"] for i in range(panel.store.get_n_items())]


def test_a_list_is_radio_when_imported_as_one_or_mostly_stations():
    chans = [_chan("a", True), _chan("b", True), _chan("c")]
    for c in chans:
        c.root = "mix"
    assert iptvsources.is_radio(chans, {"root": "mix"})
    assert not iptvsources.is_radio(chans[1:], {"root": "mix"})         # one of two: TV
    assert not iptvsources.is_radio(chans, {"root": "other"})           # no channels
    assert iptvsources.is_radio([], {"root": "x", "radio": True})
    assert not iptvsources.is_radio(chans, {"root": "mix", "radio": False})


def test_the_radio_section_makes_stations(panels):
    app, tv, radio = panels
    radio._apply("url", "https://x/ch.m3u", [_chan("Radio Swiss Jazz"), _chan("Couleur 3")])
    tv._apply("url", "https://x/de.m3u", [_chan("3sat", root="de"), _chan("arte", root="de")])
    assert all(c.radio for c in app.db.channels if c.root == "ch")
    assert not any(c.radio for c in app.db.channels if c.root == "de")
    assert _shown(radio) == ["ch"] and _shown(tv) == ["de"]
    assert iptvsources.find(app.settings["iptv_sources"], "https://x/ch.m3u")["radio"] is True
    assert "2" in radio.status.get_text() and "2" in tv.status.get_text()


def test_a_station_list_imported_as_iptv_shows_under_radio(panels):
    """As before this section: an M3U with radio="true" imported under IPTV."""
    app, tv, radio = panels
    tv._apply("url", "https://x/ch.m3u", [_chan("Radio Swiss Jazz", True), _chan("Couleur 3", True)])
    assert _shown(radio) == ["ch"] and _shown(tv) == []
    # updated from there it stays a station list
    radio._apply("url", "https://x/ch.m3u", [_chan("Radio Swiss Jazz")], replace=True)
    assert [c.radio for c in app.db.channels] == [True]
    assert _shown(radio) == ["ch"]


def test_no_tv_servers_in_the_radio_section(panels):
    _app, tv, radio = panels
    assert tv.xt_btn is not None and tv.th_btn is not None
    assert radio.xt_btn is None and radio.th_btn is None
    radio._busy(True)                       # the buttons it has
    radio._busy(False)
