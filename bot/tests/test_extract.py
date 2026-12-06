"""Tests for the full-article download/extract stage.

No network: httpx, trafilatura and playwright are all faked.
"""

from __future__ import annotations

import pytest

from lib import extract


class FakeResponse:
    def __init__(self, text="<html><body>raw</body></html>", status_code=200):
        self.text = text
        self.status_code = status_code


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class FakePage:
    def __init__(self):
        self.goto_args = None
        self.waited = None
        self.closed = False

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_args = {"url": url, "wait_until": wait_until, "timeout": timeout}

    def wait_for_timeout(self, ms):
        self.waited = ms

    def content(self):
        return "<html><body>js rendered</body></html>"

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.pages = []

    def new_page(self):
        page = FakePage()
        self.pages.append(page)
        return page

    def close(self):
        self.closed = True


class FakePlaywright:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def _patch_extract(monkeypatch, result="Clean article body"):
    calls = {}

    def fake_extract(html, **kwargs):
        calls["html"] = html
        calls["kwargs"] = kwargs
        return result

    monkeypatch.setattr(extract.trafilatura, "extract", fake_extract)
    return calls


def test_download_rss_uses_httpx_then_trafilatura(monkeypatch):
    calls = _patch_extract(monkeypatch)
    client = FakeClient(FakeResponse("<html>raw</html>"))

    body = extract.download("https://example.test/a", "rss", client=client)

    assert body == "Clean article body"
    assert calls["html"] == "<html>raw</html>"
    assert calls["kwargs"]["fast"] is False
    assert calls["kwargs"]["favor_recall"] is True
    assert calls["kwargs"]["include_comments"] is False
    assert calls["kwargs"]["include_tables"] is True
    url, kwargs = client.calls[0]
    assert url == "https://example.test/a"
    assert kwargs["timeout"] == 10.0
    assert "User-Agent" in kwargs["headers"]


def test_download_html_type_uses_httpx(monkeypatch):
    _patch_extract(monkeypatch)
    client = FakeClient(FakeResponse())

    assert extract.download("https://example.test/a", "html", client=client) == (
        "Clean article body"
    )
    assert client.calls


def test_download_returns_none_on_http_error(monkeypatch):
    calls = _patch_extract(monkeypatch)
    client = FakeClient(FakeResponse(status_code=404))

    assert extract.download("https://example.test/missing", client=client) is None
    assert "html" not in calls


def test_download_returns_none_when_extraction_is_empty(monkeypatch):
    _patch_extract(monkeypatch, result=None)
    client = FakeClient(FakeResponse())

    assert extract.download("https://example.test/empty", client=client) is None


def test_download_swallows_httpx_errors(monkeypatch):
    _patch_extract(monkeypatch)

    class BoomClient:
        def get(self, *args, **kwargs):
            raise RuntimeError("network down")

    assert extract.download("https://example.test/a", client=BoomClient()) is None


def test_download_js_uses_browser_page_and_waits(monkeypatch):
    calls = _patch_extract(monkeypatch, result="JS body")
    browser = FakeBrowser()

    body = extract.download("https://example.test/js", "js", browser=browser)

    assert body == "JS body"
    page = browser.pages[0]
    assert page.goto_args == {
        "url": "https://example.test/js",
        "wait_until": "domcontentloaded",
        "timeout": 20000,
    }
    assert page.waited == 1500
    assert calls["html"] == "<html><body>js rendered</body></html>"
    assert page.closed is True


def test_download_js_without_browser_returns_none():
    assert extract.download("https://example.test/js", "js", browser=None) is None


def test_download_js_swallows_page_errors(monkeypatch):
    _patch_extract(monkeypatch)

    class BrokenBrowser:
        def new_page(self):
            raise RuntimeError("crashed")

    assert extract.download("https://example.test/js", "js", browser=BrokenBrowser()) is None


def test_browser_session_yields_none_when_chromium_missing(monkeypatch, caplog):
    def boom():
        raise RuntimeError("Executable doesn't exist: chromium")

    monkeypatch.setattr(extract, "_launch_browser", boom)

    with caplog.at_level("WARNING"):
        with extract.browser_session() as browser:
            assert browser is None

    assert "chromium" in caplog.text.lower() or "playwright" in caplog.text.lower()


def test_browser_session_reuses_one_browser_and_cleans_up(monkeypatch):
    fake_browser = FakeBrowser()
    fake_pw = FakePlaywright()
    monkeypatch.setattr(extract, "_launch_browser", lambda: (fake_pw, fake_browser))
    _patch_extract(monkeypatch, result="body")

    with extract.browser_session() as browser:
        assert browser is fake_browser
        extract.download("https://example.test/1", "js", browser=browser)
        extract.download("https://example.test/2", "js", browser=browser)
        assert len(fake_browser.pages) == 2

    assert fake_browser.closed is True
    assert fake_pw.stopped is True


def test_image_urls_picks_large_images_and_skips_tracking():
    html = """
    <article>
      <img src="data:image/gif;base64,AAAA" width="800" height="600">
      <img src="https://example.test/pixel.gif" width="1" height="1">
      <img src="https://example.test/icon.svg" width="400" height="400">
      <img src="https://example.test/photo-1200x800.jpg" width="1200" height="800">
      <img src="https://example.test/small-80x80.jpg">
      <img src="https://example.test/second-640x480.jpg" width="640" height="480">
      <img src="https://example.test/third.jpg" width="300" height="200">
    </article>
    """

    urls = extract.image_urls(html)

    assert urls == [
        "https://example.test/photo-1200x800.jpg",
        "https://example.test/second-640x480.jpg",
        "https://example.test/third.jpg",
    ]


def test_image_urls_respects_limit_and_empty_html():
    html = "".join(
        f'<img src="https://example.test/a-{index}-800x600.jpg">'
        for index in range(5)
    )

    assert len(extract.image_urls(html, limit=2)) == 2
    assert extract.image_urls("") == []
    assert extract.image_urls(None) == []


def test_download_bundle_returns_body_and_images(monkeypatch):
    _patch_extract(monkeypatch)
    client = FakeClient(
        FakeResponse('<html><img src="https://example.test/a-800x600.jpg"></html>')
    )

    body, images = extract.download_bundle("https://example.test/a", client=client)

    assert body == "Clean article body"
    assert images == ["https://example.test/a-800x600.jpg"]


def test_detect_lang_portuguese():
    text = (
        "A floresta amazônica é importante para o clima e para as comunidades "
        "que vivem na região. O desmatamento cresce e a situação preocupa."
    )
    assert extract.detect_lang(text) == "pt"


def test_detect_lang_english_is_not_portuguese():
    text = (
        "The Amazon rainforest is important for the climate and for the "
        "communities that live in the region. Deforestation keeps growing."
    )
    assert extract.detect_lang(text) == "en"


def test_detect_lang_empty_is_none():
    assert extract.detect_lang("") is None
    assert extract.detect_lang(None) is None
