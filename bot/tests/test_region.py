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


def test_rio_branco_uruguai_is_not_a_hint():
    assert region.classify("Lula e Orsi se reúnem em Rio Branco, Uruguai", "", llm=BoomLLM()) == (
        0,
        0.5,
    )


def test_manaus_is_still_a_hint():
    assert region.classify("Manaus registra calor recorde", "", llm=BoomLLM()) == (1, 0.9)


def test_ambiguous_term_needs_a_second_hint():
    for title in ("Palmas vence o campeonato", "Belém recebe festival", "Boa Vista de Fora"):
        assert region.classify(title, "", llm=BoomLLM()) == (0, 0.5), title


def test_two_ambiguous_terms_confirm_each_other():
    assert region.classify("Rio Branco, no Acre, tem cheia", "", llm=BoomLLM()) == (1, 0.9)
    assert region.classify("Rio Branco (AC) tem cheia", "", llm=BoomLLM()) == (1, 0.9)


def test_lowercase_state_words_are_not_codes():
    assert region.classify("o que eu to fazendo am ma pa", "", llm=BoomLLM()) == (0, 0.5)


def test_reset_region_cache_clears_only_recent_rows(conn, add_source, add_article, window_point):
    from bin import reset_region_cache

    source = add_source()
    recent = add_article(
        source, "recente", region_amazon=1, region_conf=0.9,
        first_seen_at=window_point,
    )
    old = add_article(
        source, "antigo", region_amazon=1, region_conf=0.9,
        first_seen_at="2020-01-01T00:00:00+00:00",
    )

    assert reset_region_cache.run(conn) == 1
    rows = {
        row["id"]: row["region_amazon"]
        for row in conn.execute("SELECT id, region_amazon FROM articles")
    }
    assert rows[recent] is None
    assert rows[old] == 1


def test_lone_ambiguous_hint_falls_through_to_llm(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key")
    fake = FakeLLM({"amazon_region": 0, "confidence": 0.9})
    assert region.classify("Rio Branco, Uruguai", LONG_TEXT, llm=fake) == (0, 0.9)
    assert len(fake.calls) == 1
