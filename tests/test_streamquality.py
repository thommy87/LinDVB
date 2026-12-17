"""Picture quality of HLS/DASH streams: profiles, the variant they pick and
the demuxer settings that hold it (no GStreamer needed)."""

from lindvb import streamquality as sq

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=64000,CODECS="mp4a.40.2"
audio.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
360.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1400000,RESOLUTION=960x540
540.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720
720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080
1080i.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080
1080-low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720
cdn2/720.m3u8
"""

MPD = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static">
 <Period>
  <AdaptationSet contentType="video" mimeType="video/mp4">
   <Representation id="v1" bandwidth="500000" width="640" height="360"/>
   <Representation id="v2" bandwidth="2500000" width="1280" height="720"/>
   <Representation id="v3" bandwidth="8000000" width="3840" height="2160"/>
  </AdaptationSet>
  <AdaptationSet contentType="audio" mimeType="audio/mp4">
   <Representation id="a1" bandwidth="128000"/>
  </AdaptationSet>
 </Period>
</MPD>"""


def heights(found):
    return [(v["height"], v["bandwidth"]) for v in found]


def test_hls_variants_once_without_audio_only():
    assert heights(sq.variants(MASTER)) == [(360, 800000), (540, 1400000), (720, 3000000),
                                            (1080, 4000000), (1080, 5000000)]


def test_dash_video_representations():
    assert heights(sq.variants(MPD)) == [(360, 500000), (720, 2500000), (2160, 8000000)]


def test_profiles_are_ceilings():
    found = sq.variants(MASTER)
    assert sq.pick(found, "auto") is None
    assert sq.pick(found, "low")["height"] == 360
    assert sq.pick(found, "mid")["height"] == 540
    # 720p and two 1080 variants under HD: 1080, the higher bitrate
    assert sq.pick(found, "hd") == {"height": 1080, "width": 1920, "bandwidth": 5000000}
    assert sq.pick(sq.variants(MPD), "hd")["height"] == 720
    assert sq.pick(sq.variants(MPD), "uhd")["height"] == 2160


def test_nothing_fits_takes_the_lowest():
    only_hd = [{"height": 720, "width": 1280, "bandwidth": 3000000},
               {"height": 1080, "width": 1920, "bandwidth": 6000000}]
    assert sq.pick(only_hd, "low")["height"] == 720
    assert sq.pick(only_hd, "h480")["height"] == 720


def test_channel_choice_wins_over_the_profile():
    settings = {"stream_quality": "hd", "stream_qualities": {"a": "h720", "b": "bogus"}}
    assert sq.choice_for(settings, "a") == "h720"
    assert sq.choice_for(settings, "b") == "hd"        # not a choice: the profile
    assert sq.choice_for(settings, "c") == "hd"
    assert sq.pick(sq.variants(MASTER), "h720")["bandwidth"] == 3000000


def test_old_best_setting_is_uhd():
    assert sq.profile({"iptv_timeshift_quality": "best"}) == "uhd"
    assert sq.profile({"iptv_timeshift_quality": "auto"}) == "auto"
    assert sq.profile({"stream_quality": "mid", "iptv_timeshift_quality": "best"}) == "mid"


def test_without_picture_sizes_by_bitrate():
    text = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000\nlo.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2000000\nhi.m3u8\n")
    found = sq.variants(text)
    assert sq.pick(found, "low")["bandwidth"] == 2000000     # no sizes: the best
    entries = sq.menu_entries(found)
    assert [c for c, _v in entries] == ["b2000000", "b500000"]
    assert sq.pick(found, "b500000")["bandwidth"] == 500000
    assert sq.label(entries[0][1]) == "2.0 Mbit/s"


def test_menu_one_entry_per_height_best_first():
    entries = sq.menu_entries(sq.variants(MASTER))
    assert [(c, sq.label(v)) for c, v in entries] == [
        ("h1080", "1080p"), ("h720", "720p"), ("h540", "540p"), ("h360", "360p")]
    assert entries[0][1]["bandwidth"] == 5000000


def test_demuxer_settings():
    v = {"height": 720, "width": 1280, "bandwidth": 3000000}
    assert sq.demuxer_settings("hlsdemux2", None) == {}
    new = sq.demuxer_settings("dashdemux2", v)
    assert new["max-bitrate"] == 3000000 and new["start-bitrate"] == 3000000
    assert new["max-video-height"] == 720 and new["connection-bitrate"] > 3000000
    old = sq.demuxer_settings("hlsdemux", v, {"connection-speed": object(),
                                              "bitrate-limit": object()}.get)
    assert old == {"connection-speed": 3000, "bitrate-limit": 1.0}


def test_settings_migrate_best_to_uhd(tmp_path, monkeypatch):
    import json
    from lindvb import config
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"iptv_timeshift_quality": "best"}))
    monkeypatch.setattr(config.Settings, "path", path)
    s = config.Settings()
    assert s["stream_quality"] == "uhd" and "iptv_timeshift_quality" not in s


def test_only_variant_keeps_copies_and_renditions():
    text = MASTER.replace("#EXTM3U\n", '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",'
                                     'NAME="Deutsch",URI="de.m3u8"\n')
    out, held = sq.only_variant(text, "h720")
    assert held == "720p"
    assert [ln for ln in out.splitlines() if not ln.startswith("#EXT-X-STREAM")] == [
        "#EXTM3U", '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="Deutsch",URI="de.m3u8"',
        "720.m3u8", "cdn2/720.m3u8"]
    assert sq.only_variant(text, "auto") == (text, "")


def test_handover_with_a_quality():
    import base64
    from lindvb.streaminfo import handover_master
    assert handover_master(MASTER, "http://tv.example/live/master.m3u8", False) == (None, "")
    uri, why = handover_master(MASTER, "http://tv.example/live/master.m3u8", False, "mid")
    assert "540p" in why
    text = base64.b64decode(uri.split(",", 1)[1]).decode()
    assert [ln for ln in text.splitlines() if not ln.startswith("#")] == [
        "http://tv.example/live/540.m3u8"]
