import math
from datetime import datetime, timedelta, timezone

from bin import process
from lib.scoring import compute_score, recency
from lib.util import iso_utc


def test_recency_is_one_at_zero_hours():
    assert recency(0) == 1.0


def test_recency_uses_36_hour_tau():
    assert math.isclose(recency(36), math.exp(-1), rel_tol=1e-12)
    assert math.isclose(recency(72), math.exp(-2), rel_tol=1e-12)


def test_compute_score_exact():
    score = compute_score(
        rank=5,
        theme_weight=2.0,
        theme_match=1.0,
        region=0.0,
        source_mult=1.5,
        theme_mult=1.1,
        age_hours=0.0,
    )
    assert math.isclose(score, 1.0 * 2.0 * 1.0 * 1.0 * 1.5 * 1.1, rel_tol=1e-12)


def test_compute_score_region_factor():
    base = compute_score(4, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0)
    boosted = compute_score(4, 1.0, 1.0, 1.0, 1.0, 1.0, 0.0)
    assert math.isclose(boosted, base * 1.5, rel_tol=1e-12)


def test_compute_score_rank_and_age_decay():
    young = compute_score(5, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0)
    old = compute_score(5, 1.0, 1.0, 0.0, 1.0, 1.0, 36.0)
    assert math.isclose(old, young * math.exp(-1), rel_tol=1e-12)
    low_rank = compute_score(1, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0)
    assert math.isclose(low_rank, young / 5.0, rel_tol=1e-12)


def test_process_scores_by_published_at_not_first_seen_at(
    conn, add_source, add_theme, add_article
):
    """An archive item with an old published_at must decay, not score as fresh."""
    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    now = datetime.now(timezone.utc)

    stale = add_article(
        source,
        "Desmatamento antigo recuperado do arquivo",
        published_at="2023-06-01T12:00:00+00:00",
    )
    fresh = add_article(
        source,
        "Desmatamento novo recorde em novembro",
        published_at=iso_utc(now - timedelta(hours=1)),
    )

    process.run(conn, now=now)

    scores = {
        row["id"]: row["score"]
        for row in conn.execute("SELECT id, score FROM articles")
    }
    assert scores[fresh] > scores[stale]
    # Three years old means essentially zero recency, far below a 1h-old item.
    assert scores[stale] < scores[fresh] * 1e-6


def test_process_falls_back_to_first_seen_at_without_published_at(
    conn, add_source, add_theme, add_article
):
    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    now = datetime.now(timezone.utc)

    no_published = add_article(
        source,
        "Desmatamento sem data de publicacao no feed",
        first_seen_at=iso_utc(now - timedelta(hours=1)),
    )
    stale_seen = add_article(
        source,
        "Desmatamento visto ha muito tempo sem publicacao",
        first_seen_at=iso_utc(now - timedelta(days=30)),
    )

    process.run(conn, now=now)

    scores = {
        row["id"]: row["score"]
        for row in conn.execute("SELECT id, score FROM articles")
    }
    assert scores[no_published] > scores[stale_seen]
