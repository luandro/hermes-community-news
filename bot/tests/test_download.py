"""Tests for bin/download.py (full-article download stage).

The downloader and the playwright browser session are injected, so no network
or real browser is used.
"""

from __future__ import annotations

from contextlib import contextmanager

from bin import download

PT_BODY = (
    "A floresta amazônica é importante para o clima e para as comunidades "
    "que vivem na região. O desmatamento cresce e a situação preocupa. "
) * 2


def test_run_stores_body_lang_and_timestamp(conn, add_source, add_article):
    source = add_source(name="RSS Source", type_="rss")
    article = add_article(source, "Notícia sobre a floresta", stage="deduped")
    calls = []

    def fake_download(url, type="rss", *, browser=None, **_):
        calls.append((url, type, browser))
        return PT_BODY

    stats = download.run(conn, downloader=fake_download)

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["body"] == PT_BODY
    assert row["body_lang"] == "pt"
    assert row["downloaded_at"]
    assert calls[0][1] == "rss"
    assert stats["downloaded"] == 1
    assert stats["failed"] == 0


def test_run_failure_keeps_stage_and_marks_body_missing(conn, add_source, add_article):
    source = add_source(name="Broken Source", type_="rss")
    article = add_article(source, "Notícia quebrada", stage="deduped")

    def fake_download(url, type="rss", *, browser=None, **_):
        return None

    stats = download.run(conn, downloader=fake_download)

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["body"] is None
    assert row["stage"] == "deduped"  # never demoted to 'failed'
    assert row["has_full"] == 0
    assert row["download_attempts"] == 1
    source_row = conn.execute(
        "SELECT fail_streak FROM sources WHERE id = ?", (source,)
    ).fetchone()
    assert source_row["fail_streak"] == 1
    assert stats["downloaded"] == 0
    assert stats["failed"] == 1


def test_run_downloader_exception_is_handled(conn, add_source, add_article):
    source = add_source(type_="rss")
    article = add_article(source, "Notícia com exceção", stage="shortlisted")

    def boom(url, type="rss", *, browser=None, **_):
        raise RuntimeError("unexpected")

    stats = download.run(conn, downloader=boom)

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["stage"] == "shortlisted"
    assert row["has_full"] == 0
    assert row["download_attempts"] == 1
    assert stats["failed"] == 1


def test_run_skips_articles_outside_stage_or_with_body(conn, add_source, add_article):
    source = add_source(type_="rss")
    fetched = add_article(source, "Ainda não processada", stage="fetched")
    filtered = add_article(source, "Filtrada", stage="filtered")
    already = add_article(source, "Já baixada", stage="deduped")
    conn.execute(
        "UPDATE articles SET body = ? WHERE id = ?", ("existing", already)
    )
    conn.commit()
    calls = []

    def fake_download(url, type="rss", *, browser=None, **_):
        calls.append(url)
        return PT_BODY

    download.run(conn, downloader=fake_download)

    assert calls == []
    stages = {
        row["id"]: row["stage"]
        for row in conn.execute("SELECT id, stage FROM articles")
    }
    assert stages[fetched] == "fetched"
    assert stages[filtered] == "filtered"
    assert stages[already] == "deduped"


def test_run_uses_one_browser_session_for_all_js_articles(
    conn, add_source, add_article
):
    source = add_source(name="JS Source", type_="js")
    first = add_article(source, "Notícia JS um", stage="deduped")
    second = add_article(source, "Notícia JS dois", stage="processed")
    session_calls = []
    browser = object()
    seen_browsers = []

    @contextmanager
    def fake_session():
        session_calls.append("enter")
        try:
            yield browser
        finally:
            session_calls.append("exit")

    def fake_download(url, type="rss", *, browser=None, **_):
        seen_browsers.append(browser)
        return PT_BODY

    download.run(
        conn, downloader=fake_download, browser_session=fake_session
    )

    assert session_calls == ["enter", "exit"]
    assert seen_browsers == [browser, browser]
    for article in (first, second):
        row = conn.execute("SELECT body FROM articles WHERE id = ?", (article,)).fetchone()
        assert row["body"] == PT_BODY


def test_run_does_not_start_browser_without_js_articles(
    conn, add_source, add_article
):
    source = add_source(type_="rss")
    add_article(source, "Notícia RSS", stage="deduped")

    def unexpected_session():
        raise AssertionError("browser must not start for rss-only batches")

    download.run(
        conn,
        downloader=lambda *args, **kwargs: PT_BODY,
        browser_session=unexpected_session,
    )


def test_run_logs_one_line_per_source(conn, add_source, add_article, caplog):
    ok_source = add_source(name="OK Source", type_="rss")
    bad_source = add_source(name="Bad Source", type_="rss")
    add_article(ok_source, "Notícia boa", stage="deduped")
    add_article(ok_source, "Outra notícia boa", stage="deduped")
    add_article(bad_source, "Notícia ruim", stage="deduped")

    def fake_download(url, type="rss", *, browser=None, **_):
        return None if "example.test/article/3" in url else PT_BODY

    with caplog.at_level("INFO"):
        download.run(conn, downloader=fake_download)

    messages = [record.message for record in caplog.records]
    assert "OK Source: downloaded 2/2" in messages
    assert "Bad Source: downloaded 0/1" in messages


def test_run_stores_image_urls_when_downloader_returns_them(
    conn, add_source, add_article
):
    source = add_source(name="Image Source", type_="rss")
    article = add_article(source, "Notícia com imagem", stage="deduped")
    images = ["https://example.test/photo-800x600.jpg"]

    def fake_download(url, type="rss", *, browser=None, **_):
        return PT_BODY, images

    download.run(conn, downloader=fake_download)

    row = conn.execute("SELECT images FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["images"] == '["https://example.test/photo-800x600.jpg"]'


def test_detect_lang_is_exposed_for_download_stage():
    assert download.detect_lang(PT_BODY) == "pt"


def test_run_classifies_region_after_body_arrives(conn, add_source, add_article):
    source = add_source(name="Region Source", type_="rss")
    article = add_article(source, "Notícia sobre a floresta", stage="deduped")
    seen = []

    def fake_classifier(title, body, llm=None):
        seen.append((title, body))
        return (1, 0.9)

    download.run(
        conn,
        downloader=lambda *args, **kwargs: PT_BODY,
        classifier=fake_classifier,
    )

    row = conn.execute(
        "SELECT region_amazon, region_conf FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert (row["region_amazon"], row["region_conf"]) == (1, 0.9)
    assert seen == [("Notícia sobre a floresta", PT_BODY)]


def test_run_classifies_title_only_when_download_fails(conn, add_source, add_article):
    source = add_source(type_="rss")
    article = add_article(source, "Notícia curta", stage="deduped")
    seen = []

    def fake_classifier(title, body, llm=None):
        seen.append((title, body))
        return (0, 0.5)

    download.run(
        conn,
        downloader=lambda *args, **kwargs: None,
        classifier=fake_classifier,
    )

    row = conn.execute(
        "SELECT stage, region_amazon, region_conf FROM articles WHERE id = ?",
        (article,),
    ).fetchone()
    assert row["stage"] == "deduped"
    assert (row["region_amazon"], row["region_conf"]) == (0, 0.5)
    assert seen == [("Notícia curta", None)]


def test_run_classifies_existing_body_without_region(conn, add_source, add_article):
    source = add_source(type_="rss")
    article = add_article(source, "Notícia antiga", stage="processed")
    conn.execute("UPDATE articles SET body = ? WHERE id = ?", (PT_BODY, article))
    conn.commit()
    called = []

    def fake_classifier(title, body, llm=None):
        called.append((title, body))
        return (1, 0.9)

    download.run(conn, classifier=fake_classifier)

    row = conn.execute(
        "SELECT region_amazon FROM articles WHERE id = ?", (article,)
    ).fetchone()
    assert row["region_amazon"] == 1
    assert called == [("Notícia antiga", PT_BODY)]


def test_run_is_idempotent_and_skips_downloaded_bodies(
    conn, add_source, add_article
):
    source = add_source(type_="rss")
    add_article(source, "Notícia repetida", stage="deduped")
    calls = []

    def fake_download(url, type="rss", *, browser=None, **_):
        calls.append(url)
        return PT_BODY

    first = download.run(conn, downloader=fake_download)
    second = download.run(conn, downloader=fake_download)

    assert first["downloaded"] == 1
    assert second["downloaded"] == 0
    assert second["total"] == 0
    assert len(calls) == 1


def test_run_force_redownloads_articles_with_a_body(
    conn, add_source, add_article
):
    source = add_source(type_="rss")
    article = add_article(source, "Notícia já baixada", stage="deduped")
    conn.execute("UPDATE articles SET body = 'velho' WHERE id = ?", (article,))
    conn.commit()
    calls = []

    def fake_download(url, type="rss", *, browser=None, **_):
        calls.append(url)
        return PT_BODY

    stats = download.run(conn, downloader=fake_download, force=True)

    row = conn.execute("SELECT body FROM articles WHERE id = ?", (article,)).fetchone()
    assert stats["downloaded"] == 1
    assert row["body"] == PT_BODY
    assert len(calls) == 1


def _external_write(db_file: str) -> None:
    """Write from a second connection; fails fast if the first holds the lock."""
    import sqlite3

    other = sqlite3.connect(db_file, timeout=0.05)
    try:
        other.execute("UPDATE sources SET rank = rank")
        other.commit()
    finally:
        other.close()


def test_run_commits_pending_writes_before_each_download(
    conn, add_source, add_article
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    source = add_source(type_="rss")
    first = add_article(source, "Primeira", stage="deduped")
    second = add_article(source, "Segunda", stage="deduped")
    seen = []

    def fake_download(url, type="rss", *, browser=None, **_):
        if seen:  # the previous article's UPDATE must already be committed
            _external_write(db_file)
        seen.append(url)
        return PT_BODY

    stats = download.run(conn, downloader=fake_download)

    assert stats["downloaded"] == 2
    for article in (first, second):
        row = conn.execute(
            "SELECT body FROM articles WHERE id = ?", (article,)
        ).fetchone()
        assert row["body"] == PT_BODY


def test_run_commits_pending_writes_before_each_region_classification(
    conn, add_source, add_article
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    source = add_source(type_="rss")
    first = add_article(source, "Antiga um", stage="processed")
    second = add_article(source, "Antiga dois", stage="processed")
    for article in (first, second):
        conn.execute("UPDATE articles SET body = ? WHERE id = ?", (PT_BODY, article))
    conn.commit()
    seen = []

    def fake_classifier(title, body, llm=None):
        if seen:  # the previous classification's UPDATE must already be committed
            _external_write(db_file)
        seen.append(title)
        return (1, 0.9)

    download.run(conn, classifier=fake_classifier)

    assert seen == ["Antiga um", "Antiga dois"]
    for article in (first, second):
        row = conn.execute(
            "SELECT region_amazon FROM articles WHERE id = ?", (article,)
        ).fetchone()
        assert row["region_amazon"] == 1


def test_classifier_exception_writes_nothing(conn, add_source, add_article):
    source = add_source(type_="rss")
    article = add_article(source, "Notícia com bug", stage="deduped")

    def fake_classifier(title, body, llm=None):
        raise RuntimeError("classifier exploded")

    download.run(
        conn,
        downloader=lambda *args, **kwargs: PT_BODY,
        classifier=fake_classifier,
    )

    row = conn.execute("SELECT * FROM articles WHERE id = ?", (article,)).fetchone()
    assert row["body"] == PT_BODY
    assert row["region_amazon"] is None
    assert row["region_conf"] is None



def _fail_streak(conn, source_id: int) -> int:
    return conn.execute(
        "SELECT fail_streak FROM sources WHERE id = ?", (source_id,)
    ).fetchone()["fail_streak"]


def test_gnews_download_failures_do_not_increment_fail_streak(
    conn, add_source, add_article
):
    source = add_source(name="GNews Source", type_="gnews")
    for title in ("Primeira", "Segunda", "Terceira"):
        add_article(source, title, stage="deduped")

    stats = download.run(
        conn, downloader=lambda *a, **k: None, classifier=lambda *a, **k: (0, 0.0)
    )

    assert stats["failed"] == 3
    assert _fail_streak(conn, source) == 0


def test_rss_download_failure_increments_fail_streak(conn, add_source, add_article):
    source = add_source(name="RSS Source", type_="rss")
    add_article(source, "Notícia quebrada", stage="deduped")

    download.run(
        conn, downloader=lambda *a, **k: None, classifier=lambda *a, **k: (0, 0.0)
    )

    assert _fail_streak(conn, source) == 1
