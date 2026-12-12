# Widevine-protected DASH channels

Some broadcasters protect their internet streams with Google's Widevine DRM.
LinDVB can play these MPEG-DASH channels like any other: live, with
timeshift and recordings. This page shows how to set one up.

## What you need

1. **The Widevine module.** LinDVB uses the Widevine Content Decryption
   Module of an installed Chrome or Firefox. Without either, open
   **Preferences ▸ Internet ▸ Widevine** and choose **Download from Google…**.
   LinDVB then fetches the module from Google's servers into your home
   folder. It is never shipped with LinDVB. The same page shows which module
   is in use.
2. **The address of the stream**: the DASH manifest, usually ending in
   `.mpd`.
3. **The licence server** of the channel, unless the manifest names it
   itself (see below).

## Adding the channel

* **A single stream:** Preferences ▸ Internet ▸ IPTV, **From a web address**,
  paste the `.mpd` address and press **Import**. Use the web address, not a
  downloaded copy of the `.mpd` file: the segments of a live stream are
  found next to the manifest on the broadcaster's server.
* **An M3U playlist** may bring the licence server with it, in Kodi's form:

  ```
  #KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha
  #KODIPROP:inputstream.adaptive.license_key=https://license.example/widevine
  #EXTINF:-1,Example TV
  https://cdn.example/live/dash-master.mpd
  ```

  `inputstream.adaptive.drm` (JSON) and `inputstream.adaptive.drm_legacy`
  are read as well.

## Entering the licence server

Open the channel in the channel editor and fill in **Widevine licence**.
Leave it empty when the manifest names its licence server
(`<dashif:Laurl>` or `ms:laurl` in the Widevine `ContentProtection`
element); LinDVB then uses that one.

The field takes Kodi's `license_key` form, `URL|HEADERS|POSTDATA|RESPONSE`.
Usually the URL alone is enough:

| Part | Meaning |
|---|---|
| `URL` | the licence server |
| `HEADERS` | request headers, `Name=value&Name2=value2` (values URL-encoded), for services that want a token or a referer |
| `POSTDATA` | the request body: `R{SSM}` the licence request as it is (default), `b{SSM}` base64, `B{SSM}` base64 and URL-encoded; text around it is sent too, e.g. `{"challenge":"b{SSM}"}` |
| `RESPONSE` | the answer: empty for as it is, `B` for base64, `JBfield` (or `JBfield.sub`) for a base64 value in a JSON answer |

Example with a header:

```
https://license.example/widevine|Authorization=Bearer%20abc123
```

### Finding the licence server

Broadcasters rarely publish it. Two ways to find it:

* Play the channel in the broadcaster's web player in Chrome or Firefox with
  the developer tools open (F12, **Network** tab). Look for a `POST` request
  with "license" or "widevine" in its address; that address is the licence
  server. Headers the request carries (a token, for example) may be needed
  too.
* Some broadcasters describe their streams in a public API. SRG SSR does,
  for example (`il.srgssr.ch/integrationlayer/2.0/mediaComposition/byUrn/…`):
  the `drmList` entry of type `WIDEVINE` gives the licence URL.

## Limits

* **Software security level (L3).** Linux only gets Widevine's software
  level. Services that require hardware protection (L1) refuse the licence.
  Many allow L3 only up to SD or 720p, so the picture may be smaller than in
  a browser on another system.
* **Geo-blocking.** A stream limited to one country answers 403 elsewhere.
  LinDVB shows that message.
* **Logins.** A licence server that needs a session of a logged-in user
  only works while the token in the headers is valid.

## Troubleshooting

* *"This channel is protected with Widevine. LinDVB needs Google's Widevine
  module…"*: install Chrome or Firefox, or download the module (see above).
* *"No licence server is known for this channel"*: enter it in the channel
  editor.
* *"The licence server of this channel refused the licence"*: a wrong
  address, missing headers, geo-blocking, or a service that insists on L1.
* A black picture without a message: switch on **Preferences ▸ Debug ▸ Debug
  mode** and play the channel for half a minute. Lines starting with
  `Widevine:` show the licence requests; HTTP errors for the segments point
  to the stream itself. Attach `~/.cache/lindvb/debug.log` to a bug report.

Live DASH from AWS Elemental MediaPackage (SRF, RTS, RSI and others), with a
period start of many thousand hours, trips up GStreamer's segment numbering.
LinDVB rewrites such manifests on the fly; the debug log then says
"handing GStreamer the manifest rewritten" (see `lindvb/dashlive.py`).
