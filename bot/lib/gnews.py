"""Google News RSS site-search for sources without a usable feed of their own.

Feed items link to ``news.google.com/rss/articles/<id>``.  The publisher URL is
not encoded in ``<id>``: it has to be asked for with the signature printed in
the article page, through Google's internal ``batchexecute`` endpoint.  That
endpoint is undocumented and may change, so every failure returns ``None``.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from typing import Any

import httpx

from .util import DEFAULT_USER_AGENT, iso_utc

log = logging.getLogger("gnews")

LOCALE = "hl=pt-BR&gl=BR&ceid=BR:pt-419"
BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
TIMEOUT = httpx.Timeout(30.0, connect=15.0)
ATTEMPTS = 3  # first try + 2 retries
# SOCS=CAI is "reject all": without it some regions only get the consent page.
HEADERS = {"User-Agent": DEFAULT_USER_AGENT, "Cookie": "SOCS=CAI"}


def feed_url(domain: str) -> str:
    return f"https://news.google.com/rss/search?q=site:{domain}&{LOCALE}"


def article_id(link: str) -> str | None:
    parts = urllib.parse.urlsplit(str(link or ""))
    match = re.fullmatch(r"(?:/rss)?/articles/([A-Za-z0-9_-]+)", parts.path)
    if parts.netloc != "news.google.com" or not match:
        return None
    return match.group(1)


def _send(method: Any, url: str, **kwargs: Any) -> str:
    """Response text, retrying network errors, 429 and 5xx."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            response = method(url, timeout=TIMEOUT, **kwargs)
        except httpx.TransportError:
            if attempt == ATTEMPTS:
                raise
            continue
        status = response.status_code
        if status < 400:
            return response.text
        if attempt == ATTEMPTS or (status != 429 and status < 500):
            break
    raise RuntimeError(f"HTTP {status}")


def resolve_gnews_url(link: str, *, client: Any | None = None) -> str | None:
    """Publisher URL behind a Google News article link, or ``None``."""
    gnews_id = article_id(link)
    if not gnews_id:
        return None
    get = client.get if client is not None else httpx.get
    post = client.post if client is not None else httpx.post
    try:
        # The /rss/articles/ form redirects and carries no signature.
        page = _send(
            get,
            f"https://news.google.com/articles/{gnews_id}?{LOCALE}",
            headers=HEADERS,
            follow_redirects=True,
        )
        signature = re.search(r'data-n-a-sg="([^"]+)"', page)
        timestamp = re.search(r'data-n-a-ts="(\d+)"', page)
        if not signature or not timestamp:
            raise RuntimeError("no signature in article page")
        request = [
            "garturlreq",
            [
                ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1,
                 None, None, None, None, None, 0, 1],
                "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0,
            ],
            gnews_id,
            int(timestamp.group(1)),
            signature.group(1),
        ]
        envelope = [[["Fbv4je", json.dumps(request), None, "generic"]]]
        reply = _send(
            post, BATCH_URL, headers=HEADERS, data={"f.req": json.dumps(envelope)}
        )
        # Reply holds a JSON string: [\"garturlres\",\"https://...\",1]
        found = re.search(r'garturlres\\",\\"(https?://.+?)\\"', reply)
        if not found:
            raise RuntimeError("no URL in batchexecute reply")
        # Undo both levels of JSON string escaping (\\u003d and friends).
        url = found.group(1)
        for _ in range(2):
            url = json.loads(f'"{url}"')
        return url
    except Exception as exc:
        log.warning("cannot resolve %s: %s", gnews_id[:40], exc)
        return None


def cached_url(conn, link: str) -> str | None:
    row = conn.execute(
        "SELECT url FROM gnews_links WHERE gnews_id = ?", (article_id(link),)
    ).fetchone()
    return row[0] if row else None


def resolve_cached(conn, link: str) -> str | None:
    """Resolve ``link`` once; failures are not cached so they are retried."""
    url = cached_url(conn, link)
    if url:
        return url
    conn.commit()  # no open write transaction across the network calls
    url = resolve_gnews_url(link)
    if url:
        conn.execute(
            "INSERT OR REPLACE INTO gnews_links (gnews_id, url, resolved_at) "
            "VALUES (?, ?, ?)",
            (article_id(link), url, iso_utc()),
        )
        conn.commit()
    return url
