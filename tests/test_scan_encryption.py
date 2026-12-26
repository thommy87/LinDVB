"""Encrypted channels of a dvbv5-scan search, read from the tables it prints with -v."""

from lindvb.channels import parse_dvbv5
from lindvb.scan import EncryptionReader, is_table_line, scan_command


def _header(ts_id, table_id):
    return [f"| table_id         0x{table_id:02x}", "| section_length      120", "| one                 3",
            "| zero                0", "| syntax              1", f"| transport_stream_id {ts_id}",
            "| current_next        1", "| version             4", "| one2                3",
            "| section_number      0", "| last_section_number 0"]


def _pat(tsid, services):
    out = ["PAT", *_header(tsid, 0x00), f"|\\ {len(services) + 1} program pids",
           "|  pid 0x0010: service 0x0000"]
    out += [f"|  pid 0x{0x100 + s:04x}: service 0x{s:04x}" for s in services]
    return out


def _pmt(sid, ca_program=False, ca_stream=False):
    out = ["PMT", *_header(sid, 0x02), "|- pcr_pid          00ff", "|  reserved2           7",
           "|  descriptor length   6", "|  zero3               0", "|  reserved3          15"]
    if ca_program:
        out += ["|        0x09: conditional_access_descriptor", "|           ca_id             0x1843",
                "|           ca_pid            0x0711"]
    out += ["|\\", "|- stream 0x00ff: VIDEO H.264 (1b)", "|    descriptor length   0"]
    if ca_stream:
        out += ["|        0x09: conditional_access_descriptor", "|           ca_id             0x098c"]
    out += ["|- stream 0x0100: AUDIO MPEG (3)", "|    descriptor length   6",
            "|        0x0a: iso639_language_descriptor", "|_  2 streams"]
    return out


def _sdt(tsid, services):
    out = ["SDT", *_header(tsid, 0x42), "| network_id          1", "| reserved            255", "|\\"]
    for sid, free_ca in services:
        out += [f"|- service 0x{sid:04x}", "|   EIT schedule          1", "|   EIT present following 1",
                f"|   free CA mode          {free_ca}", "|   running status        4",
                "|   descriptor length     20", "|        0x48: service_descriptor",
                "|           service type  1"]
    out.append(f"|_  {len(services)} services")
    return out


SCAN_OUTPUT = [
    "Scanning frequency #1 11493750",
    "Lock   (0x1f) Signal= -45,00dBm C/N= 12,00dB",
    "dvb_read_sections: waiting for table ID 0x00, program ID 0x00",
    *_pat(1083, [0x2EE3, 0x2EF4, 0x6D66]),
    "Program #1 ID 0x0113, service ID 0x2ee3",
    *_pmt(0x2EE3),
    *_pmt(0x2EF4, ca_stream=True),           # CA descriptor on a stream only
    *_pmt(0x6D66),
    "NIT", "| table_id         0x40", "|        0x09: conditional_access_descriptor",
    *_sdt(1083, [(0x2EE3, 0), (0x2EF4, 0), (0x6D66, 1)]),   # 0x6D66: free_CA_mode only
    "Scanning frequency #2 12480000",
    "Lock   (0x1f) Signal= -46,00dBm C/N= 11,00dB",
    *_pat(1107, [0x2EE3, 0x0001]),           # same service id as on the first transponder
    *_pmt(0x2EE3, ca_program=True),
    *_pmt(0x0001),
    *_sdt(1107, [(0x2EE3, 1), (0x0001, 0)]),
]

# what dvbv5-scan writes: the transport id of the network's first transponder for all
CHANNEL_FILE = """
[Das Erste HD]
\tSERVICE_ID = 12003
\tNETWORK_ID = 1
\tTRANSPORT_ID = 1019
\tVIDEO_PID = 5101
\tAUDIO_PID = 5102
\tDELIVERY_SYSTEM = DVBS2
\tFREQUENCY = 11493750
\tPOLARIZATION = HORIZONTAL
\tSYMBOL_RATE = 22000000

[Pay Stream]
\tSERVICE_ID = 12020
\tNETWORK_ID = 1
\tTRANSPORT_ID = 1019
\tVIDEO_PID = 255
\tDELIVERY_SYSTEM = DVBS2
\tFREQUENCY = 11493750
\tPOLARIZATION = HORIZONTAL
\tSYMBOL_RATE = 22000000

[Pay SDT]
\tSERVICE_ID = 28006
\tNETWORK_ID = 1
\tTRANSPORT_ID = 1019
\tVIDEO_PID = 255
\tDELIVERY_SYSTEM = DVBS2
\tFREQUENCY = 11494000
\tPOLARIZATION = HORIZONTAL
\tSYMBOL_RATE = 22000000

[Pay Elsewhere]
\tSERVICE_ID = 12003
\tNETWORK_ID = 1
\tTRANSPORT_ID = 1019
\tVIDEO_PID = 255
\tDELIVERY_SYSTEM = DVBS2
\tFREQUENCY = 12480000
\tPOLARIZATION = VERTICAL
\tSYMBOL_RATE = 27500000

[Free Too]
\tSERVICE_ID = 1
\tVIDEO_PID = 255
\tDELIVERY_SYSTEM = DVBS
\tFREQUENCY = 12480000
\tPOLARIZATION = VERTICAL
\tSYMBOL_RATE = 27500000

[Unknown]
\tSERVICE_ID = 777
\tVIDEO_PID = 255
\tDELIVERY_SYSTEM = DVBS
\tFREQUENCY = 12480000
\tPOLARIZATION = VERTICAL
\tSYMBOL_RATE = 27500000
"""


def _read(lines):
    reader = EncryptionReader()
    for line in lines:
        reader.feed(line)
    return reader


def test_marks_encrypted_channels_from_sdt_and_pmt():
    chans = parse_dvbv5(CHANNEL_FILE, root="Astra")
    assert not any(c.encrypted for c in chans)      # the channel file alone tells nothing
    assert _read(SCAN_OUTPUT).apply(chans) == 3
    enc = {c.name: c.encrypted for c in chans}
    assert enc == {"Das Erste HD": False, "Pay Stream": True, "Pay SDT": True,
                   "Pay Elsewhere": True, "Free Too": False, "Unknown": False}


def test_terrestrial_frequencies_in_hertz():
    lines = ["Scanning frequency #1 474000000", *_pat(1, [0x10]), *_sdt(1, [(0x10, 1)])]
    chans = parse_dvbv5("[Pay T]\n\tSERVICE_ID = 16\n\tDELIVERY_SYSTEM = DVBT2\n"
                        "\tFREQUENCY = 474000000\n\tBANDWIDTH_HZ = 8000000\n")
    assert _read(lines).apply(chans) == 1
    assert chans[0].encrypted


def test_far_frequency_is_not_matched():
    lines = ["Scanning frequency #1 11493750", *_pat(1, [0x10]), *_sdt(1, [(0x10, 1)])]
    chans = parse_dvbv5("[Other]\n\tSERVICE_ID = 16\n\tDELIVERY_SYSTEM = DVBS2\n"
                        "\tFREQUENCY = 11597000\n\tPOLARIZATION = VERTICAL\n")
    assert _read(lines).apply(chans) == 0


def test_table_lines_stay_out_of_the_log():
    assert is_table_line("| transport_stream_id 1083")
    assert is_table_line("PMT")
    assert is_table_line("SDT")
    assert is_table_line("dvb_read_sections: waiting for table ID 0x42, program ID 0x11")
    assert is_table_line("Program #1 ID 0x0113, service ID 0x2ee3")
    assert not is_table_line("Scanning frequency #1 11493750")
    assert not is_table_line("Lock   (0x1f) Signal= -45,00dBm C/N= 12,00dB")
    assert not is_table_line("Service Das Erste HD, provider ARD: digital television")


def test_scan_prints_its_tables(monkeypatch):
    from lindvb import scan
    monkeypatch.setattr(scan.shutil, "which", lambda tool: "/usr/bin/" + tool)
    cmd = scan_command(0, 0, "in", "out")
    assert "-v" in cmd
