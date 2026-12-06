"""Google News RSS fallback: feed URL, link resolution, cache, fetch."""

from __future__ import annotations

import json

import httpx
import pytest

from bin import fetch
from lib import config, db, gnews

LINK = "https://news.google.com/rss/articles/CBMiABC_-1?oc=5"
REAL = "https://amazoniavox.com/cop30"
PAGE = '<c-wiz><div data-n-a-id="CBMiABC_-1" data-n-a-sg="SIG" data-n-a-ts="1796510204">'
OK = (
    ")]}'\n\n"
    + json.dumps(
        [["wrb.fr", "Fbv4je", json.dumps(["garturlres", REAL, 1], separators=(",", ":")), None, None, None, "generic"]],
        separators=(",", ":"),
    )
)
ERROR = ')]}\'\n\n[["wrb.fr","Fbv4je",null,null,null,[3],"generic"],["di",6]]'


class Response:
    def __init__(self, text="", status_code=200, content=b""):
        self.text, self.status_code, self.content = text, status_code, content
        self.headers = {}


class Client:
    def __init__(self, page=PAGE, rpc=OK, errors=0, status=200):
        self.page, self.rpc, self.errors, self.status = page, rpc, errors, status
        self.gets, self.posts = [], []

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        if self.errors:
            self.errors -= 1
            raise httpx.ConnectError("boom")
        return Response(self.page, self.status)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return Response(self.rpc)


def test_feed_url():
    assert gnews.feed_url("amazoniavox.com") == (
        "https://news.google.com/rss/search?q=site:amazoniavox.com"
        "&hl=pt-BR&gl=BR&ceid=BR:pt-419"
    )


def test_resolve_success():
    client = Client()
    assert gnews.resolve_gnews_url(LINK, client=client) == REAL
    url, kwargs = client.gets[0]
    assert url.startswith("https://news.google.com/articles/CBMiABC_-1?")
    assert "Chrome/" in kwargs["headers"]["User-Agent"]
    assert kwargs["headers"]["Cookie"] == "SOCS=CAI"
    assert (kwargs["timeout"].connect, kwargs["timeout"].read) == (15.0, 30.0)
    envelope = json.loads(client.posts[0][1]["data"]["f.req"])
    assert envelope[0][0][0] == "Fbv4je"
    assert json.loads(envelope[0][0][1])[-3:] == ["CBMiABC_-1", 1796510204, "SIG"]


@pytest.mark.parametrize(
    "client", [Client(page="<html>consent</html>"), Client(rpc=ERROR), Client(status=404)]
)
def test_resolve_failure_returns_none(client):
    assert gnews.resolve_gnews_url(LINK, client=client) is None


def test_resolve_retries_twice():
    assert gnews.resolve_gnews_url(LINK, client=Client(errors=2)) == REAL
    client = Client(errors=9)
    assert gnews.resolve_gnews_url(LINK, client=client) is None
    assert len(client.gets) == 3


def test_resolve_ignores_non_google_link():
    client = Client()
    assert gnews.resolve_gnews_url("https://evil.test/articles/x", client=client) is None
    assert client.gets == []


def test_second_resolve_hits_cache(conn, monkeypatch):
    calls = []
    monkeypatch.setattr(gnews, "resolve_gnews_url", lambda link, **_: calls.append(link) or REAL)
    assert gnews.resolve_cached(conn, LINK) == REAL
    assert gnews.resolve_cached(conn, LINK) == REAL
    assert len(calls) == 1
    db.ensure_schema(conn)  # migration is idempotent
    assert conn.execute("SELECT COUNT(*) FROM gnews_links").fetchone()[0] == 1


def test_config_builds_gnews_url(tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text("sources:\n - {name: Vox, type: gnews, gnews_domain: amazoniavox.com, rank: 3}\n")
    assert config.load_sources(path) == [
        {"name": "Vox", "url": gnews.feed_url("amazoniavox.com"), "type": "gnews", "rank": 3, "regional": False}
    ]


def test_real_config_has_gnews_sources():
    found = {s["name"]: (s["type"], s["rank"]) for s in config.load_sources(config.DEFAULT_SOURCES)}
    assert found["Amazônia Vox"] == ("gnews", 3)
    assert found["Agência IBGE"] == ("gnews", 1)


def _feed(ids):
    items = "".join(
        f"<item><title>Story {i} - Amazônia Vox</title>"
        f"<link>https://news.google.com/rss/articles/id{i}?oc=5</link>"
        f"<pubDate>Tue, 01 Dec 2026 {i % 24:02d}:00:00 GMT</pubDate>"
        f"<description>Story {i}</description>"
        f'<source url="https://amazoniavox.com">Amazônia Vox</source></item>'
        for i in ids
    )
    return f'<rss version="2.0"><channel><title>g</title>{items}</channel></rss>'.encode()


class FeedClient:
    def __init__(self, ids):
        self.content = _feed(ids)

    def get(self, url, **kwargs):
        return Response(content=self.content)


def _source(conn, add_source):
    sid = add_source(name="Vox", url=gnews.feed_url("amazoniavox.com"), type_="gnews")
    return dict(conn.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone())


def _urls(conn):
    return [r[0] for r in conn.execute("SELECT url FROM articles ORDER BY url")]


def test_fetch_inserts_resolved_urls_only(conn, add_source, monkeypatch):
    table = {"id1": REAL, "id2": None, "id3": "https://other.test/x"}
    monkeypatch.setattr(
        gnews, "resolve_gnews_url", lambda link, **_: table[gnews.article_id(link)]
    )
    stats = fetch.fetch_source(conn, _source(conn, add_source), client=FeedClient([1, 2, 3]))
    assert stats["status"] == "ok" and stats["new"] == 1
    assert _urls(conn) == [REAL]  # failed and off-domain items are not inserted
    assert conn.execute("SELECT title FROM articles").fetchone()[0] == "Story 1"


def test_fetch_all_includes_gnews(conn, add_source, monkeypatch):
    source = _source(conn, add_source)
    monkeypatch.setattr(config, "load_sources", lambda: [source])
    monkeypatch.setattr(gnews, "resolve_gnews_url", lambda link, **_: REAL)
    assert len(fetch.fetch_all(conn, client=FeedClient([1]))) == 1


def test_fetch_caps_new_resolutions_newest_first(conn, add_source, monkeypatch):
    calls = []

    def resolve(link, **_):
        calls.append(gnews.article_id(link))
        return f"https://amazoniavox.com/{calls[-1]}"

    monkeypatch.setattr(gnews, "resolve_gnews_url", resolve)
    monkeypatch.setattr(fetch, "GNEWS_MAX_NEW", 2)
    source = _source(conn, add_source)
    assert fetch.fetch_source(conn, source, client=FeedClient([1, 2, 3]))["new"] == 2
    assert calls == ["id3", "id2"]
    # cached links are free, so the next run reaches the deferred item
    assert fetch.fetch_source(conn, source, client=FeedClient([1, 2, 3]))["new"] == 1


def test_fetch_stops_after_consecutive_failures(conn, add_source, monkeypatch):
    calls = []
    monkeypatch.setattr(gnews, "resolve_gnews_url", lambda link, **_: calls.append(link))
    stats = fetch.fetch_source(
        conn, _source(conn, add_source), client=FeedClient(range(1, 20))
    )
    assert len(calls) == fetch.GNEWS_MAX_CONSECUTIVE_FAILURES
    assert stats["status"] == "error"
    assert conn.execute("SELECT fail_streak FROM sources").fetchone()[0] == 1
