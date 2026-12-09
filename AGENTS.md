# AGENTS.md

Game-library app: FastAPI + SQLite backend, vanilla-JS SPA in `static/` (no build
step), optional IGDB auto-fill, optional LLM-powered suggestions (`llm.py`).
All commands run from the repo root.

## Running & restarting

- Server: `.venv/bin/uvicorn main:app --port 8000` — always use `.venv` (Python
  3.14; system python has none of the deps).
- An instance is usually already running in the background. Check first
  (`curl -s localhost:8000/api/games` or `pgrep -af uvicorn`); never start a
  second one on port 8000.
- Backend changes need a restart — no auto-reload unless you pass `--reload`:
  `kill $(lsof -ti:8000)` then relaunch in the background.
- `.env` is read **at import time** (module-level constants in `igdb.py` and
  `llm.py`), so credential/config changes also require a restart.
- `static/` changes need no build or restart — just refresh the browser.

## Data & secrets

- `games.db` is the user's **real, live library** — never delete rows or the
  file without explicit instruction. For testing: create → verify → delete only
  your own test rows.
- `.env` holds real IGDB credentials (gitignored) — never read, print, or
  commit it. `.env.example` is safe.
- The repo is **public** (github.com/npeersab/game-library, SSH remote, branch
  `main`): assume everything committed is visible to the world.

## API contract quirks

- `PUT /api/games/{id}` is a partial update (`exclude_unset=True`): omitted
  fields stay unchanged, explicitly-sent `null` clears the value.
- `/api/search` returning `{"configured": false, "results": []}` without IGDB
  keys is intended graceful degradation — not a bug.
- Adding a game field means touching **3+ places**: `GameIn` + `GameUpdate`
  (`main.py`), `db.EDITABLE` (`db.py`), and the form/payload/prefill
  (`static/index.html`, `static/app.js`).
- Backend validation limits (title ≤300, genre/platform ≤200, year 1950–2100,
  rating 1–10) are mirrored by clamping in `applyIgdb` (`static/app.js`) — keep
  the two in sync.
- `POST /api/suggestions` is **slow by design** (LLM agent loop, typically
  1–3 min) — curl/Playwright timeouts must be generous. Returns
  `configured: false` without IGDB keys; 502 when the LLM is unreachable or
  its output is unusable. Library **notes are never included** in the LLM
  prompt — keep it that way.

## IGDB quirks

- Covers require the `cover.image_id` expansion in the Apicalypse query
  (`igdb.py`): the bare numeric cover id 404s on the image CDN. Don't "simplify"
  the `fields` clause — this was a real bug once.
- `401` from IGDB triggers one retry after re-auth; the token cache is
  in-memory, so restarts simply re-authenticate.

## LLM quirks (`llm.py`)

- The default model is a **reasoning model**: small `max_tokens` get fully
  consumed by reasoning tokens and `content` comes back empty (`finish_reason:
  "length"`). Keep `_MAX_TOKENS` generous (4000) — don't lower it.
- Tool calling and multi-round conversations are verified working against the
  local strata server; the final answer must be strict JSON
  (`{"suggestions": [...]}`), extracted tolerantly (fences/prose stripped).
- When echoing assistant turns back into the conversation, include
  `tool_calls` but **never** `reasoning_content`.
- Echo back **exactly** the `tool_calls` you answered (id-filtered, capped at
  `_MAX_TOOL_CALLS_PER_ROUND`) — echoing more orphans `tool_call_id`s and
  strict servers reject the next round with a 400.
- The agent loop is capped (`_MAX_ROUNDS`, `_TOTAL_BUDGET`, per-round tool-call
  limit) — don't remove the caps; an unbounded loop means an unbounded request.

## Verification — there is no test suite

- No pytest/CI/lint config exists. Verify manually:
  - API via `curl` (interactive docs: http://localhost:8000/docs)
  - UI via the Playwright browser tools against http://localhost:8000
- Before restarting after Python edits:
  `.venv/bin/python -m py_compile db.py igdb.py llm.py main.py`