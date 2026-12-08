# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: watch the reception figures (plugin API 1.2).

Gets the signal figures of the live DVB channel about once a second
(``api.add_signal_listener``) and

* writes a line to ``signal_watch.log`` in the plugin folder when the
  reception gets weak (margin below 2 dB, a lost lock, new uncorrectable
  blocks) and when it is good again,
* optionally posts the figures every 30 seconds as JSON to a web address,
  for example a Home Assistant webhook automation
  (``http://homeassistant.local:8123/api/webhook/<id>``). Set the address in
  ``WEBHOOK`` below or in the environment variable ``LINDVB_SIGNAL_WEBHOOK``.

The figures are read only: a listener cannot change the tuner. The callback
runs in the GTK main thread, so the web request goes to a thread.
"""

import json
import os
import threading
import time
import urllib.request
from pathlib import Path

NAME = "Example signal watch"
VERSION = "1.0"
MIN_API = (1, 2)

LOG = Path(__file__).with_name("signal_watch.log")
WEBHOOK = os.environ.get("LINDVB_SIGNAL_WEBHOOK", "")
WEBHOOK_EVERY = 30.0
MARGIN_WARN_DB = 2.0

state = {"weak": False, "unc": None, "sent": 0.0, "last": None}


def _write(text):
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


def problem(stats, unc_before):
    """Why the reception is weak right now, or "" when it is fine."""
    if not stats["lock"]:
        return "no lock"
    unc = stats.get("unc")
    if unc is not None and unc_before is not None and unc > unc_before:
        return f"{unc - unc_before} uncorrectable blocks"
    margin = stats.get("margin")
    if margin is not None and margin < MARGIN_WARN_DB:
        return f"only {margin:.1f} dB margin"
    return ""


def _post(url, payload):
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).close()
    except OSError:
        pass                     # the server may be away; try again next time


def on_signal(stats):
    state["last"] = dict(stats)
    why = problem(stats, state["unc"])
    state["unc"] = stats.get("unc")
    if why and not state["weak"]:
        _write(f"{stats['channel']}: weak reception ({why})")
    elif not why and state["weak"]:
        _write(f"{stats['channel']}: reception good again")
    state["weak"] = bool(why)
    if WEBHOOK and stats["time"] - state["sent"] >= WEBHOOK_EVERY:
        state["sent"] = stats["time"]
        threading.Thread(target=_post, args=(WEBHOOK, dict(stats)), daemon=True).start()


def _show(app):
    s = state["last"]
    if not s:
        app.window.set_status("Signal watch: no DVB channel playing")
        return
    parts = [s["channel"], "lock" if s["lock"] else "no lock"]
    if s.get("cnr_db") is not None:
        parts.append(f"C/N {s['cnr_db']:.1f} dB")
    if s.get("level_dbm") is not None:
        parts.append(f"{s['level_dbm']:.1f} dBm")
    app.window.set_status("Signal watch: " + " · ".join(parts))


def register(api):
    api.add_signal_listener(on_signal)
    api.add_menu_action("Example: signal figures", _show)
