# SPDX-License-Identifier: GPL-2.0-or-later
"""Ready-made playlists of internet radio stations, one per country and one
per genre (Preferences › Internet › Radio › Station lists): those of
https://github.com/AlonDrilich/radio-playlists, built every week from the
public directory Radio Browser (radio-browser.info). Its ``index.json`` names
every playlist with its address; only the country and genre playlists are
offered (the folders ``countries`` and ``genres``). No GTK."""

import functools
import gettext
import json
import os
import unicodedata
import urllib.request
from dataclasses import dataclass

from .channels import short_text
from .i18n import _

AUTHOR = "Alon Drilich"
HOMEPAGE = "https://alondrilich.github.io/radio-playlists/"
INDEX_URL = "https://raw.githubusercontent.com/AlonDrilich/radio-playlists/main/index.json"
BASE = "https://raw.githubusercontent.com/AlonDrilich/radio-playlists/main/"
FOLDERS = {"country": "countries/", "genre": "genres/"}
KINDS = ("country", "genre")
MAX_INDEX = 4 * 1024 * 1024         # the index is about 200 KB
# the country names of the iso-codes package, translated where the system has them
ISO_JSON = "/usr/share/iso-codes/json/iso_3166-1.json"
ISO_LOCALEDIRS = ("/usr/share/locale",)


@dataclass(frozen=True)
class Playlist:
    kind: str                       # "country" or "genre"
    id: str                         # "de", "christmas"
    name: str                       # as the index names it: "Germany", "Christmas"
    stations: int
    url: str

    @property
    def label(self):
        """The name shown and given to the imported list: a country in the
        language of LinDVB where LinDVB or the system (iso-codes) knows it in
        that language, else as the index names it."""
        if self.kind == "country":
            from .scanlists import COUNTRIES
            if self.id in COUNTRIES:
                return _(COUNTRIES[self.id])
            from . import i18n
            return _iso_names(i18n.current).get(self.id) or self.name
        return self.name


@functools.lru_cache(maxsize=4)
def _iso_names(language):
    """{code: country name in *language*} of the iso-codes package, only the
    names it has a translation of; {} without the package or its translations."""
    if language == "en":
        return {}
    snap = os.environ.get("SNAP", "")
    dirs = [snap + d for d in ISO_LOCALEDIRS if snap] + list(ISO_LOCALEDIRS)
    tr = None
    for folder in dirs:                 # the snap's own files first
        try:
            tr = gettext.translation("iso_3166-1", localedir=folder, languages=[language])
            break
        except OSError:
            continue
    try:
        with open((snap + ISO_JSON) if snap and os.path.exists(snap + ISO_JSON) else ISO_JSON,
                  encoding="utf-8") as f:
            countries = json.load(f)["3166-1"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if tr is None:
        return {}
    out = {}
    for c in countries if isinstance(countries, list) else ():
        if not isinstance(c, dict) or not isinstance(c.get("alpha_2"), str):
            continue
        name = c.get("common_name") or c.get("name")
        local = tr.gettext(name) if isinstance(name, str) else ""
        if local and local != name:
            out[c["alpha_2"].lower()] = local
    return out


def _sort_key(text):
    """Sort "Österreich" with "O", not after "Z"."""
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()


def parse(data):
    """{kind: [Playlist, …] by name} of the index *data* (bytes or text).
    Entries of other kinds (top lists, game files), and those whose address
    is not a playlist in the folder of their kind, are left out."""
    try:
        index = json.loads(data)
    except (TypeError, ValueError) as e:
        raise ValueError(_("The list of station lists could not be read.")) from e
    items = index.get("playlists") if isinstance(index, dict) else None
    if not isinstance(items, list):
        raise ValueError(_("The list of station lists could not be read."))
    out = {k: [] for k in KINDS}
    for p in items:
        if not isinstance(p, dict) or p.get("type") not in FOLDERS:
            continue
        kind, url = p["type"], p.get("url")
        pid, name, n = p.get("id"), p.get("name"), p.get("stations")
        if not (isinstance(url, str) and url.startswith(BASE + FOLDERS[kind])
                and url.endswith(".m3u") and "/../" not in url and "?" not in url):
            continue
        if not isinstance(pid, str) or not isinstance(name, str) or not name.strip():
            continue
        n = n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0
        out[kind].append(Playlist(kind, short_text(pid.strip().lower(), 40),
                                  short_text(" ".join(name.split()), 80), n, url))
    for kind in KINDS:
        out[kind].sort(key=lambda p: _sort_key(p.label))
    return out


def load(timeout=30):
    """The playlists offered now (:func:`parse`), from the internet."""
    req = urllib.request.Request(INDEX_URL, headers={"User-Agent": "LinDVB"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(MAX_INDEX + 1)
    if len(data) > MAX_INDEX:
        raise ValueError(_("The list of station lists could not be read."))
    return parse(data)
