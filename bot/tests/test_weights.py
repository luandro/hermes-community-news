"""Feedback weight formula, clamping, attribution window and process wiring."""

from __future__ import annotations

import math

import pytest
from datetime import datetime, timedelta, timezone

from bin import process, recompute_weights
from lib import weights
from lib.scoring import compute_score
from lib.util import iso_utc


def test_multiplier_formula_and_clamping():
    assert math.isclose(weights.multiplier(0), 1.0, rel_tol=1e-12)
    assert math.isclose(weights.multiplier(10), 1 + 0.1 * math.log(11), rel_tol=1e-12)
    assert weights.multiplier(10**9) == 1.3
    assert weights.clamp(0.1) == 0.7
    assert weights.clamp(5.0) == 1.3


@pytest.fixture(autouse=True)
def _channel(monkeypatch):
    monkeypatch.setenv("CN_CHANNEL_ID", "-1001")


def _react(conn, message_id, count, when=None):
    conn.execute(
        "INSERT INTO reactions (message_id, chat_id, emoji, count, captured_at) "
        "VALUES (?, '-1001', '👍', ?, ?)",
        (message_id, count, when or iso_utc()),
    )
    conn.commit()


def test_recompute_attribution_per_source_and_theme(
    conn, add_source, add_theme, add_article, add_article_theme
):
    source_a = add_source("A", rank=5)
    source_b = add_source("B", rank=3)
    theme_a = add_theme("TA")
    theme_b = add_theme("TB")

    article = add_article(source_a, "Noticia", stage="processed")
    add_article_theme(article, theme_a, 1.0)
    conn.execute("UPDATE articles SET message_id = 'm1' WHERE id = ?", (article,))
    conn.commit()
    _react(conn, "m1", 10)

    stats = recompute_weights.recompute(conn)
    assert stats == {"sources": 2, "themes": 2}

    stored = {
        (row["kind"], row["id"]): row["mult"]
        for row in conn.execute("SELECT kind, id, mult FROM feedback_weights")
    }
    expected = 1 + 0.1 * math.log(11)
    assert math.isclose(stored[("source", source_a)], expected, rel_tol=1e-12)
    assert stored[("source", source_b)] == 1.0
    assert math.isclose(stored[("theme", theme_a)], expected, rel_tol=1e-12)
    assert stored[("theme", theme_b)] == 1.0


def test_recompute_ignores_reactions_older_than_30_days(
    conn, add_source, add_theme, add_article, add_article_theme
):
    source = add_source(rank=5)
    theme = add_theme("TA")
    article = add_article(source, "Noticia", stage="processed")
    add_article_theme(article, theme, 1.0)
    conn.execute("UPDATE articles SET message_id = 'old' WHERE id = ?", (article,))
    conn.commit()
    _react(conn, "old", 1000, when=iso_utc(datetime.now(timezone.utc) - timedelta(days=31)))

    recompute_weights.recompute(conn)

    stored = {
        (row["kind"], row["id"]): row["mult"]
        for row in conn.execute("SELECT kind, id, mult FROM feedback_weights")
    }
    assert stored[("source", source)] == 1.0
    assert stored[("theme", theme)] == 1.0


def test_recompute_clamps_high_attribution(
    conn, add_source, add_theme, add_article, add_article_theme
):
    source = add_source(rank=5)
    theme = add_theme("TA")
    article = add_article(source, "Noticia", stage="processed")
    add_article_theme(article, theme, 1.0)
    conn.execute("UPDATE articles SET message_id = 'hot' WHERE id = ?", (article,))
    conn.commit()
    _react(conn, "hot", 10**9)

    recompute_weights.recompute(conn)
    stored = {
        (row["kind"], row["id"]): row["mult"]
        for row in conn.execute("SELECT kind, id, mult FROM feedback_weights")
    }
    assert stored[("source", source)] == 1.3
    assert stored[("theme", theme)] == 1.3


def test_main_logs_one_summary_line(conn, monkeypatch, capsys):
    monkeypatch.setenv(
        "CN_DB_PATH", conn.execute("PRAGMA database_list").fetchone()["file"]
    )
    assert recompute_weights.main([]) == 0
    captured = capsys.readouterr()
    assert "weights:" in captured.out
    assert "sources" in captured.out and "themes" in captured.out


def test_process_reads_feedback_weights_with_column_fallback(
    conn, add_source, add_theme, add_article
):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    theme = add_theme("Amazonia", 1.0, ["desmatamento"], feedback_mult=1.0)
    source = add_source(rank=5, feedback_mult=1.0)
    add_article(
        source,
        "Desmatamento cai no Para",
        published_at=iso_utc(now),
    )

    conn.execute(
        "INSERT INTO feedback_weights (kind, id, mult, computed_at) VALUES (?, ?, ?, ?)",
        ("source", source, 1.2, iso_utc(now)),
    )
    conn.execute(
        "INSERT INTO feedback_weights (kind, id, mult, computed_at) VALUES (?, ?, ?, ?)",
        ("theme", theme, 0.8, iso_utc(now)),
    )
    conn.commit()

    process.run(conn, now=now)

    row = conn.execute("SELECT score FROM articles").fetchone()
    expected = compute_score(5, 1.0, 0.5, 0.0, 1.2, 0.8, 0.0)
    assert math.isclose(row["score"], expected, rel_tol=1e-9)


def test_process_falls_back_to_legacy_columns(
    conn, add_source, add_theme, add_article
):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    add_theme("Amazonia", 1.0, ["desmatamento"], feedback_mult=1.1)
    source = add_source(rank=5, feedback_mult=1.2)
    add_article(
        source, "Desmatamento cai no Para", published_at=iso_utc(now)
    )

    process.run(conn, now=now)

    row = conn.execute("SELECT score FROM articles").fetchone()
    expected = compute_score(5, 1.0, 0.5, 0.0, 1.2, 1.1, 0.0)
    assert math.isclose(row["score"], expected, rel_tol=1e-9)
