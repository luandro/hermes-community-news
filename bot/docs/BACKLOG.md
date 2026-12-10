# Backlog

Open follow-up issues that were triaged but deliberately deferred from their
originating change. Filed locally: this repo has no GitHub remote.

---

## ISSUE-1 (open, priority:high): TTS synthesis lock can starve the 18:00 daily post

Filed 2026-12-10, from Opus 5 post-merge triage of commit 79ecea7
(full-audio degradation fixes).

**Problem.** `lib/accessibility.py:110` takes `fcntl.flock(LOCK_EX)` in
blocking mode with no timeout. Since 79ecea7 each TTS chunk can take two
attempts of up to ~130s each (10s connect + 120s receive, `lib/tts.py:31-32`),
and a run processes up to 15 articles (`DEFAULT_MAX_PER_RUN`). During a slow
provider outage the lock is held for many minutes.

**User-visible impact.** `bin/post_daily.py:111` calls
`accessibility.process_article` inline (verified 2026-12-10) and therefore
waits on the same lock with no limit. Worst case the 18:00 scheduled post is
delayed or degrades silently. The serial accessibility cron compounds this:
with no attempt counter, the same high-score articles are retried on every run
for up to 36h (`CANDIDATE_RECENCY_HOURS`), each attempt costing the full
timeout inside the lock.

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
