# SPDX-License-Identifier: GPL-2.0-or-later
"""When the internet guides are loaded in the background. No GTK.

The guides from the internet (the XMLTV sources of Preferences ▸ EPG, the
DVB-I content guide and the RadioDNS programmes of the radio stations) are
not all loaded at the start and at once: a few minutes after the start,
LinDVB loads one of them at a time, with a pause in between, each when its
interval is over. Every source is stored as soon as it is loaded, so when
LinDVB ends in the middle, the next start goes on with the sources that
were not done yet (their "last loaded" time only changes when they are).

The broadcast guide (DVB, ISDB, DTMB, ATSC) is not part of this: it comes
with the tuned channel at once.
"""

import os

START_DELAY = 180           # s after the start before the first internet guide
GAP = 45                    # s between two guide jobs
CHECK = 300                 # s between two looks when nothing is due
RETRY = 1800                # s before a failed source is tried again
GUIDE_INTERVAL = 6 * 3600   # DVB-I content guide and RadioDNS
XMLTV_INTERVAL = 12 * 3600  # an internet guide (XMLTV) from the web


def _due(now, last, interval, tried):
    return now - float(last or 0) >= interval and now - float(tried or 0) >= RETRY


def xmltv_due(src, now, tried=0):
    """Whether the XMLTV source *src* (an entry of xmltv_sources) should be
    loaded again: a web guide after XMLTV_INTERVAL, a file when it changed."""
    if now - float(tried or 0) < RETRY:
        return False
    date = float(src.get("date") or 0)
    if src.get("kind") == "file":
        try:
            return os.path.getmtime(src.get("location", "")) > date
        except OSError:
            return False
    return now - date >= XMLTV_INTERVAL


def due_jobs(settings, now, tried=None, dvbi=False, radio=False):
    """The guide jobs that are due, in the order they run: ("dvbi", None),
    ("radiodns", None) and ("xmltv", location), the source loaded longest
    ago first. *tried* maps a job to the time it last started in this run
    (a failed or cut-off job waits RETRY); *dvbi* / *radio* say whether
    there are DVB-I channels / radio stations."""
    tried = tried or {}
    jobs = []
    if dvbi and settings.get("dvbi_guide", True) and settings.get("dvbi_privacy_ack") and \
            _due(now, settings.get("dvbi_guide_last"), GUIDE_INTERVAL, tried.get(("dvbi", None))):
        jobs.append(("dvbi", None))
    if radio and settings.get("radiodns", True) and \
            _due(now, settings.get("radiodns_last"), GUIDE_INTERVAL,
                 tried.get(("radiodns", None))):
        jobs.append(("radiodns", None))
    if settings.get("xmltv_auto", True):
        srcs = [s for s in settings.get("xmltv_sources") or []
                if s.get("location") and
                xmltv_due(s, now, tried.get(("xmltv", s.get("location"))))]
        srcs.sort(key=lambda s: float(s.get("date") or 0))
        jobs += [("xmltv", s["location"]) for s in srcs]
    return jobs


def run_slices(steps, budget, clock):
    """Advance the iterator *steps* until *budget* seconds (by *clock()*)
    are used. True while there is more to do."""
    end = clock() + budget
    for _ in steps:
        if clock() >= end:
            return True
    return False
