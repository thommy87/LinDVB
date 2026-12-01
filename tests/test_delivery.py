# SPDX-License-Identifier: GPL-2.0-or-later
"""The table of what each way of reception brings and needs (lindvb.delivery)."""

from lindvb import delivery, tunerprofiles
from lindvb.channels import Channel
from lindvb.media_info import system_label
from lindvb.tuner import dvbsrc_properties


def test_every_delivery_system_a_tuner_reports_is_known():
    for nick in tunerprofiles.DELSYS_NAMES.values():
        if nick in ("dvb-h", "atsc-mh", "isdb-c", "cmmb", "dab", "dvb-t2-lite"):
            continue
        assert delivery.info(nick).label, nick


def test_atsc_and_us_cable_use_psip_the_whole_stream_and_no_hbbtv():
    assert set(delivery.systems(guide="psip")) == {"atsc", "dvb-c-b"}
    for nick in ("atsc", "dvb-c-b"):
        d = delivery.info(nick)
        assert d.full_ts and not d.hbbtv and d.captions


def test_isdb_and_dtmb_have_no_hbbtv_dvb_has():
    assert not delivery.info("isdb-t").hbbtv and not delivery.info("isdb-s").hbbtv
    assert not delivery.info("dtmb").hbbtv
    for nick in ("dvb-s2", "dvb-c-a", "dvb-t2", "iptv"):
        assert delivery.info(nick).hbbtv


def test_an_unknown_system_behaves_like_dvb():
    d = delivery.info("something-new")
    assert d.guide == "eit" and d.hbbtv and not d.full_ts and d.label == ""


def test_families_match_the_tuner_profiles():
    for fam, systems in tunerprofiles.FAMILIES.items():
        for nick in systems:
            assert delivery.family(nick) == fam, nick


def test_labels_for_the_osd():
    assert system_label(Channel(name="x", delsys="dvb-c-b")) == "DVB-C"
    assert system_label(Channel(name="x", delsys="isdb-t")) == "ISDB-T"
    assert system_label(Channel(name="x", delsys="iptv")) == ""


def test_atsc_takes_the_whole_transport_stream():
    s = {"full_transponder": False, "ca_provider": "none", "epg_provider_freqs": [],
         "lnb_lof1": 9750000, "lnb_lof2": 10600000, "lnb_slof": 11700000}
    atsc = Channel(name="a", delsys="atsc", frequency=57000000, sid=3, pmt_pid=48, video_pid=49)
    dvb = Channel(name="d", delsys="dvb-t2", frequency=474000000, sid=3, pmt_pid=48, video_pid=49)
    assert dvbsrc_properties(atsc, s, 0, 0)["pids"] == "8192"
    assert dvbsrc_properties(dvb, s, 0, 0)["pids"] != "8192"
