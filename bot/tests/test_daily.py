from bin import post_daily
from lib.select import claim_post, daily_window, select_daily


def _shortlisted(add_article, add_article_theme, source_id, title, score, theme_id, when):
    article_id = add_article(
        source_id, title, stage="shortlisted", score=score, first_seen_at=when
    )
    add_article_theme(article_id, theme_id, 1.0)
    return article_id


def test_select_daily_applies_source_and_theme_caps(
    conn, add_source, add_theme, add_article, add_article_theme, window, window_point
):
    source_a = add_source(name="A", rank=5)
    source_b = add_source(name="B", rank=4)
    source_c = add_source(name="C", rank=3)
    source_d = add_source(name="D", rank=2)

    theme_1 = add_theme("T1")
    theme_2 = add_theme("T2")
    theme_3 = add_theme("T3")
    theme_4 = add_theme("T4")

    a1 = _shortlisted(add_article, add_article_theme, source_a, "a1", 0.90, theme_1, window_point)
    a2 = _shortlisted(add_article, add_article_theme, source_a, "a2", 0.80, theme_2, window_point)
    a3 = _shortlisted(add_article, add_article_theme, source_a, "a3", 0.70, theme_3, window_point)
    b1 = _shortlisted(add_article, add_article_theme, source_b, "b1", 0.85, theme_1, window_point)
    b2 = _shortlisted(add_article, add_article_theme, source_b, "b2", 0.75, theme_1, window_point)
    c1 = _shortlisted(add_article, add_article_theme, source_c, "c1", 0.65, theme_4, window_point)
    d1 = _shortlisted(add_article, add_article_theme, source_d, "d1", 0.60, theme_1, window_point)

    start, end, _period = window
    picked = select_daily(conn, start, end)
    picked_ids = [item["id"] for item in picked]

    assert len(picked) == 5
    assert picked_ids == [a1, b1, a2, b2, c1]
    assert a3 not in picked_ids  # source A already has 2
    assert d1 not in picked_ids  # theme T1 already has 3

    per_source = {}
    per_theme = {}
    for item in picked:
        per_source[item["source_id"]] = per_source.get(item["source_id"], 0) + 1
        per_theme[item["theme_id"]] = per_theme.get(item["theme_id"], 0) + 1
    assert max(per_source.values()) <= 2
    assert max(per_theme.values()) <= 3


def test_select_daily_ignores_articles_outside_window(
    conn, add_source, add_theme, add_article, add_article_theme, window
):
    source = add_source(rank=5)
    theme = add_theme("T1")
    _shortlisted(
        add_article,
        add_article_theme,
        source,
        "inside",
        1.0,
        theme,
        "2020-01-01T12:00:00+00:00",
    )
    start, end, _period = window
    assert select_daily(conn, start, end) == []


def test_post_daily_is_idempotent(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")

    source = add_source(rank=5)
    theme = add_theme("T1")
    article_id = add_article(
        source, "Manchete do dia", stage="shortlisted", score=1.0, first_seen_at=window_point
    )
    add_article_theme(article_id, theme, 1.0)

    sent = []
    monkeypatch.setattr(
        post_daily.telegram,
        "send_message",
        lambda chat_id, text: sent.append((chat_id, text)) or "77",
    )
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    assert post_daily.main([]) == 0
    assert len(sent) == 1
    assert sent[0][0] == "-100123"
    assert "Manchete do dia" in sent[0][1]
    assert "art_" not in sent[0][1]
    assert "Versão completa" not in sent[0][1]

    # Second run: UNIQUE(kind, period) conflict -> silent no-op.
    assert post_daily.main([]) == 0
    assert len(sent) == 1

    post = conn.execute("SELECT * FROM posts").fetchone()
    assert post["status"] == "sent"
    assert post["message_id"] == "77"
    assert post["sent_at"] is not None
    article_message_id = conn.execute(
        "SELECT message_id FROM articles WHERE id = ?", (article_id,)
    ).fetchone()[0]
    assert article_message_id == "77"
    posted_at = conn.execute(
        "SELECT posted_at FROM articles WHERE id = ?", (article_id,)
    ).fetchone()[0]
    assert posted_at is not None


def test_post_daily_requires_channel_id(conn, monkeypatch):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.delenv("CN_CHANNEL_ID", raising=False)

    assert post_daily.main([]) == 1


def test_post_daily_dry_run_prints_without_claiming(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
    capsys,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.delenv("CN_CHANNEL_ID", raising=False)

    source = add_source(rank=5)
    theme = add_theme("T1")
    article_id = add_article(
        source, "Manchete teste", stage="shortlisted", score=0.5, first_seen_at=window_point
    )
    add_article_theme(article_id, theme, 1.0)

    assert post_daily.main(["--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "Manchete teste" in output
    assert "dry-run" in output
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0


def _daily_setup(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
    count=2,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")

    source = add_source(rank=5)
    theme = add_theme("T1")
    ids = []
    for index in range(count):
        article_id = add_article(
            source,
            f"Manchete {index}",
            stage="shortlisted",
            score=1.0 - index / 10,
            first_seen_at=window_point,
        )
        add_article_theme(article_id, theme, 1.0)
        ids.append(article_id)
    return ids


def test_ensure_accessible_skips_already_processed_items(monkeypatch):
    calls = []

    def fake_process(conn, article_id, lock_wait=None):
        calls.append(article_id)
        return {"article_id": article_id, "status": "processed", "processed": True}

    monkeypatch.setattr(post_daily.accessibility, "process_article", fake_process)

    items = [
        {"id": 1, "stage": "processed"},
        {"id": 2, "stage": "shortlisted"},
        {"id": 3, "stage": "shortlisted"},
    ]
    post_daily._ensure_accessible(object(), items)

    assert calls == [2, 3]


def test_ensure_accessible_bounds_total_lock_wait_after_first_timeout(monkeypatch):
    """After one lock-timeout skip the remaining items must not wait again.

    Only the first item may wait ``MAX_LOCK_WAIT_SECONDS`` for the synthesis
    lock; once that wait times out the rest get ``lock_wait=0`` (a single
    non-blocking attempt) so the whole post waits at most one full timeout.
    """
    calls = []

    def fake_process(conn, article_id, lock_wait=None):
        calls.append((article_id, lock_wait))
        lock_skipped = article_id == 1
        return {
            "article_id": article_id,
            "status": "partial" if lock_skipped else "processed",
            "processed": not lock_skipped,
            "lock_skipped": lock_skipped,
        }

    monkeypatch.setattr(post_daily.accessibility, "process_article", fake_process)

    items = [
        {"id": 1, "stage": "shortlisted"},
        {"id": 2, "stage": "shortlisted"},
        {"id": 3, "stage": "shortlisted"},
    ]
    post_daily._ensure_accessible(object(), items)

    max_wait = post_daily.accessibility.MAX_LOCK_WAIT_SECONDS
    assert calls == [(1, max_wait), (2, 0), (3, 0)]


def test_post_daily_processes_unprocessed_items_before_sending(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
):
    ids = _daily_setup(
        conn,
        add_source,
        add_theme,
        add_article,
        add_article_theme,
        window_point,
        monkeypatch,
    )
    events = []

    def fake_process(conn, article_id, lock_wait=None):
        events.append(("process", article_id))
        conn.execute(
            "UPDATE articles SET summary_pt = ?, stage = 'processed' WHERE id = ?",
            (f"Resumo {article_id}. Segunda frase.", article_id),
        )
        conn.commit()
        return {
            "article_id": article_id,
            "status": "processed",
            "processed": True,
        }

    def fake_send(chat_id, text):
        events.append(("send", chat_id, text))
        return "77"

    monkeypatch.setattr(post_daily.accessibility, "process_article", fake_process)
    monkeypatch.setattr(post_daily.telegram, "send_message", fake_send)
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    assert post_daily.main([]) == 0

    processed = [event[1] for event in events if event[0] == "process"]
    assert processed == ids

    first_send = next(i for i, event in enumerate(events) if event[0] == "send")
    assert all(
        i < first_send for i, event in enumerate(events) if event[0] == "process"
    )

    sent_text = " ".join(event[2] for event in events if event[0] == "send")
    for article_id in ids:
        assert f"Resumo {article_id}" in sent_text


def test_post_daily_continues_when_accessibility_fails(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
):
    ids = _daily_setup(
        conn,
        add_source,
        add_theme,
        add_article,
        add_article_theme,
        window_point,
        monkeypatch,
    )
    first, second = ids
    calls = []
    sent = []

    def fake_process(conn, article_id, lock_wait=None):
        calls.append(article_id)
        if article_id == first:
            raise RuntimeError("LLM/TTS exploded")
        return {
            "article_id": article_id,
            "status": "processed",
            "processed": True,
        }

    monkeypatch.setattr(post_daily.accessibility, "process_article", fake_process)
    monkeypatch.setattr(
        post_daily.telegram,
        "send_message",
        lambda chat_id, text: sent.append((chat_id, text)) or "77",
    )
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    assert post_daily.main([]) == 0

    assert calls == [first, second]
    assert len(sent) == 2


def test_post_daily_dry_run_does_not_process_or_write(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
    capsys,
):
    ids = _daily_setup(
        conn,
        add_source,
        add_theme,
        add_article,
        add_article_theme,
        window_point,
        monkeypatch,
    )
    calls = []

    def fake_process(conn, article_id, lock_wait=None):
        calls.append(article_id)
        conn.execute(
            "UPDATE articles SET summary_pt = ? WHERE id = ?",
            (f"Resumo {article_id}.", article_id),
        )
        conn.commit()
        return {
            "article_id": article_id,
            "status": "processed",
            "processed": True,
        }

    monkeypatch.setattr(post_daily.accessibility, "process_article", fake_process)

    assert post_daily.main(["--dry-run"]) == 0

    assert calls == []
    output = capsys.readouterr().out
    assert "dry-run" in output
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0


def test_daily_window_is_18_to_18_sao_paulo():
    from datetime import datetime, timezone

    now = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)  # 18:00 in Sao Paulo
    start, end, period = daily_window(now)
    assert period == "2026-12-04"
    assert start == "2026-12-03T21:00:00+00:00"
    assert end == "2026-12-04T21:00:00+00:00"


def test_select_daily_selects_shortlisted_and_processed(
    conn, add_source, add_theme, add_article, add_article_theme, window_point
):
    """The 16:30 accessibility cron moves items to 'processed'; they must post."""
    source = add_source(rank=5)
    theme = add_theme("T1")
    processed = add_article(
        source, "já processado", stage="processed", score=0.9, first_seen_at=window_point
    )
    add_article_theme(processed, theme, 1.0)
    shortlisted = _shortlisted(
        add_article, add_article_theme, source, "curto", 0.8, theme, window_point
    )

    picked_ids = [item["id"] for item in select_daily(conn)]
    assert picked_ids == [processed, shortlisted]


def test_select_daily_skips_articles_already_posted(
    conn, add_source, add_theme, add_article, add_article_theme, window_point
):
    source = add_source(rank=5)
    theme = add_theme("T1")
    kept = _shortlisted(
        add_article, add_article_theme, source, "novo", 0.9, theme, window_point
    )
    posted = _shortlisted(
        add_article, add_article_theme, source, "já postado", 1.0, theme, window_point
    )
    conn.execute(
        "UPDATE articles SET posted_at = ? WHERE id = ?",
        ("2026-12-04T21:00:00+00:00", posted),
    )
    conn.commit()

    picked_ids = [item["id"] for item in select_daily(conn)]
    assert picked_ids == [kept]


def test_select_daily_uses_recency_cutoff_instead_of_fixed_window(
    conn, add_source, add_theme, add_article, add_article_theme
):
    """16:00-18:00 articles fetched at 20:00 must stay selectable the next day."""
    from datetime import datetime, timedelta, timezone

    from lib.util import iso_utc

    now = datetime.now(timezone.utc)
    source = add_source(rank=5)
    theme = add_theme("T1")

    # Published 2h ago (the old 16:00-18:00 gap), fetched one hour later.
    late_gap = add_article(
        source,
        "publicado entre 16h e 18h",
        stage="shortlisted",
        score=0.9,
        published_at=iso_utc(now - timedelta(hours=2)),
        first_seen_at=iso_utc(now - timedelta(hours=1)),
    )
    add_article_theme(late_gap, theme, 1.0)

    # No published_at -> first_seen fallback, 40h ago -> still selectable.
    old_seen = add_article(
        source,
        "visto há 40h",
        stage="shortlisted",
        score=0.8,
        published_at=None,
        first_seen_at=iso_utc(now - timedelta(hours=40)),
    )
    add_article_theme(old_seen, theme, 1.0)

    # Published 60h ago -> outside the 48h recency cutoff.
    stale = add_article(
        source,
        "publicado há 60h",
        stage="shortlisted",
        score=0.7,
        published_at=iso_utc(now - timedelta(hours=60)),
        first_seen_at=iso_utc(now - timedelta(hours=1)),
    )
    add_article_theme(stale, theme, 1.0)

    picked_ids = [item["id"] for item in select_daily(conn)]
    assert late_gap in picked_ids
    assert old_seen in picked_ids
    assert stale not in picked_ids


def test_claim_post_reuses_failed_row_for_retry(conn):
    cursor = conn.execute(
        "INSERT INTO posts (kind, period, chat_id, status) VALUES (?, ?, ?, 'failed')",
        ("daily", "2026-12-05", "-100"),
    )
    conn.commit()

    post_id = claim_post(conn, "daily", "2026-12-05", "-100")

    assert post_id == cursor.lastrowid
    row = conn.execute(
        "SELECT status, chat_id FROM posts WHERE id = ?", (post_id,)
    ).fetchone()
    assert row["status"] == "sending"


def test_claim_post_still_returns_none_for_sent_row(conn):
    conn.execute(
        "INSERT INTO posts (kind, period, chat_id, status) VALUES (?, ?, ?, 'sent')",
        ("daily", "2026-12-05", "-100"),
    )
    conn.commit()

    assert claim_post(conn, "daily", "2026-12-05", "-100") is None


def test_failed_daily_run_can_retry_and_only_sends_unposted_items(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    source = add_source(rank=5)
    theme = add_theme("T1")
    first = add_article(
        source, "Primeira", stage="processed", score=1.0, first_seen_at=window_point
    )
    second = add_article(
        source, "Segunda", stage="processed", score=0.9, first_seen_at=window_point
    )
    add_article_theme(first, theme, 1.0)
    add_article_theme(second, theme, 1.0)

    sent = []
    fail_on_second = {"value": True}

    def fake_send(chat_id, text):
        if fail_on_second["value"] and "Segunda" in text:
            raise RuntimeError("network down")
        sent.append(text)
        return str(len(sent))

    monkeypatch.setattr(post_daily.telegram, "send_message", fake_send)

    assert post_daily.main([]) == 1
    assert conn.execute("SELECT status FROM posts").fetchone()["status"] == "failed"
    assert conn.execute(
        "SELECT posted_at FROM articles WHERE id = ?", (first,)
    ).fetchone()["posted_at"] is not None

    fail_on_second["value"] = False
    sent.clear()

    assert post_daily.main([]) == 0
    assert len(sent) == 1
    assert "Segunda" in sent[0]
    assert conn.execute("SELECT status FROM posts").fetchone()["status"] == "sent"


def test_send_loop_skips_item_posted_concurrently(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    window_point,
    monkeypatch,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    source = add_source(rank=5)
    theme = add_theme("T1")
    first = add_article(
        source, "Primeira", stage="processed", score=1.0, first_seen_at=window_point
    )
    second = add_article(
        source, "Segunda", stage="processed", score=0.9, first_seen_at=window_point
    )
    add_article_theme(first, theme, 1.0)
    add_article_theme(second, theme, 1.0)
    conn.execute(
        "UPDATE articles SET posted_at = '2026-12-05T12:00:00+00:00' WHERE id = ?",
        (first,),
    )
    conn.commit()

    items = [
        dict(conn.execute("SELECT * FROM articles WHERE id = ?", (first,)).fetchone()),
        dict(conn.execute("SELECT * FROM articles WHERE id = ?", (second,)).fetchone()),
    ]
    monkeypatch.setattr(post_daily, "select_daily", lambda *a, **k: items)

    sent = []
    monkeypatch.setattr(
        post_daily.telegram,
        "send_message",
        lambda chat_id, text: sent.append(text) or str(len(sent)),
    )

    assert post_daily.main([]) == 0
    assert len(sent) == 1
    assert "Segunda" in sent[0]


def test_dry_run_does_not_run_accessibility(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)

    source = add_source(rank=5)
    theme = add_theme("T1")
    article = add_article(
        source, "Manchete", stage="shortlisted", score=1.0, first_seen_at=window_point
    )
    add_article_theme(article, theme, 1.0)

    calls = []
    monkeypatch.setattr(
        post_daily.accessibility,
        "process_article",
        lambda *a, **k: calls.append(a),
    )

    assert post_daily.main(["--dry-run"]) == 0
    assert calls == []


def test_select_daily_skips_inactive_sources(
    conn, add_source, add_theme, add_article, add_article_theme, window_point
):
    live = add_source(rank=5)
    dead = add_source(rank=5)
    conn.execute("UPDATE sources SET active = 0 WHERE id = ?", (dead,))
    conn.commit()
    theme = add_theme("T1")
    kept = _shortlisted(add_article, add_article_theme, live, "vivo", 0.5, theme, window_point)
    _shortlisted(add_article, add_article_theme, dead, "morto", 0.9, theme, window_point)

    assert [i["id"] for i in select_daily(conn)] == [kept]


def test_select_daily_returns_nothing_when_no_candidates(conn):
    assert select_daily(conn) == []


def test_post_daily_prints_line_when_period_already_claimed(
    conn, add_source, add_theme, add_article, add_article_theme, window_point, monkeypatch, capsys
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    source = add_source(rank=5)
    theme = add_theme("T1")
    art = add_article(source, "novo", stage="shortlisted", score=1.0, first_seen_at=window_point)
    add_article_theme(art, theme, 1.0)
    _start, _end, period = daily_window()
    claim_post(conn, "daily", period, "-100123")
    conn.execute("UPDATE posts SET status = 'sent'")
    conn.commit()
    sent = []
    monkeypatch.setattr(post_daily.telegram, "send_message", lambda *a: sent.append(a) or "1")

    assert post_daily.main([]) == 0
    assert sent == []
    assert f"already posted today (period {period})" in capsys.readouterr().out


def test_post_daily_passes_regional_allowlist(conn, monkeypatch):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    seen = {}
    monkeypatch.setattr(
        post_daily, "select_daily", lambda *a, **kw: seen.update(kw) or []
    )

    assert post_daily.main(["--dry-run"]) == 0
    assert "Sumauma" in seen["regional_sources"]
    assert "Mídia Indígena" not in seen["regional_sources"]


def test_post_daily_reports_posted_items(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch, capsys,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setattr(post_daily.time, "sleep", lambda _seconds: None)

    source = add_source(rank=5)
    theme = add_theme("T1")
    art = add_article(
        source, "Manchete", stage="shortlisted", score=1.0, first_seen_at=window_point
    )
    add_article_theme(art, theme, 1.0)
    monkeypatch.setattr(
        post_daily.telegram, "send_message", lambda *a, **k: "77"
    )

    assert post_daily.main([]) == 0
    output = capsys.readouterr().out
    assert "posted 1 items (message ids 77)" in output


def test_post_daily_reports_empty_selection(
    conn, monkeypatch, capsys
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")

    assert post_daily.main([]) == 0
    assert "no qualifying items today (gate excluded 0)" in capsys.readouterr().out


def test_post_daily_reports_gate_excluded_count(
    conn, add_source, add_theme, add_article, add_article_theme, window_point,
    monkeypatch, tmp_path, capsys,
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_REGION_GATE", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    source = add_source(name="National", rank=5)
    theme = add_theme("T1")
    art = add_article(
        source, "nacional", stage="shortlisted", score=0.9,
        first_seen_at=window_point, region_amazon=0, region_conf=0.5,
    )
    add_article_theme(art, theme, 1.0)

    assert post_daily.main([]) == 0
    output = capsys.readouterr().out
    assert "no qualifying items today (gate excluded 1)" in output


# --- weekly v1.2.2 render rules and the daily pin ----------------------------


def test_format_item_pins_daily_render_rules():
    """The daily digest keeps relative dates but shares the source cleanup.

    The weekday demotion is a weekly-only fix (the weekly recap is compiled
    before posting and goes stale); the daily meta line strips the internal
    feed-name suffix with the same shared helper the weekly meta uses.
    """
    item = {
        "title_pt": "Manchete",
        "summary_pt": "Audiência acontece nesta sexta-feira (4). Segunda frase.",
        "source_name": "Agência Brasil — Últimas",
        "theme_name": "Tema",
    }

    text = post_daily.format_item(item)

    assert "nesta sexta-feira (4)" in text  # NOT demoted in the daily
    assert "Agência Brasil — Últimas" not in text
    assert "Agência Brasil · Tema" in text
