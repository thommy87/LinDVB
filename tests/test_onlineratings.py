# SPDX-License-Identifier: GPL-2.0-or-later
"""Critics' ratings from TMDB, TheTVDB and OMDb (lindvb.onlineratings):
title matching, the order of the sources, pace, limits, the cache and the
programme magazine's use of them. No network: the answers are made up."""

import json
import threading
import urllib.parse

import pytest

from lindvb import onlineratings as orx
from lindvb.epg import Event


class FakeHTTP:
    """Answers by host and path; records every request."""

    def __init__(self, routes):
        self.routes = routes            # (host, path) -> answer or callable(params, data)
        self.calls = []

    def __call__(self, url, headers=None, data=None, timeout=None):
        u = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(u.query))
        self.calls.append((u.netloc, u.path, params, dict(headers or {}), data))
        answer = self.routes.get((u.netloc, u.path))
        if callable(answer):
            return answer(params, data)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def hosts(self):
        return [c[0] for c in self.calls]


TMDB_HOST = "api.themoviedb.org"
TVDB_HOST = "api4.thetvdb.com"
OMDB_HOST = "www.omdbapi.com"


def make(keys, routes, tmp_path=None, **settings):
    s = {"ratings_online": True, "epg_language": "deu"}
    s.update({orx.KEYS[k]: v for k, v in keys.items()})
    s.update(settings)
    http = FakeHTTP(routes)
    cache = orx.RatingCache(tmp_path / "ratings.json" if tmp_path else "")
    clock = [0.0]
    slept = []

    def sleep(t):
        slept.append(t)
        clock[0] += t
    r = orx.OnlineRatings(s, cache=cache, http=http, clock=lambda: clock[0], sleep=sleep)
    return r, http, slept


def test_titles_are_cleaned_and_compared_loosely():
    assert orx.clean_title("Der Pate (1/2)") == "Der Pate"
    assert orx.clean_title("Tatort (Wh.) [HD]") == "Tatort"
    assert orx.clean_title("Shoah - Teil 2") == "Shoah"
    assert orx.clean_title("(500) Days of Summer") == "(500) Days of Summer"
    assert orx.norm("Amélie") == orx.norm("amelie")
    assert orx.norm("Fast & Furious") == orx.norm("Fast and Furious")
    assert orx.norm("Die Straße") == orx.norm("Die Strasse")
    assert orx.episode_numbers("S2 E5") == (2, 5)
    assert orx.episode_numbers("Folge 12") == (0, 0)
    assert orx.ten(7.25) == "7.2/10" or orx.ten(7.25) == "7.3/10"
    assert orx.ten("8") == "8/10" and orx.ten(0) == "" and orx.ten("N/A") == ""


def test_query_keys():
    ev = Event(0, 5400, "Der Pate (OmU)", year=1972)
    q = orx.query_for(ev, "movie")
    assert q.key == "movie|derpate|1972"
    ep = Event(0, 2700, "Tatort", episode="S3 E7")
    assert orx.query_for(ep, "series").key == "series|tatort||3x7"
    # a film has no episode
    assert orx.Query("movie", "X", 2000, 1, 2).key == "movie|x|2000"


def test_tmdb_matches_title_and_year():
    results = {"results": [
        {"id": 1, "title": "Der Pate", "original_title": "The Godfather",
         "release_date": "1990-01-01", "vote_average": 5.0, "vote_count": 400},
        {"id": 2, "title": "Der Pate", "original_title": "The Godfather",
         "release_date": "1972-03-14", "vote_average": 8.7, "vote_count": 20000},
        {"id": 3, "title": "Der Pate II", "release_date": "1974-12-12",
         "vote_average": 8.6, "vote_count": 12000}]}
    r, http, _s = make({"tmdb": "abc"}, {(TMDB_HOST, "/3/search/movie"): results})
    assert r.lookup(orx.Query("movie", "Der Pate", 1972)) == ("8.7/10", "tmdb")
    host, path, params, headers, _d = http.calls[0]
    assert params["api_key"] == "abc" and params["language"] == "de"
    assert params["query"] == "Der Pate"
    # the original title matches too; no year: the one with most votes
    assert r.lookup(orx.Query("movie", "The Godfather")) == ("8.7/10", "tmdb")
    # nothing of that name: not found
    assert r.lookup(orx.Query("movie", "Der Pate III", 1990)) == ("", "")


def test_tmdb_bearer_token_and_too_few_votes():
    results = {"results": [{"id": 9, "title": "Nische", "release_date": "2020-01-01",
                            "vote_average": 9.9, "vote_count": 3}]}
    r, http, _s = make({"tmdb": "eyJhbGciOi.x.y"}, {(TMDB_HOST, "/3/search/movie"): results})
    assert r.lookup(orx.Query("movie", "Nische", 2020)) == ("", "")
    _h, _p, params, headers, _d = http.calls[0]
    assert "api_key" not in params
    assert headers["Authorization"] == "Bearer eyJhbGciOi.x.y"


def test_tmdb_series_episode_rating_and_fallback():
    search = {"results": [{"id": 77, "name": "Babylon Berlin", "first_air_date": "2017-10-13",
                           "vote_average": 8.1, "vote_count": 900}]}
    routes = {(TMDB_HOST, "/3/search/tv"): search,
              (TMDB_HOST, "/3/tv/77/season/2/episode/5"): {"vote_average": 8.6, "vote_count": 40}}
    r, http, _s = make({"tmdb": "k"}, routes)
    assert r.lookup(orx.Query("series", "Babylon Berlin", 2018, 2, 5)) == ("8.6/10", "tmdb")
    # an episode without votes: the series' rating
    routes[(TMDB_HOST, "/3/tv/77/season/2/episode/5")] = None
    r2, _h, _s = make({"tmdb": "k"}, routes)
    assert r2.lookup(orx.Query("series", "Babylon Berlin", 2018, 2, 5)) == ("8.1/10", "tmdb")
    # a series that started after the year of the episode is another one
    assert r2.lookup(orx.Query("series", "Babylon Berlin", 2010)) == ("", "")


def test_order_tmdb_then_tvdb_then_omdb():
    """TMDB does not know it, TheTVDB finds it under its German title and
    gives the IMDb id: the rating comes from OMDb by that id (no TMDB key
    needed for that), and OMDb's title search is not needed any more."""
    tvdb_search = {"data": [{"name": "Dark", "year": "2017", "translations": {"deu": "Dark"},
                             "remote_ids": [{"id": "tt5753856", "sourceName": "IMDB"}]}]}

    def omdb(params, _data):
        if params.get("i") == "tt5753856":
            return {"Response": "True", "Title": "Dark", "imdbRating": "8.7"}
        return {"Response": "False", "Error": "Movie not found!"}
    routes = {(TMDB_HOST, "/3/search/tv"): {"results": []},
              (TVDB_HOST, "/v4/login"): {"data": {"token": "T"}},
              (TVDB_HOST, "/v4/search"): tvdb_search,
              (OMDB_HOST, "/"): omdb}
    r, http, _s = make({"tmdb": "k", "tvdb": "v", "omdb": "o"}, routes)
    assert r.lookup(orx.Query("series", "Dark", 2019)) == ("8.7/10", "tvdb")
    assert http.hosts() == [TMDB_HOST, TVDB_HOST, TVDB_HOST, TMDB_HOST, OMDB_HOST]
    login = http.calls[1]
    assert json.loads(json.dumps(login[4])) == {"apikey": "v"}
    assert http.calls[2][3]["Authorization"] == "Bearer T"


def test_tvdb_ids_to_tmdb():
    routes = {(TVDB_HOST, "/v4/login"): {"data": {"token": "T"}},
              (TVDB_HOST, "/v4/search"): {"data": [
                  {"name": "Das Boot", "year": "1981", "aliases": ["Boot, Das"],
                   "remote_ids": [{"id": "387", "sourceName": "TheMovieDB.com"}]}]},
              (TMDB_HOST, "/3/movie/387"): {"id": 387, "vote_average": 8.3, "vote_count": 2000},
              (TMDB_HOST, "/3/search/movie"): {"results": []}}
    r, http, _s = make({"tmdb": "k", "tvdb": "v"}, routes, rating_tvdb_pin="1234")
    assert r.lookup(orx.Query("movie", "Das Boot", 1981)) == ("8.3/10", "tvdb")
    assert http.calls[1][4] == {"apikey": "v", "pin": "1234"}


def test_omdb_title_search_checks_title_and_year():
    def omdb(params, _data):
        if params.get("t") == "Heat":
            return {"Response": "True", "Title": "Heat", "Year": "1995", "imdbRating": "8.3",
                    "imdbID": "tt0113277"}
        return {"Response": "True", "Title": "Something else", "Year": "1995",
                "imdbRating": "5.0"}
    r, http, _s = make({"omdb": "o"}, {(OMDB_HOST, "/"): omdb})
    assert r.lookup(orx.Query("movie", "Heat", 1995)) == ("8.3/10", "omdb")
    assert http.calls[0][2] == {"t": "Heat", "type": "movie", "y": "1995", "apikey": "o"}
    assert r.lookup(orx.Query("movie", "Heat", 1972)) == ("", "")
    assert r.lookup(orx.Query("movie", "Hitze", 1995)) == ("", "")


def test_rate_limit_bad_key_and_network_errors():
    routes = {(TMDB_HOST, "/3/search/movie"): orx.RateLimited(30),
              (OMDB_HOST, "/"): {"Response": "False", "Error": "Invalid API key!"}}
    r, http, _s = make({"tmdb": "k", "omdb": "o"}, routes)
    q = orx.Query("movie", "Heat", 1995)
    # TMDB must wait: unsure, so nothing is cached and it is asked again later
    assert r.lookup(q) is None
    n = len(http.calls)
    assert r.lookup(q) is None
    # TMDB rests (no request), OMDb refused the key and is not asked again
    assert len(http.calls) == n
    assert "omdb" in r._bad
    # after the pause TMDB is asked again
    routes[(TMDB_HOST, "/3/search/movie")] = orx.Unavailable("HTTP 502")
    r.clock = lambda: 1000.0
    assert r.lookup(q) is None
    assert r._off["tmdb"] == 1000.0 + orx.FAILED_WAIT
    # a new key: asked again
    r.configure({"rating_omdb_key": "new", "rating_tmdb_key": "k"})
    assert "omdb" not in r._bad and not r._off


def test_pace_between_requests():
    routes = {(TMDB_HOST, "/3/search/movie"): {"results": []}}
    r, http, slept = make({"tmdb": "k"}, routes)
    for i in range(3):
        r.lookup(orx.Query("movie", f"Film {i}"))
    assert len(http.calls) == 3
    assert len(slept) == 2 and all(abs(t - orx.INTERVAL["tmdb"]) < 1e-9 for t in slept)


def test_omdb_daily_allowance(tmp_path):
    routes = {(OMDB_HOST, "/"): {"Response": "False", "Error": "Movie not found!"}}
    r, http, _s = make({"omdb": "o"}, routes, tmp_path)
    day = r.cache.omdb_allowed() and r.cache.omdb_day[0]
    r.cache.omdb_day = [day, orx.OMDB_DAILY]
    assert r.lookup(orx.Query("movie", "Heat")) is None
    assert http.calls == []
    # the limit OMDb itself reports pauses it for hours
    r.cache.omdb_day = [day, 0]
    routes[(OMDB_HOST, "/")] = {"Response": "False", "Error": "Request limit reached!"}
    assert r.lookup(orx.Query("movie", "Heat")) is None
    assert r._off["omdb"] >= 6 * 3600


def test_cache_answers_and_expires(tmp_path):
    cache = orx.RatingCache(tmp_path / "ratings.json")
    cache.put("movie|heat|1995", "8.3/10", "tmdb", now=1000)
    cache.put("movie|nix|", "", "", now=1000)
    assert cache.get("movie|heat|1995", now=2000) == "8.3/10"
    assert cache.get("movie|nix|", now=2000) == ""
    assert cache.get("movie|other|", now=2000) is None
    assert cache.get("movie|nix|", now=1000 + orx.MISSING_TTL) is None
    assert cache.get("movie|heat|1995", now=1000 + orx.FOUND_TTL) is None
    # written and read again (old answers are dropped on the way)
    cache.put("movie|heat|1995", "8.3/10", "tmdb")
    cache.save()
    again = orx.RatingCache(tmp_path / "ratings.json")
    assert again.get("movie|heat|1995") == "8.3/10"
    assert "movie|nix|" not in again.entries


def test_without_keys_nothing_is_asked():
    r, http, _s = make({}, {})
    assert not r.enabled
    assert r.rating(orx.Query("movie", "Heat")) == ""
    assert r._thread is None and http.calls == []
    r2, _h, _s = make({"tmdb": "k"}, {}, ratings_online=False)
    assert not r2.enabled


def test_background_lookup_tells_the_views(tmp_path):
    routes = {(TMDB_HOST, "/3/search/movie"): {"results": [
        {"id": 1, "title": "Heat", "release_date": "1995-12-15",
         "vote_average": 7.9, "vote_count": 7000}]}}
    s = {"rating_tmdb_key": "k", "epg_language": "eng"}
    http = FakeHTTP(routes)
    done = threading.Event()
    r = orx.OnlineRatings(s, cache=orx.RatingCache(tmp_path / "r.json"), http=http)
    r.listeners.append(done.set)
    q = orx.Query("movie", "Heat", 1995)
    assert r.rating(q) == ""
    assert done.wait(5)
    assert r.rating(q) == "7.9/10"
    r.stop()
    assert orx.RatingCache(tmp_path / "r.json").get(q.key) == "7.9/10"


def test_language_for_tmdb(monkeypatch):
    assert orx.tmdb_language("deu") == "de"
    assert orx.tmdb_language("fra") == "fr"


# -- the programme magazine --------------------------------------------------

@pytest.fixture
def guidebook():
    return pytest.importorskip("lindvb.ui.guidebook")


class FakeRatings:
    enabled = True

    def __init__(self, answers):
        self.answers = answers
        self.asked = []

    def rating(self, query):
        self.asked.append(query.key)
        return self.answers.get(query.key, "")


def test_magazine_fills_in_film_and_series_ratings(guidebook):
    film = Event(1000, 5400, "Heat", genre="Spielfilm", year=1995)
    series = Event(1000, 2700, "Tatort", genre="Krimiserie", episode="S3 E7")
    news = Event(1000, 900, "Tagesschau", genre="Nachrichten")
    rated = Event(1000, 5400, "Alien", genre="Spielfilm", star_rating="3/5")
    ratings = FakeRatings({"movie|heat|1995": "8.3/10"})
    out = guidebook.with_online_rating(film, ratings)
    assert out.star_rating == "8.3/10" and film.star_rating == ""      # the guide's own stays
    assert guidebook.with_online_rating(series, ratings) is series
    assert guidebook.with_online_rating(news, ratings) is news
    assert guidebook.with_online_rating(rated, ratings) is rated       # the guide comes first
    assert ratings.asked == ["movie|heat|1995", "series|tatort||3x7"]
    assert guidebook.with_online_rating(film, None) is film


def test_cache_keeps_only_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(orx, "CACHE_MAX", 3)
    cache = orx.RatingCache(tmp_path / "ratings.json")
    import time as _time
    now = int(_time.time())
    for i in range(5):
        cache.put(f"movie|f{i}|", "7/10", "tmdb", now=now - 100 + i)
    cache.save()
    assert sorted(orx.RatingCache(tmp_path / "ratings.json").entries) == \
        ["movie|f2|", "movie|f3|", "movie|f4|"]
    assert set(cache.entries["movie|f4|"]) == {"r", "s", "t"}


def test_details_are_prepared_but_not_cached():
    """Overview in the guide's language and pictures: asked for only by
    details(), never by the rating lookup, and never kept."""
    search = {"results": [{"id": 5, "title": "Heat", "release_date": "1995-12-15",
                           "vote_average": 7.9, "vote_count": 7000,
                           "overview": "Ein Meisterdieb ...", "poster_path": "/p.jpg",
                           "backdrop_path": "/b.jpg"}]}
    r, http, _s = make({"tmdb": "k"}, {(TMDB_HOST, "/3/search/movie"): search})
    d = r.details(orx.Query("movie", "Heat", 1995))
    assert d["overview"] == "Ein Meisterdieb ..." and d["overview_lang"] == "de"
    assert d["poster"] == "https://image.tmdb.org/t/p/w500/p.jpg"
    assert d["backdrop"] == "https://image.tmdb.org/t/p/w1280/b.jpg"
    assert d["tmdb"] == "5"
    assert r.cache.entries == {}


def test_details_from_tvdb_in_the_guides_language():
    routes = {(TVDB_HOST, "/v4/login"): {"data": {"token": "T"}},
              (TVDB_HOST, "/v4/search"): {"data": [
                  {"name": "Dark", "year": "2017", "tvdb_id": "334824",
                   "overview": "A family saga", "overviews": {"deu": "Eine Familiensaga"},
                   "image_url": "https://artworks.thetvdb.com/dark.jpg",
                   "remote_ids": [{"id": "tt5753856", "sourceName": "IMDB"}]}]},
              (OMDB_HOST, "/"): {"Response": "True", "Title": "Dark", "imdbRating": "8.7",
                                 "Plot": "A family saga", "Poster": "N/A"}}
    r, _http, _s = make({"tvdb": "v", "omdb": "o"}, routes)
    d = r.details(orx.Query("series", "Dark"))
    assert d["overview"] == "Eine Familiensaga" and d["overview_lang"] == "deu"
    assert d["poster"] == "https://artworks.thetvdb.com/dark.jpg"
    assert d["tvdb"] == "334824" and d["imdb"] == "tt5753856"


def test_magazine_shows_the_rating_once_it_arrived(tmp_path):
    """The programme magazine asks for its films, lays the page out again
    when the rating came, and the guide itself stays without it."""
    import time
    import types
    gi = pytest.importorskip("gi")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gtk
    if not Gtk.init_check():
        pytest.skip("no display")
    from windowsmoke import headless_app
    from lindvb.channels import Channel
    from lindvb.ui import guidebook as gb
    from lindvb.ui.epg import EPGWindow
    app = headless_app()
    app.reminders = types.SimpleNamespace(has=lambda *a: False)
    app.settings[gb.STYLE_KEY] = "europe"
    routes = {(TMDB_HOST, "/3/search/movie"): {"results": [
        {"id": 1, "title": "Heat", "release_date": "1995-12-15",
         "vote_average": 7.9, "vote_count": 7000}]}}
    app.ratings = orx.OnlineRatings({"rating_tmdb_key": "k"},
                                    cache=orx.RatingCache(tmp_path / "r.json"),
                                    http=FakeHTTP(routes), main_call=GLib.idle_add)
    ch = Channel(name="Das Erste", delsys="dvbt", frequency=474000000, sid=1)
    app.db.channels.append(ch)
    evening = gb.day_bounds(time.time())[0] + 15 * 3600 + 900          # 20.15
    app.epg.add_many(ch.epg_key, [Event(evening, 6000, "Heat", genre="Spielfilm", year=1995)],
                     "eit")
    win = EPGWindow(app, None)
    try:
        mag = win.magazine
        mag._on_resize(None, 1300, 800)
        ctx = GLib.MainContext.default()
        end = time.monotonic() + 5

        def shown():
            return [h.event.star_rating for h in mag._page.hits if h.event.title == "Heat"]
        while time.monotonic() < end and "7.9/10" not in shown():
            ctx.iteration(False)
            time.sleep(0.01)
        assert "7.9/10" in shown()
        assert all(not e.star_rating for e in app.epg.for_key(ch.epg_key))
    finally:
        win.emit("close-request")
        win.destroy()
    assert app.ratings.listeners == []
    app.ratings.stop()


def test_tonights_pick_takes_the_online_ratings(guidebook):
    """The US magazine's "Tonight's Pick" weighs the ratings from the
    internet like the guide's own: the best-rated evening film wins."""
    from lindvb.ui import guidebook_us as us
    import time
    ds = guidebook.day_bounds(time.time())[0]
    at = us.at_hour(ds, 21)
    a = Event(at, 6000, "Heat", genre="Movie", year=1995, image="https://img/a.jpg")
    b = Event(at, 6600, "Alien", genre="Movie", year=1979)
    c = Event(at, 5400, "Stars", genre="Movie", star_rating="3/5")         # the guide's 6/10
    ratings = FakeRatings({"movie|heat|1995": "8.3/10", "movie|alien|1979": "8.5/10"})
    page = [(ch, [guidebook.with_online_rating(e, ratings) for e in evs])
            for ch, evs in (("A", [a]), ("B", [b]), ("C", [c]))]
    pick = us.tonights_pick(page, ds)
    assert pick[0] == "B" and pick[1].title == "Alien"
    # without the online ratings the guide's rated film is the pick
    assert us.tonights_pick([("A", [a]), ("B", [b]), ("C", [c])], ds)[0] == "C"


def test_programmes_without_genre_count_as_films_by_year_and_length(guidebook):
    film = Event(1000, 100 * 60, "Heat", year=1995)
    short = Event(1000, 30 * 60, "Heat", year=1995)
    no_year = Event(1000, 100 * 60, "Markus Lanz")
    talk = Event(1000, 100 * 60, "Markus Lanz", genre="Talkshow", year=2026)
    assert guidebook.rating_kind(film) == "movie"
    assert guidebook.rating_kind(short) == guidebook.rating_kind(no_year) == ""
    assert guidebook.rating_kind(talk) == ""
    assert guidebook.rating_kind(Event(1000, 2700, "Tatort", genre="Krimiserie")) == "series"


def test_the_debug_log_says_what_was_looked_up(guidebook, monkeypatch):
    lines = []
    monkeypatch.setattr(orx.debuglog, "write", lambda cat, *p: lines.append(
        f"{cat}: {' '.join(map(str, p))}"))

    def omdb(params, _data):
        if params.get("t") == "Heat":
            return {"Response": "True", "Title": "Heat", "Year": "1995", "imdbRating": "8.3"}
        if params.get("t") == "Der Pate":
            return {"Response": "False", "Error": "Movie not found!"}
        return {"Response": "False", "Error": "Invalid API key!"}
    r, _http, _s = make({"omdb": "o"}, {(OMDB_HOST, "/"): omdb})
    assert any("OMDb with key" in x and "TMDB no key" in x for x in lines)
    r.lookup(orx.Query("movie", "Heat", 1995))
    r.lookup(orx.Query("movie", "Der Pate", 1972))
    r.lookup(orx.Query("movie", "Alien", 1979))
    assert 'Ratings: OMDb "Heat" (movie, 1995): 8.3/10' in lines
    assert 'Ratings: OMDb "Der Pate" (movie, 1972): no rating found' in lines
    assert any("OMDb: the API key was refused" in x for x in lines)
    # the magazine tells what it asked for
    tally = {}
    ratings = FakeRatings({"movie|heat|1995": "8.3/10"})
    for ev in (Event(1000, 6000, "Heat", year=1995), Event(1000, 900, "Tagesschau"),
               Event(1000, 2700, "Tatort", genre="Krimiserie"),
               Event(1000, 900, "Wetter", genre="Nachrichten")):
        guidebook.with_online_rating(ev, ratings, tally)
    assert tally == {"films rated online": 1, "without genre": 1,
                     "series looked up or unknown": 1, "no film or series": 1}
