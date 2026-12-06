"""Weekly recap: window, selection, one-message formatting and idempotency."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bin import post_weekly
from lib import telegram
from lib.select import select_weekly, weekly_window
from lib.util import iso_utc


def _processed(add_article, add_article_theme, source_id, title, score, theme_id, when):
    article_id = add_article(
        source_id,
        title,
        stage="processed",
        score=score,
        first_seen_at=when,
        title_pt=f"PT {title}",
        summary_pt=f"Primeira frase de {title}. Segunda frase ignorada.",
    )
    add_article_theme(article_id, theme_id, 1.0)
    return article_id


def test_weekly_window_is_seven_days_ending_friday_18_sao_paulo():
    now = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)  # Friday 18:00 SP
    start, end, period = weekly_window(now)
    assert period == "2026-W49"
    assert start == "2026-11-27T21:00:00+00:00"
    assert end == "2026-12-04T21:00:00+00:00"


def test_select_weekly_only_processed_and_applies_caps(
    conn, add_source, add_theme, add_article, add_article_theme
):
    source_a = add_source(name="A", rank=5)
    source_b = add_source(name="B", rank=4)
    theme_1 = add_theme("T1")
    theme_2 = add_theme("T2")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))

    picked_ids = [
        _processed(add_article, add_article_theme, source_a, f"a{i}", 1.0 - i / 100, theme_1, when)
        for i in range(5)
    ]
    b_ids = [
        _processed(add_article, add_article_theme, source_b, f"b{i}", 0.5 - i / 100, theme_2, when)
        for i in range(2)
    ]
    add_article(source_a, "not processed", stage="shortlisted", score=9.0, first_seen_at=when)

    start, end, _period = weekly_window()
    picked = select_weekly(conn, start, end)
    ids = [item["id"] for item in picked]

    # source A contributes at most 3, source B fills the rest.
    assert len(ids) == 5
    assert sum(1 for i in ids if i in picked_ids) == 3
    assert all(i in ids for i in b_ids)
    per_source = {}
    per_theme = {}
    for item in picked:
        per_source[item["source_id"]] = per_source.get(item["source_id"], 0) + 1
        per_theme[item["theme_id"]] = per_theme.get(item["theme_id"], 0) + 1
    assert max(per_source.values()) <= 3
    assert max(per_theme.values()) <= 4


def test_build_message_has_header_and_item_shape():
    items = [
        {
            "title_pt": "Manchete",
            "summary_pt": "Primeira frase. Segunda frase.",
            "source_name": "Fonte",
            "theme_name": "Tema",
        }
    ]
    start = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)

    text = post_weekly.build_message(items, start, end)

    assert text.startswith("📰 Resumo da semana (27/11–04/12)")
    assert "1. Manchete" in text
    assert "Primeira frase." in text
    assert "Segunda frase." not in text
    assert "Fonte · Tema" in text
    assert len(text) <= 4096


def test_build_message_trims_summaries_to_4096():
    items = [
        {
            "title_pt": f"Manchete {i}",
            "summary_pt": ("frase longa " * 80) + ".",
            "source_name": "Fonte",
            "theme_name": "Tema",
        }
        for i in range(10)
    ]
    start = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)

    text = post_weekly.build_message(items, start, end)

    assert len(text) <= 4096
    assert "📰 Resumo da semana" in text
    assert all(f"Manchete {i}" in text for i in range(10))


def test_post_weekly_is_idempotent_and_sends_one_message(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")

    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    _processed(add_article, add_article_theme, source, "Primeira", 1.0, theme, when)
    _processed(add_article, add_article_theme, source, "Segunda", 0.9, theme, when)
    _processed(add_article, add_article_theme, source, "Terceira", 0.8, theme, when)

    sent = []
    monkeypatch.setattr(
        post_weekly.telegram,
        "send_message",
        lambda chat_id, text: sent.append((chat_id, text)) or "500",
    )

    assert post_weekly.main([]) == 0
    assert len(sent) == 1
    assert sent[0][0] == "-100123"
    assert "Resumo da semana" in sent[0][1]
    assert len(sent[0][1]) <= 4096

    # Same ISO week -> UNIQUE(kind, period) makes the second run a no-op.
    assert post_weekly.main([]) == 0
    assert len(sent) == 1

    post = conn.execute("SELECT * FROM posts WHERE kind = 'weekly'").fetchone()
    assert post["status"] == "sent"
    assert post["message_id"] == "500"
    assert post["period"].startswith("20")


def test_post_weekly_posts_what_exists_when_fewer_than_three(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    _processed(add_article, add_article_theme, source, "So uma", 1.0, theme, when)

    sent = []
    monkeypatch.setattr(
        post_weekly.telegram,
        "send_message",
        lambda chat_id, text: sent.append(text) or "501",
    )

    assert post_weekly.main([]) == 0
    assert len(sent) == 1
    assert "So uma" in sent[0]


def test_post_weekly_with_nothing_logs_and_does_not_claim(conn, monkeypatch, capsys):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")

    assert post_weekly.main([]) == 0
    assert "weekly: nothing to send" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0


def test_post_weekly_failure_deletes_claim_so_retry_works(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    _processed(add_article, add_article_theme, source, "Falha", 1.0, theme, when)

    calls = {"n": 0}

    def flaky(chat_id, text):
        calls["n"] += 1
        if calls["n"] == 1:
            raise telegram.TelegramError("boom")
        return "502"

    monkeypatch.setattr(post_weekly.telegram, "send_message", flaky)

    assert post_weekly.main([]) == 1
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0

    assert post_weekly.main([]) == 0
    post = conn.execute("SELECT * FROM posts WHERE kind = 'weekly'").fetchone()
    assert post["status"] == "sent"


def test_post_weekly_dry_run_prints_without_claiming(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.delenv("CN_CHANNEL_ID", raising=False)
    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    _processed(add_article, add_article_theme, source, "Preview", 1.0, theme, when)

    assert post_weekly.main(["--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "Resumo da semana" in output
    assert "Preview" in output
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
