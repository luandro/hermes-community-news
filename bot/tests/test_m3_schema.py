"""M3 schema: per-article message ids, reactions and feedback weights."""

from __future__ import annotations

import sqlite3

from lib import db


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _tables(conn):
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def test_message_id_column_exists_on_a_fresh_database(conn):
    assert "message_id" in _columns(conn, "articles")


def test_reactions_and_feedback_weights_tables_exist(conn):
    tables = _tables(conn)
    assert "reactions" in tables
    assert "feedback_weights" in tables
    assert {
        "id",
        "message_id",
        "chat_id",
        "emoji",
        "count",
        "captured_at",
    } <= _columns(conn, "reactions")
    assert {"kind", "id", "mult", "computed_at"} <= _columns(conn, "feedback_weights")


def test_reactions_unique_capture(conn):
    conn.execute(
        "INSERT INTO reactions (message_id, chat_id, emoji, count, captured_at) "
        "VALUES ('1', '9', '👍', 2, '2026-12-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO reactions (message_id, chat_id, emoji, count, captured_at) "
        "VALUES ('1', '9', '👍', 3, '2026-12-01T00:00:00+00:00')"
    )
    conn.commit()
    row = conn.execute("SELECT count FROM reactions").fetchone()
    assert row["count"] == 3
    assert conn.execute("SELECT COUNT(*) FROM reactions").fetchone()[0] == 1


def test_feedback_weights_primary_key(conn):
    conn.execute(
        "INSERT OR REPLACE INTO feedback_weights (kind, id, mult, computed_at) "
        "VALUES ('source', 7, 1.1, '2026-12-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT OR REPLACE INTO feedback_weights (kind, id, mult, computed_at) "
        "VALUES ('source', 7, 0.9, '2026-12-02T00:00:00+00:00')"
    )
    conn.commit()
    row = conn.execute("SELECT mult FROM feedback_weights").fetchone()
    assert row["mult"] == 0.9
    assert conn.execute("SELECT COUNT(*) FROM feedback_weights").fetchone()[0] == 1


def test_ensure_schema_migrates_an_old_database(tmp_path):
    path = tmp_path / "legacy.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        "CREATE TABLE articles (id INTEGER PRIMARY KEY, stage TEXT, first_seen_at TEXT)"
    )
    legacy.commit()
    legacy.close()

    connection = db.connect(path)
    try:
        assert "message_id" in _columns(connection, "articles")
        assert "reactions" in _tables(connection)
        assert "feedback_weights" in _tables(connection)
        db.ensure_schema(connection)
        db.ensure_schema(connection)
        assert "message_id" in _columns(connection, "articles")
    finally:
        connection.close()
