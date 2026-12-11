"""REV5: MCP tool, global DM cap, circuit breaker, ffmpeg/connect/attempt limits."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import pathlib
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from bin import mcp_matinta, post_daily, process, send_full_news
from lib import accessibility, db, dm, llm, state, tts

ROOT = pathlib.Path(__file__).resolve().parents[1]
MESSAGES = [{"role": "user", "content": "hi"}]


# --- global + per-chat caps ------------------------------------------------


def test_per_chat_cap_is_20(tmp_path):
    assert all(state.bump_quota("1", "d", tmp_path) for _ in range(20))
    assert not state.bump_quota("1", "d", tmp_path)
    assert state.bump_quota("2", "d", tmp_path)


def test_global_cap_is_300_across_chats_and_resets_daily(tmp_path):
    for chat in range(15):
        assert all(state.bump_quota(chat, "d", tmp_path) for _ in range(20))
    assert not state.bump_quota("new-chat", "d", tmp_path)
    assert state.bump_quota("new-chat", "e", tmp_path)


def test_per_chat_refusal_does_not_consume_a_global_slot(tmp_path):
    assert state.bump_quota("1", "d", tmp_path, limit=1, global_limit=2)
    assert not state.bump_quota("1", "d", tmp_path, limit=1, global_limit=2)
    assert state.bump_quota("2", "d", tmp_path, limit=1, global_limit=2)
    assert not state.bump_quota("3", "d", tmp_path, limit=1, global_limit=2)


# --- MCP tool --------------------------------------------------------------


@pytest.fixture
def run_script(monkeypatch):
    """Replace subprocess.run; record argv and the title file's content."""
    seen = {}

    def install(stdout="", returncode=0, error=None):
        def fake(argv, **kwargs):
            path = pathlib.Path(argv[argv.index("--title-file") + 1])
            seen.update(argv=argv, kwargs=kwargs, path=path,
                        title=path.read_text(encoding="utf-8"))
            if error is not None:
                raise error
            return subprocess.CompletedProcess(argv, returncode, stdout, "secret")

        monkeypatch.setattr(mcp_matinta.subprocess, "run", fake)
        return seen

    return install


def audit_lines():
    return (state.state_dir() / "dm_audit.log").read_text().splitlines()


@pytest.mark.parametrize(
    "stdout, code, status, ids, notice",
    [
        ("status=delivered ids=11,12\n", 0, "delivered", ["11", "12"], ""),
        ("status=not_ready ids=7\n", 3, "not_ready", ["7"], dm.NOT_READY),
        ("status=not_found ids=8\n", 4, "not_found", ["8"], dm.NOT_FOUND),
        ("status=quota ids=\n", 6, "quota", [], mcp_matinta.NOTICES["quota"]),
        ("", 5, "refused", [], mcp_matinta.NOTICES["refused"]),
        ("", 1, "error", [], mcp_matinta.NOTICES["error"]),
    ],
)
def test_tool_parses_script_result(run_script, stdout, code, status, ids, notice):
    seen = run_script(stdout, code)
    result = mcp_matinta.send_full_news("Manchete $(rm -rf /)", 555)

    assert result == {"status": status, "ids": ids, "notice": notice}
    assert seen["argv"] == [
        str(ROOT / ".venv/bin/python"), str(ROOT / "bin/send_full_news.py"),
        "--title-file", str(seen["path"]), "--chat", "555",
    ]
    assert not seen["kwargs"].get("shell")
    assert seen["title"] == "Manchete $(rm -rf /)"
    assert not seen["path"].exists()
    (line,) = audit_lines()
    assert "chat=555" in line and f"status={status}" in line


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("x", 1), OSError("no python")]
)
def test_tool_failure_is_audited_and_tempfile_removed(run_script, error):
    seen = run_script(error=error)
    assert mcp_matinta.send_full_news("T", 555)["status"] == "error"
    assert not seen["path"].exists()
    assert "status=error" in audit_lines()[0]


def test_audit_line_truncates_title_and_cannot_be_forged(run_script):
    run_script("status=delivered ids=1\n")
    mcp_matinta.send_full_news("a\nforged status=x" + "b" * 200 + "TAIL", 5)
    (line,) = audit_lines()
    datetime.fromisoformat(line.split("\t")[0].replace("Z", "+00:00"))
    assert "TAIL" not in line and "b" * 50 in line


def test_tool_reports_global_cap_from_the_real_script(monkeypatch):
    today = datetime.now(timezone.utc).date().isoformat()
    for chat in range(15):
        for _ in range(20):
            state.bump_quota(chat, today)

    def in_process(argv, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = send_full_news.main(argv[2:])
        return subprocess.CompletedProcess(argv, code, out.getvalue(), "")

    monkeypatch.setattr(mcp_matinta.subprocess, "run", in_process)
    assert mcp_matinta.send_full_news("T", 999)["status"] == "quota"


def test_server_over_stdio_lists_exactly_one_tool():
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "bin/mcp_matinta.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        for request in requests:
            proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.flush()
        reply = {}
        while reply.get("id") != 2:
            line = proc.stdout.readline()
            assert line, "server exited before answering tools/list"
            reply = json.loads(line)
    finally:
        proc.kill()
        proc.wait()

    (tool,) = reply["result"]["tools"]
    assert tool["name"] == "send_full_news"
    assert sorted(tool["inputSchema"]["required"]) == ["chat_id", "title"]
    assert tool["inputSchema"]["properties"]["chat_id"]["type"] == "integer"


# --- LLM connect retry -----------------------------------------------------


class FlakyClient:
    def __init__(self, error, failures):
        self.error, self.failures, self.calls = error, failures, 0

    def post(self, url, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error("down")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "ok"}}]},
        )


@pytest.fixture
def llm_key(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    monkeypatch.setattr(llm, "time", SimpleNamespace(sleep=lambda s: None))


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_llm_retries_a_connect_failure_once(llm_key, error):
    client = FlakyClient(error, 1)
    assert llm.chat(MESSAGES, client=client) == "ok"
    assert client.calls == 2


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
def test_llm_gives_up_after_one_connect_retry(llm_key, error):
    client = FlakyClient(error, 9)
    with pytest.raises(llm.LLMConnectionError):
        llm.chat(MESSAGES, client=client)
    assert client.calls == 2


def test_llm_dropped_connection_is_a_connection_error_without_retry(llm_key):
    client = FlakyClient(httpx.RemoteProtocolError, 9)
    with pytest.raises(llm.LLMConnectionError):
        llm.chat(MESSAGES, client=client)
    assert client.calls == 1


# --- circuit breaker -------------------------------------------------------


def _articles(add_source, add_article, count=3):
    source = add_source()
    return [
        add_article(source, f"Story {n}", stage="shortlisted", body="Body.",
                    body_lang="en")
        for n in range(count)
    ]


def _run(conn, translate, synthesize=lambda text, path: str(path)):
    return accessibility.run(
        conn, translate=translate, simplify=lambda text: "Resumo.",
        caption=lambda article: None, synthesize=synthesize,
    )


@pytest.mark.parametrize("error", [llm.LLMTimeout, "LLMConnectionError"])
def test_batch_stops_after_first_llm_outage(
    conn, add_source, add_article, monkeypatch, caplog, error
):
    error = getattr(llm, error) if isinstance(error, str) else error
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    _articles(add_source, add_article)
    calls = []

    def translate(text, target="pt-BR"):
        calls.append(text)
        raise error("down")

    with caplog.at_level(logging.WARNING):
        stats = _run(conn, translate)

    assert len(calls) == 1
    assert stats == {"processed": 0, "candidates": 3, "failed": 1}
    assert len([r for r in caplog.records if "skipping" in r.getMessage()]) == 1


def test_batch_continues_after_a_non_outage_llm_error(
    conn, add_source, add_article, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    _articles(add_source, add_article)

    def translate(text, target="pt-BR"):
        raise llm.LLMError("bad JSON")

    assert _run(conn, translate)["failed"] == 3


@pytest.mark.parametrize("name", ["LLMTimeout", "LLMConnectionError"])
def test_post_daily_stops_llm_work_after_an_outage(conn, monkeypatch, name):
    seen = []

    def failing(conn, article_id, lock_wait=None):
        seen.append(article_id)
        raise getattr(llm, name)("down")

    monkeypatch.setattr(post_daily.accessibility, "process_article", failing)
    post_daily._ensure_accessible(conn, [{"id": 1}, {"id": 2}, {"id": 3}])
    assert seen == [1]


# --- ffmpeg timeout --------------------------------------------------------


def test_ffmpeg_timeout_keeps_mp3_and_removes_partial_ogg(monkeypatch, tmp_path):
    seen = {}

    def slow(argv, **kwargs):
        seen.update(kwargs)
        pathlib.Path(argv[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(tts, "_speak", lambda t, v, p: p.write_bytes(b"mp3"))
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(tts.subprocess, "run", slow)
    tts.reset_log_once()

    assert tts.synthesize("Olá.", tmp_path / "a.ogg") == str(tmp_path / "a.mp3")
    assert seen["timeout"] == 300
    assert not (tmp_path / "a.ogg").exists()


# --- attempt counter -------------------------------------------------------


def _row(conn, article_id):
    return conn.execute(
        "SELECT * FROM articles WHERE id = ?", (article_id,)
    ).fetchone()


def _attempt(conn, article_id, synthesize=lambda text, path: None):
    return accessibility.process_article(
        conn, article_id, translate=lambda text: "PT",
        simplify=lambda text: "Resumo.", caption=lambda a: None,
        synthesize=synthesize,
    )


def test_three_failed_attempts_mark_access_failed(
    conn, add_source, add_article, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    (article,) = _articles(add_source, add_article, 1)

    def boom(text, path):
        raise RuntimeError("boom")

    _attempt(conn, article)  # partial: no audio
    with pytest.raises(RuntimeError):
        _attempt(conn, article, boom)
    assert (_row(conn, article)["access_attempts"],
            _row(conn, article)["stage"]) == (2, "shortlisted")

    assert _attempt(conn, article)["status"] == "failed"
    assert _row(conn, article)["stage"] == "access_failed"

    def never(text, path):
        raise AssertionError("no more work after 3 strikes")

    assert _attempt(conn, article, never)["status"] == "failed"
    assert _row(conn, article)["access_attempts"] == 3


def test_third_attempt_raising_also_marks_access_failed(
    conn, add_source, add_article, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    (article,) = _articles(add_source, add_article, 1)
    _attempt(conn, article)
    _attempt(conn, article)

    def boom(text, path):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        _attempt(conn, article, boom)
    assert _row(conn, article)["stage"] == "access_failed"


def test_success_on_third_attempt_is_processed_and_not_recounted(
    conn, add_source, add_article, monkeypatch
):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    (article,) = _articles(add_source, add_article, 1)
    _attempt(conn, article)
    _attempt(conn, article)
    ok = lambda text, path: str(path)  # noqa: E731
    assert _attempt(conn, article, ok)["status"] == "processed"
    assert _attempt(conn, article, ok)["status"] == "skipped"
    assert _row(conn, article)["access_attempts"] == 3


@pytest.mark.parametrize("by", ["id", "title"])
def test_access_failed_article_is_reported_not_found(
    conn, add_source, add_article, fake_telegram_client, by
):
    article = add_article(add_source(), "Uma manchete bem comprida aqui",
                          stage="access_failed")
    client = fake_telegram_client()
    status, _ids = dm.send_full_news(
        conn, article if by == "id" else None, "555",
        title=None if by == "id" else "Uma manchete bem comprida aqui",
        token="T", client=client,
    )
    assert status == dm.STATUS_NOT_FOUND
    assert client.calls[0]["json"]["text"] == dm.NOT_FOUND


def test_access_attempts_migration_is_idempotent(tmp_path):
    path = tmp_path / "old.sqlite"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, url_hash TEXT,"
                " source_id INT, title TEXT, stage TEXT, first_seen_at TEXT,"
                " score REAL)")
    old.execute("INSERT INTO articles (id) VALUES (1)")
    old.commit()
    old.close()
    for _ in range(2):
        connection = db.connect(path)
        assert _row(connection, 1)["access_attempts"] == 0
        connection.close()


def test_dedup_still_matches_against_access_failed_articles(
    conn, add_source, add_article
):
    source = add_source()
    title = "Garimpo ilegal avança sobre terra indígena no Pará"
    add_article(source, title, stage="access_failed")
    new = add_article(source, title)
    candidate = dict(_row(conn, new))
    assert process._dedup(conn, [candidate], datetime.now(timezone.utc)) == (0, 1)
