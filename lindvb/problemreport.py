# SPDX-License-Identifier: GPL-2.0-or-later
"""Problem reports (☰ ▸ Report a Problem…): the text of a report and the two
ways it leaves the computer.

* **Send report**: a prepared e-mail to the project's feedback address
  (:data:`lindvb.FEEDBACK_MAIL`) in the user's mail program. Nothing goes out
  before the user sends that mail. The report stays private; the maintainer
  may publish it as a GitHub issue when it is a real problem.
* **Open on GitHub**: the diagnostics go into a file that the user attaches
  to a new issue; the issue form opens with title and description filled in.
  The diagnostics are never put into the address.

The diagnostics are the versions and package (as the head of the debug log),
the channel that plays, the last lines LinDVB logged in this run (kept also
while debug mode is off) and, with debug mode on, the end of the debug log.
Everything passes :func:`lindvb.debuglog.scrub`: no home folder, user name or
passwords in addresses. What the dialog shows is exactly what is sent.

No GTK here: the dialog is lindvb.ui.problemreport.
"""

import time
import urllib.parse
from dataclasses import dataclass

from . import FEEDBACK_MAIL, ISSUES, __version__, debuglog

SUBJECT = "LinDVB problem report"     # the mails' subject starts so
TEMPLATE = "problem-report.yml"       # .github/ISSUE_TEMPLATE, its fields by id
RECENT_LINES = 120                    # of this run, when debug mode is off
LOG_CHARS = 16_000                    # of the debug log: the mail address stays usable
FIELD_CHARS = 2_000                   # per field in the GitHub address (about 8 KB in all)
GITHUB_USER_CHARS = 39


@dataclass
class Report:
    title: str = ""
    what: str = ""
    expected: str = ""
    github_user: str = ""
    diagnostics: str = ""          # as shown (and maybe edited) in the dialog; "" = left out

    def ready(self):
        """Title and description given: the report can go."""
        return bool(self.title.strip() and self.what.strip())


def github_user(text):
    """A GitHub user name as typed (with or without @), or "" when it is not one."""
    name = (text or "").strip().lstrip("@")
    ok = (0 < len(name) <= GITHUB_USER_CHARS and not name.startswith("-")
          and not name.endswith("-") and "--" not in name
          and all(c.isascii() and (c.isalnum() or c == "-") for c in name))
    return name if ok else ""


def diagnostics(channel=None, playing="", debug_on=None):
    """The diagnostics part of a report, as the dialog shows it."""
    debug_on = debuglog.enabled() if debug_on is None else debug_on
    out = ["System:", "", "```text", f"LinDVB {__version__}"]
    out += debuglog.system_lines()
    out.append(f"Debug mode: {'on' if debug_on else 'off'}")
    out += ["```", ""]
    if channel is not None or playing:
        out += ["Now:", "", "```text"]
        if channel is not None:
            out.append("Channel: " + debuglog.scrub(debuglog.describe_channel(channel)))
        if playing:
            out.append("Playing: " + debuglog.scrub(playing))
        out += ["```", ""]
    log = debuglog.tail(LOG_CHARS) if debug_on else ""
    if log.strip():
        out += ["Debug log (the end):", "", "```text", log.rstrip("\n"), "```"]
    else:
        lines = debuglog.recent(RECENT_LINES)
        out += ["This run:", "", "```text"] + (lines or ["(nothing logged yet)"]) + ["```"]
    return "\n".join(out) + "\n"


def text(report):
    """The whole report as Markdown: what the mail holds and the file has."""
    parts = [f"# {_one_line(report.title)}", "", "## What happened", "", report.what.strip(), ""]
    if report.expected.strip():
        parts += ["## What I expected", "", report.expected.strip(), ""]
    user = github_user(report.github_user)
    if user:
        parts += [f"GitHub: @{user}", ""]
    parts.append(f"(LinDVB {__version__}, {time.strftime('%Y-%m-%d %H:%M %z')})")
    if report.diagnostics.strip():
        parts += ["", "## Diagnostics", "", report.diagnostics.rstrip("\n")]
    return "\n".join(parts) + "\n"


def mail(report):
    """(address, subject, text) of the e-mail that sends *report*."""
    return FEEDBACK_MAIL, f"{SUBJECT}: {_one_line(report.title)}", text(report)


def mailto(report):
    """A mailto: address that opens the mail program with the report."""
    address, subject, body = mail(report)
    q = urllib.parse.urlencode({"subject": subject, "body": body}, quote_via=urllib.parse.quote)
    return f"mailto:{address}?{q}"


def github_url(report, attachment=""):
    """The address of a new issue with title and description filled in: the
    issue form (fields by id) of :data:`TEMPLATE`. The diagnostics are not in
    it; *attachment* names the file the user attaches."""
    fields = {"template": TEMPLATE, "title": _one_line(report.title)[:200],
              "what": _cut(report.what), "expected": _cut(report.expected),
              "version": __version__}
    if attachment:
        fields["diagnostics"] = f"Attached: {attachment}"
    fields = {k: v for k, v in fields.items() if v}
    return ISSUES + "/new?" + urllib.parse.urlencode(fields, quote_via=urllib.parse.quote)


def file_name(now=None):
    return time.strftime("lindvb-report-%Y%m%d-%H%M.md", time.localtime(now))


def save(report, target):
    """Write the report (with its diagnostics) to *target*, for an issue."""
    with open(target, "w", encoding="utf-8") as f:
        f.write(text(report))


def _one_line(s):
    return " ".join((s or "").split())


def _cut(s, limit=FIELD_CHARS):
    s = (s or "").strip()
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"
