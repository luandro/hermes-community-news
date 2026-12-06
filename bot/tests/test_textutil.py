from lib.textutil import normalize_title, similarity, strip_html, theme_match


def test_normalize_title_strips_case_accents_and_punctuation():
    assert normalize_title("  Olá, MUNDO!! ") == "ola mundo"
    assert normalize_title("Desmatamento na Amazônia cai 30%") == (
        "desmatamento na amazonia cai 30"
    )
    assert normalize_title(None) == ""


def test_similarity_identical_and_near_duplicate():
    assert similarity("Hello World", "hello world!") == 1.0
    assert similarity(
        "Desmatamento na Amazonia cai 30% em novembro",
        "Desmatamento na Amazonia cai 30% em novembro, diz INPE",
    ) >= 0.9
    assert similarity("Eleicoes municipais", "Receita de bolo de acai") < 0.5


def test_similarity_empty_strings():
    assert similarity("", "anything") == 0.0
    assert similarity(None, None) == 0.0


def test_theme_match_counts_keywords():
    assert theme_match("Nada relevante aqui", ["desmatamento"]) == 0.0
    assert theme_match("Desmatamento avanca", ["desmatamento"]) == 0.5
    assert theme_match(
        "Desmatamento na Amazonia preocupa", ["desmatamento", "amazonia"]
    ) == 1.0


def test_theme_match_is_accent_insensitive():
    assert theme_match("Inflação desacelera", ["inflacao"]) == 0.5
    assert theme_match("Inflacao desacelera", ["inflação"]) == 0.5


def test_short_keywords_match_only_on_word_boundaries():
    # "sul" is a substring of "resultado" but not a word of its own.
    assert theme_match("O resultado saiu hoje", ["sul"]) == 0.0
    assert theme_match("Sul do país registra chuva", ["sul"]) == 0.5
    assert theme_match("O PIB cresceu no trimestre", ["PIB"]) == 0.5
    assert theme_match("PIBs regionais crescem", ["PIB"]) == 0.0


def test_long_keywords_still_match_inflections():
    assert theme_match("Desmatamentos aumentam no Pará", ["desmatamento"]) == 0.5


def test_strip_html():
    assert strip_html("<p>Hello&nbsp;<b>world</b></p>") == "Hello world"


def test_accent_pair_counts_once():
    assert theme_match("Debate sobre gênero", ["gênero", "genero"]) == 0.5


def test_nested_needle_counts_once():
    assert theme_match("Mulheres protestam", ["mulher", "mulheres"]) == 0.5
    # a distinct second hit still saturates
    assert theme_match("Mulheres em greve", ["mulher", "mulheres", "greve"]) == 1.0


def test_trans_does_not_match_transporte():
    import yaml
    from pathlib import Path

    themes = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "config" / "themes.yaml").read_text()
    )["themes"]
    kws = next(t for t in themes if t["name"] == "Gênero")["keywords"]
    assert theme_match("Transporte público e transição energética", kws) == 0.0
    assert theme_match("Direitos de pessoas trans", kws) == 0.5
