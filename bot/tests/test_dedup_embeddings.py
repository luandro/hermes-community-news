"""Dedup behaviour driven by embeddings (embed and LLM calls are mocked)."""

from __future__ import annotations

import logging
import math

import pytest

from bin import process
from lib import embed as embed_mod
from lib.textutil import normalize_title

KEEPER_TITLE = "Desmatamento na Amazonia cai 30 por cento em outubro"
OTHER_TITLE = "Infraestrutura rodoviaria recebe investimento federal"
SIMILAR_TITLE = "Desmatamento na Amazonia cai 30 por cento em outubro, diz INPE"


def unit(cos_value: float) -> list[float]:
    """A 2-D unit vector whose cosine with ``[1, 0]`` is ``cos_value``."""
    return [cos_value, math.sqrt(max(0.0, 1.0 - cos_value * cos_value))]


def store_embedding(conn, article_id, vector):
    conn.execute(
        "UPDATE articles SET embedding = ? WHERE id = ?",
        (embed_mod.to_blob(vector), article_id),
    )
    conn.commit()


def fake_embed(vectors):
    """Return a fake ``embed`` that yields ``vectors`` in call order."""
    calls: list[list[str]] = []
    queue = list(vectors)

    def _fake(texts):
        calls.append(list(texts))
        return [queue.pop(0) for _ in texts]

    _fake.calls = calls
    return _fake


def make_judge(verdict=None, error=None):
    calls = []

    def _judge(messages, schema=None, **kwargs):
        calls.append(messages)
        if error is not None:
            raise error
        return {"same_story": verdict}

    _judge.calls = calls
    return _judge


def setup_theme(add_theme):
    return add_theme(
        "Amazonia", 1.5, ["desmatamento", "infraestrutura"]
    )


def test_embedding_similarity_above_threshold_marks_duplicate(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    high = add_source(name="High", rank=5)
    low = add_source(name="Low", rank=2)

    keeper = add_article(high, KEEPER_TITLE, stage="deduped")
    store_embedding(conn, keeper, [1.0, 0.0])
    candidate = add_article(low, OTHER_TITLE)

    embedder = fake_embed([unit(0.95)])
    monkeypatch.setattr(process.embeddings, "embed", embedder)

    stats = process.run(conn)

    assert stats["filtered_duplicate"] == 1
    row = conn.execute(
        "SELECT stage, cluster_id FROM articles WHERE id = ?", (candidate,)
    ).fetchone()
    assert row["stage"] == "filtered"
    assert row["cluster_id"] == keeper
    # The cached keeper embedding is never recomputed.
    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 1


@pytest.mark.parametrize(
    "cos_value,verdict,expect_duplicate,expect_judge",
    [
        (0.88, None, True, False),
        (0.879, True, True, True),
        (0.75, False, False, True),
        (0.749, None, False, False),
    ],
)
def test_embedding_threshold_boundaries(
    conn,
    add_source,
    add_theme,
    add_article,
    monkeypatch,
    cos_value,
    verdict,
    expect_duplicate,
    expect_judge,
):
    setup_theme(add_theme)
    high = add_source(name="High", rank=5)
    low = add_source(name="Low", rank=2)

    keeper = add_article(high, KEEPER_TITLE, stage="deduped")
    store_embedding(conn, keeper, [1.0, 0.0])
    candidate = add_article(low, OTHER_TITLE)

    monkeypatch.setattr(
        process.embeddings, "embed", fake_embed([unit(0.5)])
    )
    monkeypatch.setattr(
        process.embeddings, "cosine", lambda left, right: cos_value
    )
    judge = make_judge(verdict=verdict)
    monkeypatch.setattr(process.llm, "chat", judge)

    process.run(conn)

    row = conn.execute(
        "SELECT stage, cluster_id FROM articles WHERE id = ?", (candidate,)
    ).fetchone()
    if expect_duplicate:
        assert row["stage"] == "filtered"
        assert row["cluster_id"] == keeper
    else:
        assert row["stage"] != "filtered"
        assert row["cluster_id"] == candidate
    assert len(judge.calls) == (1 if expect_judge else 0)


def test_judge_receives_both_titles(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    store_embedding(conn, keeper, [1.0, 0.0])
    add_article(source, OTHER_TITLE)

    monkeypatch.setattr(process.embeddings, "embed", fake_embed([unit(0.5)]))
    monkeypatch.setattr(process.embeddings, "cosine", lambda left, right: 0.8)
    judge = make_judge(verdict=True)
    monkeypatch.setattr(process.llm, "chat", judge)

    process.run(conn)

    assert len(judge.calls) == 1
    transcript = "\n".join(message["content"] for message in judge.calls[0])
    assert KEEPER_TITLE in transcript
    assert OTHER_TITLE in transcript


@pytest.mark.parametrize(
    "cos_value,expect_duplicate", [(0.85, True), (0.78, False)]
)
def test_judge_error_falls_back_to_082_similarity(
    conn,
    add_source,
    add_theme,
    add_article,
    monkeypatch,
    cos_value,
    expect_duplicate,
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    store_embedding(conn, keeper, [1.0, 0.0])
    candidate = add_article(source, OTHER_TITLE)

    monkeypatch.setattr(process.embeddings, "embed", fake_embed([unit(0.5)]))
    monkeypatch.setattr(
        process.embeddings, "cosine", lambda left, right: cos_value
    )
    monkeypatch.setattr(
        process.llm, "chat", make_judge(error=RuntimeError("judge down"))
    )

    process.run(conn)

    row = conn.execute(
        "SELECT stage FROM articles WHERE id = ?", (candidate,)
    ).fetchone()
    assert (row["stage"] == "filtered") is expect_duplicate


def test_below_review_band_falls_back_to_title_similarity(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    store_embedding(conn, keeper, [1.0, 0.0])
    candidate = add_article(source, KEEPER_TITLE)

    monkeypatch.setattr(process.embeddings, "embed", fake_embed([unit(0.5)]))
    monkeypatch.setattr(process.embeddings, "cosine", lambda left, right: 0.5)
    judge = make_judge(verdict=True)
    monkeypatch.setattr(process.llm, "chat", judge)

    process.run(conn)

    row = conn.execute(
        "SELECT stage, cluster_id FROM articles WHERE id = ?", (candidate,)
    ).fetchone()
    assert row["stage"] == "filtered"
    assert row["cluster_id"] == keeper
    assert judge.calls == []


def test_provider_chain_falls_back_to_title_when_ollama_and_zai_fail(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    candidate = add_article(source, SIMILAR_TITLE)

    class FakeResponse:
        def __init__(self, payload, status_code=200):
            self.status_code = status_code
            self.text = str(payload)
            self._payload = payload

        def json(self):
            return self._payload

    monkeypatch.setenv("CN_EMBED_PROVIDER", "auto")
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    calls: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if url.endswith("/api/embed"):
            raise RuntimeError("ollama refused")
        return FakeResponse(
            {"error": {"code": "1211", "message": "Unknown Model"}},
            status_code=400,
        )

    monkeypatch.setattr(embed_mod.httpx, "post", fake_post)

    process.run(conn)

    row = conn.execute(
        "SELECT stage, cluster_id, embedding FROM articles WHERE id = ?",
        (candidate,),
    ).fetchone()
    assert row["stage"] == "filtered"
    assert row["cluster_id"] == keeper
    assert row["embedding"] is None
    # Ollama is retried once; Z.AI's 1211 is skipped without a retry.
    assert sum(url.endswith("/api/embed") for url in calls) == 2
    assert sum(url.endswith("/embeddings") for url in calls) == 1


def test_missing_embeddings_use_title_similarity(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    candidate = add_article(source, SIMILAR_TITLE)

    # No key and no mock: the real embed() must raise without network access.
    monkeypatch.delenv("ZAI_API_KEY", raising=False)

    process.run(conn)

    row = conn.execute(
        "SELECT stage, cluster_id, embedding FROM articles WHERE id = ?",
        (candidate,),
    ).fetchone()
    assert row["stage"] == "filtered"
    assert row["cluster_id"] == keeper
    assert row["embedding"] is None


def test_embedding_is_stored_as_float32_blob(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    article = add_article(source, KEEPER_TITLE)

    vector = [0.25, -0.5, 1.0, 0.125]
    monkeypatch.setattr(process.embeddings, "embed", fake_embed([vector]))

    process.run(conn)

    row = conn.execute(
        "SELECT embedding FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert row["embedding"] is not None
    restored = embed_mod.from_blob(row["embedding"])
    assert restored is not None
    assert len(restored) == len(vector)
    for expected, actual in zip(vector, restored):
        assert math.isclose(expected, actual, rel_tol=1e-6)


def test_existing_articles_without_embeddings_are_backfilled(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    keeper = add_article(source, KEEPER_TITLE, stage="deduped")
    candidate = add_article(source, OTHER_TITLE)

    embedder = fake_embed([[1.0, 0.0], unit(0.95)])
    monkeypatch.setattr(process.embeddings, "embed", embedder)

    process.run(conn)

    assert len(embedder.calls) == 1
    assert len(embedder.calls[0]) == 2
    stored = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE embedding IS NOT NULL"
    ).fetchone()[0]
    assert stored == 2
    row = conn.execute(
        "SELECT stage, cluster_id FROM articles WHERE id = ?", (candidate,)
    ).fetchone()
    assert row["stage"] == "filtered"
    assert row["cluster_id"] == keeper


def test_second_run_does_not_reembed_cached_articles(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)

    calls: list[list[str]] = []
    counter = [0]

    def embedder(texts):
        calls.append(list(texts))
        vectors = []
        for _ in texts:
            index = counter[0]
            counter[0] += 1
            vector = [0.0] * 16
            vector[index % 16] = 1.0
            vectors.append(vector)
        return vectors

    monkeypatch.setattr(process.embeddings, "embed", embedder)

    first = add_article(source, "Desmatamento no Para avanca")
    second = add_article(source, "Desmatamento no Sul recua")
    process.run(conn)

    assert len(calls) == 1
    assert len(calls[0]) == 2

    third = add_article(source, "Desmatamento em Manaus cresce")
    process.run(conn)

    assert len(calls) == 2
    assert len(calls[1]) == 1
    assert normalize_title("Desmatamento em Manaus cresce") in calls[1][0]

    cached = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE embedding IS NOT NULL"
    ).fetchone()[0]
    assert cached == 3
    assert first != second != third


def test_no_key_logs_embedding_fallback_once(
    conn, add_source, add_theme, add_article, monkeypatch, caplog
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    add_article(source, "Desmatamento no Para avanca")
    add_article(source, "Desmatamento no Sul recua")
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    caplog.set_level(logging.INFO, logger="process")

    process.run(conn)

    messages = [record.message for record in caplog.records if record.name == "process"]
    assert sum("embedding" in message for message in messages) == 1


def test_embedding_input_prefers_body_over_summary(
    conn, add_source, add_theme, add_article, monkeypatch
):
    setup_theme(add_theme)
    source = add_source(rank=5)
    add_article(
        source,
        "Desmatamento no Para avanca",
        summary="resumo curto",
        body="corpo completo " + "y" * 700,
    )

    embedder = fake_embed([[1.0, 0.0]])
    monkeypatch.setattr(process.embeddings, "embed", embedder)

    process.run(conn)

    text = embedder.calls[0][0]
    assert text.startswith("desmatamento no para avanca")
    assert "corpo completo" in text
    assert "resumo curto" not in text
