import json
import os
import pathlib
import subprocess
import sys

import pytest

from lib import config


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_seed_upserts_and_preserves_runtime_state(conn, tmp_path):
    sources_file = _write(
        tmp_path / "sources.yaml",
        """
sources:
  - name: Old Name
    url: https://example.test/feed.xml
    rank: 2
""",
    )
    themes_file = _write(
        tmp_path / "themes.yaml",
        """
themes:
  - name: Amazonia
    weight: 1.0
    keywords: ["amazonia"]
""",
    )

    assert config.seed_from_yaml(conn, sources_file, themes_file) == (1, 1)
    conn.execute(
        "UPDATE sources SET etag = 'v1', fail_streak = 3, feedback_mult = 1.4"
    )
    conn.execute("UPDATE themes SET feedback_mult = 1.3")
    conn.commit()

    _write(
        sources_file,
        """
sources:
  - name: New Name
    url: https://example.test/feed.xml
    rank: 5
""",
    )
    _write(
        themes_file,
        """
themes:
  - name: Amazonia
    weight: 2.0
    keywords: ["amazonia", "desmatamento"]
""",
    )
    config.seed_from_yaml(conn, sources_file, themes_file)

    source = conn.execute("SELECT * FROM sources").fetchone()
    assert source["name"] == "New Name"
    assert source["rank"] == 5
    assert source["etag"] == "v1"
    assert source["fail_streak"] == 3
    assert source["feedback_mult"] == 1.4

    theme = conn.execute("SELECT * FROM themes").fetchone()
    assert theme["weight"] == 2.0
    assert json.loads(theme["keywords"]) == ["amazonia", "desmatamento"]
    assert theme["feedback_mult"] == 1.3
    assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM themes").fetchone()[0] == 1


def test_load_sources_rejects_bad_rank(tmp_path):
    path = _write(
        tmp_path / "sources.yaml",
        """
sources:
  - name: Bad
    url: https://example.test/feed.xml
    rank: 9
""",
    )
    with pytest.raises(ValueError):
        config.load_sources(path)


def test_load_sources_requires_name_and_url(tmp_path):
    path = _write(
        tmp_path / "sources.yaml",
        """
sources:
  - name: No URL
""",
    )
    with pytest.raises(ValueError):
        config.load_sources(path)


def test_repo_templates_are_valid():
    # The repo configs are live data the user edits over time, so this test
    # validates the SCHEMA only: never counts, never specific names.
    raw_sources = config.load_yaml(config.DEFAULT_SOURCES)["sources"]
    raw_themes = config.load_yaml(config.DEFAULT_THEMES)["themes"]

    # The app loaders must accept the same files (parse + normalise).
    config.load_sources(config.DEFAULT_SOURCES)
    config.load_themes(config.DEFAULT_THEMES)

    assert isinstance(raw_sources, list) and raw_sources
    for source in raw_sources:
        assert isinstance(source, dict)
        assert isinstance(source["name"], str) and source["name"].strip()
        key = "gnews_domain" if source.get("type") == "gnews" else "url"
        assert isinstance(source[key], str) and source[key].strip()
        assert isinstance(source["rank"], int) and not isinstance(source["rank"], bool)
        assert 1 <= source["rank"] <= 5

    assert isinstance(raw_themes, list) and raw_themes
    for theme in raw_themes:
        assert isinstance(theme, dict)
        assert isinstance(theme["name"], str) and theme["name"].strip()
        weight = theme["weight"]
        assert isinstance(weight, (int, float)) and not isinstance(weight, bool)
        assert weight > 0
        assert isinstance(theme["keywords"], list) and theme["keywords"]
        assert all(isinstance(keyword, str) and keyword.strip() for keyword in theme["keywords"])


def test_demo_sources_are_valid():
    sources = config.load_sources(config.ROOT / "config" / "sources.demo.yaml")
    assert len(sources) == 3
    assert all(source["url"].startswith("file://") for source in sources)


# --- bot_token(): pinned to the community-news profile ---------------------

_PROFILE_ENV = 'TELEGRAM_BOT_TOKEN=123:profile-token\nCN_CHANNEL_ID=-100\n'


def test_bot_token_env_wins_over_profile_file(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(_PROFILE_ENV, encoding="utf-8")
    monkeypatch.setenv("CN_BOT_TOKEN", "999:env-token")
    monkeypatch.setenv("CN_PROFILE_ENV", str(env))

    assert config.bot_token() == "999:env-token"


def test_bot_token_parses_profile_env_file(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(_PROFILE_ENV, encoding="utf-8")
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CN_PROFILE_ENV", str(env))

    assert config.bot_token() == "123:profile-token"


def test_bot_token_strips_quotes(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        'TELEGRAM_BOT_TOKEN="123:double"\n', encoding="utf-8"
    )
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CN_PROFILE_ENV", str(env))
    assert config.bot_token() == "123:double"

    env.write_text(
        "TELEGRAM_BOT_TOKEN='456:single'\n", encoding="utf-8"
    )
    assert config.bot_token() == "456:single"


def test_bot_token_uses_first_match_in_file(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "TELEGRAM_BOT_TOKEN=first\nTELEGRAM_BOT_TOKEN=second\n", encoding="utf-8"
    )
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CN_PROFILE_ENV", str(env))
    assert config.bot_token() == "first"


def test_bot_token_missing_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("CN_PROFILE_ENV", str(tmp_path / "missing.env"))

    with pytest.raises(RuntimeError, match="CN_BOT_TOKEN"):
        config.bot_token()


def test_bot_token_ignores_bare_telegram_bot_token(monkeypatch, tmp_path):
    monkeypatch.delenv("CN_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "wrong-bot")
    monkeypatch.setenv("CN_PROFILE_ENV", str(tmp_path / "missing.env"))

    with pytest.raises(RuntimeError, match="CN_BOT_TOKEN"):
        config.bot_token()


def _token_env(directory, token):
    directory.mkdir(parents=True, exist_ok=True)
    return _write(directory / ".env", f"TELEGRAM_BOT_TOKEN={token}\n")


@pytest.fixture
def env_lookup(monkeypatch, tmp_path):
    """All three ``.env`` candidates exist; no variable selects one yet."""
    for name in ("CN_BOT_TOKEN", "CN_PROFILE_ENV", "HERMES_HOME"):
        monkeypatch.delenv(name, raising=False)
    fallback = _token_env(tmp_path / "fallback", "fallback-token")
    monkeypatch.setattr(config, "DEFAULT_PROFILE_ENV", fallback)
    explicit = _token_env(tmp_path / "explicit", "explicit-token")
    home = _token_env(tmp_path / "home", "home-token").parent
    return explicit, home


def test_default_profile_env_follows_the_users_home(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c",
         "from lib import config; print(config.DEFAULT_PROFILE_ENV)"],
        cwd=pathlib.Path(__file__).resolve().parents[1],
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True, text=True, check=True,
    )

    expected = tmp_path / ".hermes/profiles/community-news/.env"
    assert proc.stdout.strip() == str(expected)


def test_profile_env_cn_profile_env_wins_over_hermes_home(monkeypatch, env_lookup):
    explicit, home = env_lookup
    monkeypatch.setenv("CN_PROFILE_ENV", str(explicit))
    monkeypatch.setenv("HERMES_HOME", str(home))

    assert config.bot_token() == "explicit-token"


def test_profile_env_uses_hermes_home(monkeypatch, env_lookup):
    _explicit, home = env_lookup
    monkeypatch.setenv("HERMES_HOME", str(home))

    assert config.bot_token() == "home-token"


def test_profile_env_falls_back_to_default(env_lookup):
    assert config.bot_token() == "fallback-token"


def test_profile_env_ignores_empty_variables(monkeypatch, env_lookup):
    monkeypatch.setenv("CN_PROFILE_ENV", "")
    monkeypatch.setenv("HERMES_HOME", "")

    assert config.bot_token() == "fallback-token"


def test_profile_env_hermes_home_without_env_does_not_fall_back(
    monkeypatch, env_lookup, tmp_path
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty-home"))

    with pytest.raises(RuntimeError, match="CN_BOT_TOKEN"):
        config.bot_token()
