"""ORF radio guide from ORF's audio API (no network)."""
import json
from datetime import datetime

from lindvb import orfaudio
from lindvb.channels import Channel

# two broadcasts as audioapi.orf.at/oe3/api/json/4.0/broadcasts/20261205 gave them
DAY = json.dumps([
    {"station": "oe3", "id": 105368, "programKey": "3WWE", "programTitle": None,
     "title": "Ö3 Wecker Weekendedition", "subtitle": "<p>Willkommen im Wochenende!</p>",
     "state": "S", "start": 1796446800000, "end": 1796461200000,
     "scheduledStart": 1796446800000, "scheduledEnd": 1796461200000},
    {"station": "oe3", "id": 108117, "programKey": "3CMSa", "programTitle": "Shopping",
     "title": "Ö3 Christmasshopping Samstag", "subtitle": None, "state": "S",
     "start": 1796461200000, "end": 1796472000000},
    {"title": "", "start": 1, "end": 2},                  # no title: left out
    {"title": "kaputt", "start": 5000, "end": 4000},      # ends before it starts
]).encode()


def test_parse():
    evs = orfaudio.parse(DAY)
    assert [e.title for e in evs] == ["Ö3 Wecker Weekendedition", "Ö3 Christmasshopping Samstag"]
    assert evs[0].start == 1796446800 and evs[0].duration == 4 * 3600
    assert evs[0].description == "Willkommen im Wochenende!" and evs[0].subtitle == ""
    assert evs[1].subtitle == "Shopping" and evs[1].programme_id == "108117"
    assert orfaudio.parse(b'{"error": 1}') == []


def test_names():
    for name in ("Ö1", "ORF OE1", "ORF RADIO OE1 DOLBY", "oe1"):
        assert orfaudio.norm_name(name) == "oe1", name
    assert orfaudio.norm_name("ORF HITRADIO OE3 VISUAL") == "oe3"
    assert orfaudio.norm_name("Radio Niederösterreich") == "niederoesterreich"
    assert orfaudio.norm_name("ORF Radio Kärnten") == "kaernten"


def test_bundled_stations():
    found = orfaudio.stations()
    assert len(found) == 13 and len({s.sid for s in found}) == 13
    assert found[0].ident == "audioapi.orf.at/orf/oe1"


def test_match_by_stream_then_name():
    def radio(name, url=""):
        return Channel(name=name, radio=True, delsys="iptv" if url else "dvb-s", url=url)
    by_url = radio("Mein Sender", "http://orf-live.ors-shoutcast.at/fm4-q2a")
    by_name = radio("ORF HITRADIO OE3")
    wien = radio("Radio Wien", "https://example.org/stream")
    other_host = radio("x", "http://example.org/fm4-q2a")
    tv = Channel(name="ORF1", radio=False)
    m = orfaudio.match([by_url, by_name, wien, other_host, tv])
    assert m[by_url.key].sid == "fm4" and m[by_name.key].sid == "oe3" and m[wien.key].sid == "wie"
    assert other_host.key not in m and tv.key not in m


def test_update_loads_three_days():
    calls = []

    def get(url):
        calls.append(url)
        if url.endswith("20261206"):
            raise OSError("404")
        return DAY

    radio = Channel(name="Hitradio Ö3", radio=True)
    now = datetime(2026, 12, 5, 12).timestamp()
    matched, guides, errors = orfaudio.update([radio], get=get, now=now)
    ident = matched[radio.key].ident
    assert sorted(calls) == ["https://audioapi.orf.at/oe3/api/json/4.0/broadcasts/20261205",
                             "https://audioapi.orf.at/oe3/api/json/4.0/broadcasts/20261206",
                             "https://audioapi.orf.at/oe3/api/json/4.0/broadcasts/20261207"]
    assert len(guides[ident]) == 2            # the same broadcasts twice: kept once
    assert errors == []                       # one day missing, the guide is there
    _, guides, errors = orfaudio.update([radio], get=lambda u: (_ for _ in ()).throw(OSError("off")),
                                        now=now)
    assert guides[ident] == [] and errors == ["audioapi.orf.at/oe3: off"]


LIVE = json.dumps([{"title": "Ö3 bei der Arbeit", "items": [
    {"type": "J", "start": 1000_000, "end": 1008_000},
    {"type": "M", "title": "See You Again", "interpreter": "Wiz Khalifa feat. Charlie Puth",
     "start": 1010_000, "end": 1237_200, "images": [{"category": "imgcov", "versions": [
         {"path": "https://radiobilder.orf.at/c/pr/1.jpg", "width": 600},
         {"path": "https://radiobilder.orf.at/c/st/1.jpg", "width": 400},
         {"path": "https://radiobilder.orf.at/c/big/1.jpg", "width": 1400}]}]},
    {"type": "M", "title": "Vienna Calling", "interpreter": "Falco", "start": 1240_000,
     "end": 1476_000},
]}]).encode()


def test_song_on_air():
    song = orfaudio.parse_live(LIVE, 1100)
    assert song == {"artist": "Wiz Khalifa feat. Charlie Puth", "title": "See You Again",
                    "cover": "https://radiobilder.orf.at/c/pr/1.jpg", "end": 1237.2}
    assert orfaudio.parse_live(LIVE, 1300)["cover"] == ""
    assert orfaudio.parse_live(LIVE, 1005) == {}          # a jingle: no song
    assert orfaudio.parse_live(b"[]", 1100) == {}
    assert orfaudio.now_playing("oe3", get=lambda u: LIVE, now=1300)["title"] == "Vienna Calling"
    assert orfaudio.now_playing("oe3", get=lambda u: (_ for _ in ()).throw(OSError())) == {}
    assert orfaudio.code_of("audioapi.orf.at/orf/oe3") == "oe3"
    assert orfaudio.code_of("debr.radiodns.ard.de:443/x/y") == ""
