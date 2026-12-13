"""SQLite access for the community-news pipeline.

The database lives at ``db/news.sqlite`` under
``HERMES_HOME`` (else the repo) by default.  Set ``CN_DB_PATH`` to
point somewhere else (tests and demos use this).  Connections are opened in
WAL mode with foreign keys enabled, and the schema is created idempotently.

Schema notes
------------
* ``sources.rank`` is 1-5 where **5 is the most trusted**; the score formula
  uses ``rank / 5`` so a higher rank means a higher score.
* ``articles.summary`` is stored so the keyword prefilter can look at
  title + summary without re-fetching the feed.
* ``articles.stage`` moves through
  ``fetched -> deduped/filtered -> shortlisted -> processed``; stale
  ``shortlisted`` (48h) and ``deduped`` (7d) rows become ``expired``.
  Three unsuccessful accessibility attempts end in ``access_failed``; audio
  synthesis failures are counted separately in ``audio_attempts`` and at
  three the article stops being an accessibility candidate.  That cap only
  bites when ``MAX_AUDIO_ATTEMPTS < MAX_ACCESS_ATTEMPTS``:
  ``access_attempts`` is never reset, so it reaches three first today.
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
from typing import Any

from .util import runtime_root

DEFAULT_DB_PATH = runtime_root() / "db" / "news.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id            INTEGER PRIMARY KEY,
    name          TEXT,
    url           TEXT UNIQUE,
    type          TEXT DEFAULT 'rss',
    rank          INT CHECK (rank BETWEEN 1 AND 5),
    feedback_mult REAL DEFAULT 1.0,
    fail_streak   INT DEFAULT 0,
    last_ok_at    TEXT,
    etag          TEXT,
    last_modified TEXT,
    user_agent    TEXT,              -- UA that last worked; NULL = default
    active        INT DEFAULT 1      -- 0 = dropped from sources.yaml (seed --prune)
);

CREATE TABLE IF NOT EXISTS gnews_links (
    gnews_id    TEXT PRIMARY KEY,
    url         TEXT,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS themes (
    id            INTEGER PRIMARY KEY,
    name          TEXT UNIQUE,
    weight        REAL,
    keywords      TEXT,              -- JSON list of strings
    feedback_mult REAL DEFAULT 1.0
);

CREATE TABLE IF NOT EXISTS articles (
    id            INTEGER PRIMARY KEY,
    url_hash      TEXT UNIQUE,
    url           TEXT,
    source_id     INTEGER REFERENCES sources(id),
    title         TEXT,
    summary       TEXT,
    lang          TEXT,
    body          TEXT,
    body_lang     TEXT,
    downloaded_at TEXT,
    published_at  TEXT,
    first_seen_at TEXT,
    cluster_id    INT,
    region_amazon INT,
    region_conf   REAL,
    score         REAL,
    stage         TEXT DEFAULT 'fetched',
    title_pt      TEXT,
    body_pt       TEXT,
    summary_pt    TEXT,
    image_captions TEXT,             -- JSON list of caption strings
    images        TEXT,              -- JSON list of image URLs
    audio_full    TEXT,              -- path to full-article audio
    audio_summary TEXT,              -- path to summary audio
    processed_at  TEXT,
    has_full      INT DEFAULT 1,
    download_attempts INT DEFAULT 0,
    access_attempts INT DEFAULT 0,
    audio_attempts  INT DEFAULT 0,
    purged_at     TEXT,
    posted_at     TEXT,              -- set per item after its daily send succeeds
    embedding     BLOB               -- float32 vector for cross-source dedup
);

CREATE TABLE IF NOT EXISTS article_themes (
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    theme_id   INTEGER NOT NULL REFERENCES themes(id) ON DELETE CASCADE,
    match      REAL,
    PRIMARY KEY (article_id, theme_id)
);

CREATE TABLE IF NOT EXISTS reactions (
    id          INTEGER PRIMARY KEY,
    message_id  TEXT,
    chat_id     TEXT,
    emoji       TEXT,
    count       INT,
    captured_at TEXT,
    UNIQUE (chat_id, message_id, emoji)
);

CREATE TABLE IF NOT EXISTS feedback_weights (
    kind        TEXT,                 -- source | theme
    id          INTEGER,
    mult        REAL,
    computed_at TEXT,
    PRIMARY KEY (kind, id)
);

CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY,
    kind       TEXT,                 -- daily | weekly
    period     TEXT,                 -- YYYY-MM-DD or ISO week
    chat_id    TEXT,
    message_id TEXT,
    status     TEXT,                 -- sending | sent | failed
    sent_at    TEXT,
    selection  TEXT,                 -- JSON array of article ids (weekly recap)
    UNIQUE (kind, period)
);

CREATE INDEX IF NOT EXISTS idx_articles_stage ON articles(stage);
CREATE INDEX IF NOT EXISTS idx_articles_first_seen ON articles(first_seen_at);
"""


def default_path() -> pathlib.Path:
    """Database path, honouring ``CN_DB_PATH`` for tests and demos."""
    override = os.environ.get("CN_DB_PATH")
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_DB_PATH


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """Open (and initialise) the news database."""
    db_path = pathlib.Path(path) if path is not None else default_path()
    if str(db_path) != ":memory:":
        db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create tables and indexes if they do not exist."""
    ensure_schema(conn)


ARTICLE_COLUMN_MIGRATIONS = {
    "body": "TEXT",
    "body_lang": "TEXT",
    "downloaded_at": "TEXT",
    "embedding": "BLOB",
    "title_pt": "TEXT",
    "body_pt": "TEXT",
    "summary_pt": "TEXT",
    "image_captions": "TEXT",
    "images": "TEXT",
    "audio_full": "TEXT",
    "audio_summary": "TEXT",
    "processed_at": "TEXT",
    "message_id": "TEXT",
    "posted_at": "TEXT",
    "download_attempts": "INT DEFAULT 0",
    "access_attempts": "INT DEFAULT 0",
    "audio_attempts": "INT DEFAULT 0",
}


def _migrate_reactions(conn: sqlite3.Connection) -> None:
    """Rebuild a legacy ``reactions`` table keeping the latest row per key."""

    def is_current() -> bool:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'reactions'"
        ).fetchone()[0]
        return "chat_id, message_id, emoji" in sql

    if is_current():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not is_current():  # another process may have migrated meanwhile
            conn.execute(
                """
                CREATE TABLE reactions_v2 (
                    id          INTEGER PRIMARY KEY,
                    message_id  TEXT,
                    chat_id     TEXT,
                    emoji       TEXT,
                    count       INT,
                    captured_at TEXT,
                    UNIQUE (chat_id, message_id, emoji)
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO reactions_v2
                    (message_id, chat_id, emoji, count, captured_at)
                SELECT message_id, chat_id, emoji, count, captured_at
                FROM reactions ORDER BY captured_at, id
                """
            )
            conn.execute("DROP TABLE reactions")
            conn.execute("ALTER TABLE reactions_v2 RENAME TO reactions")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the schema and add newer columns to an existing database.

    ``CREATE TABLE IF NOT EXISTS`` does not add columns to a table created by
    an older release, so each migration is checked against ``PRAGMA
    table_info`` first.  Safe to run on every connection.
    """
    conn.executescript(SCHEMA)
    existing = {row[1] for row in conn.execute("PRAGMA table_info(articles)")}
    for column, declaration in ARTICLE_COLUMN_MIGRATIONS.items():
        if column not in existing:
            conn.execute(
                f"ALTER TABLE articles ADD COLUMN {column} {declaration}"
            )
    source_columns = {row[1] for row in conn.execute("PRAGMA table_info(sources)")}
    if "user_agent" not in source_columns:
        conn.execute("ALTER TABLE sources ADD COLUMN user_agent TEXT")
    if "active" not in source_columns:
        conn.execute("ALTER TABLE sources ADD COLUMN active INT DEFAULT 1")
    posts_columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
    if "selection" not in posts_columns:
        conn.execute("ALTER TABLE posts ADD COLUMN selection TEXT")
    _migrate_reactions(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_articles_message_id "
        "ON articles(message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reactions_message_id "
        "ON reactions(message_id)"
    )
    conn.commit()


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {row["name"] for row in rows}


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


# Convenience alias used by scripts.
get_db = connect
