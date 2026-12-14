"""Weekly recap: window, selection, one-message formatting and idempotency."""

from __future__ import annotations

import html
import re
import signal
from datetime import datetime, timedelta, timezone

import pytest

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


def test_build_message_long_urls_do_not_drive_trimming():
    """Telegram counts the RENDERED text, so URLs must not drive trimming.

    Ten linked items with ~400-character article URLs serialize far over
    4096, but the rendered message (tags stripped, entities unescaped) is
    a fraction of the limit: every item and every full summary must stay.
    """
    items = [
        {
            "title_pt": f"Manchete {i:02d}",
            # Short first sentence: at HEAD the trim loop drops (never
            # merely shortens) summaries this small, so the failing run
            # ends on an assertion instead of the 41-char trim floor's
            # infinite loop.
            "summary_pt": "Resumo curto da materia. Ignorado.",
            "source_name": "Fonte",
            "theme_name": "Tema",
            "url": "https://example.test/" + "u" * 380 + f"/{i}",
        }
        for i in range(10)
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    rendered = html.unescape(re.sub(r"<[^>]*>", "", text))
    assert len(rendered) < telegram.TELEGRAM_LIMIT  # fits what Telegram counts
    assert len(text) <= telegram.TELEGRAM_LIMIT  # serialized backstop holds
    assert all(f"Manchete {i:02d}" in text for i in range(10))  # nothing dropped
    # Summaries survive whole: the budget never touched them.
    assert "Resumo curto da materia" in text


def test_build_recap_retained_matches_numbered_items_when_quotes_inflate_serialized():
    """Retained items must equal the numbered entries the recap text shows.

    Straight quotes survive rendering as one character but serialize as
    ``&quot;`` (six), so a quote-heavy recap can fit the RENDERED budget
    while its unlinked serialization still overflows 4096.  The trim loops
    must budget against that serialized length: otherwise they stop early,
    the backstop re-render still overflows, the raw slice cuts trailing
    items out of the text -- and ``retained`` keeps them, so photos and
    podcast media reference items the channel never saw.
    """
    items = [
        {
            "title_pt": '"' * 60,
            "source_name": "Fonte " + "f" * 260,
            "url": "https://example.test/quotes",
        }
        for _ in range(10)
    ]

    text, retained = post_weekly.build_recap(items, *_window_datetimes())

    numbered = re.findall(r"\n\d+\. ", text)
    assert len(retained) == len(numbered)
    rendered = html.unescape(re.sub(r"<[^>]*>", "", text))
    assert len(rendered) <= telegram.TELEGRAM_LIMIT
    assert len(text) <= telegram.TELEGRAM_LIMIT


def test_build_recap_normal_week_links_all_items_and_keeps_summaries():
    """A normal week is untouched by the serialized budget: links stay on."""
    items = [
        {
            "title_pt": f"Manchete {i:02d}",
            "summary_pt": f"Resumo integral da materia {i}. Ignorado.",
            "source_name": "Fonte",
            "theme_name": "Tema",
            "url": f"https://example.test/artigo/{i}",
        }
        for i in range(10)
    ]

    text, retained = post_weekly.build_recap(items, *_window_datetimes())

    assert len(retained) == 10
    assert text.count("<a href=") == 10
    assert all(f"Resumo integral da materia {i}" in text for i in range(10))
    assert re.findall(r"\n\d+\. ", text) == [f"\n{i}. " for i in range(1, 11)]


def test_build_message_summary_at_trim_floor_drops_instead_of_looping():
    """A 41-character summary re-trims to itself; it must drop instead.

    The floor ``summary[:max(40, len // 2)] + "…"`` reproduces a
    41-character summary forever, so a recap that still overflows at the
    floor would spin eternally instead of falling through to dropping the
    summary (then trailing items).
    """
    items = [
        {
            "title_pt": "T" * 60,
            "summary_pt": "Frase " + "m" * 54,  # one 60-char sentence
            "source_name": "Fonte",
            "url": "https://example.test/" + "u" * 90,
        }
        for _ in range(3)
    ]

    def _expired(_signum, _frame):
        raise AssertionError("build_message did not terminate")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.alarm(10)
    try:
        text = post_weekly.build_message(items, *_window_datetimes(), limit=200)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    assert len(text) <= 200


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
        lambda chat_id, text, parse_mode=None: sent.append((chat_id, text)) or "500",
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
        lambda chat_id, text, parse_mode=None: sent.append(text) or "501",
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

    def flaky(chat_id, text, parse_mode=None):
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


# --- HTML links in the text recap (phase-1 item 1) --------------------------


def _window_datetimes():
    start = datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)
    return start, end


def test_build_message_links_each_title_to_its_article():
    items = [
        {
            "title_pt": "Manchete",
            "summary_pt": "Primeira frase.",
            "url": "https://example.test/a",
        },
        {
            "title_pt": "Segunda",
            "summary_pt": "Outra frase.",
            "url": "http://example.test/b",
        },
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert text.startswith("📰 Resumo da semana (27/11–04/12)")  # header unchanged
    assert '1. <a href="https://example.test/a">Manchete</a>' in text
    assert '2. <a href="http://example.test/b">Segunda</a>' in text


def test_build_message_escapes_html_in_title_summary_and_meta():
    items = [
        {
            "title_pt": 'Título <b> & "x"',
            "summary_pt": "Frase com <i> & 'aspas'.",
            "source_name": 'Fonte & <b> "F"',
            "theme_name": "Tema",
            "url": "https://example.test/a?b=1&c=2",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    # Stray markup from the article data can never break the message.
    assert "<b>" not in text and "<i>" not in text
    assert "Título &lt;b&gt; &amp; &quot;x&quot;</a>" in text
    assert "Frase com &lt;i&gt; &amp; &#x27;aspas&#x27;." in text
    assert "Fonte &amp; &lt;b&gt; &quot;F&quot; · Tema" in text
    # The href is attribute-escaped too: '&' in the query string must not
    # terminate as a raw ampersand inside the attribute.
    assert 'href="https://example.test/a?b=1&amp;c=2"' in text


@pytest.mark.parametrize("url", [None, "absent"], ids=["none", "absent"])
def test_build_message_without_url_keeps_plain_title(url):
    item = {"title_pt": "Manchete", "summary_pt": "Primeira frase."}
    if url != "absent":
        item["url"] = url

    text = post_weekly.build_message([item], *_window_datetimes())

    assert "1. Manchete" in text
    assert "<a " not in text


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "ftp://files.test/a", "data:text/html,hi"],
)
def test_build_message_drops_non_http_urls(url):
    items = [{"title_pt": "Manchete", "summary_pt": "Primeira frase.", "url": url}]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert "<a " not in text
    assert url not in text
    assert "1. Manchete" in text


@pytest.mark.parametrize("limit", [40, 42, 45, 50, 64, 80, 120])
def test_build_message_slice_never_ends_inside_a_tag_or_entity(limit):
    """The last-resort trim must not leave a dangling tag or entity.

    Telegram rejects a message whose HTML ends mid-tag or mid-entity, so
    the raw ``text[:limit]`` slice has to shed any trailing fragment.
    """
    items = [
        {
            "title_pt": "T" * 300,
            "summary_pt": "frase",
            "url": "https://example.test/a?b=1&c=2",
            "source_name": "Fonte",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes(), limit=limit)

    assert len(text) <= limit
    assert text.rfind("<") <= text.rfind(">")  # no dangling tag fragment
    assert not re.search(r"&[a-zA-Z0-9#]*$", text)  # no split HTML entity
    # Balanced anchors: a cut between <a href="..."> and </a> leaves the
    # opening tag intact (no dangling "<"), so the check above cannot see
    # it -- but Telegram still rejects the unclosed anchor.
    assert text.count("<a ") == text.count("</a>")


def test_build_message_slice_through_open_anchor_drops_anchors():
    """A cut inside a linked title must not leave the anchor open.

    When even one item overflows, the raw slice can land between
    ``<a href="...">`` and ``</a>``: both the ``<`` and the ``>`` of the
    opening tag precede the cut, so the dangling-tag guard passes while
    the anchor stays open. Telegram rejects that message and every retry
    rebuilds the same text, so the recap never posts. The fallback must
    re-render the surviving item with a plain, escaped title: zero
    anchors, nothing left to unbalance.
    """
    items = [
        {
            "title_pt": "Manchete " + "x" * 200,
            "summary_pt": "frase",
            "url": "https://example.test/article",
            "source_name": "Fonte",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes(), limit=120)

    assert len(text) <= 120
    assert "<a " not in text and "</a>" not in text
    assert text.count("<a ") == text.count("</a>")
    assert "1. Manchete" in text  # the item survives, unlinked


def test_post_weekly_text_send_uses_parse_mode_html(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "0")
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "0")
    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    article = add_article(
        source,
        "Linkada",
        stage="processed",
        score=1.0,
        first_seen_at=when,
        title_pt="PT Linkada",
        summary_pt="Frase. Outra.",
        url="https://example.test/article/9",
    )
    add_article_theme(article, theme, 1.0)

    posted = []

    def fake_post(method, payload, **kwargs):
        posted.append((method, payload))
        return {"ok": True, "result": {"message_id": 500}}

    monkeypatch.setattr(post_weekly.telegram, "_post", fake_post)

    assert post_weekly.main([]) == 0

    method, payload = posted[0]
    assert method == "sendMessage"
    assert payload.get("parse_mode") == "HTML"
    assert '<a href="https://example.test/article/9">PT Linkada</a>' in payload["text"]


# --- weekly v1.2.2: stale relative dates and internal feed names ------------


def test_build_message_demotes_nesta_weekday_in_summaries():
    """``nesta sexta-feira (4)`` goes stale by posting time; demote to ``na``.

    The recap is compiled before it is posted, so a relative date reads as
    THIS week at posting time.  The demotion is purely textual: the weekday
    and the tense around it are untouched.
    """
    items = [
        {
            "title_pt": "Manchete",
            "summary_pt": (
                "Audiência pública acontece nesta sexta-feira (4) em Belém. "
                "Segunda frase ignorada."
            ),
            "source_name": "Fonte",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert "na sexta-feira (4) em Belém" in text
    assert "nesta sexta-feira" not in text


@pytest.mark.parametrize(
    "summary,expected",
    [
        ("Evento nesta segunda-feira (7).", "na segunda-feira (7)"),
        ("Sessão Nesta Terça-Feira às 10h.", "Na Terça-Feira às 10h"),
        ("Reunião nesta terca-feira (2).", "na terca-feira (2)"),
        ("Plenária NESTA QUARTA (5).", "NA QUARTA (5)"),
        ("Caminhada neste sábado (6).", "no sábado (6)"),
        ("Feira neste domingo (7).", "no domingo (7)"),
        ("Coleta nesta quinta.", "na quinta."),
    ],
)
def test_build_message_demotion_variants(summary, expected):
    items = [{"title_pt": "Manchete", "summary_pt": summary}]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert expected in text


def test_build_message_keeps_nesta_before_non_weekdays():
    items = [
        {
            "title_pt": "Manchete",
            "summary_pt": "A cerca desta cidade e nesta região nada muda. Ok.",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert "nesta região" in text
    assert "desta cidade" in text


def test_build_message_strips_internal_feed_suffix_from_source():
    items = [
        {
            "title_pt": "Manchete",
            "summary_pt": "Frase.",
            "source_name": "Agência Brasil — Últimas",
            "theme_name": "Tema",
        }
    ]

    text = post_weekly.build_message(items, *_window_datetimes())

    assert "Agência Brasil · Tema" in text
    assert "Últimas" not in text
