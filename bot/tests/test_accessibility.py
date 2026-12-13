"""End-to-end accessibility orchestration with every external call faked."""

from __future__ import annotations

import fcntl
import json
import time

from bin import accessibility
from lib import accessibility as core
from lib import podcast


def _podcast_llm_down(messages, schema):
    raise RuntimeError("llm down")

PT_TITLE = "Notícia sobre a floresta"
PT_BODY = (
    "A floresta amazônica é importante para o clima e para as comunidades "
    "que vivem na região. O desmatamento cresce e a situação preocupa."
)


def _fake_pipeline(overrides=None):
    overrides = overrides or {}
    calls = {"translate": [], "simplify": [], "caption": [], "synthesize": []}

    def translate(text, target="pt-BR"):
        calls["translate"].append(text)
        return overrides.get("translate_result", f"PT:{text}")

    def simplify(text):
        calls["simplify"].append(text)
        return overrides.get("simplify_result", "Resumo simples. Segunda frase.")

    def caption(article):
        calls["caption"].append(article["id"])
        return overrides.get("caption_result", ["Uma foto da floresta."])

    def synthesize(text, out_path):
        calls["synthesize"].append((text, str(out_path)))
        if overrides.get("tts_fail"):
            return None
        return str(out_path)

    return calls, translate, simplify, caption, synthesize


def _article(conn, add_source, add_article):
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Amazon forest news",
        stage="shortlisted",
        body="The Amazon forest is important for the climate.",
        body_lang="en",
        summary="Short summary",
    )
    conn.execute(
        "UPDATE articles SET images = ? WHERE id = ?",
        (json.dumps(["https://example.test/forest.jpg"]), article),
    )
    conn.commit()
    return article


def test_process_article_skips_already_processed(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source()
    article = add_article(
        source,
        "Already done",
        stage="processed",
        summary_pt="Resumo existente.",
        title_pt="Título existente",
        body_pt="Corpo existente.",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    result = core.process_article(
        conn,
        article,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    assert result == {
        "article_id": article,
        "status": "skipped",
        "processed": True,
        "lock_skipped": False,
    }
    assert calls["translate"] == []
    assert calls["simplify"] == []
    assert calls["synthesize"] == []


def test_process_article_returns_result_dict(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    article = _article(conn, add_source, add_article)
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    result = core.process_article(
        conn,
        article,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    assert result == {
        "article_id": article,
        "status": "processed",
        "processed": True,
        "lock_skipped": False,
    }
    row = conn.execute(
        "SELECT stage, summary_pt, audio_summary FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert row["stage"] == "processed"
    assert row["summary_pt"]
    assert row["audio_summary"]


def test_process_article_missing_article_is_reported(conn, tmp_path):
    result = core.process_article(conn, 999999, audio_dir=tmp_path / "audio")

    assert result == {
        "article_id": 999999,
        "status": "missing",
        "processed": False,
        "lock_skipped": False,
    }


def test_run_processes_a_shortlisted_article(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    article = _article(conn, add_source, add_article)
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    stats = accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["title_pt"] == "PT:Amazon forest news"
    assert row["body_pt"] == "PT:The Amazon forest is important for the climate."
    assert row["summary_pt"] == "Resumo simples. Segunda frase."
    assert json.loads(row["image_captions"]) == ["Uma foto da floresta."]
    assert row["audio_full"].endswith(f"{article}_full.ogg")
    assert row["audio_summary"].endswith(f"{article}_summary.ogg")
    assert row["stage"] == "processed"
    assert row["processed_at"]
    assert calls["translate"] == [
        "Amazon forest news",
        "The Amazon forest is important for the climate.",
    ]
    assert stats["processed"] == 1


def test_run_skips_translation_for_portuguese_content(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source()
    article = add_article(
        source,
        PT_TITLE,
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["title_pt"] == PT_TITLE
    assert row["body_pt"] == PT_BODY
    assert calls["translate"] == []


def test_run_keeps_stage_when_tts_fails(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    article = _article(conn, add_source, add_article)
    calls, translate, simplify, caption, synthesize = _fake_pipeline({"tts_fail": True})

    accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    row = conn.execute("SELECT stage, summary_pt, audio_summary FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["summary_pt"]
    assert row["audio_summary"] is None
    assert row["stage"] == "shortlisted"


def test_run_without_key_does_nothing(conn, add_source, add_article, tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    article = _article(conn, add_source, add_article)
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    with caplog.at_level("INFO"):
        stats = accessibility.run(
            conn,
            translate=translate,
            simplify=simplify,
            caption=caption,
            synthesize=synthesize,
            audio_dir=tmp_path / "audio",
        )

    assert stats["processed"] == 0
    assert calls["translate"] == []
    row = conn.execute("SELECT summary_pt FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["summary_pt"] is None
    assert "ZAI_API_KEY" in caplog.text


def test_run_respects_budget_and_limit(conn, add_source, add_article, tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv("CN_MAX_PER_RUN", "1")
    source = add_source()
    for index in range(3):
        add_article(
            source,
            f"Notícia {index}",
            stage="shortlisted",
            body=PT_BODY,
            body_lang="pt",
        )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )
    assert conn.execute("SELECT COUNT(*) FROM articles WHERE stage = 'processed'").fetchone()[0] == 1

    monkeypatch.setenv("CN_MAX_PER_RUN", "15")
    accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        limit=2,
        audio_dir=tmp_path / "audio",
    )
    assert conn.execute("SELECT COUNT(*) FROM articles WHERE stage = 'processed'").fetchone()[0] == 3


def test_run_skips_shortlisted_older_than_36h(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    from datetime import datetime, timedelta, timezone

    from lib.util import iso_utc

    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    now = datetime.now(timezone.utc)
    source = add_source()
    old = add_article(
        source,
        PT_TITLE,
        stage="shortlisted",
        score=0.9,
        body=PT_BODY,
        body_lang="pt",
        first_seen_at=iso_utc(now - timedelta(hours=40)),
    )
    fresh = add_article(
        source,
        PT_TITLE,
        stage="shortlisted",
        score=0.8,
        body=PT_BODY,
        body_lang="pt",
        first_seen_at=iso_utc(now - timedelta(hours=1)),
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    accessibility.run(
        conn,
        translate=translate,
        simplify=simplify,
        caption=caption,
        synthesize=synthesize,
        audio_dir=tmp_path / "audio",
    )

    old_row = conn.execute(
        "SELECT stage, summary_pt FROM articles WHERE id = ?", (old,)
    ).fetchone()
    fresh_row = conn.execute(
        "SELECT stage FROM articles WHERE id = ?", (fresh,)
    ).fetchone()
    assert old_row["stage"] == "shortlisted"
    assert old_row["summary_pt"] is None
    assert fresh_row["stage"] == "processed"


def test_run_logs_one_line_per_article(conn, add_source, add_article, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    article = _article(conn, add_source, add_article)
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    with caplog.at_level("INFO"):
        accessibility.run(
            conn,
            translate=translate,
            simplify=simplify,
            caption=caption,
            synthesize=synthesize,
            audio_dir=tmp_path / "audio",
        )

    messages = [record.message for record in caplog.records]
    assert f"processed #{article} title_pt=ok audio=2/2" in messages


def test_title_only_article_uses_title_pt_without_calling_simplify(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Amazon forest news",
        stage="shortlisted",
        body=None,
        summary="",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    result = core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=tmp_path / "audio",
    )

    row = conn.execute(
        "SELECT title_pt, summary_pt, stage FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert calls["simplify"] == []
    assert row["summary_pt"] == row["title_pt"] == "PT:Amazon forest news"
    assert result["processed"] is True


def test_candidates_include_shortlisted_with_summary_but_no_audio(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo já salvo.",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    stats = accessibility.run(
        conn,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=tmp_path / "audio",
    )

    row = conn.execute(
        "SELECT summary_pt, audio_summary, stage FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert stats["processed"] == 1
    assert row["summary_pt"] == "Resumo já salvo."
    assert calls["simplify"] == []
    assert row["audio_summary"]
    assert row["stage"] == "processed"


def test_process_article_reuses_existing_summary(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=tmp_path / "audio",
    )

    row = conn.execute(
        "SELECT summary_pt FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert row["summary_pt"] == "Resumo existente."
    assert calls["simplify"] == []


def test_process_article_skips_non_empty_existing_audio_files(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    full = audio_dir / f"{article}_full.ogg"
    summary = audio_dir / f"{article}_summary.ogg"
    full.write_bytes(b"OggSfull")
    summary.write_bytes(b"OggSsummary")
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    result = core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=audio_dir,
    )

    row = conn.execute(
        "SELECT audio_full, audio_summary, stage FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert calls["synthesize"] == []
    assert row["audio_full"] == str(full)
    assert row["audio_summary"] == str(summary)
    assert result["processed"] is True


def test_process_article_regenerates_empty_audio_file(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    (audio_dir / f"{article}_full.ogg").write_bytes(b"OggSfull")
    (audio_dir / f"{article}_summary.ogg").write_bytes(b"")
    calls, translate, simplify, caption, synthesize = _fake_pipeline()

    core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=audio_dir,
    )

    assert len(calls["synthesize"]) == 1
    assert str(audio_dir / f"{article}_summary.ogg") == calls["synthesize"][0][1]


def test_full_audio_failure_keeps_stage_shortlisted_for_retry(
    conn, add_source, add_article, tmp_path, monkeypatch, caplog
):
    """A failed full synthesis must not advance the stage (silent degradation).

    ``candidates`` only picks ``stage='shortlisted'`` rows, so moving to
    ``processed`` without ``audio_full`` means the full audio is never retried.
    """
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo existente.",
    )

    def flaky_synthesize(text, out_path):
        if str(out_path).endswith("_full.ogg"):
            return None  # full audio fails, summary audio succeeds
        return str(out_path)

    with caplog.at_level("WARNING"):
        result = core.process_article(
            conn,
            article,
            translate=lambda text, target="pt-BR": text,
            simplify=lambda text: "Resumo simples.",
            caption=lambda row: None,
            synthesize=flaky_synthesize,
            audio_dir=tmp_path / "audio",
        )

    row = conn.execute(
        "SELECT stage, audio_full, audio_summary FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert result["status"] == "partial"
    assert result["processed"] is False
    assert row["audio_summary"]
    assert row["audio_full"] is None
    assert row["stage"] == "shortlisted"
    assert "audio=1/2" in caplog.text

    # Built-in retry: a later run with working synthesis finishes the job.
    result = core.process_article(
        conn,
        article,
        translate=lambda text, target="pt-BR": text,
        simplify=lambda text: "Resumo simples.",
        caption=lambda row: None,
        synthesize=lambda text, out_path: str(out_path),
        audio_dir=tmp_path / "audio",
    )
    assert result["status"] == "processed"


def test_process_article_holds_accessibility_lock(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setenv("CN_STATE_DIR", str(tmp_path / "state"))
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body="Texto em português.",
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    calls, translate, simplify, caption, synthesize = _fake_pipeline()
    locks = []

    monkeypatch.setattr(fcntl, "flock", lambda handle, mode: locks.append((handle.name, mode)))

    core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=tmp_path / "audio",
    )

    assert locks
    assert locks[0][0].endswith(".accessibility.lock")
    # Bounded acquisition (ISSUE-1): exclusive + non-blocking, retried in a
    # loop, so the very first flock call carries both flags.
    assert locks[0][1] == fcntl.LOCK_EX | fcntl.LOCK_NB


def test_candidates_skip_articles_at_max_audio_attempts(
    conn, add_source, add_article
):
    """audio_attempts >= 3 removes an article from the candidate list."""
    source = add_source(name="Fonte")
    exhausted = add_article(
        source,
        "Notícia esgotada",
        stage="shortlisted",
        score=0.9,
        body=PT_BODY,
        body_lang="pt",
    )
    fresh = add_article(
        source,
        "Notícia nova",
        stage="shortlisted",
        score=0.8,
        body=PT_BODY,
        body_lang="pt",
    )
    conn.execute(
        "UPDATE articles SET audio_attempts = 3 WHERE id = ?", (exhausted,)
    )
    conn.commit()

    rows = core.candidates(conn, limit=10)

    assert [row["id"] for row in rows] == [fresh]


def test_audio_attempts_increment_on_failure_and_reset_on_success(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )

    def failing_synthesize(text, out_path):
        return None

    def working_synthesize(text, out_path):
        return str(out_path)

    def run_pass(synthesize):
        return core.process_article(
            conn,
            article,
            translate=lambda text, target="pt-BR": text,
            simplify=lambda text: "Resumo simples.",
            caption=lambda row: None,
            synthesize=synthesize,
            audio_dir=tmp_path / "audio",
        )

    for expected_attempts in (1, 2):
        result = run_pass(failing_synthesize)
        row = conn.execute(
            "SELECT audio_attempts, stage FROM articles WHERE id = ?", (article,)
        ).fetchone()
        assert result["status"] == "partial"
        assert row["audio_attempts"] == expected_attempts
        assert row["stage"] == "shortlisted"

    result = run_pass(working_synthesize)
    row = conn.execute(
        "SELECT audio_attempts, stage FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert result["status"] == "processed"
    assert row["audio_attempts"] == 0
    assert row["stage"] == "processed"


def _lock_timeout_pass(conn, article, tmp_path, caplog, **kwargs):
    """Run one process_article pass while another handle holds the lock."""
    state_dir = core.state.state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    blocker = (state_dir / ".accessibility.lock").open("w")
    try:
        fcntl.flock(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        started = time.monotonic()
        with caplog.at_level("WARNING"):
            result = core.process_article(
                conn,
                article,
                translate=lambda text, target="pt-BR": text,
                simplify=lambda text: "Resumo simples.",
                caption=lambda row: None,
                synthesize=lambda text, out_path: str(out_path),
                audio_dir=tmp_path / "audio",
                **kwargs,
            )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(blocker, fcntl.LOCK_UN)
        blocker.close()
    return result, elapsed


def test_process_article_returns_cleanly_when_lock_is_held(
    conn, add_source, add_article, tmp_path, monkeypatch, caplog
):
    """A held synthesis lock must time out and skip, not block or fail."""
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(core, "MAX_LOCK_WAIT_SECONDS", 1)
    monkeypatch.setattr(core, "LOCK_RETRY_DELAY", 0.1)
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    conn.execute(
        "UPDATE articles SET audio_attempts = 2 WHERE id = ?", (article,)
    )
    conn.commit()

    result, elapsed = _lock_timeout_pass(conn, article, tmp_path, caplog)

    row = conn.execute(
        "SELECT stage, access_attempts, audio_attempts, audio_summary "
        "FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert result["status"] == "partial"
    assert result["processed"] is False
    assert row["stage"] == "shortlisted"
    assert row["audio_summary"] is None
    assert row["audio_attempts"] == 2  # a lock skip is not a failure
    assert row["access_attempts"] == 0  # ...and the attempt is refunded
    assert 0.9 <= elapsed < 5.0
    assert "lock" in caplog.text.lower()


def test_lock_timeout_preserves_existing_audio_pointers(
    conn, add_source, add_article, tmp_path, monkeypatch, caplog
):
    """A lock-timeout pass must not NULL audio saved by an earlier partial.

    An article whose summary audio was already synthesized (stage still
    ``shortlisted`` because full audio is missing) keeps its pointer when a
    later pass skips audio entirely: the UPDATE must COALESCE over the
    existing columns instead of overwriting them with NULL (ISSUE-2).
    """
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(core, "MAX_LOCK_WAIT_SECONDS", 1)
    monkeypatch.setattr(core, "LOCK_RETRY_DELAY", 0.1)
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    summary_file = audio_dir / f"{article}_summary.ogg"
    summary_file.write_bytes(b"OggSsummary")
    saved_pointer = str(summary_file)
    conn.execute(
        "UPDATE articles SET audio_summary = ?, audio_attempts = 1 WHERE id = ?",
        (saved_pointer, article),
    )
    conn.commit()

    result, _elapsed = _lock_timeout_pass(conn, article, tmp_path, caplog)

    row = conn.execute(
        "SELECT stage, audio_full, audio_summary, audio_attempts "
        "FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert result["status"] == "partial"
    assert result["lock_skipped"] is True
    assert row["audio_summary"] == saved_pointer  # pointer survives the skip
    assert row["audio_full"] is None  # nothing existed, nothing appears
    assert row["stage"] == "shortlisted"
    assert row["audio_attempts"] == 1  # a lock skip is not a failure


def test_lock_timeout_at_final_attempt_is_refunded_not_failed(
    conn, add_source, add_article, tmp_path, monkeypatch, caplog
):
    """A lock timeout on the third attempt must not consume it.

    ``access_attempts`` is charged up-front so a hung or crashed run still
    costs an attempt, but a lock-skip pass does no work: the attempt is
    refunded, the stage never becomes ``access_failed`` and the article
    stays eligible for the third real try.
    """
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    conn.execute(
        "UPDATE articles SET access_attempts = 2 WHERE id = ?", (article,)
    )
    conn.commit()

    result, elapsed = _lock_timeout_pass(
        conn, article, tmp_path, caplog, lock_wait=0
    )

    row = conn.execute(
        "SELECT stage, access_attempts FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert result["status"] == "partial"
    assert result["lock_skipped"] is True
    assert row["stage"] != "access_failed"
    assert row["stage"] == "shortlisted"
    assert row["access_attempts"] == 2  # refunded, not consumed
    assert elapsed < 0.5  # lock_wait=0: a single non-blocking attempt


def test_process_article_lock_wait_overrides_module_default(
    conn, add_source, add_article, tmp_path, monkeypatch
):
    """``lock_wait`` is passed through to the synthesis lock for this call."""
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )
    seen = []
    real_lock = core._synthesis_lock

    def spying_lock(lock_wait=None):
        seen.append(lock_wait)
        return real_lock(lock_wait=lock_wait)

    monkeypatch.setattr(core, "_synthesis_lock", spying_lock)

    core.process_article(
        conn,
        article,
        translate=lambda text, target="pt-BR": text,
        simplify=lambda text: "Resumo simples.",
        caption=lambda row: None,
        synthesize=lambda text, out_path: str(out_path),
        audio_dir=tmp_path / "audio",
        lock_wait=0,
    )

    assert seen == [0]


def test_podcast_and_accessibility_serialize_on_the_same_lock_file(
    conn, add_source, add_article, monkeypatch, tmp_path
):
    """The weekly podcast and the accessibility stage share one lock.

    With ``<state dir>/.accessibility.lock`` held through a real second file
    descriptor (no ``_synthesis_lock`` swap-out; only the wait is bounded),
    both code paths skip their TTS work; the article pass refunds its
    attempt.  If either consumer ever moved to a different lock file, their
    TTS writes would race on the shared temp filenames.
    """
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(core.state, "MAX_LOCK_WAIT_SECONDS", 0)
    monkeypatch.setattr(core.state, "LOCK_RETRY_DELAY", 0)
    source = add_source(name="Fonte")
    article = add_article(
        source,
        "Notícia",
        stage="shortlisted",
        body=PT_BODY,
        body_lang="pt",
        summary_pt="Resumo existente.",
    )

    turn_calls = []

    def no_turns(speaker, text, path):
        turn_calls.append((speaker, text))
        return None

    monkeypatch.setattr(core.tts, "_synthesize_turn", no_turns)
    audio_synth = []
    items = [
        {
            "id": 1,
            "title_pt": "Título",
            "summary_pt": "Resumo da notícia para o roteiro.",
            "source_name": "Fonte",
        }
    ]

    state_dir = core.state.state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    blocker = (state_dir / ".accessibility.lock").open("w")
    try:
        fcntl.flock(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)

        # Podcast path: real lock, really contended -> skip, no TTS at all.
        assert (
            podcast.synthesize_podcast(
                items, "2026-W50", tmp_path / "audio", llm_chat=_podcast_llm_down
            )
            is None
        )
        assert turn_calls == []

        # Accessibility path: same lock file -> audio skipped, no charge.
        result = core.process_article(
            conn,
            article,
            translate=lambda text, target="pt-BR": text,
            simplify=lambda text: "Resumo simples.",
            caption=lambda row: None,
            synthesize=lambda text, out_path: audio_synth.append(str(out_path))
            or str(out_path),
            audio_dir=tmp_path / "audio",
            lock_wait=0,
        )
    finally:
        fcntl.flock(blocker, fcntl.LOCK_UN)
        blocker.close()

    assert result["lock_skipped"] is True
    assert audio_synth == []  # no article audio while the podcast held contention
    row = conn.execute(
        "SELECT audio_summary, access_attempts FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert row["audio_summary"] is None
    assert row["access_attempts"] == 0  # the skipped pass refunded its attempt
