"""Thin IGDB (api.igdb.com) client — no SDK needed.

Authentication uses a Twitch app's client credentials (free):
  1. Register an app at https://dev.twitch.tv/console/apps
  2. Put the Client ID / Secret in .env as IGDB_CLIENT_ID / IGDB_CLIENT_SECRET
"""

import os
import time
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

load_dotenv()

CLIENT_ID = os.getenv("IGDB_CLIENT_ID", "").strip()
CLIENT_SECRET = os.getenv("IGDB_CLIENT_SECRET", "").strip()

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
GAMES_URL = "https://api.igdb.com/v4/games"
GENRES_URL = "https://api.igdb.com/v4/genres"
IMAGE_URL = "https://images.igdb.com/igdb/image/upload/t_cover_big/{image_id}.jpg"

_TIMEOUT = 15
_token: dict = {"access_token": None, "expires_at": 0.0}
_genres_cache: dict = {"names": None, "map": None}

# Browse results with fewer ratings than this are noise (one enthusiastic
# vote = rating 100.0), so browse_games filters them out.
_MIN_RATING_COUNT = 10


class NotConfigured(Exception):
    """IGDB credentials are missing from the environment."""


class IgdbError(Exception):
    """An IGDB request failed."""


def is_configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET)


def _access_token() -> str:
    if not is_configured():
        raise NotConfigured("IGDB_CLIENT_ID / IGDB_CLIENT_SECRET are not set")
    now = time.time()
    if _token["access_token"] and now < _token["expires_at"] - 60:
        return _token["access_token"]
    resp = httpx.post(
        TOKEN_URL,
        params={
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "client_credentials",
        },
        timeout=_TIMEOUT,
    )
    if resp.status_code != 200:
        raise IgdbError(f"IGDB authentication failed (HTTP {resp.status_code})")
    try:
        data = resp.json()
    except ValueError:
        raise IgdbError("invalid response from IGDB authentication")
    _token["access_token"] = data["access_token"]
    _token["expires_at"] = now + int(data.get("expires_in", 3600))
    return _token["access_token"]


def _year(unix_ts) -> int | None:
    if not unix_ts:
        return None
    return datetime.fromtimestamp(int(unix_ts), tz=timezone.utc).year


def _names(items, key: str = "name") -> str | None:
    if not isinstance(items, list):
        return None
    joined = ", ".join(i[key] for i in items if isinstance(i, dict) and i.get(key))
    return joined or None


def _post_games(body: str, url: str = GAMES_URL) -> list:
    """POST an Apicalypse query, retrying once after re-auth on 401."""
    for attempt in (1, 2):
        resp = httpx.post(
            url,
            headers={
                "Client-ID": CLIENT_ID,
                "Authorization": f"Bearer {_access_token()}",
                "Accept": "application/json",
            },
            content=body.encode("utf-8"),
            timeout=_TIMEOUT,
        )
        if resp.status_code == 401:
            if attempt == 1:
                _token["access_token"] = None  # force re-auth, then retry once
                continue
            raise IgdbError("IGDB rejected the access token — check your credentials")
        if resp.status_code != 200:
            raise IgdbError(f"IGDB search failed (HTTP {resp.status_code})")
        try:
            return resp.json()
        except ValueError:
            raise IgdbError("invalid response from IGDB")
    raise IgdbError("IGDB search failed")  # unreachable


def _to_result(game: dict) -> dict:
    """Normalize one raw game object into the shape the app uses everywhere."""
    cover = game.get("cover")
    cover_image_id = cover.get("image_id") if isinstance(cover, dict) else None
    return {
        "igdb_id": game.get("id"),
        "title": game.get("name"),
        "year": _year(game.get("first_release_date")),
        "genre": _names(game.get("genres")),
        "platform": _names(game.get("platforms")),
        "summary": game.get("summary"),
        "rating": game.get("rating"),
        "rating_count": game.get("rating_count"),
        "cover_image_id": cover_image_id,
    }


def _genre_cache() -> tuple[list[str], dict]:
    """(genre names, lowercase-name -> id map), fetched once and cached.
    Raises IgdbError/NotConfigured like other requests."""
    if _genres_cache["map"] is None:
        rows = _post_games("fields name; limit 500;", url=GENRES_URL)
        names = [g["name"] for g in rows if isinstance(g, dict) and g.get("name")]
        _genres_cache["names"] = names
        _genres_cache["map"] = {
            g["name"].lower(): g["id"] for g in rows
            if isinstance(g, dict) and g.get("name") and g.get("id")
        }
    return _genres_cache["names"], _genres_cache["map"]


def _genre_id(name: str) -> int:
    """Resolve a genre name to its IGDB id. Exact (case-insensitive) match
    first, then a unique substring match; anything else raises ValueError
    listing what's available so callers can show the model valid options."""
    names, mapping = _genre_cache()
    key = name.strip().lower()
    if key in mapping:
        return mapping[key]
    matches = [n for n in names if key and key in n.lower()]
    if len(matches) == 1:
        return mapping[matches[0].lower()]
    if matches:
        raise ValueError(
            f"genre {name!r} is ambiguous; did you mean: {', '.join(sorted(matches))}?"
        )
    raise ValueError(
        f"unknown genre {name!r}; available genres: {', '.join(sorted(names))}"
    )


def _year_ts(year: int, month: int = 1, day: int = 1) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())


def browse_games(
    genre: str | None = None,
    min_rating: float | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    sort: str = "rating",
    limit: int = 10,
) -> list[dict]:
    """Browse games with `where` filters (genre / rating / release year)
    instead of a title search. IGDB's `search` operator only matches game
    NAMES, so descriptive queries need filters like these. Results with
    fewer than _MIN_RATING_COUNT ratings are excluded (vote-bomb noise).
    Raises ValueError for an unknown/ambiguous genre, IgdbError/
    NotConfigured otherwise."""
    clauses = [f"rating_count >= {_MIN_RATING_COUNT}"]
    if genre:
        clauses.append(f"genres = ({_genre_id(genre)})")
    if min_rating is not None:
        clauses.append(f"rating >= {float(min_rating):g}")
    if year_from:
        clauses.append(f"first_release_date >= {_year_ts(int(year_from))}")
    if year_to:
        clauses.append(f"first_release_date <= {_year_ts(int(year_to), 12, 31)}")
    sort_field = "first_release_date" if sort == "release_date" else "rating"
    body = (
        # cover.image_id: only the image_id hash works in image URLs.
        "fields name,cover.image_id,first_release_date,genres.name,"
        "platforms.name,summary,rating,rating_count; "
    )
    if clauses:
        body += "where " + " & ".join(clauses) + "; "
    body += f"sort {sort_field} desc; limit {int(limit)};"
    return [_to_result(game) for game in _post_games(body)]


def search_games(query: str, limit: int = 8) -> list[dict]:
    """Search IGDB for games matching `query` (Apicalypse `search` endpoint).
    NOTE: `search` matches game NAMES only — descriptions/summaries are not
    searched. For genre/era exploration use browse_games() instead."""
    safe_query = query.replace('"', "").replace("\\", "")
    body = (
        f'search "{safe_query}"; '
        # cover.image_id: the games endpoint returns a bare cover id unless
        # expanded — only the image_id hash works in image URLs.
        "fields name,cover.image_id,first_release_date,genres.name,platforms.name,summary,rating; "
        f"limit {int(limit)};"
    )
    return [_to_result(game) for game in _post_games(body)]


def cover_url(image_id: str) -> str:
    return IMAGE_URL.format(image_id=image_id)