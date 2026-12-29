"""Frontend reads that must not block the main loop (issue #378)."""

import threading
import time

from lindvb import feasync, festats, tunernames, tunerprofiles


def test_poller_reads_in_a_thread_and_closes_after_the_last_read():
    release = threading.Event()
    calls, closed = [], []

    def read():
        calls.append(threading.current_thread().name)
        release.wait(5)                 # a driver that holds the ioctl
        return {"n": len(calls)}

    p = feasync.Poller(read, 0.01, close=lambda: closed.append(True), name="t-stats")
    t0 = time.monotonic()
    assert p.latest() == {} and p.updated is None    # at once, while the read hangs
    assert time.monotonic() - t0 < 0.5
    p.stop()                            # returns at once too
    assert not closed                   # never closed under a waiting ioctl
    release.set()
    assert p.ended.wait(5) and closed == [True]
    assert calls and calls[0] == "t-stats"


def test_poller_keeps_the_latest_and_ends_on_none():
    values = iter([{"a": 1}, OSError(5, "EIO"), {"a": 2}, None])

    def read():
        v = next(values)
        if isinstance(v, Exception):
            raise v
        return v
    closed = []
    p = feasync.Poller(read, 0.001, close=lambda: closed.append(True))
    assert p.ended.wait(5) and not p.active and closed == [True]
    assert p.latest() == {"a": 2}


def test_bounded_returns_the_default_for_a_slow_query_and_keeps_its_answer():
    feasync.forget()
    release = threading.Event()

    def slow():
        release.wait(5)
        return ["dvbs", "dvbs2"]
    t0 = time.monotonic()
    assert feasync.bounded(("k", 1), slow, [], timeout=0.05) == []
    assert time.monotonic() - t0 < 1
    assert feasync.bounded(("k", 1), slow, [], timeout=0.05) == []   # no second query
    release.set()
    deadline = time.time() + 5
    while feasync.bounded(("k", 1), slow, [], timeout=0.05) == [] and time.time() < deadline:
        time.sleep(0.01)
    assert feasync.bounded(("k", 1), lambda: ["other"], []) == ["dvbs", "dvbs2"]
    feasync.forget()


def test_bounded_does_not_keep_failures():
    feasync.forget()

    def fail():
        raise OSError(5, "EIO")
    assert feasync.bounded(("f", 1), fail, "x", timeout=1) == "x"
    assert feasync.bounded(("f", 1), lambda: "ok", "x", timeout=1) == "ok"
    assert feasync.bounded(None, lambda: "direct", "x") == "direct"
    feasync.forget()


def test_device_key_follows_the_node(tmp_path):
    (tmp_path / "adapter0").mkdir()
    node = tmp_path / "adapter0" / "frontend0"
    node.write_text("")
    k = feasync.device_key(0, 0, root=str(tmp_path))
    assert k is not None and k == feasync.device_key(0, 0, root=str(tmp_path))
    node.unlink()
    assert feasync.device_key(0, 0, root=str(tmp_path)) is None
    assert feasync.device_key(9, 0, root=str(tmp_path)) is None


def test_probe_and_name_wait_at_most_a_moment(monkeypatch):
    feasync.forget()
    release = threading.Event()
    monkeypatch.setattr(feasync, "QUERY_TIMEOUT", 0.05)
    monkeypatch.setattr(feasync, "bounded",
                        lambda key, query, default, timeout=None,
                        _b=feasync.bounded: _b(key, query, default, 0.05))
    monkeypatch.setattr(feasync, "device_key", lambda a, f, root="/dev/dvb": (a, f))

    def hang(*_a, **_k):
        release.wait(5)
        return ["dvbs"]
    monkeypatch.setattr(tunerprofiles, "_probe_delivery_systems", hang)
    monkeypatch.setattr(tunernames, "_card_name", lambda *a, **k: (release.wait(5), "Stick")[1])
    t0 = time.monotonic()
    assert tunerprofiles.probe_delivery_systems(0, 0) == []
    assert tunernames.card_name(0, 0) == ""
    assert time.monotonic() - t0 < 1
    release.set()
    deadline = time.time() + 5
    while tunerprofiles.probe_delivery_systems(0, 0) == [] and time.time() < deadline:
        time.sleep(0.01)
    assert tunerprofiles.probe_delivery_systems(0, 0) == ["dvbs"]
    while tunernames.card_name(0, 0) == "" and time.time() < deadline:
        time.sleep(0.01)
    assert tunernames.card_name(0, 0) == "Stick"
    feasync.forget()


def test_frontend_poller_closes_the_handle(tmp_path):
    (tmp_path / "adapter0").mkdir()
    (tmp_path / "adapter0" / "frontend0").write_text("")
    fe = festats.Frontend(0, 0, root=str(tmp_path))
    assert fe.available
    p = fe.poller(0.01, read=lambda: {"x": 1})
    p.stop()
    assert p.ended.wait(5) and fe.fd is None
