"""End-to-end accessibility orchestration with every external call faked."""

from __future__ import annotations

import json

from bin import accessibility
from lib import accessibility as core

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

    monkeypatch.setattr(core.fcntl, "flock", lambda handle, mode: locks.append((handle.name, mode)))

    core.process_article(
        conn, article,
        translate=translate, simplify=simplify, caption=caption,
        synthesize=synthesize, audio_dir=tmp_path / "audio",
    )

    assert locks
    assert locks[0][0].endswith(".accessibility.lock")
    assert locks[0][1] == core.fcntl.LOCK_EX
