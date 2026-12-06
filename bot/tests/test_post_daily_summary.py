"""Daily channel message uses the simplified summary when available."""

from __future__ import annotations

from bin import post_daily


def test_format_item_uses_title_pt_and_first_two_summary_sentences():
    item = {
        "id": 41,
        "title": "Original headline",
        "title_pt": "Manchete traduzida",
        "summary_pt": "Primeira frase. Segunda frase. Terceira frase ignorada.",
        "source_name": "Fonte",
        "theme_name": "Tema",
        "score": 0.5,
        "url": "https://example.test/a",
    }

    text = post_daily.format_item(item)

    assert "Manchete traduzida" in text
    assert "Primeira frase. Segunda frase." in text
    assert "Terceira frase ignorada." not in text
    assert "Fonte · Tema · score 0.500" in text
    assert "art_" not in text
    assert "Versão completa" not in text


def test_format_item_never_shows_article_id_without_summary():
    item = {
        "id": 7,
        "title": "Manchete original",
        "source_name": "Fonte",
        "theme_name": "Tema",
        "score": 0.25,
        "url": "https://example.test/a",
    }

    text = post_daily.format_item(item)

    assert "art_" not in text
    assert "Versão completa" not in text


def test_format_item_without_summary_pt_keeps_original_layout():
    item = {
        "id": 12,
        "title": "Manchete original",
        "source_name": "Fonte",
        "theme_name": "Tema",
        "score": 0.25,
        "url": "https://example.test/a",
    }

    text = post_daily.format_item(item)

    assert text.splitlines()[0] == "Manchete original"
    assert "Fonte · Tema · score 0.250" in text
    assert text.splitlines()[-1] == "Fonte · Tema · score 0.250"
