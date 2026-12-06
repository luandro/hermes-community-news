#!/usr/bin/env python3
"""Download full article bodies for deduped/shortlisted/processed articles.

Run ``python bin/download.py`` after ``bin/process.py``.  Sources with
``type: js`` in ``config/sources.yaml`` use one shared headless Chromium
browser; everything else uses httpx.  A failed download keeps the article's
stage (so it stays postable and dedupable), sets ``has_full=0`` and increments
``download_attempts``/``fail_streak`` so one bad URL never stops the batch and
a later run retries it (``gnews`` sources never get ``fail_streak`` bumped).
Re-runs skip rows that already have a body unless ``--force`` is given.
"""

from __future__ import annotations

import argparse
import json
import logging
import pathlib
import sys
from collections import OrderedDict
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any, Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, extract, region  # noqa: E402
from lib.extract import detect_lang  # noqa: E402
from lib.util import CN_BOT_UA, iso_utc  # noqa: E402

log = logging.getLogger("download")

DOWNLOAD_STAGES = ("deduped", "shortlisted", "processed")


def _candidates(conn, *, force: bool = False) -> list[Any]:
    placeholders = ",".join("?" for _ in DOWNLOAD_STAGES)
    body_filter = "" if force else "AND a.body IS NULL"
    return conn.execute(
        f"""
        SELECT a.id, a.url, a.title, a.source_id,
               s.name AS source_name, s.type AS source_type,
               s.user_agent AS source_user_agent
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.stage IN ({placeholders})
          {body_filter}
        ORDER BY s.id ASC, a.id ASC
        """,
        DOWNLOAD_STAGES,
    ).fetchall()


def _store_region(conn, article_id, title, body, classifier, llm) -> None:
    try:
        region_amazon, region_conf = classifier(title, body, llm=llm)
    except Exception as exc:  # a classifier bug must not lose downloaded bodies
        log.warning("region classification failed for article %s: %s", article_id, exc)
        # Leave region_amazon NULL so the second pass can retry it later.
        return
    conn.execute(
        "UPDATE articles SET region_amazon = ?, region_conf = ? WHERE id = ?",
        (region_amazon, region_conf, article_id),
    )


def run(
    conn,
    *,
    downloader: Callable[..., str | None] | None = None,
    browser_session: Callable[[], Any] | None = None,
    classifier: Callable[..., tuple[int, float]] | None = None,
    llm: Any | None = None,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, int]:
    """Download bodies for all eligible articles.  Returns counters."""
    downloader = downloader or extract.download_bundle
    browser_session = browser_session or extract.browser_session
    classifier = classifier or region.classify
    now = now or datetime.now(timezone.utc)

    rows = _candidates(conn, force=force)
    has_js = any((row["source_type"] or "rss").lower() == "js" for row in rows)
    counts: OrderedDict[str, list[int]] = OrderedDict()
    bodies: dict[int, str | None] = {}
    # Updated as the batch runs, so later articles start with the working UA.
    agents = {row["source_id"]: row["source_user_agent"] for row in rows}

    session = browser_session() if has_js else nullcontext(None)
    with session as browser:
        for row in rows:
            source_name = row["source_name"] or f"source {row['source_id']}"
            source_type = (row["source_type"] or "rss").lower()
            counts.setdefault(source_name, [0, 0])[1] += 1

            # Release the write lock before the (slow) network/browser call.
            conn.commit()

            used: list[str] = []
            try:
                result = downloader(
                    row["url"],
                    source_type,
                    browser=browser,
                    agent=agents[row["source_id"]],
                    on_agent=used.append,
                )
            except Exception as exc:
                log.warning("%s: download error: %s", row["url"], exc)
                result = None
            if isinstance(result, tuple) and len(result) == 2:
                body, images = result
            else:
                body, images = result, None
            bodies[row["id"]] = body

            if used:
                # Same convention as bin/fetch.py: NULL = default UA.
                agent = CN_BOT_UA if used[-1] == CN_BOT_UA else None
                if agent != agents[row["source_id"]]:
                    agents[row["source_id"]] = agent
                    conn.execute(
                        "UPDATE sources SET user_agent = ? WHERE id = ?",
                        (agent, row["source_id"]),
                    )
                    conn.commit()

            if body:
                conn.execute(
                    """
                    UPDATE articles
                    SET body = ?, body_lang = ?, downloaded_at = ?, images = ?
                    WHERE id = ?
                    """,
                    (
                        body,
                        detect_lang(body),
                        iso_utc(now),
                        json.dumps(images) if images else None,
                        row["id"],
                    ),
                )
                counts[source_name][0] += 1
            else:
                # Keep the stage so the article stays postable/dedupable and a
                # later run retries the body; only the flags change.
                conn.execute(
                    """
                    UPDATE articles
                    SET has_full = 0,
                        download_attempts = COALESCE(download_attempts, 0) + 1
                    WHERE id = ?
                    """,
                    (row["id"],),
                )
                # gnews feeds are Google's: a publisher refusing the article
                # download must not auto-disable the source.
                if source_type != "gnews":
                    conn.execute(
                        """
                        UPDATE sources
                        SET fail_streak = COALESCE(fail_streak, 0) + 1
                        WHERE id = ?
                        """,
                        (row["source_id"],),
                    )
            conn.commit()

    # Persist downloads before region classification, which may call the LLM.
    conn.commit()

    # Region classification happens after the browser is closed.  Failed
    # downloads still get a title-only classification; existing bodies with no
    # cached region are picked up in the second pass.
    for row in rows:
        conn.commit()  # no open write transaction across the classifier call
        _store_region(
            conn, row["id"], row["title"], bodies.get(row["id"]), classifier, llm
        )
        conn.commit()

    placeholders = ",".join("?" for _ in DOWNLOAD_STAGES)
    pending = conn.execute(
        f"""
        SELECT id, title, body
        FROM articles
        WHERE stage IN ({placeholders})
          AND body IS NOT NULL
          AND region_amazon IS NULL
        """,
        DOWNLOAD_STAGES,
    ).fetchall()
    for row in pending:
        conn.commit()
        _store_region(conn, row["id"], row["title"], row["body"], classifier, llm)
        conn.commit()

    conn.commit()

    downloaded = failed = 0
    for source_name, (ok, total) in counts.items():
        log.info("%s: downloaded %d/%d", source_name, ok, total)
        downloaded += ok
        failed += total - ok

    return {
        "downloaded": downloaded,
        "failed": failed,
        "total": downloaded + failed,
        "sources": len(counts),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Download full article bodies.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-download articles that already have a body",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="[download] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = db.connect()
    try:
        stats = run(conn, force=args.force)
    finally:
        conn.close()
    log.info(
        "done: downloaded %d/%d, failed %d",
        stats["downloaded"],
        stats["total"],
        stats["failed"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
