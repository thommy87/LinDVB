# SPDX-License-Identifier: GPL-2.0-or-later
"""Settings of older versions: the subtitles in the buffer (a test switch,
off, before 0.23) are on, and timeshift remembers where its buffer lived."""

import json

from lindvb import config, timeshift


def _load(tmp_path, monkeypatch, saved):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(saved))
    monkeypatch.setattr(config.Settings, "path", path)
    return config.Settings()


def test_the_buffer_subtitles_are_on_once_then_as_chosen(tmp_path, monkeypatch):
    s = _load(tmp_path, monkeypatch, {"subtitles_in_buffer": False, "theme": "dark"})
    assert s["subtitles_in_buffer"] is True and s["subtitles_in_buffer_set"]
    s["subtitles_in_buffer"] = False
    s.save()
    s = config.Settings()
    assert s["subtitles_in_buffer"] is False             # chosen since: kept
    assert config.DEFAULTS["subtitles_in_buffer"] is True


def test_timeshift_keeps_its_buffer_while_off(tmp_path, monkeypatch):
    s = _load(tmp_path, monkeypatch, {"timeshift_mode": "ram"})
    assert s["timeshift_store"] == "ram" and timeshift.store(s) == "ram"
    s = _load(tmp_path, monkeypatch, {"timeshift_mode": "off", "timeshift_store": "ram"})
    assert not timeshift.enabled(s) and timeshift.store(s) == "ram"
    s = _load(tmp_path, monkeypatch, {"timeshift_mode": "off"})
    assert timeshift.store(s) == "disk"


def test_only_changes_are_saved(tmp_path, monkeypatch):
    """Stage G1: settings.json keeps what differs from the defaults, so a
    default improved later reaches everybody who never changed it."""
    s = _load(tmp_path, monkeypatch, {})
    s["volume"] = 0.3
    s["timeshift_max_mb"] = config.DEFAULTS["timeshift_max_mb"]
    s["my_plugin_key"] = 1
    s.save()
    saved = json.loads(config.Settings.path.read_text())
    assert saved["volume"] == 0.3 and saved["my_plugin_key"] == 1
    assert "timeshift_max_mb" not in saved and "osd_seconds" not in saved
    # the folders and the theme stay in the file with their default value
    assert {"recording_dir", "screenshot_dir", "theme"} <= set(saved)


def test_an_old_file_with_every_key_reads_the_same_and_shrinks(tmp_path, monkeypatch):
    old = dict(config.DEFAULTS, volume=0.5, theme="system")
    s = _load(tmp_path, monkeypatch, old)
    assert s["volume"] == 0.5 and s["theme"] == "system"
    s.save()
    saved = json.loads(config.Settings.path.read_text())
    assert "osd_seconds" not in saved and saved["volume"] == 0.5
    assert config.Settings()["theme"] == "system"        # not taken for a pre-theme file


def test_the_defaults_do_not_change_with_the_settings(tmp_path, monkeypatch):
    s = _load(tmp_path, monkeypatch, {})
    s["tuners"].append({"adapter": 1})
    s["list_filters"]["tv"] = ["hd"]
    assert config.DEFAULTS["tuners"] == [] and config.DEFAULTS["list_filters"] == {}
    s.save()
    saved = json.loads(config.Settings.path.read_text())
    assert saved["tuners"] == [{"adapter": 1}] and saved["list_filters"] == {"tv": ["hd"]}
