#!/usr/bin/env python3
"""Nightly feedback weights from the last 30 days of reactions.

For every source and theme::

    mult = clamp(0.7, 1.3, 1 + 0.1 * ln(1 + total_reactions))

Writes ``feedback_weights``; ``bin/process.py`` reads these instead of the
legacy ``sources.feedback_mult`` / ``themes.feedback_mult`` columns.
"""

from __future__ import annotations

import argparse
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, weights  # noqa: E402


def recompute(conn, now=None) -> dict[str, int]:
    """Recompute and store every source/theme multiplier."""
    return weights.recompute(conn, now=now)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Recompute feedback weights.")
    parser.parse_args(argv)

    conn = db.connect()
    try:
        stats = recompute(conn)
    finally:
        conn.close()
    print(
        f"weights: {stats['sources']} sources, {stats['themes']} themes updated"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
