"""Feed and article requests send a browser User-Agent, overridable by env."""

from __future__ import annotations

import importlib

import pytest

from bin import fetch
from lib import extract

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class _Response:
    status_code = 200
    headers: dict = {}
    content = b""
    text = ""


class _Client:
    def __init__(self):
        self.headers = None

    def get(self, url, **kwargs):
        self.headers = kwargs["headers"]
        return _Response()


def _sent_by_fetch():
    client = _Client()
    fetch._request({"url": "https://example.test/feed"}, client=client)
    return client.headers["User-Agent"]


def _sent_by_extract():
    client = _Client()
    extract.fetch_html("https://example.test/a", client=client)
    return client.headers["User-Agent"]


@pytest.mark.parametrize("send", [_sent_by_fetch, _sent_by_extract])
def test_default_user_agent_is_a_browser(monkeypatch, send):
    monkeypatch.delenv("CN_USER_AGENT", raising=False)
    assert send() == BROWSER_UA


@pytest.mark.parametrize("send", [_sent_by_fetch, _sent_by_extract])
def test_env_overrides_user_agent(monkeypatch, send):
    monkeypatch.setenv("CN_USER_AGENT", "custom-agent/9")
    assert send() == "custom-agent/9"
