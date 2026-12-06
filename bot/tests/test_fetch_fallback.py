"""Per-source User-Agent fallback, Accept header and removed-source skipping."""

from __future__ import annotations

import logging
import sqlite3

import pytest

from bin import fetch
from lib import config, db
from lib.util import DEFAULT_USER_AGENT
from tests.test_fetch import FakeResponse

BOT = "community-news-bot/0.1 (+compatible)"
ACCEPT = "application/rss+xml, application/xml, text/xml, */*"


class UAClient:
    """Answers by User-Agent; records every request's headers."""

    def __init__(self, allowed, blocked_status=403):
        self.allowed = allowed
        self.blocked_status = blocked_status
        self.sent = []

    def get(self, url, **kwargs):
        self.sent.append(kwargs["headers"])
        if kwargs["headers"]["User-Agent"] in self.allowed:
            return FakeResponse()
        return FakeResponse(status_code=self.blocked_status, content=b"")

    def agents(self):
        return [headers["User-Agent"] for headers in self.sent]


@pytest.fixture(autouse=True)
def _no_ua_override(monkeypatch):
    monkeypatch.delenv("CN_USER_AGENT", raising=False)


def _row(conn, source_id):
    return dict(
        conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    )


def _fetch(conn, source_id, client):
    return fetch.fetch_source(conn, _row(conn, source_id), client=client)


def test_accept_header_is_sent(conn, add_source):
    client = UAClient({DEFAULT_USER_AGENT})
    _fetch(conn, add_source(), client)
    assert client.sent[0]["Accept"] == ACCEPT


@pytest.mark.parametrize("status", [403, 406, 429])
def test_blocked_browser_ua_retries_with_bot_and_persists(conn, add_source, status):
    source_id = add_source()
    client = UAClient({BOT}, blocked_status=status)

    assert _fetch(conn, source_id, client)["status"] == "ok"
    assert client.agents() == [DEFAULT_USER_AGENT, BOT]
    assert _row(conn, source_id)["user_agent"] == BOT

    client.sent.clear()
    _fetch(conn, source_id, client)
    assert client.agents() == [BOT]


def test_blocked_stored_bot_ua_falls_back_to_browser(conn, add_source):
    source_id = add_source()
    _fetch(conn, source_id, UAClient({BOT}))
    client = UAClient({DEFAULT_USER_AGENT})

    assert _fetch(conn, source_id, client)["status"] == "ok"
    assert client.agents() == [BOT, DEFAULT_USER_AGENT]
    assert _row(conn, source_id)["user_agent"] is None


def test_retries_only_once_and_persists_nothing(conn, add_source):
    source_id = add_source()
    client = UAClient(set())

    assert _fetch(conn, source_id, client)["status"] == "error"
    assert len(client.sent) == 2
    row = _row(conn, source_id)
    assert row["user_agent"] is None
    assert row["fail_streak"] == 1


def test_other_errors_are_not_retried(conn, add_source):
    client = UAClient(set(), blocked_status=404)
    _fetch(conn, add_source(), client)
    assert len(client.sent) == 1


def test_user_agent_column_added_to_old_database(tmp_path):
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE sources (id INTEGER PRIMARY KEY, name TEXT, url TEXT UNIQUE)")
    old.execute("INSERT INTO sources (name, url) VALUES ('a', 'u')")
    old.commit()
    old.close()

    db.connect(path).close()
    conn = db.connect(path)  # second run must be a no-op
    assert conn.execute("SELECT user_agent FROM sources").fetchone()[0] is None
    conn.close()


def test_fetch_all_skips_removed_and_stale_sources(conn, add_source, monkeypatch, caplog):
    add_source(name="Kept", url="https://example.test/new")
    add_source(name="Kept", url="https://example.test/old")  # URL since changed
    add_source(name="Removed", url="https://example.test/removed")
    add_source(name="Old name", url="https://example.test/renamed")
    monkeypatch.setattr(
        config,
        "load_sources",
        lambda: [
            {"name": "Kept", "url": "https://example.test/new"},
            {"name": "New name", "url": "https://example.test/renamed"},
        ],
    )
    client = UAClient({DEFAULT_USER_AGENT})

    with caplog.at_level(logging.INFO, logger="fetch"):
        results = fetch.fetch_all(conn, client=client)

    assert [result["name"] for result in results] == ["Kept"]
    assert "Removed: skipped" in caplog.text
    assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 4
