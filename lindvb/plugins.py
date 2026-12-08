# SPDX-License-Identifier: GPL-2.0-or-later
"""A small plugin system for LinDVB.

The design follows DVBViewer's idea of optional add-ons that extend the
application without being part of its core: channel-list importers, conditional
access providers for the user's own encrypted channels, and general hooks into
the application life cycle.

A plugin is a Python module placed in the plugins directory (by default
``$XDG_DATA_HOME/lindvb/plugins``; extra directories can be listed in the
``LINDVB_PLUGIN_PATH`` environment variable). The module must expose a
``register(api)`` function that calls back into the :class:`PluginAPI` it is
given to announce what it provides. For example::

    NAME = "My importer"
    VERSION = "1.0"

    def register(api):
        api.add_importer("Foo lists (*.foo)", ".foo", load_foo)

Plugins are ordinary Python code running in the same process, so only install
plugins you trust, exactly as with any other software add-on.
"""

import importlib.util
import os
import sys
import traceback
from pathlib import Path
from types import MappingProxyType

from .config import PLUGIN_DIR

# Add-ons shipped with LinDVB. They load like user plugins (and can be switched
# off the same way); a user plugin with the same name takes precedence.
BUNDLED_DIR = Path(__file__).resolve().parent / "addons"

# The version of the plugin API (PluginAPI.version). Additions raise the minor
# number, incompatible changes the major number. A plugin that sets
# ``MIN_API = (1, 1)`` is not loaded by an older LinDVB.
# 1.2: read-only signal figures of the live channel (add_signal_listener,
# signal_stats, the "signal-stats" hook event).
API_VERSION = (1, 2)

# the figures a signal listener gets (PluginAPI.add_signal_listener), all
# optional except time, channel, channel_key and lock
SIGNAL_FIELDS = ("time", "channel", "channel_key", "adapter", "source", "lock", "status",
                 "level_dbm", "level_rel", "cnr_db", "snr_rel", "ber", "post_ber", "unc",
                 "quality", "margin", "required_cn")

TS_PACKET = 188
TS_SYNC = 0x47
EPG_MIN_INTERVAL = 300       # seconds between two fetches of a plugin EPG source


class PluginError(Exception):
    pass


class LoadedPlugin:
    """One plugin module and what it registered."""

    def __init__(self, name, module, path):
        self.name = name
        self.module = module
        self.path = path
        self.version = getattr(module, "VERSION", "")
        self.description = (getattr(module, "__doc__", "") or "").strip()
        self.error = None


class PluginAPI:
    """Handed to each plugin's ``register`` function.

    It is the only surface a plugin is expected to use, which keeps plugins
    insulated from the rest of the code base.
    """

    version = API_VERSION

    def __init__(self, manager, plugin):
        self._manager = manager
        self._plugin = plugin

    @property
    def app(self):
        """The running :class:`~lindvb.app.LinDVBApp`, or ``None`` at import time."""
        return self._manager.app

    def log(self, message):
        self._manager.log(f"[{self._plugin.name}] {message}")

    # -- extension points -----------------------------------------------------
    def add_importer(self, label, extension, loader):
        """Register a channel-list importer.

        ``label``   file-chooser label, e.g. ``"Foo lists (*.foo)"``
        ``extension`` file suffix including the dot, e.g. ``".foo"``
        ``loader``  ``loader(path) -> list[Channel]``
        """
        self._manager.importers.append((self._plugin.name, label, extension, loader))

    def add_ca_provider(self, name, factory):
        """Register a conditional-access provider.

        ``factory(settings) -> CAProvider`` builds a provider that can supply
        control words for the user's own encrypted channels (see
        :mod:`lindvb.ca`). ``name`` is what the user selects as ``ca_provider``.
        """
        self._manager.ca_providers[name] = (self._plugin.name, factory)

    def add_hook(self, event, callback):
        """Register a life-cycle hook.

        Events and their callback arguments (all called in the GTK main thread):

        ``"startup"``            ``callback()`` once the application is built
        ``"shutdown"``           ``callback()`` when it quits
        ``"channel-tuned"``      ``callback(channel, capture)`` for a live channel
        ``"playback-stopped"``   ``callback(channel)``, ``None`` for a file
        ``"recording-started"``  ``callback(channel, {"title": ..., "file": ...})``
        ``"recording-stopped"``  ``callback(channel, {"title": ..., "file": ...})``
        ``"reminder"``           ``callback(reminder)``, a :class:`lindvb.reminders.Reminder`
        ``"signal-stats"``       ``callback(stats)`` about once a second for a live DVB
                                 channel (API 1.2), see :meth:`add_signal_listener`

        See docs/PLUGIN_DEVELOPMENT.md.
        """
        self._manager.hooks.setdefault(event, []).append((self._plugin.name, callback))

    def add_menu_action(self, label, callback):
        """Add an entry to the Plugins menu. ``callback(app)``."""
        self._manager.menu_actions.append((self._plugin.name, label, callback))

    def add_visualizer(self, name, draw=None, element=None, choices=None):
        """Register a visualisation for radio and other audio-only playback.

        Give exactly one of:

        ``draw``    ``draw() -> style``: an object with a
                    ``draw(cr, width, height, frame)`` method that paints one
                    picture with cairo from a :class:`lindvb.audioviz.Frame`
                    (spectrum bands, levels, waveform, beat). Called anew each
                    time the user picks the visualisation.
        ``element`` ``element() -> Gst.Element``: a GStreamer audio
                    visualiser (audio in, video out, e.g. ``goom`` or
                    ``monoscope``) that playbin renders into the video area.

        ``name`` is shown in the View → Visualisation menu.

        ``choices`` (element visualisers only), ``choices() -> [str]``: variants
        the user can pick from a submenu, e.g. preset folders. A "/" in a choice
        nests it under its parent ("Dancer", "Dancer/Aurora"). The picked choice
        is passed as ``element(choice)``; "all" of them calls ``element()``.
        """
        if (draw is None) == (element is None):
            raise PluginError("add_visualizer needs exactly one of draw= or element=")
        kind, factory = ("draw", draw) if draw is not None else ("element", element)
        if choices is not None and kind != "element":
            raise PluginError("add_visualizer: choices= only works with element=")
        self._manager.visualizers.append((self._plugin.name, name, kind, factory))
        if choices is not None:
            self._manager.visualizer_choices[name] = choices

    def add_stream_observer(self, name, factory, pids=None):
        """Read the transport stream of every live capture (API 1.1).

        ``factory(channel) -> observer or None`` is called for each capture
        (live view and recordings; ``None``: not interested in this channel).
        ``observer.feed(packets)`` gets whole 188-byte packets (``bytes``) in
        GStreamer's streaming thread, only those of ``pids`` if given;
        ``observer.close()`` is called when the capture stops. Read only.
        """
        self._manager.stream_observers.append(
            (self._plugin.name, name, factory, frozenset(pids) if pids is not None else None))

    def add_stream_filter(self, name, factory, order=500):
        """Change the transport stream of every live capture (API 1.1).

        ``factory(channel, settings) -> filter or None``. ``filter.process(packet)``
        gets each 188-byte packet as a writable ``memoryview`` after
        descrambling, in the streaming thread: change it in place and return
        ``True``, return ``False`` to drop it, ``None`` to leave it.
        ``filter.close()`` when the capture stops. Filters run in ascending
        ``order``; the user can switch each off in the plugin manager.
        """
        self._manager.stream_filters.append((self._plugin.name, name, factory, int(order)))

    def add_epg_source(self, name, fetch, interval=6 * 3600):
        """A programme guide source (API 1.1), for guides LinDVB does not have
        built in (an online service with a login or API key, a web page ...).

        ``fetch(channels) -> [(channel, lindvb.epg.Event)]`` gets the channel
        list and returns programmes for some of its channels. It runs in a
        background thread, a few seconds after the start and then every
        ``interval`` seconds (at least 300). The programmes go into the guide
        as the source "Plugin guides", which fills the gaps of the others.
        """
        self._manager.epg_sources.append(
            (self._plugin.name, name, fetch, max(EPG_MIN_INTERVAL, int(interval))))

    def add_audio_filter(self, name, factory):
        """A playback audio effect (API 1.1): ``factory() -> Gst.Element`` with
        raw audio in and out. The user switches it on in the Audio Effects menu."""
        self._manager.audio_filters.append((self._plugin.name, name, factory))

    def add_video_filter(self, name, factory):
        """A playback video effect (API 1.1): ``factory() -> Gst.Element`` with
        raw video in and out. The user switches it on in the Video Effects menu."""
        self._manager.video_filters.append((self._plugin.name, name, factory))

    # -- signal figures (API 1.2) ---------------------------------------------
    def add_signal_listener(self, callback):
        """Get the reception figures of the live DVB channel, read only (API 1.2).

        ``callback(stats)`` is called in the GTK main thread about once a
        second while a satellite, cable or terrestrial channel (also over
        SAT>IP or HDHomeRun) plays. ``stats`` is a read-only mapping with
        ``time`` (unix time), ``channel``, ``channel_key``, ``adapter``,
        ``source`` ("dvb-api-v5" or "driver"), ``lock`` and, when the tuner
        reports them, ``level_dbm`` or ``level_rel`` (0..1), ``cnr_db``,
        ``snr_rel``, ``ber``, ``post_ber``, ``unc`` (uncorrectable blocks, a
        running counter), ``quality`` (0..1), ``margin`` and ``required_cn``
        (dB). Unknown figures are ``None``. Keep the callback short: hand
        slow work (network, files) to a thread. Same as
        ``add_hook("signal-stats", callback)``.
        """
        self.add_hook("signal-stats", callback)

    def signal_stats(self):
        """The latest figures of the live channel (see :meth:`add_signal_listener`),
        or ``None`` when no DVB channel plays (API 1.2)."""
        return self._manager.last_signal


class PluginManager:
    """Discovers, loads and holds the plugins, and dispatches their hooks."""

    def __init__(self, settings, log=None):
        self.settings = settings
        self.app = None
        self._log = log or (lambda m: print(m, file=sys.stderr))
        self.plugins: list[LoadedPlugin] = []
        self.importers = []                 # (plugin, label, ext, loader)
        self.ca_providers = {}              # name -> (plugin, factory)
        self.hooks = {}                     # event -> [(plugin, callback)]
        self.menu_actions = []              # (plugin, label, callback)
        self.visualizers = []               # (plugin, name, "draw"|"element", factory)
        self.visualizer_choices = {}        # name -> choices() of an element visualiser
        self.stream_observers = []          # (plugin, name, factory, pids or None)
        self.stream_filters = []            # (plugin, name, factory, order)
        self.audio_filters = []             # (plugin, name, factory)
        self.video_filters = []             # (plugin, name, factory)
        self.epg_sources = []               # (plugin, name, fetch, interval seconds)
        self.failed = {}                    # module name -> error text
        self.runtime_errors = {}            # plugin name -> error text (after loading)
        self.last_signal = None             # read-only figures of the live channel (API 1.2)
        self._signal_failed = set()         # plugins whose signal listener failed once

    def log(self, message):
        self._log(message)

    # -- discovery ------------------------------------------------------------
    def plugin_dirs(self):
        dirs = [PLUGIN_DIR]
        extra = os.environ.get("LINDVB_PLUGIN_PATH", "")
        dirs += [Path(p) for p in extra.split(os.pathsep) if p]
        if not os.environ.get("LINDVB_NO_BUNDLED_PLUGINS"):
            dirs.append(BUNDLED_DIR)
        seen, out = set(), []
        for d in dirs:
            d = d.expanduser()
            if d not in seen:
                seen.add(d)
                out.append(d)
        return out

    def user_dirs(self):
        """The folders the user installs plugins into: the plugins directory and any
        ``LINDVB_PLUGIN_PATH`` entries, without the add-ons built into LinDVB."""
        bundled = BUNDLED_DIR.expanduser()
        return [d for d in self.plugin_dirs() if d != bundled]

    def ensure_plugin_dir(self):
        """Create the user plugins directory if needed; return it."""
        try:
            PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.log(f"Cannot create plugin folder {PLUGIN_DIR}: {e}")
        return PLUGIN_DIR

    def discover(self):
        """Return candidate ``(name, path)`` plugin modules, without loading them.

        A plugin is either ``<dir>/<name>.py`` or ``<dir>/<name>/__init__.py``.
        """
        found = {}
        for d in self.plugin_dirs():
            if not d.is_dir():
                continue
            for entry in sorted(d.iterdir()):
                if entry.name.startswith((".", "_")):
                    continue
                if entry.is_file() and entry.suffix == ".py":
                    found.setdefault(entry.stem, entry)
                elif entry.is_dir() and (entry / "__init__.py").is_file():
                    found.setdefault(entry.name, entry / "__init__.py")
        return list(found.items())

    def load_all(self):
        self.ensure_plugin_dir()
        if not self.settings.get("plugins_enabled", True):
            return
        disabled = set(self.settings.get("plugins_disabled", []))
        for name, path in self.discover():
            if name in disabled:
                continue
            try:
                self.load(name, path)
            except Exception as e:  # a broken plugin must not stop the app
                self.failed[name] = str(e) or type(e).__name__
                self.log(f"Plugin '{name}' failed to load: {e}")
                self.log(traceback.format_exc())

    def load(self, name, path):
        mod_name = f"lindvb_plugin_{name}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            raise PluginError(f"cannot import {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        min_api = getattr(module, "MIN_API", None)
        if min_api is not None and tuple(min_api) > API_VERSION:
            raise PluginError("needs plugin API {} (this LinDVB has {})".format(
                ".".join(map(str, min_api)), ".".join(map(str, API_VERSION))))
        plugin = LoadedPlugin(getattr(module, "NAME", name), module, path)
        plugin.module_name = name
        register = getattr(module, "register", None)
        if not callable(register):
            raise PluginError("missing register(api) function")
        register(PluginAPI(self, plugin))
        self.plugins.append(plugin)
        self.log(f"Loaded plugin '{plugin.name}' {plugin.version}".rstrip())
        return plugin

    def set_enabled(self, module_name, enabled):
        """Switch a plugin on or off for the next start (stored in the settings)."""
        disabled = [n for n in self.settings.get("plugins_disabled", []) if n != module_name]
        if not enabled:
            disabled.append(module_name)
        self.settings["plugins_disabled"] = disabled

    def is_enabled(self, module_name):
        return module_name not in self.settings.get("plugins_disabled", [])

    # -- dispatch -------------------------------------------------------------
    def bind_app(self, app):
        self.app = app

    def emit(self, event, *args):
        """Call every hook registered for ``event``; never raise to the caller.
        Also starts the user's scripts for the event (see lindvb.hooks)."""
        from . import hooks
        if event in ("channel-tuned", "playback-stopped"):
            self.last_signal = None         # the figures were of the channel before
        try:
            hooks.run(event, args)
        except Exception as e:      # noqa: BLE001 - a script must not break the app
            self.log(f"Script hook '{event}' failed: {e}")
        for plugin_name, cb in self.hooks.get(event, []):
            try:
                cb(*args)
            except Exception as e:
                self.log(f"Plugin '{plugin_name}' hook '{event}' failed: {e}")

    def wants_signal(self):
        """True if a plugin listens to the signal figures."""
        return bool(self.hooks.get("signal-stats"))

    def emit_signal(self, stats):
        """Hand the live channel's figures to the plugins (API 1.2), read only.

        Unlike :meth:`emit` this starts no user scripts (it runs every second)
        and a failing listener is logged once, not every second. *stats* is
        a dict; listeners get a read-only copy limited to SIGNAL_FIELDS, and
        ``None`` clears the figures (no DVB channel plays).
        """
        if stats is None:
            self.last_signal = None
            return None
        view = MappingProxyType({k: stats.get(k) for k in SIGNAL_FIELDS})
        self.last_signal = view
        for plugin_name, cb in self.hooks.get("signal-stats", []):
            try:
                cb(view)
            except Exception as e:      # noqa: BLE001 - a plugin must not break playback
                if plugin_name not in self._signal_failed:
                    self._signal_failed.add(plugin_name)
                    self.runtime_error(plugin_name, "signal listener", e)
        return view

    def importer_for(self, path):
        """Return a plugin loader whose extension matches ``path``, or ``None``."""
        suffix = Path(path).suffix.lower()
        for _plugin, _label, ext, loader in self.importers:
            if ext.lower() == suffix:
                return loader
        return None

    def runtime_error(self, plugin_name, what, error):
        """Note an error of a plugin's extension after loading (shown in the
        plugin manager) and log it."""
        text = f"{what}: {error}" if what else str(error)
        self.runtime_errors[plugin_name] = text
        self.log(f"Plugin '{plugin_name}' {text}")

    # -- stream extensions (lindvb.tuner.Capture) -----------------------------
    def make_stream_observers(self, channel):
        """Observer taps for a new capture of ``channel``: callables for
        ``Capture.add_tap`` with a ``close()``."""
        taps = []
        for plugin, name, factory, pids in self.stream_observers:
            try:
                obs = factory(channel)
            except Exception as e:      # noqa: BLE001 - a plugin must not stop tuning
                self.runtime_error(plugin, f"stream observer '{name}'", e)
                continue
            if obs is not None:
                taps.append(ObserverTap(self, plugin, name, obs, pids))
        return taps

    def stream_filter_enabled(self, name):
        return name not in self.settings.get("stream_filters_off", [])

    def set_stream_filter_enabled(self, name, enabled):
        off = [n for n in self.settings.get("stream_filters_off", []) if n != name]
        if not enabled:
            off.append(name)
        self.settings["stream_filters_off"] = off

    def make_stream_filters(self, channel, settings):
        """The switched-on stream filters for a new capture, in their order."""
        out = []
        for plugin, name, factory, _order in sorted(self.stream_filters, key=lambda f: f[3]):
            if not self.stream_filter_enabled(name):
                continue
            try:
                flt = factory(channel, settings)
            except Exception as e:      # noqa: BLE001
                self.runtime_error(plugin, f"stream filter '{name}'", e)
                continue
            if flt is not None:
                out.append(FilterSlot(self, plugin, name, flt))
        return out

    # -- programme guide (lindvb.app) -------------------------------------------
    def fetch_epg(self, source, channels):
        """Run one plugin EPG source (``(plugin, name, fetch, interval)``) and
        return ``[(store key, Event)]``; called in a background thread. What
        is not a programme of a known channel is left out."""
        from .epg import Event, clean_event
        plugin, name, fetch, _interval = source
        known = {id(c) for c in channels}
        keys = {c.key: c for c in channels}
        out, bad = [], 0
        try:
            for item in fetch(channels) or ():
                channel, ev = item
                if id(channel) not in known:
                    channel = keys.get(getattr(channel, "key", channel))
                if channel is None or not isinstance(ev, Event) or not ev.title or \
                        ev.duration <= 0:
                    bad += 1
                    continue
                out.append((channel.epg_key, clean_event(ev)))
        except Exception as e:          # noqa: BLE001 - a plugin must not break the guide
            self.runtime_error(plugin, f"EPG source '{name}'", e)
            return out
        if bad:
            self.log(f"Plugin '{plugin}' EPG source '{name}': {bad} entries left out")
        return out

    # -- playback effects (lindvb.player.Player) ------------------------------
    def effects(self, kind):
        """``[(plugin, name, factory)]`` of the ``"audio"`` or ``"video"`` effects."""
        return self.audio_filters if kind == "audio" else self.video_filters

    def effect_enabled(self, kind, name):
        return name in self.settings.get(f"{kind}_effects_on", [])

    def set_effect_enabled(self, kind, name, enabled):
        on = [n for n in self.settings.get(f"{kind}_effects_on", []) if n != name]
        if enabled:
            on.append(name)
        self.settings[f"{kind}_effects_on"] = on

    def make_effects(self, kind):
        """New elements of the switched-on ``kind`` effects, in registration order."""
        out = []
        for plugin, name, factory in self.effects(kind):
            if not self.effect_enabled(kind, name):
                continue
            try:
                element = factory()
            except Exception as e:      # noqa: BLE001 - a plugin must not stop playback
                self.runtime_error(plugin, f"{kind} effect '{name}'", e)
                continue
            if element is None:
                self.runtime_error(plugin, f"{kind} effect '{name}'", "no element")
                continue
            out.append(element)
        return out

    def make_ca_provider(self):
        """Build the configured CA provider, or ``None``.

        Besides the plugin-registered providers this also serves the built-in
        ``"dvbapi"`` and ``"ci"`` providers from :mod:`lindvb.ca`.
        """
        name = self.settings.get("ca_provider", "none")
        if not name or name == "none":
            return None
        if name in self.ca_providers:
            _plugin, factory = self.ca_providers[name]
            return factory(self.settings)
        from . import ca
        return ca.builtin_provider(name, self.settings)


class ObserverTap:
    """A plugin's stream observer as a capture tap: hands it whole packets
    (only those of its PIDs) and detaches it when it raises."""

    def __init__(self, manager, plugin, name, observer, pids=None):
        self.manager, self.plugin, self.name = manager, plugin, name
        self.observer = observer
        self.pids = pids
        self.dead = False
        self._rest = b""

    def __call__(self, data):
        if self.dead:
            return
        data = self._rest + bytes(data)
        start = 0 if data[:1] == bytes((TS_SYNC,)) else data.find(TS_SYNC)
        if start < 0:
            self._rest = b""
            return
        n = (len(data) - start) // TS_PACKET * TS_PACKET
        chunk = data[start:start + n]
        self._rest = data[start + n:]
        if self.pids is not None:
            chunk = b"".join(chunk[i:i + TS_PACKET] for i in range(0, n, TS_PACKET)
                             if ((chunk[i + 1] & 0x1F) << 8 | chunk[i + 2]) in self.pids)
        if not chunk:
            return
        try:
            self.observer.feed(chunk)
        except Exception as e:          # noqa: BLE001 - never stop the stream
            self.dead = True
            self.manager.runtime_error(self.plugin, f"stream observer '{self.name}'", e)

    def close(self):
        close = getattr(self.observer, "close", None)
        try:
            if close is not None:
                close()
        except Exception as e:          # noqa: BLE001
            self.manager.runtime_error(self.plugin, f"stream observer '{self.name}'", e)


class FilterSlot:
    """A plugin's stream filter in a capture's packet loop."""

    def __init__(self, manager, plugin, name, flt):
        self.manager, self.plugin, self.name = manager, plugin, name
        self.filter = flt
        self.dead = False

    def process(self, packet):
        """True: changed, False: drop, None: unchanged. A filter that raises is
        switched off for the rest of this capture."""
        if self.dead:
            return None
        try:
            return self.filter.process(packet)
        except Exception as e:          # noqa: BLE001 - never stop the stream
            self.dead = True
            self.manager.runtime_error(self.plugin, f"stream filter '{self.name}'", e)
            return None

    def close(self):
        close = getattr(self.filter, "close", None)
        try:
            if close is not None:
                close()
        except Exception as e:          # noqa: BLE001
            self.manager.runtime_error(self.plugin, f"stream filter '{self.name}'", e)
