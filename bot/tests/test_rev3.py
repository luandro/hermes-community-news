"""REV3: interaction/ops review fixes."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import pytest

from bin import fetch, poll_reactions, send_full_news, serve_dm
from lib import db, dm, gateway, state, telegram, weights
from lib.select import select_daily

CHANNEL = "-1001"
REAL_CONNECT = db.connect


def _ready(add_source, add_article, **kw):
    return add_article(add_source("G1"), "T", stage="processed", summary_pt="R", **kw)


# 1 -------------------------------------------------------------------------
def test_status_delivered_not_ready_not_found(
    conn, add_source, add_article, fake_telegram_client
):
    ready = _ready(add_source, add_article)
    pending = add_article(add_source("B"), "P", stage="shortlisted")
    for article, expected in ((ready, "delivered"), (pending, "not_ready"), (999, "not_found")):
        status, ids = dm.send_full_news(
            conn, article, "5", token="T", client=fake_telegram_client()
        )
        assert (status, ids) == (expected, ["1"])


@pytest.mark.parametrize(
    "status,code", [("delivered", 0), ("not_ready", 3), ("not_found", 4)]
)
def test_cli_prints_status_and_exit_code(monkeypatch, capsys, status, code):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(
        send_full_news.dm, "send_full_news", lambda *a, **k: (status, ["7"])
    )
    assert send_full_news.main(["1", "--chat", "5"]) == code
    assert f"status={status} ids=7" in capsys.readouterr().out


# 2 -------------------------------------------------------------------------
def test_forward_lookup_requires_channel_context(conn, add_source, add_article):
    article = add_article(add_source("G1"), "x", message_id="501")
    resolve = lambda **k: dm.resolve_article(conn, forward_msg_id="501", **k)
    assert resolve(channel_id=CHANNEL) is None
    assert resolve(forward_chat_id="-999", channel_id=CHANNEL) is None
    assert resolve(forward_chat_id=CHANNEL, channel_id=CHANNEL) == article


@pytest.mark.parametrize("trusted,code", [(None, 4), ("1", 0)])
def test_cli_forward_needs_trust_env(
    monkeypatch, conn, add_source, add_article, fake_telegram_client, trusted, code
):
    _ready(add_source, add_article, message_id="501")
    client = fake_telegram_client()
    path = _path(conn)
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setenv("CN_CHANNEL_ID", CHANNEL)
    if trusted:
        monkeypatch.setenv("CN_TRUSTED_FORWARD", trusted)
    monkeypatch.setattr(send_full_news.db, "connect", lambda: REAL_CONNECT(path))
    monkeypatch.setattr(telegram.httpx, "post", client.post)

    assert send_full_news.main(["--forward", "501", "--chat", "5"]) == code
    assert (client.calls[0]["json"]["text"] == dm.NOT_FOUND) is (code == 4)


def _path(conn):
    return conn.execute("PRAGMA database_list").fetchone()[2]


def test_short_substring_title_does_not_match(conn, add_source, add_article):
    add_article(add_source("G1"), "Incêndio atinge floresta perto de Manaus")
    assert dm.resolve_article(conn, title="Manaus") is None
    assert dm.resolve_article(conn, title="atinge floresta perto") is not None


# 3 -------------------------------------------------------------------------
@pytest.mark.parametrize(
    "argv", [["1"], ["1", "--chat", "-100"], ["1", "--chat", "@canal"], ["1", "--chat", "777"]]
)
def test_cli_refuses_missing_or_public_chat(monkeypatch, capsys, argv):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setenv("CN_CHANNEL_ID", "777")
    monkeypatch.setattr(send_full_news.dm, "send_full_news", _boom)
    assert send_full_news.main(argv) == 5
    assert "--chat" in capsys.readouterr().err


def _boom(*a, **k):
    raise AssertionError("must not be called")


def test_cli_quota_blocks_21st_send(monkeypatch, capsys):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    sent = []
    monkeypatch.setattr(
        send_full_news.dm, "send_full_news",
        lambda *a, **k: sent.append(1) or ("delivered", ["1"]),
    )
    codes = [send_full_news.main(["1", "--chat", "5"]) for _ in range(21)]
    assert codes == [0] * 20 + [6]
    assert len(sent) == 20
    assert "status=quota" in capsys.readouterr().out


# 4 + 9 ---------------------------------------------------------------------
def _count_update(update_id, counts, date, message_id=501, chat=-1001):
    return {
        "update_id": update_id,
        "message_reaction_count": {
            "chat": {"id": chat, "type": "channel"},
            "message_id": message_id,
            "date": date,
            "reactions": [
                {"type": {"type": "emoji", "emoji": e}, "total_count": n}
                for e, n in counts.items()
            ],
        },
    }


def _rows(conn):
    return [
        tuple(r)
        for r in conn.execute("SELECT emoji, count FROM reactions ORDER BY emoji")
    ]


def test_reaction_count_keeps_latest_snapshot(
    conn, tmp_path, add_source, add_article, fake_telegram_client
):
    add_article(add_source("G1"), "x", message_id="501")
    for update in (
        _count_update(1, {"👍": 5, "🔥": 2}, 100),
        _count_update(2, {"👍": 3}, 200),
    ):
        client = fake_telegram_client([{"ok": True, "result": [update]}])
        poll_reactions.run_once(conn, client=client, token="T", state_dir=tmp_path)
        assert "allowed_updates" not in client.calls[0]["json"]
    assert _rows(conn) == [("👍", 3)]


def test_legacy_reactions_table_migrates_idempotently(tmp_path):
    path = tmp_path / "old.sqlite"
    old = db.sqlite3.connect(path)
    old.execute(
        "CREATE TABLE reactions (id INTEGER PRIMARY KEY, message_id TEXT, chat_id TEXT,"
        " emoji TEXT, count INT, captured_at TEXT, UNIQUE (message_id, emoji, captured_at))"
    )
    old.executemany(
        "INSERT INTO reactions (message_id, chat_id, emoji, count, captured_at)"
        " VALUES ('1', '-1', 'a', ?, ?)",
        [(1, "2026-01-01"), (4, "2026-01-02")],
    )
    old.commit()
    old.close()
    for _ in range(2):
        migrated = db.connect(path)
        assert _rows(migrated) == [("a", 4)]
        sql = migrated.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'reactions'"
        ).fetchone()[0]
        assert "chat_id, message_id, emoji" in sql
        migrated.close()


def test_weights_count_only_channel_reactions(
    monkeypatch, conn, add_source, add_article
):
    monkeypatch.setenv("CN_CHANNEL_ID", CHANNEL)
    source = add_source("G1")
    add_article(source, "x", message_id="501")
    now = datetime.now(timezone.utc)
    for chat in (CHANNEL, "555"):
        conn.execute(
            "INSERT INTO reactions (message_id, chat_id, emoji, count, captured_at)"
            " VALUES ('501', ?, 'a', 3, ?)",
            (chat, now.isoformat(timespec="seconds")),
        )
    weights.recompute(conn, now)
    assert weights.load_mults(conn, "source")[source] == weights.multiplier(3)


# 5 -------------------------------------------------------------------------
@pytest.mark.parametrize(
    "module,gate", [(serve_dm, "CN_DM_POLL"), (poll_reactions, "CN_REACTIONS_POLL")]
)
def test_pollers_yield_to_live_gateway(monkeypatch, tmp_path, caplog, module, gate):
    lock = tmp_path / "gateway.lock"
    lock.write_text(json.dumps({"pid": os.getpid()}))
    monkeypatch.setenv("CN_GATEWAY_LOCK", str(lock))
    monkeypatch.setenv(gate, "1")
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(module.db, "connect", _boom)
    with caplog.at_level(logging.INFO):
        assert module.main([]) == 0
    assert "gateway" in caplog.text


def test_get_updates_omits_allowed_updates(fake_telegram_client):
    client = fake_telegram_client([{"ok": True, "result": []}])
    telegram.get_updates(token="T", client=client)
    assert "allowed_updates" not in client.calls[0]["json"]


# 6, 7 ----------------------------------------------------------------------
def test_http_libraries_do_not_log_urls():
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).level == logging.WARNING


@pytest.mark.parametrize("write", ["offset", "quota"])
def test_state_writes_are_atomic(monkeypatch, tmp_path, write):
    state.write_offset(5, tmp_path)
    state.bump_quota("1", "d", tmp_path)
    before = {p.name: p.read_text() for p in tmp_path.iterdir()}

    def crash(*a, **k):
        raise OSError("crash")

    monkeypatch.setattr(state.os, "replace", crash)
    with pytest.raises(OSError):
        if write == "offset":
            state.write_offset(9, tmp_path)
        else:
            state.bump_quota("1", "d", tmp_path)
    assert {n: (tmp_path / n).read_text() for n in before} == before


# 10 ------------------------------------------------------------------------
def test_replay_now_makes_old_items_selectable(
    monkeypatch, conn, add_source
):
    add_source("G1", url="https://example.test/feed.xml")
    feed = (
        b'<rss version="2.0"><channel><item><title>Velha</title>'
        b"<link>https://example.test/a</link>"
        b"<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item></channel></rss>"
    )

    class Response:
        status_code, content, headers = 200, feed, {}

    path = _path(conn)
    monkeypatch.setattr(fetch.db, "connect", lambda: REAL_CONNECT(path))
    monkeypatch.setattr(fetch.config, "seed_from_yaml", lambda c, **kwargs: None)
    monkeypatch.setattr(fetch.config, "load_sources", lambda: [{"url": "https://example.test/feed.xml"}])
    monkeypatch.setattr(fetch, "_request", lambda *a, **k: Response())
    stamp = "2026-06-01T12:00:00+00:00"

    assert fetch.main(["--now", stamp]) == 0
    row = conn.execute("SELECT published_at FROM articles").fetchone()
    assert row[0] == stamp
    conn.execute("UPDATE articles SET score = 1.0, stage = 'shortlisted'")
    conn.commit()
    assert select_daily(conn, now=datetime(2026, 6, 1, 13, tzinfo=timezone.utc))


# REV3b: --title-file ---------------------------------------------------------
def test_cli_title_file_is_read_as_utf8_and_stripped(monkeypatch, tmp_path):
    seen = {}

    def fake_send(*a, **k):
        seen.update(k)
        return "delivered", ["7"]

    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(send_full_news.dm, "send_full_news", fake_send)
    path = tmp_path / "title.txt"
    path.write_bytes("  Incêndio $(id) `x` \"aspas\"\n".encode("utf-8"))

    assert send_full_news.main(["--title-file", str(path), "--chat", "5"]) == 0
    assert seen["title"] == 'Incêndio $(id) `x` "aspas"'


@pytest.mark.parametrize(
    "other", [["--title", "t"], ["--title="], ["--forward", "501"], ["1"]]
)
def test_cli_title_file_is_exclusive(monkeypatch, capsys, tmp_path, other):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(send_full_news.dm, "send_full_news", _boom)
    path = tmp_path / "title.txt"
    path.write_text("t", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        send_full_news.main([*other, "--title-file", str(path), "--chat", "5"])
    assert exc.value.code == 2
    # argparse's "unrecognized arguments" also exits 2; require the real refusal
    assert "pass either" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, b"\xff\xfe\xff"])
def test_cli_unreadable_title_file_errors_before_quota(
    monkeypatch, capsys, tmp_path, content
):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(send_full_news.dm, "send_full_news", _boom)
    monkeypatch.setattr(send_full_news.state, "bump_quota", _boom)
    path = tmp_path / "title.txt"
    if content is not None:
        path.write_bytes(content)

    assert send_full_news.main(["--title-file", str(path), "--chat", "5"]) == 1
    assert "--title-file" in capsys.readouterr().err


def test_cli_title_file_delivers_end_to_end(
    monkeypatch, conn, tmp_path, add_source, add_article, fake_telegram_client
):
    add_article(
        add_source("G1"),
        "Incêndio atinge floresta perto de Manaus",
        stage="processed",
        summary_pt="Resumo.",
    )
    db_path = _path(conn)
    client = fake_telegram_client()
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setattr(send_full_news.db, "connect", lambda: REAL_CONNECT(db_path))
    monkeypatch.setattr(telegram.httpx, "post", client.post)
    path = tmp_path / "title.txt"
    path.write_text("atinge floresta perto\n", encoding="utf-8")

    assert send_full_news.main(["--title-file", str(path), "--chat", "5"]) == 0
    assert "Resumo." in client.calls[0]["json"]["text"]


def test_lock_path_falls_back_to_hermes_home(tmp_path, monkeypatch):
    monkeypatch.delenv("CN_GATEWAY_LOCK", raising=False)
    monkeypatch.delenv("CN_PROFILE_ENV", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    assert gateway.lock_path() == tmp_path / "gateway.lock"
