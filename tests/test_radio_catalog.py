# SPDX-License-Identifier: GPL-2.0-or-later
"""Preferences › Internet › Radio › Station lists (30.11.2026): the country
and genre playlists of radio-playlists, chosen with ticks and imported at
once. A station in several lists ("Germany" and "Christmas") is in the
channel list once, and the list filter shows it under each of its lists."""

import json
import types

import pytest

from lindvb import iptvsources, listfilter, radiocatalog
from lindvb.channels import Channel, ChannelDB

BASE = radiocatalog.BASE


def _index(*extra):
    items = [
        {"type": "country", "id": "de", "name": "Germany", "stations": 300,
         "url": BASE + "countries/de.m3u"},
        {"type": "country", "id": "at", "name": "Austria", "stations": 120,
         "url": BASE + "countries/at.m3u"},
        {"type": "country", "id": "zz", "name": "Nowhere  Land", "stations": 7,
         "url": BASE + "countries/zz.m3u"},
        {"type": "genre", "id": "christmas", "name": "Christmas", "stations": 300,
         "url": BASE + "genres/christmas.m3u"},
        {"type": "genre", "id": "jazz", "name": "Jazz", "stations": True,
         "url": BASE + "genres/jazz.m3u"},
        {"type": "top", "id": "top-500", "name": "Top 500 by votes", "stations": 500,
         "url": BASE + "top/top-500.m3u"},
        *extra]
    return json.dumps({"generated": "2026-11-30", "playlists": items}).encode()


def test_only_the_country_and_genre_lists_are_offered():
    out = radiocatalog.parse(_index(
        {"type": "genre", "id": "x", "name": "Elsewhere", "url": "https://evil.example/x.m3u"},
        {"type": "genre", "id": "y", "name": "In countries", "url": BASE + "countries/y.m3u"},
        {"type": "country", "id": "u", "name": "Up", "url": BASE + "countries/../top/a.m3u"},
        {"type": "country", "id": "q", "name": "Query", "url": BASE + "countries/q.m3u?x=1"},
        {"type": "country", "id": 5, "name": "Bad id", "url": BASE + "countries/b.m3u"},
        "nonsense"))
    assert sorted(out) == ["country", "genre"]
    assert [p.name for p in out["country"]] == ["Austria", "Germany", "Nowhere Land"]
    assert [p.name for p in out["genre"]] == ["Christmas", "Jazz"]
    de = out["country"][1]
    assert (de.id, de.stations, de.url) == ("de", 300, BASE + "countries/de.m3u")
    assert out["genre"][1].stations == 0                  # not a number of stations


def test_a_country_in_the_language_of_lindvb():
    out = radiocatalog.parse(_index())
    de, zz = out["country"][1], out["country"][2]
    assert de.label == "Germany" and zz.label == "Nowhere Land"   # (English here)
    from lindvb.scanlists import COUNTRIES
    assert "de" in COUNTRIES and "zz" not in COUNTRIES


def test_other_countries_in_the_language_of_the_system(tmp_path, monkeypatch):
    """Countries LinDVB has no name of: the iso-codes package's, where the
    system has its translations; else the index's name."""
    import shutil
    import subprocess
    if not shutil.which("msgfmt"):
        pytest.skip("no msgfmt")
    from lindvb import i18n
    iso = tmp_path / "iso_3166-1.json"
    iso.write_text(json.dumps({"3166-1": [
        {"alpha_2": "ZZ", "name": "Nowhere Land"},
        {"alpha_2": "BO", "name": "Bolivia, Plurinational State of", "common_name": "Bolivia"},
        {"alpha_2": "AF", "name": "Afghanistan"}]}))
    mo = tmp_path / "locale" / "de" / "LC_MESSAGES"
    mo.mkdir(parents=True)
    (tmp_path / "de.po").write_text('msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n'
                                    'msgid "Nowhere Land"\nmsgstr "Nirgendland"\n'
                                    'msgid "Bolivia"\nmsgstr "Bolivien"\n', encoding="utf-8")
    subprocess.run(["msgfmt", "-o", str(mo / "iso_3166-1.mo"), str(tmp_path / "de.po")],
                   check=True)
    monkeypatch.setattr(radiocatalog, "ISO_JSON", str(iso))
    monkeypatch.setattr(radiocatalog, "ISO_LOCALEDIRS", (str(tmp_path / "locale"),))
    monkeypatch.delenv("SNAP", raising=False)
    radiocatalog._iso_names.cache_clear()
    monkeypatch.setattr(i18n, "current", "de")
    P = radiocatalog.Playlist
    try:
        assert P("country", "zz", "Nowhere Land", 1, "").label == "Nirgendland"
        assert P("country", "bo", "Bolivia", 1, "").label == "Bolivien"
        assert P("country", "af", "Afghanistan", 1, "").label == "Afghanistan"  # none
        assert P("genre", "zz", "Nowhere Land", 1, "").label == "Nowhere Land"
        monkeypatch.setattr(i18n, "current", "fr")                  # no translations
        assert P("country", "zz", "Nowhere Land", 1, "").label == "Nowhere Land"
    finally:
        radiocatalog._iso_names.cache_clear()


@pytest.mark.parametrize("data", [b"", b"<!DOCTYPE html>", b"[]", b'{"playlists": 3}'])
def test_an_index_that_cannot_be_read(data):
    with pytest.raises(ValueError):
        radiocatalog.parse(data)


# -- a station in two lists ---------------------------------------------------------

def _station(name, url=None):
    return Channel(name=name, delsys="iptv", url=url or f"http://s/{name}", radio=True)


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelDB, "path", tmp_path / "channels.json")
    d = ChannelDB.__new__(ChannelDB)
    d.channels, d.manual_order = [], False
    return d


def _import(db, sources, root, names, update=False):
    chans = [_station(n) for n in names]
    for c in chans:
        c.root = root
    sources, *_n = iptvsources.apply_list(db, sources, "url", f"https://x/{root}.m3u", chans,
                                          update=update)
    return sources


def _areas(c):
    return listfilter.area_keys(c, listfilter.source_of(c))


def test_a_station_in_two_lists_is_there_once_and_in_both(db):
    src = _import(db, [], "Germany", ["Bayern 3", "Weihnachtsradio"])
    src = _import(db, src, "Christmas", ["Weihnachtsradio", "Xmas FM"])
    assert sorted(c.name for c in db.channels) == ["Bayern 3", "Weihnachtsradio", "Xmas FM"]
    w = next(c for c in db.channels if c.name == "Weihnachtsradio")
    assert (w.root, w.also_in) == ("Germany", ["Christmas"])
    assert _areas(w) == {"iptv/root:Germany", "iptv/root:Christmas"}
    assert len(iptvsources.own_channels(db.channels, "Germany")) == 2
    assert len(iptvsources.own_channels(db.channels, "Christmas")) == 2
    # the filter: ticking either list shows it
    infos = [listfilter.info(c) for c in db.channels]
    for area, shown in (("iptv/root:Christmas", ["Weihnachtsradio", "Xmas FM"]),
                        ("iptv/root:Germany", ["Bayern 3", "Weihnachtsradio"])):
        st = listfilter.State(areas=frozenset({area}))
        assert sorted(c.name for c, i in zip(db.channels, infos)
                      if listfilter.matches(i, st)) == shown
    cat = listfilter.catalogue(db.channels, infos, True)
    assert set(cat.areas["iptv"]) == {"iptv/root:Germany", "iptv/root:Christmas"}
    # imported again, nothing changes
    src = _import(db, src, "Christmas", ["Weihnachtsradio", "Xmas FM"])
    src = _import(db, src, "Germany", ["Bayern 3", "Weihnachtsradio"], update=True)
    assert (w.root, w.also_in, len(db.channels)) == ("Germany", ["Christmas"], 3)


def test_a_list_removed_leaves_the_stations_of_the_other(db):
    src = _import(db, [], "Germany", ["Bayern 3", "Weihnachtsradio"])
    src = _import(db, src, "Christmas", ["Weihnachtsradio", "Xmas FM"])
    assert iptvsources.remove(db, "Germany") == 1                # Bayern 3
    w = next(c for c in db.channels if c.name == "Weihnachtsradio")
    assert (w.root, w.also_in) == ("Christmas", [])
    assert iptvsources.remove(db, "Christmas") == 2
    assert db.channels == []


def test_a_station_no_longer_in_a_list_stays_in_the_other(db):
    src = _import(db, [], "Germany", ["Bayern 3", "Weihnachtsradio"])
    src = _import(db, src, "Christmas", ["Weihnachtsradio", "Xmas FM"])
    src = _import(db, src, "Christmas", ["Xmas FM"], update=True)
    w = next(c for c in db.channels if c.name == "Weihnachtsradio")
    assert (w.root, w.also_in) == ("Germany", [])
    src = _import(db, src, "Germany", ["Bayern 3"], update=True)
    assert sorted(c.name for c in db.channels) == ["Bayern 3", "Xmas FM"]


def test_a_list_renamed_stays_with_its_stations(db):
    src = _import(db, [], "Germany", ["Weihnachtsradio"])
    src = _import(db, src, "Christmas", ["Weihnachtsradio"])
    src, used = iptvsources.rename(db, src, "https://x/Christmas.m3u", "Weihnachten")
    src, _u = iptvsources.rename(db, src, "https://x/Germany.m3u", "Deutschland")
    w = db.channels[0]
    assert (used, w.root, w.also_in) == ("Weihnachten", "Deutschland", ["Weihnachten"])


def test_the_lists_a_station_is_in_are_saved(db):
    src = _import(db, [], "Germany", ["Weihnachtsradio"])
    _import(db, src, "Christmas", ["Weihnachtsradio"])
    db.save()
    again = ChannelDB.__new__(ChannelDB)
    again.load()
    assert again.channels[0].also_in == ["Christmas"]


# -- the window ----------------------------------------------------------------------

@pytest.fixture
def gtk():
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    return Gtk


def _ticks(win):
    out, row = [], win.rows.get_first_child()
    while row is not None:
        check = row.get_child().get_first_child()
        out.append((check.get_label(), check.get_active(), check.get_sensitive()))
        row = row.get_next_sibling()
    return out


def _tick(win, label):
    row = win.rows.get_first_child()
    while row is not None:
        check = row.get_child().get_first_child()
        if check.get_label() == label:
            check.set_active(not check.get_active())
            return
        row = row.get_next_sibling()
    raise AssertionError(label)


def test_the_window_ticks_lists_of_both_kinds(gtk):
    from lindvb.ui.radiocatalog import CatalogWindow
    got = []
    win = CatalogWindow(None, {BASE + "countries/at.m3u"}, got.append,
                        playlists=radiocatalog.parse(_index()))
    ticks = _ticks(win)
    assert ticks == [("Austria", True, False), ("Germany", False, True),
                     ("Nowhere Land", False, True)]           # Austria: imported already
    assert not win.ok.get_sensitive()
    _tick(win, "Germany")
    win.kind.set_selected(1)                                  # by genre
    assert [t[0] for t in _ticks(win)] == ["Christmas", "Jazz"]
    _tick(win, "Christmas")
    win.search.set_text("chr")
    win._fill()
    assert [t[0] for t in _ticks(win)] == ["Christmas"]
    win.kind.set_selected(0)
    win.search.set_text("")
    win._fill()
    assert ("Germany", True, True) in _ticks(win)          # the tick stayed
    assert win.ok.get_sensitive()
    win.ok.emit("clicked")
    assert [sorted(p.name for p in got[0])] == [["Christmas", "Germany"]]


def test_the_window_credits_the_author_with_a_link(gtk):
    from lindvb.ui.radiocatalog import CatalogWindow
    win = CatalogWindow(None, set(), print, playlists=radiocatalog.parse(_index()))
    assert win.credit.get_text() == "Station lists (by Alon Drilich)"
    assert f'<a href="{radiocatalog.HOMEPAGE}">Alon Drilich</a>' in win.credit.get_label()
    from lindvb.credits import CREDITS
    assert any("Alon Drilich" in p and radiocatalog.HOMEPAGE in p
               for _t, people in CREDITS for p in people)


def test_the_lists_chosen_are_imported_under_their_names(gtk, tmp_path, monkeypatch):
    from lindvb.ui import iptv

    class _Settings(dict):
        def save(self):
            pass

    monkeypatch.setattr(ChannelDB, "path", tmp_path / "channels.json")
    monkeypatch.setattr(iptv, "fetch_logos", lambda app: None)
    shown = []
    monkeypatch.setattr(iptv, "message", lambda parent, text, detail="": shown.append(detail))
    app = types.SimpleNamespace(settings=_Settings(iptv_sources=[]), db=ChannelDB(),
                                window=None)
    radio = iptv.IPTVPanel(app, lambda box, title, w, hint="", stacked=False: box.append(w),
                           radio=True)
    assert radio.cat_btn is not None
    de, christmas = [p for k in ("country", "genre") for p in radiocatalog.parse(_index())[k]
                     if p.id in ("de", "christmas")]
    radio._playlists_loaded([
        (de, [Channel(name="Bayern 3", delsys="iptv", url="http://s/b3", root="de"),
              Channel(name="Weihnachtsradio", delsys="iptv", url="http://s/w", root="de")], ""),
        (christmas, [Channel(name="Weihnachtsradio", delsys="iptv", url="http://s/w",
                             root="christmas")], ""),
        (radiocatalog.Playlist("country", "at", "Austria", 1, BASE + "countries/at.m3u"),
         None, "timed out")])
    assert sorted(s["root"] for s in app.settings["iptv_sources"]) == ["Christmas", "Germany"]
    assert all(s["radio"] for s in app.settings["iptv_sources"])
    assert len(app.db.channels) == 2 and all(c.radio for c in app.db.channels)
    assert shown == ["Austria: timed out"]
    assert "2" in radio.status.get_text()
