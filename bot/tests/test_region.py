"""Tests for the Amazon-region classifier (keyword hints + LLM fallback)."""

from __future__ import annotations

import pytest

from lib import llm, region


class BoomLLM:
    def chat(self, *args, **kwargs):
        raise AssertionError("LLM must not be called on this path")


class FakeLLM:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def chat(self, messages, schema=None, *, client=None):
        self.calls.append({"messages": messages, "schema": schema, "client": client})
        return self.reply


LONG_TEXT = "Notícia local sobre cultura e eventos da cidade. " * 10


def test_city_hint_returns_amazon_without_llm():
    assert region.classify("Prefeitura de Manaus anuncia obras", "", llm=BoomLLM()) == (
        1,
        0.9,
    )


def test_accent_and_case_insensitive_hint():
    title = "FLORESTA AMAZÔNICA sofre com o calor"
    assert region.classify(title, "", llm=BoomLLM()) == (1, 0.9)


def test_state_abbreviation_hint_uses_word_boundary():
    assert region.classify("Governo do PA anuncia investimento", "", llm=BoomLLM()) == (
        1,
        0.9,
    )


def test_biome_hint_in_body():
    body = "O bioma amazônico está sob pressão."
    assert region.classify("Notícia", body, llm=BoomLLM()) == (1, 0.9)


def test_hint_miss_short_text_returns_default_without_llm(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    assert region.classify("Festival de jazz em São Paulo", "", llm=BoomLLM()) == (
        0,
        0.5,
    )


def test_no_key_skips_llm_and_logs_once(monkeypatch, caplog):
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    monkeypatch.setattr(region, "_no_key_logged", False)

    with caplog.at_level("INFO"):
        first = region.classify("Notícia sobre a cidade", LONG_TEXT, llm=BoomLLM())
        second = region.classify("Outra notícia da cidade", LONG_TEXT, llm=BoomLLM())

    assert first == (0, 0.5)
    assert second == (0, 0.5)
    messages = [record.message for record in caplog.records]
    assert sum("ZAI_API_KEY" in message for message in messages) == 1


def test_llm_path_returns_tag_and_confidence(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    fake = FakeLLM({"amazon_region": 1, "confidence": 0.77})

    result = region.classify("Notícia sobre a cidade", LONG_TEXT, llm=fake)

    assert result == (1, 0.77)
    assert len(fake.calls) == 1
    assert fake.calls[0]["schema"]["required"] == ["amazon_region", "confidence"]
    assert "amazon_region" in fake.calls[0]["messages"][-1]["content"]


def test_llm_path_clamps_confidence(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    fake = FakeLLM({"amazon_region": 1, "confidence": 2.5})

    assert region.classify("Notícia sobre a cidade", LONG_TEXT, llm=fake) == (1, 1.0)


def test_llm_error_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")

    class BrokenLLM:
        def chat(self, *args, **kwargs):
            raise llm.LLMError("boom")

    assert region.classify("Notícia sobre a cidade", LONG_TEXT, llm=BrokenLLM()) == (
        0,
        0.5,
    )


def test_hint_wins_even_when_llm_is_available(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    fake = FakeLLM({"amazon_region": 0, "confidence": 0.1})

    assert region.classify("Manaus recebe evento", LONG_TEXT, llm=fake) == (1, 0.9)
    assert fake.calls == []
