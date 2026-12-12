# SPDX-License-Identifier: GPL-2.0-or-later
"""Loading the guides without stopping the window: the background schedule
of the internet guides, adding many programmes at once, writing the guide
file and reading big XMLTV guides piece by piece."""

import gzip
import json
import threading
import time

from lindvb import guidejobs, xmltvmatch
from lindvb.epg import EPGStore, Event, merge_events, read_xmltv

NOW = 2_000_000_000


def settings(**kw):
    base = {"dvbi_guide": True, "dvbi_privacy_ack": True, "radiodns": True,
            "xmltv_auto": True, "dvbi_guide_last": 0, "radiodns_last": 0,
            "xmltv_sources": []}
    base.update(kw)
    return base


def test_nothing_loaded_yet_everything_is_due_one_after_the_other():
    s = settings(xmltv_sources=[{"kind": "url", "location": "a", "date": 50},
                                {"kind": "url", "location": "b", "date": 0}])
    jobs = guidejobs.due_jobs(s, NOW, dvbi=True, radio=True)
    assert jobs == [("dvbi", None), ("radiodns", None), ("xmltv", "b"), ("xmltv", "a")]


def test_loaded_recently_is_not_due():
    s = settings(dvbi_guide_last=NOW - 60, radiodns_last=NOW - 60,
                 xmltv_sources=[{"kind": "url", "location": "a", "date": NOW - 3600}])
    assert guidejobs.due_jobs(s, NOW, dvbi=True, radio=True) == []
    later = NOW + guidejobs.XMLTV_INTERVAL
    assert guidejobs.due_jobs(s, later, dvbi=True, radio=True) == [
        ("dvbi", None), ("radiodns", None), ("xmltv", "a")]


def test_without_channels_or_switched_off_nothing_runs():
    s = settings(radiodns=False, xmltv_auto=False,
                 xmltv_sources=[{"kind": "url", "location": "a", "date": 0}])
    assert guidejobs.due_jobs(s, NOW, dvbi=False, radio=True) == []
    assert guidejobs.due_jobs(settings(dvbi_privacy_ack=False), NOW, dvbi=True) == []


def test_a_failed_source_waits_before_it_is_tried_again():
    """free-epg.de answered 503 for a while (log of 12.12.): only that source
    is tried again, and not at once."""
    s = settings(xmltv_sources=[{"kind": "url", "location": "us", "date": 0}])
    tried = {("xmltv", "us"): NOW - 60}
    assert guidejobs.due_jobs(s, NOW, tried) == []
    assert guidejobs.due_jobs(s, NOW + guidejobs.RETRY, tried) == [("xmltv", "us")]


def test_a_cut_off_load_goes_on_at_the_next_start():
    """The "last loaded" time only changes when a source is done: ended in
    the middle, a new run (no tries yet) loads it again."""
    s = settings(xmltv_sources=[{"kind": "url", "location": "a", "date": NOW - 60},
                                {"kind": "url", "location": "b", "date": 0}])
    assert guidejobs.due_jobs(s, NOW, {}) == [("xmltv", "b")]


def test_a_file_source_is_read_again_when_it_changed(tmp_path):
    f = tmp_path / "guide.xml"
    f.write_text("<tv/>")
    src = {"kind": "file", "location": str(f), "date": f.stat().st_mtime + 10}
    assert not guidejobs.xmltv_due(src, NOW)
    src["date"] = f.stat().st_mtime - 10
    assert guidejobs.xmltv_due(src, NOW)
    assert not guidejobs.xmltv_due({"kind": "file", "location": str(tmp_path / "gone")}, NOW)


def test_run_slices_stops_when_the_time_is_used():
    clock = iter(range(100)).__next__
    done = []

    def steps():
        for i in range(10):
            done.append(i)
            yield
    it = steps()
    assert guidejobs.run_slices(it, 3, clock)
    assert len(done) < 10
    while guidejobs.run_slices(it, 3, clock):
        pass
    assert done == list(range(10))


# -- many programmes at once ---------------------------------------------------

def ev(start, dur, title):
    return Event(start, dur, title)


def one_by_one(old, new):
    store = EPGStore(persist=False)
    for e in old + new:
        store.add("k", e, "xmltv")
    return store.events["k"]["xmltv"]


def test_add_many_does_what_add_does():
    old = [ev(0, 60, "a"), ev(60, 60, "b"), ev(120, 60, "c"), ev(300, 60, "late")]
    new = [ev(60, 30, "b2"), ev(90, 60, "x"), ev(180, 60, "d")]
    store = EPGStore(persist=False)
    for e in old:
        store.add("k", e, "xmltv")
    store.add_many("k", new, "xmltv")
    got = {s: e.title for s, e in store.events["k"]["xmltv"].items()}
    want = {s: e.title for s, e in one_by_one(old, new).items()}
    assert got == want == {0: "a", 60: "b2", 90: "x", 180: "d", 300: "late"}


def test_merge_events_later_new_one_wins_and_same_start_replaces():
    out = merge_events([ev(0, 100, "old")], [ev(0, 50, "new"), ev(40, 20, "later")])
    assert [(s, e.title) for s, e in out.items()] == [(40, "later")]


def test_add_many_is_quick_for_a_big_guide():
    """250,000 programmes (log of 12.12.) went in one by one, each compared
    with all others of its channel."""
    store = EPGStore(persist=False)
    t = time.monotonic()
    for ch in range(200):
        store.add_many(f"xmltv:{ch}", [ev(NOW + i * 1800, 1800, "x") for i in range(500)], "xmltv")
        store.add_many(f"xmltv:{ch}", [ev(NOW + i * 1800, 1800, "y") for i in range(500)], "xmltv")
    assert time.monotonic() - t < 10
    assert len(store.events["xmltv:7"]["xmltv"]) == 500


# -- the guide file --------------------------------------------------------------

def test_save_writes_a_whole_file_and_reads_back(tmp_path, monkeypatch):
    monkeypatch.setattr(EPGStore, "path", tmp_path / "epg.json")
    store = EPGStore()
    future = int(time.time()) + 3600
    store.add_many("1:2", [Event(future, 600, "News", features=["hd"])], "eit")
    store.save()
    data = json.loads((tmp_path / "epg.json").read_text())
    assert data["version"] == 2 and data["events"]["1:2"]["eit"][0]["title"] == "News"
    again = EPGStore()
    assert again.for_key("1:2")[0].features == ["hd"]
    assert not list(tmp_path.glob("*.tmp"))


def test_a_cut_off_write_keeps_the_last_guide(tmp_path, monkeypatch):
    monkeypatch.setattr(EPGStore, "path", tmp_path / "epg.json")
    store = EPGStore()
    future = int(time.time()) + 3600
    store.add_many("1:2", [Event(future, 600, "Kept")], "eit")
    store.save()
    # LinDVB ended in the middle of the next write: a half temporary file
    (tmp_path / "epg.json.4242.tmp").write_text('{"version": 2, "events": {"1:2')
    again = EPGStore()
    assert again.for_key("1:2")[0].title == "Kept"
    assert not list(tmp_path.glob("*.tmp"))


def test_save_async_writes_in_the_background(tmp_path, monkeypatch):
    monkeypatch.setattr(EPGStore, "path", tmp_path / "epg.json")
    store = EPGStore()
    calls = []
    store.main_call = lambda fn: calls.append(fn)
    future = int(time.time()) + 3600
    store.add_many("a", [Event(future, 60, "one")], "xmltv")
    store.save_async()
    store.save_async()                  # while it writes: once more afterwards
    for t in threading.enumerate():
        if t.name == "epg-save":
            t.join(10)
    assert calls, "the second save is asked for on the main loop"
    calls[0]()
    for t in threading.enumerate():
        if t.name == "epg-save":
            t.join(10)
    assert "one" in (tmp_path / "epg.json").read_text()


# -- big XMLTV guides --------------------------------------------------------------

def big_guide(channels=20, per=200):
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n<tv>']
    for c in range(channels):
        parts.append(f'<channel id="c{c}.de"><display-name>Channel {c}</display-name></channel>')
    for c in range(channels):
        for i in range(per):
            parts.append(f'<programme start="2030010{1 + i // 48}{(i % 48) // 2:02d}{(i % 2) * 30:02d}00 +0000" '
                         f'stop="2030010{1 + (i + 1) // 48}{((i + 1) % 48) // 2:02d}{((i + 1) % 2) * 30:02d}00 +0000" '
                         f'channel="c{c}.de"><title lang="de">T {c} {i} &amp; more</title>'
                         f'<desc>{"x" * 200}</desc></programme>')
    parts.append("</tv>")
    return "".join(parts).encode()


def test_read_xmltv_in_pieces_and_gzip():
    data = big_guide()
    channels, items = read_xmltv(data)
    assert len(channels) == 20 and channels["c3.de"] == ["Channel 3"]
    assert len(items) == 20 * 200
    assert items[0][1].title == "T 0 0 & more"
    assert read_xmltv(gzip.compress(data), gentle=True)[1][-1][1].title == items[-1][1].title


def test_read_xmltv_still_rejects_broken_data():
    import xml.etree.ElementTree as ET
    import pytest
    with pytest.raises(ET.ParseError):
        read_xmltv(b"<tv><programme")
    with pytest.raises(ET.ParseError):
        read_xmltv(b"")


# -- channel matching off the main loop ----------------------------------------------

def test_match_all_skips_channels_that_found_nothing_before(tmp_path, monkeypatch):
    cache = tmp_path / "nomatch.json"
    guide = {"DasErste.de": ["Das Erste"], "ZDF.de": ["ZDF"]}
    infos = [("k1", "DE: Das Erste HD", "", "", ""), ("k2", "Unknown TV", "", "", ""),
             ("k3", "ZDF", "", "", "ZDF.de")]
    new, matched, unmatched = xmltvmatch.match_all(infos, guide, cache_path=cache)
    assert new == {"k1": "DasErste.de"} and (matched, unmatched) == (2, 1)
    calls = []
    real = xmltvmatch.Matcher.match
    monkeypatch.setattr(xmltvmatch.Matcher, "match",
                        lambda self, *a: calls.append(a) or real(self, *a))
    xmltvmatch.match_all(infos, guide, cache_path=cache)
    assert ("Unknown TV", "", "", "") not in calls
    # another guide: compared again
    xmltvmatch.match_all(infos, dict(guide, **{"Unknown.de": ["Unknown TV"]}), cache_path=cache)
    assert ("Unknown TV", "", "", "") in calls


def test_match_all_compares_missed_channels_only_with_new_guide_channels(tmp_path, monkeypatch):
    cache = tmp_path / "nomatch.json"
    guide = {"DasErste.de": ["Das Erste"], "ZDF.de": ["ZDF"]}
    infos = [("k1", "Unknown TV", "", "", ""), ("k2", "Arte", "", "", "")]
    xmltvmatch.match_all(infos, guide, cache_path=cache)
    sizes = []
    real_init = xmltvmatch.Matcher.__init__

    def init(self, channels, own=None):
        sizes.append(sorted(channels))
        real_init(self, channels, own)
    monkeypatch.setattr(xmltvmatch.Matcher, "__init__", init)
    more = dict(guide, **{"arte.fr": ["Arte"]})
    new, matched, unmatched = xmltvmatch.match_all(infos, more, cache_path=cache)
    assert new == {"k2": "arte.fr"} and (matched, unmatched) == (1, 1)
    # the full guide for the index, only the new channel for the missed ones
    assert sizes == [sorted(more), ["arte.fr"]]
    # a guide that shrank: nothing new to compare, still found nothing
    sizes.clear()
    new, _m, unmatched = xmltvmatch.match_all(infos[:1], guide, cache_path=cache)
    assert new == {} and unmatched == 1 and sizes == [sorted(guide), []]
    # renamed guide channel: compared again
    new, _m, _u = xmltvmatch.match_all(infos[:1], dict(guide, **{"ZDF.de": ["Unknown TV"]}),
                                       cache_path=cache)
    assert new == {"k1": "ZDF.de"}


def test_match_all_reads_an_old_cache(tmp_path):
    cache = tmp_path / "nomatch.json"
    cache.write_text('{"sig": "abc", "none": ["Unknown TV\\u0001\\u0001"]}')
    new, matched, _u = xmltvmatch.match_all([("k1", "ZDF", "", "", "")], {"ZDF.de": ["ZDF"]},
                                            cache_path=cache)
    assert new == {"k1": "ZDF.de"} and matched == 1
