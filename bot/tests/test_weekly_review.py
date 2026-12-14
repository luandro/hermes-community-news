"""Weekly v1.2.2: DM preview + senior review gate before the channel send.

The channel only receives finished products: the recap is previewed to the
maintainer DM (``CN_MAINTAINER_DM_ID``), then the ``claude`` CLI reviews it
against the channel standards, and only an ``APPROVE`` verdict lets the
channel sends happen.  Anything else -- a ``REQUEST_CHANGES`` verdict, a
missing verdict, a CLI failure or timeout -- must leave the channel
untouched, mark the weekly claim ``failed`` and tell the maintainer.
"""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone

from bin import post_weekly
from lib.util import iso_utc


def _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme, title="Revisada"):
    """Shared setup: one processed article, channel + maintainer DM ids."""
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_MAINTAINER_DM_ID", "777")
    monkeypatch.setenv("CN_WEEKLY_REVIEW", "1")
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "0")
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "0")
    source = add_source(rank=5)
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    article = add_article(
        source,
        title,
        stage="processed",
        score=1.0,
        first_seen_at=when,
        title_pt=f"PT {title}",
        summary_pt="Frase. Outra.",
    )
    add_article_theme(article, theme, 1.0)


def _record_sends(monkeypatch):
    sent = []

    def fake_send(chat_id, text, parse_mode=None):
        sent.append((str(chat_id), text, parse_mode))
        return str(900 + len(sent))

    monkeypatch.setattr(post_weekly.telegram, "send_message", fake_send)
    return sent


def _weekly_status(conn):
    return conn.execute(
        "SELECT status FROM posts WHERE kind = 'weekly'"
    ).fetchone()["status"]


# --- verdict parsing ---------------------------------------------------------


def test_verdict_from_output_matches_line_start_tolerant_of_preamble():
    assert post_weekly._verdict_from_output("APPROVE") == "APPROVE"
    assert post_weekly._verdict_from_output("REQUEST_CHANGES") == (
        "REQUEST_CHANGES"
    )
    assert post_weekly._verdict_from_output(
        "Uma linha de preambulo.\nOutra linha.\nAPPROVE"
    ) == "APPROVE"
    assert post_weekly._verdict_from_output(
        "REQUEST_CHANGES: datas relativas envelhecem"
    ) == "REQUEST_CHANGES"


def test_verdict_from_output_missing_verdict_is_none():
    assert post_weekly._verdict_from_output("parece bom para mim") is None
    assert post_weekly._verdict_from_output("") is None
    assert post_weekly._verdict_from_output(None) is None


def test_verdict_from_output_deliberation_line_is_not_a_verdict():
    # The reviewer thinking out loud must not count as approval.
    assert post_weekly._verdict_from_output(
        "APPROVE or REQUEST_CHANGES? Checking the channel standards first."
    ) is None
    assert post_weekly._verdict_from_output(
        "Devo APPROVE ou REQUEST_CHANGES? Vou verificar."
    ) is None


def test_verdict_from_output_verdict_label_line_counts():
    assert post_weekly._verdict_from_output(
        "Verdict: REQUEST_CHANGES"
    ) == "REQUEST_CHANGES"
    assert post_weekly._verdict_from_output("verdict: APPROVE") == "APPROVE"


def test_verdict_from_output_longer_word_is_not_a_verdict():
    assert post_weekly._verdict_from_output("APPROVED") is None
    assert post_weekly._verdict_from_output("REQUEST_CHANGES_ALL") is None


def test_weekly_review_enabled_default_on(monkeypatch):
    monkeypatch.delenv("CN_WEEKLY_REVIEW", raising=False)
    assert post_weekly.weekly_review_enabled() is True
    for off in ("0", "false", "FALSE"):
        monkeypatch.setenv("CN_WEEKLY_REVIEW", off)
        assert post_weekly.weekly_review_enabled() is False


# --- approve path ------------------------------------------------------------


def test_review_gate_approve_sends_dm_preview_then_channel(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    sent = _record_sends(monkeypatch)
    prompts = []

    def fake_runner(prompt):
        prompts.append(prompt)
        return "Preambulo do revisor.\nAPPROVE"

    monkeypatch.setattr(post_weekly, "_run_claude_review", fake_runner)

    assert post_weekly.main([]) == 0

    # Order: maintainer DM preview FIRST, then the channel text.
    assert [chat_id for chat_id, _text, _mode in sent] == ["777", "-100123"]
    dm_chat, dm_text, dm_mode = sent[0]
    assert "Prévia" in dm_text
    assert "Resumo da semana" in dm_text  # the preview carries the recap
    assert dm_mode == "HTML"
    assert "PT Revisada" in sent[1][1]
    # The review prompt embeds the rendered message.
    assert len(prompts) == 1
    assert "Resumo da semana" in prompts[0]
    assert "PT Revisada" in prompts[0]
    assert _weekly_status(conn) == "sent"


# --- rejection paths ---------------------------------------------------------


def test_review_gate_reject_blocks_channel_fails_claim_and_rerun_repreviews(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    capsys,
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    sent = _record_sends(monkeypatch)
    verdicts = iter(["REQUEST_CHANGES: datas relativas envelhecem", "APPROVE"])
    runner_calls = []

    def fake_runner(prompt):
        runner_calls.append(prompt)
        return next(verdicts)

    monkeypatch.setattr(post_weekly, "_run_claude_review", fake_runner)

    assert post_weekly.main([]) == 1

    # Channel untouched: only the maintainer DM saw anything.
    assert [chat_id for chat_id, _text, _mode in sent] == ["777", "777"]
    assert "REQUEST_CHANGES" in sent[1][1]  # the notice carries the verdict
    assert _weekly_status(conn) == "failed"
    # Photos and the podcast were never claimed.
    kinds = {
        row["kind"] for row in conn.execute("SELECT kind FROM posts")
    }
    assert kinds == {"weekly"}
    assert "review gate" in capsys.readouterr().err

    # A rerun after the fix re-previews and only then sends to the channel.
    assert post_weekly.main([]) == 0
    assert len(runner_calls) == 2
    assert [chat_id for chat_id, _text, _mode in sent] == [
        "777", "777", "777", "-100123",
    ]
    assert _weekly_status(conn) == "sent"


def test_review_gate_runner_timeout_same_as_rejection(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    sent = _record_sends(monkeypatch)

    def broken_runner(prompt):
        raise subprocess.TimeoutExpired(cmd="claude", timeout=120)

    monkeypatch.setattr(post_weekly, "_run_claude_review", broken_runner)

    assert post_weekly.main([]) == 1

    assert [chat_id for chat_id, _text, _mode in sent] == ["777", "777"]
    assert "TimeoutExpired" in sent[1][1]
    assert _weekly_status(conn) == "failed"


def test_review_gate_timeout_notice_does_not_flood_the_dm(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    """TimeoutExpired embeds the whole command (and so the recap prompt).

    The DM notice carries the error in its reason AND its detail, so an
    untruncated rendering floods the maintainer with the recap twice.
    """
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    sent = _record_sends(monkeypatch)
    huge_cmd = "claude -p " + "X" * 5000

    def slow_runner(prompt):
        raise subprocess.TimeoutExpired(cmd=huge_cmd, timeout=120)

    monkeypatch.setattr(post_weekly, "_run_claude_review", slow_runner)

    assert post_weekly.main([]) == 1

    notice = sent[1][1]
    assert "TimeoutExpired" in notice
    assert "X" * 250 not in notice  # the embedded command is truncated
    assert len(notice) < 1000


def test_review_gate_output_without_verdict_rejects(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    sent = _record_sends(monkeypatch)
    monkeypatch.setattr(
        post_weekly, "_run_claude_review", lambda prompt: "parece ok"
    )

    assert post_weekly.main([]) == 1

    assert [chat_id for chat_id, _text, _mode in sent] == ["777", "777"]
    assert _weekly_status(conn) == "failed"


def test_review_gate_missing_maintainer_dm_id_refuses_to_post(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch,
    capsys,
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    monkeypatch.delenv("CN_MAINTAINER_DM_ID", raising=False)
    sent = _record_sends(monkeypatch)
    monkeypatch.setattr(
        post_weekly, "_run_claude_review",
        lambda prompt: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    assert post_weekly.main([]) == 1

    assert sent == []  # nothing anywhere: no channel post, no preview
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
    assert "CN_MAINTAINER_DM_ID" in capsys.readouterr().err


# --- the review CLI invocation -----------------------------------------------


def test_run_claude_review_isolates_user_mcp_and_settings(monkeypatch):
    """The reviewer must not inherit this machine's MCP/user settings.

    User-configured MCP servers or settings hooks could otherwise alter
    the reviewer's output; the gate reads only its own flags.
    """
    recorded = {}

    class _Completed:
        stdout = "APPROVE"
        stderr = ""

    def fake_run(argv, **kwargs):
        recorded["argv"] = argv
        recorded["kwargs"] = kwargs
        return _Completed()

    monkeypatch.setattr(post_weekly.subprocess, "run", fake_run)

    assert post_weekly._run_claude_review("revise") == "APPROVE"

    argv = recorded["argv"]
    assert "--strict-mcp-config" in argv  # skip user/project MCP configs
    sources = argv.index("--setting-sources")
    assert argv[sources + 1] == ""  # load no user/project/local settings
    tools = argv.index("--allowedTools")
    assert argv[tools + 1] == ""  # still no tools for the reviewer
    assert recorded["kwargs"]["timeout"] == post_weekly.GATE_TIMEOUT_SECONDS


# --- gate off: the old behavior ----------------------------------------------


def test_review_gate_disabled_skips_preview_and_runner(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    _review_env(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme)
    monkeypatch.setenv("CN_WEEKLY_REVIEW", "0")
    monkeypatch.delenv("CN_MAINTAINER_DM_ID", raising=False)
    sent = _record_sends(monkeypatch)
    monkeypatch.setattr(
        post_weekly, "_run_claude_review",
        lambda prompt: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    assert post_weekly.main([]) == 0

    assert [chat_id for chat_id, _text, _mode in sent] == ["-100123"]
    assert _weekly_status(conn) == "sent"
