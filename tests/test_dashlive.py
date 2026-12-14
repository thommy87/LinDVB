# SPDX-License-Identifier: GPL-2.0-or-later
"""Live DASH manifests rewritten for GStreamer (lindvb.dashlive)."""

import re
import urllib.request
from datetime import timedelta
from fractions import Fraction

import pytest

from lindvb import dashlive

URL = "https://cdn.example/out/v1/live/srf-1/dash-master.mpd"

# the shape of SRF 1 (AWS Elemental MediaPackage): period start PT24438H,
# media times since the encoder started, segments named by number
VIDEO_T0 = 89850354800000
AUDIO_T0 = 86256340608000
AUDIO_PATTERN = (288768, 287744, 287744, 287744)     # 4 segments = 24 s


def srf(shift=0, pstart="PT24438H", media="segment_$RepresentationID$_$Number$.mp4",
        kind="dynamic", periods=1, location=True, audio=20):
    """The manifest *shift* segments later (the window slid on)."""
    n0 = 299501183 + shift
    vt = VIDEO_T0 + shift * 300000
    s_audio = []
    t = AUDIO_T0 + sum(AUDIO_PATTERN[i % 4] for i in range(shift))
    for i in range(audio):
        d = AUDIO_PATTERN[(shift + i) % 4]
        s_audio.append(f'<S t="{t}" d="{d}"/>' if i == 0 else f'<S d="{d}"/>')
        t += d
    period = f'''
  <Period id="298674000" start="{pstart}">
    <AdaptationSet id="1" contentType="video" mimeType="video/mp4">
      <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>
      <SegmentTemplate timescale="50000" media="{media}" initialization="init_$RepresentationID$.mp4" startNumber="{n0}" presentationTimeOffset="89602200000000">
        <SegmentTimeline>
          <S t="{vt}" d="300000" r="19"/>
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="960x540" bandwidth="3000000"/>
    </AdaptationSet>
    <AdaptationSet id="2" contentType="audio" mimeType="audio/mp4" lang="deu">
      <SegmentTemplate timescale="48000" media="{media}" initialization="init_$RepresentationID$.mp4" startNumber="{n0}" presentationTimeOffset="86018112000000">
        <SegmentTimeline>
          {"".join(s_audio)}
        </SegmentTimeline>
      </SegmentTemplate>
      <Representation id="audio_deu" bandwidth="128000"/>
    </AdaptationSet>
  </Period>'''
    loc = "\n  <Location>https://cdn.example/elsewhere.mpd</Location>" if location else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="{kind}" minimumUpdatePeriod="PT2S" '
            f'timeShiftBufferDepth="PT2H" '
            f'availabilityStartTime="2024-01-01T00:00:00.000000+00:00">{loc}'
            + period * periods + "\n</MPD>\n")


def templates(text):
    out = []
    for m in re.finditer(r"<SegmentTemplate\b([^>]*)>", text):
        a = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        out.append({k: a[k] for k in ("timescale", "startNumber", "presentationTimeOffset",
                                      "duration") if k in a})
    return out


def wall(text, set_index, number):
    """Seconds after 2024-01-01 at which segment *number* of the adaptation
    set starts, by the manifest's own rules."""
    ast = dashlive.parse_datetime(re.search(r'availabilityStartTime="([^"]+)"', text).group(1))
    base = Fraction(int((ast - dashlive.parse_datetime("2024-01-01T00:00:00Z")).total_seconds()
                        * 1_000_000), 1_000_000)
    pstart = dashlive.parse_duration(re.search(r'<Period[^>]*start="([^"]+)"', text).group(1))
    tpl = re.findall(r"<SegmentTemplate\b([^>]*)>(.*?)</SegmentTemplate>", text, re.S)[set_index]
    a = dict(re.findall(r'(\w+)="([^"]*)"', tpl[0]))
    ts, pto, n0 = int(a["timescale"]), int(a.get("presentationTimeOffset", 0)), int(a["startNumber"])
    if "duration" in a:
        return base + pstart + Fraction((number - n0) * int(a["duration"]), ts)
    segs = dashlive._timeline(re.search(r"<SegmentTimeline>(.*?)</SegmentTimeline>",
                                        tpl[1], re.S).group(1))
    t = segs[number - n0][0]
    return base + pstart + Fraction(t - pto, ts)


def media_time(text, set_index, number):
    """The media time (timescale units) at which segment *number* starts,
    by the manifest's own rules."""
    tpl = re.findall(r"<SegmentTemplate\b([^>]*)>(.*?)</SegmentTemplate>", text, re.S)[set_index]
    a = dict(re.findall(r'(\w+)="([^"]*)"', tpl[0]))
    pto, n0 = int(a.get("presentationTimeOffset", 0)), int(a["startNumber"])
    if "duration" in a:
        return pto + (number - n0) * int(a["duration"])
    segs = dashlive._timeline(re.search(r"<SegmentTimeline>(.*?)</SegmentTimeline>",
                                        tpl[1], re.S).group(1))
    return segs[number - n0][0]


# -- parsing -----------------------------------------------------------------------

def test_durations():
    assert dashlive.parse_duration("PT24438H") == 24438 * 3600
    assert dashlive.parse_duration("P1DT2H3M4.5S") == Fraction(86400 + 7384) + Fraction(1, 2)
    assert dashlive.parse_duration("PT0S") == 0
    assert dashlive.parse_duration("P") is None
    assert dashlive.parse_duration("24438H") is None


def test_datetimes():
    a = dashlive.parse_datetime("2024-01-01T00:00:00.000000+00:00")
    assert a == dashlive.parse_datetime("2024-01-01T00:00:00Z")
    assert dashlive.parse_datetime("2024-01-01T01:00:00+01:00") == a
    assert dashlive.parse_datetime("2024-01-01T00:00:00.5") == a + timedelta(milliseconds=500)
    assert dashlive.parse_datetime("yesterday") is None
    assert dashlive.format_datetime(a) == "2024-01-01T00:00:00.000000Z"


# -- what is rewritten ----------------------------------------------------------------

def test_srf_needs_rewriting():
    why = dashlive.analyse(srf())
    assert "25817 h" in why and "24438 h" in why


@pytest.mark.parametrize("text", [
    srf(kind="static"),                                         # on demand
    srf(media="segment_$RepresentationID$_$Time$.mp4"),         # addressed by time
    srf(periods=2),
    srf().replace('r="19"', 'r="-1"'),                          # cannot be counted
    srf().replace('<S d="287744"/>', '<S d="100000"/>', 1),     # irregular
])
def test_left_alone(text):
    assert dashlive.analyse(text) == ""
    assert dashlive.rewrite(text, URL) is None


def test_timeline_from_the_period_start_is_left_alone():
    # GStreamer counts a timeline right while it starts in the period's first segment
    text = srf(pstart="PT0S").replace('presentationTimeOffset="89602200000000"',
                                      f'presentationTimeOffset="{VIDEO_T0 - 1000}"') \
        .replace('presentationTimeOffset="86018112000000"',
                 f'presentationTimeOffset="{AUDIO_T0 - 1000}"')
    assert dashlive.analyse(text) == ""


def test_no_template_no_rewrite():
    assert dashlive.analyse('<MPD type="dynamic" availabilityStartTime="2024-01-01T00:00:00Z">'
                            '<Period start="PT24438H"></Period></MPD>') == ""


# -- how ----------------------------------------------------------------------------------

def test_rewritten_srf():
    text = srf()
    out = dashlive.rewrite(text, URL)
    assert '<Period id="298674000" start="PT0S">' in out
    assert "<SegmentTimeline" not in out
    assert f"<BaseURL>{URL}</BaseURL>" in out
    assert "<Location>" not in out
    assert "ContentProtection" in out
    # the old period start plus where the timeline begins: 24438 h + 4963096 s
    start = dashlive.parse_datetime("2024-01-01T00:00:00Z") + timedelta(seconds=92939896)
    assert f'availabilityStartTime="{dashlive.format_datetime(start)}"' in out
    tv, ta = templates(out)
    assert tv == {"timescale": "50000", "startNumber": "299501183",
                  "presentationTimeOffset": str(VIDEO_T0), "duration": "300000"}
    assert ta == {"timescale": "48000", "startNumber": "299501183",
                  "presentationTimeOffset": str(AUDIO_T0), "duration": "288000"}


@pytest.mark.parametrize("set_index", [0, 1])
def test_segments_keep_their_time(set_index):
    """Each number starts at the same moment and media time as before (audio
    within one segment's pattern jitter)."""
    text = srf()
    out = dashlive.rewrite(text, URL)
    ts = 50000 if set_index == 0 else 48000
    for k in (0, 1, 5, 19):
        n = 299501183 + k
        assert abs(wall(out, set_index, n) - wall(text, set_index, n)) < Fraction(1, 40)
        assert abs(media_time(out, set_index, n) - media_time(text, set_index, n)) < ts / 40


@pytest.mark.parametrize("audio", [17, 18, 19, 21])
def test_audio_takes_the_video_length(audio):
    """A window without whole cycles of the audio pattern has a mean a
    little off 6 s; the audio still gets exactly 6 s."""
    _tv, ta = templates(dashlive.rewrite(srf(audio=audio), URL))
    assert ta["duration"] == "288000"


def test_updates_come_out_the_same():
    anchors = {}
    first = dashlive.rewrite(srf(), URL, anchors)
    for shift in (1, 2, 7, 120):
        assert dashlive.rewrite(srf(shift), URL, anchors) == first
    # without the reference point kept, the manifest would move with the window
    assert dashlive.rewrite(srf(7), URL) != first


def test_a_new_period_takes_a_new_reference():
    anchors = {}
    dashlive.rewrite(srf(), URL, anchors)
    later = srf(3).replace('Period id="298674000"', 'Period id="298679999"')
    out = dashlive.rewrite(later, URL, anchors)
    assert templates(out)[0]["startNumber"] == str(299501183 + 3)


def test_base_url():
    text = '<MPD><BaseURL>media/</BaseURL><Period start="PT0S"></Period></MPD>'
    assert "<BaseURL>https://cdn.example/out/v1/live/srf-1/media/</BaseURL>" in \
        dashlive.absolute(text, URL)
    text = '<MPD><Period start="PT0S"><BaseURL>p/</BaseURL></Period></MPD>'
    out = dashlive.absolute(text, URL + "?a=1&b=2")
    assert out.startswith(f"<MPD><BaseURL>{URL}?a=1&amp;b=2</BaseURL>")
    assert "<BaseURL>p/</BaseURL>" in out
    text = '<MPD><BaseURL>https://other.example/x/</BaseURL><Period/></MPD>'
    assert "<BaseURL>https://other.example/x/</BaseURL>" in dashlive.absolute(text, URL)


# -- the local server ------------------------------------------------------------------

def test_proxy_serves_the_rewritten_manifest():
    shifts = iter([0, 1, 2])
    proxy = dashlive.Proxy(lambda url: (srf(next(shifts)), url))
    try:
        local = proxy.register(URL)
        assert local.startswith("http://127.0.0.1:") and local.endswith("/manifest.mpd")
        assert proxy.register(URL) == local
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        bodies = []
        for _i in range(3):
            with opener.open(local, timeout=5) as r:
                assert r.headers["Content-Type"] == "application/dash+xml"
                bodies.append(r.read().decode())
        assert bodies[0] == bodies[1] == bodies[2]
        assert 'start="PT0S"' in bodies[0]
        with pytest.raises(urllib.error.HTTPError) as e:
            opener.open(local.replace("/dash/", "/nothing/"), timeout=5)
        assert e.value.code == 404
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_proxy_passes_a_manifest_it_does_not_rewrite():
    plain = srf(kind="static")
    proxy = dashlive.Proxy(lambda url: (plain, url))
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(proxy.register(URL), timeout=5) as r:
            body = r.read().decode()
        assert "<SegmentTimeline>" in body and f"<BaseURL>{URL}</BaseURL>" in body
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_check(monkeypatch):
    monkeypatch.setattr(dashlive, "_fetch", lambda url: (srf(), url))
    assert dashlive.check("file:///x.mpd") == (None, "")
    assert dashlive.check(URL, srf(kind="static")) == (None, "")
    other = URL.replace("srf-1", "rts-1")
    assert dashlive.known(other) is None
    local, why = dashlive.check(other)
    assert local.startswith("http://127.0.0.1:") and why
    assert dashlive.known(other) == local


def test_is_dash():
    from lindvb.ipstream import is_dash
    assert is_dash(URL) and is_dash(URL + "?token=1")
    assert not is_dash("https://cdn.example/live.m3u8?x=.mpd")


def test_saved_live():
    """A saved manifest: live or not, and the address it can be fetched from."""
    assert dashlive.saved_live('<MPD type="static"><Period/></MPD>') == (False, "")
    assert dashlive.saved_live("<MPD type='dynamic'><Period/></MPD>") == (True, "")
    text = ('<mpd:MPD xmlns:mpd="urn:mpeg:dash:schema:mpd:2011" type="dynamic">'
            '<mpd:Location> https://h/live.mpd?a=1&amp;b=2 </mpd:Location></mpd:MPD>')
    assert dashlive.saved_live(text) == (True, "https://h/live.mpd?a=1&b=2")
    assert "web address" in dashlive.saved_live_message()
