"""The channel search counts the TV and radio channels it found."""

from lindvb.channels import Channel
from lindvb.scan import count_kinds


def test_nothing_found():
    assert count_kinds([]) == (0, 0)


def test_tv_and_radio():
    chans = [Channel("Das Erste HD", video_pid=5101, audio_pids=[5102]),
             Channel("ZDF HD", video_pid=6110, audio_pids=[6120]),
             Channel("Bayern 3", radio=True, audio_pids=[1234])]
    assert count_kinds(chans) == (2, 1)
