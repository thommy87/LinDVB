# SPDX-License-Identifier: GPL-2.0-or-later
"""A web page is no channel list (28.11.2026): the address of GitHub's page
of a playlist ("…/blob/main/ch.m3u") gave its HTML, which was read as an
M3U by its name. Each line became a "channel", one named with a whole line
of 828,228 characters; the channel list drew it 1.4 million pixels wide,
GTK could not make the window's surface (Wayland) and crashed, at every
start after that."""

import json

import pytest

from lindvb.channels import (TEXT_MAX, Channel, ChannelDB, WebPageError, download_name,
                             import_data, raw_url, short_text)

M3U = ("#EXTM3U\n"
       '#EXTINF:-1 group-title="Switzerland" radio="true",Radio Swiss Jazz\n'
       "http://stream.srg-ssr.ch/m/rsj/aacp_32\n")


def _github_page(text):
    """What GitHub serves for the page of a file: HTML, the file's lines in
    one long line of JSON."""
    head = ['<!DOCTYPE html><html lang="en" data-color-mode="auto"><head>',
            '<meta charSet="utf-8"/>', "</head><body>"]
    data = json.dumps({"payload": {"blob": {"rawLines": text.splitlines() * 400}}})
    return "\n".join(head + [f'<script type="application/json">{data}</script>',
                             "</body></html>"]).encode()


@pytest.mark.parametrize("page, raw", [
    ("https://github.com/AlonDrilich/radio-playlists/blob/main/countries/ch.m3u",
     "https://raw.githubusercontent.com/AlonDrilich/radio-playlists/main/countries/ch.m3u"),
    ("https://www.github.com/o/r/blob/v1.0/a/b/tv.m3u8",
     "https://raw.githubusercontent.com/o/r/v1.0/a/b/tv.m3u8"),
    ("https://gitlab.com/group/sub/repo/-/blob/main/list.m3u",
     "https://gitlab.com/group/sub/repo/-/raw/main/list.m3u"),
    ("https://codeberg.org/o/r/src/branch/main/list.m3u",
     "https://codeberg.org/o/r/raw/branch/main/list.m3u"),
])
def test_the_page_of_a_file_gives_the_file(page, raw):
    assert raw_url(page) == raw


@pytest.mark.parametrize("url", [
    "https://raw.githubusercontent.com/o/r/main/ch.m3u",
    "https://github.com/o/r/releases/download/v1/list.m3u",
    "https://github.com/o/r",
    "https://iptv-org.github.io/iptv/index.m3u",
    "http://192.168.1.5:9981/playlist",
])
def test_other_addresses_stay(url):
    assert raw_url(url) == url


def test_a_web_page_is_no_channel_list():
    url = "https://github.com/AlonDrilich/radio-playlists/blob/main/countries/ch.m3u"
    with pytest.raises(WebPageError):
        import_data(_github_page(M3U), download_name(url), source=url)
    with pytest.raises(WebPageError):                       # saved to disk as .m3u
        import_data(b"\n  <html><body>404</body></html>", "list.m3u")
    # the list itself, and one that starts with a blank line
    assert [c.name for c in import_data(M3U.encode(), "ch.m3u")] == ["Radio Swiss Jazz"]
    assert len(import_data(b"\n\n" + M3U.encode(), "ch.m3u")) == 1


def test_names_groups_and_lists_are_cut():
    c = Channel(name="x" * 828_228, delsys="iptv", url="http://a", category="g " * 500,
                root="r" * 300)
    assert len(c.name) == len(c.category) == len(c.root) == TEXT_MAX
    assert c.name.endswith("…")
    assert Channel(name="ARD", delsys="iptv").name == "ARD"          # a name as it is
    assert short_text("a  b") == "a  b" and short_text(None) is None


def test_a_channel_list_with_such_names_still_loads(tmp_path, monkeypatch):
    """Lists saved before: the names are cut as they are read, so LinDVB
    starts again and the list can be removed (Preferences > Internet)."""
    path = tmp_path / "channels.json"
    path.write_text(json.dumps([{"name": "<!DOCTYPE html>" + "y" * 900_000, "delsys": "iptv",
                                 "url": "<!DOCTYPE html>"}, {"name": "3sat", "delsys": "iptv",
                                                             "url": "https://3sat"}]))
    monkeypatch.setattr(ChannelDB, "path", path)
    db = ChannelDB.__new__(ChannelDB)
    db.load()
    assert [len(c.name) for c in db.channels] == [TEXT_MAX, 4]
