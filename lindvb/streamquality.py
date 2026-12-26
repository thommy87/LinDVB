# SPDX-License-Identifier: GPL-2.0-or-later
"""Picture quality of adaptive internet streams (HLS and MPEG-DASH).

An HLS or DASH channel offers its picture in several variants (360p,
720p, 1080p ...). Left alone, the demuxer switches between them as the
connection allows ("auto"). The user can instead

* choose a quality profile for all channels (Preferences ▸ Playback):
  Low (up to 360p), Medium (up to 540p), High (up to 1080p) or Very high
  (the best there is; "hd" and "uhd" in the settings), or
* choose a variant of the channel that plays (the quality menu of the
  control bar), which LinDVB remembers for that channel and which wins over
  the profile.

A profile, and a variant chosen for a channel, is a ceiling on the picture
height: the highest variant that fits under it plays, of two with the same
height the one with the higher bitrate (720p and 1080i under HD: 1080i).
When none fits (a channel with 720p only and the profile Low), the lowest
variant plays. The chosen variant is held by limiting the demuxer's bitrate
to it with a fixed (very high) connection speed: the demuxer then takes that
variant and stays there.
"""

import xml.etree.ElementTree as ET

AUTO = "auto"
# profile -> the highest picture (lines); None: no ceiling, the best variant
PROFILES = {"low": 360, "mid": 540, "hd": 1080, "uhd": None}
PROFILE_ORDER = (AUTO, "low", "mid", "hd", "uhd")
# a choice for one channel: "auto", a profile, or a ceiling in lines
# ("h720") or, for a stream that names no picture sizes, a bitrate ("b2400000")
DEFAULT = ""                    # no choice for the channel: the profile applies
CHANNEL_SETTING = "stream_qualities"    # settings: channel key -> choice
PROFILE_SETTING = "stream_quality"      # settings: the profile


# internet radio: a ceiling on the bitrate (bit/s); None: the best there is
RADIO_PROFILES = {"low": 64000, "mid": 128000, "high": None}
RADIO_PROFILE_ORDER = (AUTO, "low", "mid", "high")
RADIO_PROFILE_SETTING = "radio_quality"


def radio_profile(settings):
    """The sound quality profile of internet radio (RADIO_PROFILE_ORDER)."""
    p = settings.get(RADIO_PROFILE_SETTING)
    return p if p in RADIO_PROFILE_ORDER else AUTO


def _radio_choice(p):
    """The choice a radio profile stands for: a bitrate ceiling, the best, or auto."""
    if p == AUTO:
        return AUTO
    rate = RADIO_PROFILES[p]
    return f"b{rate}" if rate else "uhd"


def profile(settings):
    """The quality profile of *settings* (one of PROFILE_ORDER). Settings
    from before the profiles had "auto" or "best" for the timeshift buffer
    only: "best" is UHD now."""
    p = settings.get(PROFILE_SETTING)
    if p in PROFILE_ORDER:
        return p
    return "uhd" if settings.get("iptv_timeshift_quality") == "best" else AUTO


def choice_for(settings, key, radio=False):
    """What plays on the channel with the key *key*: its own choice, else the
    profile (for a *radio* station the sound quality profile)."""
    own = (settings.get(CHANNEL_SETTING) or {}).get(key, DEFAULT) if key else DEFAULT
    if valid(own):
        return own
    return _radio_choice(radio_profile(settings)) if radio else profile(settings)


def valid(choice):
    if choice in PROFILE_ORDER:
        return True
    if isinstance(choice, str) and len(choice) > 1 and choice[0] in "hb":
        return choice[1:].isdigit() and int(choice[1:]) > 0
    return False


def variants(text):
    """The picture variants of an HLS master playlist or a DASH manifest:
    [{"height", "width", "bandwidth"}], lowest bitrate first, each once.
    Variants without a picture (audio only) are left out, except when the
    playlist names no picture size at all (then all count, by bitrate)."""
    text = (text or "").lstrip("\ufeff")
    if text.lstrip().startswith("#EXTM3U"):
        from .streaminfo import parse_hls
        found = parse_hls(text).get("variants", [])
        if any(v["height"] for v in found):
            found = [v for v in found if v["height"]]
    else:
        found = _dash_video(text)
    out, seen = [], set()
    for v in found:
        k = (v.get("height", 0), v.get("bandwidth", 0))
        if not k[1] or k in seen:
            continue
        seen.add(k)
        out.append({"height": k[0], "width": v.get("width", 0), "bandwidth": k[1]})
    out.sort(key=lambda v: (v["bandwidth"], v["height"]))
    return out


def _dash_video(text):
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    out = []
    for aset in root.iter():
        if local(aset.tag) != "AdaptationSet":
            continue
        kind = aset.get("contentType") or aset.get("mimeType", "").split("/")[0]
        for rep in aset:
            if local(rep.tag) != "Representation":
                continue
            if (kind or rep.get("mimeType", "").split("/")[0]) != "video":
                continue
            out.append({"bandwidth": int(rep.get("bandwidth", 0) or 0),
                        "width": int(rep.get("width", 0) or aset.get("width", 0) or 0),
                        "height": int(rep.get("height", 0) or aset.get("height", 0) or 0)})
    return out


def _ceiling(choice):
    """(lines, bitrate) ceiling of *choice*; (None, None) for no ceiling."""
    if choice in PROFILES:
        return PROFILES[choice], None
    if choice.startswith("h"):
        return int(choice[1:]), None
    return None, int(choice[1:])


def pick(found, choice):
    """The variant of *found* (lindvb.streamquality.variants) that plays with
    *choice*, or None: the demuxer chooses (auto, or nothing to choose from)."""
    if choice == AUTO or not valid(choice) or not found:
        return None
    lines, rate = _ceiling(choice)
    if rate is not None:
        fit = [v for v in found if v["bandwidth"] <= rate]
    elif lines is None:
        fit = list(found)
    else:
        known = [v for v in found if v["height"]]
        if not known:           # no picture sizes: the ceiling cannot apply
            fit = list(found) if choice in PROFILES else []
        else:
            fit = [v for v in known if v["height"] <= lines]
    if not fit:
        # nothing fits under the ceiling: the lowest there is
        return min(found, key=lambda v: (v["height"] or 0, v["bandwidth"]))
    return max(fit, key=lambda v: (v["height"], v["bandwidth"]))


def only_variant(text, choice):
    """(*text* with only the variant that plays with *choice*, its label) of
    an HLS master playlist; (*text*, "") when the demuxer chooses. Every copy
    of that variant stays (the same variant on two servers), and so do the
    renditions (EXT-X-MEDIA): hlsdemux2 does not keep to max-bitrate, so the
    demuxer is given only the one variant to play."""
    from .streaminfo import _attrs
    found = variants(text)
    v = pick(found, choice)
    if v is None:
        return text, ""
    lines, out, skip = text.splitlines(), [], False
    for ln in lines:
        st = ln.strip()
        if st.startswith("#EXT-X-STREAM-INF"):
            a = _attrs(st)
            _w, _x, h = a.get("RESOLUTION", "").partition("x")
            height = int(h) if h.isdigit() else 0
            skip = not (int(a.get("BANDWIDTH", 0) or 0) == v["bandwidth"] and
                        height == v["height"])
            if skip:
                continue
        elif st.startswith("#EXT-X-I-FRAME-STREAM-INF"):
            continue            # trick play variants: not needed for one picture
        elif skip and st and not st.startswith("#"):
            skip = False        # the address of a left-out variant
            continue
        out.append(ln)
    return "\n".join(out) + "\n", label(v, found)


def demuxer_settings(factory, variant, spec=None):
    """Properties that hold the demuxer *factory* (its name) on *variant*.
    *spec* (name -> GParamSpec or None, e.g. element.find_property) tells
    which properties the demuxer has and their highest values."""
    if variant is None:
        return {}
    rate = variant["bandwidth"]
    out = {}

    def has(name):
        return spec is None or spec(name) is not None

    def top(name, fallback):
        p = spec(name) if spec is not None else None
        return getattr(p, "maximum", 0) or fallback

    if factory in ("hlsdemux", "dashdemux", "mssdemux") and has("connection-speed"):
        # the old demuxers: a fixed connection speed (kbit/s) at the
        # variant's bitrate takes the highest variant up to it
        out["connection-speed"] = (rate + 999) // 1000
        if has("bitrate-limit"):
            out["bitrate-limit"] = 1.0
    else:
        # adaptivedemux2: a fixed, very high connection speed, held down to
        # the variant's bitrate
        for name, fallback in (("connection-bitrate", 4_294_967_295), ("start-bitrate", rate)):
            if has(name):
                out[name] = top(name, fallback) if name == "connection-bitrate" else rate
        if has("connection-speed") and "connection-bitrate" not in out:
            out["connection-speed"] = top("connection-speed", 4_294_967)
    if has("max-bitrate"):
        out["max-bitrate"] = rate
    if variant.get("height") and has("max-video-height"):
        out["max-video-height"] = variant["height"]
    return out


def _rate(bps):
    if bps < 1_000_000:
        return f"{round(bps / 1000)} kbit/s"
    return f"{bps / 1_000_000:.1f} Mbit/s"


def label(variant, found=()):
    """'720p' for a variant; '720p · 3.2 Mbit/s' where *found* has more than
    one variant of that height; the bitrate alone without a picture size
    ('128 kbit/s', with the codec of a radio stream: '128 kbit/s AAC')."""
    rate = _rate(variant["bandwidth"])
    if not variant.get("height"):
        return f"{rate} {variant['codec']}" if variant.get("codec") else rate
    name = f"{variant['height']}p"
    twins = sum(1 for v in found if v.get("height") == variant["height"])
    return f"{name} · {rate}" if twins > 1 else name


def menu_entries(found):
    """[(choice, variant)] for the quality menu, best first: one entry per
    picture height (its highest bitrate), or per bitrate without sizes."""
    if not found:
        return []
    if any(v["height"] for v in found):
        best = {}
        for v in found:
            if v["height"] and (v["height"] not in best or
                                v["bandwidth"] > best[v["height"]]["bandwidth"]):
                best[v["height"]] = v
        return [(f"h{h}", best[h]) for h in sorted(best, reverse=True)]
    return [(f"b{v['bandwidth']}", v) for v in sorted(found, key=lambda v: -v["bandwidth"])]


# -- internet radio with several streams (RadioDNS bearers) --------------------------

_CODECS = {"audio/mpeg": "MP3", "audio/mp3": "MP3", "audio/aac": "AAC", "audio/aacp": "AAC",
           "audio/mp4": "AAC", "audio/x-aac": "AAC", "audio/ogg": "Ogg", "audio/opus": "Opus",
           "audio/flac": "FLAC"}


def _adaptive(url):
    """HLS, DASH or Smooth Streaming: the stream chooses its bitrates itself
    (the source adapter's one definition, lindvb.ipstream.stream_kind)."""
    from .ipstream import stream_kind
    return stream_kind(url) == "adaptive"


def radio_streams(bearers):
    """The internet streams of a station's RadioDNS bearers (lindvb.radiodns:
    {"id", "bitrate" in kbit/s, "mime", "cost"}) as variants with their
    address: [{"height": 0, "bandwidth", "url", "codec"}], lowest bitrate
    first; of two with the same bitrate the one the station prefers (the
    lower cost). HLS and DASH bearers are left out: their bitrates are
    chosen inside the stream."""
    best = {}
    for b in bearers or []:
        url, kbps = b.get("id", ""), b.get("bitrate") or 0
        if not url.lower().startswith(("http://", "https://")) or not kbps:
            continue
        if _adaptive(url):
            continue
        rate = int(kbps) * 1000
        cost = int(b.get("cost") or 0)
        if rate not in best or cost < best[rate][0]:
            best[rate] = (cost, {"height": 0, "width": 0, "bandwidth": rate, "url": url,
                                 "codec": _CODECS.get((b.get("mime") or "").lower(), "")})
    return [best[r][1] for r in sorted(best)]


def radio_url(url, streams, choice):
    """The address to play a station at: *url* (the channel's own) with
    *choice* "auto" or nothing to choose, else the stream *choice* picks."""
    if choice == AUTO or len(streams) < 2:
        return url
    v = pick(streams, choice)
    return v["url"] if v is not None else url


def play_url(channel, settings):
    """The address to play *channel* at: a radio station with several
    streams (RadioDNS) at the one its sound quality picks, else its own."""
    url = getattr(channel, "url", "") or ""
    ident = getattr(channel, "spi_id", "")
    if not (getattr(channel, "radio", False) and ident and url) or _adaptive(url):
        return url
    from . import radiodns
    streams = radio_streams(radiodns.station_streams(ident))
    return radio_url(url, streams, choice_for(settings, channel.key, radio=True))


def radio_profile_label(p):
    from .i18n import _
    return {AUTO: _("Automatic (the station's own stream)"),
            "low": _("Low (up to 64 kbit/s)"),
            "mid": _("Medium (up to 128 kbit/s)"),
            "high": _("High (the best there is)")}.get(p, p)


def profile_label(p):
    """The name of the profile *p* as the menus show it."""
    from .i18n import _
    return {AUTO: _("Automatic (follows the connection)"),
            "low": _("Low (up to 360p)"),
            "mid": _("Medium (up to 540p)"),
            "hd": _("High (up to 1080p)"),
            "uhd": _("Very high (the best there is)")}.get(p, p)
