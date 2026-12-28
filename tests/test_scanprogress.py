"""The cells of the channel search window: one per frequency, filled from the search log."""

from lindvb.channels import Channel
from lindvb.scanprogress import FOUND, LOCK, NONE, TODO, ScanProgress, dvbv5_mhz


def test_frequency_units_of_dvbv5():
    assert dvbv5_mhz(11538000) == 11538          # satellite: kHz
    assert dvbv5_mhz(474000000) == 474           # terrestrial / cable: Hz
    assert dvbv5_mhz(57000000) == 57             # ATSC channel 2 (VHF band I)
    assert dvbv5_mhz(21200000) == 21200          # Ka band satellite: kHz


def test_dvbv5_log_fills_the_cells():
    p = ScanProgress([("Astra 19.2°E", 3, {11538: "H"}), ("Hotbird 13.0°E", 2)])
    p.start_section("Astra 19.2°E")
    for line in ["Scanning frequency #1 11538000",
                 "       (0x00) Signal= -70.00dBm",
                 "Lock   (0x1f) Signal= -48.00dBm C/N= 12.30dB",
                 "Service ZDF HD, provider ZDFvision: digital television",
                 "Service Bayern 3, provider ARD: digital radio sound",
                 "Scanning frequency #2 11568000",
                 "       (0x00) Signal= -70.00dBm",
                 "Scanning frequency #3 11597000",
                 "Lock   (0x1f) Signal= -48.00dBm C/N= 12.30dB"]:
        p.feed(line)
    s = p.current
    assert [c.state for c in s.cells] == [FOUND, NONE, "current"]
    assert s.cells[0].label == "11538 MHz H"
    assert s.cells[0].services == [("ZDF HD", False), ("Bayern 3", True)]
    assert p.live_counts() == (1, 1)
    assert (p.searched, p.total) == (2, 5)
    p.feed("Scanning frequency #4 12188000")           # named by the network (NIT)
    p.finish()
    assert [c.state for c in s.cells] == [FOUND, NONE, LOCK, NONE]
    assert s.size == 4 and p.total == 6
    assert (s.searched, s.with_signal) == (4, 2)
    p.start_section("Hotbird 13.0°E")
    assert p.current.name == "Hotbird 13.0°E" and p.current.cells == []
    assert p.recent() == []


def test_result_of_the_list_corrects_the_cells():
    p = ScanProgress([("Cable", 3)])
    p.start_section()
    for line in ["Scanning frequency #1 346000000", "Lock   (0x1f) Signal= 60%",
                 "Scanning frequency #2 354000000", "Lock   (0x1f) Signal= 60%",
                 "Scanning frequency #3 362000000"]:
        p.feed(line)
    p.finish()
    p.apply_channels([Channel("Das Erste", frequency=346000, video_pid=1),
                      Channel("WDR 2", frequency=346000, radio=True)])
    s = p.current
    assert [c.state for c in s.cells] == [FOUND, LOCK, NONE]
    assert (s.tv, s.radio) == (1, 1)
    assert p.live_counts() == (0, 0)                   # the list is done: counted in s.tv


def test_network_search_log():
    p = ScanProgress([("Astra 19.2°E", 2)])
    for line in ["== Astra 19.2°E ==",
                 "Scanning frequency 1/2: 11538 MHz H 22000 kBd",
                 "  12 services",
                 "Scanning frequency 2/2: 11568 MHz V 22000 kBd",
                 "  no signal"]:
        p.feed(line)
    p.finish()
    assert [(c.label, c.state) for c in p.current.cells] == [("11538 MHz H", FOUND),
                                                             ("11568 MHz V", NONE)]
    assert p.fraction == 1.0


def test_nothing_started():
    p = ScanProgress([("Astra 19.2°E", 4)])
    assert p.current is None and p.fraction == 0 and p.live_counts() == (0, 0)
    assert p.sections[0].cells == [] and p.sections[0].size == 4
    assert all(c.state == TODO for c in p.sections[0].cells)


def test_service_line_with_commas_in_the_name():
    from lindvb.scanprogress import parse_service
    assert parse_service("Service Rai 1, HD, provider RAI: digital television") == ("Rai 1, HD", False)
    assert parse_service("Service WDR 2, provider ARD: advanced codec digital radio sound") == \
        ("WDR 2", True)
    assert parse_service("Lock   (0x1f) Signal= -48.00dBm") is None


def test_own_searches_report_their_channels_as_they_go():
    from lindvb.channels import Channel
    from lindvb.scanprogress import report_channels
    from lindvb.scscan import signal_text
    chans = [Channel("ZDF HD", category="ZDFvision", encrypted=False),
             Channel("Bayern 3", category="ARD", radio=True),
             Channel("Sky, Cinema", encrypted=True)]
    lines, handed = [], []
    report_channels(chans, lines.append, handed.append)
    assert handed == [chans]
    prog = ScanProgress([("Hotbird", 2, {})])
    for line in ["== Hotbird ==", "Scanning frequency 1/2: 10719 MHz V 27500 kBd",
                 signal_text({"signal_dbm": -41.5, "cnr_db": 12.25}), *lines,
                 "  3 services", "Scanning frequency 2/2: 10758 MHz V 27500 kBd"]:
        prog.feed(line)
    cell = prog.current.cells[0]
    assert cell.services == [("ZDF HD", False), ("Bayern 3", True), ("Sky, Cinema", False)]
    assert prog.live_counts() == (2, 1)
    assert signal_text({"signal_dbm": -41.5, "cnr_db": 12.25}) == \
        "  Lock: signal -41.5 dBm, C/N 12.2 dB"
    assert signal_text({"signal_rel": 0.5, "cnr_rel": 0.25}) == "  Lock: signal 50%, quality 25%"
    assert signal_text({}) == "  Lock"
    report_channels([], lines.append, handed.append)
    assert handed == [chans]


def test_transponders_the_network_announces_get_their_cells_at_once():
    prog = ScanProgress([("Hotbird", 3, {})])
    for line in ["== Hotbird ==", "Scanning frequency 1/3: 10719 MHz V 27500 kBd",
                 "  2 services", "  NIT: 4 more transponders"]:
        prog.feed(line)
    s = prog.current
    assert (s.total, s.size, prog.total) == (7, 7, 7)
    assert [c.state for c in s.cells] == [FOUND]
    for i in range(2, 9):
        prog.feed(f"Scanning frequency {i}/7: {10719 + i * 19} MHz V 27500 kBd")
        prog.feed("  no signal")
    assert s.size == 8                    # one more than announced still fits
