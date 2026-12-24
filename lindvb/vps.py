# SPDX-License-Identifier: GPL-2.0-or-later
"""Recordings that follow the broadcaster's own start and end signal
(VPS/PDC, "accurate recording").

Analogue TV had VPS (line 16) and PDC (teletext packet 8/30) for this. DVB
carries the same thing in the EIT present/following table of the transport
stream that is tuned (table 0x4E, EN 300 468 5.2.4):

* section 0 is the programme that runs now, section 1 the next one;
* each event has a ``running_status`` (1 not running, 2 starts in a few
  seconds, 3 pausing, 4 running), which the broadcaster switches when the
  programme really starts and ends;
* a PDC descriptor (0x69) can name the programme's PIL, the start time it was
  announced with (EN 300 231), so it is found again when it runs late.

A timer with ``vps`` set keeps its usual start (with lead time) and gives the
end to :class:`VpsTracker`: the recording stops shortly after the programme
ended by the signal (before the timer's end only for programmes with a PDC
descriptor), and goes on past the end while the programme still runs or has not
started yet (a match that ran over, a postponed film), up to a limit. Without
a usable signal (no present/following table, running status 0, signal lost)
the timer ends as usual.

No GTK in here, so it can be tested on its own.
"""

import threading
import time
import zlib
from dataclasses import dataclass

from .epgsources import bcd, crc_ok, dvb_text, mjd_utc, pick_language

PF_ACTUAL = 0x4E
PDC_DESCRIPTOR = 0x69
SHORT_EVENT = 0x4D

NOT_RUNNING, STARTS_SOON, PAUSING, RUNNING = 1, 2, 3, 4

GRACE = 30            # s recorded after the signal said the programme ended
STALE = 90            # s without a present/following section: the signal is lost
MAX_EXTEND = 4 * 3600  # s a recording goes on past the timer's end at most
MATCH_WINDOW = 3 * 3600  # s a programme found by its title may have moved


@dataclass(frozen=True)
class PfEvent:
    event_id: int
    start: int            # unix time, 0 when undefined
    duration: int
    running: int          # running_status
    pil: int = 0          # PDC programme identification label, 0: none
    title: str = ""


def pil_from_time(t):
    """The PIL (EN 300 231 8.2.1) of a local start time: day, month, hour and
    minute in 5, 4, 5 and 6 bits."""
    lt = time.localtime(t)
    return (lt.tm_mday << 15) | (lt.tm_mon << 11) | (lt.tm_hour << 6) | lt.tm_min


def parse_pf_section(section, language=""):
    """(service_id, section_number, [PfEvent]) of a raw EIT present/following
    section of the actual transport stream, or None. The CRC is not checked
    here (see :class:`PresentFollowing`)."""
    if len(section) < 18 or section[0] != PF_ACTUAL or not section[1] & 0x80:
        return None
    length = ((section[1] & 0x0F) << 8) | section[2]
    end = 3 + length - 4
    if end > len(section):
        return None
    sid = (section[3] << 8) | section[4]
    number = section[6]
    pos, events = 14, []
    while pos + 12 <= end:
        event_id = (section[pos] << 8) | section[pos + 1]
        mjd = (section[pos + 2] << 8) | section[pos + 3]
        start = mjd_utc(mjd, *section[pos + 4:pos + 7]) \
            if section[pos + 2:pos + 7] != b"\xff" * 5 else 0
        dur = bcd(section[pos + 7]) * 3600 + bcd(section[pos + 8]) * 60 + bcd(section[pos + 9])
        running = section[pos + 10] >> 5
        dlen = ((section[pos + 10] & 0x0F) << 8) | section[pos + 11]
        dpos, dend = pos + 12, min(pos + 12 + dlen, end)
        pos = dend
        pil, titles = 0, []
        while dpos + 2 <= dend:
            tag, ln = section[dpos], section[dpos + 1]
            body = section[dpos + 2:dpos + 2 + ln]
            dpos += 2 + ln
            if tag == PDC_DESCRIPTOR and len(body) >= 3:
                pil = ((body[0] & 0x0F) << 16) | (body[1] << 8) | body[2]
            elif tag == SHORT_EVENT and len(body) >= 5:
                n = body[3]
                titles.append((body[:3].decode("latin-1"), dvb_text(body[4:4 + n])))
        events.append(PfEvent(event_id, start, dur, running, pil,
                              pick_language(titles, language) or ""))
    return sid, number, events


class PresentFollowing:
    """The present and following programme of each service of a capture,
    from its EIT (PID 0x12). Fed from the streaming thread (by
    lindvb.epgsources.EITCollector, ``on_pf``), read from the main loop."""

    def __init__(self, language=""):
        self.language = language
        self._lock = threading.Lock()
        self._crc = {}           # (sid, section number) -> zlib.crc32 of the last section
        self._now = {}           # sid -> [present, following] (PfEvent or None)
        self._seen = {}          # sid -> monotonic time of the last section

    def feed_section(self, section):
        if len(section) < 18 or section[0] != PF_ACTUAL:
            return
        sid, number = (section[3] << 8) | section[4], section[6]
        if number > 1:
            return
        sig = zlib.crc32(section)
        with self._lock:
            self._seen[sid] = time.monotonic()
            if self._crc.get((sid, number)) == sig:
                return
        if not crc_ok(section):
            return
        try:
            res = parse_pf_section(section, self.language)
        except (IndexError, ValueError, TypeError, OverflowError):
            return
        if res is None:
            return
        with self._lock:
            self._crc[(sid, number)] = sig
            slot = self._now.setdefault(sid, [None, None])
            slot[number] = res[2][0] if res[2] else None

    def get(self, sid, max_age=STALE):
        """(present, following) of service *sid*, or None when no section
        came for *max_age* seconds."""
        with self._lock:
            seen = self._seen.get(sid)
            if seen is None or time.monotonic() - seen > max_age:
                return None
            slot = self._now.get(sid)
            return tuple(slot) if slot else (None, None)


def _plain(title):
    return " ".join((title or "").casefold().split())


class VpsTracker:
    """Decides when a timer recording with VPS/PDC ends.

    *event_id*, *title* and *start* name the programme (the timer's EPG
    event). ``update()`` returns True while the recording should go on, False
    when it should stop, None when it has no signal to go by (the timer's own
    end applies).

    Many channels only move their present/following table by the clock, with
    running status 4 on whatever should be on: cutting the follow time off
    there would lose the end of a programme that runs late. So a recording
    ends *before* the timer's end only when the programme carries a PDC
    descriptor, which the broadcasters with a real signal send.
    """

    def __init__(self, start, end, title="", event_id=0, rec_end=None,
                 grace=GRACE, max_extend=MAX_EXTEND):
        self.start, self.end = start, end
        self.rec_end = end if rec_end is None else rec_end
        self.title = _plain(title)
        self.event_id = event_id
        self.pil = pil_from_time(start)
        self.grace, self.max_extend = grace, max_extend
        self.locked = 0                # event id of the programme once found
        self.has_pil = False           # it carries a PDC descriptor
        self.seen_running = False      # it ran (by the signal)
        self.ended_at = None           # when the signal said it ended
        self.state = "waiting"         # for the log

    def matches(self, ev):
        """*ev* is the timer's programme. The title always has to agree at
        first: event ids are used again, and a special programme can take
        the start time (and the slot) of the one that is postponed."""
        if ev is None:
            return False
        if self.locked and ev.event_id == self.locked:
            return True
        if not self.title or _plain(ev.title) != self.title:
            return False
        moved = abs(ev.start - self.start) if ev.start else 0
        if self.locked:
            return moved < 60           # the same one under a new event id
        if (self.event_id and ev.event_id == self.event_id) or ev.pil == self.pil:
            return moved <= MATCH_WINDOW
        # by the title alone only near the programme's own time: the episode
        # before or after with the same title is not this one
        return moved <= min(MATCH_WINDOW, max(60, (self.end - self.start) // 2))

    def _found(self, ev):
        if not self.matches(ev):
            return False
        self.locked = ev.event_id
        self.has_pil = self.has_pil or bool(ev.pil)
        return True

    def update(self, pf, now=None):
        now = time.time() if now is None else now
        if now >= self.rec_end + self.max_extend:
            self.state = "limit"
            return False
        if pf is None:
            # no present/following now: only a programme seen ending is over
            return self._ending(now) if self.ended_at is not None else None
        present, following = pf
        if self._found(present):
            if present.running in (RUNNING, PAUSING, STARTS_SOON):
                self.seen_running = self.seen_running or present.running != STARTS_SOON
                return self._going_on("pausing" if present.running == PAUSING else "running")
            if present.running == NOT_RUNNING:
                return self._ending(now) if self.seen_running else self._delayed(now)
            return None                 # status undefined: no signal
        if self._found(following) and present is not None and present.running:
            # still to come, or interrupted (news in the middle of a film)
            return self._going_on("interrupted") if self.seen_running else self._delayed(now)
        if self.seen_running and present is not None:
            return self._ending(now)    # the next programme is on air
        return None

    def _going_on(self, state):
        self.ended_at, self.state = None, state
        return True

    def _delayed(self, now):
        self.state = "delayed"
        return True if now >= self.end else None

    def _ending(self, now):
        if self.ended_at is None:
            self.ended_at = now
        self.state = "ended"
        if now - self.ended_at < self.grace:
            return True
        return False if self.has_pil or now >= self.rec_end else None
