"""Tests for the channel list a broadcast network sends in its NIT (lindvb.netinfo, no GTK)."""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb import netinfo  # noqa: E402
from lindvb.epgsources import mpeg_crc  # noqa: E402


def desc(tag, body):
    return bytes([tag, len(body)]) + body


def pds(value):
    return desc(0x5F, value.to_bytes(4, "big"))


def lcn_body(entries, bits=10):
    out = b""
    for sid, visible, lcn in entries:
        out += sid.to_bytes(2, "big") + ((0x8000 if visible else 0) | (lcn & ((1 << bits) - 1)) |
                                          (0x7C00 if bits == 10 else 0)).to_bytes(2, "big")
    return out


def nit(nid, ts_loops, network_desc=b"", table=0x40, version=1, section=0):
    loop = b""
    for tsid, onid, d in ts_loops:
        loop += tsid.to_bytes(2, "big") + onid.to_bytes(2, "big") + \
            (0xF000 | len(d)).to_bytes(2, "big") + d
    body = nid.to_bytes(2, "big") + bytes([0xC1 | (version << 1), section, 0]) + \
        (0xF000 | len(network_desc)).to_bytes(2, "big") + network_desc + \
        (0xF000 | len(loop)).to_bytes(2, "big") + loop
    head = bytes([table, 0xF0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF])
    data = head + body
    return data + mpeg_crc(data).to_bytes(4, "big")


def chan(key, onid, tsid, sid, frequency=0):
    return SimpleNamespace(key=key, onid=onid, tsid=tsid, sid=sid, frequency=frequency,
                           lcn=0, visible=True, selectable=True)


def test_eacem_lcn_and_visibility():
    info = netinfo.NetInfo()
    sec = nit(0x3001, [(1, 0x217C, pds(0x28) + desc(0x83, lcn_body([(101, True, 1), (102, False, 999)])))])
    assert info.feed(sec)
    assert not info.feed(sec)            # same version: nothing new
    table = netinfo.numbers(info)
    assert table["8572:1:101"].lcn == 1 and table["8572:1:101"].visible
    assert table["8572:1:102"].lcn == 999 and not table["8572:1:102"].visible


def test_lcn_without_specifier_and_bad_crc():
    info = netinfo.NetInfo()
    sec = bytearray(nit(1, [(5, 9, desc(0x83, lcn_body([(7, True, 4)])))]))
    assert info.feed(bytes(sec))
    assert netinfo.numbers(info)["9:5:7"].lcn == 4
    sec[-1] ^= 0xFF
    other = netinfo.NetInfo()
    assert not other.feed(bytes(sec))


def test_lcn_under_unknown_specifier_is_ignored():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, pds(0x02) + desc(0x83, lcn_body([(7, True, 4)])))]))
    assert netinfo.numbers(info) == {}


def test_nordig_v1_takes_14_bits():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, pds(0x29) + desc(0x83, lcn_body([(7, True, 1200)], bits=14)))]))
    assert netinfo.numbers(info)["9:5:7"].lcn == 1200


def test_nordig_v2_lists():
    def lst(list_id, name, country, entries):
        e = lcn_body(entries)
        n = name.encode()
        return bytes([list_id, len(n)]) + n + country.encode() + bytes([len(e)]) + e

    body = lst(1, "Norge", "NOR", [(7, True, 1), (8, True, 2)]) + \
        lst(2, "Oslo", "NOR", [(7, True, 3), (8, True, 1)])
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, pds(0x29) + desc(0x87, body))]))
    assert info.lists() == [(1, "1", "Norge", "NOR"), (1, "2", "Oslo", "NOR")]
    first = netinfo.numbers(info)
    assert (first["9:5:7"].lcn, first["9:5:8"].lcn) == (1, 2)
    oslo = netinfo.numbers(info, lists={"1": "2"})
    assert (oslo["9:5:7"].lcn, oslo["9:5:8"].lcn) == (3, 1)


def test_hd_simulcast_and_service_attribute():
    d = pds(0x233A) + desc(0x83, lcn_body([(10, True, 1), (11, True, 101)])) + \
        desc(0x88, lcn_body([(11, True, 1)])) + \
        desc(0x86, (12).to_bytes(2, "big") + bytes([0x01]) +      # visible, not by number
             (13).to_bytes(2, "big") + bytes([0x02])) + \
        desc(0x83, lcn_body([(12, True, 70), (13, True, 71)]))
    info = netinfo.NetInfo()
    info.feed(nit(0x3005, [(0x1000, 0x233A, d)]))
    table = netinfo.numbers(info)
    assert table["9018:4096:11"].lcn == 1 and table["9018:4096:11"].hd
    assert not table["9018:4096:12"].selectable and table["9018:4096:12"].visible
    assert table["9018:4096:13"].selectable and not table["9018:4096:13"].visible
    # the SD copy loses number 1 to the HD copy and moves to the overflow
    sd, hd = chan("sd", 0x233A, 0x1000, 10), chan("hd", 0x233A, 0x1000, 11)
    conflicts = netinfo.assign([sd, hd], table, lambda c: "terr")
    assert hd.lcn == 1 and sd.lcn == netinfo.OVERFLOW
    assert conflicts[0][1] == 1 and conflicts[0][2] is hd


def test_target_regions_choose_the_regional_variant():
    def region(country, *codes):
        depth = len(codes) if len(codes) < 3 else 3
        b = bytes([0xF8 | depth]) + bytes(codes[:2])
        if depth == 3:
            b += codes[2].to_bytes(2, "big")
        return desc(0x7F, bytes([0x09]) + country.encode() + b)

    names = desc(0x7F, bytes([0x0A]) + b"GBReng" +
                 bytes([(1 << 6) | 5]) + b"Wales" + bytes([1]) +
                 bytes([(1 << 6) | 8]) + b"Scotland" + bytes([2]))
    wales = pds(0x233A) + desc(0x83, lcn_body([(1, True, 1)])) + region("GBR", 1)
    scot = pds(0x233A) + desc(0x83, lcn_body([(2, True, 1)])) + region("GBR", 2)
    info = netinfo.NetInfo()
    info.feed(nit(0x3005, [(0x1001, 0x233A, wales), (0x1002, 0x233A, scot)], names))
    assert ("GBR:1:2:0:0", "Scotland") in info.regions()
    a, b = chan("w", 0x233A, 0x1001, 1), chan("s", 0x233A, 0x1002, 2)
    netinfo.assign([a, b], netinfo.numbers(info, region="GBR:1:2:0:0"), lambda c: "terr")
    assert (a.lcn, b.lcn) == (netinfo.OVERFLOW, 1)


def test_conflicts_by_signal_and_by_choice():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, desc(0x83, lcn_body([(1, True, 10)]))),
                      (6, 9, desc(0x83, lcn_body([(2, True, 10)])))]))
    table = netinfo.numbers(info)
    a, b = chan("a", 9, 5, 1, 482000), chan("b", 9, 6, 2, 506000)
    netinfo.assign([a, b], table, lambda c: "terr", quality={482000: 12.0, 506000: 25.0})
    assert (a.lcn, b.lcn) == (netinfo.OVERFLOW, 10)
    netinfo.assign([a, b], table, lambda c: "terr", quality={482000: 12.0, 506000: 25.0},
                   overrides={"a": 10})
    assert (a.lcn, b.lcn) == (10, netinfo.OVERFLOW)


def test_numbers_count_per_group():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, desc(0x83, lcn_body([(1, True, 1)]))),
                      (6, 8, desc(0x83, lcn_body([(2, True, 1)])))]))
    a, b = chan("a", 9, 5, 1), chan("b", 8, 6, 2)
    other = chan("c", 1, 1, 1)
    other.lcn = 33
    groups = {"a": "terr", "b": "cable", "c": "terr"}
    conflicts = netinfo.assign([a, b, other], netinfo.numbers(info), lambda c: groups[c.key])
    assert (a.lcn, b.lcn, other.lcn) == (1, 1, 33) and conflicts == []


def test_lookup_without_original_network_id():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, desc(0x83, lcn_body([(1, True, 3)])))]))
    c = chan("x", 0, 5, 1)
    assert netinfo.lookup(netinfo.numbers(info), c).lcn == 3


def test_storage_round_trip():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, pds(0x233A) + desc(0x83, lcn_body([(1, True, 3)])) +
                       desc(0x88, lcn_body([(1, True, 1)])))],
                  desc(0x40, b"Freeview")))
    again = netinfo.NetInfo.from_dict(info.to_dict())
    assert again.networks[1].name == "Freeview"
    assert netinfo.numbers(again)["9:5:1"].lcn == 1
    assert not again.feed(nit(1, [], table=0x40, version=1))      # version known
    assert again.covers(9, 5) and not again.covers(9, 6)


def test_apply_keeps_typed_numbers_and_follows_the_sources():
    info = netinfo.NetInfo()
    info.feed(nit(1, [(5, 9, desc(0x83, lcn_body([(1, True, 4)])))]))

    def dvb(key, tsid, sid, delsys):
        c = chan(key, 9, tsid, sid)
        c.delsys, c.dvbi_id, c.tvh_server, c.is_iptv = delsys, "", "", False
        return c

    tv = dvb("tv", 5, 1, "dvb-t2")
    gone = dvb("gone", 5, 2, "dvb-t2")         # on a numbered stream, no longer numbered
    gone.lcn = 7
    typed = dvb("typed", 77, 1, "dvb-t")       # on a stream no NIT names: typed by hand
    typed.lcn = 12
    netinfo.apply([tv, gone, typed], info, {"lcn_sources": ["ter"]})
    assert (tv.lcn, gone.lcn, typed.lcn) == (4, 0, 12)
    # antenna numbers switched off: the network's numbers go, the typed one stays
    netinfo.apply([tv, gone, typed], info, {"lcn_sources": []})
    assert (tv.lcn, typed.lcn) == (0, 12)


def test_channel_numbers_count_per_source():
    from lindvb.channels import Channel, number_order
    sat = Channel(name="Sat", delsys="dvb-s2", lcn=1)
    ter = Channel(name="Ter", delsys="dvb-t2", lcn=1)
    ter2 = Channel(name="Ter2", delsys="dvb-t2", lcn=3)
    plain = Channel(name="Plain", delsys="dvb-c-a")
    order = number_order([sat, plain, ter2, ter])
    assert [(c.name, n) for c, n in order] == [("Ter", 1), ("Ter2", 3), ("Sat", 1), ("Plain", 4)]
    assert [n for _c, n in number_order([sat, ter], manual=True)] == [1, 2]
