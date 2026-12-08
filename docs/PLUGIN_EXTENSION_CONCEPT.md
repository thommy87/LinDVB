# Concept: stream filters and tuner backends for plugins

Status: **proposal**, nothing here is implemented yet. The plugin API that
exists today is described in [PLUGIN_DEVELOPMENT.md](PLUGIN_DEVELOPMENT.md).

Two things people ask for cannot be done with plugins today:

1. **Working on the stream**: analysing, filtering or changing the transport
   stream, or adding audio and video effects to playback.
2. **New tuner hardware**: a device or network tuner LinDVB does not know.

This document describes where those extension points would sit in the
current code, what their interface could look like, and in which order they
could be built. Each step is small enough for one pull request and keeps
everything that exists working.

## Where things are today

```
Capture (lindvb/tuner.py), one per tuned transponder or stream:

  source ──▶ [descramble] ──▶ tsparse ──▶ [tracks] ──▶ multifilesink
    │           │                │                        │
    │           CA provider      probes: EIT, AIT,        segment store
    │           process_packet   provider EPG, taps       (timeshift, recordings)
    │
    └─ dvbsrc | DirectTuner | SAT>IP | HDHomeRun | Tvheadend | internet stream
       (chosen by an if/elif chain in Capture.__init__)

Player (lindvb/player.py), reads the segment store:

  appsrc ──▶ playbin ── video-filter (deinterlace, …)
                     ── audio-filter (equaliser, spectrum, loudness)
                     ── vis-plugin   (GStreamer visualisations)
```

* The **source** is chosen by an `if/elif` chain in `Capture.__init__`. Every
  network-like backend (SAT>IP, HDHomeRun, Tvheadend, internet streams, the
  single-cable direct tuner) already has the same shape: a reader object that
  calls `on_data(chunk)` from its own thread, which `Capture._push_direct`
  pushes into an `appsrc`, plus `on_status`/`on_error` callbacks. The tuner
  settings page, the scan and the "which tuner can receive this channel"
  logic know each backend by name as well (`satip.is_satip(profile)`,
  `hdhomerun.is_hdhomerun(profile)`, …).
* **Descrambling** happens on a pad probe of an `identity` element in front of
  `tsparse`, so playback, timeshift, recordings and EPG all get the clear
  stream. The CA provider's `process_packet` is the only place a plugin can
  change packets today, and only for encrypted channels.
* **Taps** (`Capture.add_tap`) read a copy of every buffer after `tsparse`.
  Plugins can reach them through the `channel-tuned` hook, but they are not
  part of the API.
* **Playback filters** are built by `Player` itself (`video-filter`,
  `audio-filter` bins). There is no way to add an element.

## Part 1: stream filters

### 1a. Supported read-only stream access

Make what `ts_monitor.py` does official:

```python
api.add_stream_observer(name, factory, pids=None)
# factory(channel) -> observer or None (None = not interested in this channel)
# observer.feed(packets: bytes)   # whole 188-byte packets, streaming thread
# observer.close()                # capture released or channel changed
```

* LinDVB attaches the observer to every capture of a live channel (also
  captures for recordings, so a plugin can monitor a recording without the
  channel being on screen), aligns the data to whole packets and, with `pids`,
  passes only those PIDs.
* Observers never block the stream: they run on the existing `tsparse` probe;
  an exception detaches the observer and logs it.
* Use cases: bitrate and PID statistics, CC error counters, SI/PSI table
  dumps, teletext or subtitle extraction, logging now-playing data, an
  external analyser.

Effort: small. It wraps `add_tap` and `channel-tuned`, and the existing
analysis code can move onto it.

### 1b. Transport stream filters (changing packets)

Generalise the descramble probe into a chain of packet filters:

```python
api.add_stream_filter(name, factory, order=500)
# factory(channel, settings) -> filter or None
# filter.process(packet: memoryview) -> bool | None
#     change the 188-byte packet in place and return True;
#     return False to drop it; None = unchanged
# filter.close()
```

* Position: on the `identity` element in front of `tsparse`, after the CA
  provider (`order` 100), so filters see the clear stream and everything
  downstream (live view, timeshift, recordings, EPG) sees the result.
* `process` runs per packet in the streaming thread; the chain is built once
  per capture, so it costs nothing when no filter is registered.
* Dropping packets is allowed; inserting packets is not part of this step
  (it needs PCR and continuity counter handling).
* The CA provider becomes the first filter of that chain internally, with its
  current interface unchanged.
* The user can switch each filter on and off per channel or globally under
  Plugins.
* Use cases: removing PIDs before recording, rewriting PIDs or service ids for
  broken streams, fixing continuity or PCR errors, stripping unwanted tracks.

Effort: medium. The probe and the "write back into the buffer" logic exist
(`_ca_probe`, `_process_ts`); they need to run without a CA provider too.

### 1c. Playback effects (audio and video filters)

```python
api.add_audio_filter(name, factory)   # factory() -> Gst.Element (audio/x-raw in and out)
api.add_video_filter(name, factory)   # factory() -> Gst.Element (video/x-raw in and out)
```

* `Player` already builds its own `audio-filter` and `video-filter` bins;
  plugin elements are inserted into those bins, after LinDVB's own elements
  (audio: before the equaliser and spectrum, so the meters show the result).
* The user switches each effect on and off under *Audio* and *Video* in the
  player menu; the state is stored per effect.
* They only change what is shown and heard, not the timeshift buffer or
  recordings. Audio filters are skipped while audio pass-through (AC-3/DTS to
  the receiver) is on, as LinDVB's own filters are today.
* Use cases: dynamic range compression ("night mode"), voice enhancement,
  karaoke, a colour or sharpness filter, an overlay (logo, clock, OCR), video
  analysis.

Effort: medium. The bins exist; the work is in the menu, settings and
rebuilding the bins when an effect is toggled while playing.

### 1d. GPU visualisations (optional)

Let plugin visualisations provide a GLSL fragment shader next to the cairo
`draw`, using the uniforms the built-in GPU styles in
`lindvb/ui/gpuvisuals.py` already get (bands, levels, beat, time). Lower
priority: cairo works today, and a shader interface is harder to keep stable.

## Part 2: tuner backends

### Interface

A backend describes one kind of tuner. LinDVB's own network backends would
be refactored onto it first, so the interface is proven before plugins use it.

```python
api.add_tuner_backend(MyBackend())

class TunerBackend:
    kind = "mytuner"                       # stored in the tuner profile as "kind"
    label = "My tuner"                     # name of the section in Preferences ▸ Tuners

    def discover(self, settings) -> list[dict]:
        """Tuner profiles found on this computer or network (may be slow: runs
        in a thread). Each profile is a dict with at least "kind", "name" and
        "systems" (the delivery systems it can receive, e.g. ["dvb-s2"])."""

    def can_tune(self, profile, channel) -> bool:
        """Whether this tuner can receive the channel (delivery system,
        satellite position, frequency range)."""

    def open(self, profile, channel, settings, on_data, on_status, on_error) -> "TunerSession":
        """Start receiving. on_data(bytes) takes transport stream chunks from any
        thread; on_status(dict) takes signal figures ("level", "snr", "ber",
        "lock"); on_error(str) reports a fatal error."""

    def settings_rows(self, profile) -> list:          # optional
        """Extra preference rows for one tuner (host, port, …)."""


class TunerSession:
    def set_pids(self, pids: list[int] | None): ...    # None = whole transponder
    def close(self): ...
```

`Capture` then gets one generic branch: when the profile's `kind` belongs to a
backend, it creates the `appsrc`, calls `backend.open(…)` with
`_push_direct`, the status and the error callbacks, and keeps the session
for `set_pids` and `close`. Everything after the source (CA, filters,
`tsparse`, segment store, EPG, HbbTV, recordings, timeshift) works unchanged,
because it already does for SAT>IP and HDHomeRun.

### What a backend gets for free

* Tuner selection and sharing between live view and recordings
  (`TunerManager`), signal display, reception log and weak-signal warnings
  (from `on_status`), timeshift, recordings, EPG, teletext, subtitles, HbbTV and
  descrambling.

### What needs extra work

* **Scanning.** The channel search uses dvbv5-scan for local adapters and
  its own code for SAT>IP, HDHomeRun and single-cable tuners. Step one: a
  backend can be scanned by tuning each transponder with `open()` while LinDVB
  reads PAT, SDT and PMTs from the stream, as the single-cable search
  (`lindvb/scscan.py`) already does. An optional `scan(…)` method can come
  later for devices with their own channel list.
* **Preferences.** A generic section per backend (list of discovered and
  added tuners, on/off, name, systems) plus the backend's `settings_rows`.
* **DiSEqC, LNB and Unicable** stay specific to local DVB adapters; a backend
  for other hardware handles its own front end.

### Use cases

Other network tuners (for example Enigma2 receivers streaming over HTTP,
Minisatip with special options, VDR's streamdev, Plex/Jellyfin live TV
tuners), USB devices without a Linux DVB driver that ship a user-space
library, SDR receivers (DAB+, DVB-T through an SDR with a decoder program
that outputs TS), or a file or test pattern generator for development.

## Common rules for the new extension points

* **Versioning.** Introduce `api.version` (for example `(1, 1)`) with the first
  new extension point. Additions raise the minor number, incompatible
  changes the major number. Plugins declare `MIN_API = (1, 1)` and are
  skipped with a clear message when LinDVB is too old.
* **Threads.** Every callback documents its thread. Streaming-thread
  callbacks must not block and must not call GTK.
* **Failure.** An extension that raises is switched off for that capture or
  playback and the error is shown in the plugin manager; the stream keeps
  running.
* **Tests.** Each new extension point comes with an example plugin in
  `plugins/examples/` and a test that loads it, like
  `tests/test_plugin_examples.py`.
* **Scope.** No extension point is for circumventing conditional access; the
  rules in [PLUGINS.md](PLUGINS.md) apply to stream filters as well.

## Suggested order

| Step | Content | Size |
| --- | --- | --- |
| 1 | `api.version`, `MIN_API`, stream observers (1a) | small |
| 2 | Playback effects (1c) | medium |
| 3 | Transport stream filters (1b), CA provider moved onto the chain | medium |
| 4 | `TunerBackend` interface, SAT>IP and HDHomeRun moved onto it (no plugin API yet) | large |
| 5 | `api.add_tuner_backend`, generic preference section, scanning via `open()` | medium |
| 6 | GPU shaders for plugin visualisations (1d) | optional |

Steps 1 to 3 are independent of 4 and 5. Step 4 is a refactor with no visible
change and should land and ship on its own before the plugin API for tuners
is opened in step 5.
