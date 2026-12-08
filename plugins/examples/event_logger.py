# SPDX-License-Identifier: GPL-2.0-or-later
"""Example LinDVB plugin: life-cycle hooks.

Writes one line per event to ``event_log.txt`` in the plugin folder and adds
a Plugins menu entry that shows the last event in the status bar.
"""

import time
from pathlib import Path

NAME = "Example event logger"
VERSION = "1.0"

LOG = Path(__file__).with_name("event_log.txt")
_last = ["(none yet)"]


def _write(text):
    _last[0] = text
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass                    # never let a hook raise for a full disk


def register(api):
    # Every hook runs in the GTK main thread: keep it short, start a thread
    # (or GLib.idle_add work) for anything slow.
    api.add_hook("startup", lambda: _write("startup"))
    api.add_hook("shutdown", lambda: _write("shutdown"))
    api.add_hook("channel-tuned",
                 lambda channel, capture: _write(f"tuned {channel.number} {channel.name}"))
    api.add_hook("playback-stopped",
                 lambda channel: _write(f"stopped {channel.name if channel else '(file)'}"))
    api.add_hook("recording-started",
                 lambda channel, info: _write(f"recording {info['title']!r} -> {info['file']}"))
    api.add_hook("recording-stopped",
                 lambda channel, info: _write(f"recorded {info['file']}"))
    api.add_hook("reminder",
                 lambda r: _write(f"reminder {r.title!r} on {r.channel_name}"))
    api.add_menu_action("Example: last event",
                        lambda app: app.window.set_status(f"Last event: {_last[0]}"))
    api.log(f"logging events to {LOG}")
