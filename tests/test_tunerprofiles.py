"""Tuner profiles and the choice of a tuner (no hardware needed)."""

import ctypes

import pytest

from lindvb import tunerprofiles as tp
from lindvb.channels import Channel

SETTINGS = {"lnb_lof1": 9750000, "lnb_lof2": 10600000, "lnb_slof": 11700000,
            "adapters": [0], "frontend": 0}


def sat(name, freq, pol="h", sid=1, diseqc=-1, tsid=0):
    return Channel(name, delsys="dvb-s2", frequency=freq, polarity=pol, symbol_rate=27500,
                   sid=sid, tsid=tsid, onid=1 if tsid else 0, diseqc=diseqc, pmt_pid=100 + sid)


def cable(name, freq, sid=1):
    return Channel(name, delsys="dvb-c-a", frequency=freq, symbol_rate=6900, sid=sid,
                   pmt_pid=100 + sid)


class Cap:
    def __init__(self, channel, profile, users):
        self.channel, self.tuner, self.users = channel, profile, set(users)
        self.channels = {channel.key: channel}
        self.adapter = profile["adapter"]


def prof(adapter, systems=("dvb-s", "dvb-s2"), **kw):
    p = tp.new_profile(adapter, 0, systems=systems)
    p.update(kw)
    return p


def test_kernel_struct_sizes():
    # struct dtv_property is packed to 76 bytes on every architecture
    assert ctypes.sizeof(tp._Property) == 76
    assert tp.FE_GET_PROPERTY & 0xFFFF == 0x6F53


def test_probe_missing_frontend():
    assert tp.probe_delivery_systems(99, 0) == []


def test_supports_and_labels():
    s2 = prof(0)
    assert tp.supports(s2, "dvb-s") and tp.supports(s2, "dvb-s2")
    assert not tp.supports(s2, "dvb-c-a")
    assert tp.supports(prof(1, ("dvb-t2",)), "dvb-t")
    assert tp.supports(prof(2, ()), "dvb-c-a")              # unknown: anything
    assert tp.systems_label(["dvb-s", "dvb-s2", "dvb-c-a"]) == "DVB-S, DVB-S2, DVB-C"


def test_active_profiles_order_and_legacy():
    s = dict(SETTINGS, adapters=[2, 3], frontend=1)
    assert [(p["adapter"], p["frontend"]) for p in tp.active_profiles(s)] == [(2, 1), (3, 1)]
    s = dict(SETTINGS, tuners=[prof(0), prof(1, priority=5), prof(2, enabled=False)])
    assert [p["adapter"] for p in tp.active_profiles(s)] == [1, 0]
    filled = tp.active_profiles(dict(SETTINGS, tuners=[prof(0, ())]),
                                systems_for=lambda a, f: ["dvb-c-a"])
    assert filled[0]["systems"] == ["dvb-c-a"]


def test_systems_of_another_stick_at_the_same_adapter():
    # a DVB-C/T stick was saved as adapter 0, now a DVB-S2 stick sits there
    old = prof(0, ("dvb-c-a", "dvb-t", "dvb-t2"), use="cab")
    s = dict(SETTINGS, tuners=[old])
    now = tp.active_profiles(s, systems_for=lambda a, f: ["dvb-s", "dvb-s2"])
    assert now[0]["systems"] == ["dvb-s", "dvb-s2"]
    assert tp.supports(now[0], "dvb-s2")
    # not connected: the stored systems stay
    kept = tp.active_profiles(s, systems_for=lambda a, f: [])
    assert kept[0]["systems"] == ["dvb-c-a", "dvb-t", "dvb-t2"]
    assert tp.current_systems(old, lambda a, f: ["dvb-s2"]) == ["dvb-s2"]
    assert tp.current_systems(None, lambda a, f: ["dvb-s2"]) == []
    net = dict(old, type="satip")
    assert tp.current_systems(net, lambda a, f: ["dvb-s2"]) == ["dvb-c-a", "dvb-t", "dvb-t2"]


def test_untouched_setting_uses_every_tuner_found():
    found = [prof(0), prof(1, ("dvb-c-a",))]
    assert len(tp.active_profiles(SETTINGS, detect=lambda: found)) == 2
    chosen = dict(SETTINGS, adapters=[1])
    assert [p["adapter"] for p in tp.active_profiles(chosen, detect=lambda: found)] == [1]


def test_merge_profiles_keeps_choices():
    saved = [dict(prof(0), priority=3, group="A", name="old"), prof(5)]
    detected = [dict(prof(0), name="TBS"), prof(1, ("dvb-c-a",))]
    out = tp.merge_profiles(saved, detected)
    by = {p["adapter"]: p for p in out}
    assert by[0]["name"] == "TBS" and by[0]["priority"] == 3 and by[0]["group"] == "A"
    assert by[1]["present"] and by[1]["enabled"]
    assert not by[5]["present"]
    legacy = tp.merge_profiles([], detected, legacy_adapters=[1])
    assert [p["enabled"] for p in legacy] == [False, True]


def test_same_transponder():
    a = sat("A", 11494000, "h", 1)
    assert tp.same_transponder(a, sat("B", 11493000, "h", 2))
    assert not tp.same_transponder(a, sat("B", 11494000, "v", 2))
    assert not tp.same_transponder(a, sat("B", 11494000, "h", 2, diseqc=1))
    assert not tp.same_transponder(a, cable("C", 11494000))
    assert not tp.same_transponder(sat("A", 11494000, tsid=1), sat("B", 11494000, tsid=2))
    assert tp.same_transponder(cable("A", 330000), cable("B", 330000, 2))


def test_choose_join_share_and_type():
    s0, c1 = prof(0), prof(1, ("dvb-c-a",))
    profiles = [s0, c1]
    a = sat("A", 11494000)
    rec = Cap(a, s0, {"rec"})
    assert tp.choose(a, "live", profiles, {0: rec}, SETTINGS) == ("join", rec)
    assert tp.choose(sat("B", 11494000, sid=2), "live", profiles, {0: rec}, SETTINGS) == \
        ("share", rec)
    # an encrypted channel with its own descrambler does not share
    how = tp.choose(sat("B", 11494000, sid=2), "live", [s0, prof(2)], {0: rec}, SETTINGS,
                    can_share=False)
    assert how[0] == "tune" and how[1]["adapter"] == 2
    # a satellite channel never lands on the cable tuner
    with pytest.raises(tp.NoTuner, match="busy recording"):
        tp.choose(sat("X", 12187000), "live", profiles, {0: rec}, SETTINGS)
    how = tp.choose(cable("K", 330000), "live", profiles, {0: rec}, SETTINGS)
    assert how == ("tune", c1, None)
    with pytest.raises(tp.NoTuner, match="No tuner for DVB-C"):
        tp.choose(cable("K", 330000), "live", [s0], {}, SETTINGS)


def test_choose_preempts_live_for_recording():
    s0 = prof(0)
    live = Cap(sat("A", 11494000), s0, {"live"})
    how = tp.choose(sat("B", 12187000), "rec", [s0], {0: live}, SETTINGS)
    assert how == ("tune", s0, live)
    busy = Cap(sat("A", 11494000), s0, {"rec"})
    with pytest.raises(tp.NoTuner, match="No free tuner"):
        tp.choose(sat("B", 12187000), "rec2", [s0], {0: busy}, SETTINGS)


def test_shared_cable():
    s0, s1 = prof(0, group="lnb1"), prof(1, group="lnb1")
    rec = Cap(sat("A", 11494000, "h"), s0, {"rec"})            # low band, horizontal
    # same band and polarisation: the second tuner may tune
    how = tp.choose(sat("B", 11000000, "h"), "live", [s0, s1], {0: rec}, SETTINGS)
    assert how == ("tune", s1, None)
    # vertical or high band would change the cable for the recording
    for ch in (sat("B", 11000000, "v"), sat("B", 12187000, "h")):
        with pytest.raises(tp.NoTuner):
            tp.choose(ch, "live", [s0, s1], {0: rec}, SETTINGS)
    # without a shared cable the tuners are independent
    how = tp.choose(sat("B", 12187000, "v"), "live", [prof(0), prof(1)], {0: rec}, SETTINGS)
    assert how[0] == "tune" and how[1]["adapter"] == 1
    # a live view on the cable is stopped for a recording on the other tuner
    live = Cap(sat("A", 11494000, "h"), s0, {"live"})
    how = tp.choose(sat("B", 12187000, "v"), "rec", [s0, s1], {0: live}, SETTINGS)
    assert how[0] == "tune" and how[2] is live


def test_tuner_lnb():
    assert tp.tuner_lnb(prof(0), SETTINGS) == (9750000, 10600000, 11700000)
    assert tp.tuner_lnb(prof(0, lnb=[10750000, 10750000, 11700000]), SETTINGS)[0] == 10750000


def test_tuner_manager_shares_and_releases(monkeypatch):
    try:
        from lindvb import tuner
    except (ImportError, ValueError):
        pytest.skip("GStreamer is missing")

    class FakeCapture:
        def __init__(self, channel, adapter, frontend, settings, provider=None, tuner=None,
                     live=True):
            self.channel, self.adapter, self.frontend, self.tuner = channel, adapter, frontend, tuner
            self.channels = {channel.key: channel}
            self.users = set()
            self.destroyed = False
            self.live = live

        def set_live(self):
            self.live = True

        def add_channel(self, channel):
            self.channels[channel.key] = channel

        def start(self):
            pass

        def destroy(self):
            self.destroyed = True

    monkeypatch.setattr(tuner, "Capture", FakeCapture)
    s = dict(SETTINGS, tuners=[prof(0), prof(1, ("dvb-c-a",))])
    tm = tuner.TunerManager(s, probe=lambda a, f: [])
    a, b = sat("A", 11494000), sat("B", 11494000, sid=2)
    rec = tm.acquire(a, "rec")
    live = tm.acquire(b, "live")
    assert live is rec and set(rec.channels) == {a.key, b.key}
    k = tm.acquire(cable("K", 330000), "rec2")
    assert k.adapter == 1 and k.tuner["systems"] == ["dvb-c-a"]
    tm.release(rec, "rec")
    assert not rec.destroyed
    tm.release(rec, "live")
    assert rec.destroyed and 0 not in tm.captures


def test_analysis_takes_only_free_tuners_and_gives_way():
    s0 = prof(0)
    live = Cap(sat("A", 11494000), s0, {"live"})
    with pytest.raises(tp.NoTuner, match="analysis"):
        tp.choose(sat("B", 12187000), tp.ANALYSIS, [s0], {0: live}, SETTINGS)
    bg = Cap(sat("A", 11494000), s0, {tp.ANALYSIS})
    assert tp.choose(sat("B", 12187000), "live", [s0], {0: bg}, SETTINGS) == ("tune", s0, bg)
    # the analysis goes before the live view
    s1 = prof(1)
    how = tp.choose(sat("C", 12500000), "rec", [s0, s1],
                    {0: live, 1: Cap(sat("B", 12187000), s1, {tp.ANALYSIS})}, SETTINGS)
    assert how[1] is s1 and how[2].users == {tp.ANALYSIS}


def test_zap_on_transponder_only_for_clear_live_capture():
    from types import SimpleNamespace
    from lindvb.channels import Channel
    from lindvb.tuner import Capture
    a = Channel(name="A", delsys="DVBT2", frequency=506000000, sid=1, pmt_pid=100)
    b = Channel(name="B", delsys="DVBT2", frequency=506000000, sid=2, pmt_pid=200)
    other = Channel(name="C", delsys="DVBT2", frequency=514000000, sid=3, pmt_pid=300)
    cap = SimpleNamespace(users={"live"}, ca=None, channel=a)
    ok = lambda c: Capture.can_switch_to(cap, c)  # noqa: E731
    assert ok(b)
    assert not ok(a)                    # the same channel: nothing to do
    assert not ok(other)                # another transponder: tune
    cap.users = {"live", "rec"}
    assert not ok(b)                    # a recording shares the tuner
    cap.users = {"live"}
    cap.ca = object()
    assert not ok(b)                    # descrambling is bound to one service


def test_hbbtv_view_of_a_shared_service():
    from types import SimpleNamespace
    from lindvb.channels import Channel
    from lindvb.tuner import Capture
    rec = Channel(name="Rec", delsys="DVBT2", frequency=506000000, sid=1, pmt_pid=100)
    live = Channel(name="Live", delsys="DVBT2", frequency=506000000, sid=2, pmt_pid=200)
    added = []
    cap = SimpleNamespace(ait_monitor=object(), channels={rec.key: rec, live.key: live},
                          _views={}, add_pid=added.append)
    view = Capture.service_view(cap, live)
    assert view.ait_monitor.sid == 2 and view.ait is None
    assert Capture.service_view(cap, live) is view      # one view per channel
    view.add_pid(321)
    assert added == [321]
    Capture.drop_service_view(cap, live.key)
    assert cap._views == {}
    cap.ait_monitor = None                               # HbbTV switched off
    assert Capture.service_view(cap, live) is None


# -- the tuner list of the preferences -------------------------------------------

def test_hardware_tuners_without_hardware_shows_none():
    """No tuner connected: no made-up "Adapter 0", neither from the older
    default setting nor from a placeholder saved by an earlier version."""
    assert tp.hardware_tuners({"adapters": [0]}, []) == ([], [])
    saved = {"tuners": [tp.new_profile(0, 0)]}
    assert tp.hardware_tuners(saved, []) == ([], [])


def test_hardware_tuners_lists_every_frontend():
    """A card with four tuners and a DVB-T2 stick: five entries, in order."""
    found = [tp.new_profile(0, f, "Quad card", ["dvb-s", "dvb-s2"]) for f in range(4)]
    found.append(tp.new_profile(1, 0, "T2 stick", ["dvb-t", "dvb-t2"]))
    present, missing = tp.hardware_tuners({"adapters": [0]}, found)
    assert [(p["adapter"], p["frontend"]) for p in present] == \
        [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0)]
    assert all(p["enabled"] for p in present)
    assert missing == []


def test_hardware_tuners_keeps_known_missing_tuners_and_skips_satip():
    seen = dict(tp.new_profile(1, 0, "T2 stick", ["dvb-t2"]), label="Stick")
    net = {"type": "satip", "adapter": 1000, "frontend": 0, "host": "box"}
    s = {"tuners": [tp.new_profile(0, 0, "Card", ["dvb-s2"]), seen, net]}
    present, missing = tp.hardware_tuners(s, [tp.new_profile(0, 0, "Card", ["dvb-s2"])])
    assert [p["name"] for p in present] == ["Card"]
    assert [p["label"] for p in missing] == ["Stick"]


def test_is_placeholder():
    assert tp.is_placeholder(dict(tp.new_profile(0), present=False))
    assert not tp.is_placeholder(dict(tp.new_profile(0), present=True))
    assert not tp.is_placeholder(dict(tp.new_profile(0, systems=["dvb-s"]), present=False))
    assert not tp.is_placeholder(dict(tp.new_profile(0), label="Mine", present=False))
    assert not tp.is_placeholder(dict(tp.new_profile(0, name="TBS 6903"), present=False))


def test_no_tuner_reason(tmp_path):
    assert tp.no_tuner_reason({"SNAP_NAME": "lindvb"}, str(tmp_path)) == "snap"
    assert tp.no_tuner_reason({"SNAP_NAME": "lindvb"}, str(tmp_path / "missing")) == "driver"
    assert tp.no_tuner_reason({}, str(tmp_path / "missing")) == "driver"
    assert tp.no_tuner_reason({}, str(tmp_path)) == ""


def test_stop_ends_a_dvbsrc_that_still_waits_for_a_lock():
    # zapping away from a channel that never locks froze the window for the
    # whole tuning timeout: stop() now makes dvbsrc give up at once
    import threading
    from lindvb import tuner

    class Src:
        def __init__(self):
            self.props = {}

        def set_property(self, name, value):
            self.props[name] = value

    cap = tuner.Capture.__new__(tuner.Capture)
    cap._src, cap._tune_done = Src(), threading.Event()
    cap._end_tuning()
    assert cap._src.props == {"tuning-timeout": 1}
    cap._src, cap._tune_done = Src(), threading.Event()
    cap._tune_done.set()                    # locked (or failed) already
    cap._end_tuning()
    assert cap._src.props == {}


def test_disabled_frontends_for_the_channel_search():
    settings = {"tuners": [tp.new_profile(0, 0, enabled=True), tp.new_profile(1, 0, enabled=False),
                           tp.new_profile(2, 1, enabled=False)]}
    assert tp.disabled_frontends(settings) == {(1, 0), (2, 1)}
    assert tp.disabled_frontends({"tuners": [tp.new_profile(0)]}) == set()


# -- tuners kept by where they are connected ---------------------------------------

def _dvb(root, adapter, device, frontend=0):
    """/sys/class/dvb/dvbA.frontendF/device -> /sys/devices/<device>."""
    dev = root / "devices" / device
    dev.mkdir(parents=True, exist_ok=True)
    node = root / "class" / "dvb" / f"dvb{adapter}.frontend{frontend}"
    node.mkdir(parents=True)
    (node / "device").symlink_to(dev)


def test_frontend_ports_from_sysfs(tmp_path):
    _dvb(tmp_path, 0, "pci0000:00/0000:00:1c.0/0000:03:00.0")
    _dvb(tmp_path, 1, "pci0000:00/0000:00:1c.0/0000:03:00.0")      # the card's 2nd tuner
    _dvb(tmp_path, 2, "pci0000:00/0000:00:14.0/usb1/1-2/1-2.4:1.0")
    (tmp_path / "class" / "dvb" / "dvb0.demux0").mkdir()             # not a frontend
    assert tp.frontend_ports(str(tmp_path)) == {
        (0, 0): "pci0000:00/0000:00:1c.0/0000:03:00.0#0",
        (1, 0): "pci0000:00/0000:00:1c.0/0000:03:00.0#1",
        (2, 0): "pci0000:00/0000:00:14.0/usb/2/2.4:1.0#0"}
    assert tp.frontend_ports(str(tmp_path / "none")) == {}


A, B = "usb1/1-1/1-1:1.0#0", "usb1/1-2/1-2:1.0#0"


def test_saved_tuner_follows_its_port_after_a_restart():
    """Two tuners swapped their numbers: the one switched on stays the one
    with the antenna, at its new number."""
    saved = [dict(prof(0), port=A, enabled=False), dict(prof(1), port=B, priority=2)]
    swapped = {(0, 0): B, (1, 0): A}
    s = dict(SETTINGS, tuners=saved)
    active = tp.active_profiles(s, ports=lambda: swapped)
    assert [(p["adapter"], p["port"], p["priority"]) for p in active] == [(0, B, 2)]
    detected = [dict(prof(0), port=B, name="Stick B"), dict(prof(1), port=A, name="Stick A")]
    by = {p["port"]: p for p in tp.merge_profiles(saved, detected)}
    assert by[B]["adapter"] == 0 and by[B]["priority"] == 2 and by[B]["name"] == "Stick B"
    assert by[A]["adapter"] == 1 and not by[A]["enabled"]


def test_missing_tuner_does_not_take_anothers_number():
    saved = [dict(prof(0), port=A), dict(prof(1), port=B)]
    only_b = {(0, 0): B}
    out = tp.follow_ports(saved, only_b)
    assert [(p["adapter"], p["port"]) for p in out] == [(0, B)]
    kept = tp.follow_ports(saved, only_b, drop_missing=False)
    assert [(p["adapter"], p["port"]) for p in kept] == [(0, A), (0, B)]
    assert tp.follow_ports(saved, {}) == saved                  # no sysfs: as saved


def test_moved_stick_found_by_its_number():
    saved = [dict(prof(0), port=A, label="Mine")]
    out = tp.merge_profiles(saved, [dict(prof(0), port=B)])
    assert out[0]["present"] and out[0]["port"] == B and out[0]["label"] == "Mine"


def test_remember_ports_adds_ports_to_older_profiles():
    s = dict(SETTINGS, tuners=[dict(prof(0), enabled=False), prof(1),
                               {"type": "satip", "adapter": 1000, "frontend": 0}])
    assert tp.remember_ports(s, ports={(0, 0): A, (1, 0): B})
    assert [p.get("port") for p in s["tuners"]] == [A, B, None]
    assert s["adapters"] == [1]
    # the next start with the numbers swapped
    assert tp.remember_ports(s, ports={(0, 0): B, (1, 0): A})
    assert [(p["adapter"], p["enabled"]) for p in s["tuners"][:2]] == [(1, False), (0, True)]
    assert s["adapters"] == [0]
    assert not tp.remember_ports(s, ports={(0, 0): B, (1, 0): A})   # nothing new
    assert not tp.remember_ports(s, ports={})


def test_remember_ports_turns_the_older_adapter_list_into_profiles():
    found = [dict(prof(0), port=A), dict(prof(1), port=B)]
    s = dict(SETTINGS, adapters=[1])
    assert tp.remember_ports(s, ports={(0, 0): A, (1, 0): B}, detect=lambda: found)
    assert [(p["port"], p["enabled"]) for p in s["tuners"]] == [(A, False), (B, True)]
    assert all("present" not in p for p in s["tuners"])
    untouched = dict(SETTINGS)
    assert not tp.remember_ports(untouched, ports={(0, 0): A}, detect=lambda: found)
    assert "tuners" not in untouched


def test_usb_bus_numbers_do_not_count(tmp_path):
    """A dual card with a USB controller per tuner (Cinergy S2 PCIe Dual): the
    kernel numbered the USB buses anew at the restart, its ports stay."""
    before, after = tmp_path / "before", tmp_path / "after"
    _dvb(before, 0, "pci0000:00/0000:00:1c.5/0000:06:00.3/usb3/3-1")      # Port 2
    _dvb(before, 1, "pci0000:00/0000:00:1c.5/0000:06:00.1/usb7/7-1")      # Port 1
    _dvb(after, 0, "pci0000:00/0000:00:1c.5/0000:06:00.1/usb2/2-1")       # Port 1
    _dvb(after, 1, "pci0000:00/0000:00:1c.5/0000:06:00.3/usb3/3-1")       # Port 2
    s = dict(SETTINGS, tuners=[dict(prof(0), enabled=False), prof(1)])
    assert tp.remember_ports(s, ports=tp.frontend_ports(str(before)))
    assert tp.remember_ports(s, ports=tp.frontend_ports(str(after)))
    on = [p for p in s["tuners"] if p["enabled"]]
    assert [(p["adapter"], p["port"]) for p in on] == \
        [(0, "pci0000:00/0000:00:1c.5/0000:06:00.1/usb/1#0")]


P1 = "pci0000:00/0000:00:1c.5/0000:06:00.1/usb/1#0"
P2 = "pci0000:00/0000:00:1c.5/0000:06:00.3/usb/1#0"
TODAY = {(0, 0): P1, (1, 0): P2}          # Dual Port 1 (the antenna) is adapter 0 today


def _cinergy_saved():
    """The settings saved on a boot where Port 2 was adapter 0."""
    return dict(SETTINGS, adapters=[1], tuners=[
        dict(prof(0), name="TerraTec Cinergy S2 PCIe Dual Port 2", enabled=False),
        dict(prof(1), name="TerraTec Cinergy S2 PCIe Dual Port 1")])


def _cinergy_now():
    return [dict(prof(0), name="TerraTec Cinergy S2 PCIe Dual Port 1"),
            dict(prof(1), name="TerraTec Cinergy S2 PCIe Dual Port 2")]


def test_older_profiles_found_by_name_on_a_swapped_boot():
    """The first start with ports is on a boot with the numbers swapped: the
    tuner switched on is found by its name, not taken at its old number."""
    s = _cinergy_saved()
    assert tp.remember_ports(s, ports=TODAY, detect=_cinergy_now)
    by = {p["name"][-6:]: p for p in s["tuners"]}
    assert (by["Port 1"]["adapter"], by["Port 1"]["port"], by["Port 1"]["enabled"]) == \
        (0, P1, True)
    assert (by["Port 2"]["adapter"], by["Port 2"]["port"]) == (1, P2)
    assert s["adapters"] == [0]
    assert [p["port"] for p in tp.active_profiles(s, ports=lambda: TODAY)] == [P1]


def test_tuner_without_port_does_not_take_another_tuners_port():
    """One tuner has its port, the other none and its old number is the first
    one's now: it gets no port, and the tuner switched on stays in use."""
    s = _cinergy_saved()
    s["tuners"][1]["port"] = P1                    # saved yesterday at adapter 1
    for t in s["tuners"]:
        t["name"] = "Same card"                    # no help from the names
    assert tp.remember_ports(s, ports=TODAY)
    ports = [p.get("port") for p in s["tuners"]]
    assert ports.count(P1) == 1
    active = tp.active_profiles(s, ports=lambda: TODAY)
    assert [(p["adapter"], p["port"]) for p in active] == [(0, P1)]


def test_identical_names_fall_back_to_the_number():
    saved = [dict(prof(0), name="Stick"), dict(prof(1), name="Stick", priority=5)]
    out = tp.follow_ports(saved, {(0, 0): A, (1, 0): B}, names={(0, 0): "Stick",
                                                                (1, 0): "Stick"})
    assert [(p["adapter"], p["port"], p["priority"]) for p in out] == [(0, A, 0), (1, B, 5)]


def _manager(monkeypatch, tuners, there=None):
    """A TunerManager; *there*: the adapters plugged in (a set, default all)."""
    try:
        from lindvb import tuner
    except (ImportError, ValueError):
        pytest.skip("GStreamer is missing")
    tm = tuner.TunerManager(dict(SETTINGS, tuners=tuners), probe=lambda a, f: [])
    there = {p["adapter"] for p in tuners} if there is None else there
    monkeypatch.setattr(tm, "_connected", lambda p: p["adapter"] in there)
    return tm


def test_unreachable_while_recording(monkeypatch):
    """A recording on the only tuner leaves its transponder and every
    internet channel to the live view."""
    tm = _manager(monkeypatch, [prof(0)])
    a, b, x = sat("A", 11494000), sat("B", 11494000, sid=2), sat("X", 12187000)
    web = Channel("Web", delsys="iptv", url="https://example.invalid/live.m3u8")
    idle = tm.reach_state(tm.connected_profiles())
    assert [tm.why_unreachable(c) for c in (a, b, x, web)] == ["", "", "", ""]
    tm.captures[0] = Cap(a, prof(0), {"rec"})
    assert tm.reach_state(tm.connected_profiles()) != idle
    assert [tm.why_unreachable(c) for c in (a, b, x, web)] == ["", "", "busy", ""]
    assert tm.why_unreachable(cable("K", 330000)) == "missing"
    # the live view alone on the tuner gives it up when it switches
    tm.captures[0] = Cap(a, prof(0), {"live"})
    assert tm.why_unreachable(x) == ""
    assert tm.reach_state(tm.connected_profiles()) == idle      # zapping changes nothing
    # a second tuner takes the other transponder, while it is plugged in
    for there, why in (({0, 1}, ""), ({0}, "busy")):
        tm = _manager(monkeypatch, [prof(0), prof(1)], there)
        tm.captures[0] = Cap(a, prof(0), {"rec"})
        assert tm.why_unreachable(x) == why


@pytest.mark.parametrize("system", ["dvb-t", "dvb-t2", "dvb-c-a", "atsc", "isdb-t", "dtmb"])
def test_unreachable_on_other_frequencies(monkeypatch, system):
    t = prof(0, (system,))
    tm = _manager(monkeypatch, [t])
    one, two, other = (Channel(n, delsys=system, frequency=f, sid=sid, pmt_pid=100 + sid)
                       for n, f, sid in (("1", 506000000, 1), ("2", 506000000, 2),
                                         ("3", 538000000, 3)))
    tm.captures[0] = Cap(one, t, {"rec", "live"})
    assert [tm.why_unreachable(c) for c in (one, two, other)] == ["", "", "busy"]


def test_unreachable_without_a_connected_tuner(monkeypatch):
    there = set()
    tm = _manager(monkeypatch, [prof(0)], there)
    a = sat("A", 11494000)
    before = tm.reach_state(tm.connected_profiles())
    assert tm.why_unreachable(a) == "missing"
    there.add(0)                                    # plugged in
    assert tm.why_unreachable(a) == ""
    assert tm.reach_state(tm.connected_profiles()) != before


def test_the_connected_tuner_is_chosen(monkeypatch):
    first, second = prof(0, priority=5), prof(1)
    tm = _manager(monkeypatch, [first, second], {1})
    a = sat("A", 11494000)
    assert [p["adapter"] for p in tm._choice_profiles(a)] == [1]
    tm = _manager(monkeypatch, [first, second], set())      # none: the error comes from tuning
    assert [p["adapter"] for p in tm._choice_profiles(a)] == [0, 1]
