# SPDX-License-Identifier: GPL-2.0-or-later
"""Problem reports (lindvb.problemreport): what the mail and the issue form get,
and that nothing private or unshown goes along."""

import urllib.parse
from pathlib import Path

import pytest

from lindvb import FEEDBACK_MAIL, ISSUES, debuglog
from lindvb import problemreport as pr
from lindvb.channels import Channel

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def log(tmp_path):
    debuglog.configure(None, log_path=tmp_path / "debug.log")
    debuglog._recent.clear()
    yield tmp_path / "debug.log"
    debuglog.configure(None)
    debuglog._recent.clear()


def report(**kw):
    base = dict(title="  No picture\non ZDF ", what="Black screen after zapping.",
                expected="The picture.", github_user="@octo-cat", diagnostics="System: x\n")
    base.update(kw)
    return pr.Report(**base)


def test_ready_needs_title_and_description():
    assert report().ready()
    assert not report(title=" ").ready()
    assert not report(what="\n").ready()


@pytest.mark.parametrize("typed, name", [
    ("@octo-cat", "octo-cat"), (" thommy87 ", "thommy87"), ("", ""), ("-x", ""),
    ("a--b", ""), ("x" * 40, ""), ("mit space", ""), ("ümlaut", ""), ("x-", ""),
])
def test_github_user(typed, name):
    assert pr.github_user(typed) == name


def test_text_holds_everything_shown():
    t = pr.text(report())
    assert t.startswith("# No picture on ZDF\n")
    assert "## What happened\n\nBlack screen after zapping." in t
    assert "## What I expected\n\nThe picture." in t
    assert "GitHub: @octo-cat" in t
    assert t.rstrip().endswith("## Diagnostics\n\nSystem: x")


def test_text_leaves_out_what_is_empty():
    t = pr.text(report(expected="", github_user="not valid!", diagnostics=""))
    assert "expected" not in t and "GitHub:" not in t and "Diagnostics" not in t


def test_mail_goes_to_the_feedback_address():
    address, subject, body = pr.mail(report())
    assert address == FEEDBACK_MAIL
    assert subject == f"{pr.SUBJECT}: No picture on ZDF"
    uri = pr.mailto(report())
    assert uri.startswith(f"mailto:{FEEDBACK_MAIL}?")
    q = urllib.parse.parse_qs(uri.split("?", 1)[1])
    assert q["subject"] == [subject] and q["body"] == [body]


def test_github_link_never_holds_the_diagnostics():
    url = pr.github_url(report(diagnostics="SECRET-LOG-LINE"), "lindvb-report.md")
    assert url.startswith(ISSUES + "/new?")
    q = urllib.parse.parse_qs(url.split("?", 1)[1])
    assert q["template"] == [pr.TEMPLATE]
    assert q["title"] == ["No picture on ZDF"]
    assert q["what"] == ["Black screen after zapping."]
    assert q["diagnostics"] == ["Attached: lindvb-report.md"]
    assert "SECRET" not in url


def test_github_link_stays_short():
    url = pr.github_url(report(what="x" * 50_000, expected="y" * 50_000))
    assert len(url) < 8_000


def test_issue_form_has_the_fields_the_link_fills():
    form = (ROOT / ".github" / "ISSUE_TEMPLATE" / pr.TEMPLATE).read_text(encoding="utf-8")
    for field in ("what", "expected", "version", "diagnostics"):
        assert f"id: {field}\n" in form, field


def test_diagnostics_without_debug_mode_has_this_run(log):
    debuglog.log("tuned", str(Path.home() / "x.ts"))
    d = pr.diagnostics(debug_on=False)
    assert "System:" in d and "LinDVB " in d and "Debug mode: off" in d
    assert "This run:" in d and "LinDVB: tuned ~/x.ts" in d
    assert str(Path.home()) not in d
    assert not log.exists()                     # nothing written with debug mode off


def test_diagnostics_names_the_channel():
    c = Channel(name="Das Erste HD", delsys="DVB-S2", frequency=11494000, polarity="H",
                symbol_rate=22000000, sid=10301)
    d = pr.diagnostics(channel=c, debug_on=False)
    assert "Channel: 'Das Erste HD' (DVB-S2 11494000 kHz H" in d
    d = pr.diagnostics(playing="https://user:pw@example.com/live.m3u8", debug_on=False)
    assert "Playing: https://***@example.com/live.m3u8" in d


def test_diagnostics_with_debug_mode_has_the_end_of_the_log(log, monkeypatch):
    monkeypatch.setattr(pr, "LOG_CHARS", 300)
    log.write_text("".join(f"line {i:04d}\n" for i in range(1000)), encoding="utf-8")
    d = pr.diagnostics(debug_on=True)
    assert "Debug log (the end):" in d and "line 0999" in d and "line 0900" not in d
    # whole lines only
    body = d.split("```text\n")[-1]
    assert body.startswith("line ")


def test_save_writes_the_report(tmp_path):
    target = tmp_path / pr.file_name(0)
    pr.save(report(), target)
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# No picture on ZDF\n") and "## Diagnostics\n\nSystem: x" in text
    assert target.name.startswith("lindvb-report-") and target.suffix == ".md"
