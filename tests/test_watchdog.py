"""The watchdog writes the stacks when the main loop stops answering."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from lindvb.watchdog import Watchdog  # noqa: E402


def test_watchdog_writes_stacks_when_the_main_loop_stalls(tmp_path):
    log = tmp_path / "hang.log"
    dog = Watchdog(log, stall=0.5)
    assert dog.start()
    try:
        time.sleep(2.5)            # no main loop runs here: a "hang"
        text = log.read_text()
        assert "not responding" in text
        assert "test_watchdog_writes_stacks" in text
    finally:
        dog.stop()
        import faulthandler
        faulthandler.disable()


def test_watchdog_says_when_the_shutdown_is_slow(tmp_path, capsys):
    """After closing() the main loop runs no more: a long shutdown is
    reported as such, not as LinDVB not responding (issue 205)."""
    from lindvb import watchdog
    log = tmp_path / "hang.log"
    dog = Watchdog(log, stall=0.5)
    assert dog.start()
    old, watchdog.current = watchdog.current, dog
    try:
        watchdog.closing()
        time.sleep(2.5)
        text = log.read_text()
        assert "shutdown taking" in text and "not responding" not in text
        assert "taking long to shut down" in capsys.readouterr().err
    finally:
        watchdog.current = old
        dog.stop()
        import faulthandler
        faulthandler.disable()


def test_the_report_names_the_native_functions(tmp_path):
    """A freeze inside a library: the Python stacks only show the call."""
    import threading
    from lindvb import watchdog
    if not os.path.exists("/proc/self/task"):
        return
    ready = threading.Event()
    tid = []

    def wait():
        tid.append(threading.get_native_id())
        ready.set()
        time.sleep(3)
    threading.Thread(target=wait, daemon=True).start()
    ready.wait()
    time.sleep(0.1)
    text = watchdog.native(tid[0])
    assert "waiting" in text and "state S" in text
    assert "libc.so" in text, text
