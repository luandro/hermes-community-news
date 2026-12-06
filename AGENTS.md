# AGENTS.md — community-news (Matinta)

pt-BR Telegram news bot. Fetch RSS + Google News, score by theme, post a daily top-5 to a channel (each with audio), weekly recap on Fridays, DM full news via one MCP tool, accessibility pipeline.

## Dual nature

This repo is both a Hermes profile distribution (manifest `distribution.yaml`) and the home of the bot code in `bot/`. Install:

    hermes profile install github.com/luandro/hermes-community-news --alias matinta

Update (recipients): `hermes profile update matinta`.

- Distribution-owned files (listed in `distribution_owned`: SOUL.md, config.yaml, skills, cron, scripts, bot, distribution.yaml, README.md) are replaced on update.
- User runtime lives at the profile root and survives updates: `.env`, `db/`, `data/`, `state/`, memories, sessions. `config.yaml` is kept unless `--force-config`.
- `bot/` is replaced whole. Never write runtime data (db, audio, logs, state) under `bot/`.
- Resolve runtime paths through `lib.util.runtime_root()` (`$HERMES_HOME`, else the repo). Never hardcode `~/.hermes/...` or `bot/db`.

## Repo map

- `bot/` — all Python code. `lib/` modules, `bin/` entrypoints, `config/` (`sources.yaml`, `themes.yaml`, `sources.demo.yaml`), `tests/`, `requirements*.txt`, `pytest.ini`.
- `scripts/` — `cn-*.sh` cron entrypoints. Each sets `HERMES_HOME`, sources `$HERMES_HOME/.env`, then execs `bot/.venv/bin/python bin/<x>.py`.
- `cron/jobs.json` — job definitions only. Runtime files in `cron/` are gitignored. Jobs install paused. `cn-dm` and `cn-reactions` stay disabled (the gateway handles DMs; enabling them double-polls Telegram).
- `skills/community-news/community-news-bot/` — `SKILL.md` + `references/`.
- `SOUL.md` — pt-BR persona and the DM tool contract.
- `config.yaml` — model/provider (z.ai), TTS (edge, pt-BR-FranciscaNeural), telegram toolset, MCP server `matinta`.
- `distribution.yaml` — manifest: version, `env_requires`, `distribution_owned`.
- `.gitignore` — blocks secrets, Hermes runtime, bot runtime. Check it before adding any new top-level file.

## Build and test

    cd bot && python3.11 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python -m pytest -q

- Python 3.11+. `requirements-dev.txt` pulls `requirements.txt` plus pytest.
- System dep: `ffmpeg` (MP3 to OGG/Opus; `lib/tts.py` keeps the MP3 if missing).
- Optional: Ollama with `nomic-embed-text` for local embeddings (`OLLAMA_URL`).
- `playwright install chromium` is needed only for `type: js` sources.
- Run the full suite before every commit. Tests must not hit the network.

## Conventions

- TDD is mandatory: write the failing test first, then the code.
- Style: stdlib first; `httpx` for HTTP; `from __future__ import annotations`; type hints; short docstrings.
- Subprocess: argv lists only. Never `shell=True`. Pass untrusted text via a temp file, not argv or a shell.
- Every network call (HTTP, LLM, vision, TTS, Telegram) has an explicit timeout. `tests/test_timeouts.py` guards stalls.
- Contain failures per article: one bad article or source must not abort the batch.
- `lib/` holds importable logic; `bin/` holds thin CLI entrypoints. Put new logic in `lib/`.
- Test files: `test_<area>.py` for new work. `test_rev3.py` and `test_rev5.py` are legacy; do not add `test_rev*.py`. Shared fixtures are in `tests/conftest.py` and `tests/fixtures/`.

## Hard rules

- Never commit or print secrets. `.env` and `auth.json` must not exist in this repo; each recipient fills their own from `env_requires`. Do not log tokens or API keys.
- `SOUL.md` is a protected file in the live profile. Do not change persona semantics (tone, language, the single-tool contract, refusal rules) casually. Make minimal, explicit edits and say so in the commit.
- `bot/config/sources.yaml` and `themes.yaml` are user-supplied. Never invent real feed URLs. Test with `sources.demo.yaml` or fixtures.
- `type: gnews` is a Google News site-search proxy (`gnews_domain`, no `url`) for outlets without a usable feed.
- Never show article IDs to users. Users identify news by title; the bot matches fuzzily (`TITLE_MIN_CHARS = 20` in `lib/dm.py`).
- Do not store runtime data under `bot/` or commit anything from `db/`, `data/`, `state/`, `logs/`.

## Release workflow

1. Change `bot/` (or other owned files) in this repo. If a separate dev repo exists, port the change here as well.
2. Run the test suite.
3. Bump `version` in `distribution.yaml` (semver).
4. Commit, then tag: `git tag vX.Y.Z`.
5. Push: `git push origin main && git push origin vX.Y.Z`.
6. Recipients run `hermes profile update matinta`.

Latest tag: v1.0.0.

## Security model

- Telegram toolset is locked to `safe` (`platform_toolsets.telegram` in `config.yaml`): no terminal, no file access.
- The only extra tool is the MCP tool `send_full_news(title, chat_id)` from `bot/bin/mcp_matinta.py`. It runs `bin/send_full_news.py` with an argv list; the title goes through a temp file. It refuses non-private chats.
- Quotas in `lib/state.py`: 20 sends per chat per day (`DM_DAILY_LIMIT`), 300 global per day (`DM_GLOBAL_DAILY_LIMIT`).
- Every call is appended to `state/dm_audit.log`.
- Access: `TELEGRAM_ALLOWED_USERS` restricts DMs; `TELEGRAM_ALLOW_ALL_USERS=true` opens DMs to anyone. Default is `false`.
- Never add a second MCP tool, widen the toolset, or let user text reach a shell without an explicit security review.
