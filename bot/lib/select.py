"""Daily selection, diversity caps and the idempotent post claim."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .util import iso_utc, parse_iso

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

SAO_PAULO = "America/Sao_Paulo"
POST_HOUR = 18
# The daily digest looks back this far instead of a fixed [18:00, 18:00)
# window, so items published between 16:00 and 18:00 and fetched later are
# still eligible on the next run.
DAILY_RECENCY_HOURS = 48


def local_tz(name: str = SAO_PAULO):
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:  # missing tzdata
            pass
    return timezone(timedelta(hours=-3))


def daily_window(
    now: datetime | None = None,
    tz_name: str = SAO_PAULO,
) -> tuple[str, str, str]:
    """Return ``(start_iso, end_iso, period)`` for the daily post.

    Window is ``[yesterday 18:00, today 18:00]`` in ``tz_name``.  ``period`` is
    the local date used as the ``posts.period`` idempotency key.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(local_tz(tz_name))
    end_local = local.replace(hour=POST_HOUR, minute=0, second=0, microsecond=0)
    start_local = end_local - timedelta(days=1)
    return iso_utc(start_local), iso_utc(end_local), local.date().isoformat()


def weekly_window(
    now: datetime | None = None,
    tz_name: str = SAO_PAULO,
) -> tuple[str, str, str]:
    """Return ``(start_iso, end_iso, period)`` for the weekly recap.

    The window is the last seven days (the Friday 18:00 cron run anchors it to
    that instant), and ``period`` is the ISO week of the closing day, e.g.
    ``2026-W49``.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(local_tz(tz_name)).replace(microsecond=0)
    start_local = local - timedelta(days=7)
    year, week, _weekday = local.date().isocalendar()
    return iso_utc(start_local), iso_utc(local), f"{year}-W{week:02d}"


def _best_themes(conn: sqlite3.Connection, article_ids: list[int]) -> dict[int, dict]:
    if not article_ids:
        return {}
    placeholders = ",".join("?" for _ in article_ids)
    rows = conn.execute(
        f"""
        SELECT at.article_id, at.match, t.id AS theme_id, t.name AS theme_name,
               t.weight AS theme_weight
        FROM article_themes at
        JOIN themes t ON t.id = at.theme_id
        WHERE at.article_id IN ({placeholders})
        """,
        article_ids,
    ).fetchall()
    best: dict[int, dict] = {}
    for row in rows:
        current = best.get(row["article_id"])
        key = (row["match"] or 0.0, row["theme_weight"] or 0.0)
        if current is None or key > (
            current["match"] or 0.0,
            current["theme_weight"] or 0.0,
        ):
            best[row["article_id"]] = dict(row)
    return best


def select_articles(
    conn: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    *,
    stages: tuple[str, ...] = ("shortlisted",),
    limit: int = 5,
    max_per_source: int = 2,
    max_per_theme: int = 3,
) -> list[dict[str, Any]]:
    """Pick up to ``limit`` articles in ``stages`` inside the window.

    Diversity caps are applied greedily in score order: at most
    ``max_per_source`` per source and ``max_per_theme`` per theme.
    """
    placeholders = ",".join("?" for _ in stages)
    rows = conn.execute(
        f"""
        SELECT a.*, s.name AS source_name, s.rank AS source_rank
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.stage IN ({placeholders})
          AND a.score IS NOT NULL
          AND COALESCE(NULLIF(a.published_at, ''), a.first_seen_at) >= ?
          AND COALESCE(NULLIF(a.published_at, ''), a.first_seen_at) < ?
        ORDER BY a.score DESC, a.id ASC
        """,
        (*stages, start_iso, end_iso),
    ).fetchall()

    return _apply_caps(
        conn,
        rows,
        limit=limit,
        max_per_source=max_per_source,
        max_per_theme=max_per_theme,
    )


def _apply_caps(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    *,
    limit: int,
    max_per_source: int,
    max_per_theme: int,
) -> list[dict[str, Any]]:
    """Greedy diversity caps over already-sorted article rows."""
    themes = _best_themes(conn, [row["id"] for row in rows])
    source_counts: dict[int, int] = {}
    theme_counts: dict[int, int] = {}
    picked: list[dict[str, Any]] = []

    for row in rows:
        if len(picked) >= limit:
            break
        source_id = row["source_id"]
        if source_counts.get(source_id, 0) >= max_per_source:
            continue
        theme = themes.get(row["id"])
        theme_id = theme["theme_id"] if theme else None
        if theme_id is not None and theme_counts.get(theme_id, 0) >= max_per_theme:
            continue

        item = dict(row)
        item["theme_id"] = theme_id
        item["theme_name"] = theme["theme_name"] if theme else None
        item["theme_match"] = theme["match"] if theme else None
        picked.append(item)
        source_counts[source_id] = source_counts.get(source_id, 0) + 1
        if theme_id is not None:
            theme_counts[theme_id] = theme_counts.get(theme_id, 0) + 1

    return picked


def select_daily(
    conn: sqlite3.Connection,
    start_iso: str | None = None,
    end_iso: str | None = None,
    *,
    limit: int = 5,
    max_per_source: int = 2,
    max_per_theme: int = 3,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Pick the daily digest from discussable articles, newest first.

    Selection is by recency (``now - 48h`` on the published/first-seen
    timestamp), not a fixed 18:00-18:00 window, and includes both
    ``shortlisted`` and ``processed`` articles so the accessibility cron's
    stage change cannot hide an item from the post.  Items already posted
    (``posted_at`` set) are never picked again.

    ``start_iso``/``end_iso`` are accepted for backwards compatibility and
    ignored: the original window skipped items published shortly before 18:00
    but fetched afterwards.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = iso_utc(now - timedelta(hours=DAILY_RECENCY_HOURS))

    rows = conn.execute(
        """
        SELECT a.*, s.name AS source_name, s.rank AS source_rank
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.stage IN ('shortlisted', 'processed')
          AND a.score IS NOT NULL
          AND a.posted_at IS NULL
          AND COALESCE(NULLIF(a.published_at, ''), a.first_seen_at) >= ?
        ORDER BY a.score DESC, a.id ASC
        """,
        (cutoff,),
    ).fetchall()

    return _apply_caps(
        conn,
        rows,
        limit=limit,
        max_per_source=max_per_source,
        max_per_theme=max_per_theme,
    )


def select_weekly(
    conn: sqlite3.Connection,
    start_iso: str,
    end_iso: str,
    *,
    limit: int = 10,
    max_per_source: int = 3,
    max_per_theme: int = 4,
) -> list[dict[str, Any]]:
    """Pick the weekly recap from processed articles."""
    return select_articles(
        conn,
        start_iso,
        end_iso,
        stages=("processed",),
        limit=limit,
        max_per_source=max_per_source,
        max_per_theme=max_per_theme,
    )


def claim_post(conn: sqlite3.Connection, kind: str, period: str, chat_id: str) -> int | None:
    """Insert a ``sending`` row before any message is sent.

    Returns the new post id, or ``None`` when this period was already claimed
    (UNIQUE(kind, period) conflict).
    """
    try:
        cursor = conn.execute(
            """
            INSERT INTO posts (kind, period, chat_id, status)
            VALUES (?, ?, ?, 'sending')
            """,
            (kind, period, chat_id),
        )
        conn.commit()
        return int(cursor.lastrowid)
    except sqlite3.IntegrityError:
        conn.rollback()
        # A previous run failed mid-digest: reuse that row so the remaining
        # items can be sent.  ``sent`` rows and other conflicts stay no-ops.
        cursor = conn.execute(
            """
            UPDATE posts SET status = 'sending'
            WHERE kind = ? AND period = ? AND status = 'failed'
            """,
            (kind, period),
        )
        if cursor.rowcount == 1:
            row = conn.execute(
                "SELECT id FROM posts WHERE kind = ? AND period = ?",
                (kind, period),
            ).fetchone()
            conn.commit()
            return int(row["id"])
        existing = conn.execute(
            "SELECT status FROM posts WHERE kind = ? AND period = ?",
            (kind, period),
        ).fetchone()
        conn.rollback()
        if existing is not None:
            return None  # already sent / in flight: silent no-op as before
        raise


def finish_post(
    conn: sqlite3.Connection,
    post_id: int,
    status: str,
    message_id: str | None = None,
    *,
    sent_at: str | None = None,
) -> None:
    if status == "sent" and sent_at is None:
        sent_at = iso_utc()
    conn.execute(
        "UPDATE posts SET status = ?, message_id = ?, sent_at = ? WHERE id = ?",
        (status, message_id, sent_at, post_id),
    )
    conn.commit()


def window_contains(value: str | None, start_iso: str, end_iso: str) -> bool:
    """Small helper for tests/debugging: is a timestamp inside the window?"""
    dt = parse_iso(value)
    if dt is None:
        return False
    start, end = parse_iso(start_iso), parse_iso(end_iso)
    return bool(start and end and start <= dt < end)
