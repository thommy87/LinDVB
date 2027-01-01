<p align="center">
  <img src="docs/logo.png" alt="LinDVB logo" width="160" height="160">
</p>

<h1 align="center">LinDVB</h1>

<p align="center">
  <a href="https://snapcraft.io/lindvb"><img alt="LinDVB in the Snap Store" src="https://snapcraft.io/lindvb/badge.svg"></a>
</p>

**Digital TV and Radio App for the GNOME desktop.**

LinDVB watches and records TV and radio from satellite, cable and terrestrial tuners,
from internet streams (IPTV, HLS, DASH, multicast, DVB-I) and from files. It is a GTK 4
application written in Python on top of the standard Linux media stack:

* **Linux DVB API v5** for tuning (DVB-S/S2, DVB-C, DVB-T/T2, ATSC, ISDB-T, DTMB),
  through GStreamer's `dvbsrc`, or driven directly for single-cable (Unicable / JESS) tuners
* **SAT>IP** (RTSP/RTP) for tuners on the network: SAT>IP boxes and LNBs, minisatip,
  FRITZ!Box Cable, Octopus NET
* **HDHomeRun** (HTTP) for SiliconDust network tuners (DVB-T/T2, DVB-C, ATSC)
* **Tvheadend** servers as a channel source (channels, guide and the unchanged
  transport stream over HTTP, the networks of the channels over HTSP)
* **libdvbv5** (`dvbv5-scan` from v4l-utils) for channel search
* **GStreamer** for playback, recording and remuxing, `GstMpegts` for the programme guide
  and `teletextdec` (libzvbi) for teletext

[docs/FEATURES.md](docs/FEATURES.md) lists the features and whether LinDVB has
them.


| **Live TV** | **Timeshift** | 
| ![Live TV with the on-screen programme info](docs/screenshots/01_TV_OSD.png) | ![Timeshift](docs/screenshots/08-timeshift.png) | 
| --- | --- | 
| **File playback** | **Programme guide** | 
| ![File playback](docs/screenshots/11_recording.png) | ![EPG now/next](docs/screenshots/10_EPG.png) | 
| **TV guide timeline** | **Magazine Style Programm Guide** | 
| ![TV guide](docs/screenshots/dark_EPG_all_stations.png) | ![Magazine Programme Guide](/docs/screenshots/13_programme%20guide.png) | 
| **Channel search** | **HbbTV** | 
| ![Channel search](docs/screenshots/04_ChannelScan.png) | ![HbbTV](docs/screenshots/12_Station_hbbtv.png) | 
| **Teletext** | **Radio** | 
| ![Teletext](docs/screenshots/07_videotext.png) | ![Radio with Album Cover](docs/screenshots/03_Radio_Album_logo.png) | 
| **Preferences** | **Timer recordings** | 
| ![Preferences](docs/screenshots/06_preferences.png) | ![Timer Recordings](docs/screenshots/08_Recording_Timer.png) |


## Features

### Watching and listening

* Separate TV and radio: TV, Radio, Favourites and Recordings tabs above the channel
  list (Ctrl+M switches TV / radio, Ctrl+D opens the favourites); the favourites tab
  shows one favourites list with TV and radio mixed. LinDVB remembers the last channel
  of each kind. At start it tunes the last channel watched, the first channel of the
  list, a channel you choose or no channel at all (Preferences › Channels)
* Channel list with search, several freely sorted favourites lists and a filter in
  four linked steps: source (satellite, cable, terrestrial, internet streams, DVB-I,
  each Tvheadend server), area (orbital positions and their satellites, terrestrial
  regions and channels, ATSC and ISDB-T stations, Tvheadend networks, lists), filter
  (free to air or encrypted, UHD/HD/SD as seen while watching, else from the service
  type, ISDB-T 1seg, Tvheadend tags) and sort order; channel number entry, last channel,
  channel and favourite zapping
* Live TV and radio from DVB tuners and internet streams (HLS, DASH, HTTP, RTSP,
  RTP/UDP multicast including source-specific `rtp://source@group:port`)
* Timeshift: pause live TV, jump ±10 s / ±60 s, back to live, keep the buffer.
  It is switched on by default and lives on disk or in memory (RAM)
  (Preferences ▸ Playback ▸ Timeshift). Internet TV channels (M3U, Xtream, DVB-I, multicast) and
  internet radio go through the same buffer (radio with its song titles, so a
  jump back shows the song that ran then); HLS/DASH keep switching quality with the connection ("automatic") or
  stay on the best quality (Preferences ▸ Playback ▸ Timeshift). Broken
  internet and Tvheadend streams are opened again after a few seconds, for up
  to three minutes. **Catch-up**: programmes of the last days from the
  provider's archive ("Watch from the Start" in the programme guide), for M3U
  lists with `catchup` attributes and Xtream Codes servers with an archive
* On-screen display: channel, now/next with genre, country and year, the minutes
  left, and a technical row with the source (DVB-S/S2, DVB-C, DVB-T/T2, ATSC,
  ISDB-T, DTMB, SAT>IP, Tvheadend, DVB-I, IPTV), resolution (SD 576i, HD 1080i,
  UHD 2160p), 16:9 or 4:3, HDR, the sound on offer (mono, stereo, 5.1, 7.1, codec,
  languages, original language, clear speech, audio description), subtitles,
  black and white programmes and a signal or buffer quality bar; the programme
  details of the guide show the same features
* Audio track and subtitle selection, 10-band equalizer, brightness/contrast/
  saturation/hue, deinterlacing, zoom modes, window size presets, screenshots,
  play rate for files, playlists, sleep timer
* Audio passthrough (Preferences ▸ Playback ▸ Audio passthrough): Dolby Digital
  (AC-3), Dolby Digital Plus (E-AC-3) and DTS go undecoded over HDMI or S/PDIF to
  an AV receiver, through PulseAudio / PipeWire or straight to an ALSA device;
  formats the output does not take are decoded as before
* Hardware video decoding on the graphics card (Preferences ▸ Playback ▸ Video
  decoding): automatic VA-API (Intel, AMD), NVDEC (NVIDIA) or V4L2 (ARM boards)
  with a fallback to the next decoder and finally software when a driver fails;
  Vulkan Video or software can be chosen by hand. With VA-API, deinterlacing
  runs on the graphics card too
* Subtitles: DVB subtitles and teletext subtitles (pages from the channel's PMT,
  e.g. 150 or 777) drawn over the video in sync; closed captions (CEA-708) of
  ATSC, US cable and IPTV channels, listed by service ("English (CC1)"); ARIB
  captions of ISDB (Japan, South America, Philippines); WebVTT subtitles of HLS
  streams. Subtitles start switched off on every channel
* Teletext window with page navigation, find, copy and save, opened from the "TXT"
  button in the header bar (greyed out when the channel carries no teletext); hold the
  button down to choose between the HbbTV and the classic teletext
* Picture in picture and a channel mosaic (nine channels at once) for internet channels
* Radio visualisations, drawn on the graphics card (OpenGL) at full resolution:
  glow waves, nebula particles, light ribbons (threads of light over a
  rippling water reflection), pulsar (a core bursting into spectrum-shaped
  colour flames with spokes, orbits and star dust) (modern); supernova (a white-hot core
  in a shell of glowing filaments), occasus solis (a sunset with rays between
  drifting clouds), aurora borealis (northern lights over snowy mountains) (opus);
  op art (rings that move with the music), radio tower (radio waves over a
  city skyline), station clock and world clock (the system time as on 1960s
  television, the world clock over a turning world map with rays of light),
  spirograph, stripe fan, resonance (rays and the loops of a magnet's field lines, with
  field lines erupting from the core) and kaleidoscope (twisted rings of fine lines changing
  between polygons, circles and stars, in a guilloché frame of moving wavy lines), tile
  flight (glowing tiles flying into a stylised eye in space), wave (rows of round
  waves on cream, each rolling and swelling with its part of the spectrum, in five sixties
  palettes), ray wreath (pleated rays of light around a yellow core, blue, red or green,
  with the station name in extruded letters) and mandala (rings of ornaments drifting out of
  a dark elliptical hole, after a colour television teaser of the late sixties), in the style of the 1960s and 1970s (futura); Goom HD (the original GOOM logic, drawn by
  shaders natively up to 4K), LED spectrum analyser, VU meters and oscilloscope (classic);
  plugins can add their own.
  A button at the bottom right of the control bar picks the visualisation; it
  is only active while radio or audio plays
* Now playing over the radio visualisation, each part switchable in
  Preferences › Visualisation: station logo tile, album cover, artist / album and
  year / track and title, and a clock. Song details come from the RDS RadioText and
  RadioText+ of DVB radio, the ICY stream title of internet radio and the tags of audio files;
  covers from the file or the iTunes Search API, logos from a logo folder

### Recording

* Recording: instant, timer (lead/follow-up time, weekday repeat, record or tune,
  after-recording standby/hibernate/power off/quit), from the EPG, and series rules by title;
  optionally ending with the broadcaster's signal (VPS/PDC) when a programme runs late
* Recording formats: TS, MPG, MP4 or MKV for TV and native MP2/MP3/AAC/AC3 for radio,
  with teletext, subtitles and EPG data; audio tracks: all, preferred language only or
  the first (MP4 keeps one). Defaults in Preferences > Recording, changeable per timer
  and with "Record with Options…" for one instant recording; file naming scheme with
  placeholders (%date %time %station %name ...) and sub-folders
* Recordings tab: a library of the recordings with preview picture, programme title,
  subheading, channel, date, length and description (saved beside each recording as
  `<name>.lindvb.json`), sorting, search, and "continue watching": a recording starts
  where you stopped it, with a bar showing how much you have seen
* Recording and device statistics (lock, signal, SNR, BER, bitrate)

### Programme guide

* Programme guide: now/next and prime time, per channel, timeline grid, a 1990s-style
  programme magazine of four or six channels a page, search,
  web search links, programme details with the full description; XMLTV for internet channels
  with automatic and manual matching of M3U channels to guide channels;
  MediaHighway 1/2 and Freesat EPG; preferred EPG language and time zone
* Reminders: "Remind Me" in the programme guide sends a desktop notification a few
  minutes before the programme starts (with a button to switch to the channel)
* Export the programme guide as XMLTV for other programs

### Reception and tuners

* Several tuners at once: every tuner with its reception types, on/off and priority;
  a channel goes to a tuner that can receive it, channels of one transponder share a
  tuner, tuners on one antenna cable (loop-through) keep to one band and
  polarisation, and each tuner can have an LNB of its own
* DiSEqC switches: DiSEqC 1.0 (up to 4 satellites) and DiSEqC 1.1 (up to 16 satellites,
  uncommitted switches alone or in front of 1.0 switches), set per tuner
* Single cable: Unicable I (EN 50494) and Unicable II / JESS (EN 50607) with a user
  band per tuner, optional PIN and templates of common devices
* SAT>IP (DVB over IP): servers in the network found by a search (SSDP) or added by
  address; each of their tuners is a tuner like a local one, for live TV, timeshift,
  recordings, programme guide and HbbTV. The stream comes over UDP or, through
  firewalls, in the RTSP connection (TCP); level, lock and quality come from the
  server. Channel search on the server too (satellite, cable, terrestrial)
* HDHomeRun (SiliconDust): devices found by a search (UDP broadcast) or added by
  address; each of their tuners is a tuner like a local one. LinDVB asks for a whole
  frequency (`/tuner<n>/ch<Hz>`), so several channels of one frequency, programme
  guide, HbbTV, timeshift and recordings work as with a DVB card. Signal and quality
  come from the tuner status, the channel search runs over the device (DVB-T/T2,
  DVB-C, ATSC with the names of the virtual channel table). Encrypted channels and
  ATSC 3.0 with DRM are not supported
* Channel search with dvbv5-scan and the current transponder lists of dtv-scan-tables
  built in: the dialog shows what the tuner receives (satellite: orbital positions with a
  DiSEqC port each and the LNB, ticked to search one satellite or several, and a transponder
  editor per position to search single transponders or add, change and remove them; cable: country
  and provider; terrestrial, ATSC, ISDB-T: country and region), a blind scan over all
  frequencies where there is no list, NIT search, LinDVB's own search on single-cable
  tuners, and lock, signal level and quality shown while searching
* Add channels from a single frequency entered by hand (Preferences ▸ Channels ▸ Add
  Channels): the channels found are compared with the channel list of that transponder
  (unchanged, changed, new, no longer broadcast, each in its colour and with a tick), and
  Save adds, updates and removes the ticked ones
* ATSC (USA, Canada, Mexico, South Korea): virtual channel numbers like 7.1 in the
  channel list (searchable as "7.1" or "7-1") and the programme guide from PSIP
  (channel table, EIT and extended texts, GPS time)
* Channel analysis (right click on a channel ▸ Channel Analysis…, or the main menu ▸ Channel
  Analysis…): a window of its own with seven pages. Overview: signal ring, level,
  C/N and the margin in dB to what the modulation needs, the bit rate of video,
  audio and data as a running stacked curve, formats, now/next, encryption and
  stream health. Signal: C/N, level and BER curves, an error timeline, the tuned
  parameters from the frontend, a dish alignment aid (full screen figure with a
  tone that rises with the signal), a reception log and on-screen warnings when the
  margin gets thin. Transport stream: every PID with content, format, bit rate,
  continuity errors and a sparkline, PCR interval and jitter, and the occupancy of
  the whole transponder. Video & audio: codec, profile, scan, AFD, black bars,
  3:2 pulldown, HDR, I/P/B frame sizes and GOP, audio tracks with nominal and
  measured rate and dialnorm, EBU R 128 loudness with jumps. Tables & EPG: every SI
  table with version and repetition, a decoded tree and hex view, the clock offset
  of the channel. Encryption and HbbTV: CA systems, ECM/EMM, crypto period, AIT
  applications and carousels. Internet channels show server, HTTP status, response
  time, HLS/DASH variants, segments, buffer and rebuffering instead. Measures on a
  free second tuner in the background, can follow the channel on screen, compares
  two channels side by side and exports text, JSON, CSV, a picture of the window or
  30 s of the stream
* Channel editor and favourites
* Import: dvbv5 channel files, VDR `channels.conf`, Enigma2 `lamedb`, M3U (also
  m3u_plus / m3u8_plus), CSV and `*.ini` channel lists, single HLS (`.m3u8`) and
  MPEG-DASH (`.mpd`) streams as a channel of their own; IPTV playlists also from a
  web address or an Xtream Codes login (MPEG-TS or HLS, live channels only), each
  list with its own name (Preferences ▸ Internet ▸ IPTV); internet radio playlists
  apart from them (Preferences ▸ Internet ▸ Radio: every entry becomes a radio
  station; ready-made station lists by country or genre, from
  [radio-playlists](https://alondrilich.github.io/radio-playlists/) by Alon Drilich and
  the Radio Browser directory, are ticked and imported at once). An internet stream in several
  lists is in the channel list once and in the list filter under each of its lists.
  The address of a playlist's page on GitHub, GitLab or Codeberg is read
  from its raw file. A **Tvheadend** server is
  added there with its address, user name and password: LinDVB loads its channels
  (channel tags, radio apart from TV, the networks of the channels over HTSP on port
  9982 without admin rights; fetched again daily), logos and programme guide (XMLTV)
  and logs in with digest or plain authentication. Its streams go through the same
  timeshift buffer as a local tuner's, so pausing, jumping back, LinDVB's own
  recordings and timers, teletext, subtitles, the broadcast EPG and HbbTV work for
  them too; the server picks the tuner. Export (Menu ▸ File):
  all channels, TV or radio only, the channels shown or one favourites list, as
  LinDVB's own `.json` file (everything, also DVB-I services and the favourites
  lists; imported again on another computer), M3U (internet channels and DVB-I
  streams, with logos), dvbv5 (tuner channels) or CSV; the window says how many
  of the channels the chosen format can hold
* Conditional access for your own encrypted channels: an external softcam
  (DVBAPI/OSCam, descrambled in software with libdvbcsa) or a hardware CI/CI+
  module supplies the control words from your subscription card; CAM menu for
  CI modules (smart card info, parental control, PIN prompts)

### Internet and interactive TV

* DVB-I (Preferences ▸ Internet): the channel list of your region with the
  settings of your country (Germany: DTVP profile with postcode; Italy: UHD Book
  2.2 with regione, CAP, packages and the Main Overflow; New Zealand: Freeview NextGen), with
  channel numbers (LCN), logos and a daily update; each channel uses your antenna/cable/satellite channel where the
  channel search found it and the internet stream otherwise ([docs/DVB-I.md](docs/DVB-I.md))
* Widevine: channels protected with Widevine (MPEG-DASH)
  play, timeshift and record like any other once the channel has its licence
  server (channel editor, or `#KODIPROP:inputstream.adaptive.license_key` in an
  M3U list). LinDVB uses the Widevine module of an installed Chrome or Firefox,
  or downloads it from Google when you ask for it (Preferences ▸ Internet ▸
  Widevine); it is never shipped with LinDVB. Linux only gets Widevine's software
  level (L3), so services that insist on hardware protection refuse the licence
  ([docs/WIDEVINE.md](docs/WIDEVINE.md))
* HbbTV 2.0.4 (red button, F5): the channels' interactive services in a transparent
  WebKitGTK view over the picture: media libraries (MPEG-DASH with subtitles),
  applications from the broadcast (object carousel), stream events, digital teletext,
  youth protection with PIN, companion screens and media synchronisation
  ([docs/HBBTV.md](docs/HBBTV.md))

### Integration

* Media keys and the GNOME media controls (MPRIS): play/pause, stop, next/previous
  channel, with channel, programme and logo shown
* Remote controls: IR and radio receivers of TV cards and USB sticks (kernel rc-core,
  key maps with `ir-keytable`) and lircd, every button learnable for an action in
  Preferences ▸ Remote Control, also while LinDVB is in the background
* Script hooks: your own programs in `~/.config/lindvb/hooks/` run on channel change,
  recording start/stop and reminders (environment variables `LINDVB_CHANNEL`,
  `LINDVB_TITLE`, `LINDVB_FILE`, ...)
* Plugins: Python add-ons for channel-list importers, conditional-access
  providers, radio visualisations, life-cycle hooks, menu entries, stream
  observers and filters, playback effects and programme guide sources
* Debug mode for bug reports (Preferences ▸ Debug): a log of versions, tuning,
  playback, recordings, HbbTV and errors in `~/.cache/lindvb/debug.log`, without
  passwords, PINs or your user name
* Notice of a new version: the AppImage, the .deb and the Flatpak bundle of a
  release ask GitHub once a day for the latest release (Preferences ▸ General ▸
  Updates). The Snap, Flathub and AUR packages are updated by snapd, the software
  centre or pacman and do not ask

### Languages

The interface is translated into 36 languages: English, all official languages of
the European Union (Bulgarian, Croatian, Czech, Danish, Dutch, Estonian, Finnish,
French, German, Greek, Hungarian, Irish, Italian, Latvian, Lithuanian, Maltese,
Polish, Portuguese, Romanian, Slovak, Slovenian, Spanish, Swedish), Albanian, Arabic,
Armenian, Georgian, Hindi, Japanese, Persian, Russian, Thai, Ukrainian and Chinese (simplified and
traditional). It follows the desktop unless Preferences ▸ General sets a language.

## Plugins and conditional access

LinDVB can load plugins and can descramble the encrypted channels you are
entitled to with **your own** subscription card. It contains no decryption keys
and breaks no encryption: it talks to a conditional-access client you run
yourself (a softcam such as OSCam reading your card, or a hardware CI module),
the same way tvheadend, VDR and enigma2 do, and applies the control words that
client returns. See [docs/PLUGINS.md](docs/PLUGINS.md) for installing plugins
and pointing LinDVB at your softcam or CI module,
[docs/PLUGIN_DEVELOPMENT.md](docs/PLUGIN_DEVELOPMENT.md) for writing a plugin, and
[docs/SOFTCAM.md](docs/SOFTCAM.md) for a step-by-step OSCam setup.

## Install

### Which package for my distribution?

| Distribution | Best choice | Also works |
| --- | --- | --- |
| Ubuntu 24.04 and newer, Linux Mint 22, Pop!_OS, Zorin OS | Flatpak or Snap | .deb, AppImage |
| Debian 13 | .deb | Flatpak, AppImage |
| Fedora 40 and newer, Bazzite, Silverblue | Flatpak | AppImage, from source |
| Arch, Manjaro, EndeavourOS, CachyOS | AppImage | Flatpak, from source |
| openSUSE Tumbleweed | AppImage | Flatpak, from source |
| Older systems: Debian 12, Ubuntu 22.04, Linux Mint 21, RHEL/Alma/Rocky 9, openSUSE Leap 15 | Flatpak | AppImage |
| SteamOS and other immutable systems | Flatpak | – |

The Flatpak runs on every distribution that has Flatpak, including older ones. The
AppImage brings its own C library for systems older than Ubuntu 24.04 (tested on
Ubuntu 22.04). The .deb and running from source need GTK 4.10 or newer from the
distribution.

### AppImage

Download `LinDVB-…-x86_64.AppImage` from the
[releases](https://github.com/thommy87/LinDVB/releases) (or the latest
[Build AppImage](https://github.com/thommy87/LinDVB/actions/workflows/appimage.yml) run),
then:

```sh
chmod +x LinDVB-*-x86_64.AppImage
./LinDVB-*-x86_64.AppImage
```

The AppImage bundles Python, GTK 4, GStreamer (with FFmpeg decoders) and the dvbv5
tools. It is built on Ubuntu 24.04 and also brings that system's C library (glibc
2.39): on an older system, such as Ubuntu 22.04, it uses its own, on a newer one the
system's. To build it yourself: `packaging/build-appimage.sh`.

### Flatpak

Download `LinDVB-…-x86_64.flatpak` from the
[releases](https://github.com/thommy87/LinDVB/releases), then:

```sh
flatpak install --user LinDVB-*-x86_64.flatpak     # pulls the GNOME 51 runtime from Flathub
flatpak run io.github.thommy87.LinDVB
```

The Flatpak has access to all devices (for `/dev/dvb`), the network, and your Videos
and Pictures folders. H.264, HEVC and AC-3
decoding comes from the runtime's codecs extension, which Flatpak installs with it. To build it yourself:
`flatpak-builder --user --install build-flatpak flatpak/io.github.thommy87.LinDVB.yml`.

### Snap

[![Get it from the Snap Store](https://snapcraft.io/static/images/badges/en/snap-store-black.svg)](https://snapcraft.io/lindvb)

```sh
sudo snap install lindvb
sudo snap connect lindvb:shutdown     # optional: standby/power off after recordings, no standby while recording
lindvb
```

The `dvb` interface for the tuners connects automatically; only `shutdown`, for standby or
power-off after recordings, has to be connected by hand. The snap comes from the
[Snap Store](https://snapcraft.io/lindvb), for amd64 and arm64, and updates itself. `sudo snap install --channel=edge lindvb` installs the current development
state instead. To build it yourself: `snapcraft` in the source tree.

### Debian package (Ubuntu 24.04 LTS and newer, Debian 13)

Download `lindvb_…_amd64.deb` (or `_arm64.deb`) from the [releases](https://github.com/thommy87/LinDVB/releases), then:

```sh
sudo apt install ./lindvb_*.deb
```

apt pulls in GTK 4, GStreamer and PyGObject from your distribution. Optional extras
(HbbTV via `gir1.2-webkit-6.0`, faster video output via `gstreamer1.0-gtk4`) are
recommended packages, so apt installs them when they are available. To build it
yourself: `packaging/build-deb.sh`.

### From source

Debian / Ubuntu:

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-gstreamer-1.0 \
  gir1.2-gst-plugins-base-1.0 gir1.2-gst-plugins-bad-1.0 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
  gstreamer1.0-libav dvb-tools dtv-scan-tables
# optional, faster video output:
sudo apt install gstreamer1.0-gtk4
# optional, HbbTV (red button):
sudo apt install gir1.2-webkit-6.0
```

Fedora:

```sh
sudo dnf install python3-gobject gtk4 gstreamer1-plugins-base gstreamer1-plugins-good \
  gstreamer1-plugins-bad-free gstreamer1-plugins-bad-free-extras gstreamer1-plugin-libav \
  gstreamer1-plugin-gtk4 v4l-utils dtv-scan-tables
```

Arch: `gtk4 python-gobject gst-plugins-good gst-plugins-bad gst-libav gst-plugin-gtk4 v4l-utils dtv-scan-tables`

Then run from the source tree, or install it. The source package `lindvb-…tar.gz` on the
[releases](https://github.com/thommy87/LinDVB/releases) page is a Python sdist with the
icons, translations and desktop files, for `pip install` or distribution packaging:

```sh
python3 -m lindvb
# or
pip install --user .   &&   lindvb    # PyGObject comes from the distro packages above
```

For Widevine channels, build the decryptor as well (needs `meson`, `ninja-build`,
`g++` and `libgstreamer-plugins-base1.0-dev`): `packaging/build-widevine.sh`.

Your user needs access to `/dev/dvb` (usually the `video` group).

## First steps

1. **Preferences → Tuner and Channels → Channel Search** (Shift+Ctrl+S): pick your tuner, then your
   satellite position(s) with their DiSEqC port, or your country and cable provider or region
   (no list for your country: "All frequencies"), then start. Own `.ini` or dvbv5 lists can be
   added under "More options". Or **Menu → Import Channel List** to load an existing list.
2. Several tuners: **Preferences → Tuner and Channels → Tuners** lists every tuner found,
   with its reception types. Switch tuners on or off, set a priority, switch on "Shared
   antenna cable" for tuners on one cable (loop-through, splitter; with more than two
   satellite tuners also give them a cable name), and set an LNB per tuner.
   With more than 4 satellites choose "DiSEqC switch: DiSEqC 1.1" for the tuner; the
   channel search then offers ports 1 to 16.
   For a single-cable system (Unicable I / EN 50494, Unicable II / JESS / EN 50607) set
   the type, user band and its frequency per tuner; the channel search works on it too.
   SAT>IP servers (FRITZ!Box Cable, minisatip, SAT>IP boxes) are added on the same page
   with **Search Network** or by address; their tuners then show up in the list and in
   the channel search. HDHomeRun devices work the same way in their own section.
   LinDVB picks a tuner that can receive the channel, lets channels of one transponder
   share a tuner, and takes the live tuner only for a recording.
3. Double-click a channel to watch it. Press Space to pause (timeshift), ←/→ to jump.
4. Set timers in **Programme Guide** (Record / Record Series) or **Timer Recordings**.

Command line: `lindvb [-i LIST …] [-c CHANNEL] [FILE|URL …]`

## Keys

| Key | Action | Key | Action |
|---|---|---|---|
| Space | Pause / timeshift | ← / → | Jump −10 / +10 s |
| L | Back to live | ↑ ↓, Page Up/Down | Channel minus / plus |
| 0–9 | Channel number | Backspace | Last channel |
| + / − | Volume | M | Mute |
| J / K | Sound earlier / later | V | Next radio visualisation |
| Ctrl+M | Switch TV / radio | Ctrl+D | Favourites |
| F, F11 | Full screen | F9 | Show/hide channel list |
| E, Ctrl+E | Programme guide | R, Ctrl+R | Record |
| T | Teletext | F5 | HbbTV (red button) |
| I, O | On-screen info | S | Screenshot |
| N / P | Playlist next / previous | Ctrl+T | Timers |
| Ctrl+O / Ctrl+U | Open file / URL | Shift+Ctrl+S | Channel search |
| Shift+Ctrl+E | Channel editor | Ctrl+, | Preferences |
| F10 | Main menu | Ctrl+? | All keyboard shortcuts |

IR remotes supported by the kernel (rc-core) send ordinary key events, so they work
with these keys; use `ir-keytable` to remap buttons.

## Settings and files

* `~/.config/lindvb/settings.json`, `channels.json`, `timers.json`
* `~/.cache/lindvb/epg.json` and the timeshift buffer (`timeshift/`). Under
  *Preferences › Playback › Timeshift* the buffer can also be kept in memory
  (`/dev/shm`, at most half of the RAM, nothing written to the disk) or switched
  off (no pause or jumping back). On disk, the buffer shrinks when the disk is
  almost full (2 GB stay free); in memory, when the free RAM runs low.
* `~/.cache/lindvb/debug.log` (and `debug.log.1`, 2 MB each) when the debug mode is
  on, `~/.cache/lindvb/hang.log` after a freeze or crash
* `~/.local/share/lindvb/reception/` the reception log of the channel analysis (one
  CSV file a day, kept 31 days; off unless switched on)
* Recordings go to `~/Videos/LinDVB` as `.ts` by default (naming scheme with
  `%year %date %time %station %event`)

## Releasing

Raise the version in `pyproject.toml`, `lindvb/__init__.py` and the metainfo file, and
write the release notes to `lindvb/changelog/v<version>.md`; `packaging/metainfo-releases.py`
copies them into the metainfo file for software centres, and the About dialog shows
them under Release notes. Then run the **Release**
workflow from the Actions tab and enter the tag, such as `v0.19.0`. It builds the
AppImage, Flatpak, Ubuntu `.deb` and Python source package (sdist), installs and starts
each package and runs `lindvb --self-check` in it, and publishes them in one GitHub
release with those notes only when every check passes. It then tests the AUR package
and the snap (built by Canonical, installed from `edge` on amd64 and arm64) the same
way, updates the AUR package and moves the snap to `candidate`. Try the candidate
(`sudo snap refresh lindvb --candidate`) and then move it to `stable` by hand:
**Actions → Snap Store → Run workflow** with the tag and channel `stable`.

`lindvb --self-check` (needs a display; CI uses `xvfb-run`) starts GTK, looks for the
GStreamer elements live TV needs and plays a short H.264/MPEG audio transport stream
(`lindvb/selfcheck.ts`) through playbin; it prints one line per check and exits with 1
when one fails. Pushes and pull requests build only the AppImage;
the other packages are built only for releases (or by starting their workflows by hand).

## Development

```sh
python3 -m pytest tests        # format parsers, EPG, scheduler helpers
LINDVB_TEST_TS=sample.ts python3 -m lindvb   # replay a TS file instead of a tuner
```

`LINDVB_TEST_TS` makes every DVB channel play the given transport stream at real
time, which lets you test timeshift, recording, EPG and teletext without hardware.

The kernel's virtual DVB tuner **vidtv** (`sudo modprobe vidtv`) tests channel
search, tuning and the EPG like a real tuner; LinDVB ships scan files for it.
See [docs/TESTING.md](docs/TESTING.md).

LinDVB is developed with the help of an AI coding assistant; [docs/AI.md](docs/AI.md)
says which parts that concerns.

## Logo

The app icon is `data/lindvb.svg`, with PNG sizes from 16 to 512 pixels in
`data/icons/hicolor`. The original artwork is in `data/logo`: `lindvb-logo.png` in
colour and `lindvb-logo-mono.png` / `lindvb-logo-mono.svg` in black and white for
print or single-colour uses.

## Not yet implemented

* Picture in picture and mosaic for DVB channels (internet channels work)
* CI+ host authentication
* DiSEqC motors (positioners)
* Streaming to other devices (media server, UPnP, RTSP, SAT>IP)
* OSD skins

See [docs/FEATURES.md](docs/FEATURES.md).

## Feedback and bug reports

Questions, ideas and bug reports are welcome in the
[issues](https://github.com/thommy87/LinDVB/issues) and
[discussions](https://github.com/thommy87/LinDVB/discussions) on GitHub, or by mail to
**lindvb.feedback@gmail.com** (also in ☰ → About LinDVB).

For a bug report, switch on the debug mode (Preferences ▸ Debug), make the problem
happen again and attach `~/.cache/lindvb/debug.log` (the page has a button to save a
copy). When the main loop does not answer for 8 seconds, LinDVB writes the stacks of
all its threads to `~/.cache/lindvb/hang.log` (crashes go there too); please attach
that file when you report a freeze.

## License

Copyright (C) 2026 thommy87.

LinDVB is free software under the GNU General Public License version 2 or (at your
option) any later version. See [LICENSE](LICENSE).

LinDVB contains code from other free software projects, each under a licence
compatible with this one:

* the MediaHighway and Freesat EPG (`lindvb/epgsources.py`, `lindvb/freesat_tables.py`)
  follows the VDR EEPG plugin by Dingo35 and Dimitar Petrovski, based on mhwepg by
  Jean-Claude Repetto and the Freesat patch by dom (GNU GPL 2 or later)
* `lindvb/goom.py` is a port of GOOM 2k4 (Copyright (C) 2000-2004 Jean-Christophe
  Hoelt and the GOOM authors, from gst-plugins-good, GNU LGPL 2.1 or later)
* `lindvb/vendor` holds dash.js by the DASH Industry Forum (BSD 3-Clause)
* `native/widevine/cdm_api.h` follows Chromium's CDM interface (BSD 3-Clause); the
  Widevine decryptor in `native/widevine` comes with an additional permission to
  load Google's Widevine module, which is not part of LinDVB

[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md) lists these and the libraries,
presets and icons LinDVB uses or ships, with their licences. The About dialog
(☰ → About LinDVB) shows the credits too.
