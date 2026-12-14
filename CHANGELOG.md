# Changelog

## v1.2.2 (2026-12-14)

Channel-quality gate (dev `668afff`): the channel only receives finished
products. The weekly recap is previewed to the maintainer's DM and
approved by a senior Opus review before any channel send — fail-closed
(rejection, timeout or CLI error posts nothing and marks the claim
failed). Render cleanups from the first quality review: stale relative
dates ("nesta sexta-feira" → "na sexta-feira"), feed-name suffixes
stripped ("Agência Brasil — Últimas" → "Agência Brasil") in text, daily
meta and album captions. 31 new tests; 623 green.

## v1.2.1 (2026-12-12)

Fix: recap titles now link to the original articles (dev `c1c7184`) — the v1.2.0 entry
below claimed this, but the implementation was missing (found by the
maintainer reading the shipped edition). Anchored titles (http/https
only, fully escaped), `parse_mode=HTML` kept across chunked sends,
tag-safe chunking, and an extreme-fallback slice that can never leave an
anchor open (an unclosed anchor would make Telegram reject the recap on
every retry — Opus-caught, fixed before release). 18 new tests; 586
green; live render verified (10 anchored titles) and previewed to the
maintainer's DM.

- Recap trimming budgets by RENDERED text (Telegram's 4096 applies after
  entity parsing), not serialized HTML - long URLs no longer silently drop
  recap items; posts.selection, photos and podcast get exactly the
  retained prefix; chunking never splits an HTML character reference; and
  a 41-char trim-floor summary no longer loops forever when URL inflation
  keeps the message over limit (dev `c91be09`).

## v1.2.0 (2026-12-12)

Feature: weekly recap v2 — photo album + two-host podcast (dev `4faacd1`,
`42ccce4`, `e19920b`; Opus-reviewed APPROVE each phase, AWC → APPROVE on
both fix rounds).

The Friday `Resumo da semana` is now three independent sends, text first:

- **Text with links** (`bot/lib/telegram.py`, `bot/bin/post_weekly.py`):
  `parse_mode=HTML` headlines link to the article URL. (Not actually
  shipped in v1.2.0 — the implementation was missing; delivered in
  v1.2.1, see above.)
- **Photo album** (`weekly_photos` claim): week's photos downloaded and
  validated locally (JPEG/PNG sniff, streamed 10 MB cap, PNG IHDR
  dimension limits, album cap 10) and sent as a `sendMediaGroup` album
  with numbered captions matching the text list. Transport retries
  disabled on media uploads — a replayed upload can double-post a whole
  album. Ambiguous upload failures (read timeout after body sent) close
  the claim as sent so a rerun can never re-upload; definite rejections
  mark it failed for rerun. Photo failures never fail the run.
- **Two-host podcast** (`weekly_audio` claim): ~4.5 min OGG/Opus voice
  note, Matinta + guest alternating per segment over the week's 10 items.
  Script from one chat_json call with per-segment validation (id match,
  250–600 chars, whole-word grounding against `summary_pt`) and template
  fallback; intro/outro template-locked. Synthesis: Canora Portuguese
  (beatriz/rafael) by default with per-turn edge-tts fallback, sentence-
  chunked to the model's phoneme budget; uniform-format concat, cached,
  `.pending`-promoted only after the intro and >30 %-failure checks pass
  inside the shared synthesis lock. Same ambiguous-failure claim
  semantics as photos. `CN_WEEKLY_PHOTOS` / `CN_WEEKLY_PODCAST` gates
  (default on); podcast skipped under 3 items.
- `scripts/setup_canora.sh`: idempotent no-root setup for the Canora
  engine (torch-cpu + kokoro + model files + extracted espeak-ng).
- Tests: 562 at dev HEAD (491 → 562 across the three phases); new
  suites mutation-checked (budget sabotage, fallback-breaking, grounding
  substring attacks all flip tests RED). Verified in a prod-accurate
  E2E: 10 live items → 4:31 ogg, zero per-turn voice fallbacks.
- Media retries (photos/podcast) reuse the exact item selection the
  posted text recap numbered (`posts.selection` JSON ids in recap order,
  guarded migration; purged items drop without re-ranking) — closes the
  P2 flagged independently by codex and CodeRabbit on the review.

## v1.1.7 (2026-12-11)

Fix: a single transient network blip could kill a Telegram send (dev
`2b1ec11`, from the cn-weekly 2026-W50 SSL-handshake-timeout failure;
co-reviewed codex gpt-6.1-terra APPROVE-WITH-CHANGES → APPROVE).

- `bot/lib/telegram.py`: `_post` retries `httpx.TransportError`
  (SSL/connect/read timeouts, connection reset) up to 3 attempts with
  2s/8s backoff. API-level errors (4xx/5xx/ok:false) keep failing fast
  without consuming the retry budget. A replay can duplicate a message in
  the rare processed-but-response-lost case — accepted (the Bot API has
  no idempotency key; a duplicate post beats a missing one).
- `bot/tests/test_telegram.py`: 7 tests — retry-then-success, full
  backoff sequence, exhaustion, real 400/500 fail-fast, message-format
  pin.
- Verified: 472 tests green at dev HEAD; the 3 new retry tests fail
  without the fix (mutation-checked).

## v1.1.6 (2026-12-11)

Fix: lock-timeout pass could NULL existing audio pointers (dev `f5828df`,
BACKLOG ISSUE-2, Opus-reviewed APPROVE).

- `bot/lib/accessibility.py`: the accessibility UPDATE now uses
  `COALESCE(?, audio_full/audio_summary)` — a synthesis-lock timeout (or a
  pass where synthesis produced nothing) keeps the pointers an earlier
  partial pass saved, so the daily post can no longer send an edition
  without audio it already had. The disk remains the source of truth: all
  readers check `path.exists()`, `_non_empty_file` re-derives pointers,
  and stage still advances only from what the current pass produced.
- Verified: 465 tests green at dev HEAD; the new pointer-survival test
  fails without the fix (mutation-checked).

## v1.1.5 (2026-12-11)

Fix: TTS synthesis lock could starve the 18:00 daily post (dev `756d2e3`,
BACKLOG ISSUE-1, Opus-reviewed APPROVE-WITH-CHANGES → APPROVE).

- `bot/lib/accessibility.py`: the synthesis flock is now bounded
  (`LOCK_EX|LOCK_NB`, retry every 0.5s for up to 120s); on timeout the
  article's audio is skipped for the run — no failure is counted and
  `audio_attempts` is left unchanged (already-computed text and audio
  pointers are re-written; see BACKLOG ISSUE-2). New
  `articles.audio_attempts` counter: synthesis failures stop consuming the
  run budget after 3 consecutive failures; reset on success.
- `access_attempts` is refunded when the lock times out — a lock wait can
  no longer push an article to `access_failed` without synthesis ever
  being attempted.
- `bot/bin/post_daily.py`: the first item waits up to 120s for the lock;
  after a timeout the remaining items do a non-blocking attempt only, so
  the daily post can no longer queue ~10 minutes behind a stuck worker.
- Schema migration: `articles.audio_attempts INT DEFAULT 0` (legacy DBs
  upgraded in place).
- Verified: 464 tests green at dev HEAD; lock-timeout tests fail without
  the fix (mutation-checked).

## v1.1.4 (2026-12-10)

Fix: silent full-audio degradation class (dev `79ecea7`, Opus-reviewed).

- `bot/lib/accessibility.py`: stage stays `shortlisted` until `audio_full`
  exists (built-in retry); warns when only audio summary exists.
- `bot/lib/dm.py`: the audio note now promises only what will actually be sent
  (full / resumo em áudio / none) plus fallback warnings.
- `bot/lib/tts.py`: part files tracked before `_speak` (no leaked zero-byte
  parts); ffmpeg/concat write to a `.tmp` sibling + `os.replace`; one retry
  per chunk with backoff.
- Verified: 457 tests green at dev HEAD; secret audit clean (one dummy
  `ZAI_API_KEY=test-key` fixture in a test file).

## v1.1.3 (2026-12-09)

Fix: `cn-fetch` failed with `sqlite3.OperationalError: database is locked`
when it raced the long-running `cn-process` job (2026-12-09 08:01 run). The
dedup stage held the SQLite WAL write transaction open across minutes of
CPU-bound cosine/title comparisons, starving fetch's 30s busy_timeout.

- `bot/bin/process.py`: commit after the embedding UPDATE loop, at the end of
  every dedup candidate iteration, and before scoring/expiration — the write
  lock is now released between all slow stages, not only before LLM calls.
- `bot/tests/test_process_lock.py`: regression test using a file-backed DB and
  a second-connection lock probe (fails on the unfixed code).
- `bot/tests/test_rev3.py`: stub updated for `seed_from_yaml(prune=True)`.
- Verified: 450 tests green; lock-probe test fails without the fix.

## v1.1.2 (2026-12-07)

Fix: users saw the agent's mid-turn narration ("O caminho normal voltou.
Enviando:", tool-result echo) as chat messages.

- `config.yaml` now ships `display.interim_assistant_messages: false` — users
  get exactly one final scripted reply per request. Dev mode: flip the key to
  `true` (see README "Dev mode"); per-send auditing is unchanged
  (`scripts/cn-dm-audit.sh` shows the latest `state/dm_audit.log` entries).
- New read-only operator script `scripts/cn-dm-audit.sh [N]`.
- Confirmed end-to-end on the live install: DM forward → `status=delivered`
  with full text + audio.
- Compatibility: `display.interim_assistant_messages` needs a Hermes version
  that ships it; older versions silently ignore the unknown key (narration
  stays on — harmless).

No `bot/` code changes.

## v1.1.1 (2026-12-07)

Fix: DM full-audio delivery (the `matinta` MCP server) never started.

- `config.yaml` MCP paths used `${HERMES_HOME}`, which under a multiplexed
  gateway resolves to the shared Hermes home (`~/.hermes`), never the profile
  root — the server failed with "missing executable", parked, and
  `send_full_news` never registered, so DM requests for full news + audio got
  "a ferramenta que gera o áudio não está disponível".
- Now uses the `${userHome}` MCP context var (OS home), which works under both
  a multiplexed gateway and direct `hermes -p` runs. Install name must be
  `matinta` (documented; the shipped paths assume it).
- README: venv setup now uses `uv` (plain `python -m venv` can produce a broken
  env); install command fixed to `--name matinta`; new "Upgrading from v1.1.0"
  section — `hermes profile update` preserves `config.yaml`, so existing
  installs must hand-edit `mcp_servers.matinta` or re-update with
  `--force-config`.

No `bot/` code changes (identical to v1.1.0 archive of dev HEAD).

## v1.1.0 (2026-12-06)

Regional gate (hard Amazon-only, fail-closed), theme matcher fix, seed prune,
runtime data at profile root.
