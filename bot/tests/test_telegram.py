"""Transport-level retry behaviour of the Telegram Bot API layer."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from lib import telegram
from lib.telegram import (
    TelegramError,
    send_media_group,
    send_message,
    send_photo,
)


@pytest.fixture
def sleeps(monkeypatch):
    """Record retry backoff sleeps instead of really waiting them out."""
    recorded: list[float] = []
    monkeypatch.setattr(telegram, "_sleep", recorded.append, raising=False)
    return recorded


def test_transport_error_then_success_retries_once(fake_telegram_client, sleeps):
    client = fake_telegram_client(
        [
            httpx.ConnectError("ssl handshake timeout"),
            {"ok": True, "result": {"message_id": 42}},
        ]
    )
    assert send_message("1", "hi", token="T", client=client) == "42"
    assert len(client.calls) == 2
    assert sleeps == [2]


def test_exhausted_transport_retries_raise_telegram_error(fake_telegram_client, sleeps):
    client = fake_telegram_client(
        [httpx.ConnectTimeout("ssl handshake timed out")] * telegram.TELEGRAM_SEND_RETRIES
    )
    with pytest.raises(TelegramError) as excinfo:
        send_message("1", "hi", token="T", client=client)
    assert str(excinfo.value) == "Telegram request failed: ssl handshake timed out"
    assert excinfo.value.status_code is None
    assert len(client.calls) == telegram.TELEGRAM_SEND_RETRIES
    assert sleeps == [2, 8]


@pytest.mark.parametrize(
    "first_response",
    [
        TelegramError("Telegram API error: Bad Request: chat not found", status_code=400),
        {"ok": False, "description": "Bad Request: chat not found"},
    ],
    ids=["http_400", "ok_false_body"],
)
def test_api_error_fails_fast_without_retry(fake_telegram_client, sleeps, first_response):
    client = fake_telegram_client([first_response])
    with pytest.raises(TelegramError) as excinfo:
        send_message("1", "hi", token="T", client=client)
    assert "Bad Request: chat not found" in str(excinfo.value)
    assert len(client.calls) == 1
    assert sleeps == []


class _ScriptedTransport:
    """MockTransport handler that drives the REAL httpx client pipeline.

    Each step is either an exception to raise (a transport failure) or an
    ``httpx.Response`` returned through the genuine request/response path,
    so response parsing sees what a real HTTP answer looks like.
    """

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def test_real_http_400_response_fails_fast_on_first_attempt(sleeps):
    transport = _ScriptedTransport(
        [
            httpx.Response(
                400, json={"ok": False, "description": "Bad Request: chat not found"}
            )
        ]
    )
    with httpx.Client(transport=httpx.MockTransport(transport)) as client, \
            pytest.raises(TelegramError) as excinfo:
        send_message("1", "hi", token="T", client=client)
    assert "Bad Request: chat not found" in str(excinfo.value)
    assert excinfo.value.status_code == 400
    assert len(transport.requests) == 1
    assert sleeps == []


def test_real_http_500_response_fails_fast_on_first_attempt(sleeps):
    transport = _ScriptedTransport(
        [
            httpx.Response(
                500, json={"ok": False, "description": "Internal Server Error"}
            )
        ]
    )
    with httpx.Client(transport=httpx.MockTransport(transport)) as client, \
            pytest.raises(TelegramError) as excinfo:
        send_message("1", "hi", token="T", client=client)
    assert "Internal Server Error" in str(excinfo.value)
    assert excinfo.value.status_code == 500
    assert len(transport.requests) == 1
    assert sleeps == []


def test_two_transport_failures_then_success_uses_full_backoff(sleeps):
    transport = _ScriptedTransport(
        [
            httpx.ConnectError("connection reset by peer"),
            httpx.ReadTimeout("read timed out"),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 42}}),
        ]
    )
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        assert send_message("1", "hi", token="T", client=client) == "42"
    assert len(transport.requests) == 3
    assert sleeps == [2, 8]


# --- photo / media-group uploads (weekly photos) -------------------------


def test_send_photo_posts_multipart_body(fake_telegram_client, sleeps):
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 77}}])

    assert (
        send_photo("1", b"JPEGDATA", "p1.jpg", caption="1 · T — F", token="T", client=client)
        == "77"
    )

    call = client.calls[0]
    assert call["method"] == "sendPhoto"
    assert "json" not in call  # multipart, not a JSON body
    assert call["data"] == {"chat_id": "1", "caption": "1 · T — F"}
    assert call["files"] == {"photo": ("p1.jpg", b"JPEGDATA", "image/jpeg")}


def test_send_media_group_shapes_attach_refs_and_captions(fake_telegram_client, sleeps):
    client = fake_telegram_client(
        [{"ok": True, "result": [{"message_id": 81}, {"message_id": 82}]}]
    )
    photos = [
        (b"J1", "p1.jpg", "📸 Fotos da semana\n1 · A — S"),
        (b"P2", "p2.png", "2 · B — S"),
    ]

    ids = send_media_group("1", photos, token="T", client=client)

    assert ids == ["81", "82"]
    call = client.calls[0]
    assert call["method"] == "sendMediaGroup"
    assert "json" not in call
    assert call["data"]["chat_id"] == "1"
    assert json.loads(call["data"]["media"]) == [
        {"type": "photo", "media": "attach://photo0", "caption": "📸 Fotos da semana\n1 · A — S"},
        {"type": "photo", "media": "attach://photo1", "caption": "2 · B — S"},
    ]
    assert call["files"] == {
        "photo0": ("p1.jpg", b"J1", "image/jpeg"),
        "photo1": ("p2.png", b"P2", "image/png"),
    }


def test_send_photo_transport_error_does_not_retry(fake_telegram_client, sleeps):
    client = fake_telegram_client([httpx.ConnectError("connection reset by peer")])

    with pytest.raises(TelegramError) as excinfo:
        send_photo("1", b"J", "p.jpg", token="T", client=client)

    assert "Telegram request failed: connection reset by peer" in str(excinfo.value)
    assert len(client.calls) == 1
    assert sleeps == []


def test_send_media_group_transport_error_does_not_retry(fake_telegram_client, sleeps):
    client = fake_telegram_client([httpx.ConnectTimeout("ssl handshake timed out")])

    with pytest.raises(TelegramError) as excinfo:
        send_media_group("1", [(b"J", "p.jpg", "cap")], token="T", client=client)

    assert "Telegram request failed: ssl handshake timed out" in str(excinfo.value)
    assert len(client.calls) == 1
    assert sleeps == []


# --- voice / audio uploads: retries by default, opt-out for the podcast ---


@pytest.mark.parametrize(
    "sender",
    [telegram.send_voice, telegram.send_audio],
    ids=["voice", "audio"],
)
def test_voice_and_audio_uploads_retry_transport_errors_by_default(
    fake_telegram_client, sleeps, tmp_path, sender
):
    """Daily/DM audio uploads keep transport retries (post_daily, lib/dm).

    Only the weekly podcast opts out via ``retry=False``: there a replayed
    upload could double-post the whole voice note.
    """
    audio = tmp_path / "7_summary.ogg"
    audio.write_bytes(b"OggS")
    client = fake_telegram_client(
        [
            httpx.ConnectError("connection reset by peer"),
            {"ok": True, "result": {"message_id": 6}},
        ]
    )

    assert sender("1", audio, token="T", client=client) == "6"

    assert len(client.calls) == 2
    assert sleeps == [2]


def test_daily_summary_voice_upload_retries_transport_blip(
    fake_telegram_client, sleeps, tmp_path
):
    """Regression for bin/post_daily.py: a captioned summary voice note
    (the exact call shape of ``_send_summary_voice``) must survive one
    connection blip instead of being lost to a single attempt."""
    audio = tmp_path / "12_summary.ogg"
    audio.write_bytes(b"OggS")
    client = fake_telegram_client(
        [
            httpx.ConnectTimeout("ssl handshake timed out"),
            {"ok": True, "result": {"message_id": 13}},
        ]
    )

    assert (
        telegram.send_voice("1", audio, caption="🔊 Título", token="T", client=client)
        == "13"
    )

    assert len(client.calls) == 2
    assert sleeps == [2]


def test_send_voice_retry_false_uploads_exactly_once(
    fake_telegram_client, sleeps, tmp_path
):
    """The weekly podcast opt-out: a replayed upload can double-post the
    note, so ``retry=False`` must mean a single attempt, no sleeps."""
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")
    client = fake_telegram_client([httpx.ReadTimeout("read timed out")])

    with pytest.raises(TelegramError) as excinfo:
        telegram.send_voice("1", audio, token="T", client=client, retry=False)

    assert "Telegram request failed: read timed out" in str(excinfo.value)
    assert len(client.calls) == 1
    assert sleeps == []


def test_send_photo_truncates_caption_to_1024(fake_telegram_client):
    client = fake_telegram_client()

    send_photo("1", b"J", "p.jpg", caption="x" * 2000, token="T", client=client)

    caption = client.calls[0]["data"]["caption"]
    assert len(caption) == 1024
    assert caption.endswith("…")


def test_send_media_group_truncates_first_caption_to_1024(fake_telegram_client):
    # sendMediaGroup answers with a list of messages, one per photo.
    client = fake_telegram_client([{"ok": True, "result": [{"message_id": 90}]}])
    long_caption = "📸 Fotos da semana\n" + "y" * 2000  # header must survive, tail must go

    send_media_group("1", [(b"J", "p.jpg", long_caption)], token="T", client=client)

    media = json.loads(client.calls[0]["data"]["media"])
    assert len(media[0]["caption"]) == 1024
    assert media[0]["caption"].startswith("📸 Fotos da semana\n")
    assert media[0]["caption"].endswith("…")


# --- parse_mode (HTML) and tag-safe chunking --------------------------------


def test_send_message_parse_mode_reaches_request_body(fake_telegram_client):
    client = fake_telegram_client()

    send_message("1", "hi", token="T", client=client, parse_mode="HTML")
    send_message("1", "hi", token="T", client=client)

    assert client.calls[0]["json"] == {
        "chat_id": "1",
        "text": "hi",
        "parse_mode": "HTML",
    }
    # Plain sends keep the exact old body: no parse_mode key at all.
    assert client.calls[1]["json"] == {"chat_id": "1", "text": "hi"}


def _anchors(count):
    """One long single-line HTML text: no newlines, so cuts land in tags."""
    return " ".join(
        f'<a href="https://example.test/{index}/item">item {index:03d} filler</a>'
        for index in range(count)
    )


def test_chunk_text_html_never_splits_a_tag_or_anchor():
    parts = telegram.chunk_text(_anchors(150), parse_mode="HTML")

    assert len(parts) > 1  # the fixture is genuinely over the limit
    closed = 0
    for part in parts:
        assert len(part) <= telegram.TELEGRAM_LIMIT
        assert part.rfind("<") <= part.rfind(">")  # ends outside any tag
        assert part.count("<a ") == part.count("</a>")  # anchors stay whole
        closed += part.count("</a>")
    assert closed == 150  # nothing lost on the way


def test_chunk_text_html_never_splits_a_character_reference():
    original = "x" * 4094 + "&amp;" + "y" * 10

    parts = telegram.chunk_text(original, parse_mode="HTML")

    assert "".join(parts) == original  # nothing lost or duplicated
    assert all(len(part) <= telegram.TELEGRAM_LIMIT for part in parts)
    # The entity lands whole inside one chunk, never across a boundary.
    assert any("&amp;" in part for part in parts)
    assert not any(re.search(r"&[a-zA-Z0-9#]*$", part) for part in parts)


def test_send_message_chunked_parts_keep_parse_mode(fake_telegram_client):
    client = fake_telegram_client()

    send_message("1", _anchors(150), token="T", client=client, parse_mode="HTML")

    assert len(client.calls) >= 2
    for call in client.calls:
        assert call["json"]["parse_mode"] == "HTML"
        part = call["json"]["text"]
        assert len(part) <= telegram.TELEGRAM_LIMIT
        assert part.count("<a ") == part.count("</a>")
