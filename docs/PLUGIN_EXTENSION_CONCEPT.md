# Concept: stream filters, playback effects, GPU shaders and guide sources

Status: **parts 1a to 1d and the guide sources are implemented** as plugin API
1.1. Tuner backends (part 2) are **not planned**. How to use what exists is in
[PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md); this document keeps the design
and the decisions behind it.

## Overview

| Part | Content | Status |
| --- | --- | --- |
| 1a | `api.version`, `MIN_API`, stream observers | implemented (API 1.1) |
| 1b | transport stream filters | implemented (API 1.1) |
| 1c | playback audio and video effects | implemented (API 1.1) |
| 1d | GPU shaders for plugin visualisations | implemented (API 1.1) |
| 3 | programme guide sources | implemented (API 1.1) |
| 2 | tuner backends for new hardware | not planned |

## Where things sit

```
Capture (lindvb/tuner.py), one per tuned transponder or stream:

  source ──▶ [descramble: CA provider, then stream filters] ──▶ tsparse ──▶ [tracks] ──▶ multifilesink
                                                                    │                      │
                                                     probes: EIT, AIT, provider EPG,       segment store
                                                     taps, stream observers                (timeshift, recordings)

Player (lindvb/player.py), reads the segment store (or a file / URL):

  appsrc ──▶ playbin ── video-filter: videoconvert, deinterlace, videobalance, videoconvert,
                                      [video effects, each + videoconvert], caption overlay
                     ── audio-filter: audioconvert, [audio effects, each + audioconvert],
                                      tee (loudness), equaliser, spectrum
                     ── vis-plugin   (GStreamer visualisations)

Visualisation area (lindvb/ui/visualizer.py):
  built-in style ─▶ its GPU renderer      plugin style with shader ─▶ ShaderRenderer
  anything else, or no OpenGL ─▶ style.draw() with cairo
```

## Part 1: stream filters

### 1a. API version and stream observers

```python
api.version                                    # (1, 1)
MIN_API = (1, 1)                               # in the plugin module
api.add_stream_observer(name, factory, pids=None)
# factory(channel) -> observer or None
# observer.feed(packets: bytes)   # whole 188-byte packets, streaming thread
# observer.close()                # optional, when the capture stops
```

* `API_VERSION` lives in `lindvb.plugins`. API 1.0 is what LinDVB 0.24 had.
  A plugin with a newer `MIN_API` is not loaded and the plugin manager says
  which version it needs.
* Each new capture asks every observer factory; the observers are attached as
  capture taps on the `tsparse` source pad (`lindvb.plugins.ObserverTap`).
  The tap aligns the data to whole packets and passes only the requested
  PIDs. Captures for recordings get observers too.
* An observer stays with its capture until the capture stops, also when the
  user zaps to another service on the same transponder (the capture is kept
  then). Closing it on every zap, as first proposed, would have made
  statistics per transponder impossible.
* An observer that raises is detached for that capture and its error is
  shown in the plugin manager (`PluginManager.runtime_errors`).

### 1b. Transport stream filters

```python
api.add_stream_filter(name, factory, order=500)
# factory(channel, settings) -> filter or None
# filter.process(packet: memoryview) -> True (changed) | False (drop) | None
# filter.close()                  # optional
```

* Position: the `identity` element in front of `tsparse` that already served
  the CA provider. It is now created when the capture has a CA provider **or**
  at least one stream filter; without both the pipeline is exactly the one of
  LinDVB 0.24 (tested: the buffered stream is byte for byte the input).
* Inside the probe (`Capture._process_ts`) each packet first goes through the
  CA provider, then through the filters in ascending `order`. The CA provider
  keeps its interface and was not turned into a filter object: it stays first
  in the same loop, which is what the concept asked for, without an extra
  Python call per packet on the descrambling path.
* `False` drops the packet; later filters skip it, and the buffer is rebuilt
  from the packets that are left. Inserting packets is not part of this
  (PCR and continuity counters would need care).
* Filters are on by default and can be switched off one by one in the plugin
  manager (`stream_filters_off`), effective from the next channel change. A
  switch per channel, as first proposed, was left out: no filter so far needs
  it, and a filter can decide per channel itself (its factory gets the channel
  and can return `None`).
* A filter that raises is switched off for that capture
  (`lindvb.plugins.FilterSlot`) and reported in the plugin manager.

### 1c. Playback effects

```python
api.add_audio_filter(name, factory)   # factory() -> Gst.Element, audio/x-raw in and out
api.add_video_filter(name, factory)   # factory() -> Gst.Element, video/x-raw in and out
```

* The player's own `audio-filter` and `video-filter` bins take the switched-on
  effects, each followed by a converter: audio before the equaliser and
  spectrum (so meters and visualisations show the result), video after the
  picture settings and before the caption overlay.
* Effects start switched off (`audio_effects_on`, `video_effects_on`). The
  player's gear menu has *Audio Effects* and *Video Effects* submenus with a
  check item per effect, shown only when a plugin offers effects. Toggling one
  rebuilds the playing pipeline at the same position (`Player.restart`).
* Audio effects are skipped while audio pass-through is on, like LinDVB's own
  audio filters. Effects do not change the buffer or recordings.
* A factory that raises or returns `None` is skipped and reported; playback
  starts without that effect.

### 1d. GPU shaders for plugin visualisations

* A drawn plugin style may carry `shader`, the body of a GLSL fragment shader.
  `renderer_class()` in `lindvb/ui/gpuvisuals.py` returns `ShaderRenderer` for
  it; built-in styles keep their own renderers.
* The renderer uploads the spectrum (bands and peaks) and the waveform as
  float textures and sets beat, levels, time and the accent colour; the
  prelude (`PLUGIN_PRELUDE`) adds helpers (`band()`, `peak()`, `band_at()`,
  `wave_at()`, `bg()`, `dither()`). The station name is drawn on top as for the
  built-in styles.
* If the shader does not compile or rendering fails, only that style falls
  back to its cairo `draw` (`shader_failed`); the GPU path stays on for every
  other style. Errors of the built-in renderers still switch all styles to
  cairo for the session, as before.
* Shaders must compile as OpenGL 3.3 core and as OpenGL ES 3.0, like the
  built-in ones.

## Part 3: programme guide sources

DVB EIT, provider guides (MediaHighway, Freesat), XMLTV, the DVB-I content
guide, RadioDNS, broadcaster APIs and Tvheadend guides are built in and stay
so; XMLTV in particular is already loaded from the sources under
*Preferences ▸ EPG ▸ Internet EPG* (`LinDVBApp.update_xmltv`). A plugin source
is meant for guides that change often, need a login or API key, or are
legally sensitive (online services, scrapers), which LinDVB should not ship.

```python
api.add_epg_source(name, fetch, interval=6 * 3600)
# fetch(channels) -> [(channel or channel.key, lindvb.epg.Event)]
```

* `LinDVBApp` starts each source in a background thread 25 seconds after the
  start and then every `interval` seconds (at least 300).
  `PluginManager.fetch_epg` checks the result: unknown channels, objects that
  are not `Event`, entries without title or length are left out; markup is
  removed (`clean_event`).
* The programmes are stored under the channel's guide key (`epg_key`) as a new
  source `"plugin"` (label *Plugin guides*). The EPG store merges sources per
  channel already, so nothing else had to change.
* In the automatic order the plugin source comes last (`LAST` in
  `lindvb/epgmerge.py`): it only fills gaps of the channel's own guides. The
  user can move it up in the EPG preferences, for all channels or per channel.
* All guide plugins share the one source `"plugin"`; overlapping programmes of
  the same source replace each other, as for every source.
* An exception in `fetch` is reported in the plugin manager; the next run
  tries again.

## Part 2: tuner backends (not planned)

A `TunerBackend` interface (discovery, `can_tune`, `open` returning a session
with `set_pids` and `close`, preferences rows, scanning through `open`) was
proposed so that plugins could add tuner hardware. Alex decided on 08.12.2026
not to implement it (steps 4 and 5 of the original plan). New hardware is
added to LinDVB itself, like SAT>IP, HDHomeRun and Tvheadend.

## Rules that apply to all extension points

* **Versioning.** `API_VERSION = (1, 1)`; additions raise the minor number,
  incompatible changes the major number, and both go in the release notes.
* **Threads.** Stream observers and filters run in the streaming thread, guide
  sources in a thread of their own, everything else in the GTK main thread.
* **Failure.** An extension that raises is switched off for that capture,
  playback or fetch, the error is shown in the plugin manager, and the stream
  keeps running.
* **No change without plugins.** With no plugin registering these extension
  points, captures, playback pipelines, visualisations and the guide behave as
  in LinDVB 0.24 (the guide preferences list one more source, *Plugin guides*,
  which stays empty).
* **Tests.** Each extension point has an example plugin in `plugins/examples/`
  and tests in `tests/test_plugin_examples.py` and
  `tests/test_plugin_extensions.py`, including real GStreamer captures and
  playback and a real OpenGL context where the test machine has one.
* **Scope.** No extension point is for circumventing conditional access; the
  rules in [PLUGINS.md](PLUGINS.md) apply to stream filters as well.
