#!/usr/bin/env python3
"""Purge old article payloads (rows are kept forever).

Articles older than ``RETENTION_DAYS`` keep their metadata row but lose the
payload: full text columns are cleared, ``has_full`` becomes 0 and
``purged_at`` is stamped.  Files under ``data/audio``, ``data/raw`` and
``data/text`` that belong to those articles are deleted **only when their
mtime is also older than the retention window**, so a freshly generated file
is never removed by accident.

Usage::

    python bin/purge.py --dry-run
    python bin/purge.py
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db  # noqa: E402
from lib.util import iso_utc, runtime_root  # noqa: E402

RETENTION_DAYS = 30
DEFAULT_DIRS = {
    "audio": runtime_root() / "data" / "audio",
    "raw": runtime_root() / "data" / "raw",
    "text": runtime_root() / "data" / "text",
}
_CLEAR_COLUMNS = (
    "body = NULL",
    "body_pt = NULL",
    "audio_full = NULL",
    "audio_summary = NULL",
    "image_captions = NULL",
)


def _candidate_rows(conn, cutoff: str) -> list[Any]:
    return conn.execute(
        """
        SELECT id, url, url_hash, first_seen_at, audio_full, audio_summary
        FROM articles
        WHERE has_full = 1
          AND purged_at IS NULL
          AND first_seen_at IS NOT NULL
          AND first_seen_at < ?
        ORDER BY first_seen_at ASC
        """,
        (cutoff,),
    ).fetchall()


def _matches_article(name: str, row) -> bool:
    """Does ``name`` belong to ``row`` (stored path, url hash or id token)?"""
    for column in ("audio_full", "audio_summary"):
        stored = row[column]
        if stored and name == pathlib.Path(stored).name:
            return True
    if row["url_hash"] and row["url_hash"] in name:
        return True
    # Audio files are ``{id}_*`` or ``.{id}_*``; anchoring avoids matching an
    # article id that happens to appear inside a hex hash.
    return re.search(rf"^\.?{row['id']}_", name) is not None


def _is_inside(path: pathlib.Path, directory: pathlib.Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def _collect_files(
    rows: list[Any], dirs: dict[str, pathlib.Path], cutoff_dt: datetime
) -> tuple[list[dict[str, Any]], set[int]]:
    """Find files in ``dirs`` that belong to ``rows``.

    Returns the old files safe to delete plus the ids of articles that still
    have a younger matched file: those rows must not be purged yet, otherwise
    the surviving file is orphaned forever.
    """
    planned: list[dict[str, Any]] = []
    kept_ids: set[int] = set()
    seen: set[pathlib.Path] = set()
    for directory_name, directory in dirs.items():
        directory = pathlib.Path(directory)
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path in seen:
                continue
            if not _is_inside(path, directory):
                continue
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            row = next(
                (candidate for candidate in rows if _matches_article(path.name, candidate)),
                None,
            )
            if row is None:
                continue
            seen.add(path)
            if mtime >= cutoff_dt:
                kept_ids.add(row["id"])
                continue  # guard: never touch anything younger than 30d
            planned.append(
                {
                    "path": path,
                    "article_id": row["id"],
                    "dir": directory_name,
                    "mtime": iso_utc(mtime),
                }
            )
    return planned, kept_ids


def run_purge(
    conn,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    dirs: dict[str, pathlib.Path] | None = None,
) -> dict[str, Any]:
    """Purge rows and files; returns ``rows``, ``files`` and ``by_dir`` counts."""
    now = now or datetime.now(timezone.utc)
    dirs = dirs if dirs is not None else DEFAULT_DIRS
    cutoff_dt = now - timedelta(days=RETENTION_DAYS)
    cutoff = iso_utc(cutoff_dt)
    rows = _candidate_rows(conn, cutoff)
    files, kept_ids = _collect_files(rows, dirs, cutoff_dt)

    by_dir = {name: 0 for name in dirs}
    for item in files:
        by_dir[item["dir"]] = by_dir.get(item["dir"], 0) + 1

    if dry_run:
        would_purge = [row for row in rows if row["id"] not in kept_ids]
        return {"rows": would_purge, "files": files, "by_dir": by_dir}

    failed_ids: set[int] = set()
    for item in files:
        try:
            item["path"].unlink(missing_ok=True)
        except OSError as exc:
            failed_ids.add(item["article_id"])
            print(f"warning: could not delete {item['path']}: {exc}", file=sys.stderr)

    purged_at = iso_utc(now)
    purged_rows = []
    for row in rows:
        if row["id"] in kept_ids or row["id"] in failed_ids:
            continue  # a matched file survives; keep the row for the next run
        conn.execute(
            f"UPDATE articles SET purged_at = ?, has_full = 0, "
            f"{', '.join(_CLEAR_COLUMNS)} WHERE id = ?",
            (purged_at, row["id"]),
        )
        purged_rows.append(row)
    conn.commit()
    return {"rows": purged_rows, "files": files, "by_dir": by_dir}


def purge(
    conn,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    dirs: dict[str, pathlib.Path] | None = None,
) -> list[dict]:
    """Backwards-compatible row purge; returns the affected article rows."""
    return run_purge(conn, dry_run=dry_run, now=now, dirs=dirs)["rows"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Purge old article payloads.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    conn = db.connect()
    try:
        result = run_purge(conn, dry_run=args.dry_run)
    finally:
        conn.close()

    verb = "would purge" if args.dry_run else "purged"
    action = "would delete" if args.dry_run else "deleted"
    print(
        f"purge: {verb} {len(result['rows'])} article(s) older than "
        f"{RETENTION_DAYS}d, {len(result['files'])} file(s)"
    )
    for item in result["files"]:
        print(f"  {action} {item['path']}")
    for name, count in result["by_dir"].items():
        print(f"  {name}: {count} file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
