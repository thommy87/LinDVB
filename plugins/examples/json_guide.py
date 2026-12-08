# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: a programme guide source.

Reads programmes from ``json_guide.json`` next to this file and puts them into
the guide as "Plugin guides". A real source would ask an online service here
(with its login or API key) instead of reading a file; the mapping to the
channels is the same. The file looks like this::

    {"Das Erste HD": [{"start": 1765220400, "duration": 900,
                       "title": "Tagesschau", "description": "News"}]}

Channels are matched by name, case does not matter.
"""

import json
from pathlib import Path

NAME = "Example JSON guide"
VERSION = "1.0"
MIN_API = (1, 1)                # add_epg_source

GUIDE = Path(__file__).with_name("json_guide.json")


def fetch(channels):
    """Runs in a background thread: no GTK calls. Returns (channel, Event) pairs."""
    from lindvb.epg import Event
    try:
        data = json.loads(GUIDE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    by_name = {c.name.casefold(): c for c in channels}
    out = []
    for name, programmes in data.items():
        channel = by_name.get(name.casefold())
        if channel is None:
            continue
        for p in programmes:
            out.append((channel, Event(start=int(p["start"]), duration=int(p["duration"]),
                                       title=p["title"], subtitle=p.get("subtitle", ""),
                                       description=p.get("description", ""),
                                       genre=p.get("genre", ""))))
    return out


def register(api):
    api.add_epg_source("JSON file", fetch, interval=3600)
