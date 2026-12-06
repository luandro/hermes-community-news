"""Small time/path helpers shared by the pipeline."""

from __future__ import annotations

import os
import pathlib
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]


def runtime_root() -> pathlib.Path:
    """Base for runtime data: ``$HERMES_HOME`` when set, else the repo."""
    home = os.environ.get("HERMES_HOME")
    return pathlib.Path(home) if home else ROOT

# A browser string: some real sources (Mod_Security/Cloudflare) block bot UAs.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Some publishers block browser strings from non-browsers; others block bots.
CN_BOT_UA = "community-news-bot/0.1 (+compatible)"
RETRY_STATUSES = {403, 406, 429}


def user_agent() -> str:
    """User-Agent for feed and article requests; ``CN_USER_AGENT`` overrides."""
    return os.environ.get("CN_USER_AGENT") or DEFAULT_USER_AGENT


def alternate_user_agent(agent: str) -> str:
    """The other User-Agent to try after ``agent`` was blocked."""
    return user_agent() if agent == CN_BOT_UA else CN_BOT_UA


def iso_utc(dt: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp with a stable, sortable shape."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO timestamp produced by :func:`iso_utc` (or feedparser)."""
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hours_since(value: str | None, now: datetime | None = None) -> float:
    """Age in hours for a stored timestamp; unknown timestamps count as 0h."""
    dt = parse_iso(value)
    if dt is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 3600.0)


def days_ago(days: int, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return iso_utc(now - timedelta(days=days))
