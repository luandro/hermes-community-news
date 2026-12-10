# Matinta — community-news Hermes profile

A complete [Hermes Agent](https://hermes-agent.nousresearch.com) profile: a pt-BR community news bot that fetches Brazilian (Amazon-focused) sources, scores and deduplicates articles, posts the daily top-5 to a Telegram channel — each post with its own simplified-language audio summary — sends a weekly recap on Fridays, and delivers full news + full audio to anyone who DMs it a title.

## Install

```bash
hermes profile install github.com/luandro/hermes-community-news --name matinta
```

The profile **must** be installed under the name `matinta` (the shipped
`config.yaml` MCP paths assume it; another name silently breaks the DM
full-audio tool). Requires [uv](https://docs.astral.sh/uv/) for the bot venv,
`ffmpeg` for audio, and a standard Hermes home at `~/.hermes` (a custom
`HERMES_HOME` location is not supported by the shipped MCP paths).

Cron jobs install **paused**. Fill in `.env`, set up the bot venv, then resume them. Selection is Amazon-regional by default (hard gate, `CN_REGION_GATE=1` shipped on).

## Setup

1. Copy `.env.EXAMPLE` to `.env` and fill in:
   - `TELEGRAM_BOT_TOKEN` — your bot (from @BotFather), gateway + posting
   - `CN_CHANNEL_ID` — your channel id (`-100…`), bot must be admin there
   - `ZAI_API_KEY` — model access for summaries/translations (glm-5.3-flash via z.ai by default; edit `config.yaml` to use any provider)
   - `TELEGRAM_ALLOW_ALL_USERS=true` to open DMs to everyone (persona is hardened: one MCP tool, no shell)
2. Build the bot venv (use `uv` — plain `python -m venv` can produce a broken env):
   ```bash
   cd ~/.hermes/profiles/matinta/bot
   uv venv --python 3.11 .venv
   uv pip install -r requirements.txt --python .venv/bin/python
   .venv/bin/python -m playwright install chromium   # only needed for type: js sources
   ```
   The profile name **must** be `matinta` (the shipped `config.yaml` MCP paths
   assume it; installing under another name silently breaks the DM full-audio
   tool — fix `mcp_servers.matinta` paths if you must rename).
3. System deps: `ffmpeg` (audio), and optionally [Ollama](https://ollama.com) with `nomic-embed-text` for local embeddings (`ollama pull nomic-embed-text`).
4. Edit `bot/config/sources.yaml` (RSS or `gnews` Google-News-search sources; there is a `type: gnews` fallback for outlets without their own feed) and `bot/config/themes.yaml` (themes + weights) for your community.
5. Resume the jobs you want (`hermes -p matinta cron list`, then `hermes -p matinta cron resume <id>`). `cn-dm` and `cn-reactions` are intentionally disabled: the gateway handles DMs; enabling them would double-poll Telegram.

## Dev mode

Users only ever see the final scripted reply — mid-turn narration is collapsed
(`display.interim_assistant_messages: false` in `config.yaml`). To watch the
agent narrate steps live, flip it to `true`:

```bash
hermes -p matinta config set display.interim_assistant_messages true
```

Every DM send is audit-logged either way; `scripts/cn-dm-audit.sh [N]` shows
the latest deliveries (title + status).

## Schedule (default, America/Sao_Paulo)

- fetch every 4h · download 07:10/17:10 · process 07:30/17:30 · accessibility 17:30 · daily post 18:00 · weekly recap Fri 18:05 · weights 03:00 · purge 03:30

## Security model

The Telegram agent gets the `safe` toolset (no terminal/file access) plus exactly one MCP tool, `send_full_news(title, chat_id)`, which runs the deterministic sender script — user text never touches a shell. Per-chat DM quota (20/day) and a global cap (300/day); every send is audit-logged to `state/dm_audit.log`.

## Upgrading from v1.1.0

v1.1.1 fixes the DM full-audio MCP server (`matinta`): its config paths used
`${HERMES_HOME}`, which resolves to the shared Hermes home — not the profile
root — so the server never started and DM requests for full news + audio
answered "tool unavailable". `hermes profile update` preserves your
`config.yaml`, so the fix does NOT apply itself. Either:

1. Hand-edit `mcp_servers.matinta` in `~/.hermes/profiles/matinta/config.yaml`
   to the `${userHome}/.hermes/profiles/matinta/...` paths (see the shipped
   `config.yaml`; keeps your model/provider edits), or
2. Re-run `hermes profile update matinta --force-config` to take the shipped
   defaults (overwrites your `config.yaml` edits).

### Upgrading from v1.1.0/v1.1.1 to v1.1.2 (message noise)

v1.1.2 stops the agent's mid-turn narration ("O caminho normal voltou.
Enviando:") from reaching users. Updates preserve your `config.yaml`, so apply
it manually:

```bash
hermes -p matinta config set display.interim_assistant_messages false
```

## Updating

```bash
hermes profile update matinta
```

SOUL, config defaults, skills, scripts and `bot/` code refresh; your `.env`, memories, sessions and `bot/` runtime data (db, audio, audit log) stay. Your `config.yaml` is preserved — pass `--force-config` to take the shipped defaults.

## Tests

```bash
cd ~/.hermes/profiles/matinta/bot
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

MIT — see LICENSE.
