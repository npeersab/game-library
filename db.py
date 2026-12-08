"""SQLite storage for the game library."""

import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "games.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'unrated'
                    CHECK (status IN ('liked', 'disliked', 'unrated')),
    rating          INTEGER CHECK (rating IS NULL OR rating BETWEEN 1 AND 10),
    genre           TEXT,
    platform        TEXT,
    year            INTEGER,
    notes           TEXT,
    date_played     TEXT,
    igdb_id         INTEGER,
    cover_image_id  TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_games_status ON games (status);
CREATE INDEX IF NOT EXISTS idx_games_title  ON games (title);
"""

# Columns the client may set (everything except id / timestamps).
EDITABLE = (
    "title", "status", "rating", "genre", "platform",
    "year", "notes", "date_played", "igdb_id", "cover_image_id",
)

SORTS = {
    "newest":      "created_at DESC, id DESC",
    "title_asc":   "title COLLATE NOCASE ASC",
    "title_desc":  "title COLLATE NOCASE DESC",
    "rating_desc": "rating IS NULL, rating DESC, title COLLATE NOCASE ASC",
    "year_desc":   "year IS NULL, year DESC, title COLLATE NOCASE ASC",
    "year_asc":    "year IS NULL, year ASC, title COLLATE NOCASE ASC",
}


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def list_games(status: str | None = None, q: str | None = None,
               sort: str = "newest") -> list[dict]:
    sql = "SELECT * FROM games"
    where: list[str] = []
    params: list = []
    if status and status != "all":
        where.append("status = ?")
        params.append(status)
    if q:
        # Escape LIKE wildcards so % and _ in the query match literally.
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append(
            r"(title LIKE ? ESCAPE '\' OR genre LIKE ? ESCAPE '\'"
            r" OR platform LIKE ? ESCAPE '\')"
        )
        params.extend([f"%{esc}%"] * 3)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY " + SORTS.get(sort, SORTS["newest"])
    with connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_game(game_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM games WHERE id = ?", (game_id,)
        ).fetchone()
    return dict(row) if row else None


def create_game(data: dict) -> dict:
    cols = [k for k in EDITABLE if data.get(k) is not None]
    if "title" not in cols or not str(data["title"]).strip():
        raise ValueError("title is required")
    sql = "INSERT INTO games ({}) VALUES ({})".format(
        ", ".join(cols), ", ".join("?" for _ in cols)
    )
    with connect() as conn:
        cur = conn.execute(sql, [data[k] for k in cols])
        # Read back on the SAME connection — the insert isn't committed yet.
        row = conn.execute(
            "SELECT * FROM games WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    return dict(row)


def update_game(game_id: int, data: dict) -> dict | None:
    """Partial update. Keys present in `data` are applied, including None
    (which clears the column) — except title, which must stay non-empty."""
    fields = {k: v for k, v in data.items() if k in EDITABLE}
    if "title" in fields:
        stripped = (fields["title"] or "").strip()
        if not stripped:
            fields.pop("title")
        else:
            fields["title"] = stripped
    if not fields:
        return get_game(game_id)
    assignments = ", ".join(f"{k} = ?" for k in fields)
    sql = (
        f"UPDATE games SET {assignments}, "
        f"updated_at = datetime('now') WHERE id = ?"
    )
    with connect() as conn:
        cur = conn.execute(sql, [*fields.values(), game_id])
        if cur.rowcount == 0:
            return None
    return get_game(game_id)


def delete_game(game_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM games WHERE id = ?", (game_id,))
        return cur.rowcount > 0


def status_counts() -> dict:
    with connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM games GROUP BY status"
        ).fetchall()
    counts = {"all": 0, "liked": 0, "disliked": 0, "unrated": 0}
    for row in rows:
        counts[row["status"]] = row["n"]
        counts["all"] += row["n"]
    return counts