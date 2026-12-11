"""Transport-level retry behaviour of the Telegram Bot API layer."""

from __future__ import annotations

import httpx
import pytest

from lib import telegram
from lib.telegram import TelegramError, send_message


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
