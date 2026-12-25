"""Additions for single countries: the CRIDs of programme and series (UK,
Australia, Freeview Play), the UK guidance warning, series recordings by
CRID, and the newer sound formats AC-4 and MPEG-H (France, Italy, Spain)."""

from types import SimpleNamespace as NS

from lindvb import recorder
from lindvb import trackcatalog as tc
from lindvb.descriptors import dvb
from lindvb.epg import Event
from lindvb.epgsources import parse_eit_raw
from lindvb.recorder import SeriesRule, Timer, TimerManager
from test_recformat import _lang, _pmt
from tests.test_epgsources import START, _eit, _short


def _crid(*entries):
    body = b""
    for kind, crid in entries:
        body += bytes([kind << 2, len(crid)]) + crid.encode()
    return bytes([0x76, len(body)]) + body


def _pds(value):
    return bytes([0x5F, 4]) + value.to_bytes(4, "big")


def _guidance(text):
    body = bytes([0xFC]) + b"eng" + text.encode()
    return bytes([0x89, len(body)]) + body


def test_content_identifiers():
    body = _crid((0x31, "/ABC123"), (0x32, "/SER9"))[2:]
    assert dvb.content_identifiers(body) == {"programme": "/ABC123", "series": "/SER9"}
    # the TS 102 323 values, a recommendation (0x33) and a reference are left out
    body = _crid((0x01, "bbc.co.uk/p1"), (0x03, "/rec"))[2:] + bytes([0x02 << 2 | 1, 0, 7])
    assert dvb.content_identifiers(body) == {"programme": "bbc.co.uk/p1"}
    assert dvb.content_identifiers(b"") == {}


def test_eit_gives_crids_and_guidance():
    sec = _eit(1, 2, [(1, START, 3600, [_short("eng", "Film", ""), _crid((0x31, "/E1"), (0x32, "/S1")),
                                        _pds(dvb.PDS_DTG), _guidance("Contains strong language")]),
                      # without the DTG specifier the 0x89 is someone else's
                      (2, START + 3600, 600, [_short("eng", "News", ""), _guidance("x")])])
    film, news = parse_eit_raw(sec, "")[1]
    assert (film.episode_id, film.series_id, film.advisory) == ("/E1", "/S1", "Contains strong language")
    assert (news.episode_id, news.series_id, news.advisory) == ("", "", "")


def _manager(tmp_path, monkeypatch, events):
    monkeypatch.setattr(TimerManager, "path", tmp_path / "timers.json")
    monkeypatch.setattr(recorder.GLib, "timeout_add_seconds", lambda *a: 0)
    ch = NS(key="k", name="Ch", epg_key="e")
    app = NS(settings={"lead_minutes": 0, "follow_minutes": 0},
             db=NS(channels=[ch]), epg=NS(for_key=lambda key: events))
    return TimerManager(app)


def test_series_rule_follows_the_series_crid(tmp_path, monkeypatch):
    events = [Event(START, 3600, "Doctor Who", episode_id="/E1", series_id="/DW"),
              Event(START + 7200, 3600, "Doctor Who: Christmas Special", episode_id="/E2",
                    series_id="/DW"),
              # a repeat of episode 1: recorded once
              Event(START + 86400, 3600, "Doctor Who", episode_id="/E1", series_id="/DW"),
              # same title, other series
              Event(START + 90000, 3600, "Doctor Who", episode_id="/X", series_id="/OTHER")]
    tm = _manager(tmp_path, monkeypatch, events)
    tm.add_series("Doctor Who", "k", "/DW")
    tm.apply_series()
    assert [(t.start, t.title) for t in tm.timers] == [
        (START, "Doctor Who"), (START + 7200, "Doctor Who: Christmas Special")]
    assert all(t.series_id == "/DW" for t in tm.timers)
    assert tm.rules[0].matches(tm.timers[1])


def test_series_rule_without_crid_goes_by_title(tmp_path, monkeypatch):
    events = [Event(START, 3600, "Tatort"), Event(START + 7200, 3600, "tatort")]
    tm = _manager(tmp_path, monkeypatch, events)
    tm.add_series("Tatort", "k")
    tm.apply_series()
    assert len(tm.timers) == 2
    # old saved rules and timers without the new fields still load
    assert SeriesRule("Tatort").matches(Timer("k", "Ch", "Tatort", 0, 60, series=True))


def test_ac4_and_mpegh_are_not_playable_without_a_decoder(monkeypatch):
    pmt = _pmt([(0x24, 0x100, b""),
                (0x06, 0x101, bytes([0x7F, 1, 0x15]) + _lang("fra")),     # AC-4
                (0x2D, 0x102, _lang("ita")),                              # MPEG-H
                (0x0F, 0x103, _lang("fra"))])                             # AAC
    monkeypatch.setattr(tc, "has_decoder", lambda caps: caps != "audio/x-ac4")
    audio = [t for t in tc.from_pmt(pmt) if t.kind == tc.AUDIO]
    assert [(t.format, t.playable) for t in audio] == [
        ("AC-4", False), ("MPEG-H", True), ("AAC", True)]
    assert tc.label(audio[0]) == "FRA · AC-4 · not playable"
    assert tc.label(audio[2]) == "FRA · AAC"
