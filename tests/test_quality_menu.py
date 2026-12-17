"""Picture Quality in the control bar's menu: the variants the channel
offers, its own choice remembered per channel, the profile otherwise."""

import types

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

if not Gtk.init_check():
    pytest.skip("no display", allow_module_level=True)

from lindvb import streamquality  # noqa: E402
from lindvb.ui.window import MainWindow  # noqa: E402

FOUND = [{"height": 360, "width": 640, "bandwidth": 800000},
         {"height": 720, "width": 1280, "bandwidth": 3000000},
         {"height": 1080, "width": 1920, "bandwidth": 6000000}]


class _Settings(dict):
    saved = 0

    def save(self):
        self.saved += 1


def _win(found, radio=False, **settings):
    chan = types.SimpleNamespace(key="iptv:one", url="http://tv.example/one.m3u8", name="One",
                                 radio=radio, spi_id="")
    action = Gio.SimpleAction.new_stateful("stream-quality", GLib.VariantType.new("s"),
                                           GLib.Variant.new_string("-"))
    w = types.SimpleNamespace(
        stream_quality_menu=Gio.Menu(), current=chan, settings=_Settings(settings),
        player=types.SimpleNamespace(variants={chan.url: found}, uri=None),
        lookup_action=lambda name: action, flashed=[], zapped=[])
    w.flash = w.flashed.append
    w.zap = w.zapped.append
    for name in ("_stream_variants", "_rebuild_quality_menu", "set_stream_quality"):
        setattr(w, name, getattr(MainWindow, name).__get__(w))
    w._radio_streams_used = MainWindow._radio_streams_used
    return w, action


def _labels(menu):
    out = []
    for i in range(menu.get_n_items()):
        sec = menu.get_item_link(i, Gio.MENU_LINK_SECTION)
        for m in ([sec] if sec is not None else []):
            for j in range(m.get_n_items()):
                out.append(m.get_item_attribute_value(j, "label").get_string())
        if sec is None:
            out.append(menu.get_item_attribute_value(i, "label").get_string())
    return out


def test_menu_lists_the_offered_sizes_best_first():
    w, action = _win(FOUND, stream_quality="hd")
    w._rebuild_quality_menu()
    labels = _labels(w.stream_quality_menu)
    assert labels[2:] == ["1080p", "720p", "360p"]
    assert "High (up to 1080p)" in labels[0] and action.get_state().get_string() == ""


def test_a_choice_is_remembered_for_the_channel_and_plays_again():
    w, action = _win(FOUND, stream_quality="hd")
    w.set_stream_quality("h720")
    assert w.settings["stream_qualities"] == {"iptv:one": "h720"} and w.settings.saved == 1
    assert w.zapped == [w.current] and w.flashed and "720p" in w.flashed[0]
    assert streamquality.choice_for(w.settings, "iptv:one") == "h720"
    w._rebuild_quality_menu()
    assert action.get_state().get_string() == "h720"
    w.set_stream_quality("")            # back to the profile
    assert w.settings["stream_qualities"] == {} and len(w.zapped) == 2
    w.set_stream_quality("")            # nothing changed: no new start
    assert len(w.zapped) == 2


def test_nothing_to_choose():
    w, action = _win(FOUND[:1])
    w._rebuild_quality_menu()
    assert _labels(w.stream_quality_menu) == ["Not offered by this channel"]
    assert action.get_state().get_string() == "-"


def test_radio_station_with_radiodns_streams(monkeypatch):
    """A radio station whose RadioDNS bearers name several streams: they are
    the choice, by bitrate; its own address is "automatic"."""
    from lindvb import radiodns
    streams = [{"id": "https://r.example/low", "bitrate": 64, "mime": "audio/mpeg"},
               {"id": "https://r.example/high", "bitrate": 192, "mime": "audio/aac"}]
    monkeypatch.setattr(radiodns, "station_streams", lambda ident, cache=None: streams)
    w, action = _win([], radio=True, radio_quality="mid")
    w.current.url, w.current.spi_id = "https://r.example/mid", "h:80/f/s"
    w._rebuild_quality_menu()
    labels = _labels(w.stream_quality_menu)
    assert labels[1] == "Automatic (the station's own stream)" and "128 kbit/s" in labels[0]
    assert labels[2:] == ["192 kbit/s AAC", "64 kbit/s MP3"]
    w.set_stream_quality("b64000")
    assert w.flashed == ["Sound quality: 64 kbit/s MP3"]
    assert streamquality.play_url(w.current, w.settings) == "https://r.example/low"
