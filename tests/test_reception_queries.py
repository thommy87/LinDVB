"""The stream concept (section 1, "Quellen-Adapter"): questions about how
a channel is received (an internet stream? a tuner? HLS or DASH by the URL?
ARIB descriptors?) belong in the source adapters, not spread over the code.

The code still asks them in many places from before the concept. This test
keeps that from growing: per file, it counts the queries and fails when a
file asks more often than the list below allows. A change that removes
queries lowers the number in the list; one that needs a new query outside an
adapter asks itself first whether a named capability of the source (channel
context, lindvb.delivery) would do."""

import re
from pathlib import Path

QUERY = re.compile('\\.is_iptv\\b|capture is None|capture is not None|\\.m3u8|\\.mpd\\b|descriptors == "arib"')

# file below lindvb/ -> the queries it may still have (as of the country
# additions after v0.25.0)
ALLOWED = {
    "analysis.py": 12,
    "app.py": 4,
    "catchup.py": 3,
    "channelcontext.py": 4,
    "channels.py": 14,
    "chansort.py": 4,
    "contentguide.py": 1,
    "dashlive.py": 2,
    "debuglog.py": 1,
    "dvbi.py": 3,
    "epgsources.py": 1,
    "hbbtv.py": 2,
    "ipstream.py": 5,
    "iptvsources.py": 5,
    "player.py": 6,
    "recorder.py": 4,
    "selfcheck.py": 3,
    "singletune.py": 1,
    "streaminfo.py": 2,
    "streamquality.py": 4,
    "tuner.py": 1,
    "tunerprofiles.py": 2,
    "ui/analysis.py": 5,
    "ui/dialogs.py": 1,
    "ui/hbbtv.py": 7,
    "ui/iptv.py": 10,
    "ui/window.py": 17,
    "ui/xmltvmatch.py": 1,
    "xmltvmatch.py": 2,
}


def _counts():
    root = Path(__file__).resolve().parent.parent / "lindvb"
    out = {}
    for path in sorted(root.rglob("*.py")):
        n = len(QUERY.findall(path.read_text(encoding="utf-8")))
        if n:
            out[path.relative_to(root).as_posix()] = n
    return out


def test_no_new_reception_queries_outside_the_adapters():
    more = {f: (n, ALLOWED.get(f, 0)) for f, n in _counts().items() if n > ALLOWED.get(f, 0)}
    assert not more, ("new questions about the kind of reception (file: (found, allowed)); "
                      "ask the source adapter or the channel context instead: " + repr(more))


def test_the_list_follows_removed_queries():
    """A file that asks less often than allowed lowers its number here."""
    counts = _counts()
    stale = {f: (counts.get(f, 0), n) for f, n in ALLOWED.items() if counts.get(f, 0) < n}
    assert not stale, "lower the numbers in ALLOWED (file: (found, allowed)): " + repr(stale)
