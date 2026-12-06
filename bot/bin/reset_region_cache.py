#!/usr/bin/env python3
"""Reset recent Amazon-region classifications so they get re-classified.

``bin/download.py`` only re-runs the classifier for rows whose
``region_amazon`` is NULL.  After tightening ``lib/region.py`` (ambiguous
hints need a co-signal), cached answers inside the 48h window are stale, so
this one-off script clears them.  Older rows keep their cached value.

Usage::

    python bin/reset_region_cache.py

Prints how many rows were reset.  Nothing is sent and no other column changes.
"""

from __future__ import annotations

import sys
import pathlib
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db  # noqa: E402
from lib.util import iso_utc  # noqa: E402

RECENT_HOURS = 48


def run(conn, now: datetime | None = None) -> int:
    """Set ``region_amazon = NULL`` for rows seen in the last 48h; return count."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = iso_utc(now - timedelta(hours=RECENT_HOURS))
    cursor = conn.execute(
        """
        UPDATE articles
        SET region_amazon = NULL
        WHERE region_amazon IS NOT NULL
          AND COALESCE(NULLIF(published_at, ''), first_seen_at) >= ?
        """,
        (cutoff,),
    )
    conn.commit()
    return cursor.rowcount


def main(argv: list[str] | None = None) -> int:
    del argv  # no options: one-off, fixed 48h window
    conn = db.connect()
    try:
        count = run(conn)
    finally:
        conn.close()
    print(f"reset region_amazon for {count} article(s) in the last {RECENT_HOURS}h")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
