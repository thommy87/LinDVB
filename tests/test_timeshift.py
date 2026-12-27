# SPDX-License-Identifier: GPL-2.0-or-later
import os
import time

from lindvb import timeshift
from lindvb.timeshift import MB


def settings(tmp_path, **kw):
    s = {"timeshift_dir": str(tmp_path / "ts"), "timeshift_max_mb": 4096,
         "timeshift_ram_mb": 1024, "timeshift_mode": "disk", "timeshift_profile": "custom"}
    s.update(kw)
    return s


def test_unknown_mode_is_disk(tmp_path):
    assert timeshift.mode(settings(tmp_path, timeshift_mode="nonsense")) == "disk"
    assert timeshift.mode({}) == "disk"


def test_disk_plan_uses_the_set_size(tmp_path):
    p = timeshift.plan(settings(tmp_path), _free=100_000)
    assert p.full and p.dir == tmp_path / "ts"
    assert p.size_mb == 4096 and p.note == ""


def test_disk_plan_keeps_a_reserve_on_a_full_disk(tmp_path):
    p = timeshift.plan(settings(tmp_path), _free=3000)
    assert p.full and p.size_mb <= 3000 - timeshift.DISK_RESERVE_MB
    assert p.note


def test_disk_without_room_falls_back_to_the_small_buffer(tmp_path):
    p = timeshift.plan(settings(tmp_path), _free=1000)
    assert not p.full and p.note


def test_off_is_a_small_buffer(tmp_path):
    p = timeshift.plan(settings(tmp_path, timeshift_mode="off"))
    assert not p.full
    assert p.size_mb == timeshift.SMALL_SEGMENTS * timeshift.SMALL_SEGMENT_BYTES // MB


def test_ram_plan_is_capped_by_half_the_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    s = settings(tmp_path, timeshift_mode="ram", timeshift_ram_mb=12000)
    p = timeshift.plan(s, _mem=(16000, 15000))
    assert p.full and p.dir == tmp_path / "shm" and p.size_mb <= 8000


def test_ram_plan_follows_available_memory(tmp_path, monkeypatch):
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    s = settings(tmp_path, timeshift_mode="ram", timeshift_ram_mb=4096)
    p = timeshift.plan(s, _mem=(16000, 3000))
    assert p.full and p.size_mb <= 3000 - timeshift.RAM_RESERVE_MB and p.note
    p = timeshift.plan(s, _mem=(16000, 1100))
    assert not p.full and p.note


def test_ram_recording_only_gets_the_small_buffer(tmp_path, monkeypatch):
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    s = settings(tmp_path, timeshift_mode="ram")
    assert not timeshift.plan(s, live=False, _mem=(16000, 15000)).full
    assert timeshift.plan(s, live=True, _mem=(16000, 15000)).full


def test_cleanup_removes_only_stale_segment_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(timeshift, "ram_dir", lambda: None)
    s = settings(tmp_path)
    base = tmp_path / "ts"
    stale = base / "a0-abc123"
    fresh = base / "a1-def456"
    foreign = base / "a2-zzz999"
    for d in (stale, fresh, foreign):
        d.mkdir(parents=True)
        (d / "seg00000.ts").write_bytes(b"x")
    (foreign / "holiday.jpg").write_bytes(b"x")
    old = time.time() - 2 * timeshift.STALE_SECONDS
    for d in (stale, foreign):
        for f in d.iterdir():
            os.utime(f, (old, old))
    removed = timeshift.cleanup_stale(s, _others=[])
    assert removed == [(stale, 1)]
    assert fresh.exists() and foreign.exists()


def _dead_pid():
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def test_cleanup_removes_a_buffer_whose_owner_is_gone(tmp_path, monkeypatch):
    """A LinDVB killed at logout or shutdown leaves gigabytes behind; the next
    start removes them at once, not only after STALE_SECONDS."""
    monkeypatch.setattr(timeshift, "ram_dir", lambda: None)
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(timeshift, "_in_flatpak", lambda: False)
    s = settings(tmp_path)
    base = tmp_path / "ts"
    dead = base / f"a0-p{_dead_pid()}-abc123"
    alive = base / f"a1-p{os.getppid()}-def456"      # another running LinDVB
    just_now = base / f"a2-p{_dead_pid()}-ghi789"    # its owner only just gone
    for d in (dead, alive, just_now):
        d.mkdir(parents=True)
        (d / "seg00000.ts").write_bytes(b"x" * 188)
    old = time.time() - 2 * timeshift.DEAD_OWNER_SECONDS
    for d in (dead, alive):
        for f in d.iterdir():
            os.utime(f, (old, old))
    removed = timeshift.cleanup_stale(s, _others=[])
    assert removed == [(dead, 188)]
    assert alive.exists() and just_now.exists()


def test_cleanup_in_flatpak_goes_by_time_only(tmp_path, monkeypatch):
    monkeypatch.setattr(timeshift, "ram_dir", lambda: None)
    monkeypatch.setattr(timeshift, "_in_flatpak", lambda: True)
    s = settings(tmp_path)
    d = tmp_path / "ts" / f"a0-p{_dead_pid()}-abc123"
    d.mkdir(parents=True)
    (d / "seg00000.ts").write_bytes(b"x")
    old = time.time() - 2 * timeshift.DEAD_OWNER_SECONDS
    os.utime(d / "seg00000.ts", (old, old))
    assert timeshift.cleanup_stale(s, _others=[]) == []


def test_cleanup_finds_buffers_of_the_other_packages(tmp_path, monkeypatch):
    """The snap's buffers are not in the AppImage's folder: they are removed
    too, but only by time, as their process numbers may be another
    namespace's."""
    monkeypatch.setattr(timeshift, "ram_dir", lambda: None)
    monkeypatch.setattr(timeshift, "_in_flatpak", lambda: False)
    s = settings(tmp_path)
    snap = tmp_path / "snap-ts"
    stale = snap / "a0-p1-abc123"
    recent = snap / f"a1-p{_dead_pid()}-def456"
    for d in (stale, recent):
        d.mkdir(parents=True)
        (d / "seg00000.ts").write_bytes(b"x")
    old = time.time() - 2 * timeshift.STALE_SECONDS
    os.utime(stale / "seg00000.ts", (old, old))
    older = time.time() - 2 * timeshift.DEAD_OWNER_SECONDS
    os.utime(recent / "seg00000.ts", (older, older))
    removed = timeshift.cleanup_stale(s, _others=[snap, tmp_path / "missing"])
    assert removed == [(stale, 1)]
    assert recent.exists()


def test_buffer_prefix_names_the_owner():
    d = timeshift.buffer_prefix(3) + "x1y_2z"
    m = timeshift._BUFFER_DIR.match(d)
    assert m and m.group(1) == str(os.getpid())


def test_other_bases_cover_every_package(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SNAP", raising=False)
    names = [str(b) for b in timeshift.other_bases()]
    assert str(tmp_path / ".cache/lindvb/timeshift") in names
    assert str(tmp_path / "snap/lindvb/common/.cache/lindvb/timeshift") in names
    assert any("/.var/app/io.github.thommy87.LinDVB/" in n for n in names)


def test_duration_hint():
    h = timeshift.duration_hint(4096)
    assert "SD" in h and "HD" in h and "UHD" in h


def _capture(tmp_path, monkeypatch, **kw):
    import pytest
    Gst = pytest.importorskip("gi.repository.Gst")
    Gst.init(None)
    from lindvb import tuner
    from lindvb.channels import Channel
    from lindvb.config import DEFAULTS
    monkeypatch.setattr(timeshift, "ram_dir", lambda: tmp_path / "shm")
    monkeypatch.setattr(timeshift, "_meminfo", lambda: (16000, 15000))
    monkeypatch.setenv("LINDVB_TEST_TS", str(tmp_path / "none.ts"))
    s = dict(DEFAULTS, **settings(tmp_path, **kw))
    ch = Channel("X", delsys="dvb-t2", frequency=538000, sid=28, pmt_pid=0x100,
                 video_pid=0x101)
    return tuner.Capture(ch, 0, 0, s), s


def test_capture_without_timeshift_has_the_small_buffer(tmp_path, monkeypatch):
    cap, _s = _capture(tmp_path, monkeypatch, timeshift_mode="off")
    try:
        assert not cap.timeshift
        assert cap._sink.get_property("max-files") == timeshift.SMALL_SEGMENTS
        assert cap.store.dir.parent == tmp_path / "shm"
    finally:
        cap.destroy()


def test_capture_in_ram_grows_when_the_live_view_joins(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("gi.repository.Gst")
    from lindvb import tuner
    from lindvb.channels import Channel
    cap, s = _capture(tmp_path, monkeypatch, timeshift_mode="ram")
    cap.destroy()
    ch = Channel("X", delsys="dvb-t2", frequency=538000, sid=28, pmt_pid=0x100)
    cap = tuner.Capture(ch, 0, 0, s, live=False)
    try:
        assert not cap.timeshift
        cap.set_live()
        assert cap.timeshift
        assert cap._sink.get_property("max-file-size") == timeshift.SEGMENT_BYTES
        assert cap._sink.get_property("max-files") == 1024 * MB // timeshift.SEGMENT_BYTES
    finally:
        cap.destroy()


def test_private_dir_refuses_a_symlink_and_tightens_the_mode(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "lindvb-link"
    link.symlink_to(target)
    assert timeshift.private_dir(link) is None
    d = tmp_path / "lindvb-1000"
    d.mkdir(mode=0o777)
    os.chmod(d, 0o777)
    assert timeshift.private_dir(d) == d
    assert d.stat().st_mode & 0o777 == 0o700
    new = timeshift.private_dir(tmp_path / "fresh")
    assert new is not None and new.stat().st_mode & 0o777 == 0o700


# -- profiles (stage G) -------------------------------------------------------------

BIG = dict(_mem=(16000, 12000), _free=500_000, _mmc=False)


def test_auto_is_standard_on_a_big_machine_and_lean_on_a_small_one(tmp_path):
    s = settings(tmp_path, timeshift_profile="auto")
    assert timeshift.auto_profile(s, **BIG) == ("standard", "")
    assert timeshift.auto_profile(s, _mem=(3000, 2000), _free=500_000, _mmc=False)[0] == "lean"
    assert timeshift.auto_profile(s, _mem=(16000, 12000), _free=8000, _mmc=False)[0] == "lean"
    assert timeshift.auto_profile(s, _mem=(16000, 12000), _free=500_000, _mmc=True)[0] == "lean"
    # the free disk and the SD card only count for a buffer on the disk
    ram = settings(tmp_path, timeshift_profile="auto", timeshift_mode="ram")
    assert timeshift.auto_profile(ram, _mem=(16000, 12000), _free=10, _mmc=True)[0] == "standard"


def test_profile_values(tmp_path):
    lean = settings(tmp_path, timeshift_profile="lean")
    assert timeshift.max_mb(lean) == 2048
    assert timeshift.limit_minutes(lean) == 30 and timeshift.limit_minutes(lean, radio=True) == 60
    std = settings(tmp_path, timeshift_profile="standard", timeshift_max_mb=999)
    assert timeshift.max_mb(std) == 4096 and timeshift.limit_minutes(std) == 0
    gen = settings(tmp_path, timeshift_profile="generous", timeshift_mode="ram")
    assert timeshift.max_mb(gen, _mem=(32000, 30000)) == 2048
    assert timeshift.max_mb(gen, _mem=(8000, 6000)) == 1024
    own = settings(tmp_path, timeshift_max_mb=777, timeshift_minutes=15)
    assert timeshift.max_mb(own) == 777 and timeshift.limit_minutes(own) == 15


def test_lean_writes_small_segments_and_records_into_the_small_buffer(tmp_path):
    s = settings(tmp_path, timeshift_profile="lean")
    p = timeshift.plan(s, _free=100_000)
    assert p.full and p.segment_bytes == timeshift.SMALL_SEGMENT_BYTES and p.size_mb == 2048
    assert not timeshift.plan(s, live=False, _free=100_000).full
    std = settings(tmp_path, timeshift_profile="standard")
    assert timeshift.plan(std, live=False, _free=100_000).full     # disk: as before


def test_files_for_a_time_limit():
    seg = 16 * MB
    # 10 Mbit/s for 30 minutes: 2.25 GB, 135 segments, plus one
    assert timeshift.files_for(1800, 10_000_000 / 8, seg, 1000) == 136
    assert timeshift.files_for(1800, 10_000_000 / 8, seg, 100) == 100       # the size wins
    assert timeshift.files_for(3600, 16_000, seg, 100) == 5                   # radio, 128 kbit/s
    assert timeshift.files_for(0, 16_000, seg, 100) == 100


def test_time_limit_follows_the_bitrate():
    seg = 16 * MB
    tl = timeshift.TimeLimit(1800, seg, 128)
    assert tl.feed(0, 0) is None
    assert tl.feed(10, 10 * 16_000) is None                    # the start is left out
    assert tl.feed(20, 20 * 16_000) is None                    # too early to tell
    assert tl.feed(50, 50 * 16_000) == 3                       # radio: two segments and one
    rate = 10_000_000 // 8
    tl = timeshift.TimeLimit(1800, seg, 128)
    for t in range(0, 200, 5):
        tl.feed(t, t * rate)
    assert tl.files == 128                                      # the size limit stays


def test_time_limit_holds_steady_on_a_bursty_stream():
    """HLS arrives a segment at a time, faster after the start: the count
    must not swing with it (debug log of 01.12.: 42 to 73 within minutes)."""
    import random
    rnd = random.Random(1)
    seg = 16 * MB
    rate = 5_000_000 // 8                        # 5 Mbit/s on average
    tl = timeshift.TimeLimit(1800, seg, 1000)
    changes, written, pending = [], 0, 0
    for t in range(0, 1200, 5):
        pending += 5 * rate
        if t < 15:                               # the start: three segments at once
            written, pending = written + 3 * 6 * rate, 0
        elif rnd.random() < 0.6:                 # a 6 s segment, now or later
            written, pending = written + pending, 0
        n = tl.feed(t, written)
        if n is not None:
            changes.append((t, n))
    assert len(changes) <= 3, changes
    need = timeshift.files_for(1800, rate, seg, 1000)
    assert need <= tl.files <= need + need // 10 + 2


def test_time_limit_shrinks_only_when_the_lower_rate_lasts():
    seg = 16 * MB
    tl = timeshift.TimeLimit(1800, seg, 1000)
    hi, lo = 6_000_000 // 8, 3_000_000 // 8
    t, written = 0, 0
    while t <= 400:
        tl.feed(t, written)
        t, written = t + 5, written + 5 * hi
    big = tl.files
    # a lower rate: nothing changes for SHRINK_AFTER seconds after the
    # estimate falls, then the count follows it
    first_lower = None
    while t <= 1200:
        n = tl.feed(t, written)
        if n is not None:
            first_lower = first_lower or t
        t, written = t + 5, written + 5 * lo
    assert tl.files < big
    assert first_lower is not None and first_lower >= 400 + tl.SHRINK_AFTER
    # more than the count holds again: it grows at once
    n = None
    for _ in range(80):
        n = tl.feed(t, written) or n
        t, written = t + 5, written + 5 * hi * 2
    assert n is not None and tl.files > big


def test_old_sizes_become_the_custom_profile(tmp_path, monkeypatch):
    import json
    from lindvb import config
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config.Settings, "path", path)
    old = {k: v for k, v in config.DEFAULTS.items()
           if k not in ("timeshift_profile", "timeshift_minutes")}
    path.write_text(json.dumps(dict(old, timeshift_max_mb=8000)))
    assert config.Settings()["timeshift_profile"] == "custom"
    # sizes still at the old default follow the default profile (now "auto")
    path.write_text(json.dumps(old))
    assert config.Settings()["timeshift_profile"] == config.DEFAULTS["timeshift_profile"] == "auto"


def test_multifilesink_drops_the_oldest_segments_when_max_files_is_lowered(tmp_path):
    """Capture._trim relies on it: a lower max-files takes effect at the next
    segment and removes every segment beyond it, not only one."""
    import pytest
    gi = pytest.importorskip("gi")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    p = Gst.parse_launch(
        "fakesrc sizetype=fixed sizemax=1000 filltype=zero num-buffers=400 ! "
        f"multifilesink name=s location={tmp_path}/seg%05d.ts next-file=max-size "
        "max-file-size=10000 max-files=20")
    sink, count = p.get_by_name("s"), [0]

    def probe(pad, info):
        count[0] += 1
        if count[0] == 300:
            sink.set_property("max-files", 3)
        return Gst.PadProbeReturn.OK
    sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, probe)
    p.set_state(Gst.State.PLAYING)
    p.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS)
    p.set_state(Gst.State.NULL)
    assert len(list(tmp_path.glob("seg*.ts"))) == 3


def test_the_capture_sets_max_files_from_the_time_limit(monkeypatch):
    import types
    import pytest
    pytest.importorskip("gi")
    from lindvb import tuner
    c = tuner.Capture.__new__(tuner.Capture)
    written = [0]
    c.store = types.SimpleNamespace(finished=False, bounds=lambda: (0, written[0]))
    c.plan = timeshift.Plan("/tmp", timeshift.SMALL_SEGMENT_BYTES, 128)
    c._limit_s = 3600
    c._time_limit = timeshift.TimeLimit(3600, c.plan.segment_bytes, c.plan.max_files)
    props = {}
    c._sink = types.SimpleNamespace(set_property=lambda k, v: props.__setitem__(k, v))
    now = [1000.0]
    monkeypatch.setattr(tuner.time, "monotonic", lambda: now[0])
    for _ in range(11):                      # radio, 128 kbit/s: the start left out
        assert c._trim()
        now[0] += 5
        written[0] += 5 * 16_000
    assert props == {"max-files": 5}
    c.store.finished = True
    assert c._trim() is False


# -- stage G: the sizes of "auto" follow the way of reception ---------------------------

def test_reception_of_a_channel():
    from types import SimpleNamespace as Ch
    s = {"full_transponder": False, "ca_provider": "none"}
    sat = Ch(delsys="dvb-s2", pmt_pid=0x100, video_pid=0x101, encrypted=False)
    assert timeshift.reception(sat, s) == "sat"
    assert timeshift.reception(Ch(delsys="dvb-c", pmt_pid=0x100, video_pid=0x101), s) == "cab"
    assert timeshift.reception(Ch(delsys="dvb-t2", pmt_pid=0x100, audio_pids=[0x102]), s) == "ter"
    assert timeshift.reception(Ch(delsys="iptv", pmt_pid=0), s) == "ip"
    # a local adapter takes the whole transponder: the setting, ATSC, no PMT PID,
    # a softcam that needs the ECM PIDs
    assert timeshift.reception(sat, dict(s, full_transponder=True)) == "full"
    assert timeshift.reception(Ch(delsys="atsc", pmt_pid=0x30), s) == "full"
    assert timeshift.reception(Ch(delsys="dvb-s2", pmt_pid=0), s) == "full"
    # a PMT PID without picture or sound PIDs (a search that did not wait for the PMT)
    assert timeshift.reception(Ch(delsys="dvb-s2", pmt_pid=0x100), s) == "full"
    pay = Ch(delsys="dvb-s2", pmt_pid=0x100, video_pid=0x101, encrypted=True)
    assert timeshift.reception(pay, dict(s, ca_provider="oscam")) == "full"
    assert timeshift.reception(pay, dict(s, ca_provider="ci")) == "sat"
    # network tuners and Tvheadend send one service; a stream profile is internet
    for kind in ("satip", "hdhomerun", "tvheadend"):
        assert timeshift.reception(Ch(delsys="dvb-s2", pmt_pid=0), s, {"type": kind}) == "sat"
    assert timeshift.reception(sat, s, {"type": "stream"}) == "ip"


def test_auto_sizes_follow_the_reception(tmp_path):
    auto = settings(tmp_path, timeshift_profile="auto")
    sizes = {r: timeshift.max_mb(auto, r, **BIG) for r in timeshift.RECEPTIONS}
    assert sizes == {"ip": 4096, "ter": 4096, "sat": 6144, "cab": 6144, "full": 16384}
    assert timeshift.max_mb(auto, **BIG) == 4096          # not known: the standard size
    ram = settings(tmp_path, timeshift_profile="auto", timeshift_mode="ram")
    assert timeshift.max_mb(ram, "sat", **BIG) == 1536
    assert timeshift.max_mb(ram, "full", **BIG) == 2048
    # no time limit with any of them
    assert timeshift.limit_minutes(auto, **BIG) == 0
    # the plan still keeps the reserve on the disk
    p = timeshift.plan(auto, reception="full", _mem=(16000, 12000), _free=10_000)
    assert p.size_mb <= 10_000 - timeshift.DISK_RESERVE_MB


def test_chosen_profiles_ignore_the_reception(tmp_path):
    """Only "auto" follows the reception: standard, generous, lean and the
    own values stay what they are."""
    for name, mb in (("standard", 4096), ("generous", 16384), ("lean", 2048)):
        s = settings(tmp_path, timeshift_profile=name)
        assert {timeshift.max_mb(s, r, **BIG) for r in timeshift.RECEPTIONS} == {mb}
    own = settings(tmp_path, timeshift_max_mb=777)
    assert timeshift.max_mb(own, "full", **BIG) == 777
    # a small machine: auto is lean on every reception
    auto = settings(tmp_path, timeshift_profile="auto")
    small = dict(_mem=(3000, 2000), _free=500_000, _mmc=False)
    assert {timeshift.max_mb(auto, r, **small) for r in timeshift.RECEPTIONS} == {2048}


def test_capture_sizes_its_buffer_by_reception(tmp_path, monkeypatch):
    import pytest
    pytest.importorskip("gi.repository.Gst")
    from lindvb import tuner
    from lindvb.channels import Channel
    cap, s = _capture(tmp_path, monkeypatch, timeshift_profile="auto")
    try:
        assert cap.reception == "ter" and cap.plan.size_mb <= 4096
    finally:
        cap.destroy()
    monkeypatch.setattr(timeshift, "_free_mb", lambda _base: 500_000)
    monkeypatch.setattr(timeshift, "_on_mmc", lambda _p: False)
    ch = Channel("Das Erste HD", delsys="dvb-s2", frequency=11494, sid=10301, pmt_pid=0x1450,
                 video_pid=0x1451)
    cap = tuner.Capture(ch, 0, 0, s)
    try:
        assert cap.reception == "sat" and cap.plan.size_mb == 6144
    finally:
        cap.destroy()
