# SPDX-License-Identifier: GPL-2.0-or-later
"""The stored guide is read in the background and only written when it
changed (hang.log of 13.12.: 9 s at every start in EPGStore.load and 8 s at
the end in EPGStore.save with 500,000 programmes)."""

import json
import time

from lindvb import epg
from lindvb.epg import EPGStore, Event, FILE_VERSION

LATER = int(time.time()) + 3600


def _store(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(EPGStore, "path", tmp_path / "epg.json")
    return EPGStore(**kw)


def _guide(store, n=50):
    for i in range(n):
        store.add_many(f"xmltv:ch{i}", [Event(LATER + j * 600, 600, f"Show {i}.{j}")
                                        for j in range(5)], "xmltv")
        store.add(f"1:{i}", Event(LATER, 300, f"EIT {i}"), "eit")


def test_the_guide_file_is_read_one_channel_at_a_time(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, persist=True)
    _guide(store)
    store.save()
    text = (tmp_path / "epg.json").read_text()
    assert json.loads(text)["version"] == FILE_VERSION
    version, entries = epg._stored_entries(text)
    entries = list(entries)
    assert version == FILE_VERSION and len(entries) == 100
    again = EPGStore(persist=True)
    assert again.events == store.events
    assert not again.dirty


def test_texts_of_a_new_file_are_not_cleaned_again(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, persist=True)
    _guide(store, 3)
    store.save()
    calls = []
    monkeypatch.setattr(epg, "clean_event", lambda ev: calls.append(ev) or ev)
    EPGStore(persist=True)
    assert calls == []


def test_an_old_file_is_still_read_and_cleaned(tmp_path, monkeypatch):
    path = tmp_path / "epg.json"
    path.write_text(json.dumps({"version": 2, "events": {"xmltv:a": {"xmltv": [
        {"start": LATER, "duration": 600, "title": "<b>News</b>"}]}}}))
    store = _store(tmp_path, monkeypatch, persist=True)
    assert store.events["xmltv:a"]["xmltv"][LATER].title == "News"
    # LinDVB 0.6 and older: no sources
    path.write_text(json.dumps({"xmltv:b": [{"start": LATER, "duration": 60, "title": "X"}]}))
    assert "xmltv:b" in EPGStore(persist=True).events


def test_load_async_keeps_what_came_meanwhile_and_saves_nothing_before(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, persist=True)
    _guide(store, 5)
    store.save()
    size = (tmp_path / "epg.json").stat().st_size
    later = []
    fresh = EPGStore(persist=True, defer_load=True)
    assert fresh.events == {}
    done = []
    fresh.load_async(later.append, lambda: done.append(1))
    for _ in range(200):                 # the reader thread hands over its result
        if later:
            break
        time.sleep(0.01)
    assert fresh.loading
    # the broadcast guide of the tuned channel came while reading
    fresh.add("1:0", Event(LATER + 7200, 300, "New EIT"), "eit")
    fresh.save()                         # LinDVB ended before the guide was read
    fresh.save_async()
    assert (tmp_path / "epg.json").stat().st_size == size
    later[0]()
    assert done == [1] and not fresh.loading
    eit = fresh.events["1:0"]["eit"]
    assert {e.title for e in eit.values()} == {"EIT 0", "New EIT"}
    assert len(fresh.events) == 10
    assert fresh.dirty                   # the new programme still has to be written


def test_nothing_changed_nothing_written(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch, persist=True)
    _guide(store, 2)
    store.save()
    writes = []
    monkeypatch.setattr(EPGStore, "_write", lambda self, snap, gentle=False: writes.append(1))
    again = EPGStore(persist=True)
    again.relink()
    again.set_priority("custom", None)
    again.save()
    assert writes == []
    again.add("1:9", Event(LATER, 60, "x"), "eit")
    again.save()
    assert writes == [1]
