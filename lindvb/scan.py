# SPDX-License-Identifier: GPL-2.0-or-later
"""Transponder lists and channel search via dvbv5-scan (libdvbv5 / v4l-utils)."""

import configparser
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .channels import DVBV5_DELSYS_REV, DVBV5_MOD_REV, CABLE_QAM, decode_text, dvbviewer_sat_flags

# dvbv5 names of the polarisations (circular: LEFT is sent as 18 V, RIGHT as 13 V)
POLARIZATIONS = {"h": "HORIZONTAL", "v": "VERTICAL", "l": "LEFT", "r": "RIGHT"}

FEC_CODES = {"12": "1/2", "23": "2/3", "34": "3/4", "35": "3/5", "45": "4/5",
             "56": "5/6", "78": "7/8", "89": "8/9", "910": "9/10"}


def count_kinds(chans):
    """(TV, radio): how many of the channels *chans* are television and radio."""
    radio = sum(1 for c in chans if c.radio)
    return len(chans) - radio, radio


# Standard locations of the dtv-scan-tables package on common distributions.
SCAN_TABLE_DIRS = ["/usr/share/dvb", "/usr/share/dvbv5", "/usr/share/dvb-scan-tables",
                   "/usr/local/share/dvb"]
# lists that ship with LinDVB (the kernel's virtual tuner vidtv, for testing)
BUNDLED_TABLES = Path(__file__).with_name("scantables")


@dataclass
class Transponder:
    delsys: str
    frequency: int           # kHz
    polarity: str = ""
    symbol_rate: int = 0     # kBd
    modulation: str = "auto"
    fec: str = "auto"
    bandwidth_hz: int = 0
    label: str = ""


@dataclass
class TransponderList:
    name: str
    kind: str                # "sat", "cable", "terrestrial", "atsc", "atsc-cable"
    transponders: list
    path: str = ""


def parse_transponder_ini(path):
    """Read a DVBViewer style transponder list ([SATTYPE] + [DVB] sections)."""
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    cp.read_string(decode_text(Path(path).read_bytes()))
    name = cp.get("SATTYPE", "2", fallback=Path(path).stem)
    pos = int(cp.get("SATTYPE", "1", fallback="0") or 0)
    stem = Path(path).stem.upper()
    if stem.startswith("DVB-S") or pos < 3600:
        kind = "sat"
    elif stem.startswith("DVB-C"):
        kind = "cable"
    elif stem.startswith("ATSC"):
        # US cable (ATSC_America_Cable.ini) is QAM annex B, not 8VSB
        kind = "atsc-cable" if "CABLE" in stem else "atsc"
    else:
        kind = "terrestrial"
    # terrestrial lists of other TV systems: DVBViewer names them ISDB.ini, DTMB.ini
    if stem.startswith("ISDB") or "ISDB" in name.upper() or "ISBD" in name.upper():
        terr = "isdb-t"
    elif stem.startswith("DTMB") or "DTMB" in name.upper():
        terr = "dtmb"
    elif "T2" in stem:
        terr = "dvb-t2"
    else:
        terr = "dvb-t"
    tps = []
    for k, v in cp.items("DVB") if cp.has_section("DVB") else []:
        if k == "0":
            continue
        data, _, label = v.partition("|")
        f = [x.strip() for x in data.split(",") if x.strip()]
        if not f or not f[0].isdigit():
            continue
        freq = int(f[0])
        if kind == "sat" and len(f) >= 3:
            flags = int(f[4]) if len(f) > 4 and f[4].isdigit() else 1
            delsys, mod = dvbviewer_sat_flags(flags)
            tps.append(Transponder(delsys, freq, f[1][:1].lower(), int(f[2]), mod,
                                   FEC_CODES.get(f[3], "auto") if len(f) > 3 else "auto",
                                   label=label))
        elif kind == "cable" and len(f) >= 3:
            tps.append(Transponder("dvb-c-a", freq, "", int(f[2]),
                                   CABLE_QAM.get(int(f[1]), "auto"), label=label))
        elif kind == "terrestrial":
            bw = int(f[1]) if len(f) > 1 and f[1].isdigit() else 8
            tps.append(Transponder(terr, freq, bandwidth_hz=bw * 1000000, label=label))
        elif kind == "atsc":
            tps.append(Transponder("atsc", freq, modulation="8vsb", label=label))
        elif kind == "atsc-cable":
            tps.append(Transponder("dvb-c-b", freq, modulation="qam-256", label=label))
    return TransponderList(name, kind, tps, str(path))


def without_dvbs2(tplist):
    """*tplist* without its DVB-S2 transponders: for tuners whose driver locks
    none, where each of them costs a long wait (issue #378)."""
    return TransponderList(tplist.name, tplist.kind,
                           [t for t in tplist.transponders if t.delsys != "dvb-s2"],
                           tplist.path)


def write_scan_file(tplist, diseqc=-1):
    """Write an initial tuning file in dvbv5 format for dvbv5-scan."""
    out = []
    for t in tplist.transponders:
        out.append("[CHANNEL]")
        out.append(f"\tDELIVERY_SYSTEM = {DVBV5_DELSYS_REV.get(t.delsys, 'DVBT')}")
        if tplist.kind == "sat":
            out.append(f"\tFREQUENCY = {t.frequency}")
            out.append(f"\tPOLARIZATION = {POLARIZATIONS.get(t.polarity, 'VERTICAL')}")
        else:
            out.append(f"\tFREQUENCY = {t.frequency * 1000}")
        if t.symbol_rate:
            out.append(f"\tSYMBOL_RATE = {t.symbol_rate * 1000}")
        if t.bandwidth_hz:
            out.append(f"\tBANDWIDTH_HZ = {t.bandwidth_hz}")
        if t.delsys == "dvb-s2" and t.modulation in ("", "auto"):
            out.append(f"\tMODULATION = {DVBV5_MOD_REV['8psk']}")   # not QAM_AUTO
        elif t.modulation in DVBV5_MOD_REV:
            out.append(f"\tMODULATION = {DVBV5_MOD_REV[t.modulation]}")
        out.append(f"\tINNER_FEC = {t.fec.upper() if t.fec != 'auto' else 'AUTO'}")
        if t.delsys == "dvb-s2":
            # without these libdvbv5 sends roll-off AUTO and an undefined pilot,
            # which the NXP TDA10071 (PCTV 460e) refuses: no DVB-S2 transponder locks
            out.append("\tPILOT = AUTO")
            out.append("\tROLLOFF = 35")
        if diseqc >= 0:
            out.append(f"\tSAT_NUMBER = {diseqc}")
        out.append("")
    return "\n".join(out) + "\n"


# the symbol rates (kBd) a satellite transponder can have; DVB-S2 frontends
# take 1000 to 45000
SAT_SYMBOL_RATES = (1000, 45000)


def repair_sat_channels(channels, transponders):
    """Correct the tuning data of satellite channels found by dvbv5-scan.

    dvbv5-scan stores what the frontend reads back after the lock. Some
    drivers read back nonsense there (the NXP TDA10071 of the PCTV 460e gives
    a symbol rate of 1 825 244 kBd for a 22 000 kBd transponder), and such a
    channel can never be tuned again. A channel with a symbol rate outside
    :data:`SAT_SYMBOL_RATES` takes the symbol rate and delivery system of
    the transponder of the searched list that it was found on (same
    polarisation, the nearest frequency within half the symbol rate, at least
    5 MHz), and its modulation and FEC where the list has them. Returns the number of channels corrected.
    """
    low, high = SAT_SYMBOL_RATES
    fixed = 0
    for c in channels:
        if not c.is_sat or low <= c.symbol_rate <= high:
            continue
        near = [t for t in transponders
                if t.symbol_rate and t.polarity[:1] == c.polarity[:1]
                and abs(t.frequency - c.frequency) <= max(5000, t.symbol_rate // 2)]
        if not near:
            continue
        t = min(near, key=lambda t: abs(t.frequency - c.frequency))
        c.symbol_rate = t.symbol_rate
        c.delsys = t.delsys
        # the constellation and code rate the frontend read back stay when the
        # list does not know them
        if t.modulation not in ("", "auto"):
            c.modulation = t.modulation
        if t.fec not in ("", "auto"):
            c.fec = t.fec
        fixed += 1
    return fixed


def find_transponder_lists(extra_dirs=()):
    """Return (name, path) of transponder lists found on this system."""
    found = []
    for d in [*extra_dirs, *SCAN_TABLE_DIRS, BUNDLED_TABLES]:
        p = Path(d).expanduser()
        if not p.is_dir():
            continue
        for f in sorted(p.rglob("*")):
            if f.is_file() and not f.name.startswith("."):
                found.append((f"{f.parent.name}/{f.name}", str(f)))
    return found


def load_transponder_list(path):
    text = decode_text(Path(path).read_bytes())
    if "[SATTYPE]" in text:
        return parse_transponder_ini(path)
    # dtv-scan-tables file: already in dvbv5 or legacy format, dvbv5-scan reads it as-is
    kind = "sat" if re.search(r"DVBS|^S ", text, re.M) else "terrestrial"
    return TransponderList(Path(path).name, kind, [], str(path))


def scan_command(adapter, frontend, scan_file, out_file, lnb="UNIVERSAL",
                 diseqc=-1, nit=False, file_only=False):
    """The dvbv5-scan call. *file_only*: search only the frequencies of *scan_file*,
    not the ones the network announces on top."""
    tool = shutil.which("dvbv5-scan")
    if not tool:
        raise FileNotFoundError("dvbv5-scan not found. Install v4l-utils / dvb-tools.")
    # -v: dvbv5-scan prints the tables it reads (PAT, PMT, SDT). Its channel
    # file has no field for conditional access, so the free_CA_mode of the
    # SDT and the CA descriptors of the PMT are read from that print
    # (EncryptionReader) to mark the encrypted channels.
    cmd = [tool, "-v", "-a", str(adapter), "-f", str(frontend), "-O", "DVBV5", "-o", out_file]
    # dvbv5-scan writes "Scanning frequency #n" to stdout, which a pipe buffers until
    # the end: line buffering lets the search show its progress as it goes.
    stdbuf = shutil.which("stdbuf")
    if stdbuf:
        cmd = [stdbuf, "-oL", *cmd]
    if lnb:
        # libdvbv5's "UNIVERSAL" is the old European LNB that covers only 10.8 to
        # 11.8 and 11.6 to 12.7 GHz, so dvbv5-scan refuses the transponders below
        # 10.8 and above 12.7 GHz. "EXTENDED" is today's universal LNB with the
        # same oscillators (9750/10600 MHz, switch at 11700 MHz) and the whole
        # band of 10.7 to 12.75 GHz.
        cmd += ["-l", "EXTENDED" if lnb == "UNIVERSAL" else lnb]
    if diseqc >= 0:
        cmd += ["-S", str(diseqc)]
    if nit:
        cmd += ["-N"]
    if file_only:
        cmd += ["-F"]
    cmd.append(scan_file)
    return cmd


# the titles of the tables libdvbv5 prints in verbose mode; their lines start with "|"
TABLE_TITLES = frozenset({"PAT", "PMT", "SDT", "NIT", "VCT", "CAT", "EIT", "MGT", "TVCT", "CVCT"})
_SCANNING = re.compile(r"Scanning frequency #\d+\s+(\d+)")
_TS_ID = re.compile(r"^\|\s*transport_stream_id\s+(\d+)")
_PAT_PROGRAM = re.compile(r"^\|\s*pid 0x[0-9a-fA-F]+: service 0x([0-9a-fA-F]+)")
_SDT_SERVICE = re.compile(r"^\|-\s*service 0x([0-9a-fA-F]+)")
_FREE_CA = re.compile(r"^\|\s*free CA mode\s+(\d+)")
_SDT_NETWORK = re.compile(r"^\|\s*network_id\s+(\d+)")
_CA_DESCRIPTOR = re.compile(r"^\|\s+0x09: ")


def is_table_line(line):
    """True for a line of the tables dvbv5-scan -v prints and the section
    reader's messages: left out of the search log, which they would flood."""
    s = line.strip()
    return s.startswith("|") or s in TABLE_TITLES or s.startswith(("dvb_", "Program #"))


class EncryptionReader:
    """What the tables dvbv5-scan prints with -v tell about its channels:
    which services are encrypted, and the real ids of their transport stream.

    A service counts as encrypted when the SDT sets its free_CA_mode or its
    PMT carries a CA descriptor (tag 0x09, for the programme or a stream).
    dvbv5-scan writes the transport stream id (and network id) of the
    network's first transponder into its channel file, not the ones of the
    transponder the service is on (libdvbv5 takes them from the first entry
    of the NIT). The guide (keyed by tsid:sid) and the picons (keyed by
    sid, tsid, onid) then miss these channels, so the ids of the PAT and the
    SDT are kept too (correct_ids). Everything is kept per searched frequency
    (the one of "Scanning frequency #n F") and matched with the channels by
    frequency.
    """

    def __init__(self):
        self.freq = None             # the frequency searched now, as dvbv5-scan prints it
        self.table = None
        self.sid = None              # the PMT's programme or the SDT's service
        self.services = {}           # frequency -> {sid: encrypted}
        self.ts_ids = {}             # frequency -> transport_stream_id of its PAT (or SDT)
        self.onids = {}              # frequency -> original_network_id of its SDT

    def feed(self, line):
        s = line.strip()
        m = _SCANNING.search(s)
        if m:
            self.freq = int(m.group(1))
            self.table, self.sid = None, None
            return
        if s in TABLE_TITLES:
            self.table, self.sid = s, None
            return
        if not s.startswith("|") or self.freq is None or self.table not in ("PAT", "PMT", "SDT"):
            return
        found = self.services.setdefault(self.freq, {})
        if self.table == "PAT":
            m = _TS_ID.match(s)              # a PAT's table id extension is its transport stream
            if m:
                self.ts_ids[self.freq] = int(m.group(1))
                return
            m = _PAT_PROGRAM.match(s)
            if m and int(m.group(1), 16):
                found.setdefault(int(m.group(1), 16), False)
        elif self.table == "PMT":
            m = _TS_ID.match(s)              # a PMT's table id extension is its programme number
            if m:
                self.sid = int(m.group(1))
                found.setdefault(self.sid, False)
            elif self.sid is not None and _CA_DESCRIPTOR.match(s):
                found[self.sid] = True
        else:
            if self.sid is None:
                # the header of the SDT, before its services
                m = _TS_ID.match(s)
                if m:
                    self.ts_ids.setdefault(self.freq, int(m.group(1)))
                    return
                m = _SDT_NETWORK.match(s)
                if m:
                    self.onids[self.freq] = int(m.group(1))
                    return
            m = _SDT_SERVICE.match(s)
            if m:
                self.sid = int(m.group(1), 16)
                found.setdefault(self.sid, False)
                return
            m = _FREE_CA.match(s)
            if m and self.sid is not None and int(m.group(1)):
                found[self.sid] = True

    def _searched_frequency(self, c):
        """The searched frequency whose tables carry channel *c*, or None."""
        # dvbv5-scan prints satellite frequencies in kHz, the others in Hz
        freq = c.frequency if c.is_sat else c.frequency * 1000
        near = [(abs(f - freq), f) for f, found in self.services.items() if c.sid in found]
        if not near:
            return None
        diff, f = min(near)
        # the frontend may read back a frequency a little off the searched one
        if diff > max(5000 if c.is_sat else 5000000, freq // 200):
            return None
        return f

    def apply(self, channels):
        """Mark the encrypted ones of *channels* (parsed from dvbv5-scan's channel
        file). Returns the number of channels marked."""
        marked = 0
        for c in channels:
            f = self._searched_frequency(c)
            if f is not None and self.services[f][c.sid] and not c.encrypted:
                c.encrypted = True
                marked += 1
        return marked

    def correct_ids(self, channels):
        """Give *channels* the transport stream id (and original network id) of
        the transponder they were found on, in place of the ones of the
        network's first transponder dvbv5-scan wrote. Returns the number of
        channels changed."""
        changed = 0
        for c in channels:
            f = self._searched_frequency(c)
            if f is None:
                continue
            tsid, onid = self.ts_ids.get(f), self.onids.get(f)
            fixed = False
            if tsid is not None and c.tsid != tsid:
                c.tsid = tsid
                fixed = True
            if onid and c.onid != onid:
                c.onid = onid
                fixed = True
            changed += fixed
        return changed


_STATUS = re.compile(r"\((0x[0-9a-fA-F]+)\)")


def status_bits(line):
    """The frontend status dvbv5-scan prints on a line ("Lock   (0x1f) Signal= ..."),
    or None when the line has none. 0x00 means the tuner saw no signal at all."""
    m = _STATUS.search(line)
    return int(m.group(1), 16) if m else None


_SIGNAL = re.compile(r"Signal\s*=\s*(-?\d+(?:[.,]\d+)?)\s*(dBm|%)")
_CNR = re.compile(r"C/N\s*=\s*(-?\d+(?:[.,]\d+)?)\s*(dB|%)")
FE_HAS_LOCK = 0x10


def _number(text):
    return float(text.replace(",", "."))     # dvbv5-scan prints in the user's locale


def status_stats(line):
    """The signal figures of a status line of dvbv5-scan, in the form of
    lindvb.festats.Frontend.read() (for :func:`signal_meter`), or None.

    "Lock   (0x1f) Signal= -45.00dBm C/N= 12.30dB postBER= 0" gives
    {"status": {"lock": True}, "signal_dbm": -45.0, "cnr_db": 12.3}; drivers
    without a scale give percentages ("Signal= 76,54%": signal_rel 0.7654).
    The search reads these instead of asking the frontend itself, which
    would wait for the driver's tuning and slow it down (issue #378)."""
    bits = status_bits(line)
    if bits is None or "Signal" not in line:
        return None
    out = {"status": {"lock": bool(bits & FE_HAS_LOCK)}}
    m = _SIGNAL.search(line)
    if m:
        v = _number(m.group(1))
        if m.group(2) == "dBm":
            out["signal_dbm"] = v
        else:
            out["signal_rel"] = v / 100
    m = _CNR.search(line)
    if m:
        v = _number(m.group(1))
        if m.group(2) == "dB":
            out["cnr_db"] = v
        else:
            out["cnr_rel"] = v / 100
    return out


def find_adapters():
    """List DVB adapters as (adapter, frontend, name) using sysfs/devfs."""
    res = []
    for fe in sorted(Path("/dev/dvb").glob("adapter*/frontend*")):
        a = int(fe.parent.name[7:])
        f = int(fe.name[8:])
        from .tunernames import card_name
        name = card_name(a, f)
        if not name and is_virtual_adapter(a, f):
            name = "Virtual tuner (vidtv)"
        res.append((a, f, name or f"Adapter {a}"))
    return res


def is_virtual_adapter(adapter, frontend=0, sysfs="/sys"):
    """True for the kernel's virtual DVB driver vidtv (a test tuner, no hardware).

    The frontend's device is the vidtv platform device itself on older kernels
    (.../platform/vidtv), and the bridge's I2C adapter below it on newer ones
    (.../platform/vidtv.0/i2c-0), so the whole device path is checked.
    """
    dev = Path(sysfs) / f"class/dvb/dvb{adapter}.frontend{frontend}/device"
    for link in (dev, dev / "driver"):
        try:
            if any("vidtv" in part for part in link.resolve().parts[-3:]):
                return True
        except OSError:
            pass
    try:
        return "vidtv" in (dev / "modalias").read_text()
    except OSError:
        return False


def signal_meter(stats):
    """What the search shows of the signal: {"lock": bool or None,
    "level": (fraction, text) or None, "quality": (fraction, text) or None}.

    *stats* is either lindvb.festats.Frontend.read() (signal_dbm / signal_rel,
    cnr_db / cnr_rel, status) or a SAT>IP status (signal, snr 0..65535, lock).
    """
    stats = stats or {}
    out = {"lock": None, "level": None, "quality": None}
    status = stats.get("status")
    if status is not None:
        out["lock"] = bool(status.get("lock"))
    elif "lock" in stats:
        out["lock"] = bool(stats["lock"])

    def clamp(v):
        return max(0.0, min(1.0, v))
    if stats.get("signal_dbm") is not None:          # -90 dBm (none) .. -20 dBm (strong)
        dbm = stats["signal_dbm"]
        out["level"] = (clamp((dbm + 90) / 70), f"{dbm:.1f} dBm")
    elif stats.get("signal_rel") is not None:
        r = clamp(stats["signal_rel"])
        out["level"] = (r, f"{round(r * 100)} %")
    elif stats.get("signal") is not None:
        r = clamp(stats["signal"] / 65535)
        out["level"] = (r, f"{round(r * 100)} %")
    if stats.get("cnr_db") is not None:              # 15 dB C/N counts as excellent
        cnr = stats["cnr_db"]
        out["quality"] = (clamp(cnr / 15), f"{cnr:.1f} dB")
    elif stats.get("cnr_rel") is not None:
        r = clamp(stats["cnr_rel"])
        out["quality"] = (r, f"{round(r * 100)} %")
    elif stats.get("snr") is not None:
        r = clamp(stats["snr"] / 65535)
        out["quality"] = (r, f"{round(r * 100)} %")
    return out
