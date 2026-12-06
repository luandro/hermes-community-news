"""Full-article download and text extraction.

``download(url, type)`` returns clean article text or ``None``:

* ``rss`` / ``html`` - httpx GET + trafilatura readability extraction.
* ``js`` - headless Chromium (playwright) + trafilatura.  A single browser is
  launched by :func:`browser_session` and reused for a whole batch; if
  playwright or its Chromium build is missing the session yields ``None`` and
  the batch degrades to "no body" instead of crashing.
"""

from __future__ import annotations

import html as html_lib
import logging
import re
from contextlib import contextmanager
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx
import trafilatura

from .textutil import strip_accents
from .util import RETRY_STATUSES, alternate_user_agent, user_agent

log = logging.getLogger("extract")

TIMEOUT = 10.0
JS_TIMEOUT_MS = 20_000
JS_WAIT_MS = 1_500

_PT_STOPWORDS = {
    "a", "ao", "aos", "as", "com", "como", "da", "das", "de", "do", "dos",
    "e", "em", "entre", "era", "essa", "esse", "esta", "este", "foi", "ha",
    "isso", "ja", "mais", "mas", "na", "nao", "nas", "no", "nos", "o", "os",
    "ou", "para", "pela", "pelo", "por", "que", "se", "sem", "ser", "sao",
    "sua", "suas", "tem", "um", "uma",
}
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def _fetch_http(
    url: str,
    client: Any | None = None,
    agent: str | None = None,
    on_agent: Callable[[str], None] | None = None,
) -> str | None:
    """GET ``url``, retrying once with the other User-Agent if blocked.

    ``agent`` is tried first (default: browser UA).  ``on_agent`` receives the
    User-Agent of a successful response so the caller can remember it.
    """
    get = client.get if client is not None else httpx.get
    agent = agent or user_agent()

    def _get(name: str) -> Any:
        return get(
            url,
            headers={"User-Agent": name},
            timeout=TIMEOUT,
            follow_redirects=True,
        )

    try:
        response = _get(agent)
        if response.status_code in RETRY_STATUSES:
            agent = alternate_user_agent(agent)
            response = _get(agent)
    except Exception as exc:  # network errors never stop the batch
        log.warning("download failed for %s: %s", url, exc)
        return None
    if response.status_code >= 400:
        log.warning("download failed for %s: HTTP %s", url, response.status_code)
        return None
    if on_agent is not None:
        on_agent(agent)
    return response.text


def _fetch_js(url: str, browser: Any | None) -> str | None:
    if browser is None:
        return None
    page = None
    try:
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=JS_TIMEOUT_MS)
        page.wait_for_timeout(JS_WAIT_MS)
        return page.content()
    except Exception as exc:
        log.warning("js download failed for %s: %s", url, exc)
        return None
    finally:
        if page is not None:
            try:
                page.close()
            except Exception:  # pragma: no cover - defensive
                pass


def _extract_text(html: str | None) -> str | None:
    if not html:
        return None
    try:
        # trafilatura 2.x: fast=False keeps the readability/justext fallback
        # enabled; favor_recall keeps its fuller text when unsure.
        return trafilatura.extract(
            html,
            fast=False,
            favor_recall=True,
            include_comments=False,
            include_tables=True,
        )
    except Exception as exc:  # malformed HTML must not stop the batch
        log.warning("extraction failed: %s", exc)
        return None


def _launch_browser():
    """Start playwright and launch headless Chromium (raises on failure)."""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.launch(headless=True)
    except Exception:
        playwright.stop()
        raise
    return playwright, browser


@contextmanager
def browser_session():
    """Yield one reusable Chromium browser, or ``None`` when unavailable."""
    try:
        playwright, browser = _launch_browser()
    except Exception as exc:
        log.warning(
            "js downloads disabled: playwright/chromium unavailable (%s)", exc
        )
        yield None
        return
    try:
        yield browser
    finally:
        try:
            browser.close()
        finally:
            playwright.stop()


_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(
    r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE
)
_DIMENSION_RE = re.compile(r"(\d{2,4})\s*[xX]\s*(\d{2,4})")
_LARGE_HINTS = re.compile(
    r"(?:large|full|original|hero|featured|destaque|grande|retina|"
    r"1024|1200|1280|1440|1600|1920|2048)",
    re.IGNORECASE,
)
_TRACKING_HINTS = re.compile(
    r"(?:pixel|tracking|tracker|analytics|beacon|spacer|blank|transparent|"
    r"1x1|feedburner|doubleclick|googletagmanager|facebook\.com/tr)",
    re.IGNORECASE,
)


def _attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR_RE.finditer(tag):
        value = next(
            (group for group in match.groups()[1:] if group is not None), ""
        )
        attrs[match.group(1).lower()] = value
    return attrs


def _looks_large(src: str, attrs: dict[str, str]) -> bool:
    def _size(name: str) -> int:
        try:
            return int(str(attrs.get(name) or "0").strip().rstrip("px"))
        except (TypeError, ValueError):
            return 0

    if max(_size("width"), _size("height")) >= 200:
        return True

    if _DIMENSION_RE.search(src) and any(
        max(int(width), int(height)) >= 200
        for width, height in _DIMENSION_RE.findall(src)
    ):
        return True

    query = parse_qs(urlparse(src).query)
    for key in ("w", "width", "wid", "size", "resize", "height", "h"):
        for value in query.get(key, []):
            if value.isdigit() and int(value) >= 200:
                return True

    return bool(_LARGE_HINTS.search(src))


def image_urls(html: str | None, limit: int = 3) -> list[str]:
    """Return up to ``limit`` likely-large, real image URLs from raw HTML.

    Skips ``data:`` URIs, SVG placeholders, tracking pixels and images whose
    attributes/URLs do not suggest at least ~200px.
    """
    if not html:
        return []
    urls: list[str] = []
    for tag in _IMG_TAG_RE.findall(html):
        attrs = _attrs(tag)
        src = (
            attrs.get("src")
            or attrs.get("data-src")
            or attrs.get("data-lazy-src")
            or attrs.get("data-original")
            or ""
        )
        src = html_lib.unescape(src.strip())
        if not src:
            continue
        lowered = src.lower()
        if lowered.startswith(("data:", "javascript:", "blob:")):
            continue
        if lowered.endswith(".svg") or ".svg?" in lowered:
            continue
        if _TRACKING_HINTS.search(lowered):
            continue
        if not _looks_large(src, attrs):
            continue
        if src.startswith("//"):
            src = "https:" + src
        if src not in urls:
            urls.append(src)
        if len(urls) >= limit:
            break
    return urls


def download(
    url: str,
    type: str = "rss",
    *,
    client: Any | None = None,
    browser: Any | None = None,
    agent: str | None = None,
    on_agent: Callable[[str], None] | None = None,
) -> str | None:
    """Download ``url`` and return clean body text, or ``None`` on failure."""
    html = fetch_html(
        url, type, client=client, browser=browser, agent=agent, on_agent=on_agent
    )
    return _extract_text(html)


def fetch_html(
    url: str,
    type: str = "rss",
    *,
    client: Any | None = None,
    browser: Any | None = None,
    agent: str | None = None,
    on_agent: Callable[[str], None] | None = None,
) -> str | None:
    """Fetch raw HTML for an article, or ``None`` on failure."""
    source_type = (type or "rss").lower()
    if source_type == "js":
        return _fetch_js(url, browser)
    return _fetch_http(url, client, agent, on_agent)


def download_bundle(
    url: str,
    type: str = "rss",
    *,
    client: Any | None = None,
    browser: Any | None = None,
    agent: str | None = None,
    on_agent: Callable[[str], None] | None = None,
) -> tuple[str | None, list[str]]:
    """Fetch once and return ``(clean_text, image_urls)``."""
    html = fetch_html(
        url, type, client=client, browser=browser, agent=agent, on_agent=on_agent
    )
    return _extract_text(html), image_urls(html)


def detect_lang(text: str | None) -> str | None:
    """Tiny Portuguese-vs-other heuristic based on stopword ratio."""
    words = _WORD_RE.findall((text or "").lower())
    if not words:
        return None
    hits = sum(1 for word in words if strip_accents(word) in _PT_STOPWORDS)
    return "pt" if hits / len(words) >= 0.08 else "en"
