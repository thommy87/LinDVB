# SPDX-License-Identifier: GPL-2.0-or-later
"""What the channel search window shows while it searches: one cell per
frequency of the satellite (or the cable / terrestrial list) being searched,
coloured by what the tuner found there, and the progress of the whole search.

The cells are filled from the log lines of the search: those of dvbv5-scan
("Scanning frequency #3 11538000", "Lock   (0x1f) ...", "Service ZDF HD,
provider ZDFvision: digital television") and those of LinDVB's own searches
of single-cable tuners, SAT>IP servers and HDHomeRun devices ("Scanning
frequency 3/98: 11538 MHz H ...", "  no signal", "  12 services"). When a
list has been searched, the channels read from its result correct the cells
(:meth:`ScanProgress.apply_channels`), in case a log line was missed.
"""

import re
from dataclasses import dataclass, field

from .scan import status_bits

TODO, CURRENT, FOUND, LOCK, NONE = "todo", "current", "found", "lock", "none"

_DVBV5 = re.compile(r"Scanning frequency #\d+\s+(\d+)")
_NET = re.compile(r"Scanning frequency \d+/\d+:\s*([\d.]+)\s*MHz\s*([HVLR])?")
_SERVICES = re.compile(r"^\s+(\d+) services$")
_NIT = re.compile(r"^\s+NIT: (\d+) more transponders$")   # lindvb.scscan
_FAILED = ("no signal", "tuning failed")
LOCK_BIT = 0x10


def parse_service(line):
    """(name, radio) of a "Service ZDF HD, provider ZDFvision: digital television"
    line of dvbv5-scan, or None."""
    s = line.strip()
    if not s.startswith("Service ") or ", provider " not in s:
        return None
    name, rest = s[8:].rsplit(", provider ", 1)
    _provider, _sep, kind = rest.partition(": ")
    return name.strip(), "radio" in kind.lower()


def service_line(c):
    """The line LinDVB's own searches log for channel *c*, in the form of
    dvbv5-scan (parse_service reads it)."""
    kind = "digital radio sound" if c.radio else "digital television"
    return f"Service {c.name}, provider {c.category or '-'}: {kind}"


def report_channels(chans, log, on_channels=None):
    """What LinDVB's own searches (scscan, satip, hdhomerun) tell about the
    channels of one transponder while they search: a service line each in the
    log, and the channels to *on_channels(chans)* (the counts of the channel
    search window)."""
    for c in chans:
        log(service_line(c))
    if on_channels is not None and chans:
        on_channels(list(chans))


def dvbv5_mhz(value):
    """MHz of a frequency dvbv5-scan prints: Hz for cable and terrestrial (from
    about 45 MHz, VHF band I), kHz for satellite (up to about 22 GHz, Ka band;
    the intermediate frequency of the LNB is never printed)."""
    return value / 1e6 if value >= 30_000_000 else value / 1e3


@dataclass
class Cell:
    mhz: float = 0.0
    pol: str = ""
    state: str = TODO
    services: list = field(default_factory=list)    # (name, radio)
    locked: bool = False

    @property
    def label(self):
        mhz = f"{self.mhz:.3f}".rstrip("0").rstrip(".")
        return f"{mhz} MHz {self.pol}".strip()


@dataclass
class Section:
    """One list searched: a satellite position, or the cable / terrestrial list."""
    name: str
    total: int
    cells: list = field(default_factory=list)
    pols: dict = field(default_factory=dict)        # MHz (rounded) -> polarisation letter
    tv: int = 0
    radio: int = 0
    done_searching: bool = False

    @property
    def searched(self):
        return sum(1 for c in self.cells if c.state not in (TODO, CURRENT))

    @property
    def with_signal(self):
        return sum(1 for c in self.cells if c.state in (FOUND, LOCK))

    @property
    def size(self):
        """Cells to draw: the frequencies of the list, more when the network
        named others (NIT)."""
        return max(self.total, len(self.cells))


class ScanProgress:
    def __init__(self, sections=()):
        """*sections*: (name, number of frequencies[, {MHz: polarisation}]) per list,
        in the order they are searched."""
        self.sections = [Section(s[0], int(s[1]), pols=dict(s[2]) if len(s) > 2 else {})
                         for s in sections]
        self.index = -1

    # -- what is shown ----------------------------------------------------------

    @property
    def current(self):
        if 0 <= self.index < len(self.sections):
            return self.sections[self.index]
        return None

    @property
    def total(self):
        return sum(s.size for s in self.sections)

    @property
    def searched(self):
        return sum(s.searched for s in self.sections)

    @property
    def fraction(self):
        return min(1.0, self.searched / self.total) if self.total else 0.0

    def live_counts(self):
        """(TV, radio) of the services seen in the log of the list being searched."""
        s = self.current
        if s is None or s.done_searching:
            return 0, 0
        radio = sum(1 for c in s.cells for _n, r in c.services if r)
        return sum(len(c.services) for c in s.cells) - radio, radio

    def recent(self, limit=6):
        """The last searched cells of the current list, newest first."""
        s = self.current
        if s is None:
            return []
        done = [c for c in s.cells if c.state not in (TODO, CURRENT)]
        return done[::-1][:limit]

    # -- feeding ----------------------------------------------------------------

    def start_section(self, name=None):
        """The next list is searched (or the one named *name*)."""
        self._finish_cell()
        if name is not None:
            for i, s in enumerate(self.sections):
                if s.name == name and i > self.index:
                    self.index = i
                    return self.current
        self.index = min(self.index + 1, len(self.sections) - 1) if self.sections else -1
        if self.current is None:
            self.sections.append(Section(name or "", 0))
            self.index = len(self.sections) - 1
        return self.current

    def feed(self, line):
        """One log line of the search. True when the cells changed."""
        if line.startswith("== ") and line.rstrip().endswith(" =="):
            self.start_section(line.strip()[3:-3])
            return True
        m = _DVBV5.search(line)
        if m:
            self._new_cell(dvbv5_mhz(int(m.group(1))), "")
            return True
        m = _NET.search(line)
        if m:
            self._new_cell(float(m.group(1)), m.group(2) or "")
            return True
        m = _NIT.match(line)
        if m and self.current is not None:
            # the network announced transponders the list lacks: they get
            # their (grey) cells at the end right away
            self.current.total = self.current.size + int(m.group(1))
            return True
        cell = self._cell()
        if cell is None:
            return False
        bits = status_bits(line)
        if bits is not None:
            if bits & LOCK_BIT and not cell.locked:
                cell.locked = True
                return True
            return False
        service = parse_service(line)
        if service:
            cell.locked = True
            cell.services.append(service)
            return True
        m = _SERVICES.match(line)
        if m:
            cell.locked = True
            cell.state = FOUND if int(m.group(1)) else LOCK
            return True
        if line.strip() in _FAILED or line.strip().startswith(_FAILED):
            cell.locked = False
            cell.state = NONE
            return True
        return False

    def finish(self):
        """The search of the current list ended."""
        self._finish_cell()
        if self.current is not None:
            self.current.done_searching = True

    def apply_channels(self, chans):
        """The channels read from the result of the current list: they set the
        counts of the list and the state of the cells they were found on."""
        s = self.current
        if s is None:
            return
        s.tv = sum(1 for c in chans if not c.radio)
        s.radio = len(chans) - s.tv
        by_cell = {}
        for c in chans:
            mhz = c.frequency / 1000
            cell = min(s.cells, key=lambda x: abs(x.mhz - mhz), default=None)
            if cell is not None and abs(cell.mhz - mhz) <= max(2.0, mhz * 0.0005):
                by_cell.setdefault(id(cell), (cell, []))[1].append((c.name, c.radio))
        for cell, services in by_cell.values():
            cell.services, cell.locked, cell.state = services, True, FOUND
        for cell in s.cells:
            if cell.state == FOUND and id(cell) not in by_cell and not cell.services:
                cell.state = LOCK

    # -- inside -----------------------------------------------------------------

    def _cell(self):
        s = self.current
        if s is None or not s.cells or s.cells[-1].state != CURRENT:
            return None
        return s.cells[-1]

    def _new_cell(self, mhz, pol):
        self._finish_cell()
        s = self.current or self.start_section()
        pol = pol or s.pols.get(round(mhz), "")
        s.cells.append(Cell(mhz=mhz, pol=pol, state=CURRENT))

    def _finish_cell(self):
        cell = self._cell()
        if cell is None:
            return
        if cell.services:
            cell.state = FOUND
        else:
            cell.state = LOCK if cell.locked else NONE
