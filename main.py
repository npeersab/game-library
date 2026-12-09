"""Game Library — FastAPI backend.

Run with:  uvicorn main:app --reload
Then open: http://localhost:8000
"""

import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db
import igdb
import llm

BASE_DIR = Path(__file__).resolve().parent
COVER_DIR = BASE_DIR / "covers"
COVER_CACHE_SECONDS = 7 * 24 * 3600  # covers rarely change
SAFE_IMAGE_ID = re.compile(r"^[A-Za-z0-9]{1,64}$")

Status = Literal["liked", "disliked", "unrated"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="Game Library", lifespan=lifespan)


class GameIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    status: Status = "unrated"
    rating: Optional[int] = Field(None, ge=1, le=10)
    genre: Optional[str] = Field(None, max_length=200)
    platform: Optional[str] = Field(None, max_length=200)
    year: Optional[int] = Field(None, ge=1950, le=2100)
    notes: Optional[str] = Field(None, max_length=5000)
    date_played: Optional[str] = Field(None, max_length=10)
    igdb_id: Optional[int] = None
    cover_image_id: Optional[str] = Field(None, max_length=64)


class GameUpdate(BaseModel):
    """All fields optional; explicitly-sent nulls clear the value."""

    title: Optional[str] = Field(None, min_length=1, max_length=300)
    status: Optional[Status] = None
    rating: Optional[int] = Field(None, ge=1, le=10)
    genre: Optional[str] = Field(None, max_length=200)
    platform: Optional[str] = Field(None, max_length=200)
    year: Optional[int] = Field(None, ge=1950, le=2100)
    notes: Optional[str] = Field(None, max_length=5000)
    date_played: Optional[str] = Field(None, max_length=10)
    igdb_id: Optional[int] = None
    cover_image_id: Optional[str] = Field(None, max_length=64)


# ---------------------------------------------------------------- games API

@app.get("/api/games")
def api_list_games(
    status: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=200),
    sort: str = Query("newest"),
):
    if status not in ("liked", "disliked", "unrated", "all", None):
        status = None
    if sort not in db.SORTS:
        sort = "newest"
    return {
        "games": db.list_games(status=status, q=q, sort=sort),
        "counts": db.status_counts(),
    }


@app.post("/api/games", status_code=201)
def api_create_game(game: GameIn):
    data = game.model_dump()
    data["title"] = data["title"].strip()
    if not data["title"]:
        raise HTTPException(422, "title must not be empty")
    try:
        return db.create_game(data)
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.get("/api/games/{game_id}")
def api_get_game(game_id: int):
    game = db.get_game(game_id)
    if game is None:
        raise HTTPException(404, "game not found")
    return game


@app.put("/api/games/{game_id}")
def api_update_game(game_id: int, game: GameUpdate):
    if db.get_game(game_id) is None:
        raise HTTPException(404, "game not found")
    return db.update_game(game_id, game.model_dump(exclude_unset=True))


@app.delete("/api/games/{game_id}")
def api_delete_game(game_id: int):
    if not db.delete_game(game_id):
        raise HTTPException(404, "game not found")
    return {"deleted": game_id}


# ---------------------------------------------------------------- IGDB API

@app.get("/api/search")
def api_search(q: str = Query(min_length=1, max_length=200)):
    """Search IGDB for auto-fill. Degrades gracefully without an API key."""
    if not igdb.is_configured():
        return {"configured": False, "results": []}
    try:
        results = igdb.search_games(q)
    except igdb.IgdbError as exc:
        raise HTTPException(502, str(exc))
    return {"configured": True, "results": results}


@app.get("/api/cover/{image_id}")
def api_cover(image_id: str):
    """Proxy + disk-cache IGDB cover images (cache is best-effort)."""
    if not SAFE_IMAGE_ID.match(image_id):
        raise HTTPException(400, "invalid image id")
    path = COVER_DIR / f"{image_id}.jpg"
    content = None
    if path.exists():
        try:
            content = path.read_bytes()
        except OSError:
            content = None
    if content is None:
        try:
            resp = httpx.get(igdb.cover_url(image_id), timeout=20, follow_redirects=True)
        except httpx.HTTPError:
            raise HTTPException(502, "could not reach the image CDN")
        if resp.status_code != 200 or not resp.content:
            raise HTTPException(404, "cover not found")
        content = resp.content
        try:
            COVER_DIR.mkdir(exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(content)
            tmp.replace(path)  # atomic publish — never leave a truncated cache file
        except OSError:
            pass  # caching is best-effort; serve the bytes anyway
    media_type = "image/png" if content[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": f"public, max-age={COVER_CACHE_SECONDS}",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------- AI suggestions

def _library_digest(games: list[dict]) -> str:
    """Compact per-game summary for the LLM prompt. Notes are deliberately
    excluded — they're the most personal field and shouldn't leave the process."""
    if not games:
        return "(the library is empty — suggest broadly appealing, highly-rated games)"
    lines = []
    for g in games:
        parts = [g["title"], g["status"]]
        if g.get("rating") is not None:
            parts.append(f"{g['rating']}/10")
        for key, cap in (("genre", 100), ("platform", 80)):
            if g.get(key):
                parts.append(str(g[key])[:cap])
        if g.get("year"):
            parts.append(str(g["year"]))
        lines.append(" | ".join(p for p in parts if p))
    return "\n".join(lines)


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",  # don't let a reverse proxy batch the events
    "Connection": "keep-alive",
}


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


@app.post("/api/suggestions")
async def api_suggestions(count: int = Query(6, ge=1, le=12)):
    """Agentic LLM suggestions, streamed as Server-Sent Events so the
    frontend can show live progress (see AGENTS.md for the event contract).

    Slow by design (minutes). The agent loop is cancelled for real when the
    client disconnects — closing the Suggest modal or pressing Stop kills the
    run. Errors surface as an `error` event (only LlmError; cancellation
    propagates untouched)."""
    if not igdb.is_configured():
        async def unconfigured():
            yield _sse({
                "event": "unconfigured",
                "reason": "IGDB credentials are not set up — suggestions search "
                          "the IGDB catalog (see README).",
            })
        return StreamingResponse(unconfigured(), media_type="text/event-stream",
                                 headers=_SSE_HEADERS)

    games = db.list_games()
    owned = {llm.norm_title(g["title"]) for g in games}

    async def stream():
        try:
            async for event in llm.stream_suggestions(_library_digest(games), count=count):
                if event["event"] == "done":
                    # Backstop: the prompt says not to, but never return a
                    # game they own.
                    event["suggestions"] = [
                        s for s in event["suggestions"]
                        if llm.norm_title(s["title"]) not in owned
                    ]
                yield _sse(event)
        except llm.LlmError as exc:
            yield _sse({"event": "error", "message": str(exc)})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers=_SSE_HEADERS)


# ---------------------------------------------------------------- frontend

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")