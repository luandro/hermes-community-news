---
name: community-news-bot
description: Use when continuing the community news bot build or ops.
license: MIT
version: 1.0.1
metadata:
  hermes:
    author: Hermes Agent
    tags: [community-news, telegram, pipeline, cron, accessibility]
---

# Community News Bot (profile `community-news`)

## When to Use
- Any work on the `community-news` Hermes profile, the `~/community-news` repo, or the Notícias da Comunidade Telegram channel/bot (sources/themes config, pipeline changes, cron changes, phases M1.5-M4).
- Do NOT use for unrelated Telegram bots or other profiles' pipelines (generic cron rules live in cron-job-management).

Telegram bot delivering ranked, simplified, pt-BR community news. Profile
`~/.hermes/profiles/community-news/`, served by the default-profile multiplexed
gateway. Code + config in git repo `~/community-news` (Python 3.14, stdlib-first;
feedparser, httpx, pyyaml, pytest in the repo venv). Target channel:
the recipient's configured news channel (CN_CHANNEL_ID). Sources/themes are USER-SUPPLIED
in `config/sources.yaml` (rank 1-5, 5 = most trusted) and `config/themes.yaml`
(weight + keyword list) — never invent source URLs as real config; fixture
templates live in git history.

## Architecture decisions (verified, do not relitigate)
- Score = `(rank/5) × theme_weight × theme_match × (1 + 0.5×region) × src_mult × theme_mult × recency`; recency `exp(-age_h/36)` with age from **published_at** (fall back to first_seen only when published is null/blank). Diversity caps: ≤2 per source, ≤3 per theme in the daily top-5.
- All time-windowing (daily selection, recency) keys off `published_at`, never fetch time — archive-heavy feeds make fetch-time logic rank 2023 items over today's news.
- Dedup: embedding cosine (local Ollama `nomic-embed-text`, 768d) — dup ≥0.88, 0.75–0.88 flash-model judge, then title-similarity fallback. Provider chain `ollama→zai→title`; Z.AI and Nvidia NIM expose NO usable embedding endpoints (1211 Unknown Model / 410 Gone, verified live). Ollama CPU backfill of ~178 articles took 15 min; incremental cost is small. Committed `7f692d7` (M1.5a download+region: `a62106d`).
- Expensive steps (translate/simplify/image-caption/TTS) run ONLY on the top-15 shortlist, never the full feed.
- Daily post: claim-before-send — `posts` row `status='sending'` with UNIQUE(kind, period) inserted BEFORE any Telegram call; on conflict exit 0 silently. A failed send leaves status='failed' and BLOCKS retry: delete the failed row to re-run the same period.
- Amazon-region tag = LLM classify with a keyword hint list (states/cities/biome terms); region boost 0.5.
- Channel gets summary + summary audio only; full text + full audio delivered in bot DM. TWO paths: (a) gateway agent — SOUL.md (Matinta persona, pt-BR) calls the MCP tool `mcp_matinta.send_full_news(title, chat_id)` (bin/mcp_matinta.py; never terminal, never --forward — it is refused without CN_TRUSTED_FORWARD=1 because the gateway does not expose forward ids and invented ids can match articles.message_id); (b) gated `bin/serve_dm.py` (CN_DM_POLL=1) for cron mode. Shared resolution in lib/dm.py `resolve_article(article_id | forward_msg_id | title)`: message-id → exact/substring normalized title → embedding cosine ≥0.82 (title-sim ≥0.85 fallback) → ambiguous within 0.02 = None. UX rule: channel posts NEVER show internal article ids and the bot NEVER asks users for them — matching is by forward or title only. Profile `.env` needs its OWN provider credential var (profiles read provider keys only from own .env). TRAP hit live 2026-12-05: scripts reading bare env TELEGRAM_BOT_TOKEN sent DMs under the wrong bot (@luclaudebot) when a shell sourced another profile's .env — fixed in `590be72` (250 tests): lib/config.bot_token() reads CN_BOT_TOKEN env, else parses the community-news .env file directly, NEVER bare TELEGRAM_BOT_TOKEN; all bin scripts + lib/telegram use it. Channel posts now include a per-item summary voice note (sendVoice, caption 🎙️). The bot is OPEN to everyone (TELEGRAM_ALLOW_ALL_USERS=true in profile .env; the agent is locked to the `safe` toolset plus one MCP tool — see Remaining work). Commits `00b5427`, `37d6eb2`, `22134b2`, `590be72`. post_daily processes its 5 picks inline (lib/accessibility.process_article) right before sending, so full text+audio always exist at post time. SOUL rule: Matinta only says "Pronto!" when the script output shows sent message ids; otherwise it repasses the exact not-ready/not-found text. Reactions: `bin/poll_reactions.py` (CN_REACTIONS_POLL=1) → reactions table; `bin/recompute_weights.py` nightly → feedback_weights (clamp 0.7–1.3, 1+0.1·ln(1+n), 30d window) read by process scoring; 20 replies/chat/day quota in the DM path.
- TTS: edge `pt-BR-FranciscaNeural` via edge-tts pkg + ffmpeg→OGG/Opus 32k voip (verified playable); vision captions via CN_VISION_MODEL (glm-4.6v image_url parts) in simple pt-BR; translate/simplify via chat_json. New stage 'processed' = summary_pt + audio_summary exist. Commit `24fbe06` (164 tests). Accessibility only on shortlist; CN_MAX_PER_RUN=15 default. Article #175 case: no body → summary audio still produced.

## Repo conventions
- Pipeline pinned to `~/community-news/.venv` — cron wrappers (profile `scripts/cn-*.sh`) exec the venv python by absolute path and source the profile `.env` (TELEGRAM_BOT_TOKEN, CN_CHANNEL_ID). Never rely on ambient `python3`.
- Briefs for harness dispatch go at repo TOP-LEVEL (`TASK-<id>.md`), never under `.hermes/` (protected path, write refused). Move consumed briefs to `logs/` (gitignored) before committing.
- Commit style: orchestrator commits after verifying gates itself; harness briefs say "Do NOT commit".

## Crons (profile `community-news`, America/Sao_Paulo, all no_agent, deliver/failure local, catch-up off)
`cn-fetch` 0 */4 (RSS, ETag-cached) · `cn-download` 10 7,17 · `cn-process` 30 7,17 (20 min after download) · `cn-accessibility` 30 17 (AFTER evening process, BEFORE the 18:00 post) · `cn-daily-post` 0 18 · `cn-weekly` 5 18 * * 5 (NOT 18:00 — collision with daily) · `cn-weights` 0 3 · `cn-purge` 30 3 · `cn-dm` + `cn-reactions` */30 — CREATED PAUSED: enabling them while the gateway owns getUpdates 409-conflicts the bot; resume only after a gateway reaction/DM hook replaces the pollers.

## Workflow per change
1. Dispatch to junior harness (opencode free route per harness-state; brief in-repo, under 2K prompt-load, deps + acceptance in brief).
2. TDD mandatory: RED first, then fix; never let the harness weaken existing assertions — authorize assertion changes explicitly when config shape legitimately changed (schema tests must validate shape, not counts).
3. Orchestrator runs gates itself: `.venv/bin/python -m pytest tests/ -q` must be fully green, plus a live end-to-end run (fresh DB → fetch → process → post_daily --dry-run) before any commit.
4. Test fixtures must use SYNTHETIC dates spread across time — same-timestamp fixtures hide recency/window bugs (both production bugs this project hit passed a suite whose fixtures were all 'now').

## Sources without RSS — Google News fallback
For any important source with no public feed (login-gated or Cloudflare-protected), use `type: gnews` in sources.yaml with `gnews_domain:` — fetch builds a `news.google.com/rss/search?q=site:<domain>&hl=pt-BR&gl=BR&ceid=BR:pt-419` query and stores the RESOLVED publisher URL (not the Google link) as articles.url, so dedup/download/purge work unchanged. Resolution recipe and pitfalls: see `references/gnews-fallback.md`. Failed downloads on gnews sources must NOT increment fail_streak (a batch of 403s on the publisher site would otherwise auto-disable the source at 10).

## Remaining work
- GO-LIVE COMPLETE, open to everyone (user decision): TELEGRAM_ALLOW_ALL_USERS=true in profile .env (NOT unauthorized_dm_behavior — valid values are only pair/ignore/decline; 'allow' silently falls back to pair). Security model: platform_toolsets.telegram=['safe'] (no terminal/file) + ONE MCP tool `mcp_matinta.send_full_news(title, chat_id)` (bin/mcp_matinta.py wraps send_full_news.py via subprocess argv-list + tempfile; audit log state/dm_audit.log; global 300/day + per-chat 20/day caps). SOUL.md drives the tool, terminal forbidden. Residual accepted risk: agent relays chat_id from the message (can't bind to session); mitigated by caps+audit.
- Ops: crons process 30 7,17 (download :10 -> 20min gap), accessibility 30 17 (AFTER evening process, before 18:00 post); all 10 crons failure_deliver=telegram (list view doesn't render it — check jobs.json). LLM timeouts: connect 10s/read 120s/180s deadline, 2 retries, circuit breaker per run; ffmpeg timeout 300; 3-strike access_failed (DM then says not_found).
- Senior review cycle done: Opus 5 ×4 file-backed reviews (A pipeline, B delivery, C interaction/ops, D go-live verify) + fixes REV1–REV5 (385 tests, HEAD 35d24e9). Lesson: verify claimed config values against gateway source — 'allow' looked applied but wasn't (review D caught the live 'Blocked unauthorized user' log line).
- Editing the profile's SOUL.md is consent-gated: get explicit user consent, read the existing file, then write — the profile scaffold ships a default SOUL that must be replaced, not appended to.
