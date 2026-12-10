#!/usr/bin/env python3
"""Process fetched articles: prefilter -> dedup -> score -> expire -> shortlist.

Run ``python bin/process.py`` after ``bin/fetch.py``.
"""

from __future__ import annotations

import json
import logging
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db  # noqa: E402
from lib import embed as embeddings  # noqa: E402
from lib import llm  # noqa: E402
from lib import weights  # noqa: E402
from lib.scoring import compute_score  # noqa: E402
from lib.textutil import normalize_title, similarity, theme_match  # noqa: E402
from lib.util import hours_since, iso_utc, parse_iso  # noqa: E402

log = logging.getLogger("process")

DEDUP_WINDOW_HOURS = 72
SIMILARITY_THRESHOLD = 0.9
EMBED_DUPLICATE_THRESHOLD = 0.88
EMBED_REVIEW_THRESHOLD = 0.75
EMBED_JUDGE_FALLBACK = 0.82
SHORTLIST_SIZE = 15
SHORTLISTED_MAX_AGE_HOURS = 48
DEDUPED_MAX_AGE_DAYS = 7

JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["same_story"],
    "properties": {"same_story": {"type": "boolean"}},
    "additionalProperties": False,
}


def load_themes(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, name, weight, feedback_mult, keywords FROM themes ORDER BY id"
    ).fetchall()
    learned = weights.load_mults(conn, "theme")
    themes = []
    for row in rows:
        try:
            keywords = json.loads(row["keywords"] or "[]")
        except (TypeError, ValueError):
            keywords = []
        themes.append(
            {
                "id": row["id"],
                "name": row["name"],
                "weight": float(row["weight"] if row["weight"] is not None else 1.0),
                "feedback_mult": float(
                    learned.get(
                        row["id"],
                        row["feedback_mult"]
                        if row["feedback_mult"] is not None
                        else 1.0,
                    )
                ),
                "keywords": [str(keyword) for keyword in keywords],
            }
        )
    return themes


def _matches_for(text: str, themes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches = []
    for theme in themes:
        score = theme_match(text, theme["keywords"])
        if score > 0:
            matches.append({**theme, "match": score})
    return matches


def _embedding_input(article: dict[str, Any]) -> str:
    """Normalized title plus the body (or summary) prefix used for embeddings."""
    return embeddings.build_input(
        article.get("title"), article.get("body") or article.get("summary")
    )


def _embed_missing(
    conn, keepers: list[dict[str, Any]], candidates: list[dict[str, Any]]
) -> bool:
    """Embed and store articles that have no cached vector yet.

    Returns ``False`` when embeddings are unavailable (missing key or the
    endpoint failed twice); callers then fall back to title similarity.
    """
    pending = [keeper for keeper in keepers if keeper["vec"] is None]
    pending.extend(article for article in candidates if article["vec"] is None)
    if not pending:
        return True

    # Never hold the SQLite write transaction across the embedding request:
    # the fetch cron needs to INSERT while Ollama/Z.AI is thinking.
    conn.commit()
    texts = [_embedding_input(article) for article in pending]
    try:
        vectors = embeddings.embed(texts)
    except embeddings.EmbedError as exc:
        log.info(
            "embeddings unavailable; using title similarity for this run: %s", exc
        )
        return False

    if len(vectors) != len(pending):
        log.info(
            "embeddings returned %d vectors for %d inputs; using title similarity",
            len(vectors),
            len(pending),
        )
        return False

    for article, vector in zip(pending, vectors):
        article["vec"] = vector
        conn.execute(
            "UPDATE articles SET embedding = ? WHERE id = ?",
            (embeddings.to_blob(vector), article["id"]),
        )
    # Release the write lock before the CPU-bound dedup comparisons below;
    # an open transaction would make fetch.py fail with "database is locked".
    conn.commit()
    log.info("embedded %d article(s)", len(pending))
    return True


def _excerpt(article: dict[str, Any], limit: int = 400) -> str:
    text = article.get("body") or article.get("summary") or ""
    return str(text)[:limit]


def _judge_same_story(
    candidate: dict[str, Any], keeper: dict[str, Any]
) -> bool | None:
    """Ask the flash model whether two items are the same story.

    Returns ``None`` on any LLM failure so the caller can use the embedding
    similarity fallback.
    """
    messages = [
        {
            "role": "system",
            "content": (
                "You compare Brazilian news items. Decide whether they report "
                "the same underlying story or event, not merely the same topic. "
                'Respond with JSON {"same_story": true} or {"same_story": false}.'
            ),
        },
        {
            "role": "user",
            "content": (
                f"Article A:\nTitle: {keeper.get('title') or ''}\n"
                f"Text: {_excerpt(keeper)}\n\n"
                f"Article B:\nTitle: {candidate.get('title') or ''}\n"
                f"Text: {_excerpt(candidate)}\n\n"
                "Are these the same story?"
            ),
        },
    ]
    try:
        reply = llm.chat(messages, JUDGE_SCHEMA)
    except Exception as exc:
        log.warning("dedup judge failed; using similarity fallback: %s", exc)
        return None
    return bool(reply.get("same_story"))


def _dedup(conn, candidates: list[dict[str, Any]], now: datetime) -> tuple[int, int]:
    """Mark duplicates filtered; keep the highest-rank article per cluster.

    Each candidate is compared with articles from the last 72 hours (any
    source).  When both sides have an embedding, cosine similarity decides:
    ``>= 0.88`` duplicate, ``0.75..0.88`` flash-model judge, below that the
    normalized-title path.  Missing embeddings use the title path too.

    Returns ``(kept, duplicated)``.
    """
    cutoff = iso_utc(now - timedelta(hours=DEDUP_WINDOW_HOURS))
    existing = conn.execute(
        """
        SELECT a.id, a.title, a.summary, a.body, a.embedding, a.cluster_id
        FROM articles a
        WHERE a.stage IN (
            'deduped', 'shortlisted', 'processed', 'failed', 'access_failed'
        )
          AND a.first_seen_at >= ?
        """,
        (cutoff,),
    ).fetchall()

    keepers: list[dict[str, Any]] = [
        {
            "id": row["id"],
            "title": row["title"],
            "summary": row["summary"],
            "body": row["body"],
            "norm": normalize_title(row["title"]),
            "vec": embeddings.from_blob(row["embedding"]),
            "cluster_id": row["cluster_id"],
        }
        for row in existing
    ]

    for article in candidates:
        article["vec"] = embeddings.from_blob(article.get("embedding"))

    _embed_missing(conn, keepers, candidates)

    kept = 0
    duplicated = 0
    for article in candidates:
        norm = normalize_title(article["title"])
        vector = article["vec"]
        matched = None
        embedding_decided = False

        if vector is not None:
            best_cosine = -2.0
            best_keeper = None
            for keeper in keepers:
                if keeper["vec"] is None:
                    continue
                score = embeddings.cosine(vector, keeper["vec"])
                if score > best_cosine:
                    best_cosine, best_keeper = score, keeper

            if best_keeper is not None:
                if best_cosine >= EMBED_DUPLICATE_THRESHOLD:
                    matched = best_keeper
                    embedding_decided = True
                elif best_cosine >= EMBED_REVIEW_THRESHOLD:
                    # Flush pending dedup writes before the LLM network call.
                    conn.commit()
                    same_story = _judge_same_story(article, best_keeper)
                    if same_story is None:
                        same_story = best_cosine >= EMBED_JUDGE_FALLBACK
                    if same_story:
                        matched = best_keeper
                    embedding_decided = True

        if not embedding_decided:
            best_similarity = 0.0
            best_keeper = None
            for keeper in keepers:
                score = similarity(norm, keeper["norm"])
                if score > best_similarity:
                    best_similarity, best_keeper = score, keeper

            if best_keeper is not None and best_similarity >= SIMILARITY_THRESHOLD:
                matched = best_keeper

        if matched is not None:
            cluster_id = matched["cluster_id"] or matched["id"]
            conn.execute(
                "UPDATE articles SET stage = 'filtered', cluster_id = ? WHERE id = ?",
                (cluster_id, article["id"]),
            )
            conn.execute(
                "UPDATE articles SET cluster_id = COALESCE(cluster_id, id) WHERE id = ?",
                (matched["id"],),
            )
            duplicated += 1
        else:
            conn.execute(
                "UPDATE articles SET stage = 'deduped', cluster_id = id WHERE id = ?",
                (article["id"],),
            )
            keepers.append(
                {
                    "id": article["id"],
                    "title": article["title"],
                    "summary": article.get("summary"),
                    "body": article.get("body"),
                    "norm": norm,
                    "vec": vector,
                    "cluster_id": article["id"],
                }
            )
            kept += 1

        # Release the write lock before the next candidate's comparisons so
        # fetch.py can INSERT between iterations.
        conn.commit()
    return kept, duplicated


def _age_hours(row, now: datetime) -> float:
    """Recency age: prefer the feed's ``published_at`` when it is usable.

    Archive items are re-fetched with old publication dates but a fresh
    ``first_seen_at``; scoring them by ``first_seen_at`` makes them look new.
    """
    published = parse_iso(row["published_at"])
    if published is not None:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return max(0.0, (now - published).total_seconds() / 3600.0)
    return hours_since(row["first_seen_at"], now)


def _score(conn, themes: list[dict[str, Any]], now: datetime) -> int:
    rows = conn.execute(
        """
        SELECT a.*, COALESCE(s.rank, 1) AS source_rank,
               COALESCE(fw.mult, s.feedback_mult, 1.0) AS source_mult
        FROM articles a
        LEFT JOIN sources s ON s.id = a.source_id
        LEFT JOIN feedback_weights fw
               ON fw.kind = 'source' AND fw.id = s.id
        WHERE a.stage IN ('deduped', 'shortlisted')
        """
    ).fetchall()

    scored = 0
    for row in rows:
        text = f"{row['title'] or ''} {row['summary'] or ''}"
        matches = _matches_for(text, themes)
        if not matches:
            conn.execute(
                "UPDATE articles SET stage = 'filtered' WHERE id = ?", (row["id"],)
            )
            continue

        best = max(matches, key=lambda item: (item["match"], item["weight"]))
        age_hours = _age_hours(row, now)
        region = (
            float(row["region_amazon"])
            if row["region_amazon"] is not None
            else 0.0
        )
        score = compute_score(
            rank=row["source_rank"],
            theme_weight=best["weight"],
            theme_match=best["match"],
            region=region,
            source_mult=row["source_mult"],
            theme_mult=best["feedback_mult"],
            age_hours=age_hours,
        )
        conn.execute(
            "UPDATE articles SET score = ? WHERE id = ?", (score, row["id"])
        )
        conn.execute(
            "DELETE FROM article_themes WHERE article_id = ?", (row["id"],)
        )
        for match in matches:
            conn.execute(
                """
                INSERT OR REPLACE INTO article_themes (article_id, theme_id, match)
                VALUES (?, ?, ?)
                """,
                (row["id"], match["id"], match["match"]),
            )
        scored += 1
    return scored


def _shortlist(conn, limit: int = SHORTLIST_SIZE) -> int:
    """Rank deduped and shortlisted together; keep the best ``limit``.

    Articles that fall out of the top ``limit`` are demoted back to
    ``deduped`` so the shortlist (and the accessibility budget) only ever
    holds the current best set.  Returns how many articles were newly
    promoted to ``shortlisted``.
    """
    rows = conn.execute(
        """
        SELECT id, stage FROM articles
        WHERE stage IN ('deduped', 'shortlisted') AND score IS NOT NULL
        ORDER BY score DESC, id ASC
        """
    ).fetchall()
    keep = [row["id"] for row in rows[:limit]]
    demote = [row["id"] for row in rows[limit:] if row["stage"] == "shortlisted"]
    promoted = sum(1 for row in rows[:limit] if row["stage"] != "shortlisted")

    if keep:
        placeholders = ",".join("?" for _ in keep)
        conn.execute(
            f"UPDATE articles SET stage = 'shortlisted' WHERE id IN ({placeholders})",
            keep,
        )
    if demote:
        placeholders = ",".join("?" for _ in demote)
        conn.execute(
            "UPDATE articles SET stage = 'deduped' "
            f"WHERE stage = 'shortlisted' AND id IN ({placeholders})",
            demote,
        )
    return promoted


def _expire(conn, now: datetime) -> int:
    """Retire stale articles so old items stop eating the shortlist budget."""
    shortlisted_cutoff = iso_utc(now - timedelta(hours=SHORTLISTED_MAX_AGE_HOURS))
    deduped_cutoff = iso_utc(now - timedelta(days=DEDUPED_MAX_AGE_DAYS))
    total = 0
    for stage, cutoff in (
        ("shortlisted", shortlisted_cutoff),
        ("deduped", deduped_cutoff),
    ):
        cursor = conn.execute(
            """
            UPDATE articles SET stage = 'expired'
            WHERE stage = ?
              AND COALESCE(NULLIF(published_at, ''), first_seen_at) < ?
            """,
            (stage, cutoff),
        )
        total += max(0, cursor.rowcount)
    return total


def run(conn, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    themes = load_themes(conn)

    fetched = conn.execute(
        """
        SELECT a.*, COALESCE(s.rank, 1) AS source_rank
        FROM articles a
        LEFT JOIN sources s ON s.id = a.source_id
        WHERE a.stage = 'fetched'
        ORDER BY a.first_seen_at ASC, a.id ASC
        """
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    filtered_prefilter = 0
    for row in fetched:
        text = f"{row['title'] or ''} {row['summary'] or ''}"
        matches = _matches_for(text, themes)
        if not matches:
            conn.execute(
                "UPDATE articles SET stage = 'filtered' WHERE id = ?", (row["id"],)
            )
            filtered_prefilter += 1
            continue
        candidates.append(dict(row))

    # Highest rank first so the keeper is always the most trusted source.
    candidates.sort(
        key=lambda article: (
            -(article["source_rank"] or 1),
            article["first_seen_at"] or "",
            article["id"],
        )
    )

    # Flush prefilter writes before the dedup stage may call embedding/LLM
    # endpoints; an open write transaction would make fetch.py fail to INSERT.
    conn.commit()

    kept, duplicated = _dedup(conn, candidates, now)

    # Flush dedup writes before scoring/expiration run.
    conn.commit()
    scored = _score(conn, themes, now)

    conn.commit()
    expired = _expire(conn, now)
    shortlisted = _shortlist(conn)

    conn.commit()
    return {
        "fetched": len(fetched),
        "filtered_prefilter": filtered_prefilter,
        "deduped": kept,
        "filtered_duplicate": duplicated,
        "expired": expired,
        "scored": scored,
        "shortlisted": shortlisted,
    }


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[process] %(message)s")
    conn = db.connect()
    try:
        stats = run(conn)
    finally:
        conn.close()
    log.info(
        "fetched=%d prefiltered_out=%d deduped=%d duplicates=%d expired=%d "
        "scored=%d shortlisted=%d",
        stats["fetched"],
        stats["filtered_prefilter"],
        stats["deduped"],
        stats["filtered_duplicate"],
        stats["expired"],
        stats["scored"],
        stats["shortlisted"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
