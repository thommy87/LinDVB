"""Programme APIs of broadcasters without RadioDNS (no network); the answers
are cut down from what each API returned on 03.12.2026."""
import json
from datetime import datetime

from lindvb import stationapis as sa
from lindvb.channels import Channel

P = {p["id"]: p for p in sa.providers()}


_SID = iter(range(1, 10_000))


def radio(name, url=""):
    if url:
        return Channel(name=name, radio=True, delsys="iptv", url=url)
    return Channel(name=name, radio=True, delsys="dvb-s", sid=next(_SID))


# -- answers ---------------------------------------------------------------------------

ORF_DAY = json.dumps([
    {"id": 105368, "programTitle": None, "title": "Ö3 Wecker Weekendedition",
     "subtitle": "<p>Willkommen im Wochenende!</p>", "start": 1796446800000, "end": 1796461200000},
    {"id": 108117, "programTitle": "Shopping", "title": "Ö3 Christmasshopping Samstag",
     "subtitle": None, "start": 1796461200000, "end": 1796472000000},
    {"title": "", "start": 1, "end": 2},
]).encode()

ORF_LIVE = json.dumps([{"title": "Ö3 bei der Arbeit", "items": [
    {"type": "J", "start": 1000_000, "end": 1008_000},
    {"type": "M", "title": "See You Again", "interpreter": "Wiz Khalifa feat. Charlie Puth",
     "start": 1010_000, "end": 1237_200, "images": [{"category": "imgcov", "versions": [
         {"path": "https://radiobilder.orf.at/c/pr/1.jpg", "width": 600},
         {"path": "https://radiobilder.orf.at/c/big/1.jpg", "width": 1400}]}]}]}]).encode()

SRG_LIST = json.dumps({"channelList": [
    {"id": "dd0fa1ba", "title": "Radio SRF 3", "imageUrl": "https://download-media.srf.ch/3.png"}]}).encode()
SRG_GUIDE = json.dumps({"programGuide": [{"programList": [
    {"title": "Nachrichten", "startTime": "2026-12-04T03:00:00+01:00",
     "endTime": "2026-12-04T03:03:00+01:00", "imageUrl": "x", "imageIsFallbackUrl": True,
     "show": {"title": "Nachrichten", "lead": "Aktuelle Nachrichten rund um die Uhr."}}]}]}).encode()
SRG_SONGS = json.dumps({"songList": [
    {"isPlayingNow": True, "date": "2026-12-03T11:57:15+01:00", "duration": 155005,
     "title": "CELESTIAL", "artist": {"name": "Ed Sheeran"}},
    {"isPlayingNow": False, "date": "2026-12-03T11:54:35+01:00", "duration": 145008,
     "title": "WIRE TO WIRE", "artist": {"name": "Razorlight"}}]}).encode()

BBC_LIST = json.dumps({"data": [{"data": [
    {"type": "playable_item", "id": "bbc_radio_two",
     "network": {"short_title": "Radio 2", "long_title": "BBC Radio 2"}},
    {"type": "playable_item", "id": "bbc_radio_one",
     "network": {"short_title": "Radio 1"}}]}]}).encode()
BBC_GUIDE = json.dumps({"data": [
    {"id": "p0pl3vhk", "start": "2026-12-03T22:00:00Z", "end": "2026-12-04T00:00:00Z",
     "titles": {"primary": "The Good Groove with DJ Spoony", "secondary": "The Good Groove Mix"},
     "synopses": {"short": "Spoony hits the decks."},
     "image_url": "https://ichef.bbci.co.uk/images/ic/{recipe}/p0n1mppd.jpg"}]}).encode()
BBC_LIVE = json.dumps({"data": [
    {"segment_type": "music", "titles": {"primary": "Pulp", "secondary": "Disco 2000"},
     "image_url": "https://ichef.bbci.co.uk/images/ic/{recipe}/p0pf78fn.jpg",
     "offset": {"start": 5541, "end": 5815, "now_playing": True}}]}).encode()

RAI_LIST = json.dumps({"contents": [{"title": "Rai Radio 2", "channel": {
    "name": "Rai Radio 2", "palinsesto_url": "rai-radio-2",
    "logo": "/dl/components/img/sound/loghi/logo-rairadio2-transparent.png"}}]}).encode()
RAI_GUIDE = json.dumps({"events": [
    {"id": "ContentItem-1", "title": "Good Morning Radio2", "description": "Con Max Zoara.",
     "date": "04/12/2026", "hour": "06:00", "duration": "00:30:00",
     "image": "/dl/img/good-morning.jpg"},
    {"title": "kaputt", "date": "04/12/2026"}]}).encode()

CRO_LIST = json.dumps({"data": [
    {"id": "radiowave", "name": "Radio Wave", "asset": "https://data.rozhlas.cz/api/v2/asset/station/radiowave.jpg"},
    {"id": "radiozurnal", "name": "Radiožurnál"}]}).encode()
CRO_GUIDE = json.dumps({"data": [
    {"id": 21458516, "title": "Zprávy", "description": "Zpravodajství z Česka i ze světa.",
     "since": "2026-12-04T00:00:00+01:00", "till": "2026-12-04T00:09:00+01:00",
     "edition": {"asset": "https://data.rozhlas.cz/api/v2/asset/show/5997762.jpg"}}]}).encode()
CRO_LIVE = json.dumps({"data": {"station": "radiowave", "status": "onair",
                                "interpret": "JOSHUA IDEHEN", "track": "Say Less",
                                "files": [{"asset": "http://data.rozhlas.cz/api/v2/asset/cover/x.jpg"}]}}).encode()
CRO_QUIET = b'{"data": {"station": "plus", "status": "quiet"}}'

NPO = json.dumps({"data": {
    "radioBroadcasts": {"data": [{"name": "Top 2000 Stemweek", "from": "2026-12-03 12:00:00",
                                  "until": "2026-12-03 14:00:00",
                                  "radioPresenters": [{"name": "Annemieke Schollaardt"}]}]},
    "upcomingBroadcasts": {"data": [{"name": "Top 2000 Stemweek", "from": "2026-12-03 14:00:00",
                                     "until": "2026-12-03 16:00:00"}]},
    "radioTrackPlays": {"data": [{"artist": "Sabrina Carpenter", "song": "Espresso",
                                  "from": "2026-12-03 11:57:15", "until": "2026-12-03 12:00:06",
                                  "radioTracks": {"coverUrl": "https://i.scdn.co/image/x"}}]}}}).encode()


ANT_LIST = json.dumps({"success": True, "data": [
    {"channelkey": "live", "title": "ANTENNE BAYERN Live",
     "stream": {"mountpoint": "antenne", "mp3": "https://stream.antenne.de/antenne/stream/mp3"},
     "logo": [{"size": "150x150", "url": "https://www.antenne.de/media/a/1.webp"},
              {"size": "300x300", "url": "https://www.antenne.de/media/a/2.jpg"}]},
    {"channelkey": "oldie", "title": "OLDIE ANTENNE",
     "stream": {"mountpoint": "oldie-antenne"}, "logo": []},
    {"title": "kaputt"}]}).encode()
ANT_NOW = json.dumps({"success": True, "data": {
    "mountpoint": "antenne", "artist": "Lady Gaga", "title": "Hold My Hand", "class": "Music",
    "starttime": "2026-12-03T20:21:18.800+01:00",
    "cover": {"baseurl": "https://www.antenne.de/cover/", "filename": "292442",
              "sizes": ["200x200", "300x300", "600x600"]}}}).encode()
ANT_PROMO = json.dumps({"success": True, "data": {
    "mountpoint": "antenne", "artist": "", "title": "Geheimes Weihnachtsgeräusch",
    "class": "PROMOTION", "cover": None}}).encode()


# -- tests --------------------------------------------------------------------------------

def test_data_file():
    assert list(P) == ["orf", "srg", "bbc", "rai", "cro", "npo", "antenne"]
    assert all(p.get("label") for p in P.values())
    assert [p["id"] for p in sa.providers(off=["bbc", "npo"])] == ["orf", "srg", "rai", "cro", "antenne"]


def test_names():
    strip = P["orf"]["names_strip"]
    for name in ("Ö1", "ORF OE1", "ORF RADIO OE1 DOLBY"):
        assert sa.norm_name(name, strip) == "oe1", name
    assert sa.norm_name("ORF Radio Kärnten", strip) == "kaernten"
    assert sa.norm_name("ČRo Radiožurnál", P["cro"]["names_strip"]) == "radiozurnal"
    assert sa.norm_name("Radio", ["radio"]) == "radio"     # never empty


def test_station_lists_are_read_and_kept_a_week():
    calls = []

    def get(url):
        calls.append(url)
        return {"srg": SRG_LIST, "bbc": BBC_LIST, "rai": RAI_LIST, "cro": CRO_LIST}[
            next(k for k, v in (("srg", "srgssr"), ("bbc", "bbc"), ("rai", "raiplay"),
                                ("cro", "rozhlas")) if v in url)]
    cache = {}
    srg = sa.stations(P["srg"], cache, get, now=1e9)
    assert [s.sid for s in srg] == ["srf:dd0fa1ba"] * 1 + ["rts:dd0fa1ba", "rsi:dd0fa1ba",
                                                           "rtr:dd0fa1ba"]
    assert srg[0].logo == "https://download-media.srf.ch/3.png"
    bbc = sa.stations(P["bbc"], cache, get, now=1e9)
    assert bbc[0].names == ["BBC Radio 2", "BBC Radio 2"] and bbc[1].names == ["BBC Radio 1"]
    assert bbc[0].logo.endswith("/bbc_radio_two/blocks-colour_600x600.png")
    rai = sa.stations(P["rai"], cache, get, now=1e9)
    assert rai[0].sid == "rai-radio-2" and rai[0].logo.startswith("https://www.raiplaysound.it/dl/")
    assert [s.sid for s in sa.stations(P["cro"], cache, get, now=1e9)] == ["radiowave", "radiozurnal"]
    n = len(calls)
    sa.stations(P["bbc"], cache, get, now=1e9 + 3600)
    assert len(calls) == n                                  # from the cache
    assert sa.stations(P["bbc"], cache, lambda u: b"junk", now=1e9 + 8 * 86400)[0].sid == \
        "bbc_radio_two"                                     # a broken answer: the old list
    assert [s.sid for s in sa.stations(P["orf"])][:3] == ["oe1", "oe3", "fm4"]


def test_match():
    orf = sa.stations(P["orf"])
    bbc = sa.stations(P["bbc"], {}, lambda u: BBC_LIST)
    npo = sa.stations(P["npo"])
    found = [(P["orf"], orf), (P["bbc"], bbc), (P["npo"], npo)]
    by_orf_stream = radio("Mein Sender", "http://orf-live.ors-shoutcast.at/fm4-q2a")
    by_bbc_stream = radio("R2", "https://lstn.lv/bbc.m3u8?station=bbc_radio_two&bitrate=96000")
    one_dance = radio("x", "http://stream.example/bbc_radio_one_dance/x.m3u8")
    by_name = radio("ORF HITRADIO OE3")
    npo2 = radio("NPO Radio 2")
    bbc1 = radio("BBC Radio 1")
    plain = radio("Radio 2")
    other_host = radio("y", "http://example.org/fm4-q2a")
    tv = Channel(name="ORF1", radio=False, delsys="dvb-s", sid=9999)
    m = sa.match([by_orf_stream, by_bbc_stream, one_dance, by_name, npo2, bbc1, plain,
                  other_host, tv], found)
    assert m[by_orf_stream.key].ident == "stationapi/orf/fm4"
    assert m[by_bbc_stream.key].sid == "bbc_radio_two"
    assert m[by_name.key].sid == "oe3" and m[npo2.key].sid == "npo-radio-2"
    assert m[bbc1.key].sid == "bbc_radio_one"
    for c in (one_dance, plain, other_host, tv):
        assert c.key not in m, c.name
    # a name two broadcasters' stations carry matches neither
    twin = sa._service("npo", "x", ["ORF Hitradio Ö3"])
    assert sa.match([by_name], found + [(P["npo"], [twin])]) == {}
    assert sa.station_of("stationapi/srg/srf:dd0fa1ba") == ("srg", "srf:dd0fa1ba")
    assert sa.station_of("debr.radiodns.ard.de:443/x/y") == ("", "")


def _days(p, sid, answer, now):
    calls = []

    def get(url):
        calls.append(url)
        return answer
    s = sa.Service(sa.HOST, p, sid)
    events, error = sa.programmes(P[p], s, get, now)
    return events, calls, error


def test_guides():
    now = datetime(2026, 12, 4, 12).timestamp()
    evs, calls, _ = _days("orf", "oe3", ORF_DAY, now)
    assert calls[0] == "https://audioapi.orf.at/oe3/api/json/4.0/broadcasts/20261204"
    assert len(calls) == 3 and len(evs) == 2               # the same day thrice: kept once
    assert evs[0].description == "Willkommen im Wochenende!" and evs[1].subtitle == "Shopping"

    evs, calls, _ = _days("srg", "srf:dd0fa1ba", SRG_GUIDE, now)
    assert calls[1] == ("https://il.srgssr.ch/integrationlayer/2.0/srf/programGuide/radio/"
                        "byDate/2026-12-05?channelId=dd0fa1ba")
    assert evs[0].duration == 180 and evs[0].description.startswith("Aktuelle")
    assert evs[0].image == "" and evs[0].subtitle == ""

    evs, calls, _ = _days("bbc", "bbc_radio_two", BBC_GUIDE, now)
    assert calls[0].endswith("/schedules/bbc_radio_two/2026-12-04")
    assert evs[0].start == datetime.fromisoformat("2026-12-03T22:00:00+00:00").timestamp()
    assert evs[0].image == "https://ichef.bbci.co.uk/images/ic/400x400/p0n1mppd.jpg"

    evs, calls, _ = _days("rai", "rai-radio-2", RAI_GUIDE, now)
    assert calls[0] == "https://www.raiplaysound.it/palinsesto/app/rai-radio-2/04-12-2026.json"
    assert len(evs) == 1 and evs[0].duration == 1800
    assert evs[0].start == datetime.fromisoformat("2026-12-04T06:00:00+01:00").timestamp()

    evs, calls, _ = _days("cro", "radiozurnal", CRO_GUIDE, now)
    assert calls[0] == "https://api.rozhlas.cz/data/v2/schedule/day/2026/12/04/radiozurnal.json"
    assert evs[0].title == "Zprávy" and evs[0].duration == 540

    evs, calls, _ = _days("npo", "npo-radio-2", NPO, now)
    assert len(calls) == 1 and [e.duration for e in evs] == [7200, 7200]
    assert evs[0].description == "Annemieke Schollaardt"
    assert evs[0].start == datetime.fromisoformat("2026-12-03T12:00:00+01:00").timestamp()

    evs, _, error = _days("bbc", "bbc_radio_two", b"<html>", now)
    assert evs == [] and error.startswith("bbc/bbc_radio_two:")


def test_songs_on_air():
    def live(ident, answer, now):
        return sa.now_playing(ident, get=lambda u: answer, now=now)

    assert live("stationapi/orf/oe3", ORF_LIVE, 1100) == {
        "artist": "Wiz Khalifa feat. Charlie Puth", "title": "See You Again",
        "cover": "https://radiobilder.orf.at/c/pr/1.jpg", "end": 1237.2}
    assert live("stationapi/orf/oe3", ORF_LIVE, 1005) == {}            # a jingle
    song = live("stationapi/srg/srf:dd0fa1ba", SRG_SONGS, 0)
    assert (song["artist"], song["title"], song["cover"]) == ("Ed Sheeran", "CELESTIAL", "")
    assert song["end"] == datetime.fromisoformat("2026-12-03T11:57:15+01:00").timestamp() + 155.005
    song = live("stationapi/bbc/bbc_radio_two", BBC_LIVE, 0)
    assert (song["artist"], song["title"]) == ("Pulp", "Disco 2000")
    assert song["cover"] == "https://ichef.bbci.co.uk/images/ic/400x400/p0pf78fn.jpg"
    song = live("stationapi/cro/radiowave", CRO_LIVE, 0)
    assert (song["artist"], song["title"]) == ("Joshua Idehen", "Say Less")
    assert song["cover"].startswith("https://data.rozhlas.cz/")
    assert live("stationapi/cro/plus", CRO_QUIET, 0) == {}
    t = datetime.fromisoformat("2026-12-03T11:58:00+01:00").timestamp()
    assert live("stationapi/npo/npo-radio-2", NPO, t)["title"] == "Espresso"
    assert live("stationapi/npo/npo-radio-2", NPO, t + 3600) == {}      # that song is over
    assert live("stationapi/rai/rai-radio-2", b"{}", 0) == {}           # RAI names no songs
    assert live("stationapi/orf/oe3", b"junk", 0) == {}


def test_antenne_songs_also_for_radiodns_stations():
    """ANTENNE BAYERN: RadioDNS knows the stations but has no programme; the
    song on air comes from antenne.de, also for channels RadioDNS matched."""
    cache = {}
    found = sa.stations(P["antenne"], cache, lambda u: ANT_LIST, now=1e9)
    assert [s.sid for s in found] == ["antenne", "oldie-antenne"]
    assert found[0].names == ["ANTENNE BAYERN Live", "ANTENNE BAYERN"]
    assert found[0].logo == "https://www.antenne.de/media/a/2.jpg"
    stream = radio("Antenne Bayern", "https://stream.antenne.de/oldie-antenne/stream/mp3")
    stream.spi_id = "www.antenne.de:80/antenne.de/oldieantenne"      # matched by RadioDNS
    dvb = radio("ANTENNE BAYERN")
    dvb.spi_id = "www.antenne.de:80/antenne.de/antenne"
    other = radio("Bayern 3")
    assert sa.song_station(stream, cache) == "stationapi/antenne/oldie-antenne"
    assert sa.song_station(dvb, cache) == "stationapi/antenne/antenne"
    assert sa.song_station(other, cache) == ""
    assert sa.song_station(dvb, {}) == ""                  # no list yet: no network
    own = radio("x")
    own.spi_id = "stationapi/orf/oe3"
    assert sa.song_station(own, {}) == "stationapi/orf/oe3"
    assert sa.now_playing("stationapi/antenne/antenne", get=lambda u: ANT_NOW) == {
        "artist": "Lady Gaga", "title": "Hold My Hand",
        "cover": "https://www.antenne.de/cover/600x600/292442.jpg", "end": 0}
    assert sa.now_playing("stationapi/antenne/antenne", get=lambda u: ANT_PROMO) == {}
    s = sa.Service(sa.HOST, "antenne", "antenne")
    assert sa.programmes(P["antenne"], s, get=lambda u: 1 / 0) == ([], "")


def test_update(tmp_path):
    def get(url):
        if "audioapi" in url:
            return ORF_DAY
        if "rms.api.bbc" in url and "stations" in url:
            return BBC_LIST
        if "schedules" in url:
            return BBC_GUIDE
        if url.endswith(".png"):
            return b"\\x89PNG"
        raise OSError("offline")

    oe3, r2, other = radio("Hitradio Ö3"), radio("BBC Radio 2"), radio("Antenne Bayern")
    now = datetime(2026, 12, 4, 12).timestamp()
    cache = {}
    matched, guides, logos, errors = sa.update([oe3, r2, other], cache, get=get, now=now,
                                               logo_dir=tmp_path)
    assert set(matched) == {oe3.key, r2.key}
    assert len(guides["stationapi/orf/oe3"]) == 2 and len(guides["stationapi/bbc/bbc_radio_two"]) == 1
    assert list(logos) == ["stationapi/bbc/bbc_radio_two"]
    assert errors == []
    matched, *_ = sa.update([oe3, r2], cache, off=["bbc"], get=get, now=now, logo_dir=tmp_path)
    assert list(matched) == [oe3.key]


def test_the_streams_own_song_comes_first():
    """ICY StreamTitle or RDS RadioText of the stream win over the API song."""
    import types

    import pytest
    player = pytest.importorskip("lindvb.player")          # needs GStreamer
    shown = []
    p = types.SimpleNamespace(_token=1, metadata={}, own_titles=False,
                              emit=lambda _sig, md: shown.append(md))
    upd = player.Player._update_metadata
    upd(p, {"title": "API song", "artist": "A"}, 1, source="api")
    assert p.metadata["title"] == "API song" and not p.own_titles
    upd(p, {"organization": "Radio X"}, 1)                 # no song: the API may go on
    assert not p.own_titles
    upd(p, {"title": "Stream song"}, 1)
    assert p.own_titles and p.metadata == {"title": "Stream song", "organization": "Radio X"}
    upd(p, {"title": "API song 2", "artist": "B"}, 1, source="api")
    assert p.metadata["title"] == "Stream song"
    assert len(shown) == 3
