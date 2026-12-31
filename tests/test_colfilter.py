# SPDX-License-Identifier: GPL-2.0-or-later
"""The column filters of the channel editor (lindvb.colfilter)."""

from lindvb.colfilter import number_matches, row_matches, text_matches


def test_text():
    assert text_matches("", "Das Erste HD")
    assert text_matches("erste", "Das Erste HD")
    assert not text_matches("zdf", "Das Erste HD")
    assert text_matches("zdf|erste", "Das Erste HD")
    assert text_matches("=dvb-s", "DVB-S") and not text_matches("=dvb-s", "dvb-s2")
    assert text_matches("dvb-s", "dvb-s2")
    assert text_matches("!hd", "Radio Bremen") and not text_matches("!hd", "arte HD")
    assert text_matches("=", "") and not text_matches("=", "News")
    assert text_matches("!=", "News") and not text_matches("!=", "")
    assert text_matches("!", "anything")


def test_numbers():
    assert number_matches("", None) and number_matches("", 7)
    assert number_matches("5", 5) and not number_matches("5", 15)
    assert number_matches("100-199", 150) and not number_matches("100-199", 200)
    assert number_matches("199-100", 100)
    assert number_matches(">850", 851) and not number_matches(">850", 850)
    assert number_matches(">=850", 850) and number_matches("<=10", 10)
    assert number_matches("<10", 9) and not number_matches("<10", None)
    assert number_matches("1-9, 850-999", 900) and not number_matches("1-9, 850-999", 20)
    assert number_matches("!1-9", 20) and not number_matches("!1-9", 3)
    assert number_matches("1x", None) is False


def test_row():
    row = {"#": 12, "name": "Sky Sport 1", "root": "Astra 19.2°E", "category": "",
           "delsys": "dvb-s2"}
    assert row_matches({}, row)
    assert row_matches({"name": "sky", "#": "10-20", "category": "  "}, row)
    assert not row_matches({"name": "sky", "delsys": "=dvb-s"}, row)
    assert row_matches({"category": "="}, row)
