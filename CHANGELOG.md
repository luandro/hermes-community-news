# Changelog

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
