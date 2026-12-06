#!/usr/bin/env python3
"""Fetch RSS/Atom sources into the articles table.

Run ``python bin/fetch.py``.  The YAML config is re-seeded first (upsert), so
editing ``config/sources.yaml`` is enough to add a feed.  One source failing
(404, DNS, timeout, bad XML) never stops the others; its ``fail_streak`` is
incremented instead.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import logging
import pathlib
import sys
import urllib.parse
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import feedparser  # noqa: E402
import httpx  # noqa: E402

from lib import config, db, gnews  # noqa: E402
from lib.textutil import strip_html  # noqa: E402
from lib.util import ROOT as REPO_ROOT, iso_utc, parse_iso, user_agent  # noqa: E402
from lib.util import CN_BOT_UA, RETRY_STATUSES, alternate_user_agent  # noqa: E402

log = logging.getLogger("fetch")

TIMEOUT = 20.0
ACCEPT = "application/rss+xml, application/xml, text/xml, */*"
# A site search returns ~100 items at 2 requests each: bound each run.
GNEWS_MAX_NEW = 30
GNEWS_MAX_CONSECUTIVE_FAILURES = 5


class _FileResponse:
    """Tiny response stand-in for ``file://`` demo feeds."""

    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, content: bytes) -> None:
        self.content = content


def _file_path(url: str) -> pathlib.Path:
    raw = url[len("file://") :]
    path = pathlib.Path(raw)
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path


def _request(
    source: dict[str, Any], client: Any | None = None, agent: str | None = None
) -> Any:
    url = source["url"]
    if url.startswith("file://"):
        return _FileResponse(_file_path(url).read_bytes())

    headers = {"User-Agent": agent or user_agent(), "Accept": ACCEPT}
    if source.get("etag"):
        headers["If-None-Match"] = source["etag"]
    if source.get("last_modified"):
        headers["If-Modified-Since"] = source["last_modified"]

    if client is not None:
        return client.get(url, headers=headers, timeout=TIMEOUT, follow_redirects=True)
    return httpx.get(url, headers=headers, timeout=TIMEOUT, follow_redirects=True)


def _request_with_fallback(
    source: dict[str, Any], client: Any | None = None
) -> tuple[Any, str]:
    """Request a feed, retrying once with the other UA if the first is blocked.

    Returns ``(response, user_agent_used)``.
    """
    agent = source.get("user_agent") or user_agent()
    response = _request(source, client=client, agent=agent)
    if response.status_code in RETRY_STATUSES:
        agent = alternate_user_agent(agent)
        response = _request(source, client=client, agent=agent)
    return response, agent


def _entry_url(entry: Any) -> str:
    return str(entry.get("link") or entry.get("id") or "").strip()


def normalize_url(url: str) -> str:
    """Canonical form used for the ``url_hash`` dedup key.

    Tracking parameters (``utm_*``), the fragment, a trailing slash and the
    ``http`` scheme are cosmetic: the same article from the same feed must hash
    identically when the publisher adds them.
    """
    parts = urllib.parse.urlsplit(str(url).strip())
    scheme = "https" if parts.scheme.lower() == "http" else parts.scheme.lower()
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(
            parts.query, keep_blank_values=True
        )
        if not key.lower().startswith("utm_")
    ]
    path = parts.path
    if path != "/":
        path = path.rstrip("/")
    return urllib.parse.urlunsplit(
        (scheme, parts.netloc.lower(), path, urllib.parse.urlencode(query), "")
    )


def _entry_published(entry: Any) -> str | None:
    for key in ("published_parsed", "updated_parsed"):
        value = entry.get(key)
        if value:
            timestamp = calendar.timegm(value)
            return iso_utc(datetime.fromtimestamp(timestamp, tz=timezone.utc))
    return None


def _gnews_entries(conn, source: dict[str, Any], entries: list[Any]):
    """Swap Google links for publisher URLs, newest first.

    Returns ``(entries, skipped)``.  Items that cannot be resolved, or that
    point outside the searched domain, are dropped.  Raises when resolution
    keeps failing and nothing at all came through.
    """
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(source["url"]).query)
    domain = query["q"][0].removeprefix("site:")
    resolved: list[Any] = []
    skipped = new = streak = 0
    for entry in sorted(
        entries, key=lambda item: _entry_published(item) or "", reverse=True
    ):
        link = _entry_url(entry)
        url = gnews.cached_url(conn, link)
        if not url:
            if new >= GNEWS_MAX_NEW or streak >= GNEWS_MAX_CONSECUTIVE_FAILURES:
                skipped += 1
                continue
            new += 1
            url = gnews.resolve_cached(conn, link)
            streak = 0 if url else streak + 1
        host = (urllib.parse.urlsplit(url or "").hostname or "").lower()
        if host != domain and not host.endswith("." + domain):
            skipped += 1
            continue
        # Google appends " - Publisher" to titles; its summary repeats them.
        title = str(entry.get("title") or "")
        publisher = (entry.get("source") or {}).get("title")
        if publisher:
            title = title.removesuffix(f" - {publisher}")
        entry.update(link=url, title=title, summary="", description="")
        resolved.append(entry)
    if not resolved and streak:
        raise RuntimeError("no Google News link could be resolved")
    return resolved, skipped


def _mark_failure(conn, source_id: int) -> None:
    conn.execute(
        "UPDATE sources SET fail_streak = COALESCE(fail_streak, 0) + 1 WHERE id = ?",
        (source_id,),
    )
    conn.commit()


def _mark_success(
    conn,
    source: dict[str, Any],
    response: Any,
    now: datetime,
    agent: str,
    *,
    save_etag: bool = True,
) -> None:
    headers = response.headers if getattr(response, "headers", None) else {}
    # When an entry insert failed the feed was not fully consumed: keep the old
    # validators so the next run re-reads the same page instead of skipping it.
    etag = headers.get("etag") if save_etag else None
    last_modified = headers.get("last-modified") if save_etag else None
    conn.execute(
        """
        UPDATE sources
        SET last_ok_at = ?,
            fail_streak = 0,
            user_agent = ?,
            etag = COALESCE(?, etag),
            last_modified = COALESCE(?, last_modified)
        WHERE id = ?
        """,
        (
            iso_utc(now),
            CN_BOT_UA if agent == CN_BOT_UA else None,  # NULL = default UA
            etag,
            last_modified,
            source["id"],
        ),
    )
    conn.commit()


def fetch_source(
    conn,
    source: dict[str, Any],
    *,
    client: Any | None = None,
    now: datetime | None = None,
    replay: bool = False,
) -> dict[str, Any]:
    """Fetch one source.  Returns ``{status, new, total}``; never raises.

    ``replay`` also stamps ``published_at`` with ``now`` so old fixture items
    pass the daily recency cutoff.
    """
    now = now or datetime.now(timezone.utc)
    stats = {"name": source.get("name"), "status": "ok", "new": 0, "total": 0}
    try:
        response, agent = _request_with_fallback(source, client=client)

        if response.status_code == 304:
            _mark_success(conn, source, response, now, agent)
            stats["status"] = "not-modified"
            return stats

        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")

        parsed = feedparser.parse(response.content)
        if parsed.bozo and not parsed.entries:
            raise RuntimeError(f"unparseable feed: {parsed.get('bozo_exception')}")

        feed_lang = None
        try:
            feed_lang = parsed.feed.get("language")
        except AttributeError:
            feed_lang = None

        entries, entry_failures = parsed.entries, 0
        if source.get("type") == "gnews":
            # skipped items count as failures so the next run re-reads them
            entries, entry_failures = _gnews_entries(conn, source, entries)

        new_count = 0
        for entry in entries:
            try:
                url = normalize_url(_entry_url(entry))
                if not url:
                    continue
                url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
                title = strip_html(entry.get("title")) or "(untitled)"
                summary = strip_html(
                    entry.get("summary") or entry.get("description") or ""
                )
                lang = entry.get("language") or feed_lang
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO articles
                        (url_hash, url, source_id, title, summary, lang,
                         published_at, first_seen_at, stage)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'fetched')
                    """,
                    (
                        url_hash,
                        url,
                        source["id"],
                        title,
                        summary,
                        lang,
                        iso_utc(now) if replay else _entry_published(entry),
                        iso_utc(now),
                    ),
                )
                new_count += max(0, cursor.rowcount)
            except Exception as exc:  # one bad entry must not kill the source
                entry_failures += 1
                log.warning("%s: skipped entry: %s", source.get("name"), exc)

        conn.commit()
        _mark_success(
            conn, source, response, now, agent, save_etag=entry_failures == 0
        )
        stats.update(status="ok", new=new_count, total=len(parsed.entries))
        return stats
    except Exception as exc:
        try:
            _mark_failure(conn, source["id"])
        except Exception:  # pragma: no cover - defensive
            conn.rollback()
        stats.update(status="error", error=str(exc))
        return stats


def fetch_all(
    conn,
    sources: list[dict[str, Any]] | None = None,
    *,
    client: Any | None = None,
    now: datetime | None = None,
    replay: bool = False,
) -> list[dict[str, Any]]:
    if sources is None:
        rows = conn.execute(
            "SELECT * FROM sources WHERE type IN ('rss', 'gnews') "
            "ORDER BY rank DESC, id ASC"
        ).fetchall()
        # name AND url: a changed URL leaves a stale row under the same name
        configured: set[tuple[str, str]] | None = None
        try:
            configured = {
                (entry["name"], entry["url"]) for entry in config.load_sources()
            }
        except Exception as exc:  # YAML missing/unreadable: fetch everything
            log.warning("cannot read sources.yaml (%s); fetching all DB sources", exc)
        sources = []
        for row in rows:
            fail_streak = row["fail_streak"] or 0
            if fail_streak >= 10:
                log.info(
                    "%s: skipped, fail_streak %d >= 10", row["name"], fail_streak
                )
                continue
            if configured is not None and (row["name"], row["url"]) not in configured:
                log.info("%s: skipped, source no longer in sources.yaml", row["name"])
                continue
            sources.append(dict(row))

    results = []
    for source in sources:
        result = fetch_source(
            conn, source, client=client, now=now, replay=replay
        )
        results.append(result)
        if result["status"] == "error":
            log.warning(
                "%s: error (%s), fail_streak incremented",
                result["name"],
                result.get("error"),
            )
        elif result["status"] == "not-modified":
            log.info("%s: not modified", result["name"])
        else:
            log.info(
                "%s: ok, %d new of %d entries",
                result["name"],
                result["new"],
                result["total"],
            )
    return results


def _resolve_now(value: str | None) -> datetime | None:
    """Turn ``--now`` into a datetime (``window-mid`` helps offline demos)."""
    if not value:
        return None
    if value == "window-mid":
        from lib.select import daily_window

        start, end, _period = daily_window()
        start_dt, end_dt = parse_iso(start), parse_iso(end)
        if start_dt is None or end_dt is None:  # pragma: no cover - defensive
            return None
        return start_dt + (end_dt - start_dt) / 2
    parsed = parse_iso(value)
    if parsed is None:
        raise SystemExit(f"error: --now is not a valid ISO timestamp: {value}")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch RSS/Atom sources.")
    parser.add_argument(
        "--now",
        default=None,
        help="replay fetch time as ISO-8601, or 'window-mid' for demos",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="[fetch] %(message)s")
    fetch_time = _resolve_now(args.now)
    conn = db.connect()
    try:
        try:
            config.seed_from_yaml(conn, prune=True)
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        results = fetch_all(conn, now=fetch_time, replay=fetch_time is not None)
    finally:
        conn.close()

    errors = sum(1 for result in results if result["status"] == "error")
    new = sum(result["new"] for result in results)
    log.info("done: %d sources, %d new, %d errors", len(results), new, errors)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
