#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Keep the community list of RadioDNS servers (lindvb/radiodns-servers.json).

    python3 tools/radiodns_servers.py check [--report FILE]
    python3 tools/radiodns_servers.py add ISSUE_BODY_FILE [--issue N] [--report FILE]

``check`` asks every server for its service list (SI.xml). A server that does
not answer with at least one station gets ``failed_since``; one that has
failed for FAIL_DAYS days (three weekly checks) is removed. When more than half
of the servers fail at once, the runner's network is the likelier cause:
nothing is removed then.

``add`` reads the servers of an issue sent from LinDVB ("Share with the
community", the form .github/ISSUE_TEMPLATE/radiodns-server.yml), checks
each the same way and adds those that answer with stations.

Both write a Markdown report (for the job summary and the issue comment).
The workflow .github/workflows/radiodns-servers.yml runs them and commits
the list when it changed. The text of an issue is only searched for host
names; nothing in it is run.
"""

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lindvb import radiodns  # noqa: E402

LIST = ROOT / "lindvb" / "radiodns-servers.json"
FAIL_DAYS = 14
MAX_PER_ISSUE = 20
MAX_SIZE = 20 * 1024 * 1024
USER_AGENT = "LinDVB RadioDNS list check (https://github.com/thommy87/LinDVB)"


def load(path=LIST):
    return json.loads(Path(path).read_text())


def dump(doc):
    """The list as JSON with one server per line (short diffs)."""
    head = {k: v for k, v in doc.items() if k != "servers"}
    lines = [json.dumps(head, indent=1, ensure_ascii=False)[:-2] + ","]
    lines.append(' "servers": [')
    servers = [json.dumps(s, ensure_ascii=False) for s in doc["servers"]]
    lines += ["  " + s + ("," if i < len(servers) - 1 else "") for i, s in enumerate(servers)]
    lines += [" ]", "}", ""]
    return "\n".join(lines)


def save(doc, path=LIST):
    Path(path).write_text(dump(doc))


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_SIZE + 1)
    if len(data) > MAX_SIZE:
        raise ValueError("larger than 20 MB")
    return data


def check(entry, get=fetch, lookup=radiodns.srv, tries=2):
    """(stations, name, error) of the server of *entry*: the number of stations
    of its SI.xml and the name of its first one."""
    host = entry if ":" in entry else (radiodns.spi_host(entry, lookup) or entry + ":80")
    error = ""
    for attempt in range(tries):
        try:
            found = radiodns.parse_si(get(radiodns.si_url(host)), host)
            if found:
                names = [n for s in found for n in s.names[:1]]
                return len(found), (names[0] if names else ""), ""
            error = "no stations in SI.xml"
        except Exception as e:  # network, HTTP and XML errors
            error = str(e) or type(e).__name__
        if attempt + 1 < tries:
            time.sleep(5)
    return 0, "", f"{radiodns.si_url(host)}: {error}"


def entries_of(text):
    """The server entries in the text of an issue: host names, "host:port" and
    SI.xml addresses, lowercase, at most MAX_PER_ISSUE."""
    # an issue from the form: only the answer under "### Servers"
    section = re.search(r"^###\s*Servers\s*$(.*?)(?=^###\s|\Z)", text or "", re.M | re.S)
    if section:
        text = section.group(1)
    out = []
    for token in re.split(r"[\s,;<>()\[\]`'\"|]+", text or ""):
        token = token.strip().rstrip(".").lower()
        if token.startswith(("http://", "https://")):
            p = urllib.parse.urlsplit(token)
            if not p.hostname:
                continue
            port = p.port or (80 if p.scheme == "http" else 443)
            token = f"{p.hostname}:{port}"
        if radiodns.valid_host(token) and "." in token.split(":")[0]:
            out.append(token)
    return list(dict.fromkeys(out))[:MAX_PER_ISSUE]


def run_check(doc, today, get=fetch, lookup=radiodns.srv, workers=8):
    """Check every server of *doc*; returns the report."""
    servers = doc["servers"]
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda s: check(s["host"], get, lookup), servers))
    failed = [(s, r) for s, r in zip(servers, results) if not r[0]]
    may_drop = len(failed) * 2 <= len(servers)
    keep, dropped, recovered, new_fail = [], [], [], []
    for s, (n, _name, error) in zip(servers, results):
        if n:
            if s.pop("failed_since", None):
                recovered.append(s["host"])
            keep.append(s)
            continue
        since = s.setdefault("failed_since", today.isoformat())
        if since == today.isoformat():
            new_fail.append((s["host"], error))
        if may_drop and (today - date.fromisoformat(since)).days >= FAIL_DAYS:
            dropped.append((s["host"], error))
        else:
            keep.append(s)
    doc["servers"] = keep
    lines = [f"## RadioDNS server check {today.isoformat()}", "",
             f"{len(servers) - len(failed)} of {len(servers)} servers answered with stations."]
    if not may_drop:
        lines += ["", "More than half of the servers failed: probably the network of the "
                  "runner. Nothing was removed."]
    for title, items in (("Removed (failing for two weeks)", dropped),
                         ("Failing since today", new_fail),
                         ("Failing", [(s["host"], r[2]) for s, r in failed
                                      if s.get("failed_since") != today.isoformat()
                                      and s["host"] not in dict(dropped)])):
        if items:
            lines += ["", f"### {title}", ""] + [f"- `{h}`: {e}" for h, e in items]
    if recovered:
        lines += ["", "### Working again", ""] + [f"- `{h}`" for h in recovered]
    return "\n".join(lines) + "\n"


def run_add(doc, text, today, issue=None, get=fetch, lookup=radiodns.srv):
    """Check the servers named in *text* and add the working ones; returns
    (report, number added)."""
    known = {s["host"] for s in doc["servers"]}
    wanted = entries_of(text)
    added, known_now, failed = [], [], []
    for entry in wanted:
        if entry in known:
            known_now.append(entry)
            continue
        n, name, error = check(entry, get, lookup)
        if not n:
            failed.append((entry, error))
            continue
        item = {"host": entry, "name": name, "added": today.isoformat()}
        if issue:
            item["issue"] = int(issue)
        doc["servers"].append(item)
        known.add(entry)
        added.append((entry, n, name))
    lines = []
    if not wanted:
        lines.append("No server address was found in this issue. Write one per line, "
                     "as `host:port` or as the name of a RadioDNS provider.")
    if added:
        lines += ["Added to the community list, thank you! LinDVB loads the list once a day, "
                  "so everybody gets these servers without an update:", ""]
        lines += [f"- `{e}` ({n} stations{', ' + name if name else ''})" for e, n, name in added]
    if known_now:
        lines += ["", "Already on the list:", ""] + [f"- `{e}`" for e in known_now]
    if failed:
        lines += ["", "Not added, the server did not answer with a RadioDNS service list "
                  "(SI.xml with stations):", ""] + [f"- `{e}`: {err}" for e, err in failed]
    return "\n".join(lines).strip() + "\n", len(added)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--report")
    a = sub.add_parser("add")
    a.add_argument("body")
    a.add_argument("--issue", type=int)
    a.add_argument("--report")
    for p in (c, a):
        p.add_argument("--list", default=str(LIST))
    args = ap.parse_args(argv)
    doc = load(args.list)
    today = date.today()
    if args.cmd == "check":
        report = run_check(doc, today)
    else:
        report, _n = run_add(doc, Path(args.body).read_text(errors="replace"), today, args.issue)
    save(doc, args.list)
    print(report)
    if args.report:
        Path(args.report).write_text(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
