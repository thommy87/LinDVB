from lindvb import scscan


def _sat_desc(freq_bcd, pos_bcd, east, pol, s2, mod, sr_bcd, fec):
    flags = (0x80 if east else 0) | (pol << 5) | (0x04 if s2 else 0) | mod
    sr = bytes.fromhex(sr_bcd)                      # 7 digits + the FEC nibble
    return bytes([0x43, 11]) + bytes.fromhex(freq_bcd) + bytes.fromhex(pos_bcd) + \
        bytes([flags]) + sr[:3] + bytes([(sr[3] & 0xF0) | fec])


def _nit(entries, network_id=318, version=1, num=0, last=0):
    loop = b""
    for tsid, desc in entries:
        loop += tsid.to_bytes(2, "big") + (318).to_bytes(2, "big") + \
            (0xF000 | len(desc)).to_bytes(2, "big") + desc
    body = network_id.to_bytes(2, "big") + bytes([0xC1 | version << 1, num, last]) + \
        (0xF000).to_bytes(2, "big") + (0xF000 | len(loop)).to_bytes(2, "big") + loop
    length = len(body) + 4
    return bytes([0x40, 0xF0 | length >> 8, length & 0xFF]) + body + b"\0\0\0\0"


HOTBIRD = _nit([
    (12200, _sat_desc("01104200", "0130", True, 0, False, 1, "02750000", 3)),   # 11042 H
    (5200, _sat_desc("01176600", "0130", True, 1, True, 2, "02999900", 4)),     # 11766 V
    (1, _sat_desc("01149400", "0192", True, 0, True, 1, "02200000", 2)),        # Astra
])


def test_parse_nit_transponders():
    tps = scscan.parse_nit_transponders(HOTBIRD)
    assert tps[0] == {"frequency": 11042000, "position": 130, "polarity": "h",
                      "delsys": "dvb-s", "modulation": "qpsk", "symbol_rate": 27500,
                      "fec": "3/4"}
    assert tps[1]["frequency"] == 11766000 and tps[1]["polarity"] == "v"
    assert tps[1]["delsys"] == "dvb-s2" and tps[1]["modulation"] == "8psk"
    assert tps[1]["symbol_rate"] == 29999 and tps[1]["fec"] == "5/6"
    assert tps[2]["position"] == 192
    assert scscan.parse_nit_transponders(HOTBIRD[:20]) == []


def test_nit_additions_keep_the_tuned_satellite_and_skip_known():
    tuned = scscan._Tp("dvb-s", 11042000, "h", 27500)
    listed = [tuned, scscan._Tp("dvb-s2", 11765000, "v", 29900)]
    nit = scscan.parse_nit_transponders(HOTBIRD)
    assert scscan.nit_additions(listed, tuned, nit) == []
    new = scscan.nit_additions([tuned], tuned, nit)
    assert [(t.frequency, t.polarity, t.symbol_rate, t.modulation) for t in new] == \
        [(11766000, "v", 29999, "8psk")]


def test_transponder_scan_waits_for_a_whole_nit_once():
    known = set()
    ts = scscan.TransponderScan(nit=True, known_nits=known)
    assert scscan.NIT_PID in ts.wanted_pids()
    ts._section(scscan.NIT_PID, _nit([], num=0, last=1))
    assert not known
    ts._section(scscan.NIT_PID, _nit([], num=1, last=1))
    assert known == {(318, 1)}
    later = scscan.TransponderScan(nit=True, known_nits=known)
    later.pat, later._sdt_last, later._sdt_sections = {}, 0, {0: {}}
    assert later.complete
    assert not scscan.TransponderScan().nit
