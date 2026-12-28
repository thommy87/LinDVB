#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Check the external components LinDVB builds or ships for newer stable releases.

    python3 tools/check_updates.py [--output report.md] [--json]

The monthly workflow .github/workflows/updates.yml runs this script and keeps
one issue up to date with the result. Nothing is changed in the repository:
an update is done by hand (or in a pull request) and tested like any other
change before it goes out with a release.

Two kinds of components are checked:

* **Pinned**: versions LinDVB chooses itself. The modules of the Flatpak
  manifest, the GNOME runtime of the Flatpak, and the sources in the
  repository (dash.js for HbbTV, libaribcaption). A newer stable release
  means an update is due.
* **Ubuntu 24.04**: what the Snap, the AppImage and the .deb take from the
  Ubuntu archive (WebKitGTK for HbbTV, GStreamer with the teletext plugin,
  gtk4paintablesink, dvb-tools). Ubuntu decides these versions; they are
  shown for information only. Ubuntu's version is read with apt-cache and
  is "unknown" on a machine without the package lists.

Only stable releases count: tags with letters (alpha, beta, rc, ...) are
ignored, and for GStreamer and WebKitGTK, whose odd minor versions are
development series, only even minor versions are taken.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = "flatpak/io.github.thommy87.LinDVB.yml"
TIMEOUT = 60


# --------------------------------------------------------------------------
#  Versions
# --------------------------------------------------------------------------
def parse_version(text):
    """``"1.28.1"`` -> ``(1, 28, 1)``; ``None`` for anything else."""
    if text is None or not re.fullmatch(r"\d+(\.\d+)*", text):
        return None
    return tuple(int(p) for p in text.split("."))


def is_stable(version, even_minor=False):
    v = parse_version(version)
    if v is None:
        return False
    if even_minor and (len(v) < 2 or v[1] % 2):
        return False
    return True


def newest(versions, even_minor=False):
    """The newest stable version string of ``versions``, or ``None``."""
    stable = [v for v in versions if is_stable(v, even_minor)]
    return max(stable, key=parse_version) if stable else None


def upstream_part(debian_version):
    """``"1:2.50.4-0ubuntu0.24.04.1"`` -> ``"2.50.4"``."""
    if not debian_version:
        return None
    m = re.match(r"(?:\d+:)?(\d+(?:\.\d+)+)", debian_version)
    return m.group(1) if m else None


# --------------------------------------------------------------------------
#  Upstream sources
# --------------------------------------------------------------------------
def git_tags(url):
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", url],
                         capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def tag_versions(url, pattern):
    """Versions from the tags of a git repository that match ``pattern``
    (one group: the version) completely."""
    rx = re.compile(pattern)
    return [m.group(1) for m in map(rx.fullmatch, git_tags(url)) if m]


def crate_version(name):
    req = urllib.request.Request(f"https://crates.io/api/v1/crates/{name}",
                                 headers={"User-Agent": "lindvb-update-check"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.load(resp)["crate"]["max_stable_version"]


def apt_version(package):
    try:
        out = subprocess.run(["apt-cache", "show", "--no-all-versions", package],
                             capture_output=True, text=True, timeout=TIMEOUT).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"^Version: (\S+)", out, re.M)
    return upstream_part(m.group(1)) if m else None


# --------------------------------------------------------------------------
#  Versions in the repository
# --------------------------------------------------------------------------
def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def manifest_module(name):
    """The text of one module of the Flatpak manifest."""
    text = read(MANIFEST)
    m = re.search(rf"^  - name: {re.escape(name)}\n(.*?)(?=^  - name: |\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def first(pattern, text):
    m = re.search(pattern, text, re.M)
    return m.group(1) if m else None


# --------------------------------------------------------------------------
#  The components
# --------------------------------------------------------------------------
GST_TAGS = ("https://github.com/GStreamer/gstreamer.git", r"(\d+\.\d+\.\d+)")

PINNED = [
    {
        "name": "zvbi (teletext, Flatpak)",
        "where": MANIFEST,
        "current": lambda: first(r"tag: v(\S+)", manifest_module("zvbi")),
        "latest": lambda: newest(tag_versions("https://github.com/zapping-vbi/zvbi.git",
                                              r"v(\d+\.\d+\.\d+)")),
        "link": "https://github.com/zapping-vbi/zvbi/releases",
    },
    {
        "name": "GStreamer teletext, DVB and caption plugins (Flatpak)",
        "where": MANIFEST,
        "current": lambda: first(r"tag: (\S+)", manifest_module("gst-plugins-bad-dvb-teletext")),
        "latest": lambda: newest(tag_versions(*GST_TAGS), even_minor=True),
        "link": "https://gstreamer.freedesktop.org/releases/",
        "note": "use the GStreamer series of the GNOME runtime",
    },
    {
        "name": "v4l-utils (dvbv5-scan, dvbv5-zap, libdvbv5; Flatpak)",
        "where": MANIFEST,
        "current": lambda: first(r"tag: v4l-utils-(\S+)", manifest_module("v4l-utils")),
        "latest": lambda: newest(tag_versions("https://github.com/gjasny/v4l-utils.git",
                                              r"v4l-utils-(\d+\.\d+\.\d+)")),
        "link": "https://git.linuxtv.org/v4l-utils.git",
    },
    {
        "name": "libdvbcsa (softcam descrambling, Flatpak)",
        "where": MANIFEST,
        "current": lambda: first(r"libdvbcsa[_-](\d+(?:\.\d+)+)\.", manifest_module("libdvbcsa")),
        "latest": lambda: newest(tag_versions("https://code.videolan.org/videolan/libdvbcsa.git",
                                              r"(?:v|libdvbcsa-)?(\d+\.\d+\.\d+)")),
        "link": "https://code.videolan.org/videolan/libdvbcsa",
    },
    {
        "name": "GNOME runtime (Flatpak)",
        "where": f"{MANIFEST}, .github/workflows/flatpak.yml (container gnome-NN)",
        "current": lambda: first(r"^runtime-version: '?(\d+)", read(MANIFEST)),
        # a major version counts once its NN.0 is out (NN.alpha/beta/rc do not)
        "latest": lambda: newest([v.split(".")[0] for v in tag_versions(
            "https://github.com/GNOME/gnome-build-meta.git", r"(\d+\.\d+)")]),
        "link": "https://release.gnome.org/calendar/",
        "note": "a runtime gets about a year of updates",
    },
    {
        "name": "dash.js (HbbTV, MPEG-DASH)",
        "where": "lindvb/vendor/dash.mediaplayer.min.js, lindvb/credits.py, THIRD-PARTY-NOTICES.md",
        "current": lambda: first(r"dash\.js (\d+\.\d+\.\d+)", read("lindvb/credits.py")),
        "latest": lambda: newest(tag_versions("https://github.com/Dash-Industry-Forum/dash.js.git",
                                              r"v(\d+\.\d+\.\d+)")),
        "link": "https://github.com/Dash-Industry-Forum/dash.js/releases",
    },
    {
        "name": "libaribcaption (ARIB captions)",
        "where": "native/aribcaption",
        "current": lambda: first(r"version: '([^']+)'", read("native/aribcaption/meson.build")),
        "latest": lambda: newest(tag_versions("https://github.com/xqq/libaribcaption.git",
                                              r"v(\d+\.\d+\.\d+)")),
        "link": "https://github.com/xqq/libaribcaption/releases",
    },
]

UBUNTU = [
    {
        "name": "WebKitGTK (HbbTV engine)",
        "current": lambda: apt_version("libwebkitgtk-6.0-4"),
        "latest": lambda: newest(tag_versions("https://github.com/WebKit/WebKit.git",
                                              r"webkitgtk-(\d+\.\d+\.\d+)"), even_minor=True),
        "link": "https://webkitgtk.org/releases/",
    },
    {
        "name": "GStreamer with the teletext plugin",
        "current": lambda: apt_version("gstreamer1.0-plugins-bad"),
        "latest": lambda: newest(tag_versions(*GST_TAGS), even_minor=True),
        "link": "https://gstreamer.freedesktop.org/releases/",
    },
    {
        "name": "gtk4paintablesink (AppImage video output)",
        "current": lambda: apt_version("librust-gst-plugin-gtk4-dev"),
        "latest": lambda: crate_version("gst-plugin-gtk4"),
        "link": "https://crates.io/crates/gst-plugin-gtk4",
    },
    {
        "name": "dvb-tools (v4l-utils)",
        "current": lambda: apt_version("dvb-tools"),
        "latest": lambda: newest(tag_versions("https://github.com/gjasny/v4l-utils.git",
                                              r"v4l-utils-(\d+\.\d+\.\d+)")),
        "link": "https://git.linuxtv.org/v4l-utils.git",
    },
]


def _call(fn):
    try:
        return fn(), None
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or "").strip().splitlines()
        return None, "git ls-remote failed" + (f": {msg[-1]}" if msg else "")
    except Exception as e:  # one unreachable source must not stop the others
        return None, f"{type(e).__name__}: {e}"


def check(components):
    rows = []
    for c in components:
        current, err_c = _call(c["current"])
        latest, err_l = _call(c["latest"])
        cv, lv = parse_version(current), parse_version(latest)
        rows.append({
            "name": c["name"], "where": c.get("where", ""), "link": c["link"],
            "note": c.get("note", ""), "current": current, "latest": latest,
            "outdated": bool(cv and lv and lv > cv),
            "error": err_c or err_l,
        })
    return rows


def _table(rows, pinned):
    head = "| Component | Now | Newest stable | |\n|---|---|---|---|\n"
    lines = []
    for r in rows:
        newer = "update available" if pinned else "newer upstream"
        state = newer if r["outdated"] else ("error" if r["error"] else "")
        if r["error"]:
            state += f": {r['error']}"
        extra = []
        if pinned and r["outdated"]:
            extra.append(f"in `{r['where']}`")
        if r["note"] and r["outdated"]:
            extra.append(r["note"])
        name = f"[{r['name']}]({r['link']})"
        lines.append(f"| {name} | {r['current'] or 'unknown'} | {r['latest'] or 'unknown'} | "
                     f"{'; '.join(x for x in [state] + extra if x)} |")
    return head + "\n".join(lines) + "\n"


def report(pinned, ubuntu):
    due = [r for r in pinned if r["outdated"]]
    out = ["## Pinned by LinDVB\n",
           f"{len(due)} of {len(pinned)} pinned components have a newer stable release.\n"
           if due else "All pinned components are at their newest stable release.\n",
           _table(pinned, True),
           "\n## From Ubuntu 24.04 (Snap, AppImage, .deb)\n",
           "Ubuntu chooses these versions; they reach the packages when they are built. "
           "For information only.\n",
           _table(ubuntu, False),
           "\nOnly stable releases are listed. An update is tested like any other change "
           "and goes out with the next approved release.\n"]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--output", help="write the Markdown report to this file")
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    args = ap.parse_args(argv)
    pinned, ubuntu = check(PINNED), check(UBUNTU)
    text = report(pinned, ubuntu)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    if args.json:
        print(json.dumps({"pinned": pinned, "ubuntu": ubuntu}, indent=1))
    else:
        print(text)
    # exit status 3: an update of a pinned component is due
    return 3 if any(r["outdated"] for r in pinned) else 0


if __name__ == "__main__":
    sys.exit(main())
