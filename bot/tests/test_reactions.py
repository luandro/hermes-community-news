"""Reaction polling: gating, parsing, upsert and offset persistence."""

from __future__ import annotations

from datetime import datetime, timezone

from bin import poll_reactions


def _update(update_id, message_id, emojis, *, chat_id=-100, date=1790000000):
    return {
        "update_id": update_id,
        "message_reaction": {
            "chat": {"id": chat_id, "type": "channel"},
            "message_id": message_id,
            "date": date,
            "new_reaction": [{"type": "emoji", "emoji": e} for e in emojis],
            "old_reaction": [],
        },
    }


def _gated_main(monkeypatch):
    monkeypatch.delenv("CN_REACTIONS_POLL", raising=False)
    monkeypatch.setenv("CN_BOT_TOKEN", "T")

    def boom(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("Telegram HTTP must not be called when gated off")

    monkeypatch.setattr(poll_reactions.telegram, "get_updates", boom)
    assert poll_reactions.main([]) == 0


def test_poll_is_off_by_default(monkeypatch):
    _gated_main(monkeypatch)


def test_poll_once_upserts_counts_and_ignores_unknown_messages(
    conn, tmp_path, add_source, add_article, fake_telegram_client
):
    source = add_source(rank=5)
    article = add_article(source, "Noticia")
    conn.execute("UPDATE articles SET message_id = ? WHERE id = ?", ("501", article))
    conn.commit()

    client = fake_telegram_client(
        [
            {
                "ok": True,
                "result": [
                    _update(10, 501, ["👍", "👍", "🔥"]),
                    _update(11, 999, ["👍"]),  # no article -> ignored
                    {"update_id": 12, "message": {"text": "hello"}},  # not a reaction
                ],
            }
        ]
    )

    stats = poll_reactions.run_once(
        conn, client=client, token="T", state_dir=tmp_path
    )

    rows = {
        row["emoji"]: row["count"]
        for row in conn.execute("SELECT emoji, count FROM reactions")
    }
    assert rows == {"👍": 2, "🔥": 1}
    assert stats["recorded"] == 2
    assert stats["ignored"] == 1
    assert (tmp_path / "reactions_offset").read_text().strip() == "13"
    assert client.methods() == ["getUpdates"]


def test_poll_uses_and_advances_the_stored_offset(
    conn, tmp_path, add_source, add_article, fake_telegram_client
):
    source = add_source(rank=5)
    article = add_article(source, "Noticia")
    conn.execute("UPDATE articles SET message_id = ? WHERE id = ?", ("7", article))
    conn.commit()
    (tmp_path / "reactions_offset").write_text("41")

    client = fake_telegram_client([{"ok": True, "result": [_update(41, 7, ["❤"])]}])
    poll_reactions.run_once(conn, client=client, token="T", state_dir=tmp_path)

    sent = client.calls[0]["json"]
    assert sent["offset"] == 41
    assert (tmp_path / "reactions_offset").read_text().strip() == "42"


def test_poll_private_reaction_replaces_the_snapshot(
    conn, tmp_path, add_source, add_article, fake_telegram_client
):
    source = add_source(rank=5)
    article = add_article(source, "Noticia")
    conn.execute("UPDATE articles SET message_id = ? WHERE id = ?", ("8", article))
    conn.commit()

    for update in (
        _update(1, 8, ["👍"], date=100),
        _update(2, 8, ["🔥"], date=200),
    ):
        client = fake_telegram_client([{"ok": True, "result": [update]}])
        poll_reactions.run_once(conn, client=client, token="T", state_dir=tmp_path)

    rows = conn.execute("SELECT emoji, count, captured_at FROM reactions").fetchall()
    second_capture = datetime.fromtimestamp(200, tz=timezone.utc).isoformat(
        timespec="seconds"
    )
    assert [tuple(row) for row in rows] == [("🔥", 1, second_capture)]
