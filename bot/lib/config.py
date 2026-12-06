"""Seed the database from ``config/*.yaml``.

YAML schema
-----------
sources.yaml::

    sources:
      - name: "Example News"      # unique display label
        url: "https://.../rss"    # unique feed URL
        type: rss                 # optional, default "rss"
        gnews_domain: x.org       # type: gnews only; replaces "url"
        rank: 5                   # 1-5, 5 = most trusted
        regional: true            # optional; passes the CN_REGION_GATE allowlist

themes.yaml::

    themes:
      - name: "Amazonia"          # unique
        weight: 1.5               # multiplier in the score
        keywords: ["amazonia", "desmatamento"]

Seeding is an upsert on ``sources.url`` / ``themes.name``.  Existing runtime
state (etag, fail_streak, feedback_mult) is preserved.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys

import yaml

from . import db, gnews
from .util import ROOT

DEFAULT_SOURCES = ROOT / "config" / "sources.yaml"
DEFAULT_THEMES = ROOT / "config" / "themes.yaml"
DEFAULT_PROFILE_ENV = pathlib.Path(
    "~/.hermes/profiles/community-news/.env"
).expanduser()


def profile_env_path() -> pathlib.Path:
    """Path to the community-news profile ``.env``.

    ``CN_PROFILE_ENV``, else ``$HERMES_HOME/.env``, else
    :data:`DEFAULT_PROFILE_ENV`.  Empty variables count as unset.
    """
    explicit = os.environ.get("CN_PROFILE_ENV")
    if explicit:
        return pathlib.Path(explicit)
    hermes_home = os.environ.get("HERMES_HOME")
    if hermes_home:
        return pathlib.Path(hermes_home) / ".env"
    return DEFAULT_PROFILE_ENV


def _read_profile_bot_token(path: pathlib.Path) -> str | None:
    """Return the first ``TELEGRAM_BOT_TOKEN`` value from ``path``, if any."""
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                key, sep, value = stripped.partition("=")
                if not sep or key.strip() != "TELEGRAM_BOT_TOKEN":
                    continue
                value = value.strip()
                if (
                    len(value) >= 2
                    and value[0] == value[-1]
                    and value[0] in "\"'"
                ):
                    value = value[1:-1]
                return value or None
    except OSError:
        return None
    return None


def bot_token() -> str:
    """Return the community-news bot token, never a shared ambient variable.

    Resolution order:

    1. ``CN_BOT_TOKEN`` from the environment,
    2. ``TELEGRAM_BOT_TOKEN`` parsed from the community-news profile ``.env``
       (path chosen by :func:`profile_env_path`),
    3. :class:`RuntimeError`.

    A bare ambient ``TELEGRAM_BOT_TOKEN`` is deliberately ignored: other
    Hermes profiles export that same name, which once sent DMs under the wrong
    bot.
    """
    env_token = os.environ.get("CN_BOT_TOKEN")
    if env_token:
        return env_token

    token = _read_profile_bot_token(profile_env_path())
    if token:
        return token

    raise RuntimeError("CN_BOT_TOKEN not set and profile .env missing")


def sources_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CN_SOURCES_YAML", DEFAULT_SOURCES))


def themes_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CN_THEMES_YAML", DEFAULT_THEMES))


def load_yaml(path: str | os.PathLike[str]) -> dict:
    path = pathlib.Path(path)
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    return data


def load_sources(path: str | os.PathLike[str] | None = None) -> list[dict]:
    data = load_yaml(path or sources_path())
    sources = data.get("sources") or []
    if not isinstance(sources, list):
        raise ValueError("sources.yaml: 'sources' must be a list")
    cleaned: list[dict] = []
    for index, item in enumerate(sources):
        if not isinstance(item, dict):
            raise ValueError(f"sources.yaml: entry {index} must be a mapping")
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if item.get("type") == "gnews":
            domain = str(item.get("gnews_domain") or "").strip().lower()
            if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", domain):
                raise ValueError(
                    f"sources.yaml: entry {index} needs a bare 'gnews_domain'"
                )
            url = gnews.feed_url(domain)
        if not name or not url:
            raise ValueError(f"sources.yaml: entry {index} needs 'name' and 'url'")
        try:
            rank = int(item.get("rank", 3))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"sources.yaml: entry {index} rank must be 1-5") from exc
        if not 1 <= rank <= 5:
            raise ValueError(f"sources.yaml: entry {index} rank must be 1-5")
        cleaned.append(
            {
                "name": name,
                "url": url,
                "type": str(item.get("type") or "rss"),
                "rank": rank,
                "regional": item.get("regional") is True,
            }
        )
    return cleaned


def regional_source_names(path: str | os.PathLike[str] | None = None) -> set[str]:
    """Names of sources flagged ``regional: true`` (the region-gate allowlist)."""
    return {s["name"] for s in load_sources(path) if s["regional"]}


def load_themes(path: str | os.PathLike[str] | None = None) -> list[dict]:
    data = load_yaml(path or themes_path())
    themes = data.get("themes") or []
    if not isinstance(themes, list):
        raise ValueError("themes.yaml: 'themes' must be a list")
    cleaned: list[dict] = []
    for index, item in enumerate(themes):
        if not isinstance(item, dict):
            raise ValueError(f"themes.yaml: entry {index} must be a mapping")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"themes.yaml: entry {index} needs 'name'")
        keywords = item.get("keywords") or []
        if not isinstance(keywords, list):
            raise ValueError(f"themes.yaml: entry {index} keywords must be a list")
        try:
            weight = float(item.get("weight", 1.0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"themes.yaml: entry {index} weight must be numeric") from exc
        cleaned.append(
            {
                "name": name,
                "weight": weight,
                "keywords": [str(keyword) for keyword in keywords],
            }
        )
    return cleaned


def seed_sources(conn, sources: list[dict]) -> int:
    for source in sources:
        conn.execute(
            """
            INSERT INTO sources (name, url, type, rank)
            VALUES (:name, :url, :type, :rank)
            ON CONFLICT(url) DO UPDATE SET
                name = excluded.name,
                type = excluded.type,
                rank = excluded.rank,
                active = 1
            """,
            source,
        )
    conn.commit()
    return len(sources)


def seed_themes(conn, themes: list[dict]) -> int:
    for theme in themes:
        conn.execute(
            """
            INSERT INTO themes (name, weight, keywords)
            VALUES (:name, :weight, :keywords)
            ON CONFLICT(name) DO UPDATE SET
                weight = excluded.weight,
                keywords = excluded.keywords
            """,
            {
                "name": theme["name"],
                "weight": theme["weight"],
                "keywords": json.dumps(theme["keywords"], ensure_ascii=False),
            },
        )
    conn.commit()
    return len(themes)


def prune_stale(conn, sources: list[dict], themes: list[dict]) -> tuple[int, int]:
    """Make the DB match the YAML: delete absent themes, deactivate absent sources.

    Themes not in ``themes`` are deleted together with their ``article_themes``
    rows (``feedback_mult`` of kept themes is untouched).  Sources not in
    ``sources`` get ``active = 0``; they are kept so articles stay joinable.
    Returns ``(themes_deleted, sources_deactivated)``.
    """
    theme_names = [t["name"] for t in themes]
    marks = ",".join("?" for _ in theme_names)
    where = f"WHERE name NOT IN ({marks})" if theme_names else ""
    stale = [
        row[0]
        for row in conn.execute(f"SELECT id FROM themes {where}", theme_names)
    ]
    for theme_id in stale:
        conn.execute("DELETE FROM article_themes WHERE theme_id = ?", (theme_id,))
        conn.execute("DELETE FROM themes WHERE id = ?", (theme_id,))
    urls = [s["url"] for s in sources]
    marks = ",".join("?" for _ in urls)
    where = f"WHERE active != 0 AND url NOT IN ({marks})" if urls else "WHERE active != 0"
    cursor = conn.execute(f"UPDATE sources SET active = 0 {where}", urls)
    deactivated = cursor.rowcount
    conn.commit()
    return len(stale), deactivated


def seed_from_yaml(
    conn,
    sources_file: str | os.PathLike[str] | None = None,
    themes_file: str | os.PathLike[str] | None = None,
    *,
    prune: bool = False,
) -> tuple[int, int]:
    """Upsert sources and themes from YAML into ``conn`` (``prune``: also drop stale)."""
    sources = load_sources(sources_file)
    themes = load_themes(themes_file)
    counts = seed_sources(conn, sources), seed_themes(conn, themes)
    if prune:
        n_themes, n_sources = prune_stale(conn, sources, themes)
        print(f"pruned {n_themes} themes, deactivated {n_sources} sources")
    return counts


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    conn = db.connect()
    try:
        n_sources, n_themes = seed_from_yaml(conn, prune="--prune" in argv)
    finally:
        conn.close()
    print(f"seeded {n_sources} sources, {n_themes} themes from config/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
