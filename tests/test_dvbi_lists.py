"""dvbi-lists.json: DVB-I lists and registries kept outside the code."""

import json
import os

import pytest

from lindvb import dvbi, dvbi_lists
from lindvb import dvbi_countries as countries


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = tmp_path / "dvbi-lists.json"
    monkeypatch.setattr(dvbi_lists, "CACHE_FILE", path)
    monkeypatch.setattr(dvbi_lists, "_memo", {"key": None, "cat": None})
    monkeypatch.setattr(countries, "_general_memo", {})
    return path


def test_the_shipped_file_is_valid():
    cat = dvbi_lists.parse(dvbi_lists.BUNDLED_FILE.read_bytes())
    assert {"DEU", "ITA", "GRC", "CYP", "ZZZ"} <= set(cat.lists)
    for code, lists in cat.lists.items():
        assert code == "ZZZ" or code in countries._NAMES, code
        assert all(k.url.startswith("https://") and k.name for k in lists)
        assert len({k.url for k in lists}) == len(lists)
    raw = json.loads(dvbi_lists.BUNDLED_FILE.read_text(encoding="utf-8"))
    for lists in raw["lists"].values():          # every note key is known
        for e in lists:
            assert not e.get("note") or e["note"] in dvbi_lists.NOTES, e
    assert cat.access_notes[0][1] == dvbi_lists.NOTES["bmt_restricted"]


def test_parse_leaves_out_bad_entries():
    cat = dvbi_lists.parse(json.dumps({
        "lists": {"esp": [{"name": "A", "url": "https://a.example/sl"},
                          {"name": "B", "url": "http://b.example/sl"}, "x"]},
        "registries": {"ESP": ["https://csr.example/query", "ftp://x"]},
        "access_notes": [{"prefix": "https://a.example/", "note": "Only for members."}]}))
    assert [k.name for k in cat.lists["ESP"]] == ["A"]
    assert cat.registries["ESP"] == ("https://csr.example/query",)
    assert cat.access_notes == (("https://a.example/", "Only for members."),)
    with pytest.raises(ValueError):
        dvbi_lists.parse("[]")


def test_download_once_a_day_and_fallback(cache):
    assert dvbi_lists.known_lists("GRC")              # no download yet: the shipped copy
    new = json.dumps({"lists": {"ESP": [{"name": "RTVE", "url": "https://rtve.example/sl"}]},
                      "registries": {}}).encode()
    calls = []

    def get(url):
        calls.append(url)
        return new
    assert dvbi_lists.refresh(get=get) and calls == [dvbi_lists.URL]
    assert [k.name for k in dvbi_lists.known_lists("esp")] == ["RTVE"]
    assert not dvbi_lists.known_lists("GRC")
    assert not dvbi_lists.refresh(get=get) and len(calls) == 1      # fresh: no download
    os.utime(cache, (0, 0))
    assert not dvbi_lists.refresh(get=lambda u: b"<html>broken</html>")
    assert [k.name for k in dvbi_lists.known_lists("ESP")] == ["RTVE"]   # the last good copy

    def offline(url):
        raise OSError("offline")
    assert not dvbi_lists.refresh(get=offline)


def test_a_country_with_lists_can_be_chosen(cache):
    assert not countries.available("ESP") and countries.get("ESP") is countries.GERMANY
    cache.write_text(json.dumps({"lists": {"ESP": [{"name": "RTVE",
                                                    "url": "https://rtve.example/sl"}]}}))
    assert countries.available("ESP")
    esp = countries.get("esp")
    assert esp.code == "ESP" and esp.name == "Spain" and countries.needs_ack(esp)
    assert ("ESP", "Spain", True) in countries.country_choices()
    assert [o.url for o in dvbi.known_offerings("ESP")] == ["https://rtve.example/sl"]
    assert not countries.available("XYZ")


def test_registries_from_the_file_come_after_the_country(cache):
    de = countries.GERMANY
    assert countries.registries_for(de) == list(de.registries) + [countries.DVB_TEST_CSR]
    # the defaults saved in the settings are no choice of the viewer
    assert countries.registries_for(de, {"dvbi_registries": list(de.registries)}) == \
        countries.registries_for(de)
    own = {"dvbi_registries": ["https://my.example/query"]}
    assert countries.registries_for(de, own) == ["https://my.example/query"]
