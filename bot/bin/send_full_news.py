#!/usr/bin/env python3
"""Send one complete news item (text + audio) to a Telegram chat.

Usage::

    python bin/send_full_news.py 174 --chat 999999001
    python bin/send_full_news.py --title "Manchete do post" --chat 999999001
    python bin/send_full_news.py --title-file /path/title.txt --chat 999999001
    CN_TRUSTED_FORWARD=1 python bin/send_full_news.py --forward 501 --chat 999999001

``--chat`` is required and must be a private chat (positive id).
``--forward`` takes the channel post message id and only resolves with
``CN_TRUSTED_FORWARD=1``; otherwise the not-found notice is sent.
``--title`` resolves by headline; when both are given, ``--forward`` wins.
``--title-file`` reads that headline from a UTF-8 file, so user text never goes
through the shell; it cannot be combined with the other selectors.

Prints ``status=<x> ids=...``.  Exit codes: 0 delivered, 1 error, 2 usage,
3 not_ready, 4 not_found, 5 refused chat, 6 daily quota reached.

Outbound only: no ``getUpdates``, no polling, safe to run next to the gateway.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, dm, state, telegram  # noqa: E402
from lib.config import bot_token  # noqa: E402


EXIT_CODES = {"delivered": 0, "not_ready": 3, "not_found": 4}
EXIT_REFUSED_CHAT = 5
EXIT_QUOTA = 6


def _chat_error(chat: str | None) -> str | None:
    """Why ``chat`` may not receive a full article, or ``None`` if it may."""
    if not chat:
        return "--chat is required (the requester's private chat id)"
    if chat == os.environ.get("CN_CHANNEL_ID"):
        return "--chat is the public channel (CN_CHANNEL_ID); refusing"
    if not (chat.isascii() and chat.isdigit() and int(chat) > 0):
        return "--chat must be a positive private chat id, not a channel/group"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send one full news item to a Telegram chat."
    )
    parser.add_argument(
        "article_id", type=int, nargs="?", help="article id to send"
    )
    parser.add_argument(
        "--forward",
        type=int,
        metavar="MSG_ID",
        help="channel post message id to resolve to its article",
    )
    parser.add_argument(
        "--title",
        help="headline to resolve to its article (ignored with --forward)",
    )
    parser.add_argument(
        "--title-file",
        metavar="PATH",
        help="UTF-8 file holding the headline (no shell interpolation)",
    )
    parser.add_argument(
        "--chat",
        help="private chat id of the requester (required)",
    )
    args = parser.parse_args(argv)

    if args.title_file is not None and any(
        v is not None for v in (args.article_id, args.forward, args.title)
    ):
        parser.error(
            "pass either --title-file <PATH> or one of "
            "<article_id>, --forward, --title"
        )
    if args.article_id is not None and (
        args.forward is not None or args.title is not None
    ):
        parser.error(
            "pass either <article_id>, --forward <MSG_ID> or --title <TEXT>"
        )
    selectors = (args.article_id, args.forward, args.title, args.title_file)
    if all(v is None for v in selectors):
        parser.error(
            "pass one of <article_id>, --forward <MSG_ID>, --title <TEXT> "
            "or --title-file <PATH>"
        )

    title = None if args.forward is not None else args.title

    chat_id = (args.chat or "").strip()
    refusal = _chat_error(chat_id)
    if refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return EXIT_REFUSED_CHAT

    # Read before the quota bump: a bad path is not a send attempt.
    if args.title_file is not None:
        try:
            title = pathlib.Path(args.title_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            print(f"error: cannot read --title-file: {exc}", file=sys.stderr)
            return 1

    # Consumed before sending, so failed attempts also count against the limit.
    if not state.bump_quota(chat_id):
        print("status=quota ids=")
        return EXIT_QUOTA

    try:
        token = bot_token()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    trusted = os.environ.get("CN_TRUSTED_FORWARD") == "1"
    forward_chat_id = os.environ.get("CN_CHANNEL_ID") if trusted else None
    if args.forward is not None and not trusted:
        print("warning: --forward ignored without CN_TRUSTED_FORWARD=1", file=sys.stderr)

    conn = db.connect()
    try:
        status, ids = dm.send_full_news(
            conn,
            args.article_id,
            chat_id,
            token=token,
            forward_msg_id=args.forward,
            title=title,
            forward_chat_id=forward_chat_id,
        )
    except telegram.TelegramError as exc:
        print(f"error: send failed: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(f"status={status} ids={','.join(ids)}")
    return EXIT_CODES[status]


if __name__ == "__main__":
    raise SystemExit(main())
