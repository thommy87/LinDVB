# SPDX-License-Identifier: GPL-2.0-or-later
"""Channel search on a single-cable (Unicable / JESS) tuner.

dvbv5-scan cannot drive these setups, so LinDVB tunes each transponder itself
(lindvb.directtune), reads PAT, SDT and the PMTs from the DVR device and
builds the channels from them.
"""

import errno
import os
import time

from . import fdwait
from .scanprogress import report_channels
from .ca import SectionAssembler, ts_pid
from .channels import Channel, SAT_SYSTEMS, parse_dvbv5
from .tsanalysis import parse_pat, parse_pmt_full, parse_sdt, section_header

PAT_PID, NIT_PID, SDT_PID = 0x00, 0x10, 0x11
RADIO_TYPES = {0x02, 0x07, 0x0A}
TS = 188


class TransponderScan:
    """Collects PAT, SDT (actual) and the PMTs of one transponder from TS packets,
    and with *nit* the satellite transponders of the NIT (actual)."""

    def __init__(self, nit=False, known_nits=None):
        self.asm = {PAT_PID: SectionAssembler(), SDT_PID: SectionAssembler(),
                    NIT_PID: SectionAssembler()}
        self.nit = nit
        # (network_id, version) of the NITs read whole on earlier transponders:
        # the search does not wait for those again
        self.known_nits = set() if known_nits is None else known_nits
        self._nit_id = None
        self.nit_tps = []            # parse_nit_transponders of every section
        self._nit_sections = set()
        self.tsid = 0
        self.onid = 0
        self.pat = None              # {sid: pmt_pid}
        self.sdt = {}
        self._sdt_sections = {}      # section number -> parsed
        self._sdt_last = None
        self.pmts = {}               # sid -> parse_pmt_full
        self.nid = 0                 # network id from the NIT actual

    def wanted_pids(self):
        # the NIT always, for the network id of the channels; its transponders
        # are only followed with *nit*
        pids = {PAT_PID, SDT_PID, NIT_PID}
        if self.pat:
            pids |= {p for s, p in self.pat.items() if s}
        return pids

    def feed(self, data):
        """Feed TS bytes. Returns True when the PMT PIDs became known (filters change)."""
        new_pids = False
        for off in range(0, len(data) - TS + 1, TS):
            pkt = data[off:off + TS]
            if pkt[0] != 0x47:
                continue
            pid = ts_pid(pkt)
            asm = self.asm.get(pid)
            if asm is None:
                continue
            for sec in asm.feed(pkt):
                if sec and self._section(pid, sec):
                    new_pids = True
        return new_pids

    def _section(self, pid, sec):
        tid = sec[0]
        if pid == PAT_PID and tid == 0x00 and self.pat is None:
            self.tsid = section_header(sec)[1]
            self.pat = parse_pat(sec)
            for sid, pmt_pid in self.pat.items():
                if sid and pmt_pid not in self.asm:
                    self.asm[pmt_pid] = SectionAssembler()
            return True
        if pid == SDT_PID and tid == 0x42:
            _tid, ext, _v, num, last = section_header(sec)
            if len(sec) > 9:
                self.onid = (sec[8] << 8) | sec[9]
            self._sdt_sections[num] = parse_sdt(sec)
            self._sdt_last = last
            self.sdt = {}
            for part in self._sdt_sections.values():
                self.sdt.update(part)
        elif pid == NIT_PID and tid == 0x40:
            _tid, ext, ver, num, last = section_header(sec)
            self.nid = ext
            if not self.nit:
                return False
            if self._nit_id != (ext, ver):
                self._nit_id = (ext, ver)
                self._nit_sections = set()
            if num not in self._nit_sections:
                self._nit_sections.add(num)
                self.nit_tps += parse_nit_transponders(sec)
                if len(self._nit_sections) > last:
                    self.known_nits.add(self._nit_id)
        elif tid == 0x02 and self.pat:
            pmt = parse_pmt_full(sec)
            if self.pat.get(pmt["sid"]) == pid:
                self.pmts[pmt["sid"]] = pmt
        return False

    @property
    def complete(self):
        if self.pat is None or self._sdt_last is None:
            return False
        if len(self._sdt_sections) <= self._sdt_last:
            return False
        if self.nit and not (self._nit_id in self.known_nits or self.known_nits
                             and self._nit_id is None):
            return False
        return all(sid in self.pmts for sid in self.pat if sid)

    def channels(self, tp, root="", diseqc=-1):
        """Channels of the services found, with the tuning data of transponder *tp*."""
        out = []
        for sid, pmt_pid in sorted(self.pat.items() if self.pat else ()):
            if not sid:
                continue
            info = self.sdt.get(sid, {})
            pmt = self.pmts.get(sid)
            c = Channel(info.get("name") or f"Service {sid}", delsys=tp.delsys, root=root,
                        category=info.get("provider", ""), frequency=tp.frequency,
                        polarity=tp.polarity, symbol_rate=tp.symbol_rate,
                        modulation=tp.modulation, fec=tp.fec, stream_id=tp.stream_id,
                        diseqc=diseqc, sid=sid, tsid=self.tsid, onid=self.onid, nid=self.nid,
                        pmt_pid=pmt_pid, encrypted=bool(info.get("scrambled")),
                        service_type=info.get("type", 0))
            if pmt:
                c.pcr_pid = pmt["pcr_pid"]
                c.encrypted = c.encrypted or bool(pmt["ca"])
                for pid, d in pmt["streams"]:
                    kind = d.get("kind")
                    if kind == "video" and not c.video_pid:
                        c.video_pid = pid
                    elif kind == "audio":
                        c.audio_pids.append(pid)
                    elif kind == "teletext" and not c.teletext_pid:
                        c.teletext_pid = pid
                    elif kind == "subtitle":
                        c.subtitle_pids.append(pid)
                    elif d.get("ait"):
                        c.ait_pid = c.ait_pid or pid
                    else:
                        c.data_pids.append(pid)
                    if d.get("ca"):
                        c.encrypted = True
            c.radio = info.get("type") in RADIO_TYPES or (pmt is not None and not c.video_pid
                                                         and bool(c.audio_pids))
            if pmt is None and not info:
                continue
            out.append(c)
        return out


def _bcd(data):
    return int("".join(f"{b:02x}" for b in data))


_NIT_FEC = {1: "1/2", 2: "2/3", 3: "3/4", 4: "5/6", 5: "7/8", 6: "8/9", 7: "3/5", 8: "4/5",
            9: "9/10"}


def parse_nit_transponders(sec):
    """The satellite delivery descriptors (0x43) of a NIT section: a list of
    dicts with frequency (kHz), polarity, symbol_rate (kBd), delsys,
    modulation, fec and position (orbital position in 0.1 degrees, west
    negative)."""
    out = []
    try:
        end = 3 + (((sec[1] & 0x0F) << 8) | sec[2]) - 4      # without the CRC
        i = 10 + (((sec[8] & 0x0F) << 8) | sec[9])
        loop_end = min(end, i + 2 + (((sec[i] & 0x0F) << 8) | sec[i + 1]))
        i += 2
        while i + 6 <= loop_end:
            dl = ((sec[i + 4] & 0x0F) << 8) | sec[i + 5]
            j, dend = i + 6, min(i + 6 + dl, loop_end)
            while j + 2 <= dend:
                tag, ln = sec[j], sec[j + 1]
                body = sec[j + 2:j + 2 + ln]
                if tag == 0x43 and len(body) >= 11:
                    s2 = bool(body[6] & 0x04)
                    pos = _bcd(body[4:6])
                    out.append({
                        "frequency": _bcd(body[0:4]) * 10,
                        "position": pos if body[6] & 0x80 else -pos,
                        "polarity": "hvlr"[(body[6] >> 5) & 3],
                        "delsys": "dvb-s2" if s2 else "dvb-s",
                        "modulation": {1: "qpsk", 2: "8psk", 3: "16apsk"}.get(body[6] & 3,
                                                                              "auto"),
                        "symbol_rate": _bcd(body[7:10] + bytes([body[10] & 0xF0])) // 100,
                        "fec": _NIT_FEC.get(body[10] & 0x0F, "auto"),
                    })
                j += 2 + ln
            i += 6 + dl
    except (IndexError, ValueError):
        pass
    return out


def _same_tp(a, freq, pol):
    return a.polarity[:1] == pol[:1] and abs(a.frequency - freq) <= max(2000, a.symbol_rate // 4)


def nit_additions(tps, tuned, nit_tps):
    """The transponders of *nit_tps* (parse_nit_transponders) that *tps* lacks,
    as _Tp. Only those of the orbital position of the tuned transponder
    *tuned* (or of the position most of them have, when *tuned* is not in the
    NIT), since a NIT may also list transponders of other satellites."""
    if not nit_tps:
        return []
    own = [t["position"] for t in nit_tps if _same_tp(tuned, t["frequency"], t["polarity"])]
    if own:
        pos = own[0]
    else:
        counts = {}
        for t in nit_tps:
            counts[t["position"]] = counts.get(t["position"], 0) + 1
        pos = max(counts, key=counts.get)
    new = []
    for t in nit_tps:
        if t["position"] != pos or not t["frequency"] or not t["symbol_rate"]:
            continue
        # a circular entry on a satellite of linear ones: the LNB takes L as H
        pol = {"l": "h", "r": "v"}.get(t["polarity"], t["polarity"])
        if any(_same_tp(x, t["frequency"], pol) for x in [*tps, *new]):
            continue
        new.append(_Tp(t["delsys"], t["frequency"], pol, t["symbol_rate"],
                       t["modulation"], t["fec"]))
    return new


class _Tp:
    """A transponder to search: the tuning fields of a Channel."""

    def __init__(self, delsys, frequency, polarity, symbol_rate, modulation="auto", fec="auto",
                 stream_id=-1):
        self.delsys, self.frequency, self.polarity = delsys, frequency, (polarity or "h").lower()
        self.symbol_rate, self.modulation, self.fec = symbol_rate, modulation, fec
        self.stream_id = stream_id
        self.diseqc = -1
        self.is_sat = delsys in SAT_SYSTEMS


def transponders(tplist):
    """The satellite transponders of a transponder list (lindvb.scan.TransponderList)."""
    out, seen = [], set()
    if tplist.transponders:
        src = [_Tp(t.delsys, t.frequency, t.polarity, t.symbol_rate, t.modulation, t.fec)
               for t in tplist.transponders]
    else:
        try:
            with open(tplist.path, encoding="utf-8", errors="replace") as f:
                chans = parse_dvbv5(f.read())
        except OSError:
            chans = []
        src = [_Tp(c.delsys, c.frequency, c.polarity, c.symbol_rate, c.modulation, c.fec,
                   c.stream_id) for c in chans]
    for t in src:
        key = (t.frequency // 1000, t.polarity, t.stream_id)
        if t.is_sat and key not in seen:
            seen.add(key)
            out.append(t)
    return out


def _drain(fd):
    """Throw away what the DVR device still holds of the previous transponder."""
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)          # poll() reports a DVR without filters readable
    try:
        for _ in range(1000):
            try:
                if not os.read(fd, TS * 348):
                    return
            except OSError as e:
                if e.errno in (errno.EOVERFLOW, errno.EINTR):
                    continue
                return
    finally:
        os.set_blocking(fd, blocking)


def signal_text(stats):
    """The log line of the signal of a locked transponder, from the statistics
    of lindvb.festats.Frontend.read."""
    parts = []
    if stats.get("signal_dbm") is not None:
        parts.append(f"signal {stats['signal_dbm']:.1f} dBm")
    elif stats.get("signal_rel") is not None:
        parts.append(f"signal {stats['signal_rel'] * 100:.0f}%")
    if stats.get("cnr_db") is not None:
        parts.append(f"C/N {stats['cnr_db']:.1f} dB")
    elif stats.get("cnr_rel") is not None:
        parts.append(f"quality {stats['cnr_rel'] * 100:.0f}%")
    return "  Lock" + (": " + ", ".join(parts) if parts else "")


def scan(tuner, frontend_status, uc, lnb, tps, diseqc=-1, root="", log=print,
         cancelled=lambda: False, lock_wait=3.0, read_wait=8.0, nit=False, settle=0.3,
         on_channels=None, frontend_stats=None):
    """Search *tps* on the open lindvb.directtune.DirectTuner *tuner*.

    *frontend_status()* gives the frontend status dict (lindvb.festats),
    *frontend_stats()* (optional) its statistics, for the signal of each
    transponder in the log.
    With *nit* the transponders of the NIT that the list lacks are searched
    too (the list *tps* grows). *on_channels(chans)* gets the channels of
    each transponder as soon as they are read. Returns the channels found.
    """
    # read the DVR device without blocking: a blocking read only returns once
    # the whole chunk is there, and with the few PIDs of a search (PAT, SDT,
    # NIT, the PMTs: a dozen packets a second) that took longer than
    # *read_wait*, so the PMTs never came
    blocking = os.get_blocking(tuner.dvr)
    os.set_blocking(tuner.dvr, False)
    try:
        return _scan(tuner, frontend_status, uc, lnb, tps, diseqc, root, log, cancelled,
                     lock_wait, read_wait, nit, settle, on_channels, frontend_stats)
    finally:
        if tuner.dvr is not None:
            os.set_blocking(tuner.dvr, blocking)


def _scan(tuner, frontend_status, uc, lnb, tps, diseqc, root, log, cancelled, lock_wait,
          read_wait, nit, settle, on_channels, frontend_stats):
    found = []
    known_nits = set()
    tps = list(tps)
    i = 0
    while i < len(tps):
        tp = tps[i]
        i += 1
        if cancelled():
            break
        tp.diseqc = diseqc
        log(f"Scanning frequency {i}/{len(tps)}: {tp.frequency // 1000} MHz "
            f"{tp.polarity.upper()} {tp.symbol_rate} kBd")
        locked = False
        # no PID filter while tuning, and nothing left in the DVR device: else
        # the PAT of the previous transponder is read and its services are
        # stored with this frequency
        tuner.set_pids([])
        _drain(tuner.dvr)
        for attempt in range(2):
            try:
                tuner.tune(uc, tp, lnb)
            except (OSError, ValueError) as e:
                log(f"  tuning failed: {getattr(e, 'strerror', None) or e}")
                break
            # the demodulator may report the lock of the previous transponder
            # for a moment
            time.sleep(settle)
            end = time.monotonic() + lock_wait
            while time.monotonic() < end and not cancelled():
                if (frontend_status() or {}).get("lock"):
                    locked = True
                    break
                time.sleep(0.1)
            if locked:
                break
        if not locked:
            log("  no signal")
            continue
        if frontend_stats is not None:
            log(signal_text(frontend_stats() or {}))
        ts = TransponderScan(nit=nit, known_nits=known_nits)
        _drain(tuner.dvr)
        tuner.set_pids(sorted(ts.wanted_pids()))
        end = time.monotonic() + read_wait
        while time.monotonic() < end and not ts.complete and not cancelled():
            try:
                ready = fdwait.readable([tuner.dvr], 0.2)
                data = os.read(tuner.dvr, TS * 348) if ready else b""
            except OSError as e:
                if e.errno in (errno.EOVERFLOW, errno.EAGAIN, errno.EINTR):
                    continue
                raise
            if data and ts.feed(data):
                tuner.set_pids(sorted(ts.wanted_pids()))
        chans = ts.channels(tp, root, diseqc)
        report_channels(chans, log, on_channels)
        log(f"  {len(chans)} services")
        found += chans
        if nit:
            new = nit_additions(tps, tp, ts.nit_tps)
            if new:
                tps += new
                log(f"  NIT: {len(new)} more transponders")
    tuner.set_pids([])
    return found
