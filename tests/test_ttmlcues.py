# SPDX-License-Identifier: GPL-2.0-or-later
"""The cues of TTML samples (EBU-TT-D in DASH, lindvb.ttmlcues)."""

import stppmedia

from lindvb import ttmlcues as T


def test_time_expressions():
    assert T.parse_time("01:02:03.250") == 3723.25
    assert T.parse_time("00:00:01:12", frame_rate=25) == 1.48
    assert T.parse_time("900000t", tick_rate=90000) == 10.0
    assert T.parse_time("1.5s") == 1.5 and T.parse_time("250ms") == 0.25
    assert T.parse_time("soon") is None


def test_a_document_gives_its_cues_with_line_breaks():
    doc = stppmedia.ttml([(1, 2.5, "Erster Satz"), (3, 5, "Zweiter\nSatz")])
    assert T.parse_ttml(doc) == [(1.0, 2.5, "Erster Satz"), (3.0, 5.0, "Zweiter\nSatz")]
    assert T.parse_ttml(b"<not ttml") == []


def test_times_from_the_body_and_timed_spans():
    doc = (b'<tt xmlns="http://www.w3.org/ns/ttml"><body begin="10s"><div>'
           b'<p begin="1s" end="3s"><span begin="0s" end="1s">a</span>'
           b'<span begin="1s" end="2s">b</span></p></div></body></tt>')
    assert T.parse_ttml(doc) == [(11.0, 12.0, "a"), (12.0, 13.0, "b")]


def test_the_track_timeline_and_the_sample_start_are_both_read():
    on_track = T.parse_ttml(stppmedia.ttml([(1001, 1002, "a")]))
    from_start = T.parse_ttml(stppmedia.ttml([(1001, 1002, "a")], base=1000))
    assert T.sample_cues(on_track, 1000, 2) == [(1.0, 2.0, "a")]
    assert T.sample_cues(from_start, 1000, 2) == [(1.0, 2.0, "a")]
    # near the start of the track both would fit: inside the sample wins
    assert T.sample_cues([(0.0, 1.0, "a")], 4, 2) == [(0.0, 1.0, "a")]
    assert T.sample_cues([(4.5, 5.0, "a")], 4, 2) == [(0.5, 1.0, "a")]
    assert T.sample_cues([(5000, 5001, "x")], 1000, 2) is None


def test_a_cue_across_two_samples_is_one():
    out = []
    j = T.Joiner(lambda *cue: out.append(cue))
    j.sample([(1, 2, "a"), (1.2, 1.5, "b")], 2)
    assert out == [(1.2, 1.5, "b")]
    j.sample([(2, 3, "a"), (3.5, 4, "c")], 4)
    j.flush()
    assert out == [(1.2, 1.5, "b"), (1, 3, "a"), (3.5, 4, "c")] and j.joined == 1
