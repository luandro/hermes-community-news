"""Translate/simplify helpers: JSON contract, prompts and chunking."""

from __future__ import annotations

import json

from lib import llm


def _capture(monkeypatch, reply="resultado"):
    calls = []

    def fake_chat(messages, schema=None, **kwargs):
        calls.append({"messages": messages, "schema": schema, "kwargs": kwargs})
        return {"result": reply}

    monkeypatch.setattr(llm, "chat", fake_chat)
    return calls


def _long_text(paragraphs=3, words=420):
    return "\n\n".join([("floresta amazonica " * words).strip() + "."] * paragraphs)


def test_translate_short_text_returns_stripped_result(monkeypatch):
    calls = _capture(monkeypatch, "  Olá mundo  ")

    result = llm.translate("Hello world")

    assert result == "Olá mundo"
    assert len(calls) == 1
    assert calls[0]["schema"]["required"] == ["result"]
    assert "Brazilian Portuguese" in json.dumps(calls[0]["messages"], ensure_ascii=False)
    assert calls[0]["messages"][-1]["content"] == "Hello world"


def test_translate_chunks_long_bodies_and_joins_with_blank_lines(monkeypatch):
    calls = []

    def fake_chat(messages, schema=None, **kwargs):
        calls.append(messages)
        return {"result": f"bloco {len(calls)}"}

    monkeypatch.setattr(llm, "chat", fake_chat)

    result = llm.translate(_long_text())

    assert len(calls) > 1
    assert result == "\n\n".join(f"bloco {index + 1}" for index in range(len(calls)))
    assert all(len(call[-1]["content"]) <= llm.CHUNK_CHARS + 50 for call in calls)


def test_simplify_prompt_contract(monkeypatch):
    calls = _capture(monkeypatch, "Resumo simples. Outra frase.")

    result = llm.simplify("Texto técnico com muitos detalhes.")

    assert result == "Resumo simples. Outra frase."
    prompt = json.dumps(calls[0]["messages"], ensure_ascii=False).lower()
    for token in (
        "português",
        "simples",
        "frases curtas",
        "jargão",
        "fatos",
        "números",
        "nomes",
        "3",
        "6",
    ):
        assert token in prompt
    assert calls[0]["schema"]["required"] == ["result"]


def test_simplify_chunks_long_text(monkeypatch):
    calls = _capture(monkeypatch, "resumo")

    result = llm.simplify(_long_text())

    assert len(calls) > 1
    assert result
    assert all(len(call["messages"][-1]["content"]) <= llm.CHUNK_CHARS + 50 for call in calls)


def test_chat_json_is_a_thin_wrapper(monkeypatch):
    calls = _capture(monkeypatch, "ok")

    reply = llm.chat_json([{"role": "user", "content": "hi"}])

    assert reply == {"result": "ok"}
    assert calls[0]["schema"] == llm.RESULT_SCHEMA


def test_simplify_runs_a_final_pass_on_joined_chunk_summaries(monkeypatch):
    calls = []

    def fake_chat(messages, schema=None, **kwargs):
        calls.append(messages[-1]["content"])
        return {"result": f"resumo {len(calls)}"}

    monkeypatch.setattr(llm, "chat", fake_chat)

    result = llm.simplify(_long_text())

    chunk_count = len(calls) - 1
    assert chunk_count > 1
    assert calls[-1] == " ".join(
        f"resumo {index + 1}" for index in range(chunk_count)
    )
    assert result == f"resumo {len(calls)}"
