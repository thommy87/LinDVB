# SPDX-License-Identifier: GPL-2.0-or-later
"""Release notes of every LinDVB version, for the About dialog.

They are the English notes of the GitHub releases, kept as Markdown in
``lindvb/changelog/v<version>.md`` (the release workflow publishes the same
files), so they ship with every package and need no network.
"""

import re
from pathlib import Path

from gi.repository import GLib

from . import ISSUES

CHANGELOG_DIR = Path(__file__).with_name("changelog")


def _version_key(version):
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.\-]", version))


def releases(folder=CHANGELOG_DIR):
    """[(version, markdown)] of every release, newest first."""
    out = []
    for f in folder.glob("*.md"):
        version = f.stem.lstrip("v")
        try:
            out.append((version, f.read_text(encoding="utf-8")))
        except OSError:
            continue
    out.sort(key=lambda r: _version_key(r[0]), reverse=True)
    return out


def _inline(text):
    """Markdown inline markup of one line to Pango markup."""
    parts = []
    # links and code are cut out first so their text is not marked up again
    pattern = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)|`([^`]+)`")
    pos = 0
    for m in pattern.finditer(text):
        parts.append(_plain(text[pos:m.start()]))
        if m.group(3) is not None:
            parts.append(f"<tt>{GLib.markup_escape_text(m.group(3))}</tt>")
        else:
            parts.append(f'<a href="{GLib.markup_escape_text(m.group(2))}">'
                         f"{GLib.markup_escape_text(m.group(1))}</a>")
        pos = m.end()
    parts.append(_plain(text[pos:]))
    return "".join(parts)


def _plain(text):
    text = GLib.markup_escape_text(text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", text)
    # "#123" links to the issue or pull request on GitHub
    return re.sub(r"(?<![\w/&])#(\d+)\b", lambda m: f'<a href="{ISSUES}/{m.group(1)}">#{m.group(1)}</a>',
                  text)


def to_markup(md):
    """One release's Markdown to Pango markup for a label.

    The "## What's new in x.y.z" title is left out (the caller shows the
    version), "###" headings turn bold, list items get bullets."""
    lines = []
    in_code = False
    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            lines.append(f"<tt>{GLib.markup_escape_text(line)}</tt>")
        elif line.startswith("## "):
            continue
        elif line.startswith("#"):
            if lines and lines[-1]:
                lines.append("")
            lines.append(f"<b>{_inline(line.lstrip('#').strip())}</b>")
        elif line.lstrip().startswith(("- ", "* ")):
            indent = "    " * ((len(line) - len(line.lstrip())) // 2)
            lines.append(f"{indent}• {_inline(line.lstrip()[2:])}")
        elif line.strip() and lines and lines[-1].lstrip().startswith("•") and raw[:1] == " ":
            lines[-1] += " " + _inline(line.strip())  # continuation of a list item
        else:
            lines.append(_inline(line.strip()))
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)
