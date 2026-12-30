# SPDX-License-Identifier: GPL-2.0-or-later
"""DVB-I service lists and registries kept outside the code.

The addresses of service lists and of the registries that list them change
more often than LinDVB is released, so they live in ``dvbi-lists.json`` in
the repository. A copy ships with LinDVB; ``refresh`` downloads the file from
the main branch at most once a day and keeps it in the cache folder, where
``current`` reads it. Without a download the shipped copy is used.

The file holds, per country (ISO 3166-1 alpha-3, "ZZZ" = no country):

* ``lists``: service lists offered beside the registry's lists,
* ``registries``: registries asked after the country's own,
* ``access_notes``: why a server may refuse unknown receivers (HTTP 403).

A note is one of the keys of NOTES (translated) or an English text.
The module has no GTK.
"""

import json
import os
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .i18n import N_

BUNDLED_FILE = Path(__file__).with_name("dvbi-lists.json")
URL = "https://raw.githubusercontent.com/thommy87/LinDVB/main/lindvb/dvbi-lists.json"
MAX_AGE = 24 * 3600
USER_AGENT = "LinDVB DVB-I"

# Where the downloaded copy is kept; None: <cache>/dvbi/dvbi-lists.json
CACHE_FILE = None

NOTES = {
    "bmt_restricted": N_(
        "Since 11 November 2026 the BMT list only answers receivers registered with BMT "
        "(self-certified devices); other receivers get HTTP 403."),
    "test": N_("Test list."),
    "bmt_testcases": N_("Test list of BMT with Das Erste, 3sat, KiKA, regional and Bavarian "
                        "local channels and test cases."),
}


@dataclass(frozen=True)
class KnownList:
    """A service list LinDVB knows without asking a registry."""
    name: str
    url: str
    provider: str = ""
    delivery: tuple = ()
    note: str = ""                    # text (English, see note_text) shown with the list


@dataclass
class Catalog:
    lists: dict = field(default_factory=dict)        # code -> (KnownList, ...)
    registries: dict = field(default_factory=dict)   # code -> (url, ...)
    access_notes: tuple = ()                         # ((url prefix, note), ...)

    def codes(self):
        """The countries that have lists or registries here."""
        return {c for c, v in list(self.lists.items()) + list(self.registries.items()) if v}


def note_text(note):
    """The English text of a note key (or the note itself); translate with _()."""
    return NOTES.get(note, note or "")


def _https(url):
    return isinstance(url, str) and url.startswith("https://") and len(url) > 12


def parse(data):
    """A Catalog from the JSON (bytes or text). Invalid entries are left
    out; ValueError when it is no catalog at all."""
    doc = json.loads(data)
    if not isinstance(doc, dict) or not isinstance(doc.get("lists", {}), dict) or \
            not isinstance(doc.get("registries", {}), dict):
        raise ValueError("no DVB-I list catalog")
    cat = Catalog()
    for code, entries in (doc.get("lists") or {}).items():
        out = []
        for e in entries if isinstance(entries, list) else ():
            if isinstance(e, dict) and _https(e.get("url")):
                out.append(KnownList(
                    name=str(e.get("name") or e["url"]), url=e["url"],
                    provider=str(e.get("provider") or ""),
                    delivery=tuple(str(d) for d in e.get("delivery") or () if isinstance(d, str)),
                    note=note_text(str(e.get("note") or ""))))
        cat.lists[str(code).upper()] = tuple(out)
    for code, urls in (doc.get("registries") or {}).items():
        cat.registries[str(code).upper()] = tuple(
            u for u in (urls if isinstance(urls, list) else ()) if _https(u))
    cat.access_notes = tuple(
        (e["prefix"], note_text(str(e.get("note") or "")))
        for e in doc.get("access_notes") or () if isinstance(e, dict) and _https(e.get("prefix")))
    return cat


def cache_file():
    if CACHE_FILE is not None:
        return Path(CACHE_FILE)
    from .config import CACHE_DIR      # late: config imports the country profiles
    return CACHE_DIR / "dvbi" / "dvbi-lists.json"


_memo = {"key": None, "cat": None}


def current():
    """The catalog in use: the last download, else the shipped copy. Read
    again only when the file changed."""
    for path in (cache_file(), BUNDLED_FILE):
        try:
            key = (str(path), os.path.getmtime(path))
        except OSError:
            continue
        if _memo["key"] == key:
            return _memo["cat"]
        try:
            cat = parse(Path(path).read_bytes())
        except (OSError, ValueError):
            continue
        _memo["key"], _memo["cat"] = key, cat
        return cat
    return Catalog()


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def refresh(get=None, now=None):
    """Download the catalog when the copy in the cache is older than a day.
    Returns True when a new copy was saved. Offline or a broken download:
    the last good copy stays."""
    now = time.time() if now is None else now
    path = cache_file()
    try:
        if now - os.path.getmtime(path) < MAX_AGE:
            return False
    except OSError:
        pass
    try:
        data = (get or fetch)(URL)
        parse(data)
    except Exception:  # noqa: BLE001 - offline, HTTP error or not a catalog
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return True


def known_lists(code):
    """The lists known for the country *code* (alpha-3)."""
    return current().lists.get((code or "").upper(), ())


def extra_registries(code):
    """The registries asked after the country's own."""
    return current().registries.get((code or "").upper(), ())


def access_note(url):
    """Why the server of *url* may refuse access (English, translate with _()), or ""."""
    url = url or ""
    return next((note for prefix, note in current().access_notes if url.startswith(prefix)), "")
