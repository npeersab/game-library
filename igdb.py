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
IMAGE_URL = "https://images.igdb.com/igdb/image/upload/t_cover_big/{image_id}.jpg"

_TIMEOUT = 15
_token: dict = {"access_token": None, "expires_at": 0.0}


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


def _post_games(body: str) -> list:
    """POST an Apicalypse query to /v4/games, retrying once after re-auth on 401."""
    for attempt in (1, 2):
        resp = httpx.post(
            GAMES_URL,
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


def search_games(query: str, limit: int = 8) -> list[dict]:
    """Search IGDB for games matching `query` (Apicalypse `search` endpoint)."""
    safe_query = query.replace('"', "").replace("\\", "")
    body = (
        f'search "{safe_query}"; '
        # cover.image_id: the games endpoint returns a bare cover id unless
        # expanded — only the image_id hash works in image URLs.
        "fields name,cover.image_id,first_release_date,genres.name,platforms.name,summary; "
        f"limit {int(limit)};"
    )
    results = []
    for game in _post_games(body):
        cover = game.get("cover")
        cover_image_id = cover.get("image_id") if isinstance(cover, dict) else None
        results.append({
            "igdb_id": game.get("id"),
            "title": game.get("name"),
            "year": _year(game.get("first_release_date")),
            "genre": _names(game.get("genres")),
            "platform": _names(game.get("platforms")),
            "summary": game.get("summary"),
            "cover_image_id": cover_image_id,
        })
    return results


def cover_url(image_id: str) -> str:
    return IMAGE_URL.format(image_id=image_id)