# Backlog

Open follow-up issues that were triaged but deliberately deferred from their
originating change. Filed locally: this repo has no GitHub remote.

---

## ISSUE-1 (resolved, priority:high): TTS synthesis lock can starve the 18:00 daily post

Filed 2026-12-10, from Opus 5 post-merge triage of commit 79ecea7
(full-audio degradation fixes). Resolved in dev commit, pre-dist.

**Problem.** `lib/accessibility.py:110` takes `fcntl.flock(LOCK_EX)` in
blocking mode with no timeout. Since 79ecea7 each TTS chunk can take two
attempts of up to ~130s each (10s connect + 120s receive, `lib/tts.py:31-32`),
and a run processes up to 15 articles (`DEFAULT_MAX_PER_RUN`). During a slow
provider outage the lock is held for many minutes.

**User-visible impact.** `bin/post_daily.py:111` calls
`accessibility.process_article` inline (verified 2026-12-10) and therefore
waited on the same lock with no limit — the real defect, since
`access_attempts` (3 strikes to `access_failed`) already existed and bounded
retry churn. Worst case the 18:00 scheduled post was delayed or degraded
silently: one stuck worker could block each of the post's inline calls in
turn, with per-post lock waits unbounded. The fix round bounded both: the
flock acquisition is now `LOCK_EX | LOCK_NB` with a bounded retry loop
(refunding `access_attempts` on a lock-timeout skip), and the daily post
waits at most one `MAX_LOCK_WAIT_SECONDS` before falling back to
non-blocking attempts for its remaining items.

**Proposed fix (~1h).**
1. Add an `audio_attempts` counter column; skip an article after N consecutive
   synthesis failures (reset on success or age-out).
2. Bound the lock: `flock(LOCK_EX | LOCK_NB)` with a bounded retry loop, or
   give the daily-post inline path its own non-blocking acquisition so the
   post never waits behind a stuck worker.

**Dropped from the same review (do not file).**
- Retry keeping a failing article in a selection slot: intended behavior,
  bounded to 36h (covered by the attempt-cap above).
- `format_reply` logging warnings: only caller is the real send
  (`lib/dm.py:337`); revisit if a preview-only caller appears.

---

## ISSUE-2 (resolved, priority:medium): lock-timeout pass NULLs existing audio fields

Resolved in dev commit, pre-dist: the `_process_row` UPDATE now writes
`audio_full = COALESCE(?, audio_full)` / `audio_summary = COALESCE(?, audio_summary)`,
so a pass that produced no audio (lock timeout) keeps existing pointers.
Regression test: `test_lock_timeout_preserves_existing_audio_pointers`.

Filed 2026-12-11, from Opus 5 dist-PR review of the ISSUE-1 fix (756d2e3).

**Problem.** On a synthesis-lock timeout, `_process_row` still runs its full
`UPDATE`, writing `audio_full = NULL, audio_summary = NULL` (plus
`title_pt`/`body_pt`/`summary_pt`/`processed_at` it just re-computed). If an
earlier partial run had already saved summary audio (stage stayed
`shortlisted` because full audio failed), the timeout pass erases it —
`bin/post_daily.py` then posts that one edition without audio it already had.

Self-healing (the next pass that acquires the lock finds the files on disk
and restores the pointers), but it silently drops audio for one post, most
likely exactly during a TTS outage when partial rows pile up.

**Proposed fix (~30 min).** In the `_process_row` UPDATE, keep existing
pointers on a timeout pass: `audio_full = COALESCE(?, audio_full)` and the
same for `audio_summary` (with a test: pre-existing `audio_summary` survives
a lock-timeout pass). Optionally also word the changelog/telemetry to say
"no failure is counted; audio_attempts unchanged" rather than "nothing
recorded".

---

## ISSUE-3 (open, priority:low): weekly photos — two phase-2 edge cases

Filed 2026-12-12, from the Opus confirming review of weekly-v2 phase 1.

1. Non-JSON upload error bodies (e.g. a proxy's 502 HTML) carry no
   `status_code`, so the weekly_photos claim closes as `sent` and is never
   retried. Cautious by design (avoids duplicate albums); acceptable loss.
2. If `finish_post` raises after a successful album upload, the except block
   marks the claim `failed` and a rerun could post the album twice. Only
   reachable with a broken database. Fix sketch: mark-before-send ordering
   or a post-upload crash marker.

Also deferred to phase 2: JPEG dimension check (SOF walk).

- (weekly podcast, filed 2026-12-12 from Opus phase-2b confirm): run-on
  text without sentence punctuation (only ';' or newlines) is treated as
  one sentence; if it exceeds the phoneme budget it falls back to
  edge-tts for that turn. Split on ';'/'\n' as well. Optional.

- (weekly podcast, filed 2026-12-12 from Opus dist review): Canora model
  files, espeak-ng extraction and the torch install live under bot/data
  and bot/.venv. AGENTS.md says bot/ is replaced whole on profile update,
  so after an update the podcast silently degrades to edge-tts until
  scripts/setup_canora.sh is re-run. Fix: move runtime dirs under
  runtime_root() in dev (model dir env override already exists), then
  re-stage. Not blocking v1.2.0.

- (weekly gate, filed 2026-12-14 from Opus APPROVE follow-ups): a run
  killed during the <=120s review-gate window never reaches finish_post,
  so the weekly row stays 'sending' and claim_post skips the period
  forever (only 'failed' rows are recovered). Fix: recover stale
  'sending' rows in claim_post (e.g. age > 3x gate timeout) instead of
  refusing them.
