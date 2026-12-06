"""Daily digest: each item's summary voice note follows its text message."""

from __future__ import annotations

from bin import post_daily
from lib import telegram


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload
        self.status_code = 200

    def json(self):
        return self.payload


def _install_httpx(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        calls.append({"method": method, "url": url, **kwargs})
        return _FakeResponse(
            {"ok": True, "result": {"message_id": len(calls)}}
        )

    monkeypatch.setattr(telegram.httpx, "post", fake_post)
    return calls


def _setup(conn, add_source, add_theme, add_article, add_article_theme,
           window_point, monkeypatch, *, audio_summary, title="Manchete"):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    source = add_source(rank=5)
    theme = add_theme("T1")
    article_id = add_article(
        source,
        title,
        stage="shortlisted",
        score=1.0,
        first_seen_at=window_point,
        title_pt=title,
        audio_summary=audio_summary,
    )
    add_article_theme(article_id, theme, 1.0)
    return article_id


def test_voice_is_sent_after_text_for_item_with_audio(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch, tmp_path
):
    audio = tmp_path / "summary.ogg"
    audio.write_bytes(b"OggSsummary")
    _setup(
        conn, add_source, add_theme, add_article, add_article_theme,
        window_point, monkeypatch, audio_summary=str(audio),
    )
    calls = _install_httpx(monkeypatch)

    assert post_daily.main([]) == 0

    assert [call["method"] for call in calls] == ["sendMessage", "sendVoice"]
    voice = calls[1]
    assert voice["data"]["chat_id"] == "-100123"
    assert voice["data"]["caption"] == "🎙️ Resumo em áudio — Manchete"
    assert "voice" in voice["files"]


def test_missing_audio_is_skipped_silently(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch, tmp_path
):
    missing = tmp_path / "gone.ogg"
    _setup(
        conn, add_source, add_theme, add_article, add_article_theme,
        window_point, monkeypatch, audio_summary=str(missing),
    )
    calls = _install_httpx(monkeypatch)

    assert post_daily.main([]) == 0

    assert [call["method"] for call in calls] == ["sendMessage"]


def test_no_audio_summary_means_no_voice(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch
):
    _setup(
        conn, add_source, add_theme, add_article, add_article_theme,
        window_point, monkeypatch, audio_summary=None,
    )
    calls = _install_httpx(monkeypatch)

    assert post_daily.main([]) == 0
    assert [call["method"] for call in calls] == ["sendMessage"]


def test_voice_caption_is_trimmed_to_1024_chars():
    item = {"title_pt": "x" * 3000}

    caption = post_daily.voice_caption(item)

    assert len(caption) == 1024
    assert caption.startswith("🎙️ Resumo em áudio — ")


def test_voice_caption_falls_back_to_title():
    assert post_daily.voice_caption({"title": "Original"}) == (
        "🎙️ Resumo em áudio — Original"
    )


def test_voice_failure_does_not_abort_remaining_items(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch, tmp_path
):
    """A failed sendVoice must not stop the rest of the digest."""
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    source = add_source(rank=5)
    theme = add_theme("T1")
    audio = tmp_path / "summary.ogg"
    audio.write_bytes(b"OggSsummary")
    first = add_article(
        source, "Primeira", stage="processed", score=1.0,
        first_seen_at=window_point, title_pt="Primeira",
        audio_summary=str(audio),
    )
    second = add_article(
        source, "Segunda", stage="processed", score=0.9,
        first_seen_at=window_point, title_pt="Segunda",
    )
    add_article_theme(first, theme, 1.0)
    add_article_theme(second, theme, 1.0)

    calls = []

    def fake_post(url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        calls.append(method)
        if method == "sendVoice":
            raise telegram.TelegramError("voice failed", status_code=500)
        return _FakeResponse({"ok": True, "result": {"message_id": len(calls)}})

    monkeypatch.setattr(telegram.httpx, "post", fake_post)

    assert post_daily.main([]) == 0

    assert calls == ["sendMessage", "sendVoice", "sendMessage"]
    post = conn.execute("SELECT status FROM posts").fetchone()
    assert post["status"] == "sent"
