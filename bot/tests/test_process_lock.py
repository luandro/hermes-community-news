"""cn-process must not hold the SQLite write lock during dedup comparisons.

cn-fetch dies with ``database is locked`` when cn-process keeps a write
transaction open across the CPU-bound cosine / title-similarity loop (and
across the embedding backfill that precedes it).  Every helper below records
``conn.in_transaction`` at call time and proves a second connection can still
INSERT into the same file while the comparisons run.
"""

from __future__ import annotations

import pathlib
import sqlite3

from bin import process
from lib import embed as embed_mod

# Low scores keep every comparison below EMBED_REVIEW_THRESHOLD (0.75) and
# SIMILARITY_THRESHOLD (0.9): no duplicate is matched, the LLM judge path is
# never taken, and every candidate walks the full comparison loop.
LOW_SCORE = 0.1
FIXED_VECTOR = [1.0, 0.0]

KEEPER_TITLES = [
    "Desmatamento no Para avanca no verao",
    "Desmatamento no Para capitulo dois",
    "Desmatamento na Amazonia dado novo",
    "Desmatamento em Rondonia recua",
    "Desmatamento no Mato Grosso estavel",
]

CANDIDATE_TITLES = [
    # Near-duplicate of KEEPER_TITLES[0]; low mocked scores keep it unmatched.
    "Desmatamento no Para avanca no verao, diz INPE",
    "Desmatamento em Manaus estudo novo",
    "Desmatamento rodovia federal licitacao",
    "Desmatamento terra indigena relatorio",
    "Desmatamento multa ambiental recorde",
]


def db_file(conn) -> pathlib.Path:
    """Filesystem path of the connection's main database."""
    return pathlib.Path(conn.execute("PRAGMA database_list").fetchone()[2])


def test_dedup_comparisons_run_without_open_write_transaction(
    conn, add_source, add_theme, add_article, monkeypatch
):
    db_path = db_file(conn)
    assert str(db_path) != ":memory:"

    add_theme("Amazonia", 1.5, ["desmatamento"])
    keeper_source = add_source(name="Keeper source", rank=5)
    candidate_source = add_source(name="Candidate source", rank=2)

    keepers = [
        add_article(keeper_source, title, stage="deduped")
        for title in KEEPER_TITLES
    ]
    # First three keepers carry cached vectors; the rest get embedded below.
    for keeper_id in keepers[:3]:
        conn.execute(
            "UPDATE articles SET embedding = ? WHERE id = ?",
            (embed_mod.to_blob(FIXED_VECTOR), keeper_id),
        )
    conn.commit()

    candidates = [
        add_article(candidate_source, title) for title in CANDIDATE_TITLES
    ]
    # The near-duplicate candidate has a cached vector; the rest are embedded.
    conn.execute(
        "UPDATE articles SET embedding = ? WHERE id = ?",
        (embed_mod.to_blob(FIXED_VECTOR), candidates[0]),
    )
    conn.commit()

    txn_seen: list[bool] = []
    probe_writes: list[str] = []
    probe_counter = [0]
    calls = {"cosine": 0, "similarity": 0, "embed": 0, "judge": 0}

    def probe_foreign_write() -> None:
        """INSERT from an independent connection with a 0.1s lock budget."""
        probe_counter[0] += 1
        url = f"https://example.test/lock-probe/{probe_counter[0]}"
        other = sqlite3.connect(str(db_path), timeout=0.1)
        try:
            other.execute(
                "INSERT INTO sources (name, url, type, rank, feedback_mult) "
                "VALUES ('lock probe', ?, 'rss', 3, 1.0)",
                (url,),
            )
            other.commit()
            probe_writes.append("ok")
        except sqlite3.OperationalError as exc:
            probe_writes.append(f"locked: {exc}")
            raise AssertionError(
                f"second writer was locked out of {db_path.name}: {exc}"
            ) from exc
        finally:
            other.close()

    def fake_embed(texts):
        calls["embed"] += 1
        txn_seen.append(conn.in_transaction)
        probe_foreign_write()
        return [list(FIXED_VECTOR) for _ in texts]

    def fake_cosine(left, right):
        calls["cosine"] += 1
        txn_seen.append(conn.in_transaction)
        probe_foreign_write()
        return LOW_SCORE

    def fake_similarity(left, right):
        calls["similarity"] += 1
        txn_seen.append(conn.in_transaction)
        probe_foreign_write()
        return LOW_SCORE

    def fake_judge(candidate, keeper):
        calls["judge"] += 1
        txn_seen.append(conn.in_transaction)
        return False

    monkeypatch.setattr(process.embeddings, "embed", fake_embed)
    monkeypatch.setattr(process.embeddings, "cosine", fake_cosine)
    monkeypatch.setattr(process, "similarity", fake_similarity)
    monkeypatch.setattr(process, "_judge_same_story", fake_judge)

    stats = process.run(conn)

    # The whole dedup loop ran: every candidate compared, nothing matched.
    assert stats["deduped"] == len(candidates)
    assert stats["filtered_duplicate"] == 0
    assert calls["embed"] > 0
    assert calls["cosine"] > 0
    assert calls["similarity"] > 0
    assert calls["judge"] == 0  # review band never reached

    # No comparison or embedding call ever saw an open write transaction.
    assert txn_seen, "no wrapped helper was called"
    offenders = [i for i, seen in enumerate(txn_seen) if seen is not False]
    assert not offenders, f"write transaction open at call(s) {offenders}"

    # And an independent writer could INSERT throughout.
    assert probe_writes and all(result == "ok" for result in probe_writes)
