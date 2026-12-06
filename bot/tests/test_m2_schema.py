"""M2 schema migration: accessibility columns are added idempotently."""

from __future__ import annotations

import sqlite3

from lib import db

M2_COLUMNS = {
    "title_pt",
    "body_pt",
    "summary_pt",
    "image_captions",
    "images",
    "audio_full",
    "audio_summary",
    "processed_at",
}


def _columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(articles)")}


def test_m2_columns_exist_on_a_fresh_database(conn):
    assert M2_COLUMNS <= _columns(conn)


def test_ensure_schema_is_idempotent_on_an_old_database(tmp_path):
    path = tmp_path / "legacy.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        "CREATE TABLE articles (id INTEGER PRIMARY KEY, stage TEXT, first_seen_at TEXT)"
    )
    legacy.commit()
    legacy.close()

    first = db.connect(path)
    try:
        assert M2_COLUMNS <= _columns(first)
        first.execute(
            "UPDATE articles SET title_pt = 'ok' WHERE id = -1"
        )
        db.ensure_schema(first)
        db.ensure_schema(first)
        assert M2_COLUMNS <= _columns(first)
    finally:
        first.close()
