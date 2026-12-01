"""Guides scraped from web pages: markup and entities in the texts (no GTK)."""
import json

from lindvb import epg
from lindvb.epg import EPGStore, Event, clean_text, read_xmltv

# what a guide sent for the internet radio "Rock Antenne"
SCRAPED = b"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="rockantenne.de"><display-name>Rock Antenne</display-name></channel>
  <programme start="20301126200000 +0100" stop="20301127000000 +0100" channel="rockantenne.de">
    <title>ROCK ANTENNE am Abend&lt;meta itemprop="endDate" content="2030-11-26T23:59:58+01:00"&gt; &lt;button type="button" class="fav"&gt;Merken&lt;/button&gt;</title>
    <desc>Die besten Songs&lt;br/&gt;Rock &amp;amp; Roll&lt;script&gt;var a = 1;&lt;/script&gt; &lt;div class="x</desc>
  </programme>
</tv>
"""


def test_scraped_guide():
    _, items = read_xmltv(SCRAPED)
    ev = items[0][1]
    assert ev.title == "ROCK ANTENNE am Abend"
    assert ev.description == "Die besten Songs\nRock & Roll"


def test_titles():
    assert clean_text("Tom &amp; Jerry", True) == "Tom & Jerry"
    assert clean_text("Tom & Jerry <3", True) == "Tom & Jerry <3"
    assert clean_text("&lt;b&gt;Live&lt;/b&gt; aus Berlin", True) == "Live aus Berlin"
    assert clean_text("Tagesschau", True) == "Tagesschau"
    assert clean_text("", True) == ""
    # words in angle brackets are not markup
    assert clean_text("Nachrichten <live>", True) == "Nachrichten <live>"
    assert clean_text("Konzert &lt;unplugged&gt;", True) == "Konzert <unplugged>"
    assert clean_text('Show<foo bar="1">rest', True) == "Show"


def test_descriptions():
    assert clean_text("Teil 1<p>Teil 2</p><!-- x -->") == "Teil 1\nTeil 2"
    assert clean_text("a &amp;amp;lt; b") == "a < b"
    assert clean_text("Nachrichten <live>") == "Nachrichten <live>"
    assert clean_text("<P>Gro\u00df</P><BR>Klein") == "Gro\u00df\n\nKlein"
    assert clean_text("Zeile 1<br><br><br><br>Zeile 2") == "Zeile 1\n\nZeile 2"
    # texts without markup are left as they are
    assert clean_text("Zeile 1\n\n\nZeile 2") == "Zeile 1\n\n\nZeile 2"


def test_cached_guide_is_cleaned(tmp_path, monkeypatch):
    path = tmp_path / "epg.json"
    monkeypatch.setattr(EPGStore, "path", path)
    dirty = Event(1900000000, 3600, 'Show<meta itemprop="x"> <button type="b')
    from dataclasses import asdict
    path.write_text(json.dumps({"version": 2, "events": {
        "xmltv:r": {"xmltv": [asdict(dirty)]},
        "1:2": {"eit": [asdict(Event(1900000000, 3600, "A &amp; B"))]}}}))
    store = EPGStore()
    assert store.events["xmltv:r"]["xmltv"][1900000000].title == "Show"
    # broadcast (EIT) texts are left as sent
    assert store.events["1:2"]["eit"][1900000000].title == "A &amp; B"
    assert epg.clean_event(dirty).title == "Show"
