# Writing LinDVB plugins

This guide is for people who want to extend LinDVB with their own Python code.
It covers how a plugin is found and loaded, every extension point of the plugin
API with a working example, the objects a plugin gets to see, threading rules,
and how to test and debug a plugin.

For the user's view (where plugins go, how to switch them on and off, the
built-in visualisations and conditional access) see [PLUGINS.md](PLUGINS.md).
For extension points that do not exist yet (stream filters, tuner backends)
see [PLUGIN_EXTENSION_CONCEPT.md](PLUGIN_EXTENSION_CONCEPT.md).

## Contents

1. [What a plugin can do today](#what-a-plugin-can-do-today)
2. [Anatomy of a plugin](#anatomy-of-a-plugin)
3. [Loading, enabling and errors](#loading-enabling-and-errors)
4. [The plugin API](#the-plugin-api)
5. [Channel-list importers](#channel-list-importers)
6. [Menu actions](#menu-actions)
7. [Life-cycle hooks](#life-cycle-hooks)
8. [Radio visualisations](#radio-visualisations)
9. [Conditional-access providers](#conditional-access-providers)
10. [Reading the transport stream](#reading-the-transport-stream)
11. [The application object](#the-application-object)
12. [Threading rules](#threading-rules)
13. [Settings, files and translations](#settings-files-and-translations)
14. [Testing and debugging](#testing-and-debugging)
15. [Packaging and distributing](#packaging-and-distributing)
16. [Stability and compatibility](#stability-and-compatibility)

## What a plugin can do today

| You want to … | Supported? | How |
| --- | --- | --- |
| Read a new channel-list format | Yes | `api.add_importer` |
| Add a command to the Plugins menu | Yes | `api.add_menu_action` |
| React to tuning, playback, recordings, reminders, start and quit | Yes | `api.add_hook` |
| Add a radio visualisation drawn with cairo | Yes | `api.add_visualizer(draw=…)` |
| Add a GStreamer visualiser element (goom, wavescope, …) | Yes | `api.add_visualizer(element=…)` |
| Descramble your own channels with another softcam protocol | Yes | `api.add_ca_provider` |
| Analyse the live transport stream (read only) | Unofficial | `capture.add_tap` from the `channel-tuned` hook |
| Change the transport stream (PID filter, remux, inject) | No | only for encrypted channels, via a CA provider; see the concept |
| Add audio or video filters to playback | No | see the concept |
| Add a new kind of tuner hardware or network tuner | No | see the concept |
| Draw a visualisation with OpenGL shaders | No | plugin styles are drawn with cairo |
| Add EPG sources, settings pages, OSD elements | No | only through `api.app` (internal, may break) |

Example plugins for every supported row live in
[`plugins/examples/`](../plugins/examples/):

| File | Shows |
| --- | --- |
| [`hello_importer.py`](../plugins/examples/hello_importer.py) | an importer and a menu action |
| [`event_logger.py`](../plugins/examples/event_logger.py) | all seven hooks |
| [`ring_spectrum.py`](../plugins/examples/ring_spectrum.py) | a drawn (cairo) visualisation |
| [`wavescope_styles.py`](../plugins/examples/wavescope_styles.py) | a GStreamer element visualisation with a submenu |
| [`ca_skeleton.py`](../plugins/examples/ca_skeleton.py) | the shape of a CA provider |
| [`ts_monitor.py`](../plugins/examples/ts_monitor.py) | reading the transport stream through a tap |

They are tested by [`tests/test_plugin_examples.py`](../tests/test_plugin_examples.py).
To try them all at once:

```sh
LINDVB_PLUGIN_PATH=/path/to/lindvb/plugins/examples lindvb
```

## Anatomy of a plugin

A plugin is either a single file `<name>.py` or a package folder
`<name>/__init__.py`. LinDVB looks for plugins in, in this order:

1. `~/.local/share/lindvb/plugins/` (`$XDG_DATA_HOME/lindvb/plugins`), created at
   start-up and opened by *Plugins → Manage Plugins… → Open Plugin Folder*
2. every folder in `LINDVB_PLUGIN_PATH` (separated by `:`)
3. the add-ons that ship inside LinDVB (`lindvb/addons/`, skipped with
   `LINDVB_NO_BUNDLED_PLUGINS=1`)

When two folders hold a plugin of the same name, the first one wins, so a user
plugin can replace a bundled add-on. Names starting with `.` or `_` are
ignored.

The smallest plugin:

```python
# ~/.local/share/lindvb/plugins/hello.py
"""Says hello from the Plugins menu."""   # shown in the plugin manager

NAME = "Hello"            # optional, defaults to the module name
VERSION = "1.0"           # optional, shown in the plugin manager


def register(api):
    api.add_menu_action("Say hello", lambda app: app.window.set_status("Hello!"))
```

`register(api)` is required. It runs once at start-up, before the main window
exists, and should only announce what the plugin provides. Do the real work in
the callbacks.

Import LinDVB modules (`lindvb.channels`, `lindvb.visuals`, …) and GStreamer
inside functions rather than at the top of the file, as the examples do. That
keeps start-up fast and lets the plugin load in tests without GTK.

## Loading, enabling and errors

* Plugins load at start-up, before the main window is built. There is no
  reloading: restart LinDVB after changing a plugin.
* *☰ → Plugins…* lists every plugin with an on/off switch. Switched-off
  plugins are stored as module names in `plugins_disabled` in `settings.json`
  and are skipped at the next start. `"plugins_enabled": false` switches off
  all of them.
* If importing the module or `register` raises, the plugin is skipped, the
  error is shown in the plugin manager and the traceback goes to the log.
  LinDVB keeps running.
* A hook or menu callback that raises is logged and ignored. A visualisation
  that fails shows a status message and falls back to no visualisation.

## The plugin API

`register` receives a `lindvb.plugins.PluginAPI`. It is the supported surface:

| Member | Purpose |
| --- | --- |
| `add_importer(label, extension, loader)` | read a channel-list format |
| `add_menu_action(label, callback)` | add an entry to the Plugins menu |
| `add_hook(event, callback)` | be called on an application event |
| `add_visualizer(name, draw=…, element=…, choices=…)` | add a radio visualisation |
| `add_ca_provider(name, factory)` | add a conditional-access provider |
| `log(message)` | write `[<plugin name>] message` to the log (stderr) |
| `app` | the running application, `None` during `register` |

Keep the `api` object if you need `api.app` later; it is filled in once the
application is built.

## Channel-list importers

```python
def register(api):
    api.add_importer("Foo lists (*.foo)", ".foo", load_foo)


def load_foo(path):
    from lindvb.channels import Channel
    channels = []
    ...
    return channels          # list[lindvb.channels.Channel]
```

* `extension` is matched case-insensitively against the file suffix. The first
  plugin that registered it wins, and plugin importers come before LinDVB's
  own formats, so a plugin can also take over a format LinDVB already reads.
* The importer is used by *☰ → Import Channel List…* and by
  `lindvb --import file.foo`. The `label` is stored but not shown yet.
* Raise `ValueError` (or `OSError`) with a readable message for a broken file:
  the user sees it in the error dialog. Any other exception is shown the same
  way.
* The returned channels are merged into the channel list by their `key` (see
  below): an existing channel with the same key is updated, the rest is added.
* Unlike an M3U file imported directly, a plugin import is not remembered as an
  updatable IPTV list.

### The `Channel` object

`lindvb.channels.Channel` is a dataclass. The fields a plugin usually fills in:

| Field | Meaning |
| --- | --- |
| `name` | channel name |
| `delsys` | `"dvb-s"`, `"dvb-s2"`, `"dvb-c"`, `"dvb-t"`, `"dvb-t2"`, `"atsc"`, … (GStreamer `dvbsrc` names), or `"iptv"` |
| `url` | stream address, for `iptv` |
| `root`, `category` | satellite or network, and provider or bouquet (used for grouping) |
| `frequency` | kHz |
| `polarity` | `"h"` or `"v"` (satellite) |
| `symbol_rate` | kBd |
| `modulation`, `fec` | `dvbsrc` names, default `"auto"` |
| `bandwidth_hz`, `stream_id`, `diseqc` | terrestrial bandwidth, multistream id (-1 none), DiSEqC port (-1 none) |
| `sid`, `tsid`, `onid` | service, transport stream and original network id |
| `pmt_pid`, `pcr_pid`, `video_pid`, `audio_pids`, `teletext_pid`, `subtitle_pids` | PIDs (0 = learn from the stream) |
| `radio`, `encrypted` | flags |
| `number`, `favourite` | channel number and favourite flag |
| `tvg_id`, `tvg_name`, `logo_url` | IPTV guide id and logo |

Many more fields exist for DVB-I, Tvheadend, catch-up and so on; leave them at
their defaults. `channel.key` is the stable identifier used for favourites,
EPG and timers: `"url:<url>"` for IPTV, `"<delsys>:<frequency>:<polarity>:<sid>"`
for broadcast channels.

## Menu actions

```python
api.add_menu_action("Export as Foo…", export_foo)

def export_foo(app):
    ...
```

The entry appears in the *Plugins* menu of the main window and in the plugin
manager. `callback(app)` gets the running application and runs in the GTK main
thread.

## Life-cycle hooks

```python
api.add_hook("channel-tuned", on_tuned)

def on_tuned(channel, capture):
    ...
```

| Event | Callback | When |
| --- | --- | --- |
| `startup` | `()` | the application and its tuners, timers and EPG are built, before the window shows |
| `shutdown` | `()` | the application quits |
| `channel-tuned` | `(channel, capture)` | a live channel was tuned; `capture` is the `lindvb.tuner.Capture` feeding it, or `None` for an internet stream that the player opens directly (without timeshift buffer) |
| `playback-stopped` | `(channel)` | the user stopped playback; `channel` is `None` when a file was playing |
| `recording-started` | `(channel, info)` | a recording starts; `info = {"title": str, "file": str}` |
| `recording-stopped` | `(channel, info)` | a recording ended, same `info` |
| `reminder` | `(reminder)` | an EPG reminder fires; `reminder.channel_name`, `.title`, `.start` (Unix time), `.duration` |

`channel-tuned` is not sent for files. Switching from one channel to another
sends `channel-tuned` again without a `playback-stopped` in between.

The same events also start the user's shell scripts in `~/.config/lindvb/hooks/`
(see `lindvb/hooks.py`), so simple automation does not need a plugin at all.

Example: [`event_logger.py`](../plugins/examples/event_logger.py).

## Radio visualisations

While a radio channel or an audio-only file plays, the picture area shows a
visualisation. A plugin can add two kinds; the name appears under
*☰ → Radio Visualisation* and in the **V** cycle.

### Drawn with cairo

```python
def register(api):
    api.add_visualizer("Ring spectrum", draw=make_style)


def make_style():
    from lindvb import visuals

    class RingSpectrum(visuals.Style):
        def draw(self, cr, w, h, f):
            visuals.background(cr, w, h)
            ...                                 # draw with cairo
            visuals.caption(cr, w, h, f.caption)

    return RingSpectrum()
```

`draw` is called with a factory: LinDVB calls `make_style()` each time the user
picks the visualisation (a class works as factory too). The returned object
should subclass `lindvb.visuals.Style`: the window and the now-playing overlay
read attributes it defines (`overlay_layout()`, `keeps_caption`, `font`, …).

`draw(cr, width, height, frame)` is called about 30 times a second in the GTK
main thread, with a cairo context sized to the
widget. Keep it fast: no file or network access. `frame` is a
`lindvb.audioviz.Frame`:

| Field | Meaning |
| --- | --- |
| `bands` | 48 log-spaced spectrum bands, 0..1 |
| `peaks` | the held and falling peaks of `bands` |
| `level` | fast RMS per channel, 0..1 |
| `vu` | VU-ballistic RMS per channel, dBFS |
| `peak_db` | peak level per channel, dBFS |
| `wave` | the latest waveform, -1..1 |
| `pcm` | 512 consecutive samples per channel, -1..1 |
| `bass`, `mid`, `treble` | band energies, 0..1 |
| `beat` | 0..1, jumps on bass hits and decays |
| `t`, `dt` | seconds since start and since the previous frame |
| `accent` | the theme's accent colour `(r, g, b)` |
| `caption` | station name |
| `song` | `"artist – title"` when known |
| `silent` | no audio at the moment |

Useful helpers in `lindvb.visuals`: `background(cr, w, h)`, `caption(cr, w, h,
text, alpha=…)`, `footer(cr, w, h, text)` and `rgb("#rrggbb")`. The built-in styles in
[`lindvb/visuals.py`](../lindvb/visuals.py) are written the same way and are the
best reference.

Example: [`ring_spectrum.py`](../plugins/examples/ring_spectrum.py).

### A GStreamer element

```python
def register(api):
    api.add_visualizer("Wavescope", element=make, choices=lambda: ["dots", "lines"])


def make(style="lines"):
    from gi.repository import Gst
    e = Gst.ElementFactory.make("wavescope")
    Gst.util_set_object_arg(e, "style", style)
    return e
```

`element()` returns a GStreamer audio visualiser (audio in, raw video out) that
playbin renders into the video area, such as `goom`, `monoscope`, `wavescope`,
`spectrascope` or `synaescope`. Return a new element on every call.

With `choices`, the menu entry gets a submenu. `choices()` returns a list of
strings; a `/` nests one under its parent (`"Dancer"`, `"Dancer/Aurora"`). The
picked one is passed as `element(choice)`, and *all* calls `element()`.
`choices` only works with `element`.

Example: [`wavescope_styles.py`](../plugins/examples/wavescope_styles.py).

## Conditional-access providers

A CA provider supplies control words for channels the user subscribes to with
their own card, and descrambles the stream. LinDVB ships `dvbapi` (OSCam) and
`ci` (CI module). A plugin can add another, for example for a different
softcam protocol. LinDVB does not accept providers for key emulation,
card-sharing or anything that circumvents access control; see
[PLUGINS.md](PLUGINS.md#conditional-access-descrambling-your-own-channels).

```python
def register(api):
    api.add_ca_provider("mycam", lambda settings: MyProvider(settings))
```

The name becomes selectable under *Preferences → Conditional access* and as
`"ca_provider"` in `settings.json`. The factory is called with the settings
whenever a capture of an encrypted channel needs a provider. The provider
subclasses `lindvb.ca.CAProvider`:

| Method | Called |
| --- | --- |
| `start(channel, pmt_section=None)` | once per tuned encrypted service |
| `set_pmt(pmt_section)` | with the PMT section (bytes) once it is seen in the stream |
| `process_packet(packet)` | for every 188-byte TS packet, in the streaming thread; descramble in place (`packet` is a writable memoryview) and return `True` if it changed |
| `stop()` | when the service is released |
| `status` | property, a short text for the UI |
| `pmt_pid` | attribute, set by the capture when the PMT PID came from the PAT |

`process_packet` runs for every packet of the transponder, so it must be fast.
Look at `DvbApiProvider` in [`lindvb/ca.py`](../lindvb/ca.py) for a complete
implementation (section filters, ECM/EMM handling, libdvbcsa).

Example: [`ca_skeleton.py`](../plugins/examples/ca_skeleton.py).

## Reading the transport stream

There is no stream API yet, but the `capture` passed to `channel-tuned` (when
it is not `None`) has
`add_tap(fn)` and `remove_tap(fn)`. `fn(data)` gets a copy (`bytes`) of every
buffer of the transport stream after `tsparse`, in GStreamer's streaming
thread. Buffers need not start or end on a packet boundary. The tap cannot
change the stream.

```python
def on_tuned(channel, capture):
    capture.add_tap(counter)          # remove it again on the next tune/stop
```

This is how LinDVB's own channel analysis works. It is not part of the
supported API and may change; the concept proposes a supported replacement.

Example: [`ts_monitor.py`](../plugins/examples/ts_monitor.py).

## The application object

`api.app` (and the `app` passed to menu actions) is the running
`lindvb.app.LinDVBApp`. It gives full access, but everything below `api` is
internal and can change between versions. Commonly useful:

| Attribute | What |
| --- | --- |
| `app.settings` | `lindvb.config.Settings`, a dict; `app.settings.save()` writes it |
| `app.db` | `lindvb.channels.ChannelDB`; `app.db.channels` is the channel list, `app.db.save()` |
| `app.favs` | the favourites lists |
| `app.epg` | the EPG store |
| `app.tuners` | `lindvb.tuner.TunerManager` |
| `app.timers` | timers and recordings |
| `app.window` | the main window (`None` before it shows); `app.window.set_status(text)` shows a message in the status bar |
| `app.plugins` | the `PluginManager` |

## Threading rules

* `register`, hooks, menu actions, importers and drawn visualisations run in
  the GTK main thread. Anything that takes longer than a few milliseconds
  (network, large files) belongs in a thread; hand results back with
  `GLib.idle_add(fn)`.
* `CAProvider.process_packet` and stream taps run in GStreamer's streaming
  thread. Never touch GTK there; use a lock for shared data and
  `GLib.idle_add` for the UI.
* A blocking callback freezes the user interface or stalls the stream.

## Settings, files and translations

* Store plugin settings in `app.settings` under keys with your plugin's prefix
  (`"myplugin_server"`), and call `app.settings.save()`. Unknown keys are kept.
* Put data files in your own folder below `$XDG_DATA_HOME/lindvb/` or next to
  the plugin, not inside the LinDVB installation (it is read-only in AppImage,
  Flatpak and Snap).
* LinDVB's translations do not cover plugin strings. A plugin can use its own
  `gettext` catalogue or stay in English.

## Testing and debugging

* Start LinDVB from a terminal: `api.log` messages, load errors and tracebacks
  go to stderr.
* Point `LINDVB_PLUGIN_PATH` at your working copy so you do not have to copy
  files after each change.
* Set `LINDVB_NO_BUNDLED_PLUGINS=1` to load only your plugins.
* `LINDVB_TEST_TS=/path/to/recording.ts` replays a recorded transport stream
  instead of a tuner, which is handy for CA providers and stream taps.
* Plugins can be tested without GTK: build a `lindvb.plugins.PluginManager`,
  call `load_all()`, and call the registered callbacks with fake objects.
  [`tests/test_plugin_examples.py`](../tests/test_plugin_examples.py) does
  exactly that for the examples.

## Packaging and distributing

A plugin is distributed as the `.py` file or the package folder. The user
copies it into the plugin folder; *Plugins → Manage Plugins… → Open Plugin
Folder* opens the right one. It is `~/.local/share/lindvb/plugins/` for the
native packages and the AppImage, but the sandboxed builds have their own data
folder: `~/.var/app/io.github.thommy87.LinDVB/data/lindvb/plugins/` for the
Flatpak and `~/snap/lindvb/current/.local/share/lindvb/plugins/` for the Snap. Third-party Python packages are not
installed for a plugin; in the AppImage, Flatpak and Snap only the bundled
modules are available, so prefer the standard library, GStreamer and what
LinDVB already uses.

Plugins run inside the LinDVB process with the user's rights. Tell your users
what the plugin does, and only install plugins you trust.

## Stability and compatibility

* `PluginAPI`, the hook events and their arguments, `Channel` fields,
  `audioviz.Frame` and `ca.CAProvider` are the supported interface. They are
  meant to stay compatible; a change to them belongs in the release notes.
* Everything reached through `api.app`, `capture.add_tap` and other LinDVB
  modules is internal.
* There is no API version number yet. Check for a feature with `hasattr(api,
  "add_…")` if you want to support several LinDVB versions.
