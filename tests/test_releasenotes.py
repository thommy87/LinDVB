# SPDX-License-Identifier: GPL-2.0-or-later
"""The About dialog's release notes: every release, newest first, shipped
with the package and in step with the version."""

import re
from pathlib import Path

import gi

gi.require_version("Pango", "1.0")
from gi.repository import Pango  # noqa: E402

import lindvb  # noqa: E402
from lindvb import releasenotes  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def test_the_current_version_has_release_notes():
    """Raising the version needs its notes, so the About dialog and the
    GitHub release of every new version show them."""
    assert (releasenotes.CHANGELOG_DIR / f"v{lindvb.__version__}.md").exists()


def test_every_release_since_the_first_is_there_newest_first():
    versions = [v for v, _ in releasenotes.releases()]
    assert versions[0] == lindvb.__version__
    assert versions[-2:] == ["0.1.1", "0.1.0"]
    assert versions.index("0.10.0") < versions.index("0.9.0") < versions.index("0.4.1")


def test_the_notes_ship_in_the_package():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"changelog/*.md"' in pyproject
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "lindvb/changelog/${TAG}.md" in workflow


def test_every_release_turns_into_valid_markup():
    for version, md in releasenotes.releases():
        markup = releasenotes.to_markup(md)
        # GtkLabel handles the links itself; Pango checks the rest
        Pango.parse_markup(re.sub(r"</?a[^>]*>", "", markup), -1, "\0")
        assert "What's new" not in markup, version
        assert "<b>" in markup and "• " in markup, version


def test_markup_of_links_code_and_issues():
    md = ("## What's new in 9.9.9\n\n### Fixes & more\n"
          "- `lindvb --import FILE` works <again> with [docs](https://example.org/a?b=1&c=2) (#317, #12)\n")
    out = releasenotes.to_markup(md)
    assert out.startswith("<b>Fixes &amp; more</b>")
    assert "<tt>lindvb --import FILE</tt>" in out and "&lt;again&gt;" in out
    assert '<a href="https://example.org/a?b=1&amp;c=2">docs</a>' in out
    assert re.search(r'<a href="[^"]+/issues/317">#317</a>, <a href="[^"]+/issues/12">#12</a>', out)
