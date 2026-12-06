"""DM handler: payload parsing, forwarding, readiness, audio fallback, quota."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from bin import serve_dm

NOW = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)


def _message_update(update_id, text, chat_id=555):
    return {
        "update_id": update_id,
        "message": {
            "message_id": 900 + update_id,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id},
            "text": text,
        },
    }


def _forwarded_update(update_id, forward_message_id, chat_id=555, channel=-100999777666):
    return {
        "update_id": update_id,
        "message": {
            "message_id": 950 + update_id,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id},
            "forward_from_chat": {"id": channel, "type": "channel"},
            "forward_from_message_id": forward_message_id,
        },
    }


def test_parse_article_reference():
    assert serve_dm.parse_article_ref("/start art_174") == 174
    assert serve_dm.parse_article_ref("art_9") == 9
    assert serve_dm.parse_article_ref("/startart_12") is None
    assert serve_dm.parse_article_ref("hello art_5") is None
    assert serve_dm.parse_article_ref("/start other") is None
    assert serve_dm.parse_article_ref(None) is None


def test_dm_is_off_by_default(monkeypatch):
    monkeypatch.delenv("CN_DM_POLL", raising=False)
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setenv("CN_CHANNEL_ID", "-100999777666")

    def boom(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("Telegram HTTP must not be called when gated off")

    monkeypatch.setattr(serve_dm.telegram, "get_updates", boom)
    assert serve_dm.main([]) == 0


def _processed_article(
    conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
    *, with_full=True
):
    source = add_source("G1", rank=5)
    theme = add_theme("Amazonia")
    article = add_article(
        source,
        "Titulo original",
        stage="processed",
        summary_pt="Resumo em portugues.",
        body_pt="Corpo completo em portugues.",
        title_pt="Titulo traduzido",
    )
    add_article_theme(article, theme, 1.0)
    full = tmp_path / "full.ogg"
    summary = tmp_path / "summary.ogg"
    full.write_bytes(b"OggSfull")
    summary.write_bytes(b"OggSsummary")
    conn.execute(
        "UPDATE articles SET audio_full = ?, audio_summary = ? WHERE id = ?",
        (str(full) if with_full else None, str(summary), article),
    )
    conn.commit()
    return article


def test_ready_flow_sends_text_then_full_audio(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(1, f"/start art_{article}")]}]
    )

    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == ["getUpdates", "sendMessage", "sendVoice"]
    text = client.calls[1]["json"]["text"]
    assert "Titulo traduzido" in text
    assert "G1" in text and "Amazonia" in text
    assert "Resumo em portugues." in text
    assert "🔊 áudio completo segue a seguir" in text
    assert client.calls[2]["data"]["chat_id"] == "555"


def test_ready_flow_uses_summary_voice_without_full_audio(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
        with_full=False,
    )
    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(1, f"/start art_{article}")]}]
    )

    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == ["getUpdates", "sendMessage", "sendVoice"]
    assert "summary.ogg" in client.calls[2]["files"]["voice"][0]


def test_send_audio_400_falls_back_to_send_voice(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    mp3 = tmp_path / "full.mp3"
    (tmp_path / "full.ogg").rename(mp3)
    conn.execute(
        "UPDATE articles SET audio_full = ? WHERE id = ?", (str(mp3), article)
    )
    conn.commit()
    client = fake_telegram_client(
        [
            {"ok": True, "result": [_message_update(1, f"art_{article}")]},
            {"ok": True, "result": {"message_id": 11}},
            serve_dm.telegram.TelegramError("bad request", status_code=400),
        ]
    )

    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == [
        "getUpdates", "sendMessage", "sendAudio", "sendVoice",
    ]
    assert "full.mp3" in client.calls[3]["files"]["voice"][0]


def test_not_ready_flow_replies_without_audio(
    conn, tmp_path, add_source, add_theme, add_article, fake_telegram_client,
):
    source = add_source("G1", rank=5)
    article = add_article(source, "Ainda nao pronta", stage="shortlisted")
    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(1, f"/start art_{article}")]}]
    )

    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == ["getUpdates", "sendMessage"]
    assert "sendo preparada em versão acessível" in client.calls[1]["json"]["text"]


def test_forwarded_channel_message_maps_to_article(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    conn.execute("UPDATE articles SET message_id = '501' WHERE id = ?", (article,))
    conn.commit()

    client = fake_telegram_client(
        [{"ok": True, "result": [_forwarded_update(1, 501)]}]
    )
    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == ["getUpdates", "sendMessage", "sendVoice"]
    assert "Titulo traduzido" in client.calls[1]["json"]["text"]


def test_forward_mapping_uses_shared_resolve_article(conn, monkeypatch):
    seen = {}

    def fake_resolve(connection, *, forward_msg_id=None, **context):
        seen.update(
            connection=connection,
            context=context,
            forward_msg_id=forward_msg_id,
        )
        return 174

    monkeypatch.setattr(serve_dm.dm, "resolve_article", fake_resolve)

    assert serve_dm._article_for_forwarded_message(conn, 501, "-1", "-1") == 174
    assert seen == {
        "connection": conn,
        "context": {"forward_chat_id": "-1", "channel_id": "-1"},
        "forward_msg_id": 501,
    }


def test_forward_from_another_channel_is_ignored(
    conn, tmp_path, add_source, add_article, fake_telegram_client,
):
    source = add_source(rank=5)
    article = add_article(source, "X", stage="processed")
    conn.execute("UPDATE articles SET message_id = '7' WHERE id = ?", (article,))
    conn.commit()

    client = fake_telegram_client(
        [{"ok": True, "result": [_forwarded_update(1, 7, channel=-123)]}]
    )
    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )
    assert client.methods() == ["getUpdates"]


def test_quota_blocks_the_21st_reply_per_chat(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    quota = {"555": {"date": NOW.date().isoformat(), "count": 20}}
    (tmp_path / "dm_quota.json").write_text(json.dumps(quota))

    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(1, f"/start art_{article}")]}]
    )
    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods() == ["getUpdates"]


def test_quota_allows_up_to_twenty(conn, tmp_path, add_source, add_theme,
                                   add_article, add_article_theme,
                                   fake_telegram_client):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    quota = {"555": {"date": NOW.date().isoformat(), "count": 19}}
    (tmp_path / "dm_quota.json").write_text(json.dumps(quota))

    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(1, f"/start art_{article}")]}]
    )
    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path,
        channel_id="-100999777666", now=NOW,
    )

    assert client.methods()[:2] == ["getUpdates", "sendMessage"]
    stored = json.loads((tmp_path / "dm_quota.json").read_text())
    assert stored["555"]["count"] == 20


def test_offset_is_shared_and_advanced(
    conn, tmp_path, add_source, add_article, fake_telegram_client
):
    source = add_source(rank=5)
    article = add_article(source, "X", stage="processed")
    (tmp_path / "reactions_offset").write_text("70")
    client = fake_telegram_client(
        [{"ok": True, "result": [_message_update(70, f"/start art_{article}")]}]
    )

    serve_dm.run_once(
        conn, client=client, token="T", state_dir=tmp_path, channel_id="-1",
        now=NOW,
    )

    assert client.calls[0]["json"]["offset"] == 70
    assert (tmp_path / "reactions_offset").read_text().strip() == "71"
