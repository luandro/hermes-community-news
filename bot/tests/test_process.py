import math
import uuid
from datetime import datetime, timezone

from bin import process


def test_pipeline_prefilter_dedup_score_and_shortlist(
    conn, add_source, add_theme, add_article
):
    amazonia = add_theme("Amazonia", 1.5, ["amazonia", "desmatamento"])
    economy = add_theme("Economy", 1.2, ["inflacao"])
    high = add_source(name="High", rank=5)
    low = add_source(name="Low", rank=3)
    mid = add_source(name="Mid", rank=4)

    keeper = add_article(
        high, "Desmatamento na Amazonia cai 30% em novembro", summary="INPE"
    )
    duplicate = add_article(
        low, "Desmatamento na Amazonia cai 30% em novembro, diz INPE"
    )
    economy_article = add_article(
        mid, "Inflacao de alimentos desacelera em Manaus"
    )
    off_topic = add_article(mid, "Festival de culinaria local acontece no fim de semana")

    stats = process.run(conn, now=datetime.now(timezone.utc))

    stages = {
        row["id"]: row["stage"]
        for row in conn.execute("SELECT id, stage FROM articles")
    }
    assert stages[keeper] == "shortlisted"
    assert stages[duplicate] == "filtered"
    assert stages[economy_article] == "shortlisted"
    assert stages[off_topic] == "filtered"

    dup_row = conn.execute(
        "SELECT cluster_id FROM articles WHERE id = ?", (duplicate,)
    ).fetchone()
    assert dup_row["cluster_id"] == keeper

    scores = {
        row["id"]: row["score"]
        for row in conn.execute("SELECT id, score FROM articles")
    }
    assert scores[keeper] > scores[economy_article] > 0

    themes = {
        row["theme_id"]
        for row in conn.execute(
            "SELECT theme_id FROM article_themes WHERE article_id = ?", (keeper,)
        )
    }
    assert amazonia in themes

    assert stats["fetched"] == 4
    assert stats["filtered_prefilter"] == 1
    assert stats["deduped"] == 2
    assert stats["filtered_duplicate"] == 1
    assert stats["shortlisted"] == 2


def test_shortlist_is_capped_at_15(conn, add_source, add_theme, add_article):
    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    for _ in range(20):
        add_article(source, f"Desmatamento manchete {uuid.uuid4().hex}")

    process.run(conn)

    shortlisted = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE stage = 'shortlisted'"
    ).fetchone()[0]
    remaining = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE stage = 'deduped'"
    ).fetchone()[0]
    assert shortlisted == 15
    assert remaining == 5


def test_second_process_run_is_stable(conn, add_source, add_theme, add_article):
    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    add_article(source, "Desmatamento cai no Para")

    first = process.run(conn)
    second = process.run(conn)

    assert first["shortlisted"] == 1
    assert second["fetched"] == 0
    assert second["shortlisted"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM articles WHERE stage = 'shortlisted'"
    ).fetchone()[0] == 1


def test_region_amazon_tag_applies_1_5_boost(conn, add_source, add_theme, add_article):
    add_theme("Amazonia", 1.0, ["desmatamento"])
    source = add_source(rank=5)

    tagged = add_article(
        source, "Desmatamento cresce em Manaus", region_amazon=1, region_conf=0.9
    )
    untagged = add_article(
        source, "Desmatamento recua no Sul", region_amazon=0, region_conf=0.5
    )
    missing = add_article(source, "Desmatamento sem tag", region_amazon=None)

    process.run(conn)

    scores = {
        row["id"]: row["score"]
        for row in conn.execute("SELECT id, score FROM articles")
    }
    assert math.isclose(scores[tagged], scores[untagged] * 1.5, rel_tol=1e-9)
    assert math.isclose(scores[missing], scores[untagged], rel_tol=1e-9)


def test_score_rescores_shortlisted_articles_after_region_arrives(
    conn, add_source, add_theme, add_article
):
    add_theme("Amazonia", 1.0, ["desmatamento"])
    source = add_source(rank=5)
    article = add_article(
        source,
        "Desmatamento cresce em Manaus",
        stage="shortlisted",
        score=0.1,
        region_amazon=None,
    )

    process.run(conn)
    base = conn.execute(
        "SELECT score FROM articles WHERE id = ?", (article,)
    ).fetchone()[0]
    assert base != 0.1  # shortlisted rows were re-scored, not frozen

    conn.execute(
        "UPDATE articles SET region_amazon = 1, region_conf = 0.9 WHERE id = ?",
        (article,),
    )
    conn.commit()
    process.run(conn)

    boosted = conn.execute(
        "SELECT score FROM articles WHERE id = ?", (article,)
    ).fetchone()[0]
    assert math.isclose(boosted, base * 1.5, rel_tol=1e-4)


def test_shortlist_ranks_deduped_and_shortlisted_together_and_demotes(
    conn, add_source, add_article
):
    source = add_source(rank=5)
    old_ids = [
        add_article(source, f"Curta {i}", stage="shortlisted", score=0.5)
        for i in range(15)
    ]
    new_id = add_article(source, "Nova", stage="deduped", score=0.9)

    promoted = process._shortlist(conn)

    stages = {
        row["id"]: row["stage"]
        for row in conn.execute("SELECT id, stage FROM articles")
    }
    assert promoted == 1
    assert stages[new_id] == "shortlisted"
    assert sum(1 for article_id in old_ids if stages[article_id] == "shortlisted") == 14
    assert sum(1 for article_id in old_ids if stages[article_id] == "deduped") == 1
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM articles WHERE stage = 'shortlisted'"
        ).fetchone()[0]
        == 15
    )


def test_shortlisted_older_than_48h_expires(
    conn, add_source, add_theme, add_article
):
    from datetime import datetime, timedelta

    from lib.util import iso_utc

    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    old = add_article(
        source,
        "Desmatamento antigo",
        stage="shortlisted",
        score=0.9,
        first_seen_at=iso_utc(datetime.now(timezone.utc) - timedelta(hours=50)),
    )

    process.run(conn)

    row = conn.execute("SELECT stage FROM articles WHERE id = ?", (old,)).fetchone()
    assert row["stage"] == "expired"


def test_deduped_older_than_7_days_expires(conn, add_source, add_theme, add_article):
    from datetime import datetime, timedelta

    from lib.util import iso_utc

    add_theme("Amazonia", 1.5, ["desmatamento"])
    source = add_source(rank=5)
    old = add_article(
        source,
        "Desmatamento velho",
        stage="deduped",
        first_seen_at=iso_utc(datetime.now(timezone.utc) - timedelta(days=8)),
    )

    process.run(conn)

    row = conn.execute("SELECT stage FROM articles WHERE id = ?", (old,)).fetchone()
    assert row["stage"] == "expired"


def _external_write(db_file: str) -> None:
    """Write from a second connection; fails fast if the first holds the lock."""
    import sqlite3

    other = sqlite3.connect(db_file, timeout=0.05)
    try:
        other.execute("UPDATE sources SET rank = rank")
        other.commit()
    finally:
        other.close()


def test_process_commits_pending_writes_before_embedding(
    conn, add_source, add_theme, add_article, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    add_theme("Amazonia", 1.5, ["amazonia"])
    source = add_source(rank=5)
    add_article(source, "Nada relevante")  # prefiltered: pending UPDATE
    add_article(source, "Amazonia em chamas")  # needs an embedding

    def fake_embed(texts):
        _external_write(db_file)
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(process.embeddings, "embed", fake_embed)

    stats = process.run(conn)

    assert stats["fetched"] == 2
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM articles WHERE embedding IS NOT NULL"
        ).fetchone()[0]
        == 1
    )


def test_process_commits_pending_writes_before_the_dedup_judge(
    conn, add_source, add_theme, add_article, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    add_theme("Amazonia", 1.5, ["amazonia"])
    source = add_source(rank=5)
    keeper = add_article(
        source, "Amazonia queima", stage="deduped", cluster_id=1
    )
    conn.execute(
        "UPDATE articles SET embedding = ?, cluster_id = id WHERE id = ?",
        (process.embeddings.to_blob([1.0, 0.0, 0.0]), keeper),
    )
    conn.commit()
    add_article(source, "Amazonia queima forte")

    monkeypatch.setattr(
        process.embeddings, "embed", lambda texts: [[1.0, 0.0, 0.0] for _ in texts]
    )
    monkeypatch.setattr(process.embeddings, "cosine", lambda left, right: 0.8)

    def fake_judge(candidate, keeper_row):
        _external_write(db_file)
        return False

    monkeypatch.setattr(process, "_judge_same_story", fake_judge)

    stats = process.run(conn)

    assert stats["deduped"] == 1

