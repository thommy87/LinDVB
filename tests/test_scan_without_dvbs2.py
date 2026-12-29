"""The switch "Search DVB-S2 transponders": off, a search leaves out the DVB-S2
transponders, for tuners whose driver locks none (issue #378)."""

import os

from lindvb import scscan
from lindvb.scan import Transponder, TransponderList, scan_command, without_dvbs2


def test_without_dvbs2_keeps_the_dvb_s_transponders():
    tpl = TransponderList("19.2E", "sat", [
        Transponder("dvb-s2", 10714000, "h", 22000, "8psk", "3/4"),
        Transponder("dvb-s", 10743750, "h", 22000, fec="5/6"),
        Transponder("dvb-s", 11953000, "h", 27500, fec="3/4")], "/x/19.2E")
    out = without_dvbs2(tpl)
    assert [t.frequency for t in out.transponders] == [10743750, 11953000]
    assert (out.name, out.kind, out.path) == ("19.2E", "sat", "/x/19.2E")
    assert len(tpl.transponders) == 3                 # the list itself stays whole


def test_dvbv5_scan_keeps_to_the_file(monkeypatch):
    # dvbv5-scan would add the DVB-S2 transponders the NIT announces
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    cmd = scan_command(0, 0, "in.conf", "out.conf", diseqc=0, nit=True, file_only=True)
    assert "-F" in cmd and cmd[-1] == "in.conf"


class _Tuner:
    def __init__(self):
        self.dvr, self._w = os.pipe()
        self.tuned = []

    def set_pids(self, pids):
        pass

    def tune(self, uc, tp, lnb):
        self.tuned.append((tp.delsys, tp.frequency))

    def close(self):
        os.close(self.dvr)
        os.close(self._w)


class _Scan:
    """A transponder whose NIT announces one DVB-S and one DVB-S2 transponder."""
    complete = True
    nit_tps = ["announced"]

    def __init__(self, nit=False, known_nits=None):
        pass

    def wanted_pids(self):
        return set()

    def channels(self, tp, root, diseqc):
        return []


def _search(monkeypatch, dvbs2):
    monkeypatch.setattr(scscan, "TransponderScan", _Scan)
    announced = [scscan._Tp("dvb-s2", 10714000, "h", 22000),
                 scscan._Tp("dvb-s", 12187500, "h", 27500)]
    monkeypatch.setattr(scscan, "nit_additions",
                        lambda tps, tp, nit: [t for t in announced if t not in tps])
    tuner = _Tuner()
    try:
        scscan.scan(tuner, lambda: {"lock": True}, {}, None,
                    [scscan._Tp("dvb-s", 11953000, "h", 27500)], log=lambda _t: None,
                    nit=True, settle=0, read_wait=0, dvbs2=dvbs2)
    finally:
        tuner.close()
    return tuner.tuned


def test_single_cable_search_skips_announced_dvbs2(monkeypatch):
    assert _search(monkeypatch, dvbs2=False) == [("dvb-s", 11953000), ("dvb-s", 12187500)]
    assert ("dvb-s2", 10714000) in _search(monkeypatch, dvbs2=True)
