import sqlite3

import pytest

from lib import db


def test_tables_and_indexes_exist(conn):
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"sources", "themes", "articles", "article_themes", "posts"} <= tables

    indexes = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert "idx_articles_stage" in indexes
    assert "idx_articles_first_seen" in indexes


def test_wal_mode_enabled(conn):
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_sources_url_is_unique(add_source):
    add_source(url="https://example.test/feed.xml")
    with pytest.raises(sqlite3.IntegrityError):
        add_source(url="https://example.test/feed.xml")


def test_source_rank_check(add_source):
    with pytest.raises(sqlite3.IntegrityError):
        add_source(rank=6)
    with pytest.raises(sqlite3.IntegrityError):
        add_source(rank=0)


def test_article_url_hash_is_unique(conn, add_source, add_article):
    source_id = add_source()
    add_article(source_id, url="https://example.test/a", title="A")
    first_hash = conn.execute("SELECT url_hash FROM articles LIMIT 1").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO articles (url_hash, url, source_id, title, first_seen_at)
            VALUES (?, 'https://example.test/c', ?, 'C', '2026-01-01T00:00:00+00:00')
            """,
            (first_hash, source_id),
        )


def test_posts_unique_kind_period(conn):
    conn.execute(
        "INSERT INTO posts (kind, period, chat_id, status) VALUES ('daily', '2026-12-04', '-1', 'sent')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO posts (kind, period, chat_id, status) VALUES ('daily', '2026-12-04', '-1', 'sent')"
        )
    # A different kind for the same period is allowed.
    conn.execute(
        "INSERT INTO posts (kind, period, chat_id, status) VALUES ('weekly', '2026-12-04', '-1', 'sent')"
    )


def test_article_themes_primary_key(conn, add_source, add_article, add_theme):
    source_id = add_source()
    article_id = add_article(source_id)
    theme_id = add_theme()
    conn.execute(
        "INSERT INTO article_themes (article_id, theme_id, match) VALUES (?, ?, 1.0)",
        (article_id, theme_id),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO article_themes (article_id, theme_id, match) VALUES (?, ?, 0.5)",
            (article_id, theme_id),
        )


def test_defaults(conn, add_source, add_article):
    source_id = add_source(rank=4)
    article_id = add_article(source_id)
    source = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    assert source["type"] == "rss"
    assert source["feedback_mult"] == 1.0
    assert source["fail_streak"] == 0
    article = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    assert article["stage"] == "fetched"
    assert article["has_full"] == 1


def test_migration_adds_body_columns_to_legacy_db(tmp_path):
    path = tmp_path / "legacy.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            url_hash TEXT UNIQUE,
            stage TEXT DEFAULT 'fetched',
            first_seen_at TEXT
        )
        """
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    try:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(articles)")
        }
        assert {"body", "body_lang", "downloaded_at"} <= columns
        row = conn.execute("SELECT body, body_lang, downloaded_at FROM articles LIMIT 1")
        assert row.fetchone() is None
    finally:
        conn.close()


def test_ensure_schema_is_idempotent(conn):
    db.ensure_schema(conn)
    db.ensure_schema(conn)
    columns = [row["name"] for row in conn.execute("PRAGMA table_info(articles)")]
    assert columns.count("body") == 1
    assert columns.count("body_lang") == 1
    assert columns.count("downloaded_at") == 1
    assert columns.count("embedding") == 1


def test_fresh_schema_has_embedding_blob(conn):
    columns = {
        row["name"]: row["type"]
        for row in conn.execute("PRAGMA table_info(articles)")
    }
    assert columns["embedding"] == "BLOB"


def test_fresh_schema_has_posted_at_and_download_attempts(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(articles)")}
    assert {"posted_at", "download_attempts"} <= columns


def test_migration_adds_posted_at_and_download_attempts(tmp_path):
    path = tmp_path / "legacy-post.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            url_hash TEXT UNIQUE,
            stage TEXT DEFAULT 'fetched',
            first_seen_at TEXT
        )
        """
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    try:
        db.ensure_schema(conn)
        db.ensure_schema(conn)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(articles)")]
        assert columns.count("posted_at") == 1
        assert columns.count("download_attempts") == 1
    finally:
        conn.close()


def test_busy_timeout_is_30_seconds(conn):
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_migration_adds_embedding_to_legacy_db(tmp_path):
    path = tmp_path / "legacy-embed.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            url_hash TEXT UNIQUE,
            stage TEXT DEFAULT 'fetched',
            first_seen_at TEXT
        )
        """
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    try:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(articles)")
        }
        assert "embedding" in columns
        db.ensure_schema(conn)
        db.ensure_schema(conn)
        count = [
            row["name"] for row in conn.execute("PRAGMA table_info(articles)")
        ].count("embedding")
        assert count == 1
    finally:
        conn.close()


def test_migration_adds_audio_attempts_default_zero(tmp_path):
    path = tmp_path / "legacy-audio.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY,
            url_hash TEXT UNIQUE,
            stage TEXT DEFAULT 'fetched',
            first_seen_at TEXT
        )
        """
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    try:
        db.ensure_schema(conn)
        db.ensure_schema(conn)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(articles)")]
        assert columns.count("audio_attempts") == 1
        conn.execute(
            "INSERT INTO articles (url_hash, stage, first_seen_at) "
            "VALUES ('hash-audio', 'fetched', '2026-01-01T00:00:00+00:00')"
        )
        value = conn.execute(
            "SELECT audio_attempts FROM articles WHERE url_hash = 'hash-audio'"
        ).fetchone()[0]
        assert value == 0
    finally:
        conn.close()

