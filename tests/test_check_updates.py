"""tools/check_updates.py: stable versions only, and every pinned version is found."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_updates", Path(__file__).resolve().parent.parent / "tools" / "check_updates.py")
cu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cu)


def test_only_stable_versions_count():
    tags = ["1.0.0", "1.2.0-rc1", "1.3.0.beta", "2.0alpha", "1.1.5"]
    assert cu.newest(tags) == "1.1.5"
    assert cu.newest(["v1"]) is None


def test_odd_minor_series_are_development():
    assert cu.newest(["1.28.10", "1.29.2", "1.27.90"], even_minor=True) == "1.28.10"
    assert cu.newest(["2.54.6", "2.55.2"], even_minor=True) == "2.54.6"


def test_versions_compare_numerically():
    assert cu.newest(["0.2.9", "0.2.10"]) == "0.2.10"


def test_ubuntu_version_strings():
    assert cu.upstream_part("2.50.4-0ubuntu0.24.04.1") == "2.50.4"
    assert cu.upstream_part("1:1.24.2-1ubuntu4") == "1.24.2"
    assert cu.upstream_part(None) is None


def test_tag_patterns_must_match_whole_tags(monkeypatch):
    monkeypatch.setattr(cu, "git_tags", lambda url: [
        "v4l-utils-1.32.0", "v4l-utils-1.33.0-rc1", "stable-1.40.0", "v4l-utils-1.30.1"])
    assert cu.newest(cu.tag_versions("x", r"v4l-utils-(\d+\.\d+\.\d+)")) == "1.32.0"


@pytest.mark.parametrize("component", cu.PINNED, ids=lambda c: c["name"])
def test_every_pinned_version_is_found(component):
    # breaks when a file the check reads changes its layout
    assert cu.parse_version(component["current"]()) is not None


def test_report_and_exit_status(monkeypatch, capsys):
    pinned = [{"name": "a", "where": "x.yml", "link": "https://a", "current": lambda: "1.0.0",
               "latest": lambda: "1.1.0", "note": "check the runtime"},
              {"name": "b", "link": "https://b", "current": lambda: "2.0.0",
               "latest": lambda: (_ for _ in ()).throw(OSError("offline"))}]
    ubuntu = [{"name": "c", "link": "https://c", "current": lambda: None,
               "latest": lambda: "3.0.0"}]
    monkeypatch.setattr(cu, "PINNED", pinned)
    monkeypatch.setattr(cu, "UBUNTU", ubuntu)
    rows = cu.check(pinned)
    assert rows[0]["outdated"] and not rows[1]["outdated"]
    assert "offline" in rows[1]["error"]
    text = cu.report(rows, cu.check(ubuntu))
    assert "1 of 2 pinned components" in text
    assert "update available; in `x.yml`; check the runtime" in text
    assert "| [c](https://c) | unknown | 3.0.0 |" in text
    assert cu.main([]) == 3
    assert "update available" in capsys.readouterr().out
