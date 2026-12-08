# Plugins and conditional access

LinDVB can be extended with plugins and
can descramble the encrypted channels **you are entitled to** with your own
subscription card.

## Plugins

A plugin is a Python file (or a package folder with `__init__.py`) placed in a
plugin directory:

* `~/.local/share/lindvb/plugins/` (i.e. `$XDG_DATA_HOME/lindvb/plugins`)
* any folder listed in the `LINDVB_PLUGIN_PATH` environment variable
  (`os.pathsep`-separated)

LinDVB creates `~/.local/share/lindvb/plugins/` at startup, and
*Plugins → Manage Plugins…* has an *Open Plugin Folder* button for it. The add-ons
that ship with LinDVB (such as the GOOM visualisation) live inside the
application and need nothing copied there.

Plugins are not Enigma2 packages: an `.ipk` (for example an OSCam build for a
set-top box) is not a LinDVB plugin. A softcam such as OSCam runs as its own
program, and LinDVB talks to it over the DVBAPI socket (Preferences →
Conditional access).

Each plugin defines a `register(api)` function and, optionally, `NAME`,
`VERSION` and `MIN_API` (the plugin API version it needs, see below):

```python
NAME = "My importer"
VERSION = "1.0"

def register(api):
    api.add_importer("Foo lists (*.foo)", ".foo", load_foo)   # channel importer
    api.add_ca_provider("mycam", make_provider)               # CA provider
    api.add_hook("channel-tuned", on_tuned)                   # life-cycle hook
    api.add_menu_action("Do something", lambda app: ...)      # Plugins menu entry
    api.add_visualizer("My scope", draw=MyStyle)              # radio visualisation
    api.add_stream_observer("Stats", make_observer)           # read the stream
    api.add_stream_filter("Drop PID", make_filter)            # change the stream
    api.add_audio_filter("Night mode", make_compressor)       # playback effect
    api.add_epg_source("My service", fetch_guide)             # programme guide
    api.add_signal_listener(on_signal)                        # reception figures
```

The `api` object (`lindvb.plugins.PluginAPI`) is the whole surface a plugin
uses:

| Method | Purpose |
| --- | --- |
| `add_importer(label, ext, loader)` | `loader(path) -> list[Channel]` for a new channel-list format |
| `add_ca_provider(name, factory)` | `factory(settings) -> CAProvider` selectable as `ca_provider` |
| `add_hook(event, callback)` | `startup`, `shutdown`, `channel-tuned(channel, capture)`, `playback-stopped(channel)`, `recording-started(channel, info)`, `recording-stopped(channel, info)`, `reminder(reminder)`, `signal-stats(stats)` (API 1.2) |
| `add_menu_action(label, callback)` | `callback(app)` from the Plugins menu |
| `add_visualizer(name, draw=… \| element=…, choices=…)` | a radio visualisation, see below |
| `add_stream_observer(name, factory, pids=None)` | read the transport stream of every live capture (API 1.1) |
| `add_stream_filter(name, factory, order=500)` | change or drop packets of the transport stream (API 1.1) |
| `add_audio_filter(name, factory)`, `add_video_filter(name, factory)` | playback effects, switched on in the player menu (API 1.1) |
| `add_epg_source(name, fetch, interval=…)` | a programme guide source, e.g. an online service (API 1.1) |
| `add_signal_listener(callback)`, `signal_stats()` | the reception figures of the live channel, read only, see below (API 1.2) |
| `version` | the plugin API version, `(1, 2)` (API 1.1) |
| `app` / `log(msg)` | the running application, and logging |

**Writing a plugin:** the developer guide
[PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md) describes every extension point,
the objects plugins get, threading, testing and debugging, with working
examples for each in [`plugins/examples/`](../plugins/examples/). How the
API 1.1 extension points were designed, and what is not planned (new tuner
hardware), is in [PLUGIN_EXTENSION_CONCEPT.md](PLUGIN_EXTENSION_CONCEPT.md).
Plugins run inside the LinDVB process, so **only install plugins you trust**.
Manage them under **☰ → Plugins…**: each installed plugin has an on/off switch
(stored as `plugins_disabled` in `settings.json`, applied at the next start),
plugins that failed to load or whose extensions failed show the error, stream
filters can be switched off one by one, and plugin menu actions can be run from
there. Playback effects of plugins are switched on in the player's gear menu
under *Audio Effects* and *Video Effects*.

## Signal figures (API 1.2)

Spectrum, dish alignment aid and the reception log are built into LinDVB
(☰ ▸ Signal Diagnostics). For what goes beyond them, such as an alert on the
phone, a Home Assistant sensor or a long-term database, plugins can read the
reception figures of the live channel:

```python
MIN_API = (1, 2)

def register(api):
    api.add_signal_listener(on_signal)

def on_signal(stats):
    if not stats["lock"] or (stats["margin"] is not None and stats["margin"] < 2):
        ...                                   # hand slow work to a thread
```

`callback(stats)` runs in the GTK main thread about once a second while a
satellite, cable or terrestrial channel plays (local tuner, SAT>IP or
HDHomeRun). `stats` is a read-only mapping: `time`, `channel`, `channel_key`,
`adapter`, `source` (`"dvb-api-v5"` or `"driver"`), `lock`, `status` (the
frontend's signal/carrier/viterbi/sync/lock bits) and, where the tuner reports
them, `level_dbm` or `level_rel` (0..1), `cnr_db`, `snr_rel`, `ber`,
`post_ber`, `unc` (uncorrectable blocks, a running counter), `quality`
(0..1), `required_cn` and `margin` (dB); unknown figures are `None`.
`api.signal_stats()` returns the latest figures (or `None` when no DVB channel
plays) for plugins that look now and then instead. The figures are read only:
a plugin cannot tune or change anything through them. `add_hook("signal-stats",
callback)` does the same; unlike the other events it starts no shell script.
Example: [`signal_watch.py`](../plugins/examples/signal_watch.py) (log of weak
reception and a webhook for Home Assistant).

## Radio visualisations

While a radio channel or an audio-only file plays, LinDVB shows a visualisation
instead of the empty picture. Pick it under **☰ → Radio Visualisation** or cycle
with **V**. Built in are *Glow waves*, *Nebula particles* and *Goom HD* (modern),
the *LED spectrum analyser*, *VU meters* and an *Oscilloscope* (classic), and
*Off*, which just shows the station name.

The built-in styles are drawn on the graphics card (OpenGL 3.3 or OpenGL ES 3.0,
through the `Gtk.GLArea` GTK already provides) at the window's full resolution
and at the display's frame rate, so full screen costs almost no CPU. *Goom HD*
runs the original GOOM 2k4 logic (ported to Python in `lindvb/goom.py`: beat
detection, the eight states, the zoom filter modes and their smooth switching,
the scope lines, 3D tentacles, fireworks and the IFS fractal) at GOOM's own 30
frames per second, and draws it with shaders natively at the screen's
resolution instead of scaling up a 320x200 picture: the displacement field,
blur and fade of GOOM's zoom filter are computed per screen pixel, the IFS and
the tentacles in vertex shaders, and the lines are smooth. Without OpenGL, or with `"visualizer_gpu": false` in
`settings.json` (or the environment variable `LINDVB_NO_GPU_VIS=1`), every
style is drawn with cairo as before. A plugin can add two kinds:

* **Drawn** — `api.add_visualizer("My scope", draw=factory)`. `factory()` returns
  an object with `draw(cr, width, height, frame)`, called about 30 times a second
  with a cairo context and a `lindvb.audioviz.Frame`: `bands` (48 log-spaced
  spectrum bands, 0..1, with falling `peaks`), `level` and `vu` per channel,
  `wave` (the latest waveform, -1..1), `bass`/`mid`/`treble`, `beat`, `t`, `dt`,
  the theme `accent` colour and a `caption` (station name). The built-in styles in
  [`lindvb/visuals.py`](../lindvb/visuals.py) are written exactly this way (their
  GPU versions are in [`lindvb/ui/gpuvisuals.py`](../lindvb/ui/gpuvisuals.py)).
  A plugin style is drawn with cairo, or on the graphics card when it also
  brings a GLSL `shader` (API 1.1, see
  [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md#on-the-graphics-card-api-11)).
* **GStreamer element** — `api.add_visualizer("My vis", element=factory)`.
  `factory()` returns an audio visualiser element (audio in, video out) that
  playbin renders into the video area, like `goom` or `monoscope`.
  With `choices=fn` the entry gets a submenu: `fn()` returns a list of variants
  (a "/" nests one under its parent, e.g. `"Dancer"`, `"Dancer/Aurora"`) and the
  picked one is passed as `factory(choice)`; "all" calls `factory()`.

### GOOM

The original **GOOM** from gst-plugins-good, offered by a bundled add-on up to
version 0.15, has been taken out: the built-in *Goom HD* runs the same logic
and draws it sharply at full resolution. A plugin can still offer it with
`element=lambda: Gst.ElementFactory.make("goom")`.

projectM (MilkDrop) was offered up to version 0.14 and has been taken out:
with libprojectM 4.1 and gst-projectm it stayed black, showed only fragments
or froze on many systems. It can come back once those projects have fixed it.

## Conditional access (descrambling your own channels)

LinDVB contains **no decryption keys and breaks no encryption**. It descrambles
only with control words produced by a conditional-access client that **you** run
against **your own** subscription smart card — exactly the way tvheadend, VDR and
enigma2 do. Choose the provider under **Preferences → Conditional access**:

### External softcam (DVBAPI / OSCam) — `ca_provider = "dvbapi"`

Step-by-step setup, OSCam configuration and troubleshooting:
[SOFTCAM.md](SOFTCAM.md).

For a card in a card reader driven by a softcam such as OSCam. OSCam reads your
subscription card, LinDVB connects to its DVBAPI socket, runs the section
filters OSCam asks for, forwards the ECM/EMM sections, and applies the control
words OSCam returns. Software descrambling uses **libdvbcsa** (install
`libdvbcsa1` / `libdvbcsa` from your distribution; without it encrypted channels
stay scrambled).

Point LinDVB at the socket your softcam exposes:

* `ca_dvbapi_socket` — a Unix socket path (OSCam default `/tmp/camd.socket`,
  configured in OSCam's `[dvbapi]` section with `boxtype = pc`), or `host:port`
  for a network socket.

### Hardware CI / CI+ module — `ca_provider = "ci"`

For a Common Interface module (with your subscription card) plugged into the
tuner. The module descrambles in hardware. LinDVB talks EN 50221 to it through the
adapter's CA device (transport and session layers, resource manager, application
information, CA support, date-time and MMI) and sends it the CA PMT of the tuned
channel.

* `ca_ci_adapter`, `ca_ci_device` — select `/dev/dvb/adapterN/caM`.

**CAM menu.** **☰ → CAM Menu (CI Module)…** opens the module's own menus: smart
card information, parental control, language and whatever else the module offers.
Menus and lists are shown as lists, questions such as a PIN prompt as an input
field (hidden for PINs). When the module asks something by itself, for example a
PIN for an age-restricted programme, the window opens on its own.

CI+ host authentication is not implemented, because it needs licensed host
certificates; CI+ modules work as far as they also operate in plain CI mode.

### None — `ca_provider = "none"` (default)

No descrambling; encrypted channels are listed but stay scrambled.

### Plugin providers

A plugin can register additional providers (for a different softcam protocol,
for example) with `add_ca_provider`; the registered name then becomes selectable
as `ca_provider`. A provider subclasses `lindvb.ca.CAProvider` and supplies
control words for the stream.

> **Scope.** This is for watching channels you subscribe to, with your own card.
> LinDVB does not bundle, and will not be extended with, decryption keys, key
> emulation, card-sharing servers, or any means of circumventing access control
> without a valid subscription.
