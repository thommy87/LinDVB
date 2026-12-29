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


def test_dvb_s2_gets_an_explicit_rolloff_pilot_and_modulation():
    # the NXP TDA10071 (PCTV 460e) refuses roll-off AUTO, an undefined pilot
    # and QAM_AUTO, and then never locks a DVB-S2 transponder
    from lindvb.scan import Transponder, TransponderList, write_scan_file
    text = write_scan_file(TransponderList("19.2E", "sat", [
        Transponder("dvb-s2", 10714000, "h", 22000, "8psk", "3/4"),
        Transponder("dvb-s2", 10729000, "v", 22000),
        Transponder("dvb-s", 10743750, "h", 22000, fec="5/6")]))
    s2, s2_auto, s1 = text.split("[CHANNEL]")[1:]
    assert "ROLLOFF = 35" in s2 and "PILOT = AUTO" in s2 and "MODULATION = PSK/8" in s2
    assert "MODULATION = PSK/8" in s2_auto and "ROLLOFF = 35" in s2_auto
    assert "ROLLOFF" not in s1 and "PILOT" not in s1


def test_dvbsrc_and_direct_tuning_of_dvb_s2_never_send_rolloff_auto():
    from lindvb import directtune, festats
    from lindvb.channels import Channel
    from lindvb.tuner import dvbsrc_properties
    settings = {"lnb_lof1": 9750000, "lnb_lof2": 10600000, "lnb_slof": 11700000,
                "full_transponder": True}
    s2 = Channel("A", delsys="dvb-s2", frequency=10936000, polarity="v", symbol_rate=22000,
                 sid=1)
    p = dvbsrc_properties(s2, settings, 0, 0)
    assert p["rolloff"] == "35" and p["modulation"] == "8psk"
    s1 = Channel("B", delsys="dvb-s", frequency=10744000, polarity="h", symbol_rate=22000, sid=2)
    assert "rolloff" not in dvbsrc_properties(s1, settings, 0, 0)
    props = dict(directtune.tuning_properties(s2, 1186000))
    assert props[festats.DTV_ROLLOFF] == directtune.ROLLOFF_35
    assert props[festats.DTV_MODULATION] == festats.MODULATIONS.index("8psk")


def test_status_stats_from_dvbv5_scan_lines():
    """The search meter reads what dvbv5-scan prints (issue #378)."""
    from lindvb.scan import status_stats
    st = status_stats("Lock   (0x1f) Signal= -45.00dBm C/N= 12.30dB postBER= 0")
    assert st == {"status": {"lock": True}, "signal_dbm": -45.0, "cnr_db": 12.3}
    # the reporter's Dutch locale: comma, and percentages without a scale
    st = status_stats("       (0x00) Signal= 0,00% C/N= 0,00% postBER= 0")
    assert st == {"status": {"lock": False}, "signal_rel": 0.0, "cnr_rel": 0.0}
    st = status_stats("Carrier(0x03) Signal= 76,54% C/N= 8,5dB")
    assert st["status"] == {"lock": False} and abs(st["signal_rel"] - 0.7654) < 1e-9
    assert st["cnr_db"] == 8.5
    assert status_stats("Scanning frequency #1 11494000") is None
    assert status_stats("ERROR    command MODULATION (4) not found during store") is None
    m = signal_meter(status_stats("Lock   (0x1f) Signal= -45.00dBm C/N= 12.30dB"))
    assert m["lock"] is True and m["level"][1] == "-45.0 dBm" and m["quality"][1] == "12.3 dB"


def test_lnb_choice_has_one_universal_entry():
    """Universal already searches the whole band: no second "Extended" entry
    with the same oscillators, which only confused users (issue #378)."""
    pytest = __import__("pytest")
    pytest.importorskip("gi")
    try:
        from lindvb.ui import scan as ui_scan
    except (ImportError, ValueError) as e:
        pytest.skip(f"GTK not available: {e}")
    codes = [code for _name, code in ui_scan.LNB_TYPES]
    assert codes[0] == "UNIVERSAL" and "EXTENDED" not in codes
    assert set(codes) == set(ui_scan.LNB_LOF)
    lofs = [ui_scan.LNB_LOF[c] for c in codes]
    assert len(lofs) == len(set(lofs))           # each tuner setting preselects one entry
