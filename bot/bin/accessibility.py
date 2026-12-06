#!/usr/bin/env python3
"""Accessibility CLI: translate, simplify, caption and voice articles.

The implementation lives in :mod:`lib.accessibility` so ``post_daily`` can run
the exact same pass before it posts.  This script keeps the historical CLI
behaviour: only ``stage='shortlisted'`` articles without ``summary_pt`` are
processed, the budget is ``CN_MAX_PER_RUN`` (default 15), ``--limit N`` caps
this run, and when ``ZAI_API_KEY`` is unset the whole stage is skipped with one
log line.
"""

from __future__ import annotations

import argparse
import logging
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, llm  # noqa: E402
from lib.accessibility import (  # noqa: E402,F401
    AUDIO_DIR,
    DEFAULT_MAX_PER_RUN,
    candidates,
    process_article,
    run,
)

log = logging.getLogger("accessibility")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[accessibility] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="Run the accessibility stage.")
    parser.add_argument(
        "--limit", type=int, default=None, help="maximum articles this run"
    )
    args = parser.parse_args(argv)

    if not llm.get_key():
        log.info("accessibility skipped: ZAI_API_KEY is not set")
        return 0

    conn = db.connect()
    try:
        stats = run(conn, limit=args.limit)
    finally:
        conn.close()

    log.info(
        "done: processed %d/%d, failed %d",
        stats["processed"],
        stats["candidates"],
        stats["failed"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
