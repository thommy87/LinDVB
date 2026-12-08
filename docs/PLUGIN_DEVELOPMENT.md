# Writing LinDVB plugins

This guide is for people who want to extend LinDVB with their own Python code.
It covers how a plugin is found and loaded, every extension point of the plugin
API with a working example, the objects a plugin gets to see, threading rules,
and how to test and debug a plugin.

For the user's view (where plugins go, how to switch them on and off, the
built-in visualisations and conditional access) see [PLUGINS.md](PLUGINS.md).
How the extension points of plugin API 1.1 (stream observers and filters,
playback effects, GPU shaders, guide sources) came about, and what is not
planned, is in [PLUGIN_EXTENSION_CONCEPT.md](PLUGIN_EXTENSION_CONCEPT.md).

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
10. [Stream observers](#stream-observers)
11. [Stream filters](#stream-filters)
12. [Playback effects](#playback-effects)
13. [Programme guide sources](#programme-guide-sources)
14. [Signal figures](#signal-figures-api-12)
15. [The application object](#the-application-object)
16. [Threading rules](#threading-rules)
17. [Settings, files and translations](#settings-files-and-translations)
18. [Testing and debugging](#testing-and-debugging)
19. [Packaging and distributing](#packaging-and-distributing)
20. [Stability and compatibility](#stability-and-compatibility)

## What a plugin can do today

| You want to … | Supported? | How |
| --- | --- | --- |
| Read a new channel-list format | Yes | `api.add_importer` |
| Add a command to the Plugins menu | Yes | `api.add_menu_action` |
| React to tuning, playback, recordings, reminders, start and quit | Yes | `api.add_hook` |
| Add a radio visualisation drawn with cairo | Yes | `api.add_visualizer(draw=…)` |
| Add a GStreamer visualiser element (goom, wavescope, …) | Yes | `api.add_visualizer(element=…)` |
| Draw a radio visualisation on the graphics card (GLSL shader) | Yes (API 1.1) | `shader` on a drawn style |
| Descramble your own channels with another softcam protocol | Yes | `api.add_ca_provider` |
| Analyse the live transport stream (read only) | Yes (API 1.1) | `api.add_stream_observer` |
| Change the transport stream: change or drop packets | Yes (API 1.1) | `api.add_stream_filter` |
| Insert new packets into the transport stream | No | |
| Add audio or video effects to playback | Yes (API 1.1) | `api.add_audio_filter`, `api.add_video_filter` |
| Add a programme guide source (online service, login, API key) | Yes (API 1.1) | `api.add_epg_source` |
| Read the reception figures (level, C/N, BER, lock) of the live channel | Yes (API 1.2) | `api.add_signal_listener`, `api.signal_stats` |
| Add a new kind of tuner hardware or network tuner | No | not planned, see the concept |
| Add settings pages or OSD elements | No | only through `api.app` (internal, may break) |

DVB EIT, XMLTV, the DVB-I content guide, RadioDNS and Tvheadend guides are built
in; a guide source plugin is meant for what LinDVB does not have.

Example plugins for every supported row live in
[`plugins/examples/`](../plugins/examples/):

| File | Shows |
| --- | --- |
| [`hello_importer.py`](../plugins/examples/hello_importer.py) | an importer and a menu action |
| [`event_logger.py`](../plugins/examples/event_logger.py) | all seven hooks |
| [`ring_spectrum.py`](../plugins/examples/ring_spectrum.py) | a visualisation with a GPU shader and a cairo fallback |
| [`wavescope_styles.py`](../plugins/examples/wavescope_styles.py) | a GStreamer element visualisation with a submenu |
| [`ca_skeleton.py`](../plugins/examples/ca_skeleton.py) | the shape of a CA provider |
| [`ts_monitor.py`](../plugins/examples/ts_monitor.py) | a stream observer (PID and continuity statistics) |
| [`null_packet_filter.py`](../plugins/examples/null_packet_filter.py) | a stream filter (drops null packets) |
| [`playback_effects.py`](../plugins/examples/playback_effects.py) | an audio effect (night mode) and a video effect (black and white) |
| [`json_guide.py`](../plugins/examples/json_guide.py) | a programme guide source |
| [`signal_watch.py`](../plugins/examples/signal_watch.py) | the signal figures: a log of weak reception and a Home Assistant webhook |

They are tested by [`tests/test_plugin_examples.py`](../tests/test_plugin_examples.py)
and [`tests/test_plugin_extensions.py`](../tests/test_plugin_extensions.py).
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
MIN_API = (1, 0)          # optional, the plugin API version it needs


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
  LinDVB keeps running. The same happens when `MIN_API` is newer than the
  plugin API of this LinDVB ("needs plugin API 1.2 (this LinDVB has 1.1)").
* A hook or menu callback that raises is logged and ignored. A visualisation
  that fails shows a status message and falls back to no visualisation.
* A stream observer, stream filter, playback effect or guide source that raises
  is switched off (for that capture, playback or fetch) and its error is shown
  next to the plugin in the plugin manager. The stream and playback go on.

## The plugin API

`register` receives a `lindvb.plugins.PluginAPI`. It is the supported surface:

| Member | Since | Purpose |
| --- | --- | --- |
| `version` | 1.1 | the plugin API version, a tuple such as `(1, 2)` |
| `add_importer(label, extension, loader)` | 1.0 | read a channel-list format |
| `add_menu_action(label, callback)` | 1.0 | add an entry to the Plugins menu |
| `add_hook(event, callback)` | 1.0 | be called on an application event |
| `add_visualizer(name, draw=…, element=…, choices=…)` | 1.0 | add a radio visualisation (a `shader` on the style since 1.1) |
| `add_ca_provider(name, factory)` | 1.0 | add a conditional-access provider |
| `add_stream_observer(name, factory, pids=None)` | 1.1 | read the transport stream |
| `add_stream_filter(name, factory, order=500)` | 1.1 | change or drop transport stream packets |
| `add_audio_filter(name, factory)` | 1.1 | add a playback audio effect |
| `add_video_filter(name, factory)` | 1.1 | add a playback video effect |
| `add_epg_source(name, fetch, interval=21600)` | 1.1 | add a programme guide source |
| `add_signal_listener(callback)` | 1.2 | get the live channel's reception figures, read only |
| `signal_stats()` | 1.2 | the latest reception figures, or `None` |
| `log(message)` | 1.0 | write `[<plugin name>] message` to the log (stderr) |
| `app` | 1.0 | the running application, `None` during `register` |

API 1.0 is what LinDVB 0.24 offered (it had no version number). A plugin that
uses a 1.1 feature sets `MIN_API = (1, 1)`, so an older LinDVB does not load
it; or it checks `getattr(api, "version", (1, 0)) >= (1, 1)` and leaves the
feature out. The same goes for the 1.2 signal figures with `MIN_API = (1, 2)`.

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
| `signal-stats` | `(stats)` | about once a second for a live DVB channel (API 1.2), see [Signal figures](#signal-figures-api-12); starts no shell script |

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

### On the graphics card (API 1.1)

The built-in styles are drawn with OpenGL shaders at the window's full
resolution and the display's frame rate (up to 60 per second). A plugin style
can do the same: give the style class a `shader` attribute with the body of a
GLSL fragment shader (a `main()` that writes `fragColor`).

```python
class RingSpectrum(visuals.Style):
    shader = """
    void main() {
        vec3 col = bg(vec3(0.07, 0.07, 0.085), vec3(0.02, 0.02, 0.03));
        float v = band_at(v_uv.x);
        if (1.0 - v_uv.y < v) col = mix(col, u_accent, 0.8);
        fragColor = vec4(col + dither(), 1.0);
    }
    """

    def draw(self, cr, w, h, f):       # used without OpenGL, or if the shader fails
        ...
```

LinDVB puts the version line (`#version 330 core` or `300 es`) and this
prelude in front of it:

| Name | Type | Meaning |
| --- | --- | --- |
| `v_uv` | `vec2` | position, 0..1, origin top left |
| `u_res` | `vec2` | size in pixels |
| `fragColor` | `vec4` | the output colour |
| `u_time`, `u_dt` | `float` | seconds since the start, since the last frame |
| `u_beat`, `u_bass`, `u_mid`, `u_treble` | `float` | as in `Frame`, 0..1 |
| `u_level` | `vec2` | fast RMS left and right, 0..1 |
| `u_accent` | `vec3` | the theme's accent colour |
| `u_bands` | `int` | number of spectrum bands (48) |
| `band(i)`, `peak(i)` | `float` | band `i` and its peak, 0..1 |
| `band_at(x)` | `float` | the band at `x`, 0..1 across |
| `u_wave_n` | `int` | number of waveform samples |
| `wave_at(x)` | `float` | the waveform at `x`, -1..1 |
| `bg(inner, outer)` | `vec3` | LinDVB's radial background |
| `dither()` | `float` | a little noise against colour banding |

Write GLSL that compiles both as OpenGL 3.3 core and OpenGL ES 3.0 (for
example no implicit int/float conversions). The station name is drawn on top
as with the built-in styles, unless the style sets `keeps_caption = True`.

The `draw` method is still needed: it is used when OpenGL is not available or
switched off (`"visualizer_gpu": false`, `LINDVB_NO_GPU_VIS=1`), and when the
shader does not compile or fails. Then the error goes to the log and only this
style falls back to cairo while it stays selected. LinDVB 0.24 ignores
`shader` and always uses `draw`.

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

## Where the stream extensions sit

Every tuned transponder or stream is a *capture* (`lindvb.tuner.Capture`):
the source (DVB adapter, SAT>IP, HDHomeRun, Tvheadend, internet stream) feeds
a GStreamer pipeline that descrambles, parses and writes the stream into the
timeshift buffer, from which live view, timeshift and recordings read.

```
source ─▶ CA provider ─▶ stream filters ─▶ tsparse ─▶ stream observers
                                                   └▶ buffer (live view, timeshift, recordings)
```

Stream filters therefore change what is watched, buffered and recorded;
observers see the stream as it is buffered. One capture can serve the live view
and recordings of several channels on the same transponder. Captures exist for
live channels only, not for files, and not for internet streams the player opens
directly (without a timeshift buffer).

## Stream observers

```python
def register(api):
    api.add_stream_observer("TS statistics", make_counter)          # all PIDs
    api.add_stream_observer("Teletext", make_reader, pids={0x20})  # only these


def make_counter(channel):
    return Counter() if not channel.radio else None   # None: not for this channel


class Counter:
    def feed(self, packets):          # bytes: whole 188-byte packets
        ...

    def close(self):                  # the capture stopped
        ...
```

`factory(channel)` is called once for every new capture, with the channel it
was tuned for, also for captures that only serve a recording. It returns an
observer or `None`. `feed(packets)` gets whole packets, each starting with the
sync byte `0x47`, after `tsparse` and after the stream filters, only those of
`pids` if given. It runs in GStreamer's streaming thread and gets a copy: it
cannot change the stream. `close()` (optional) is called when the capture
stops. When the user zaps to another channel on the same transponder, the
capture and its observers stay.

Example: [`ts_monitor.py`](../plugins/examples/ts_monitor.py).

## Stream filters

```python
def register(api):
    api.add_stream_filter("Drop null packets", lambda channel, settings: NullFilter(),
                          order=500)


class NullFilter:
    def process(self, packet):        # writable memoryview, 188 bytes
        if ((packet[1] & 0x1F) << 8 | packet[2]) == 0x1FFF:
            return False              # drop it
        return None                   # leave it (True: changed in place)

    def close(self):
        ...
```

`factory(channel, settings)` is called once for every new capture and returns
a filter or `None`. `process(packet)` is called for every packet of the
capture, in the streaming thread, after the CA provider has descrambled it:

| Return | Meaning |
| --- | --- |
| `None` | the packet is left as it is |
| `True` | the filter changed the packet in place |
| `False` | the packet is dropped; later filters do not see it |

Filters run in ascending `order` (default 500). Inserting packets is not
possible. Keep `process` fast: it runs for every packet of the transponder,
in Python. A capture without any stream filter or CA provider has no filter
stage at all, exactly as before API 1.1.

Every filter is on by default. The user can switch each off under
*☰ → Plugins… → Stream filters* (stored as `stream_filters_off` in
`settings.json`). The change applies when a channel is tuned anew; a capture
that is already running (also while zapping within its transponder) keeps the
filters it started with.

Example: [`null_packet_filter.py`](../plugins/examples/null_packet_filter.py).

## Playback effects

```python
def register(api):
    api.add_audio_filter("Night mode", make_compressor)
    api.add_video_filter("Black and white", make_grey)


def make_compressor():
    from gi.repository import Gst
    e = Gst.ElementFactory.make("audiodynamic")
    Gst.util_set_object_arg(e, "mode", "compressor")
    return e
```

`factory()` returns a new GStreamer element with raw audio (`audio/x-raw`) or
raw video (`video/x-raw`) on both pads; a `Gst.Bin` with ghost pads works too.
LinDVB puts an `audioconvert` or `videoconvert` after each effect.

* Audio effects sit in the player's audio filter after the first
  `audioconvert`, before the equaliser and the spectrum analysis, so the meters
  and radio visualisations show their result. They are left out while audio
  pass-through (AC-3/DTS to a receiver) is on, as LinDVB's own audio filters are.
* Video effects sit in the video filter after the picture settings
  (`videobalance`), before the closed-caption overlay.
* They change only what is seen and heard, not the buffer or recordings.

Effects start switched off. The user switches each on and off in the player's
gear menu under *Audio Effects* or *Video Effects* (stored as
`audio_effects_on` / `video_effects_on` in `settings.json`); the pipeline that
is playing is built again at once. Effects apply to every kind of playback:
live TV, internet streams and files.

Example: [`playback_effects.py`](../plugins/examples/playback_effects.py).

## Programme guide sources

DVB EIT, XMLTV (Preferences ▸ EPG ▸ Internet EPG), the DVB-I content guide,
RadioDNS and Tvheadend guides are built in. A guide source plugin is for what
LinDVB does not have: an online service that needs a login or an API key, a
format that changes often, or a source LinDVB cannot ship for legal reasons.

```python
def register(api):
    api.add_epg_source("My service", fetch, interval=3 * 3600)


def fetch(channels):
    from lindvb.epg import Event
    out = []
    for channel in channels:
        for p in ask_my_service(channel.name):          # network, in a thread
            out.append((channel, Event(start=p.start, duration=p.seconds,
                                       title=p.title, description=p.text)))
    return out
```

* `fetch(channels)` gets a snapshot of the channel list and returns pairs of a
  channel (one of those given, or its `key`) and a `lindvb.epg.Event`. It runs
  in a background thread about 25 seconds after the start and then every
  `interval` seconds (at least 300).
* `Event` fields: `start` (Unix time), `duration` (seconds), `title`, and
  optionally `subtitle`, `description`, `genre`, `country`, `year`, `image`,
  `min_age`. Markup in the texts is removed. Entries without a title or
  length, or for unknown channels, are left out (counted in the log).
* The programmes go into the guide as the source *Plugin guides*, stored under
  the channel's guide key. In the automatic order this source comes last: it
  fills the gaps the channel's own guides leave. Under *Preferences ▸ EPG* the
  user can move it up, for all channels or one. Programmes of several guide
  plugins share this source.
* An exception in `fetch` is shown in the plugin manager; the next fetch tries
  again.

Example: [`json_guide.py`](../plugins/examples/json_guide.py).

## Signal figures (API 1.2)

The signal diagnostics (spectrum, dish alignment aid, reception log) are part
of LinDVB. A plugin that wants to act on the reception, for example warn on a
phone, feed Home Assistant or keep its own statistics, reads the figures of
the live channel:

```python
MIN_API = (1, 2)

def register(api):
    api.add_signal_listener(on_signal)

def on_signal(stats):
    # main thread, about once a second; stats is read only
    if stats["margin"] is not None and stats["margin"] < 2.0:
        threading.Thread(target=notify, args=(dict(stats),), daemon=True).start()
```

| Key | Meaning |
| --- | --- |
| `time` | Unix time of the measurement |
| `channel`, `channel_key`, `adapter` | the channel on screen and the tuner |
| `source` | `"dvb-api-v5"` (calibrated DVB API v5 statistics) or `"driver"` (driver scale) |
| `lock`, `status` | the lock, and the frontend's `signal`/`carrier`/`viterbi`/`sync`/`lock` bits |
| `level_dbm` / `level_rel` | signal level in dBm, or relative 0..1 when the driver has no dBm |
| `cnr_db`, `snr_rel` | carrier to noise ratio in dB, or relative 0..1 |
| `ber`, `post_ber` | bit error rate before / after the error correction |
| `unc` | uncorrectable blocks, a running counter (new blocks = picture errors) |
| `quality` | LinDVB's quality figure 0..1 (the quality bar of the OSD) |
| `required_cn`, `margin` | C/N the modulation needs and the margin above it, in dB |

Unknown figures are `None`. The mapping cannot be changed and the figures are
a copy: a plugin cannot tune or change the tuner through them.
`api.signal_stats()` gives the latest figures (or `None` when no DVB channel
plays), for a plugin that looks only now and then, from a menu action for
example. `add_hook("signal-stats", callback)` is the same as
`add_signal_listener`. Unlike the other events it starts no script in
`~/.config/lindvb/hooks/` (it comes every second), and a listener that raises
is shown in the plugin manager once instead of every second.

Internet channels have no tuner, so they send no figures. The figures are
measured only while a DVB channel plays and something wants them (the
reception log, the weak-signal warning or a listener); without a listener a
plugin costs nothing here.

Example: [`signal_watch.py`](../plugins/examples/signal_watch.py).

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
* `CAProvider.process_packet`, stream observers (`feed`) and stream filters
  (`process`) run in GStreamer's streaming thread. Never touch GTK there; use
  a lock for shared data and `GLib.idle_add` for the UI.
* A guide source's `fetch` runs in a thread of its own; it may block on the
  network, but must not touch GTK.
* Playback effect factories and shaders run in the GTK main thread.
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
  instead of a tuner, which is handy for CA providers, stream observers and
  stream filters.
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
  `epg.Event`, `audioviz.Frame`, `ca.CAProvider`, the observer, filter and
  guide source interfaces, the signal figures and the shader prelude are the
  supported interface.
* `api.version` / `lindvb.plugins.API_VERSION` is `(1, 2)`. Additions raise the
  minor number, incompatible changes the major number; both go in the release
  notes. Set `MIN_API` to the version whose features you use.
* Everything reached through `api.app`, `capture.add_tap` and other LinDVB
  modules is internal and can change in any version.
