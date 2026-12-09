# 🎮 Game Library

A self-hosted web app for tracking your game library — rate what you've played,
keep track of what you loved, and auto-fill details and cover art from IGDB.
Runs entirely on your machine: FastAPI + SQLite backend, vanilla-JS frontend
with no build step. No accounts, no cloud, no telemetry — even the AI
suggestions run against a local LLM by default.

![Python](https://img.shields.io/badge/Python-3.14-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-local%20file-003B57?logo=sqlite&logoColor=white)
![Build](https://img.shields.io/badge/build-none-success)

## Screenshots

![Card grid with cover art, star ratings, and filter tabs](screenshots/grid.png)

<p align="center">
  <img src="screenshots/igdb-autofill.png" alt="IGDB auto-fill in the add-game dialog" width="440">
</p>

![AI suggestions panel with covers and personalized reasons](screenshots/suggestions.png)

## Features

- 🎴 **Card grid with cover art** — fetched from IGDB, proxied through the
  backend and cached on disk; unlinked games get a styled initials placeholder
- ❤️ **Liked / Disliked / Unrated** status plus a **1–10 star rating**
- 📝 **Per-game details**: genre, platform, release year, date played, free-form notes
- 🔍 **Search & filter** — search title/genre/platform, filter tabs with live
  counts, six sort orders (recently added, title, rating, year — each both ways)
- 🤖 **IGDB auto-fill** — search any game, pick a match, and title, year, genre,
  platform, and cover are filled in for you
- ✨ **AI suggestions** — a local LLM agent explores IGDB against your library
  and picks games to play next, each with real cover art, a personalized
  reason, and one-click add
- ✏️ **Partial edits** (send only the fields you changed; `null` clears a value)
  and delete-with-confirmation
- 🌙 Dark theme, responsive layout, keyboard- and screen-reader-friendly
- 🔌 Works **without** an IGDB key — just add games manually

## Quick start

```bash
git clone https://github.com/npeersab/game-library.git
cd game-library
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn main:app --port 8000
```

Then open **http://localhost:8000** — interactive API docs live at
[/docs](http://localhost:8000/docs).

## Access from other devices (Tailscale)

The quick start above listens on `localhost` only. To reach the app from your
other devices over a [Tailscale](https://tailscale.com) network, bind the
Tailscale interface instead of loopback:

```bash
.venv/bin/uvicorn main:app --port 8000 --host "$(tailscale ip -4)"
```

Then from any device on the tailnet: `http://<your-tailscale-ip>:8000`, or the
machine's MagicDNS name (`http://<hostname>.<your-tailnet>.ts.net:8000`).
The tailnet hop is encrypted by WireGuard, but the app itself has **no
authentication** — anyone on your tailnet gets full access. Don't expose
port 8000 beyond the tailnet (avoid `--host 0.0.0.0`); if you need public
access, put an auth proxy in front and reconsider what belongs in the
library first.

## Optional: IGDB auto-fill & covers

The app is fully usable without IGDB. To enable auto-fill and cover art:

1. **Twitch account with 2FA enabled** (required to register an app):
   <https://www.twitch.tv/settings/security>
2. **Register a free app**: <https://dev.twitch.tv/console/apps/create>
   - OAuth Redirect URLs: `http://localhost`
   - Client Type: **Confidential** ← this one matters
3. **Generate a secret**: [Manage Apps](https://dev.twitch.tv/console/apps) →
   your app → **New Secret** (shown only once — copy it immediately)
4. **Configure**:
   ```bash
   cp .env.example .env
   # fill in IGDB_CLIENT_ID and IGDB_CLIENT_SECRET
   ```
5. **Restart** the app.

Cover images are proxied through the backend (`/api/cover/...`) and cached in
`covers/`, so the app keeps working even if the image CDN changes.

## Optional: AI game suggestions

The **✨ Suggest** button runs a small **agentic loop**: an LLM explores the
real IGDB catalog with a search tool — refining its queries based on what it
finds — then picks games you *haven't* played that fit your library. Every
suggestion is a real game with real cover art and a reason tied to what you
own. It's slow by design (typically 1–3 minutes: several search-and-reason
rounds), so the panel streams **live progress** as it works — each IGDB query
the agent invents, how many matches came back, and what phase it's in — with
a **Stop** button that cancels the run for real (closing the panel does too).

It works out of the box against a local OpenAI-compatible server (default
`http://localhost:8182/v1`, model `qwen4-35b-a3b-ud-q4_k_xl`). To point it at
a different one, set these in `.env` and restart:

```bash
# LLM_BASE_URL=http://localhost:8182/v1
# LLM_MODEL=qwen4-35b-a3b-ud-q4_k_xl
# LLM_API_KEY=
```

Any OpenAI-compatible endpoint works (OpenAI, Gemini, OpenRouter, vLLM, …).

**Requirements & privacy:**

- Needs IGDB credentials configured — suggestions search the IGDB catalog.
- A digest of your library (titles, status, ratings, genres, platforms, years)
  is sent to the LLM; **your notes are never sent**. With the default local
  config nothing leaves your machine — but if you set `LLM_BASE_URL` to a
  cloud provider, that digest does leave. Your call.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/games?status=&q=&sort=` | List games (filter + search + sort, with counts) |
| POST | `/api/games` | Add a game |
| GET | `/api/games/{id}` | Get one game |
| PUT | `/api/games/{id}` | Partial update (send only changed fields; `null` clears) |
| DELETE | `/api/games/{id}` | Delete a game |
| GET | `/api/search?q=` | IGDB search (`configured: false` without a key) |
| GET | `/api/cover/{image_id}` | Cached cover-image proxy |
| POST | `/api/suggestions?count=` | Agentic LLM suggestions, streamed as Server-Sent Events (slow by design; `unconfigured` event without IGDB) |

## Project structure

```
game-library/
├── main.py          # FastAPI app: CRUD, filters, cover proxy, suggestions
├── db.py            # SQLite schema + queries
├── igdb.py          # IGDB client (Twitch OAuth, Apicalypse search)
├── llm.py           # OpenAI-compatible LLM client + suggestion agent loop
├── static/          # Frontend: index.html, app.js, styles.css
├── screenshots/     # README images
├── .env.example     # IGDB + LLM config template
├── games.db         # Your data (created on first run, gitignored)
└── covers/          # Cached cover images (gitignored)
```

## Data & backup

| Path | What it is |
|---|---|
| `games.db` | **Your data.** Back this single file up. |
| `covers/` | Cached cover images (regenerable — safe to delete) |
| `.env` | IGDB credentials + LLM config (optional, never committed) |