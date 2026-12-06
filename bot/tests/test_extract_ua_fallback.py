"""Article downloads: User-Agent fallback and per-source persistence."""

from __future__ import annotations

import httpx
import pytest

from bin import download
from lib import extract
from lib.util import DEFAULT_USER_AGENT

BOT = "community-news-bot/0.1 (+compatible)"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("CN_USER_AGENT", raising=False)
    monkeypatch.setattr(extract.trafilatura, "extract", lambda html, **kw: html)


@pytest.fixture
def server(monkeypatch):
    """Mock ``httpx.get``: answer by User-Agent, record the agents sent."""

    class Server:
        allowed = {BOT}
        blocked_status = 403
        sent: list[str] = []

        def get(self, url, **kwargs):
            agent = kwargs["headers"]["User-Agent"]
            self.sent.append(agent)
            ok = agent in self.allowed
            return httpx.Response(
                200 if ok else self.blocked_status, text="body" if ok else ""
            )

    instance = Server()
    instance.sent = []
    monkeypatch.setattr(extract.httpx, "get", instance.get)
    return instance


@pytest.mark.parametrize("status", [403, 406, 429])
def test_blocked_download_retries_with_other_agent(server, status):
    server.blocked_status = status
    used = []

    body = extract.download("https://example.test/a", on_agent=used.append)

    assert body == "body"
    assert server.sent == [DEFAULT_USER_AGENT, BOT]
    assert used == [BOT]


def test_known_agent_is_tried_first_then_browser(server):
    server.allowed = {DEFAULT_USER_AGENT}

    assert extract.download("https://example.test/a", agent=BOT) == "body"
    assert server.sent == [BOT, DEFAULT_USER_AGENT]


@pytest.mark.parametrize("status, attempts", [(403, 2), (404, 1), (500, 1)])
def test_failure_retries_at_most_once_and_reports_no_agent(server, status, attempts):
    server.allowed = set()
    server.blocked_status = status
    used = []

    assert extract.download("https://example.test/a", on_agent=used.append) is None
    assert len(server.sent) == attempts
    assert used == []


def _agent(conn, source_id):
    return conn.execute(
        "SELECT user_agent FROM sources WHERE id = ?", (source_id,)
    ).fetchone()["user_agent"]


def _run(conn):
    return download.run(conn, classifier=lambda *a, **k: (0, 0.0))


def test_working_agent_is_persisted_and_reused(conn, add_source, add_article, server):
    source_id = add_source()
    add_article(source_id=source_id, stage="deduped")
    add_article(source_id=source_id, stage="deduped")

    assert _run(conn)["downloaded"] == 2
    assert server.sent == [DEFAULT_USER_AGENT, BOT, BOT]
    assert _agent(conn, source_id) == BOT


def test_stored_agent_is_cleared_when_browser_works(
    conn, add_source, add_article, server
):
    source_id = add_source()
    conn.execute("UPDATE sources SET user_agent = ? WHERE id = ?", (BOT, source_id))
    add_article(source_id=source_id, stage="deduped")
    server.allowed = {DEFAULT_USER_AGENT}

    _run(conn)

    assert server.sent == [BOT, DEFAULT_USER_AGENT]
    assert _agent(conn, source_id) is None
