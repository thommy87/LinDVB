"""A TS recording plays with the .srt files LinDVB wrote beside it."""

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from lindvb import library  # noqa: E402
from lindvb.player import _recording_subtitles  # noqa: E402

Gst.init(None)


def test_the_srt_beside_a_recording_is_its_subtitles(tmp_path):
    rec = tmp_path / "3sat_12-13_00-25_Parasite.ts"
    rec.write_bytes(b"")
    srt = tmp_path / "3sat_12-13_00-25_Parasite.Untertitel deutsch.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHallo\n")
    library.add_subtitle_files(rec, [srt])
    assert _recording_subtitles(Gst.filename_to_uri(str(rec))) == Gst.filename_to_uri(str(srt))


def test_no_srt_no_subtitles(tmp_path):
    rec = tmp_path / "ONE HD.mp4"
    rec.write_bytes(b"")
    assert _recording_subtitles(Gst.filename_to_uri(str(rec))) is None
    # a subtitle file named in the details but deleted since
    library.add_subtitle_files(rec, [tmp_path / "gone.srt"])
    assert _recording_subtitles(Gst.filename_to_uri(str(rec))) is None
    assert _recording_subtitles("https://example.org/live.m3u8") is None


def test_the_menu_names_the_rendition_of_the_srt():
    from lindvb.player import _recording_subtitles_label
    rec = Gst.filename_to_uri("/r/Film.ts")
    assert _recording_subtitles_label(rec, Gst.filename_to_uri("/r/Film.Deutsch.srt")) == "Deutsch"
    assert _recording_subtitles_label(rec, Gst.filename_to_uri("/r/Film.srt")) == "Subtitles (SRT)"
