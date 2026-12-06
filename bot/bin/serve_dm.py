#!/usr/bin/env python3
"""DM full-news handler (plain script, not the agent).

One-shot ``getUpdates`` pass.  Gated by ``CN_DM_POLL=1`` so it never competes
with the gateway's default poller; the M4 gateway hook/manual runs set it.

Accepted requests:

* ``/start art_<id>`` (or a bare ``art_<id>``) from a private chat.
* A channel message forwarded from ``CN_CHANNEL_ID`` whose original message id
  maps to ``articles.message_id``.
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import re
import sys
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, dm, gateway, state, telegram  # noqa: E402
from lib.config import bot_token  # noqa: E402
from lib.dm import AUDIO_NOTE, NOT_READY  # noqa: E402,F401

log = logging.getLogger("serve_dm")

_DEEP_LINK = re.compile(r"^/start\s+art_(\d+)\s*$")
_BARE_REF = re.compile(r"^art_(\d+)\s*$")


def parse_article_ref(text: str | None) -> int | None:
    """Extract the article id from a ``/start art_<id>`` deep link."""
    if not text:
        return None
    value = str(text).strip()
    match = _DEEP_LINK.match(value) or _BARE_REF.match(value)
    return int(match.group(1)) if match else None


def _article_for_forwarded_message(
    conn, message_id: Any, forward_chat_id: Any, channel_id: str
) -> int | None:
    return dm.resolve_article(
        conn,
        forward_msg_id=message_id,
        forward_chat_id=forward_chat_id,
        channel_id=channel_id,
    )


def resolve_update(conn, update: dict, channel_id: str | None) -> tuple[str, int] | None:
    """Return ``(chat_id, article_id)`` for a supported update, else ``None``."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return None

    article_id = parse_article_ref(message.get("text"))

    if article_id is None and channel_id:
        forwarded_chat = message.get("forward_from_chat") or {}
        if str(forwarded_chat.get("id")) == str(channel_id):
            forwarded_message_id = message.get("forward_from_message_id")
            if forwarded_message_id is not None:
                article_id = _article_for_forwarded_message(
                    conn,
                    forwarded_message_id,
                    forwarded_chat.get("id"),
                    channel_id,
                )

    if article_id is None:
        return None
    return str(chat_id), article_id


def reply(
    conn,
    chat_id: str,
    article_id: int,
    *,
    token: str,
    client=None,
) -> tuple[str, list[str]]:
    """Deliver one article; shared logic lives in :mod:`lib.dm`."""
    return dm.send_full_news(conn, article_id, chat_id, token=token, client=client)


def run_once(
    conn,
    *,
    client=None,
    token: str | None = None,
    state_dir: str | os.PathLike[str] | None = None,
    channel_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Handle one batch of DM updates; returns run counters."""
    now = now or datetime.now(timezone.utc)
    day = now.date().isoformat()
    channel_id = (
        channel_id if channel_id is not None else os.environ.get("CN_CHANNEL_ID")
    )

    offset = state.read_offset(state_dir)
    updates = telegram.get_updates(
        token=token,
        offset=offset,
        timeout=0,
        client=client,
    )

    replied = 0
    skipped = 0
    for update in updates:
        resolved = resolve_update(conn, update, channel_id)
        if resolved is None:
            continue
        chat_id, article_id = resolved
        if not state.bump_quota(chat_id, day, state_dir):
            skipped += 1
            continue
        try:
            reply(conn, chat_id, article_id, token=token, client=client)
            replied += 1
        except Exception as exc:  # one bad reply must not stop the pass
            log.warning("reply failed for article %s: %s", article_id, exc)

    state.write_offset(state.next_offset(offset, updates), state_dir)
    return {"replied": replied, "quota_skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[serve_dm] %(message)s")
    parser = argparse.ArgumentParser(description="Handle Telegram DM news requests.")
    parser.parse_args(argv)

    if os.environ.get("CN_DM_POLL") != "1":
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
        f"dm: {stats['replied']} repl(y/ies) sent, "
        f"{stats['quota_skipped']} skipped by quota"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
