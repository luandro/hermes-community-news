"""Reaction-driven feedback weights for sources and themes.

``mult = clamp(0.7, 1.3, 1 + 0.1 * ln(1 + attribution))`` where attribution is
the sum of the latest reaction snapshots on ``CN_CHANNEL_ID`` article messages
captured in the last 30 days (``reactions`` holds one row per key).
"""

from __future__ import annotations

import math
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from .util import iso_utc

WINDOW_DAYS = 30
MIN_MULT = 0.7
MAX_MULT = 1.3


def clamp(value: float, low: float = MIN_MULT, high: float = MAX_MULT) -> float:
    """Clamp ``value`` into the feedback multiplier range."""
    return max(low, min(high, float(value)))


def multiplier(total: float) -> float:
    """Map an attribution total to a clamped feedback multiplier."""
    total = max(0.0, float(total or 0.0))
    return clamp(1.0 + 0.1 * math.log(1.0 + total))


def _window_start(now: datetime | None) -> str:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return iso_utc(now - timedelta(days=WINDOW_DAYS))


def _source_totals(
    conn: sqlite3.Connection, cutoff: str, chat_id: str
) -> dict[int, float]:
    rows = conn.execute(
        """
        SELECT a.source_id AS id, SUM(r.count) AS total
        FROM reactions r
        JOIN articles a ON a.message_id = r.message_id
        WHERE r.captured_at >= ? AND r.chat_id = ?
          AND a.source_id IS NOT NULL
        GROUP BY a.source_id
        """,
        (cutoff, chat_id),
    ).fetchall()
    return {int(row["id"]): float(row["total"] or 0.0) for row in rows}


def _theme_totals(
    conn: sqlite3.Connection, cutoff: str, chat_id: str
) -> dict[int, float]:
    rows = conn.execute(
        """
        SELECT at.theme_id AS id, SUM(r.count) AS total
        FROM reactions r
        JOIN articles a ON a.message_id = r.message_id
        JOIN article_themes at ON at.article_id = a.id
        WHERE r.captured_at >= ? AND r.chat_id = ?
        GROUP BY at.theme_id
        """,
        (cutoff, chat_id),
    ).fetchall()
    return {int(row["id"]): float(row["total"] or 0.0) for row in rows}


def recompute(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, int]:
    """Store a multiplier for every source and theme; returns row counts."""
    cutoff = _window_start(now)
    computed_at = iso_utc(now)
    chat_id = os.environ.get("CN_CHANNEL_ID", "")
    source_totals = _source_totals(conn, cutoff, chat_id)
    theme_totals = _theme_totals(conn, cutoff, chat_id)

    sources = conn.execute("SELECT id FROM sources").fetchall()
    for row in sources:
        conn.execute(
            "INSERT OR REPLACE INTO feedback_weights (kind, id, mult, computed_at) "
            "VALUES ('source', ?, ?, ?)",
            (row["id"], multiplier(source_totals.get(row["id"], 0.0)), computed_at),
        )

    themes = conn.execute("SELECT id FROM themes").fetchall()
    for row in themes:
        conn.execute(
            "INSERT OR REPLACE INTO feedback_weights (kind, id, mult, computed_at) "
            "VALUES ('theme', ?, ?, ?)",
            (row["id"], multiplier(theme_totals.get(row["id"], 0.0)), computed_at),
        )

    conn.commit()
    return {"sources": len(sources), "themes": len(themes)}


def load_mults(conn: sqlite3.Connection, kind: str) -> dict[int, float]:
    """Read stored multipliers for one kind (empty when the table is absent)."""
    try:
        rows = conn.execute(
            "SELECT id, mult FROM feedback_weights WHERE kind = ?", (kind,)
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        int(row["id"]): float(row["mult"])
        for row in rows
        if row["mult"] is not None
    }
