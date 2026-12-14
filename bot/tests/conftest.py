"""Shared pytest fixtures.  No network is used anywhere in the test suite."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
from datetime import timedelta

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Runtime paths are resolved at import; an ambient profile must not leak in.
os.environ.pop("HERMES_HOME", None)

from lib import db  # noqa: E402
from lib.select import daily_window  # noqa: E402
from lib.util import iso_utc, parse_iso  # noqa: E402


@pytest.fixture(autouse=True)
def _no_ambient_llm_key(monkeypatch):
    """Never let an ambient key or local Ollama turn a test into a network call."""
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.setenv("CN_EMBED_PROVIDER", "zai")


@pytest.fixture(autouse=True)
def _isolated_runtime(monkeypatch, tmp_path):
    """Keep tests away from the real quota state and the live gateway lock."""
    monkeypatch.setenv("CN_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CN_GATEWAY_LOCK", str(tmp_path / "no-gateway.lock"))
    monkeypatch.delenv("CN_TRUSTED_FORWARD", raising=False)


@pytest.fixture(autouse=True)
def _weekly_review_off(monkeypatch):
    """Default the weekly review gate OFF for tests, not for production.

    Production ships with ``CN_WEEKLY_REVIEW`` on: the recap is previewed to
    the maintainer DM and must pass the senior gate before the channel send.
    Tests that exercise the send machinery rather than the gate pin the old
    flow here; ``tests/test_weekly_review.py`` re-enables it explicitly.
    """
    monkeypatch.setenv("CN_WEEKLY_REVIEW", "0")
    monkeypatch.delenv("CN_MAINTAINER_DM_ID", raising=False)


class FakeResponse:
    """Minimal httpx.Response stand-in for the Telegram API."""

    def __init__(self, payload=None, status_code=200):
        self.payload = payload if payload is not None else {"ok": True, "result": {}}
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeTelegramClient:
    """Records Telegram calls and replays queued responses.

    ``responses`` items may be a :class:`FakeResponse`, a plain payload dict or
    an exception to raise.  When the queue is empty every call succeeds with a
    fresh ``message_id`` so multi-step flows do not need a response per call.
    """

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def post(self, url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, FakeResponse):
                return item
            return FakeResponse(item)
        return FakeResponse({"ok": True, "result": {"message_id": len(self.calls)}})

    def methods(self):
        return [call["method"] for call in self.calls]


@pytest.fixture
def fake_telegram_client():
    return FakeTelegramClient


@pytest.fixture
def conn(tmp_path):
    connection = db.connect(tmp_path / "news.sqlite")
    yield connection
    connection.close()


@pytest.fixture
def add_source(conn):
    counter = [0]

    def _add(name=None, url=None, rank=3, type_="rss", feedback_mult=1.0):
        counter[0] += 1
        name = name or f"Source {counter[0]}"
        url = url or f"https://example.test/{counter[0]}/feed.xml"
        cursor = conn.execute(
            """
            INSERT INTO sources (name, url, type, rank, feedback_mult)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, url, type_, rank, feedback_mult),
        )
        conn.commit()
        return cursor.lastrowid

    return _add


@pytest.fixture
def add_theme(conn):
    counter = [0]

    def _add(name=None, weight=1.0, keywords=None, feedback_mult=1.0):
        counter[0] += 1
        name = name or f"Theme {counter[0]}"
        keywords = keywords if keywords is not None else ["keyword"]
        cursor = conn.execute(
            """
            INSERT INTO themes (name, weight, keywords, feedback_mult)
            VALUES (?, ?, ?, ?)
            """,
            (name, weight, json.dumps(keywords), feedback_mult),
        )
        conn.commit()
        return cursor.lastrowid

    return _add


@pytest.fixture
def add_article(conn):
    counter = [0]

    def _add(
        source_id,
        title=None,
        *,
        summary="",
        stage="fetched",
        score=None,
        first_seen_at=None,
        published_at=None,
        url=None,
        lang="pt",
        cluster_id=None,
        has_full=1,
        purged_at=None,
        region_amazon=None,
        region_conf=None,
        body=None,
        body_lang=None,
        downloaded_at=None,
        title_pt=None,
        body_pt=None,
        summary_pt=None,
        audio_full=None,
        audio_summary=None,
        message_id=None,
        images=None,
    ):
        counter[0] += 1
        title = title or f"Article {counter[0]}"
        url = url or f"https://example.test/article/{counter[0]}"
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        first_seen_at = first_seen_at or iso_utc()
        cursor = conn.execute(
            """
            INSERT INTO articles
                (url_hash, url, source_id, title, summary, lang, published_at,
                 first_seen_at, cluster_id, score, stage, has_full, purged_at,
                 region_amazon, region_conf, body, body_lang, downloaded_at,
                 title_pt, body_pt, summary_pt, audio_full, audio_summary,
                 message_id, images)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                url_hash,
                url,
                source_id,
                title,
                summary,
                lang,
                published_at,
                first_seen_at,
                cluster_id,
                score,
                stage,
                has_full,
                purged_at,
                region_amazon,
                region_conf,
                body,
                body_lang,
                downloaded_at,
                title_pt,
                body_pt,
                summary_pt,
                audio_full,
                audio_summary,
                message_id,
                json.dumps(images) if images else None,
            ),
        )
        conn.commit()
        return cursor.lastrowid

    return _add


@pytest.fixture
def add_article_theme(conn):
    def _add(article_id, theme_id, match=1.0):
        conn.execute(
            "INSERT OR REPLACE INTO article_themes (article_id, theme_id, match) VALUES (?, ?, ?)",
            (article_id, theme_id, match),
        )
        conn.commit()

    return _add


@pytest.fixture
def window():
    return daily_window()


@pytest.fixture
def window_point(window):
    """A timestamp safely inside the current daily window."""
    start, _end, _period = window
    return iso_utc(parse_iso(start) + timedelta(hours=2))
