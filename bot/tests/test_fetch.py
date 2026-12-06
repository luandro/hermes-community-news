import hashlib
import pathlib
from datetime import datetime, timezone

from bin import fetch
from lib.util import iso_utc

ROOT = pathlib.Path(__file__).resolve().parents[1]
FEED = (ROOT / "tests" / "fixtures" / "feeds" / "feed_a.xml").read_bytes()


class FakeResponse:
    def __init__(self, status_code=200, content=FEED, headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return self.response


def _source(conn, source_id):
    return dict(conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone())


def test_fetch_inserts_articles_and_updates_source(conn, add_source):
    source_id = add_source(name="Feed A", url="https://example.test/feed.xml", rank=5)
    client = FakeClient(
        FakeResponse(
            headers={
                "etag": '"v1"',
                "last-modified": "Wed, 02 Dec 2026 10:00:00 GMT",
            }
        )
    )
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client, now=now)

    assert result["status"] == "ok"
    assert result["new"] == 2
    articles = conn.execute("SELECT * FROM articles ORDER BY id").fetchall()
    assert len(articles) == 2
    assert articles[0]["title"].startswith("Desmatamento na Amazonia")
    assert articles[0]["stage"] == "fetched"
    assert articles[0]["first_seen_at"] == iso_utc(now)
    expected_hash = hashlib.sha256(
        "https://demo.local/amazonia/desmatamento-novembro".encode("utf-8")
    ).hexdigest()
    assert articles[0]["url_hash"] == expected_hash

    source = _source(conn, source_id)
    assert source["etag"] == '"v1"'
    assert source["last_modified"] == "Wed, 02 Dec 2026 10:00:00 GMT"
    assert source["last_ok_at"] == iso_utc(now)
    assert source["fail_streak"] == 0


def test_fetch_sends_conditional_headers(conn, add_source):
    source_id = add_source(url="https://example.test/feed.xml")
    conn.execute(
        "UPDATE sources SET etag = '\"abc\"', last_modified = 'Wed, 02 Dec 2026 10:00:00 GMT' WHERE id = ?",
        (source_id,),
    )
    conn.commit()
    client = FakeClient(FakeResponse())

    fetch.fetch_source(conn, _source(conn, source_id), client=client)

    headers = client.calls[0][1]["headers"]
    assert headers["If-None-Match"] == '"abc"'
    assert headers["If-Modified-Since"] == "Wed, 02 Dec 2026 10:00:00 GMT"


def test_fetch_304_is_not_an_error(conn, add_source):
    source_id = add_source(url="https://example.test/feed.xml")
    client = FakeClient(FakeResponse(status_code=304, content=b"", headers={}))
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client, now=now)

    assert result["status"] == "not-modified"
    assert result["new"] == 0
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0
    assert _source(conn, source_id)["last_ok_at"] == iso_utc(now)


def test_fetch_error_increments_fail_streak_without_raising(conn, add_source):
    source_id = add_source(url="https://example.test/feed.xml")
    client = FakeClient(error=RuntimeError("connection refused"))

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client)

    assert result["status"] == "error"
    assert "connection refused" in result["error"]
    source = _source(conn, source_id)
    assert source["fail_streak"] == 1
    assert source["last_ok_at"] is None


def test_fetch_404_does_not_crash(conn, add_source):
    source_id = add_source(url="https://example.test/missing.xml")
    client = FakeClient(FakeResponse(status_code=404, content=b"not found"))

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client)

    assert result["status"] == "error"
    assert "HTTP 404" in result["error"]
    assert _source(conn, source_id)["fail_streak"] == 1


def test_fetch_file_url_demo_feed(conn, add_source):
    source_id = add_source(
        name="Demo", url="file://tests/fixtures/feeds/feed_a.xml", rank=5
    )

    result = fetch.fetch_source(conn, _source(conn, source_id))

    assert result["status"] == "ok"
    assert result["new"] == 2
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 2


def test_resolve_now_window_mid_is_inside_window():
    from lib.select import daily_window
    from lib.util import parse_iso

    start, end, _period = daily_window()
    resolved = fetch._resolve_now("window-mid")
    assert resolved is not None
    assert parse_iso(start) < resolved < parse_iso(end)


def test_normalize_url_strips_tracking_and_cosmetic_differences():
    variants = [
        "http://example.test/a/b/?utm_source=rss&utm_medium=feed#top",
        "https://example.test/a/b",
        "https://example.test/a/b/?utm_campaign=dez",
    ]
    assert len({fetch.normalize_url(url) for url in variants}) == 1
    assert fetch.normalize_url("https://example.test/a/b") == (
        "https://example.test/a/b"
    )
    assert fetch.normalize_url("https://example.test/a/b/?id=7&utm_term=x") == (
        "https://example.test/a/b?id=7"
    )


TRACKED_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Tracked</title>
    <link>https://demo.local</link>
    <description>demo</description>
    <item>
      <title>Mesma historia</title>
      <link>https://demo.local/noticia/?utm_source=rss&amp;utm_medium=feed</link>
      <description>a</description>
    </item>
    <item>
      <title>Mesma historia</title>
      <link>http://demo.local/noticia#topo</link>
      <description>b</description>
    </item>
  </channel>
</rss>
"""


def test_fetch_dedupes_urls_that_differ_only_by_tracking(
    conn, add_source
):
    source_id = add_source(name="Tracked", url="https://example.test/tracked.xml")
    client = FakeClient(FakeResponse(content=TRACKED_FEED))

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client)

    assert result["new"] == 1
    assert conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1


def test_fetch_does_not_save_etag_when_an_entry_insert_failed(
    conn, add_source, monkeypatch
):
    source_id = add_source(name="Feed A", url="https://example.test/feed.xml")
    client = FakeClient(FakeResponse(headers={"etag": '"v2"'}))

    original = fetch._entry_published

    def flaky(entry):
        if "acai" in str(entry.get("title", "")):
            raise RuntimeError("bad entry")
        return original(entry)

    monkeypatch.setattr(fetch, "_entry_published", flaky)

    result = fetch.fetch_source(conn, _source(conn, source_id), client=client)

    assert result["status"] == "ok"
    assert result["new"] == 1
    source = _source(conn, source_id)
    assert source["etag"] is None  # feed not fully ingested -> retry from scratch
    assert source["fail_streak"] == 0
    assert source["last_ok_at"] is not None


def test_fetch_all_skips_missing_yaml_entries_and_high_fail_streaks(
    conn, add_source, tmp_path, monkeypatch, caplog
):
    add_source(name="Removida", url="https://example.test/removed.xml")
    broken = add_source(name="Quebrada", url="https://example.test/broken.xml")
    alive = add_source(name="Viva", url="https://example.test/alive.xml")
    conn.execute("UPDATE sources SET fail_streak = 10 WHERE id = ?", (broken,))
    conn.commit()

    config_file = tmp_path / "sources.yaml"
    config_file.write_text(
        "sources:\n"
        "  - name: Quebrada\n"
        "    url: https://example.test/broken.xml\n"
        "    rank: 3\n"
        "  - name: Viva\n"
        "    url: https://example.test/alive.xml\n"
        "    rank: 3\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CN_SOURCES_YAML", str(config_file))
    client = FakeClient(FakeResponse())

    with caplog.at_level("INFO"):
        results = fetch.fetch_all(conn, client=client)

    assert [result["name"] for result in results] == ["Viva"]
    assert len(client.calls) == 1
    assert "Removida" in caplog.text
    assert "Quebrada" in caplog.text
    assert alive is not None
