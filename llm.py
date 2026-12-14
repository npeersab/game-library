"""Thin OpenAI-compatible LLM client with a small agentic loop for game suggestions.

Works against any OpenAI-compatible server — by default the local "strata"
server on port 8182. Config via .env (read at import time, like igdb.py):

  LLM_BASE_URL   (default http://localhost:8182/v1)
  LLM_MODEL      (default qwen4-35b-a3b-ud-q4_k_xl)
  LLM_API_KEY    (optional; sent as Bearer when set)

The agent loop gives the model two IGDB tools — `igdb_search` (matches game
titles only) and `igdb_browse` (filters by genre / rating / release year) —
and lets it explore the real IGDB catalog before committing to suggestions,
so every pick is a real game. Verified quirks of the local model (a reasoning
model behind an OpenAI-compatible API):
  - small max_tokens get fully consumed by reasoning tokens → empty content,
    so per-call budgets are generous (_MAX_TOKENS)
  - tool_calls and multi-round conversations work; the final answer is plain
    content expected to be strict JSON

`stream_suggestions` is an async generator: it yields progress-event dicts
(start / phase / search / search_result / done) as the agent works, so the
API can stream them to the browser (SSE). Client disconnect cancels the
generator mid-await, which truly stops the run — never catch
asyncio.CancelledError around it (it's a BaseException on purpose).
"""

import asyncio
import json
import os
import re
import sys
import time

import httpx
from dotenv import load_dotenv

import igdb

load_dotenv()

BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:8182/v1").strip().rstrip("/")
MODEL = os.getenv("LLM_MODEL", "qwen4-35b-a3b-ud-q4_k_xl").strip()
API_KEY = os.getenv("LLM_API_KEY", "").strip()

_TIMEOUT = 120        # seconds per LLM call (reasoning models are slow)
_TOTAL_BUDGET = 300   # soft deadline: checked between rounds only, so a round
                      # that already started still runs to completion
_MAX_ROUNDS = 8       # tool-call rounds before a forced final answer
_MAX_TOKENS = 4000    # do NOT lower: reasoning tokens eat small budgets whole
_MAX_TOOL_CALLS_PER_ROUND = 4

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "igdb_search",
            "description": (
                "Search the IGDB game database BY TITLE. IMPORTANT: the query "
                "matches game names only — it does NOT search descriptions or "
                "summaries, so a descriptive sentence like 'challenging "
                "metroidvania like Hollow Knight' always returns zero "
                "matches. Use short title-like keywords instead (a game or "
                "franchise name, or 1-2 words that appear in game titles). "
                "To explore by genre, era, or quality, use igdb_browse "
                "instead. Returns up to 8 matches with title, year, genres, "
                "platforms, rating, and a summary snippet."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Title keywords only, e.g. 'Hollow Knight' or "
                            "'metal gear' — never a descriptive sentence"
                        ),
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "igdb_browse",
            "description": (
                "Browse the IGDB catalog with filters instead of a title "
                "search — the right tool for finding games by genre, era, or "
                "quality. Filter by genre name, minimum rating (0-100), and "
                "release-year range; results are sorted by rating or release "
                "date and always have at least 10 ratings. If the genre name "
                "is wrong or ambiguous, the error lists the valid genre "
                "names — retry with one of those."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "genre": {
                        "type": "string",
                        "description": (
                            "Genre name, e.g. 'Adventure', 'Role-playing "
                            "(RPG)', 'Strategy', 'Puzzle', 'Simulator', "
                            "'Platform', 'Shooter', 'Racing', 'Sport', "
                            "'Fighting', 'Indie', 'Visual Novel'"
                        ),
                    },
                    "min_rating": {
                        "type": "number",
                        "description": "Minimum rating 0-100 (e.g. 80 = highly rated)",
                    },
                    "year_from": {
                        "type": "integer",
                        "description": "Earliest release year, inclusive",
                    },
                    "year_to": {
                        "type": "integer",
                        "description": "Latest release year, inclusive",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["rating", "release_date"],
                        "description": "Sort order; defaults to 'rating'",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max results, 1-20 (default 10)",
                    },
                },
            },
        },
    },
]


class LlmError(Exception):
    """The LLM server was unreachable or returned something unusable."""


def norm_title(title: str) -> str:
    """Normalize a title for matching: "Marvel's Spider-Man 2" -> "marvelsspiderman2"."""
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _headers() -> dict:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    return headers


async def _achat(messages: list, with_tools: bool = False) -> dict:
    """One chat-completions call; returns the assistant message dict."""
    payload = {"model": MODEL, "messages": messages, "max_tokens": _MAX_TOKENS}
    if with_tools:
        payload["tools"] = TOOLS
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(
                f"{BASE_URL}/chat/completions",
                headers=_headers(),
                json=payload,
            )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        # Keep the configured URL out of the client-facing error (it could
        # embed credentials); the server console still records it.
        print(
            f"[llm] request to {BASE_URL} failed: {exc.__class__.__name__}",
            file=sys.stderr,
        )
        raise LlmError(
            "could not reach the LLM server — check LLM_BASE_URL in .env "
            "and that the server is running"
        ) from exc
    if resp.status_code != 200:
        raise LlmError(f"LLM request failed (HTTP {resp.status_code})")
    try:
        data = resp.json()
        return data["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LlmError("invalid response from the LLM server") from None


def _extract_json(text):
    """Pull the first JSON object out of model output — tolerates fences and prose."""
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    # Scan each top-level brace group (respecting strings/escapes) until one
    # parses — tolerates stray braces like {x} before the real object.
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        end = -1
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end == -1:
            return None  # unbalanced braces — nothing more to try
        try:
            return json.loads(text[start : end + 1])
        except ValueError:
            start = text.find("{", end + 1)
    return None


def _igdb_search_sync(query: str, candidates: dict) -> tuple[str, list[dict], str | None]:
    """Execute one igdb_search tool call (runs in a worker thread). Records
    full candidates (incl. igdb_id) for later enrichment; returns
    (compact JSON result for the model, compact games for the event feed,
    error message or None)."""
    safe = query.replace('"', "").replace("\\", "").strip()[:200]
    if not safe:
        return json.dumps({"error": "empty query"}), [], "empty query"
    try:
        games = igdb.search_games(safe, limit=8)
    except (igdb.IgdbError, igdb.NotConfigured) as exc:
        return json.dumps({"error": str(exc)}), [], str(exc)
    compact = []
    for g in games:
        candidates.setdefault(norm_title(g["title"] or ""), g)
        compact.append({
            "title": g["title"],
            "year": g["year"],
            "genres": g["genre"],
            "platforms": (g["platform"] or "")[:120],
            "rating": g.get("rating"),
            "summary": (g["summary"] or "")[:280],
        })
    return json.dumps(compact), compact, None


def _browse_label(args: dict) -> str:
    """Human-readable label for a browse call, used in progress events (the
    frontend keys feed lines on round+query, so both the search and
    search_result events for one call must use the same label)."""
    parts = []
    genre = str(args.get("genre") or "").strip()[:60]
    if genre:
        parts.append(f"genre={genre}")
    if args.get("min_rating") is not None:
        parts.append(f"rating>={args['min_rating']}")
    year_from, year_to = args.get("year_from"), args.get("year_to")
    if year_from is not None or year_to is not None:
        parts.append(f"years {year_from or '?'}-{year_to or '?'}")
    parts.append(f"sort={args.get('sort') or 'rating'}")
    return "browse: " + ", ".join(parts)


def _igdb_browse_sync(args: dict, candidates: dict) -> tuple[str, list[dict], str | None]:
    """Execute one igdb_browse tool call (runs in a worker thread). Clamps
    params to sane ranges, records candidates for enrichment; same return
    shape as _igdb_search_sync. A bad genre name comes back as an error
    string listing valid genres so the model can retry."""
    genre = str(args.get("genre") or "").strip()[:60] or None

    def _number(key, lo, hi):
        try:
            val = float(args.get(key))
        except (TypeError, ValueError):
            return None
        return max(lo, min(hi, val))

    def _year(key):
        try:
            year = int(args.get(key))
        except (TypeError, ValueError):
            return None
        return max(1950, min(2100, year))

    min_rating = _number("min_rating", 0, 100)
    year_from = _year("year_from")
    year_to = _year("year_to")
    sort = str(args.get("sort") or "rating").strip()
    if sort not in ("rating", "release_date"):
        sort = "rating"
    limit = int(_number("limit", 1, 20) or 10)

    try:
        games = igdb.browse_games(
            genre=genre,
            min_rating=min_rating,
            year_from=year_from,
            year_to=year_to,
            sort=sort,
            limit=limit,
        )
    except (ValueError, igdb.IgdbError, igdb.NotConfigured) as exc:
        return json.dumps({"error": str(exc)}), [], str(exc)
    compact = []
    for g in games:
        candidates.setdefault(norm_title(g["title"] or ""), g)
        compact.append({
            "title": g["title"],
            "year": g["year"],
            "genres": g["genre"],
            "platforms": (g["platform"] or "")[:120],
            "rating": g.get("rating"),
            "summary": (g["summary"] or "")[:280],
        })
    return json.dumps(compact), compact, None


_SYSTEM_TEMPLATE = (
    "You are a personal game recommendation assistant.\n"
    "The user's current library (title | status | rating/10 | genres | "
    "platforms | year):\n"
    "{library}\n\n"
    "Task: suggest {count} games the user has NOT played that fit their "
    "tastes.\n"
    "Explore the real catalog with the tools: igdb_search matches game "
    "TITLES only (short title keywords, never descriptive sentences); "
    "igdb_browse filters by genre, rating, and release year — use it to "
    "explore genres and eras from the user's library. Try several angles "
    "(games similar to their favorites, a twist on genres they liked, "
    "acclaimed games from eras or platforms they enjoy, something new but "
    "related). Refine your queries based on what results actually contain. "
    "Never suggest a game already in the library, and only suggest real "
    "games you found via the tools.\n"
    "When you have your picks, STOP searching and reply with ONLY this JSON:\n"
    '{{"suggestions": [{{"title": "<exact title from the search results>", '
    '"reason": "<1-2 sentences tying the pick to their library>"}}]}}'
)


_REPAIR_ASK = (
    "Your reply was not valid JSON. Reply with ONLY the JSON object: "
    '{"suggestions": [{"title": "...", "reason": "..."}]}'
)

_BUDGET_ASK = (
    "You've used your search budget. Based on the search results so far, "
    'reply with ONLY the JSON object: {"suggestions": [{"title": "...", '
    '"reason": "..."}]}'
)

_NO_ID_ASK = (
    "Those tool calls were missing ids and could not be run. Stop searching "
    'and reply with ONLY the JSON object: {"suggestions": [{"title": "...", '
    '"reason": "..."}]}'
)


async def _parse_or_repair(messages: list, msg: dict) -> tuple[list[dict], list[dict]]:
    """Parse the model's latest message as suggestions; on failure, append it
    plus one repair ask and retry (no tools). Raises LlmError if still bad.
    Returns (suggestions, progress events to emit before the retry)."""
    suggestions = _parse_suggestions(msg.get("content"))
    if suggestions is not None:
        return suggestions, []
    events = [{"event": "phase", "phase": "repairing"}]
    messages.append({"role": "assistant", "content": msg.get("content") or ""})
    messages.append({"role": "user", "content": _REPAIR_ASK})
    retry = await _achat(messages)
    suggestions = _parse_suggestions(retry.get("content"))
    if suggestions is None:
        raise LlmError("the LLM did not return valid suggestions")
    return suggestions, events


async def _final_exchange(messages: list, ask: str) -> tuple[list[dict], list[dict]]:
    """Push a user turn asking for the final answer, then parse/repair it.
    Returns (suggestions, progress events to emit)."""
    messages.append({"role": "user", "content": ask})
    return await _parse_or_repair(messages, await _achat(messages))


def _done_event(suggestions: list[dict], rounds: int) -> dict:
    return {"event": "done", "suggestions": suggestions, "rounds": rounds, "model": MODEL}


async def stream_suggestions(library_text: str, count: int = 6):
    """Run the agent loop, yielding progress-event dicts as it goes.

    Events: start, phase, search, search_result, done (exactly one `done`,
    then the generator returns). Raises LlmError when the server is
    unreachable or never returns usable JSON; propagates
    asyncio.CancelledError when the consumer goes away (client disconnect) —
    that is the intended cancellation path, don't swallow it.

    Each suggestion: {"title", "reason", and IGDB metadata when matched}.
    """
    yield {"event": "start", "model": MODEL, "count": count, "max_rounds": _MAX_ROUNDS}
    messages = [
        {
            "role": "system",
            "content": _SYSTEM_TEMPLATE.format(library=library_text, count=count),
        },
        {"role": "user", "content": "What should I play next?"},
    ]
    candidates: dict[str, dict] = {}
    deadline = time.time() + _TOTAL_BUDGET
    rounds = 0
    yield {"event": "phase", "phase": "exploring"}

    while rounds < _MAX_ROUNDS and time.time() < deadline:
        msg = await _achat(messages, with_tools=True)
        tool_calls = msg.get("tool_calls")

        if not tool_calls:
            # Final answer (no tool calls) — expect strict JSON.
            yield {"event": "phase", "phase": "picking", "round": rounds}
            suggestions, events = await _parse_or_repair(messages, msg)
            for e in events:
                yield e
            yield {"event": "phase", "phase": "enriching", "round": rounds}
            suggestions = await _enrich(suggestions[:count], candidates)
            yield _done_event(suggestions, rounds)
            return

        # Only answer calls we can actually respond to: echoing more tool_calls
        # than we answer would orphan tool_call_ids, which strict
        # OpenAI-compatible servers reject (HTTP 400) on the next round.
        # Calls without an id can't be answered at all, so drop those too.
        calls = [tc for tc in tool_calls if (tc.get("id") or "").strip()][
            :_MAX_TOOL_CALLS_PER_ROUND
        ]
        if not calls:
            # Model wants tools but none are answerable — steer straight to
            # the final answer instead of looping on the same misbehavior.
            suggestions, events = await _final_exchange(messages, _NO_ID_ASK)
            for e in events:
                yield e
            yield {"event": "phase", "phase": "enriching", "round": rounds}
            suggestions = await _enrich(suggestions[:count], candidates)
            yield _done_event(suggestions, rounds)
            return

        rounds += 1
        # Echo the assistant turn (tool_calls only — never reasoning_content).
        messages.append({
            "role": "assistant",
            "content": msg.get("content") or None,
            "tool_calls": calls,
        })
        for tc in calls:
            fn = tc.get("function") or {}
            fname = fn.get("name")
            if fname not in ("igdb_search", "igdb_browse"):
                result = json.dumps({"error": "unknown tool"})
            else:
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}  # valid JSON but not an object (e.g. "null", "[]")
                if fname == "igdb_search":
                    query = str(args.get("query", ""))
                else:
                    query = _browse_label(args)
                yield {"event": "search", "round": rounds, "query": query}
                if fname == "igdb_search":
                    result, compact, err = await asyncio.to_thread(
                        _igdb_search_sync, query, candidates
                    )
                else:
                    result, compact, err = await asyncio.to_thread(
                        _igdb_browse_sync, args, candidates
                    )
                yield {
                    "event": "search_result",
                    "round": rounds,
                    "query": query,
                    "count": len(compact),
                    "top": [g["title"] for g in compact[:3]],
                    **({"error": err} if err else {}),
                }
                await asyncio.sleep(0.3)  # IGDB rate-limit courtesy (4 req/s)
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })

    # Round cap or time budget hit — force a final answer without tools.
    yield {"event": "phase", "phase": "budget", "round": rounds}
    suggestions, events = await _final_exchange(messages, _BUDGET_ASK)
    for e in events:
        yield e
    yield {"event": "phase", "phase": "enriching", "round": rounds}
    suggestions = await _enrich(suggestions[:count], candidates)
    yield _done_event(suggestions, rounds)


def _parse_suggestions(content):
    """Validate + normalize the model's final JSON. Returns a list or None."""
    parsed = _extract_json(content)
    if not isinstance(parsed, dict):
        return None
    raw = parsed.get("suggestions")
    if not isinstance(raw, list):
        return None
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()[:300]
        if not title or norm_title(title) in seen:
            continue
        seen.add(norm_title(title))
        out.append({
            "title": title,
            "reason": str(item.get("reason", "")).strip()[:600],
        })
    return out or None


async def _enrich(suggestions: list[dict], candidates: dict) -> list[dict]:
    """Attach IGDB metadata (cover, year, genre, ids) to each suggestion —
    first from what the agent searched, else a best-effort direct lookup."""
    for s in suggestions:
        meta = candidates.get(norm_title(s["title"]))
        if meta is None and igdb.is_configured():
            await asyncio.sleep(0.3)  # IGDB rate-limit courtesy, same as the agent loop
            try:
                found = await asyncio.to_thread(igdb.search_games, s["title"], 1)
                meta = found[0] if found else None
            except (igdb.IgdbError, igdb.NotConfigured):
                meta = None
        if meta:
            s["igdb_id"] = meta.get("igdb_id")
            s["cover_image_id"] = meta.get("cover_image_id")
            s["year"] = meta.get("year")
            s["genre"] = meta.get("genre")
            s["platform"] = meta.get("platform")
    return suggestions