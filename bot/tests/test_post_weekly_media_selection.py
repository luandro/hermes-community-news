"""Media retries must reuse the text recap's stored item selection.

The weekly photos and podcast number their output against the text recap
(``N · Título`` captions, ``Notícia N`` dialogue turns).  A rerun inside the
staleness window re-selects from a database that may have drifted since the
text went out (new processed items, the window edge moved), so the media
would no longer match the already-posted recap.  The sent recap's item ids
are therefore persisted on the ``posts`` row and media steps rehydrate that
exact list instead of re-selecting.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from bin import post_weekly
from lib import db
from lib.util import iso_utc

# From tests/test_weekly_photos.py: a structurally valid 2x2 JPEG.
JPEG_BYTES = (
    b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
    b'\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\t\t\x08\n'
    b'\x0c\x14\r\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d'
    b'\x1a\x1c\x1c $.\' ",#\x1c\x1c(7),01444\x1f\'9=82<.342'
    b'\xff\xdb\x00C\x01\t\t\t\x0c\x0b\x0c\x18\r\r\x182!\x1c!222222222222'
    b'22222222222222222222222222222222222222\xff\xc0\x00\x11\x08\x00\x02'
    b'\x00\x02\x03\x01"\x00\x02\x11\x01\x03\x11\x01\xff\xc4\x00\x1f\x00'
    b'\x00\x01\x05\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00'
    b'\x01\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xc4\x00\xb5\x10\x00\x02'
    b'\x01\x03\x03\x02\x04\x03\x05\x05\x04\x04\x00\x00\x01}\x01\x02\x03\x00'
    b'\x04\x11\x05\x12!1A\x06\x13Qa\x07"q\x142\x81\x91\xa1\x08#B\xb1\xc1'
    b'\x15R\xd1\xf0$3br\x82\t\n\x16\x17\x18\x19\x1a%&\'()*456789:CDEFGHIJ'
    b'STUVWXYZcdefghijstuvwxyz\x83\x84\x85\x86\x87\x88\x8a\x92\x93\x94'
    b'\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3'
    b'\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca\xd2'
    b'\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe1\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9'
    b'\xea\xf1\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xc4\x00\x1f\x01\x00'
    b'\x03\x01\x01\x01\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x01'
    b'\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xc4\x00\xb5\x11\x00\x02\x01'
    b'\x02\x04\x04\x03\x04\x07\x05\x04\x04\x00\x01\x02w\x00\x01\x02\x03\x11'
    b'\x04\x05!1\x06\x12AQ\x07aq\x13"2\x81\x08\x14B\x91\xa1\xb1\xc1\t#3R'
    b'\xf0\x15br\xd1\n\x16$4\xe1\xf1\x17\x18\x19\x1a&\'()*56789:CDEFGHIJ'
    b'STUVWXYZcdefghijstuvwxyz\x82\x83\x84\x85\x86\x87\x88\x8a\x92\x93'
    b'\x94\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2'
    b'\xb3\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca'
    b'\xd2\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9'
    b'\xea\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xda\x00\x0c\x03\x01\x00'
    b'\x02\x11\x03\x11\x00?\x00\xe4h\xa2\x8a\xf2\x8f\xd2\xcf\xff\xd9'
)


def _processed(
    add_article, add_article_theme, source_id, theme_id, when, title, score, url
):
    article_id = add_article(
        source_id,
        title,
        stage="processed",
        score=score,
        first_seen_at=when,
        title_pt=f"PT {title}",
        summary_pt=f"Primeira frase de {title}. Segunda frase ignorada.",
        images=[url],
    )
    add_article_theme(article_id, theme_id, 1.0)
    return article_id


def _media_env(conn, monkeypatch, add_source, add_theme):
    """Isolate the text step: both media env gates off for the first run."""
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "0")
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "0")
    source = add_source(name="Fonte A")
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    return source, theme, when


def _fake_sends(monkeypatch, tmp_path):
    """Fake every telegram/TTS seam, capturing what the media steps get."""
    downloads, albums, texts, voices = [], [], [], []

    def fake_download(url):
        downloads.append(url)
        return JPEG_BYTES

    def fake_synthesize(items, period, out_dir):
        voices.append([item["id"] for item in items])
        return str(tmp_path / "weekly.ogg")

    monkeypatch.setattr(post_weekly, "_download_photo", fake_download)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: texts.append(text) or "500",
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_media_group",
        lambda chat_id, photos: albums.append(photos) or ["81"] * len(photos),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_voice",
        lambda chat_id, path, **kwargs: "90",
    )
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast", fake_synthesize
    )
    return downloads, albums, texts, voices


def _seed_three(
    conn, monkeypatch, add_source, add_theme, add_article, add_article_theme
):
    """Three processed items, ranking order A (1.0) > B (0.9) > C (0.8)."""
    source, theme, when = _media_env(conn, monkeypatch, add_source, add_theme)
    ids = [
        _processed(
            add_article, add_article_theme, source, theme, when,
            f"Letra {name}", score, f"https://img.test/{name}.jpg",
        )
        for name, score in (("a", 1.0), ("b", 0.9), ("c", 0.8))
    ]
    return ids


def _weekly_row(conn):
    return conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly'"
    ).fetchone()


# --- persist ---------------------------------------------------------------


def test_text_send_persists_ordered_ids_on_the_weekly_row(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    tmp_path
):
    ids = _seed_three(
        conn, monkeypatch, add_source, add_theme, add_article, add_article_theme
    )
    _fake_sends(monkeypatch, tmp_path)

    assert post_weekly.main([]) == 0

    row = _weekly_row(conn)
    assert row["status"] == "sent"
    # Score order (1.0, 0.9, 0.8), i.e. the order the recap numbered them.
    assert json.loads(row["selection"]) == ids


# --- retained selection (post-trim) ----------------------------------------


def test_trimmed_items_stay_out_of_selection_photos_and_podcast(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    tmp_path
):
    """The recap's budget may drop tail items; media must drop them too.

    ``build_message`` only renders what fits, so the ids persisted to
    ``posts.selection`` -- and the lists handed to photos and the podcast --
    must be exactly the RETAINED items, in recap order.  Otherwise captions
    number items the live recap never showed.
    """
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "1")
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "1")
    sources = [add_source(name=f"Fonte {i}") for i in range(4)]
    themes = [add_theme(f"T{i}") for i in range(4)]
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    # 12 seeded, select_weekly caps at 10: long titles push the rendered
    # recap past 4096, so the budget must drop tail items from the text.
    ids = [
        add_article(
            sources[index % 4],
            f"Titulo {index:02d}",
            stage="processed",
            score=1.0 - index / 100,
            first_seen_at=when,
            title_pt=f"PT item{index:02d} " + "x" * 400,
            images=[f"https://img.test/i{index:02d}.jpg"],
        )
        for index in range(12)
    ]
    for index, article_id in enumerate(ids):
        add_article_theme(article_id, themes[index % 4], 1.0)
    downloads, albums, texts, voices = _fake_sends(monkeypatch, tmp_path)

    assert post_weekly.main([]) == 0

    selected = ids[:10]  # what select_weekly ranked for this week
    row = _weekly_row(conn)
    stored = json.loads(row["selection"])
    # Persisted ids == retained ids: a ranked prefix, strictly smaller than
    # the selection because the recap budget dropped tail items.
    assert stored == selected[: len(stored)]
    assert len(stored) < len(selected)
    # Photos and the podcast got exactly the retained items, same order.
    assert downloads == [
        f"https://img.test/i{index:02d}.jpg" for index in range(len(stored))
    ]
    assert voices == [stored]
    # The recap text matches: first retained item present, dropped tail absent.
    assert "PT item00" in texts[0]
    assert "PT item09" not in texts[0]
    assert len(texts[0]) <= 4096


# --- rerun -----------------------------------------------------------------


def test_rerun_with_empty_pool_uses_stored_ids_not_a_fresh_ranking(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    tmp_path
):
    ids = _seed_three(
        conn, monkeypatch, add_source, add_theme, add_article, add_article_theme
    )
    downloads, albums, texts, voices = _fake_sends(monkeypatch, tmp_path)

    assert post_weekly.main([]) == 0  # text sent, media gates off
    assert len(texts) == 1

    # Drift: every selected item slides out of the (moving) window, so a
    # fresh select_weekly returns nothing on the rerun.
    out_of_window = iso_utc(datetime.now(timezone.utc) - timedelta(days=8))
    conn.execute(
        "UPDATE articles SET first_seen_at = ? WHERE id IN (?, ?, ?)",
        (out_of_window, *ids),
    )
    conn.commit()
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "1")
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "1")

    assert post_weekly.main([]) == 0

    assert len(texts) == 1  # the recap itself is never resent
    # Photos and the podcast both used the STORED ids, in stored order.
    assert downloads == [
        "https://img.test/a.jpg", "https://img.test/b.jpg",
        "https://img.test/c.jpg",
    ]
    assert [caption for _d, _f, caption in albums[0]] == [
        "📸 Fotos da semana\n1 · PT Letra a — Fonte A",
        "2 · PT Letra b — Fonte A",
        "3 · PT Letra c — Fonte A",
    ]
    assert voices == [ids]


def test_purged_id_uses_survivors_in_stored_order_without_reranking(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    tmp_path
):
    ids = _seed_three(
        conn, monkeypatch, add_source, add_theme, add_article, add_article_theme
    )
    id_a, id_b, id_c = ids
    downloads, albums, texts, voices = _fake_sends(monkeypatch, tmp_path)

    assert post_weekly.main([]) == 0  # selection: [a, b, c]

    # Purge b; bump c's score so any fresh re-rank would put c BEFORE a.
    conn.execute("DELETE FROM articles WHERE id = ?", (id_b,))
    conn.execute("UPDATE articles SET score = 9.9 WHERE id = ?", (id_c,))
    conn.commit()
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "1")

    assert post_weekly.main([]) == 0

    # Survivors only, stored order (a before c), never the re-ranked order.
    assert downloads == ["https://img.test/a.jpg", "https://img.test/c.jpg"]
    assert [caption for _d, _f, caption in albums[0]][-1] == (
        "2 · PT Letra c — Fonte A"
    )


def test_legacy_row_without_selection_keeps_fresh_select(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    tmp_path
):
    ids = _seed_three(
        conn, monkeypatch, add_source, add_theme, add_article, add_article_theme
    )
    source_b = add_source(name="Fonte B")
    theme = conn.execute("SELECT id FROM themes LIMIT 1").fetchone()[0]
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    new_id = _processed(
        add_article, add_article_theme, source_b, theme, when,
        "Novidade", 2.0, "https://img.test/novo.jpg",
    )
    downloads, albums, texts, voices = _fake_sends(monkeypatch, tmp_path)

    assert post_weekly.main([]) == 0
    # Simulate a row written before the selection column existed.
    conn.execute("UPDATE posts SET selection = NULL WHERE kind = 'weekly'")
    conn.commit()
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "1")

    assert post_weekly.main([]) == 0

    # No stored selection: the media follow the fresh ranking, whose top
    # item is the new high-score article.
    assert downloads[0] == "https://img.test/novo.jpg"
    assert [caption for _d, _f, caption in albums[0]][0] == (
        "📸 Fotos da semana\n1 · PT Novidade — Fonte B"
    )


# --- migration -------------------------------------------------------------


def test_migration_adds_selection_column_to_old_posts_table(tmp_path):
    path = tmp_path / "legacy-posts.sqlite"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE posts (
            id         INTEGER PRIMARY KEY,
            kind       TEXT,
            period     TEXT,
            chat_id    TEXT,
            message_id TEXT,
            status     TEXT,
            sent_at    TEXT,
            UNIQUE (kind, period)
        )
        """
    )
    legacy.execute(
        "INSERT INTO posts (kind, period, chat_id, status)"
        " VALUES ('weekly', '2026-W48', '-100123', 'sent')"
    )
    legacy.commit()
    legacy.close()

    conn = db.connect(path)
    try:
        db.ensure_schema(conn)
        db.ensure_schema(conn)
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(posts)")]
        assert columns.count("selection") == 1
        # Pre-existing rows survive with a NULL selection.
        row = conn.execute(
            "SELECT selection FROM posts WHERE period = '2026-W48'"
        ).fetchone()
        assert row["selection"] is None
    finally:
        conn.close()
