# SPDX-License-Identifier: GPL-2.0-or-later
"""The IPTV lists the user imported (Preferences › Internet): remembered so
they can be updated or removed again. No GTK."""

import time
import urllib.parse


XTREAM_OUTPUTS = ("ts", "m3u8")     # MPEG-TS or HLS streams

# file names that say nothing about a list ("…/get.php", "…/index.m3u8")
GENERIC_NAMES = {"", "get", "index", "playlist", "list", "channels", "tv", "live",
                 "iptv", "m3u", "m3u8", "tv_channels", "stream", "streams", "download"}


def xtream_url(server, user, password, output="ts"):
    """The M3U (m3u_plus) address of an Xtream Codes login; *output* is "ts"
    for MPEG-TS or "m3u8" for HLS streams."""
    server = server.strip().rstrip("/")
    if "://" not in server:
        server = "http://" + server
    q = urllib.parse.urlencode({"username": user.strip(), "password": password,
                                "type": "m3u_plus",
                                "output": output if output in XTREAM_OUTPUTS else "ts"})
    return f"{server}/get.php?{q}"


def display_location(src):
    """Where a list comes from, without an Xtream password."""
    loc = src.get("location", "")
    if src.get("kind") == "tvheadend":
        from .tvheadend import display_location as tvh_location
        return tvh_location(src)
    if src.get("kind") == "xtream":
        parts = urllib.parse.urlsplit(loc)
        user = urllib.parse.parse_qs(parts.query).get("username", [""])[0]
        return f"{parts.netloc} ({user})" if user else parts.netloc
    return loc


def is_vod(url):
    """True for the films and series an Xtream m3u_plus list carries next to
    the live channels (".../movie/user/pass/1.mkv", ".../series/...")."""
    path = urllib.parse.urlsplit(url).path
    return "/movie/" in path or "/series/" in path


def live_only(channels):
    """The live channels of an Xtream list (without films and series)."""
    return [c for c in channels if not is_vod(c.url)]


def default_name(kind, location, root):
    """A telling name for a new list: the file name, or for Xtream logins and
    generic file names ("get.php", "index.m3u8") the server."""
    parts = urllib.parse.urlsplit(location) if "://" in location else None
    if kind == "xtream" and parts:
        return display_location({"kind": kind, "location": location})
    if parts and root.strip().lower() in GENERIC_NAMES:
        user = urllib.parse.parse_qs(parts.query).get("username", [""])[0]
        host = parts.hostname or parts.netloc
        return f"{host} ({user})" if user else (host or root or "IPTV")
    return root or "IPTV"


def find(sources, location):
    return next((s for s in sources if s.get("location") == location), None)


def unique_name(sources, name, location=""):
    """*name*, numbered when another list (not at *location*) already has it."""
    taken = {s.get("root", "") for s in sources if s.get("location") != location}
    out, n = name, 2
    while out in taken:
        out, n = f"{name} {n}", n + 1
    return out


def rename(db, sources, location, name):
    """Give the list at *location* the name *name* (also the channel group of
    its channels). Returns (sources, the name used)."""
    src = find(sources, location)
    name = unique_name(sources, name.strip(), location)
    if not src or not name:
        return sources, src.get("root", "") if src else ""
    old = src.get("root", "")
    for c in own_channels(db.channels, old):
        if c.root == old:
            c.root = name
        else:
            c.also_in = [name if r == old else r for r in c.also_in]
    return [dict(s, root=name) if s is src else s for s in sources], name


def remember(sources, kind, location, root, count, now=None, **extra):
    """*sources* with the list at *location* added or refreshed (new list).
    *extra* is kept with it (a Tvheadend server's user name and password)."""
    entry = {"kind": kind, "location": location, "root": root, "count": int(count),
             "date": int(now if now is not None else time.time()), **extra}
    return [s for s in sources if s.get("location") != location] + [entry]


def touch(sources, location, count, now=None):
    """*sources* with the list at *location* marked as fetched again, in its place."""
    date = int(now if now is not None else time.time())
    return [dict(s, count=int(count), date=date) if s.get("location") == location else s
            for s in sources]


def forget(sources, location):
    return [s for s in sources if s.get("location") != location]


def own_channels(channels, root):
    """The channels a list brought: internet streams in its group, and those
    that came with another list first (``also_in``)."""
    return [c for c in channels if c.is_iptv and not c.dvbi_id
            and (c.root == root or root in c.also_in)]


def share(db, root, chans):
    """Before *chans* of the list *root* are merged: a stream already in the
    channel list from another list stays there once, in its group, and is in
    *root* as well (``also_in``); one of *root* keeps the other lists it is in."""
    index = {c.key: c for c in db.channels if c.is_iptv and not c.dvbi_id}
    for c in chans:
        old = index.get(c.key)
        if old is None:
            continue
        others = [r for r in old.also_in if r != root]
        if old.root and old.root != root:
            c.root, others = old.root, others + [root]
        c.also_in = others


def _leave(db, root, chans):
    """*chans* of the list *root* leave it: a channel that is in another list
    too stays, in that one; the others are removed. Returns how many were removed."""
    drop = set()
    for c in chans:
        if root in c.also_in:
            c.also_in = [r for r in c.also_in if r != root]
        elif c.also_in:
            c.root, c.also_in = c.also_in[0], c.also_in[1:]
        else:
            drop.add(id(c))
    if drop:
        db.channels[:] = [c for c in db.channels if id(c) not in drop]
    return len(drop)


def is_radio(channels, source):
    """A list of radio stations: imported as one (Preferences › Internet ›
    Radio), else most of its channels are radio stations."""
    if "radio" in source:
        return bool(source["radio"])
    own = own_channels(channels, source.get("root", ""))
    return bool(own) and 2 * sum(c.radio for c in own) > len(own)


def replace(db, root, new):
    """Update the list *root* with the channels *new*: changed channels keep
    their favourite mark, number and guide match; channels no longer in the
    list leave it (see :func:`_leave`). Returns (added, updated, removed from the list)."""
    keep = {c.key for c in new}
    gone = [c for c in own_channels(db.channels, root) if c.key not in keep]
    _leave(db, root, gone)
    added, updated = db.merge(new)
    return added, updated, len(gone)


def is_iptv_list(channels):
    """True when *channels* (an imported file) are all internet streams, so
    the file is an IPTV list to remember (and not a DVB channel list)."""
    return bool(channels) and all(c.is_iptv and not c.dvbi_id for c in channels)


def apply_list(db, sources, kind, location, chans, update=False, now=None, **extra):
    """Merge the loaded list *chans* from *location* into *db* and remember
    it: a new list gets a name of its own (also the channel group of its
    channels), a known one keeps its name. *update* replaces the list's
    channels (see :func:`replace`) instead of merging. Returns
    (sources, added, updated, removed)."""
    old = find(sources, location)
    # the guides the playlist names (url-tvg): they belong to this list
    guides = list(getattr(chans, "guides", ()) or (old or {}).get("guides") or [])
    if guides and "guides" not in extra:
        extra["guides"] = guides
    root = old.get("root", "") if old else ""
    root = root or unique_name(sources, default_name(kind, location, chans[0].root), location)
    for c in chans:
        c.root = root
    share(db, root, chans)
    if update:
        added, updated, gone = replace(db, root, chans)
    else:
        (added, updated), gone = db.merge(chans), 0
    return remember(sources, kind, location, root, len(chans), now=now, **extra), \
        added, updated, gone


def remove(db, root):
    """Remove the list *root*: its channels, but not those another list has
    too; returns how many were removed."""
    n = _leave(db, root, own_channels(db.channels, root))
    db.renumber()
    return n
