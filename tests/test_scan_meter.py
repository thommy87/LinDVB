"""The signal meter of the channel search."""

from lindvb.scan import signal_meter


def test_nothing_known():
    assert signal_meter({}) == {"lock": None, "level": None, "quality": None}
    assert signal_meter(None) == {"lock": None, "level": None, "quality": None}


def test_dvb_api_decibels():
    m = signal_meter({"signal_dbm": -55.0, "cnr_db": 12.0, "status": {"lock": True}})
    assert m["lock"] is True
    assert m["level"] == (0.5, "-55.0 dBm")
    assert m["quality"] == (0.8, "12.0 dB")


def test_dvb_api_relative_and_clamped():
    m = signal_meter({"signal_rel": 0.75, "cnr_rel": 1.2, "status": {"lock": False}})
    assert m["lock"] is False
    assert m["level"] == (0.75, "75 %")
    assert m["quality"] == (1.0, "100 %")
    assert signal_meter({"signal_dbm": -120.0})["level"] == (0.0, "-120.0 dBm")
    assert signal_meter({"cnr_db": 30.0})["quality"] == (1.0, "30.0 dB")


def test_satip_status():
    m = signal_meter({"signal": 65535, "lock": True, "snr": 0})
    assert m == {"lock": True, "level": (1.0, "100 %"), "quality": (0.0, "0 %")}


def test_status_bits():
    from lindvb.scan import status_bits
    assert status_bits("       (0x00)") == 0
    assert status_bits("       (0x00) Signal= 0,00dBm") == 0
    assert status_bits("Lock   (0x1f) Signal= -45,00dBm C/N= 30,00dB") == 0x1f
    assert status_bits("Scanning frequency #1 474000000") is None


def test_universal_lnb_covers_the_whole_ku_band(monkeypatch):
    # libdvbv5's UNIVERSAL stops at 10.8 / 12.7 GHz; EXTENDED is today's universal LNB
    from lindvb import scan
    monkeypatch.setattr(scan.shutil, "which", lambda tool: "/usr/bin/" + tool)
    cmd = scan.scan_command(0, 0, "in", "out", lnb="UNIVERSAL")
    assert cmd[cmd.index("-l") + 1] == "EXTENDED"
    cmd = scan.scan_command(0, 0, "in", "out", lnb="L10750")
    assert cmd[cmd.index("-l") + 1] == "L10750"


def test_repair_sat_channels_takes_the_symbol_rate_of_the_list():
    from lindvb.channels import Channel
    from lindvb.scan import Transponder, repair_sat_channels
    tps = [Transponder("dvb-s2", 10936000, "v", 22000, "8psk", "2/3"),
           Transponder("dvb-s", 10964000, "h", 22000, "qpsk", "5/6")]
    # what the PCTV 460e (TDA10071) reads back after the lock
    bad = Channel("LALIGA", delsys="dvb-s", frequency=10936003, polarity="v",
                  symbol_rate=1825244, sid=30769)
    good = Channel("Other", delsys="dvb-s", frequency=10964000, polarity="h",
                   symbol_rate=22000, fec="5/6", sid=1)
    lost = Channel("Elsewhere", delsys="dvb-s", frequency=11500000, polarity="v",
                   symbol_rate=1825244, sid=2)
    assert repair_sat_channels([bad, good, lost], tps) == 1
    assert (bad.symbol_rate, bad.delsys, bad.modulation, bad.fec) == (22000, "dvb-s2", "8psk", "2/3")
    assert bad.frequency == 10936003
    assert good.symbol_rate == 22000 and good.fec == "5/6"
    assert lost.symbol_rate == 1825244          # no transponder of the list there
