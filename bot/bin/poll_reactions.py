#!/usr/bin/env python3
"""Fallback Telegram reaction poller (one pass, opt-in).

The Hermes gateway normally owns the Bot API ``getUpdates`` loop.  This script
must therefore stay off unless ``CN_REACTIONS_POLL=1`` is set, and it exits
while a live gateway lock exists.  It reads ``message_reaction_count``
(channels) and ``message_reaction`` (private chats) updates and keeps only the
latest snapshot per ``(chat_id, message_id, emoji)`` for messages that map to
``articles.message_id``.  Unknown message ids are ignored.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, gateway, state, telegram  # noqa: E402
from lib.config import bot_token  # noqa: E402
from lib.util import iso_utc  # noqa: E402

log = logging.getLogger("poll_reactions")


def _captured_at(reaction: dict[str, Any]) -> str:
    raw = reaction.get("date")
    try:
        return iso_utc(datetime.fromtimestamp(int(raw), tz=timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return iso_utc()


def _emoji_counts(reaction: dict[str, Any]) -> Counter:
    """Emoji totals from a count update or from one user's reaction list."""
    counts: Counter = Counter()
    for item in reaction.get("reactions") or []:  # message_reaction_count
        kind = (item or {}).get("type") or {}
        if kind.get("type") == "emoji" and kind.get("emoji"):
            counts[str(kind["emoji"])] += int(item.get("total_count") or 0)
    for item in reaction.get("new_reaction") or []:  # message_reaction
        if isinstance(item, dict) and item.get("type") == "emoji":
            if item.get("emoji"):
                counts[str(item["emoji"])] += 1
    return counts


def _article_for_message(conn, message_id: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM articles WHERE message_id = ? LIMIT 1", (message_id,)
    ).fetchone()
    return int(row["id"]) if row is not None else None


def run_once(
    conn,
    *,
    client=None,
    token: str | None = None,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict[str, int]:
    """Poll once and upsert reaction snapshots.  Returns run counters."""
    offset = state.read_offset(state_dir)
    updates = telegram.get_updates(
        token=token, offset=offset, timeout=0, client=client
    )

    recorded = 0
    ignored = 0
    for update in updates:
        reaction = update.get("message_reaction_count") or update.get(
            "message_reaction"
        )
        if not reaction:
            continue
        message_id = str(reaction.get("message_id"))
        if _article_for_message(conn, message_id) is None:
            ignored += 1
            continue

        chat = reaction.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        captured_at = _captured_at(reaction)
        # Each update carries the full state of the message: replace it, so
        # removed emojis disappear.
        conn.execute(
            "DELETE FROM reactions WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        for emoji, count in _emoji_counts(reaction).items():
            conn.execute(
                """
                INSERT OR REPLACE INTO reactions
                    (message_id, chat_id, emoji, count, captured_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (message_id, chat_id, emoji, count, captured_at),
            )
            recorded += 1

    conn.commit()
    state.write_offset(state.next_offset(offset, updates), state_dir)
    return {"recorded": recorded, "ignored": ignored}


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[poll_reactions] %(message)s")
    parser = argparse.ArgumentParser(description="Poll Telegram reactions once.")
    parser.parse_args(argv)

    if os.environ.get("CN_REACTIONS_POLL") != "1":
        return 0

    if gateway.is_running():
        log.info("gateway is running; not polling")
        return 0

    try:
        token = bot_token()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    conn = db.connect()
    try:
        stats = run_once(conn, token=token)
    finally:
        conn.close()
    print(
        f"reactions: {stats['recorded']} row(s) recorded, "
        f"{stats['ignored']} unknown message(s) ignored"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
