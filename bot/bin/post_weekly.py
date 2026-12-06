#!/usr/bin/env python3
"""Send the weekly recap as one Telegram message.

The window is the last seven days (the Friday 18:00 cron run anchors it to
that instant) and the claim is the ISO week (``2026-W49``), so a retry after a
successful send is harmless.  A failed send deletes its claim row so the next
run can try again.

Usage::

    python bin/post_weekly.py --dry-run
    python bin/post_weekly.py
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, telegram  # noqa: E402
from lib.select import (  # noqa: E402
    claim_post,
    finish_post,
    local_tz,
    select_weekly,
    weekly_window,
)
from lib.util import iso_utc, parse_iso  # noqa: E402

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")


def first_sentence(text: str | None) -> str:
    """Return just the first sentence of ``text`` (empty when missing)."""
    if not text:
        return ""
    parts = [part.strip() for part in _SENTENCE_BREAK.split(str(text).strip())]
    return next((part for part in parts if part), "")


def _meta(item: dict[str, Any]) -> str:
    parts = [str(item[key]) for key in ("source_name", "theme_name") if item.get(key)]
    return " · ".join(parts)


def build_message(
    items: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    *,
    limit: int = telegram.TELEGRAM_LIMIT,
) -> str:
    """Render the single weekly message, trimming summaries to fit ``limit``.

    Titles and source/theme lines are kept; summaries are shortened, then
    dropped, and only as a last resort are trailing items removed.
    """
    items = list(items)
    summaries = [first_sentence(item.get("summary_pt")) for item in items]
    header = f"📰 Resumo da semana ({start:%d/%m}–{end:%d/%m})"

    def render() -> str:
        blocks = [header]
        for index, item in enumerate(items, start=1):
            title = item.get("title_pt") or item.get("title") or "(sem título)"
            lines = [f"{index}. {title}"]
            summary = summaries[index - 1]
            if summary:
                lines.append(summary)
            meta = _meta(item)
            if meta:
                lines.append(meta)
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    text = render()
    while len(text) > limit and any(summaries):
        longest = max(
            (index for index, summary in enumerate(summaries) if summary),
            key=lambda index: len(summaries[index]),
        )
        summary = summaries[longest]
        if len(summary) > 40:
            summaries[longest] = summary[: max(40, len(summary) // 2)].rstrip() + "…"
        else:
            summaries[longest] = ""
        text = render()

    # Extreme fallback: drop items from the end until the message fits.
    while len(text) > limit and len(items) > 1:
        items.pop()
        summaries.pop()
        text = render()

    return text[:limit]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Post the weekly recap.")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the recap, send nothing"
    )
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    start_iso, end_iso, period = weekly_window(now)
    tz = local_tz()
    start_local = parse_iso(start_iso).astimezone(tz)
    end_local = parse_iso(end_iso).astimezone(tz)

    conn = db.connect()
    try:
        items = select_weekly(conn, start_iso, end_iso)

        if args.dry_run:
            print(
                f"[dry-run] weekly {period}: {len(items)} item(s) "
                f"in window {start_iso} .. {end_iso}"
            )
            print(build_message(items, start_local, end_local))
            return 0

        if not items:
            print("weekly: nothing to send")
            return 0

        chat_id = os.environ.get("CN_CHANNEL_ID")
        if not chat_id:
            print("error: CN_CHANNEL_ID is not set", file=sys.stderr)
            return 1

        post_id = claim_post(conn, "weekly", period, chat_id)
        if post_id is None:
            # Another run already claimed this ISO week: silent no-op.
            return 0

        try:
            message_id = telegram.send_message(
                chat_id, build_message(items, start_local, end_local)
            )
        except Exception as exc:
            # Remove the claim so a later run (or a manual retry) can send.
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.commit()
            print(f"error: weekly {period} send failed: {exc}", file=sys.stderr)
            return 1

        finish_post(conn, post_id, "sent", message_id, sent_at=iso_utc(now))
        print(f"weekly {period}: sent {len(items)} item(s) to {chat_id}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
