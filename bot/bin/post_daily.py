#!/usr/bin/env python3
"""Send the daily top-5 digest.

The period is claimed in the ``posts`` table *before* any message is sent, so
two concurrent runs cannot double-post: the second insert hits
UNIQUE(kind, period) and exits 0 silently.

Usage::

    python bin/post_daily.py --dry-run
    python bin/post_daily.py
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import accessibility, db, llm, telegram  # noqa: E402
from lib.select import claim_post, daily_window, finish_post, select_daily  # noqa: E402
from lib.util import iso_utc  # noqa: E402

log = logging.getLogger("post_daily")

SLEEP_BETWEEN_SECONDS = 1.0
VOICE_CAPTION_PREFIX = "🎙️ Resumo em áudio — "
VOICE_CAPTION_LIMIT = 1024
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")


def first_sentences(text: str, count: int = 2) -> str:
    """Return the first ``count`` sentences, joined by single spaces."""
    parts = [part.strip() for part in _SENTENCE_BREAK.split(str(text).strip())]
    return " ".join(part for part in parts[:count] if part)


def format_item(item: dict[str, Any]) -> str:
    title = item.get("title_pt") or item.get("title") or "(untitled)"
    lines = [title]
    summary_pt = item.get("summary_pt")
    if summary_pt:
        lines.append(first_sentences(str(summary_pt), 2))
    if item.get("url"):
        lines.append(str(item["url"]))
    meta = []
    if item.get("source_name"):
        meta.append(str(item["source_name"]))
    if item.get("theme_name"):
        meta.append(str(item["theme_name"]))
    if item.get("score") is not None:
        meta.append(f"score {float(item['score']):.3f}")
    if meta:
        lines.append(" · ".join(meta))
    return "\n".join(lines)


def voice_caption(item: dict[str, Any]) -> str:
    """Caption for an item's summary voice note, trimmed to Telegram's limit."""
    title = item.get("title_pt") or item.get("title") or "(sem título)"
    return (VOICE_CAPTION_PREFIX + str(title))[:VOICE_CAPTION_LIMIT]


def _send_summary_voice(chat_id: str, item: dict[str, Any]) -> None:
    """Send the item's summary voice note, or log one line and skip it."""
    audio = item.get("audio_summary")
    if not audio:
        log.info(
            "article %s has no summary audio; skipping voice note", item.get("id")
        )
        return
    path = pathlib.Path(audio)
    if not path.exists():
        log.info(
            "summary audio for article %s is missing (%s); skipping voice note",
            item.get("id"),
            path,
        )
        return
    try:
        telegram.send_voice(chat_id, path, caption=voice_caption(item))
    except Exception as exc:
        log.warning(
            "summary voice for article %s failed: %s; continuing",
            item.get("id"),
            exc,
        )


def _ensure_accessible(conn, items: list[dict[str, Any]]) -> None:
    """Run the accessibility pass for every selected item not yet processed.

    Sequential and best-effort: one failing item is logged and skipped so the
    post still goes out with whatever text already exists.  An LLM timeout or
    connection failure ends the LLM work for this run.
    """
    for item in items:
        if item.get("stage") == "processed":
            continue
        try:
            accessibility.process_article(conn, item["id"])
        except Exception as exc:
            log.warning(
                "accessibility failed for article %s: %s; posting without full "
                "accessibility",
                item["id"],
                exc,
            )
            if isinstance(exc, llm.LLMUnavailable):
                log.warning("LLM unavailable; skipping the rest of this run")
                break


def _refresh_items(conn, items: list[dict[str, Any]]) -> None:
    """Merge fresh DB columns into the selected dicts (e.g. ``summary_pt``)."""
    for item in items:
        row = conn.execute(
            "SELECT * FROM articles WHERE id = ?", (item["id"],)
        ).fetchone()
        if row is not None:
            item.update(dict(row))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[post_daily] %(message)s")
    parser = argparse.ArgumentParser(description="Post the daily digest.")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the selection, send nothing"
    )
    parser.add_argument("--limit", type=int, default=5, help="items to send (default 5)")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    start_iso, end_iso, period = daily_window(now)

    conn = db.connect()
    try:
        items = select_daily(conn, start_iso, end_iso, limit=args.limit)

        # Accessibility is guaranteed at post time: process everything that is
        # still shortlisted before any message is sent.  Dry-run must not call
        # the LLM/TTS or write DB rows.
        if not args.dry_run:
            _ensure_accessible(conn, items)
        _refresh_items(conn, items)

        if args.dry_run:
            print(
                f"[dry-run] daily {period}: {len(items)} item(s) "
                f"in window {start_iso} .. {end_iso}"
            )
            for index, item in enumerate(items, start=1):
                print(f"{index}. " + format_item(item).replace("\n", " | "))
            return 0

        chat_id = os.environ.get("CN_CHANNEL_ID")
        if not chat_id:
            print("error: CN_CHANNEL_ID is not set", file=sys.stderr)
            return 1

        if not items:
            print(f"daily {period}: no shortlisted articles in window; nothing sent")
            return 0

        post_id = claim_post(conn, "daily", period, chat_id)
        if post_id is None:
            # Another run already claimed this period: silent no-op.
            return 0

        message_ids: list[str] = []
        try:
            for index, item in enumerate(items):
                fresh = conn.execute(
                    "SELECT posted_at FROM articles WHERE id = ?", (item["id"],)
                ).fetchone()
                if fresh is not None and fresh["posted_at"]:
                    log.info(
                        "article %s was already posted in an earlier attempt; "
                        "skipping",
                        item["id"],
                    )
                    continue
                message_id = telegram.send_message(chat_id, format_item(item))
                message_ids.append(message_id)
                # Remember the channel message so DM forwards/reactions map
                # back, and mark the item posted exactly once (per-item
                # posted_at, since several items share one period).
                conn.execute(
                    "UPDATE articles SET message_id = ?, posted_at = ? WHERE id = ?",
                    (message_id, iso_utc(), item["id"]),
                )
                conn.commit()
                _send_summary_voice(chat_id, item)
                if index < len(items) - 1:
                    time.sleep(SLEEP_BETWEEN_SECONDS)
        except Exception as exc:
            finish_post(conn, post_id, "failed")
            print(f"error: daily {period} send failed: {exc}", file=sys.stderr)
            return 1

        finish_post(
            conn, post_id, "sent", message_ids[-1] if message_ids else None
        )
        print(f"daily {period}: sent {len(message_ids)} item(s) to {chat_id}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
