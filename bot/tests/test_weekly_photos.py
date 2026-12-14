"""Weekly photo album: validation, album/single/skip, claims and gating."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx

from bin import post_weekly
from lib import telegram
from lib.select import claim_post, finish_post
from lib.util import iso_utc

# Pillow is not a project dependency, so the images are pinned literals of
# tiny real files (2x2, solid red) generated once with Pillow.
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
    b'STUVWXYZcdefghijstuvwxyz\x83\x84\x85\x86\x87\x88\x89\x8a\x92\x93\x94'
    b'\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2\xb3'
    b'\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca\xd2'
    b'\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe1\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9'
    b'\xea\xf1\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xc4\x00\x1f\x01\x00'
    b'\x03\x01\x01\x01\x01\x01\x01\x01\x01\x01\x00\x00\x00\x00\x00\x00\x01'
    b'\x02\x03\x04\x05\x06\x07\x08\t\n\x0b\xff\xc4\x00\xb5\x11\x00\x02\x01'
    b'\x02\x04\x04\x03\x04\x07\x05\x04\x04\x00\x01\x02w\x00\x01\x02\x03\x11'
    b'\x04\x05!1\x06\x12AQ\x07aq\x13"2\x81\x08\x14B\x91\xa1\xb1\xc1\t#3R'
    b'\xf0\x15br\xd1\n\x16$4\xe1%\xf1\x17\x18\x19\x1a&\'()*56789:CDEFGHIJ'
    b'STUVWXYZcdefghijstuvwxyz\x82\x83\x84\x85\x86\x87\x88\x89\x8a\x92\x93'
    b'\x94\x95\x96\x97\x98\x99\x9a\xa2\xa3\xa4\xa5\xa6\xa7\xa8\xa9\xaa\xb2'
    b'\xb3\xb4\xb5\xb6\xb7\xb8\xb9\xba\xc2\xc3\xc4\xc5\xc6\xc7\xc8\xc9\xca'
    b'\xd2\xd3\xd4\xd5\xd6\xd7\xd8\xd9\xda\xe2\xe3\xe4\xe5\xe6\xe7\xe8\xe9'
    b'\xea\xf2\xf3\xf4\xf5\xf6\xf7\xf8\xf9\xfa\xff\xda\x00\x0c\x03\x01\x00'
    b'\x02\x11\x03\x11\x00?\x00\xe4h\xa2\x8a\xf2\x8f\xd2\xcf\xff\xd9'
)
PNG_BYTES = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02'
    b'\x08\x02\x00\x00\x00\xfd\xd4\x9as\x00\x00\x00\x16IDATx\x9cc<!\xa7\xc1'
    b'\xc0\xc0\xc0\xc4\xc0\xc0\xc0\xc0\xc0\x00\x00\rr\x01\x129r\x85\xf2'
    b'\x00\x00\x00\x00IEND\xaeB`\x82'
)
GIF_BYTES = (
    b'GIF87a\x02\x00\x02\x00\x81\x00\x00\xc8\x1e(\x00\x00\x00\x00\x00\x00'
    b'\x00\x00\x00,\x00\x00\x00\x00\x02\x00\x02\x00\x00\x08\x06\x00\x01'
    b'\x08\x04\x10\x10\x00;'
)


def _processed_with_image(
    add_article, add_article_theme, source_id, title, score, theme_id, when, images
):
    article_id = add_article(
        source_id,
        title,
        stage="processed",
        score=score,
        first_seen_at=when,
        title_pt=f"PT {title}",
        summary_pt=f"Primeira frase de {title}. Segunda frase ignorada.",
        images=images if images else None,
    )
    add_article_theme(article_id, theme_id, 1.0)
    return article_id


# --- photo validation -----------------------------------------------------


def test_usable_photo_accepts_jpeg_and_png():
    assert post_weekly._usable_photo(JPEG_BYTES) == "jpeg"
    assert post_weekly._usable_photo(PNG_BYTES) == "png"


def test_usable_photo_rejects_garbage_gif_truncated_and_oversize():
    assert post_weekly._usable_photo(b"not an image at all") is None
    assert post_weekly._usable_photo(GIF_BYTES) is None
    assert post_weekly._usable_photo(JPEG_BYTES[:-2]) is None  # truncated: no EOI
    assert post_weekly._usable_photo(None) is None
    oversize = JPEG_BYTES + b"\x00" * post_weekly.PHOTO_MAX_BYTES
    assert post_weekly._usable_photo(oversize) is None


def test_usable_photo_rejects_png_with_invalid_dimensions():
    def png_with_dimensions(width, height):
        data = bytearray(PNG_BYTES)
        data[16:20] = width.to_bytes(4, "big")  # IHDR width
        data[20:24] = height.to_bytes(4, "big")  # IHDR height
        return bytes(data)

    # Width + height just past Telegram's 10000 limit: rejected.
    assert post_weekly._usable_photo(png_with_dimensions(5001, 5001)) is None
    # Extreme aspect ratio inside the sum limit: rejected.
    assert post_weekly._usable_photo(png_with_dimensions(2, 100)) is None
    # Sum exactly at the limit (2x2 case is covered by the accept test).
    assert post_weekly._usable_photo(png_with_dimensions(5000, 5000)) == "png"


def test_download_photo_aborts_oversize_stream_without_reading_it_all(monkeypatch):
    real_stream = httpx.stream
    chunk = b"\x00" * (1024 * 1024)
    served = []

    def serve():  # 12 MiB total; the cap is 10 MiB
        for _ in range(12):
            served.append(1)
            yield chunk

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=serve())
    )

    def streaming(method, url, **kwargs):
        return real_stream(method, url, transport=transport, **kwargs)

    def buffering_get(url, **kwargs):  # what a non-streaming fallback would do
        with httpx.Client(transport=transport) as client:
            return client.get(url, **kwargs)

    monkeypatch.setattr(post_weekly.httpx, "stream", streaming)
    monkeypatch.setattr(post_weekly.httpx, "get", buffering_get)

    assert post_weekly._download_photo("https://img.test/huge.jpg") is None
    assert len(served) < 12  # aborted mid-stream instead of buffering it all


# --- album / single / skip ------------------------------------------------


def _photo_env(conn, monkeypatch, add_source, add_theme):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    source = add_source(name="Fonte A")
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    return source, theme, when


def test_weekly_photos_sends_album_with_text_list_numbering(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg", "https://img.test/1b.jpg"],
    )
    _processed_with_image(
        add_article, add_article_theme, source, "Segunda", 0.9, theme, when,
        ["https://img.test/2a.png"],
    )

    texts, albums, singles, downloads, send_modes = [], [], [], [], []

    def fake_download(url):
        downloads.append(url)
        return PNG_BYTES if url.endswith(".png") else JPEG_BYTES

    monkeypatch.setattr(post_weekly, "_download_photo", fake_download)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: (
            send_modes.append(parse_mode) or texts.append(text) or "500"
        ),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_media_group",
        lambda chat_id, photos: albums.append(photos) or ["81", "82"],
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_photo",
        lambda chat_id, data, filename, caption=None: singles.append((data, caption)) or "83",
    )

    assert post_weekly.main([]) == 0

    # First image URL of each item, in ranking order.
    assert downloads == ["https://img.test/1a.jpg", "https://img.test/2a.png"]
    # Numbering matches the text list; titles link to the article URL and
    # the send is HTML (parse_mode), not plain text.
    assert '1. <a href="https://example.test/article/1">PT Primeira</a>' in texts[0]
    assert '2. <a href="https://example.test/article/2">PT Segunda</a>' in texts[0]
    assert send_modes == ["HTML"]
    assert len(albums) == 1 and not singles
    data_1, filename_1, caption_1 = albums[0][0]
    _data_2, _filename_2, caption_2 = albums[0][1]
    assert data_1 == JPEG_BYTES
    assert filename_1.endswith(".jpg")
    assert caption_1 == "📸 Fotos da semana\n1 · PT Primeira — Fonte A"
    assert caption_2 == "2 · PT Segunda — Fonte A"

    text_post = conn.execute("SELECT * FROM posts WHERE kind = 'weekly'").fetchone()
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert text_post["status"] == "sent"
    assert photo_post["status"] == "sent"
    assert photo_post["message_id"] == "81,82"
    assert photo_post["period"] == text_post["period"]


def test_weekly_photos_sends_single_when_exactly_one_usable(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )
    _processed_with_image(
        add_article, add_article_theme, source, "Segunda", 0.9, theme, when,
        ["https://img.test/2a.jpg"],
    )

    albums, singles = [], []

    def fake_download(url):
        return None if url.endswith("1a.jpg") else JPEG_BYTES

    monkeypatch.setattr(post_weekly, "_download_photo", fake_download)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_media_group",
        lambda chat_id, photos: albums.append(photos) or ["81"],
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_photo",
        lambda chat_id, data, filename, caption=None: singles.append(caption) or "83",
    )

    assert post_weekly.main([]) == 0

    assert not albums and len(singles) == 1
    # The surviving photo keeps the number of its item in the text list.
    assert singles[0] == "📸 Fotos da semana\n2 · PT Segunda — Fonte A"
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "sent"
    assert photo_post["message_id"] == "83"


def test_weekly_photos_skips_when_none_usable(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )
    _processed_with_image(
        add_article, add_article_theme, source, "Sem foto", 0.9, theme, when, None,
    )

    sends = []
    monkeypatch.setattr(
        post_weekly, "_download_photo", lambda url: GIF_BYTES  # rejected format
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_media_group",
        lambda chat_id, photos: sends.append("album") or ["81"],
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_photo",
        lambda chat_id, data, filename, caption=None: sends.append("single") or "83",
    )

    assert post_weekly.main([]) == 0

    assert sends == []
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "sent"
    assert photo_post["message_id"] is None
    assert "no usable photos" in capsys.readouterr().err


def test_weekly_photos_failure_marks_claim_failed_and_rerun_succeeds(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )

    texts = []
    attempts = {"n": 0}
    monkeypatch.setattr(post_weekly, "_download_photo", lambda url: JPEG_BYTES)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: texts.append(text) or "500",
    )

    def flaky_photo(chat_id, data, filename, caption=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            # A definite API rejection (status_code set): safe to retry.
            raise telegram.TelegramError("boom", status_code=400)
        return "84"

    monkeypatch.setattr(post_weekly.telegram, "send_photo", flaky_photo)

    assert post_weekly.main([]) == 0  # photo failure is a warning, not exit 1
    assert "photos failed: boom" in capsys.readouterr().err
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "failed"
    text_post = conn.execute("SELECT * FROM posts WHERE kind = 'weekly'").fetchone()
    assert text_post["status"] == "sent"

    # Rerun: text is already claimed, the failed photo claim is reused.
    assert post_weekly.main([]) == 0
    assert len(texts) == 1
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "sent"
    assert photo_post["message_id"] == "84"
    assert attempts["n"] == 2


def test_weekly_photos_skipped_when_recap_is_stale(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )

    downloads = []
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "0")  # first run: text only
    monkeypatch.setattr(
        post_weekly, "_download_photo",
        lambda url: downloads.append(url) or JPEG_BYTES,
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    assert post_weekly.main([]) == 0
    assert downloads == []

    # Age the text recap past WEEKLY_PHOTOS_STALENESS, then re-enable photos.
    stale = iso_utc(datetime.now(timezone.utc) - timedelta(hours=7))
    conn.execute(
        "UPDATE posts SET sent_at = ? WHERE kind = 'weekly'", (stale,)
    )
    conn.commit()
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "1")

    assert post_weekly.main([]) == 0

    assert downloads == []  # never got as far as downloading
    assert "stale" in capsys.readouterr().err
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM posts WHERE kind = 'weekly_photos'"
        ).fetchone()[0]
        == 0
    )


def test_weekly_photos_env_gate_off_disables_send(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )

    downloads = []
    monkeypatch.setattr(
        post_weekly, "_download_photo",
        lambda url: downloads.append(url) or JPEG_BYTES,
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )

    for value in ("0", "false"):
        monkeypatch.setenv("CN_WEEKLY_PHOTOS", value)
        assert post_weekly.main([]) == 0

    assert downloads == []
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM posts WHERE kind = 'weekly_photos'"
        ).fetchone()[0]
        == 0
    )


def test_weekly_photos_not_attempted_when_text_send_fails(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Falha", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )

    downloads = []
    monkeypatch.setattr(
        post_weekly, "_download_photo",
        lambda url: downloads.append(url) or JPEG_BYTES,
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: (
            (_ for _ in ()).throw(telegram.TelegramError("boom"))
        ),
    )

    assert post_weekly.main([]) == 1  # only a text-send failure is exit 1
    assert downloads == []
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0


def test_weekly_photos_ambiguous_upload_closes_claim_and_rerun_sends_nothing(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    """A read timeout after the body was sent may mean the album is live.

    The claim must close as ``sent`` (never auto-retried) so a rerun cannot
    re-upload and duplicate the album.
    """
    source, theme, when = _photo_env(conn, monkeypatch, add_source, add_theme)
    _processed_with_image(
        add_article, add_article_theme, source, "Primeira", 1.0, theme, when,
        ["https://img.test/1a.jpg"],
    )
    _processed_with_image(
        add_article, add_article_theme, source, "Segunda", 0.9, theme, when,
        ["https://img.test/2a.png"],
    )

    texts = []
    attempts = {"n": 0}

    def ambiguous_upload(chat_id, photos):
        attempts["n"] += 1
        cause = httpx.ReadTimeout("Read timed out")
        try:
            raise cause
        except httpx.ReadTimeout:
            # Exactly what lib.telegram._post raises for retry=False.
            raise telegram.TelegramError(
                f"Telegram request failed: {cause}"
            ) from cause

    monkeypatch.setattr(post_weekly, "_download_photo", lambda url: JPEG_BYTES)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: texts.append(text) or "500",
    )
    monkeypatch.setattr(post_weekly.telegram, "send_media_group", ambiguous_upload)

    assert post_weekly.main([]) == 0  # still a warning, never exit 1
    assert "photos failed" in capsys.readouterr().err
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "sent"  # NOT failed: outcome unknown
    assert photo_post["message_id"] is None

    # Rerun: the closed claim blocks any re-upload of the maybe-live album.
    assert post_weekly.main([]) == 0
    assert attempts["n"] == 1
    assert len(texts) == 1  # text recap not resent either
    photo_post = conn.execute(
        "SELECT * FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert photo_post["status"] == "sent"


def test_weekly_photos_caps_album_at_ten_photos(conn, monkeypatch):
    """sendMediaGroup rejects albums larger than 10; cap however many items."""
    now = datetime.now(timezone.utc)
    text_post_id = claim_post(conn, "weekly", "2026-W99", "-100123")
    finish_post(conn, text_post_id, "sent", "500", sent_at=iso_utc(now))

    items = [
        {
            "images": json.dumps([f"https://img.test/{index}.jpg"]),
            "title_pt": f"Item {index}",
            "source_name": "Fonte A",
        }
        for index in range(1, 13)  # 12 usable photos
    ]
    albums = []
    monkeypatch.setattr(post_weekly, "_download_photo", lambda url: JPEG_BYTES)
    monkeypatch.setattr(
        post_weekly.telegram, "send_media_group",
        lambda chat_id, photos: albums.append(photos) or ["1"] * len(photos),
    )

    post_weekly.send_weekly_photos(conn, "-100123", "2026-W99", items, now)

    assert len(albums) == 1
    assert len(albums[0]) == 10  # 12 usable, exactly 10 sent
    row = conn.execute(
        "SELECT status FROM posts WHERE kind = 'weekly_photos'"
    ).fetchone()
    assert row["status"] == "sent"


def test_photo_captions_strip_internal_feed_suffix(monkeypatch):
    """The album caption is a channel render: no internal feed names there."""
    monkeypatch.setattr(
        post_weekly, "_download_photo", lambda url: JPEG_BYTES
    )
    items = [
        {
            "title_pt": "Manchete",
            "images": json.dumps(["https://img.test/a.jpg"]),
            "source_name": "Agência Brasil — Últimas",
        }
    ]

    photos = post_weekly._collect_photos(items)

    assert len(photos) == 1
    _data, _filename, caption = photos[0]
    assert caption == "📸 Fotos da semana\n1 · Manchete — Agência Brasil"
    assert "Últimas" not in caption
