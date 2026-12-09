"""Thin OpenAI-compatible LLM client with a small agentic loop for game suggestions.

Works against any OpenAI-compatible server — by default the local "strata"
server on port 8182. Config via .env (read at import time, like igdb.py):

  LLM_BASE_URL   (default http://localhost:8182/v1)
  LLM_MODEL      (default qwen4-35b-a3b-ud-q4_k_xl)
  LLM_API_KEY    (optional; sent as Bearer when set)

The agent loop gives the model an `igdb_search` tool and lets it explore the
real IGDB catalog before committing to suggestions, so every pick is a real
game. Verified quirks of the local model (a reasoning model behind an
OpenAI-compatible API):
  - small max_tokens get fully consumed by reasoning tokens → empty content,
    so per-call budgets are generous (_MAX_TOKENS)
  - tool_calls and multi-round conversations work; the final answer is plain
    content expected to be strict JSON
"""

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
                "Search the IGDB game database for real games. Returns up to 8 "
                "matches with title, year, genres, platforms, and a summary "
                "snippet. Use varied queries and refine them based on what the "
                "results actually contain."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Search query, e.g. 'challenging metroidvania like "
                            "Hollow Knight'"
                        ),
                    },
                },
                "required": ["query"],
            },
        },
    }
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


def _chat(messages: list, with_tools: bool = False) -> dict:
    """One chat-completions call; returns the assistant message dict."""
    payload = {"model": MODEL, "messages": messages, "max_tokens": _MAX_TOKENS}
    if with_tools:
        payload["tools"] = TOOLS
    try:
        resp = httpx.post(
            f"{BASE_URL}/chat/completions",
            headers=_headers(),
            json=payload,
            timeout=_TIMEOUT,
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


def _run_igdb_search(query: str, candidates: dict) -> str:
    """Execute one igdb_search tool call. Records full candidates (incl.
    igdb_id) for later enrichment; returns a compact JSON result for the model."""
    safe = query.replace('"', "").replace("\\", "").strip()[:200]
    if not safe:
        return json.dumps({"error": "empty query"})
    try:
        games = igdb.search_games(safe, limit=8)
    except (igdb.IgdbError, igdb.NotConfigured) as exc:
        return json.dumps({"error": str(exc)})
    compact = []
    for g in games:
        candidates.setdefault(norm_title(g["title"] or ""), g)
        compact.append({
            "title": g["title"],
            "year": g["year"],
            "genres": g["genre"],
            "platforms": (g["platform"] or "")[:120],
            "summary": (g["summary"] or "")[:280],
        })
    return json.dumps(compact)


_SYSTEM_TEMPLATE = (
    "You are a personal game recommendation assistant.\n"
    "The user's current library (title | status | rating/10 | genres | "
    "platforms | year):\n"
    "{library}\n\n"
    "Task: suggest {count} games the user has NOT played that fit their "
    "tastes.\n"
    "Use the igdb_search tool to explore the real catalog — try several "
    "angles (games similar to their favorites, a twist on genres they liked, "
    "acclaimed games from eras or platforms they enjoy, something new but "
    "related). Refine your queries based on what results actually contain. "
    "Never suggest a game already in the library, and only suggest real games "
    "you found via igdb_search.\n"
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


def _parse_or_repair(messages: list, msg: dict) -> list[dict]:
    """Parse the model's latest message as suggestions; on failure, append it
    plus one repair ask and retry (no tools). Raises LlmError if still bad."""
    suggestions = _parse_suggestions(msg.get("content"))
    if suggestions is not None:
        return suggestions
    messages.append({"role": "assistant", "content": msg.get("content") or ""})
    messages.append({"role": "user", "content": _REPAIR_ASK})
    retry = _chat(messages)
    suggestions = _parse_suggestions(retry.get("content"))
    if suggestions is None:
        raise LlmError("the LLM did not return valid suggestions")
    return suggestions


def _final_exchange(messages: list, ask: str) -> list[dict]:
    """Push a user turn asking for the final answer, then parse/repair it."""
    messages.append({"role": "user", "content": ask})
    return _parse_or_repair(messages, _chat(messages))


def suggest_games(library_text: str, count: int = 6) -> tuple[list[dict], int]:
    """Run the agent loop. Returns (enriched suggestions, tool rounds used).

    Each suggestion: {"title", "reason", and IGDB metadata when matched}.
    Raises LlmError when the server is unreachable or never returns usable JSON.
    """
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

    while rounds < _MAX_ROUNDS and time.time() < deadline:
        msg = _chat(messages, with_tools=True)
        tool_calls = msg.get("tool_calls")

        if not tool_calls:
            # Final answer (no tool calls) — expect strict JSON.
            return _enrich(_parse_or_repair(messages, msg)[:count], candidates), rounds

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
            return _enrich(_final_exchange(messages, _NO_ID_ASK)[:count], candidates), rounds

        rounds += 1
        # Echo the assistant turn (tool_calls only — never reasoning_content).
        messages.append({
            "role": "assistant",
            "content": msg.get("content") or None,
            "tool_calls": calls,
        })
        for tc in calls:
            fn = tc.get("function") or {}
            if fn.get("name") != "igdb_search":
                result = json.dumps({"error": "unknown tool"})
            else:
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                if not isinstance(args, dict):
                    args = {}  # valid JSON but not an object (e.g. "null", "[]")
                result = _run_igdb_search(str(args.get("query", "")), candidates)
                time.sleep(0.3)  # IGDB rate-limit courtesy (4 req/s)
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": result,
            })

    # Round cap or time budget hit — force a final answer without tools.
    return _enrich(_final_exchange(messages, _BUDGET_ASK)[:count], candidates), rounds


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


def _enrich(suggestions: list[dict], candidates: dict) -> list[dict]:
    """Attach IGDB metadata (cover, year, genre, ids) to each suggestion —
    first from what the agent searched, else a best-effort direct lookup."""
    for s in suggestions:
        meta = candidates.get(norm_title(s["title"]))
        if meta is None and igdb.is_configured():
            time.sleep(0.3)  # IGDB rate-limit courtesy, same as the agent loop
            try:
                found = igdb.search_games(s["title"], limit=1)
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