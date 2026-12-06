import json
from datetime import datetime, timezone

import pytest

from lib import config
from lib.select import select_daily


@pytest.fixture(autouse=True)
def _review_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))


def _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           *, region, conf, source_name="National"):
    source = add_source(name=source_name, rank=3)
    theme = add_theme("T")
    art = add_article(
        source, "titulo", stage="shortlisted", score=0.9,
        first_seen_at=window_point, region_amazon=region, region_conf=conf,
    )
    add_article_theme(art, theme, 1.0)
    return art


def _ids(conn, **kw):
    return [i["id"] for i in select_daily(conn, **kw)]


def test_regional_source_null_passes(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    a = _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
               region=None, conf=None, source_name="Reg")
    assert _ids(conn, region_gate=True, regional_sources={"Reg"}) == [a]


def test_regional_source_clearly_national_excluded(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           region=0, conf=0.9, source_name="Reg")
    assert _ids(conn, region_gate=True, regional_sources={"Reg"}) == []


def test_regional_source_unsure_national_passes(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    a = _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
               region=0, conf=0.5, source_name="Reg")
    assert _ids(conn, region_gate=True, regional_sources={"Reg"}) == [a]


def test_national_source_default_unknown_excluded(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           region=0, conf=0.5)
    assert _ids(conn, region_gate=True, regional_sources=set()) == []


def test_national_source_null_excluded(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           region=None, conf=None)
    assert _ids(conn, region_gate=True, regional_sources=set()) == []


def test_national_source_amazon_confident_passes(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    a = _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
               region=1, conf=0.9)
    assert _ids(conn, region_gate=True, regional_sources=set()) == [a]


def test_national_source_amazon_low_conf_excluded(conn, add_source, add_theme, add_article, add_article_theme, window_point):
    _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           region=1, conf=0.6)
    assert _ids(conn, region_gate=True, regional_sources=set()) == []


def test_flag_off_keeps_old_behaviour(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme, window_point):
    monkeypatch.delenv("CN_REGION_GATE", raising=False)
    a = _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
               region=0, conf=0.5)
    assert _ids(conn) == [a]


def test_env_flag_turns_gate_on(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme, window_point):
    monkeypatch.setenv("CN_REGION_GATE", "1")
    _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
           region=0, conf=0.5)
    assert _ids(conn) == []


def test_excluded_items_logged_when_score_high_enough(
    conn, monkeypatch, tmp_path, add_source, add_theme, add_article, add_article_theme, window_point
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    a = _setup(conn, add_source, add_theme, add_article, add_article_theme, window_point,
               region=0, conf=0.5, source_name="Nat")
    low = add_article(
        conn.execute("SELECT id FROM sources").fetchone()[0], "baixo", stage="shortlisted",
        score=0.3, first_seen_at=window_point, region_amazon=0, region_conf=0.5,
    )
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    assert select_daily(conn, region_gate=True, regional_sources=set(), now=now) == []
    path = tmp_path / "home" / "review" / "region-excluded-2026-12-05.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [r["id"] for r in rows] == [a]
    assert rows[0]["source"] == "Nat" and rows[0]["score"] == 0.9
    assert rows[0]["region_amazon"] == 0 and rows[0]["region_conf"] == 0.5
    assert rows[0]["title"] == "titulo"
    # re-running does not duplicate rows
    select_daily(conn, region_gate=True, regional_sources=set(), now=now)
    assert len(path.read_text().splitlines()) == 1


def test_sources_yaml_regional_flag(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text(
        "sources:\n"
        "  - {name: A, url: 'https://a.test/f', rank: 3, regional: true}\n"
        "  - {name: B, url: 'https://b.test/f', rank: 3}\n"
    )
    loaded = config.load_sources(p)
    assert [s["regional"] for s in loaded] == [True, False]
    assert config.regional_source_names(p) == {"A"}


def test_repo_sources_yaml_marks_regional_allowlist():
    names = config.regional_source_names()
    assert names == {
        "Sumauma", "Amazônia Vox", "Tapajós de Fato", "InfoAmazonia", "Jornal Varadouro",
    }


def test_post_daily_passes_allowlist(conn, monkeypatch, capsys):
    from bin import post_daily

    seen = {}

    def fake_select(conn_, *a, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(post_daily, "select_daily", fake_select)
    monkeypatch.setattr(post_daily.db, "connect", lambda *a, **k: conn)
    post_daily.main(["--dry-run"])
    assert "Sumauma" in seen["regional_sources"]
