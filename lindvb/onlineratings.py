# SPDX-License-Identifier: GPL-2.0-or-later
"""Critics' ratings of films and series from the internet. No GTK.

The guide's own rating comes first: the broadcaster's EPG and the XMLTV
guides (Event.star_rating). Where a programme has none, LinDVB asks the
online databases the user gave an API key for, in the order Kodi uses:

1. TMDB (The Movie Database): search by title and year, the average vote.
2. TheTVDB: finds the programme by its title in many languages and gives
   its IMDb and TMDB ids; the rating then comes from TMDB or OMDb by id
   (TheTVDB itself has no ratings).
3. OMDb: the IMDb rating, by title and year.

Every source is optional (no key, no requests). The lookups run on one
background thread, one request at a time with a pause per source, never
more than OMDb's daily allowance; the answers (also "not found") are kept
in ``ratings.json`` in the cache folder so a programme is asked for once
a month. Only films and series are looked up (the caller says which);
the programme magazine asks for the programmes of the page it shows.

Only the rating is kept. For later, *OnlineRatings.details()* asks the
same sources for the overview (in the guide's language where they have
it), poster and episode still; nothing calls it yet and nothing of it is
cached.
"""

import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, debuglog
from .config import CACHE_DIR

USER_AGENT = f"LinDVB/{__version__}"
TIMEOUT = 15

FOUND_TTL = 30 * 86400          # a rating is asked for again after a month
MISSING_TTL = 7 * 86400         # "not found" after a week (new films get votes)
FAILED_WAIT = 1800              # a source that failed (network, 5xx) rests this long
MIN_VOTES = 10                  # fewer TMDB votes: no rating
QUEUE_MAX = 300
CACHE_MAX = 5000                # answers kept at most (the oldest go first)
SAVE_DELAY = 10                 # s after a new answer before the cache is written

# seconds between two requests of a source (TMDB allows about 40 a second,
# TheTVDB and OMDb ask for restraint; OMDb's free key has 1000 a day)
INTERVAL = {"tmdb": 0.3, "tvdb": 0.5, "omdb": 1.0}
OMDB_DAILY = 900

SOURCES = ("tmdb", "tvdb", "omdb")
LABELS = {"tmdb": "TMDB", "tvdb": "TheTVDB", "omdb": "OMDb"}
KEYS = {"tmdb": "rating_tmdb_key", "tvdb": "rating_tvdb_key", "omdb": "rating_omdb_key"}

TMDB = "https://api.themoviedb.org/3"
TVDB = "https://api4.thetvdb.com/v4"
OMDB = "https://www.omdbapi.com/"


FAILED = object()                # a request that could not be made or answered


class RateLimited(Exception):
    def __init__(self, wait=60):
        super().__init__(f"rate limited, wait {wait} s")
        self.wait = wait


class BadKey(Exception):
    pass


class Unavailable(Exception):
    pass


# -- what is looked up -----------------------------------------------------------

# "(1/3)", "(OmU)", "(Wh.)", "- Teil 2", "[HD]" at the end of a guide title
_TITLE_TAIL = re.compile(
    r"(\s*(\([^()]*\)|\[[^\[\]]*\]|\s[-–:]\s*(teil|part|folge|episode)\s*\d+))+\s*$", re.I)


def clean_title(title):
    """The title as the databases know it: without the guide's additions."""
    t = _TITLE_TAIL.sub("", (title or "").strip()).strip()
    return t or (title or "").strip()


def norm(title):
    """Title for comparing: lower case, no accents, punctuation or spaces."""
    t = unicodedata.normalize("NFKD", (title or "").casefold())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = t.replace("&", "and").replace("ß", "ss")
    return re.sub(r"[^0-9a-z\u0080-￿]+", "", t)


def episode_numbers(text):
    """(season, episode) from the guide's "S2 E5", or (0, 0)."""
    m = re.search(r"S\s*(\d+)\s*E\s*(\d+)", text or "", re.I)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


class Query:
    """What to look up: *kind* "movie" or "series", the guide's title, the
    production year (0: unknown) and for a series the episode."""

    __slots__ = ("kind", "title", "year", "season", "episode")

    def __init__(self, kind, title, year=0, season=0, episode=0):
        self.kind = kind
        self.title = clean_title(title)
        self.year = int(year or 0)
        self.season, self.episode = (int(season or 0), int(episode or 0)) \
            if kind == "series" else (0, 0)

    @property
    def key(self):
        ep = f"|{self.season}x{self.episode}" if self.season and self.episode else ""
        return f"{self.kind}|{norm(self.title)}|{self.year or ''}{ep}"

    def __repr__(self):
        return f"Query({self.key!r})"

    def describe(self):
        """'"Der Pate" (movie, 1972)' for the debug log."""
        parts = [self.kind] + ([str(self.year)] if self.year else []) + \
            ([f"S{self.season} E{self.episode}"] if self.season and self.episode else [])
        return f'"{self.title}" ({", ".join(parts)})'


def query_for(event, kind):
    """The Query of a guide event that the caller filed as *kind*."""
    season, episode = episode_numbers(getattr(event, "episode", ""))
    return Query(kind, event.title, getattr(event, "year", 0), season, episode)


def ten(value):
    """'7.2/10' from a number of 0-10, or '' for none."""
    try:
        v = round(float(value), 1)
    except (TypeError, ValueError):
        return ""
    if v <= 0 or v > 10:
        return ""
    return f"{v:g}/10"


def _year(text):
    m = re.match(r"\s*(\d{4})", str(text or ""))
    return int(m.group(1)) if m else 0


def year_fits(query, year):
    """Whether a database entry of *year* can be the programme. A film's
    year may be off by one (festival or cinema vs. TV), a series started
    in or before the year of the episode."""
    if not query.year or not year:
        return True
    if query.kind == "series":
        return year <= query.year + 1
    return abs(year - query.year) <= 1


# -- HTTP --------------------------------------------------------------------------

def http_json(url, headers=None, data=None, timeout=TIMEOUT):
    """GET (or POST *data* as JSON) *url* and decode the JSON answer.
    Raises RateLimited (429), BadKey (401/403), Unavailable (others)."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            try:
                wait = int(e.headers.get("Retry-After", "") or 60)
            except ValueError:
                wait = 60
            raise RateLimited(max(1, wait)) from None
        if e.code in (401, 403):
            raise BadKey(f"HTTP {e.code}") from None
        if e.code == 404:
            return None
        raise Unavailable(f"HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Unavailable(str(getattr(e, "reason", e))) from None


# -- the sources -----------------------------------------------------------------
#
# Each source answers (rating, details): the rating ("7.2/10" or "") and
# what else it told about the programme, kept for later use (not shown yet):
# "overview" (with "overview_lang", the language it is in), "poster",
# "backdrop", the episode's "episode_title", "episode_overview" and "still",
# and the ids "tmdb", "imdb", "tvdb".

TMDB_IMAGES = "https://image.tmdb.org/t/p/"


def _merge(into, details):
    """Add what *details* knows and *into* does not yet."""
    for k, v in (details or {}).items():
        if v and not into.get(k):
            into[k] = v
    return into


class TMDBSource:
    """The Movie Database: v3 API key or v4 read access token. Titles and
    overviews come in *language* where TMDB has them."""

    name = "tmdb"

    def __init__(self, key, language="", http=http_json):
        self.key = key.strip()
        self.language = language
        self.http = http

    def _get(self, path, **params):
        headers = {}
        if self.key.startswith("eyJ"):          # a v4 read access token (a JWT)
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        if self.language:
            params["language"] = self.language
        url = f"{TMDB}{path}?{urllib.parse.urlencode(params)}"
        return self.http(url, headers)

    def search(self, query):
        """The programme's TMDB entry, or None."""
        params = {"query": query.title, "include_adult": "false"}
        if query.kind == "movie":
            data = self._get("/search/movie", **params) or {}
            names, date = ("title", "original_title"), "release_date"
        else:
            data = self._get("/search/tv", **params) or {}
            names, date = ("name", "original_name"), "first_air_date"
        want = norm(query.title)
        best = None
        for r in (data.get("results") or [])[:20]:
            if want not in {norm(r.get(n, "")) for n in names}:
                continue
            if not year_fits(query, _year(r.get(date))):
                continue
            score = (bool(query.year) and _year(r.get(date)) == query.year,
                     r.get("vote_count") or 0)
            if best is None or score > best[0]:
                best = (score, r)
        return best[1] if best else None

    def _details(self, entry):
        out = {"tmdb": str(entry.get("id", "") or ""), "overview": entry.get("overview") or ""}
        if out["overview"]:
            out["overview_lang"] = self.language.split("-")[0] or "en"
        if entry.get("poster_path"):
            out["poster"] = f"{TMDB_IMAGES}w500{entry['poster_path']}"
        if entry.get("backdrop_path"):
            out["backdrop"] = f"{TMDB_IMAGES}w1280{entry['backdrop_path']}"
        imdb = entry.get("imdb_id") or (entry.get("external_ids") or {}).get("imdb_id")
        if imdb:
            out["imdb"] = imdb
        return out

    def rating_of(self, query, entry):
        details = self._details(entry)
        rating = ""
        if query.kind == "series" and query.season and query.episode:
            ep = self._get(f"/tv/{entry['id']}/season/{query.season}/episode/{query.episode}")
            if ep:
                _merge(details, {"episode_title": ep.get("name") or "",
                                 "episode_overview": ep.get("overview") or "",
                                 "still": f"{TMDB_IMAGES}w780{ep['still_path']}"
                                 if ep.get("still_path") else ""})
                if (ep.get("vote_count") or 0) >= MIN_VOTES:
                    rating = ten(ep.get("vote_average"))
        if not rating and (entry.get("vote_count") or 0) >= MIN_VOTES:
            rating = ten(entry.get("vote_average"))
        return rating, details

    def rating(self, query):
        entry = self.search(query)
        return self.rating_of(query, entry) if entry else ("", {})

    def by_ids(self, query, tmdb_id="", imdb_id=""):
        """The programme TheTVDB found, by its ids."""
        entry = None
        if tmdb_id:
            entry = self._get(f"/{'movie' if query.kind == 'movie' else 'tv'}/{tmdb_id}")
        elif imdb_id:
            found = self._get(f"/find/{imdb_id}", external_source="imdb_id") or {}
            hits = found.get("movie_results" if query.kind == "movie" else "tv_results") or []
            entry = hits[0] if hits else None
        return self.rating_of(query, entry) if entry and entry.get("id") else ("", {})


class OMDbSource:
    """The Open Movie Database: IMDb ratings (overviews in English)."""

    name = "omdb"

    def __init__(self, key, http=http_json):
        self.key = key.strip()
        self.http = http

    def _get(self, **params):
        params["apikey"] = self.key
        data = self.http(f"{OMDB}?{urllib.parse.urlencode(params)}", {}) or {}
        if str(data.get("Response", "")).lower() == "false":
            err = str(data.get("Error", "")).lower()
            if "limit" in err:
                raise RateLimited(6 * 3600)
            if "api key" in err or "no api" in err:
                raise BadKey(data.get("Error", ""))
            return None
        return data

    @staticmethod
    def _value(text):
        return "" if str(text or "").strip() in ("", "N/A") else str(text).strip()

    def _details(self, data, episode=None):
        out = {"imdb": self._value(data.get("imdbID")), "overview": self._value(data.get("Plot")),
               "poster": self._value(data.get("Poster"))}
        if out["overview"]:
            out["overview_lang"] = "en"
        if episode:
            out["episode_title"] = self._value(episode.get("Title"))
            out["episode_overview"] = self._value(episode.get("Plot"))
        return out

    def _with_episode(self, query, data):
        rating, ep = "", None
        if query.kind == "series" and query.season and query.episode and data.get("imdbID"):
            ep = self._get(i=data["imdbID"], Season=query.season, Episode=query.episode)
            rating = ten(ep.get("imdbRating")) if ep else ""
        return (rating or ten(data.get("imdbRating"))), self._details(data, ep)

    def by_imdb(self, query, imdb_id):
        data = self._get(i=imdb_id)
        return self._with_episode(query, data) if data else ("", {})

    def rating(self, query):
        params = {"t": query.title, "type": query.kind}
        if query.year and query.kind == "movie":
            params["y"] = query.year
        data = self._get(**params)
        if not data or norm(data.get("Title", "")) != norm(query.title) or \
                not year_fits(query, _year(data.get("Year"))):
            return "", {}
        return self._with_episode(query, data)


class TVDBSource:
    """TheTVDB v4: finds the programme (titles in many languages) and gives
    its IMDb / TMDB ids, which TMDB or OMDb turn into a rating; TheTVDB
    itself has none. Its overview comes in the guide's language where it
    has one."""

    name = "tvdb"
    TOKEN_TTL = 25 * 86400

    def __init__(self, key, pin="", language="", http=http_json):
        self.key = key.strip()
        self.pin = pin.strip()
        self.language = language       # ISO 639-2 ("deu"), as TheTVDB writes it
        self.http = http
        self._token = ""
        self._token_time = 0

    def _login(self):
        body = {"apikey": self.key}
        if self.pin:
            body["pin"] = self.pin
        data = self.http(f"{TVDB}/login", {}, body) or {}
        token = (data.get("data") or {}).get("token", "")
        if not token:
            raise BadKey("no token")
        self._token, self._token_time = token, time.time()

    def _get(self, path, **params):
        if not self._token or time.time() - self._token_time > self.TOKEN_TTL:
            self._login()
        url = f"{TVDB}{path}?{urllib.parse.urlencode(params)}"
        try:
            return self.http(url, {"Authorization": f"Bearer {self._token}"})
        except BadKey:
            self._token = ""            # expired: log in once more
            self._login()
            return self.http(url, {"Authorization": f"Bearer {self._token}"})

    def find(self, query):
        """The programme's ids and details ({"tmdb", "imdb", "tvdb",
        "overview", "poster" ...}), or None."""
        params = {"query": query.title, "type": query.kind, "limit": 20}
        if query.year and query.kind == "movie":
            params["year"] = query.year
        data = self._get("/search", **params) or {}
        want = norm(query.title)
        for r in data.get("data") or []:
            names = [r.get("name", "")] + list((r.get("translations") or {}).values()) + \
                list(r.get("aliases") or [])
            if want not in {norm(n) for n in names if isinstance(n, str)}:
                continue
            if not year_fits(query, _year(r.get("year") or r.get("first_air_time"))):
                continue
            out = {"tvdb": str(r.get("tvdb_id") or r.get("id") or "")}
            for rid in r.get("remote_ids") or []:
                src = str(rid.get("sourceName", "")).lower()
                if "imdb" in src:
                    out.setdefault("imdb", str(rid.get("id", "")))
                elif "moviedb" in src or "tmdb" in src:
                    out.setdefault("tmdb", str(rid.get("id", "")))
            overviews = r.get("overviews") or {}
            if self.language and overviews.get(self.language):
                out["overview"], out["overview_lang"] = overviews[self.language], self.language
            elif r.get("overview"):
                out["overview"] = r["overview"]
                out["overview_lang"] = r.get("primary_language") or ""
            if r.get("image_url"):
                out["poster"] = r["image_url"]
            return out
        return None


# -- the cache and the worker ------------------------------------------------------

class RatingCache:
    """Answers by Query.key: {"r": "7.2/10" or "", "s": source, "t": time},
    no more than CACHE_MAX of them.
    Also counts OMDb's requests of the day."""

    def __init__(self, path=None):
        self.path = path if path is not None else CACHE_DIR / "ratings.json"
        self.entries = {}
        self.omdb_day = ["", 0]
        self.dirty = False
        self.lock = threading.Lock()
        self.load()

    def load(self):
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            ent = data.get("entries")
            self.entries = ent if isinstance(ent, dict) else {}
            day = data.get("omdb_day")
            if isinstance(day, list) and len(day) == 2:
                self.omdb_day = day

    def save(self):
        if not self.path:
            return
        with self.lock:
            if not self.dirty:
                return
            now = time.time()
            # forget answers that would be asked again anyway
            keep = [(k, v) for k, v in self.entries.items()
                    if now - v.get("t", 0) < (FOUND_TTL if v.get("r") else MISSING_TTL)]
            keep.sort(key=lambda kv: kv[1].get("t", 0))
            self.entries = dict(keep[-CACHE_MAX:])
            data = json.dumps({"entries": self.entries, "omdb_day": self.omdb_day},
                              ensure_ascii=False, separators=(",", ":"))
            self.dirty = False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(data, encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def get(self, key, now=None):
        """The answer: "7.2/10", "" (none) or None (not asked yet / too old)."""
        e = self.entries.get(key)
        if not e:
            return None
        age = (now or time.time()) - e.get("t", 0)
        if age >= (FOUND_TTL if e.get("r") else MISSING_TTL):
            return None
        return e.get("r", "")

    def put(self, key, rating, source="", now=None):
        with self.lock:
            # only the rating: nothing else of the answer is kept
            entry = {"r": rating, "t": int(now or time.time())}
            if rating and source:
                entry["s"] = source
            self.entries[key] = entry
            self.dirty = True

    def omdb_allowed(self, now=None):
        day = time.strftime("%Y-%m-%d", time.gmtime(now or time.time()))
        if self.omdb_day[0] != day:
            self.omdb_day = [day, 0]
        return self.omdb_day[1] < OMDB_DAILY

    def omdb_used(self):
        self.omdb_day[1] += 1
        self.dirty = True


class OnlineRatings:
    """Looks up ratings in the background. *rating(query)* answers at once
    from the cache ("" while unknown) and queues a lookup; *on_found()* is
    called (through *main_call*, e.g. GLib.idle_add) when new ratings came."""

    def __init__(self, settings, cache=None, http=http_json, main_call=None,
                 clock=time.monotonic, sleep=time.sleep):
        self.cache = cache if cache is not None else RatingCache()
        self.http = http
        self.main_call = main_call or (lambda fn: fn())
        self.clock = clock
        self.sleep = sleep
        self.listeners = []
        self._queue = {}                 # key -> Query, in the order asked
        self._cv = threading.Condition()
        self._thread = None
        self._stop = False
        self._next = {}                  # source -> earliest clock() of its next request
        self._off = {}                   # source -> clock() until which it rests
        self._bad = set()                # sources whose key was refused
        self._save_at = 0
        self.configure(settings)

    # -- settings ----------------------------------------------------------------
    def configure(self, settings):
        self.language = tmdb_language(str(settings.get("epg_language", "") or ""))
        from .epgsources import norm_lang
        self.tvdb_language = norm_lang(self.language)
        keys = {s: str(settings.get(KEYS[s], "") or "").strip() for s in SOURCES}
        self.tvdb_pin = str(settings.get("rating_tvdb_pin", "") or "").strip()
        if keys != getattr(self, "keys", None):
            self._bad.clear()
            self._off.clear()
        self.keys = keys
        self.enabled = bool(settings.get("ratings_online", True)) and any(keys.values())
        self._clients = {}
        state = (self.enabled, tuple(bool(keys[n]) for n in SOURCES), self.language)
        if state != getattr(self, "_logged_state", None):
            self._logged_state = state
            if not bool(settings.get("ratings_online", True)):
                debuglog.write("Ratings", "online ratings switched off")
            else:
                debuglog.write("Ratings", "sources: " + ", ".join(
                    f"{LABELS[n]} {'with key' if keys[n] else 'no key'}" for n in SOURCES) +
                    f"; TMDB language {self.language or '-'}" +
                    ("" if self.enabled else " (nothing is looked up without a key)"))

    def client(self, name):
        if name not in self._clients:
            key = self.keys.get(name, "")
            if not key:
                c = None
            elif name == "tmdb":
                c = TMDBSource(key, self.language, self.http)
            elif name == "tvdb":
                c = TVDBSource(key, self.tvdb_pin, self.tvdb_language, self.http)
            else:
                c = OMDbSource(key, self.http)
            self._clients[name] = c
        return self._clients[name]

    # -- asking ----------------------------------------------------------------
    def rating(self, query):
        """"7.2/10" when known, else "" (and the lookup is queued)."""
        if not self.enabled or not norm(query.title):
            return ""
        key = query.key
        r = self.cache.get(key)
        if r is not None:
            return r
        self.request(query)
        return ""

    def request(self, query):
        with self._cv:
            # first asked, first looked up: the page on screen is laid out
            # before its neighbours
            self._queue.setdefault(query.key, query)
            while len(self._queue) > QUEUE_MAX:
                self._queue.pop(next(iter(self._queue)))
            if self._thread is None or not self._thread.is_alive():
                self._stop = False
                self._thread = threading.Thread(target=self._run, daemon=True,
                                                name="lindvb-ratings")
                self._thread.start()
            self._cv.notify()

    def stop(self):
        with self._cv:
            self._stop = True
            self._cv.notify()
        self.cache.save()

    # -- the worker -------------------------------------------------------------
    def _run(self):
        pending = False                 # new ratings the views have not heard of
        told = self.clock()
        while True:
            with self._cv:
                if not self._queue and not self._stop:
                    self._cv.wait(SAVE_DELAY)
                if self._stop:
                    return
                query = self._queue.pop(next(iter(self._queue))) if self._queue else None
            if query is None:
                self.cache.save()
                continue
            if self.cache.get(query.key) is None:
                result = self.lookup(query)
                if result is not None:
                    self.cache.put(query.key, *result)
                    pending = pending or bool(result[0])
            if pending and (not self._queue or self.clock() - told >= 3):
                pending, told = False, self.clock()
                self.main_call(self._notify)

    def _notify(self):
        for fn in list(self.listeners):
            try:
                fn()
            except Exception:           # a broken view must not stop the others
                pass
        return False

    def _usable(self, name):
        if name in self._bad or not self.client(name):
            return False
        return self.clock() >= self._off.get(name, 0)

    def _call(self, name, fn, *args):
        """Run one request of source *name*, at its pace; FAILED when it
        could not be asked (key refused, limit, network)."""
        if name == "omdb":
            if not self.cache.omdb_allowed():
                if not getattr(self, "_omdb_full_logged", False):
                    self._omdb_full_logged = True
                    debuglog.write("Ratings", f"OMDb: {OMDB_DAILY} requests today, "
                                   "no more until tomorrow")
                return FAILED
            self._omdb_full_logged = False
            self.cache.omdb_used()
        wait = self._next.get(name, 0) - self.clock()
        if wait > 0:
            self.sleep(wait)
        label = LABELS[name]
        try:
            return fn(*args)
        except RateLimited as e:
            self._off[name] = self.clock() + e.wait
            debuglog.write("Ratings", f"{label}: request limit reached, pausing {e.wait} s")
        except BadKey as e:
            self._bad.add(name)
            debuglog.write("Ratings", f"{label}: the API key was refused ({e}); "
                           "not asked again until the key changes")
        except Unavailable as e:
            self._off[name] = self.clock() + FAILED_WAIT
            debuglog.write("Ratings", f"{label}: not reachable ({e}), "
                           f"pausing {FAILED_WAIT // 60} min")
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            # an answer of an unexpected shape
            debuglog.write("Ratings", f"{label}: unexpected answer ({type(e).__name__}: {e})")
        finally:
            self._next[name] = self.clock() + INTERVAL[name]
        return FAILED

    def lookup(self, query):
        """(rating, source) of *query*: ("", "") when every source said it
        does not know it, None when one could not be asked (try later)."""
        rating, name, _details, unsure = self._ask(query, lambda r, _d: bool(r))
        if rating:
            return rating, name
        return None if unsure else ("", "")

    def details(self, query):
        """What the sources tell about the programme besides the rating:
        {"overview", "overview_lang", "poster", "backdrop", "episode_title",
        "episode_overview", "still", "tmdb", "imdb", "tvdb"} as far as known.

        Prepared for later (overviews in the guide's language, posters):
        nothing calls it yet and nothing of it is cached. It makes its
        requests at once, at each source's pace: call it on a background
        thread."""
        if not self.enabled or not norm(query.title):
            return {}
        return self._ask(query, lambda _r, d: bool(d.get("overview") and d.get("poster")))[2]

    def _ask(self, query, enough):
        """Ask the sources in order until *enough(rating, details)*:
        (rating, source, details, unsure); unsure when a source could not
        be asked."""
        details, unsure = {}, False
        for name in SOURCES:
            if not self.keys.get(name) or name in self._bad:
                continue
            if not self._usable(name):
                unsure = True
                continue
            c = self.client(name)
            if name == "tvdb":
                found = self._call(name, c.find, query)
                if found and found is not FAILED:
                    _merge(details, found)
                    r = self._by_ids(query, found.get("tmdb", ""), found.get("imdb", ""))
                else:
                    r = FAILED if found is FAILED else ("", {})
            else:
                r = self._call(name, c.rating, query)
            if r is FAILED:
                unsure = unsure or name not in self._bad
                continue
            debuglog.write("Ratings", f"{LABELS[name]} {query.describe()}: "
                           f"{r[0] or 'no rating found'}")
            rating, more = r
            _merge(details, more)
            if enough(rating, details):
                return rating, name, details, False
        return "", "", details, unsure

    def _by_ids(self, query, tmdb_id, imdb_id):
        """TheTVDB's ids to (rating, details): TMDB by id, else OMDb by IMDb
        id; FAILED when neither could be asked."""
        failed = False
        details = {}
        if self.keys.get("tmdb") and (tmdb_id or imdb_id):
            if self._usable("tmdb"):
                r = self._call("tmdb", self.client("tmdb").by_ids, query, tmdb_id, imdb_id)
                if r is not FAILED:
                    if r[0]:
                        return r
                    _merge(details, r[1])
                failed = r is FAILED and "tmdb" not in self._bad
            else:
                failed = "tmdb" not in self._bad
        if imdb_id and self.keys.get("omdb"):
            if self._usable("omdb"):
                r = self._call("omdb", self.client("omdb").by_imdb, query, imdb_id)
                if r is not FAILED:
                    if r[0]:
                        return r[0], _merge(details, r[1])
                    _merge(details, r[1])
                failed = failed or (r is FAILED and "omdb" not in self._bad)
            else:
                failed = failed or "omdb" not in self._bad
        return FAILED if failed and not details else ("", details)


def tmdb_language(code):
    """'de-DE' style language for TMDB from the guide's language (ISO 639-2)
    or, when that is automatic, the user interface's."""
    from .epgsources import _LANG_2TO3, norm_lang
    if not code:
        import locale
        loc = locale.getlocale(locale.LC_MESSAGES)[0] if hasattr(locale, "LC_MESSAGES") else ""
        code = (loc or "").split(".")[0]
        if "_" in code:
            two, region = code.split("_", 1)
            return f"{two.lower()}-{region[:2].upper()}" if len(two) == 2 else ""
    want = norm_lang(code)
    for two, three in _LANG_2TO3.items():
        if three == want and len(two) == 2:
            return two
    return ""
