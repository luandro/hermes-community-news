"""Stalled LLM / vision / TTS requests must never block a batch or the post."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

from bin import accessibility, post_daily
from lib import accessibility as core
from lib import llm, tts, vision

MESSAGES = [{"role": "user", "content": "hi"}]


class Response:
    status_code = 200
    text = "ok"

    def json(self):
        return {"choices": [{"message": {"content": "ok"}}]}


class Client:
    """Raise ``failures`` read timeouts, then answer."""

    def __init__(self, failures=0):
        self.failures = failures
        self.timeouts = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.timeouts.append(timeout)
        if len(self.timeouts) <= self.failures:
            raise httpx.ReadTimeout("stalled")
        return Response()


class StalledClient:
    """Never answers: stands in for a server trickling bytes forever."""

    def __init__(self):
        self.release = threading.Event()

    def post(self, url, headers=None, json=None, timeout=None):
        self.release.wait(5)
        return Response()


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(llm, "time", SimpleNamespace(sleep=calls.append), raising=False)
    return calls


def _assert_explicit(timeout):
    assert isinstance(timeout, httpx.Timeout)
    assert (timeout.connect, timeout.read) == (10.0, 120.0)


def test_llm_uses_explicit_timeouts(sleeps):
    client = Client()
    llm.chat(MESSAGES, client=client)
    _assert_explicit(client.timeouts[0])


def test_llm_retries_timeouts_with_backoff(sleeps):
    client = Client(failures=2)
    assert llm.chat(MESSAGES, client=client) == "ok"
    assert sleeps == [5.0, 5.0]


def test_llm_raises_timeout_after_two_retries(sleeps):
    client = Client(failures=3)
    with pytest.raises(TimeoutError) as info:
        llm.chat(MESSAGES, client=client)
    assert isinstance(info.value, llm.LLMError)
    assert len(client.timeouts) == 3


def test_llm_total_deadline_stops_a_stalled_request(sleeps, monkeypatch):
    monkeypatch.setattr(llm, "DEADLINE_SECONDS", 0.05, raising=False)
    client = StalledClient()
    try:
        with pytest.raises(TimeoutError):
            llm.chat(MESSAGES, client=client)
    finally:
        client.release.set()


def test_vision_uses_explicit_timeouts(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    client = Client()
    vision.caption_images({"images": ["https://example.test/a.jpg"]}, client=client)
    _assert_explicit(client.timeouts[0])


def test_vision_total_deadline_stops_a_stalled_request(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(vision, "DEADLINE_SECONDS", 0.05, raising=False)
    vision.reset_log_once()
    client = StalledClient()
    try:
        article = {"images": ["https://example.test/a.jpg"]}
        assert vision.caption_images(article, client=client) is None
    finally:
        client.release.set()


def test_tts_passes_timeouts_to_edge_tts(monkeypatch, tmp_path):
    seen = {}

    class Communicate:
        def __init__(self, text, voice, **kwargs):
            seen.update(kwargs)

        async def save(self, path):
            open(path, "wb").write(b"mp3")

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=Communicate))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    assert tts.synthesize("Olá.", tmp_path / "a.ogg")
    assert seen == {"connect_timeout": 10, "receive_timeout": 120}


def test_tts_total_deadline_stops_a_stalled_stream(monkeypatch, tmp_path):
    finished = []

    class Communicate:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            await asyncio.sleep(1)
            open(path, "wb").write(b"mp3")
            finished.append(True)

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=Communicate))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    monkeypatch.setattr(tts, "DEADLINE_SECONDS", 0.05, raising=False)
    assert tts.synthesize("Olá.", tmp_path / "a.ogg") is None
    assert not finished


def _two_articles(add_source, add_article):
    source = add_source()
    return [
        add_article(source, title, stage="shortlisted", body="Body.", body_lang="en")
        for title in ("First story", "Second story")
    ]


@pytest.mark.parametrize("error", [TimeoutError("slow"), httpx.ReadTimeout("slow")])
def test_batch_continues_after_a_timeout(conn, add_source, add_article, monkeypatch, error):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    first, second = _two_articles(add_source, add_article)
    seen = []

    def translate(text, target="pt-BR"):
        seen.append(text)
        if text == "First story":
            raise error
        return "PT"

    stats = core.run(
        conn,
        translate=translate,
        simplify=lambda text: "Resumo.",
        caption=lambda article: None,
        synthesize=lambda text, path: str(path),
    )
    assert stats == {"processed": 1, "candidates": 2, "failed": 1}
    row = conn.execute("SELECT * FROM articles WHERE id = ?", (first,)).fetchone()
    assert (row["stage"], row["title_pt"], row["processed_at"]) == ("shortlisted", None, None)
    assert accessibility.run is core.run


def test_post_daily_continues_after_an_article_error(conn, monkeypatch):
    seen = []

    def process(conn, article_id, lock_wait=None):
        seen.append(article_id)
        if article_id == 1:
            raise llm.LLMError("bad reply")

    monkeypatch.setattr(post_daily.accessibility, "process_article", process)
    post_daily._ensure_accessible(conn, [{"id": 1}, {"id": 2}])
    assert seen == [1, 2]
