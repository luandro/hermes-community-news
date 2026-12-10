"""Shared full-news delivery (``lib/dm.py``) and the ``send_full_news`` CLI.

The IM gateway owns ``getUpdates``; these flows must never poll.  Every HTTP
call goes through the fake Telegram client from ``conftest.py``.
"""

from __future__ import annotations

import math

import pytest

from bin import send_full_news
from lib import dm
from lib import embed as embed_mod


def unit(cos_value: float) -> list[float]:
    """A 2-D unit vector whose cosine with ``[1, 0]`` is ``cos_value``."""
    return [cos_value, math.sqrt(max(0.0, 1.0 - cos_value * cos_value))]


def store_embedding(conn, article_id, vector):
    conn.execute(
        "UPDATE articles SET embedding = ? WHERE id = ?",
        (embed_mod.to_blob(vector), article_id),
    )
    conn.commit()


def _processed_article(
    conn,
    add_source,
    add_theme,
    add_article,
    add_article_theme,
    tmp_path,
    *,
    with_full=True,
    with_summary=True,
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
        (
            str(full) if with_full else None,
            str(summary) if with_summary else None,
            article,
        ),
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
        [
            {"ok": True, "result": {"message_id": 11}},
            {"ok": True, "result": {"message_id": 12}},
        ]
    )

    _status, ids = dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage", "sendVoice"]
    assert ids == ["11", "12"]
    text = client.calls[0]["json"]["text"]
    assert "Titulo traduzido" in text
    assert "G1" in text and "Amazonia" in text
    assert "Resumo em portugues." in text
    assert "🔊 áudio completo segue a seguir" in text
    assert client.calls[1]["data"]["chat_id"] == "555"
    assert "full.ogg" in client.calls[1]["files"]["voice"][0]


def test_not_processed_flow_sends_notice_only(
    conn, tmp_path, add_source, add_article, fake_telegram_client,
):
    source = add_source("G1", rank=5)
    article = add_article(source, "Ainda nao pronta", stage="shortlisted")
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 21}}])

    _status, ids = dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage"]
    assert ids == ["21"]
    assert "sendo preparada em versão acessível" in client.calls[0]["json"]["text"]


def test_unknown_article_is_treated_as_not_ready(
    conn, fake_telegram_client,
):
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 22}}])

    dm.send_full_news(conn, 999999, "555", token="T", client=client)

    assert client.methods() == ["sendMessage"]
    assert "sendo preparada em versão acessível" in client.calls[0]["json"]["text"]


def test_falls_back_to_summary_voice_without_full_audio(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
        with_full=False,
    )
    client = fake_telegram_client(
        [
            {"ok": True, "result": {"message_id": 31}},
            {"ok": True, "result": {"message_id": 32}},
        ]
    )

    _status, ids = dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage", "sendVoice"]
    assert ids == ["31", "32"]
    assert "summary.ogg" in client.calls[1]["files"]["voice"][0]


def test_send_audio_400_falls_back_to_voice(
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
            {"ok": True, "result": {"message_id": 41}},
            dm.telegram.TelegramError("bad request", status_code=400),
            {"ok": True, "result": {"message_id": 42}},
        ]
    )

    _status, ids = dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage", "sendAudio", "sendVoice"]
    assert ids == ["41", "42"]
    assert "full.mp3" in client.calls[2]["files"]["voice"][0]


def test_no_audio_files_sends_text_only(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
        with_full=False, with_summary=False,
    )
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 51}}])

    _status, ids = dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage"]
    assert ids == ["51"]


def test_missing_full_file_falls_back_to_summary_voice(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    (tmp_path / "full.ogg").unlink()
    client = fake_telegram_client(
        [
            {"ok": True, "result": {"message_id": 61}},
            {"ok": True, "result": {"message_id": 62}},
        ]
    )

    dm.send_full_news(conn, article, "555", token="T", client=client)

    assert client.methods() == ["sendMessage", "sendVoice"]
    assert "summary.ogg" in client.calls[1]["files"]["voice"][0]


def test_summary_fallback_note_promises_summary_audio(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client, caplog,
):
    """Only summary audio exists: the note must promise the summary, not the
    full audio that will not be sent, and the fallback must be logged."""
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
        with_full=False,
    )
    client = fake_telegram_client(
        [
            {"ok": True, "result": {"message_id": 101}},
            {"ok": True, "result": {"message_id": 102}},
        ]
    )

    with caplog.at_level("WARNING"):
        dm.send_full_news(conn, article, "555", token="T", client=client)

    text = client.calls[0]["json"]["text"]
    assert "resumo em áudio" in text
    assert "áudio completo" not in text
    assert "full audio unavailable" in caplog.text


def test_no_audio_drops_the_audio_note(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    """No audio at all: the closing audio promise must be dropped."""
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path,
        with_full=False, with_summary=False,
    )
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 111}}])

    dm.send_full_news(conn, article, "555", token="T", client=client)

    text = client.calls[0]["json"]["text"]
    assert "🔊" not in text
    assert "segue a seguir" not in text


def test_resolve_article_by_id_and_forward_message(
    conn, add_source, add_article,
):
    source = add_source("G1", rank=5)
    by_id = add_article(source, "por id")
    by_forward = add_article(source, "por forward", message_id="501")

    assert dm.resolve_article(conn, article_id=by_id) == by_id
    ctx = {"forward_chat_id": "-1", "channel_id": "-1"}
    assert dm.resolve_article(conn, forward_msg_id="501", **ctx) == by_forward
    assert dm.resolve_article(conn, forward_msg_id=501, **ctx) == by_forward
    assert dm.resolve_article(conn, article_id=999999) is None
    assert dm.resolve_article(conn, forward_msg_id="404") is None
    assert dm.resolve_article(conn) is None


def test_forward_flow_sends_the_mapped_article(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    conn.execute("UPDATE articles SET message_id = '501' WHERE id = ?", (article,))
    conn.commit()
    client = fake_telegram_client(
        [
            {"ok": True, "result": {"message_id": 71}},
            {"ok": True, "result": {"message_id": 72}},
        ]
    )

    _status, ids = dm.send_full_news(
        conn, None, "555", token="T", client=client, forward_msg_id="501",
        forward_chat_id="-1", channel_id="-1",
    )

    assert client.methods() == ["sendMessage", "sendVoice"]
    assert ids == ["71", "72"]
    assert "Titulo traduzido" in client.calls[0]["json"]["text"]


def test_unknown_forward_sends_polite_not_found(
    conn, fake_telegram_client,
):
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 91}}])

    _status, ids = dm.send_full_news(
        conn, None, "555", token="T", client=client, forward_msg_id="404"
    )

    assert client.methods() == ["sendMessage"]
    assert ids == ["91"]
    assert client.calls[0]["json"]["text"] == dm.NOT_FOUND
    assert "Não encontrei essa notícia" in dm.NOT_FOUND
    assert "art_" not in dm.NOT_FOUND


# --------------------------------------------------------------------------
# Title lookup
# --------------------------------------------------------------------------

def test_resolve_article_by_exact_title_is_accent_insensitive(
    conn, add_source, add_article,
):
    source = add_source("G1", rank=5)
    target = add_article(
        source, "Falta de mascaras PFF2 e N95 em Manaus"
    )
    add_article(source, "Economia brasileira cresce no trimestre")

    assert dm.resolve_article(
        conn, title="Falta de máscaras PFF2 e N95 em Manaus"
    ) == target
    assert dm.resolve_article(
        conn, title="falta de MASCARAS pff2 e n95 em manaus"
    ) == target


def test_resolve_article_by_substring_title(conn, add_source, add_article):
    source = add_source("G1", rank=5)
    target = add_article(
        source,
        "Falta de máscaras PFF2 e N95 e alta de preços dificultam proteção "
        "contra fumaça em Manaus",
    )

    assert dm.resolve_article(
        conn, title="alta de preços dificultam proteção contra fumaça"
    ) == target


def test_resolve_article_by_translated_title(conn, add_source, add_article):
    source = add_source("G1", rank=5)
    target = add_article(
        source, "Original headline", title_pt="Manchete traduzida"
    )

    assert dm.resolve_article(conn, title="Manchete traduzida") == target
    assert dm.resolve_article(conn, title="manchete TRADUZIDA!") == target


def test_resolve_article_by_embedding_similarity(
    conn, add_source, add_article, monkeypatch,
):
    source = add_source("G1", rank=5)
    target = add_article(source, "Falta de máscaras PFF2 e N95 em Manaus")
    add_article(source, "Bolsa fecha em alta")
    store_embedding(conn, target, unit(1.0))
    other = add_article(source, "Dólar sobe frente ao real")
    store_embedding(conn, other, unit(0.0))

    monkeypatch.setattr(
        dm.embeddings, "embed", lambda texts: [unit(0.9)]
    )

    assert dm.resolve_article(
        conn, title="dificuldade de comprar respiradores na capital"
    ) == target


def test_ambiguous_embedding_match_returns_none(
    conn, add_source, add_article, monkeypatch,
):
    source = add_source("G1", rank=5)
    first = add_article(source, "Primeira notícia sobre fumaça em Manaus")
    second = add_article(source, "Segunda notícia sobre fumaça em Manaus")
    store_embedding(conn, first, unit(0.90))
    store_embedding(conn, second, unit(0.89))
    monkeypatch.setattr(
        dm.embeddings, "embed", lambda texts: [[1.0, 0.0]]
    )

    assert dm.resolve_article(
        conn, title="qualidade do ar na capital amazonense"
    ) is None


def test_embedding_failure_falls_back_to_title_similarity(
    conn, add_source, add_article, monkeypatch,
):
    source = add_source("G1", rank=5)
    target = add_article(
        source, "Desmatamento na Amazonia cai 30 por cento em outubro"
    )

    def boom(texts):
        raise dm.embeddings.EmbedError("ollama offline")

    monkeypatch.setattr(dm.embeddings, "embed", boom)

    assert dm.resolve_article(
        conn, title="Desmatamento na Amazonia caiu 30 por cento em outubro"
    ) == target


def test_title_flow_sends_the_resolved_article(
    conn, tmp_path, add_source, add_theme, add_article, add_article_theme,
    fake_telegram_client,
):
    article = _processed_article(
        conn, add_source, add_theme, add_article, add_article_theme, tmp_path
    )
    client = fake_telegram_client(
        [
            {"ok": True, "result": {"message_id": 81}},
            {"ok": True, "result": {"message_id": 82}},
        ]
    )

    _status, ids = dm.send_full_news(
        conn, None, "555", token="T", client=client, title="Titulo traduzido"
    )

    assert client.methods() == ["sendMessage", "sendVoice"]
    assert ids == ["81", "82"]
    assert "Titulo traduzido" in client.calls[0]["json"]["text"]


def test_unknown_title_sends_polite_not_found(
    conn, fake_telegram_client,
):
    client = fake_telegram_client([{"ok": True, "result": {"message_id": 92}}])

    _status, ids = dm.send_full_news(
        conn, None, "555", token="T", client=client,
        title="lorem ipsum dolor sit amet xyz",
    )

    assert client.methods() == ["sendMessage"]
    assert ids == ["92"]
    assert client.calls[0]["json"]["text"] == dm.NOT_FOUND


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _stub_delivery(monkeypatch):
    calls = {}
    fake_conn = _FakeConn()
    monkeypatch.setattr(send_full_news.db, "connect", lambda: fake_conn)

    def fake_send(conn, article_id, chat_id, **kwargs):
        calls.update(
            conn=conn, article_id=article_id, chat_id=chat_id, **kwargs
        )
        return "delivered", ["111", "222"]

    monkeypatch.setattr(send_full_news.dm, "send_full_news", fake_send)
    return calls, fake_conn


def test_cli_parses_article_and_explicit_chat(monkeypatch, capsys):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    calls, fake_conn = _stub_delivery(monkeypatch)

    assert send_full_news.main(["174", "--chat", "999999001"]) == 0

    assert calls["article_id"] == 174
    assert calls["chat_id"] == "999999001"
    assert calls["token"] == "T"
    assert calls["conn"] is fake_conn
    out = capsys.readouterr().out
    assert "111" in out and "222" in out
    assert fake_conn.closed


def test_cli_forward_flag_calls_delivery_with_forward_id(monkeypatch, capsys):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    calls, _fake_conn = _stub_delivery(monkeypatch)

    assert send_full_news.main(["--forward", "501", "--chat", "999999001"]) == 0

    assert calls["article_id"] is None
    assert calls["forward_msg_id"] == 501
    assert calls["chat_id"] == "999999001"
    out = capsys.readouterr().out
    assert "111" in out and "222" in out


def test_cli_title_flag_calls_delivery_with_title(monkeypatch, capsys):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    calls, _fake_conn = _stub_delivery(monkeypatch)

    assert send_full_news.main(
        ["--title", "Manchete traduzida", "--chat", "999999001"]
    ) == 0

    assert calls["article_id"] is None
    assert calls["forward_msg_id"] is None
    assert calls["title"] == "Manchete traduzida"
    out = capsys.readouterr().out
    assert "111" in out and "222" in out


def test_cli_forward_wins_over_title(monkeypatch):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    calls, _fake_conn = _stub_delivery(monkeypatch)

    assert send_full_news.main(
        ["--forward", "501", "--title", "Manchete", "--chat", "1"]
    ) == 0

    assert calls["forward_msg_id"] == 501
    assert calls["title"] is None


def test_cli_requires_exactly_one_target(monkeypatch):
    monkeypatch.setenv("CN_BOT_TOKEN", "T")
    monkeypatch.setenv("CN_CHANNEL_ID", "-1")

    with pytest.raises(SystemExit) as none_given:
        send_full_news.main([])
    assert none_given.value.code == 2

    with pytest.raises(SystemExit) as both_given:
        send_full_news.main(["174", "--forward", "501"])
    assert both_given.value.code == 2

    with pytest.raises(SystemExit) as title_and_id:
        send_full_news.main(["174", "--title", "Manchete"])
    assert title_and_id.value.code == 2


def test_cli_refuses_without_token(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CN_PROFILE_ENV", str(tmp_path / "missing.env"))
    monkeypatch.setenv("CN_CHANNEL_ID", "-100999777666")

    def boom():  # pragma: no cover - must not run
        raise AssertionError("database must not be opened without a token")

    monkeypatch.setattr(send_full_news.db, "connect", boom)

    assert send_full_news.main(["174", "--chat", "5"]) == 1
    assert "CN_BOT_TOKEN" in capsys.readouterr().err
