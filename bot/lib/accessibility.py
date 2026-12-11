"""Accessibility stage: translate, simplify, caption and voice articles.

This module is the single implementation used by the ``bin/accessibility.py``
CLI and by ``bin/post_daily.py``, which calls :func:`process_article` for every
selected item before posting so a channel post never links to an article that
cannot be delivered in accessible form.

Pipeline for one article:

1. ``title_pt`` - translated unless the title already looks Portuguese.
2. ``body_pt``  - translated when ``body_lang != 'pt'``.
3. ``summary_pt`` - simplified Portuguese summary.
4. ``image_captions`` - optional vision captions for up to three images.
5. ``audio_full`` / ``audio_summary`` - TTS files under ``data/audio``.
6. ``stage='processed'`` when the summary, summary audio and — when a body
   exists — full audio are all available.  A missing piece keeps the previous
   stage so the next run retries it.

:func:`process_article` is idempotent: an article already at
``stage='processed'`` is returned untouched, and a run that only reaches a
partial result keeps the previous stage.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import pathlib
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import extract, llm, state, tts, vision
from .util import iso_utc, runtime_root

log = logging.getLogger("accessibility")

DEFAULT_MAX_PER_RUN = 15
MAX_ACCESS_ATTEMPTS = 3
MAX_AUDIO_ATTEMPTS = 3
STAGE_FAILED = "access_failed"
# Older shortlisted items are left to ``process.py`` (which expires them) so
# the fixed daily budget is spent on stories that can still be posted.
CANDIDATE_RECENCY_HOURS = 36
# ``bin/post_daily.py`` runs :func:`process_article` inline before posting, so
# the TTS lock must never block it unbounded: after ``MAX_LOCK_WAIT_SECONDS``
# the article's audio is skipped for this run (recorded as neither failure
# nor success, and the ``access_attempts`` charge is refunded).
MAX_LOCK_WAIT_SECONDS = 120
LOCK_RETRY_DELAY = 0.5
AUDIO_DIR = runtime_root() / "data" / "audio"


def _max_per_run() -> int:
    raw = os.environ.get("CN_MAX_PER_RUN")
    if not raw:
        return DEFAULT_MAX_PER_RUN
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning("invalid CN_MAX_PER_RUN=%r; using %d", raw, DEFAULT_MAX_PER_RUN)
        return DEFAULT_MAX_PER_RUN


def candidates(conn, limit: int, now: datetime | None = None) -> list[Any]:
    """Recent shortlisted articles that still need the accessibility pass.

    Articles whose audio synthesis already failed ``MAX_AUDIO_ATTEMPTS``
    times are left out: they would burn the run budget retrying the same
    expensive TTS calls inside the synthesis lock.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = iso_utc(now - timedelta(hours=CANDIDATE_RECENCY_HOURS))
    return conn.execute(
        """
        SELECT *
        FROM articles
        WHERE stage = 'shortlisted'
          AND COALESCE(audio_attempts, 0) < ?
          AND COALESCE(NULLIF(published_at, ''), first_seen_at) >= ?
        ORDER BY score DESC, id ASC
        LIMIT ?
        """,
        (MAX_AUDIO_ATTEMPTS, cutoff, limit),
    ).fetchall()


def _load_json_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def _looks_portuguese(text: str | None) -> bool:
    return extract.detect_lang(text) == "pt"


def _non_empty_file(path: pathlib.Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


@contextlib.contextmanager
def _synthesis_lock(lock_wait: int | None = None):
    """Serialise TTS writes: chunked synthesis uses shared temp filenames.

    Yields ``True`` when the exclusive lock was acquired.  While another
    process holds it, acquisition is retried every ``LOCK_RETRY_DELAY``
    seconds for up to ``MAX_LOCK_WAIT_SECONDS`` (or ``lock_wait`` seconds
    when given; ``0`` means a single non-blocking attempt); on timeout this
    yields ``False`` so the caller skips the audio for this run instead of
    blocking (the daily post calls in line and must not starve).
    """
    max_wait = MAX_LOCK_WAIT_SECONDS if lock_wait is None else lock_wait
    directory = state.state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".accessibility.lock"
    acquired = False
    with lock_path.open("w") as handle:
        deadline = time.monotonic() + max_wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    log.warning(
                        "synthesis lock still held after %ds; skipping audio "
                        "this run",
                        max_wait,
                    )
                    break
                time.sleep(LOCK_RETRY_DELAY)
        try:
            yield acquired
        finally:
            if acquired:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _process_row(
    conn,
    row: Any,
    *,
    translate: Callable[..., str],
    simplify: Callable[..., str],
    caption: Callable[..., list[str] | None],
    synthesize: Callable[..., str | None],
    audio_dir: pathlib.Path,
    now: datetime,
    lock_wait: int | None = None,
) -> tuple[bool, bool]:
    article_id = row["id"]
    title = row["title"] or ""
    body = row["body"] or ""
    body_lang = row["body_lang"]

    title_pt = row["title_pt"] or None
    if not title_pt:
        title_pt = title if _looks_portuguese(title) else translate(title)
    title_status = "ok" if title_pt else "fail"

    body_pt = row["body_pt"] or None
    if body:
        if body_pt:
            pass
        elif body_lang == "pt" or _looks_portuguese(body):
            body_pt = body
        else:
            body_pt = translate(body)
    summary_pt = row["summary_pt"] or None
    if not summary_pt:
        source_text = body_pt or body or row["summary"]
        if source_text:
            summary_pt = simplify(source_text)
        else:
            # Only a title is available: repeating it beats inventing content
            # from an empty prompt.
            summary_pt = title_pt or None

    captions = None
    images = _load_json_list(row["images"])
    if images:
        captions = caption(dict(row))

    full_path = audio_dir / f"{article_id}_full.ogg"
    summary_path = audio_dir / f"{article_id}_summary.ogg"
    audio_full = None
    audio_summary = None
    synthesis_failed = False
    with _synthesis_lock(lock_wait) as lock_acquired:
        if lock_acquired:
            if body_pt or body:
                if _non_empty_file(full_path):
                    audio_full = str(full_path)
                else:
                    audio_full = synthesize(body_pt or body, full_path)
                    synthesis_failed = synthesis_failed or audio_full is None
            if summary_pt:
                if _non_empty_file(summary_path):
                    audio_summary = str(summary_path)
                else:
                    audio_summary = synthesize(
                        tts.summarize_audio_text(summary_pt), summary_path
                    )
                    synthesis_failed = synthesis_failed or audio_summary is None

    # ``None`` (lock timed out) leaves the counter untouched: the run was
    # skipped, not failed.  Success resets it, a synthesis failure bumps it.
    audio_attempts_next = None
    if lock_acquired:
        audio_attempts_next = (
            (row["audio_attempts"] or 0) + 1 if synthesis_failed else 0
        )

    audio_count = sum(1 for path in (audio_full, audio_summary) if path)
    # ``candidates`` only picks stage='shortlisted', so a missing full audio
    # must keep the stage back: advancing would silently drop it forever.
    stage = (
        "processed"
        if summary_pt
        and audio_summary
        and (audio_full or not (body_pt or body))
        else row["stage"]
    )
    if audio_count == 1 and stage != "processed":
        log.warning(
            "article %s: incomplete audio (audio=1/2); stage stays '%s' for retry",
            article_id,
            stage,
        )
    # COALESCE keeps any existing audio pointer when this pass produced none
    # (a lock-timeout pass, or synthesis returning nothing): erasing it would
    # drop audio an earlier partial run already saved while the file is still
    # on disk and would be reused by _non_empty_file on the next pass.
    conn.execute(
        """
        UPDATE articles
        SET title_pt = ?, body_pt = ?, summary_pt = ?, image_captions = ?,
            audio_full = COALESCE(?, audio_full),
            audio_summary = COALESCE(?, audio_summary),
            processed_at = ?, stage = ?,
            audio_attempts = COALESCE(?, audio_attempts)
        WHERE id = ?
        """,
        (
            title_pt,
            body_pt,
            summary_pt,
            json.dumps(captions, ensure_ascii=False) if captions else None,
            audio_full,
            audio_summary,
            iso_utc(now),
            stage,
            audio_attempts_next,
            article_id,
        ),
    )
    conn.commit()
    log.info(
        "processed #%s title_pt=%s audio=%d/2",
        article_id,
        title_status,
        audio_count,
    )
    return stage == "processed", not lock_acquired


def _mark_failed(conn, article_id: int) -> None:
    conn.execute(
        "UPDATE articles SET stage = ? WHERE id = ? AND stage != 'processed'",
        (STAGE_FAILED, article_id),
    )
    conn.commit()
    log.warning(
        "article %s marked %s after %d attempts",
        article_id,
        STAGE_FAILED,
        MAX_ACCESS_ATTEMPTS,
    )


def process_article(
    conn,
    article_id: int,
    *,
    translate: Callable[..., str] | None = None,
    simplify: Callable[..., str] | None = None,
    caption: Callable[..., list[str] | None] | None = None,
    synthesize: Callable[..., str | None] | None = None,
    now: datetime | None = None,
    audio_dir: str | os.PathLike[str] | None = None,
    lock_wait: int | None = None,
) -> dict[str, Any]:
    """Run the accessibility pipeline for one article, idempotently.

    Returns a result dict with ``article_id``, ``status``, ``processed`` and
    ``lock_skipped``:

    * ``"missing"``   - no article with this id; nothing was done.
    * ``"skipped"``   - the article is already at ``stage='processed'``.
    * ``"processed"`` - summary and summary audio are available.
    * ``"partial"``   - something was produced but the stage did not advance
      (a synthesis-lock timeout lands here with ``lock_skipped=True``).
    * ``"failed"``    - the article is now ``stage='access_failed'``.

    Each pass is counted in ``access_attempts``; after
    ``MAX_ACCESS_ATTEMPTS`` unsuccessful ones the article is given up on.
    Audio synthesis failures are counted separately in ``audio_attempts``
    (reset on success); at ``MAX_AUDIO_ATTEMPTS`` the article stops being
    an accessibility candidate.  A synthesis-lock timeout skips the audio
    for this run and refunds the attempt counted above, so lock contention
    alone can never exhaust ``access_attempts`` or mark the article failed.

    ``lock_wait`` overrides ``MAX_LOCK_WAIT_SECONDS`` for this call;
    ``0`` means a single non-blocking acquisition attempt.

    Raises ``RuntimeError`` when ``ZAI_API_KEY`` is unset and actual work would
    be required.  Other pipeline errors propagate to the caller so a single
    item cannot take down a whole batch.
    """
    row = conn.execute(
        "SELECT * FROM articles WHERE id = ?", (int(article_id),)
    ).fetchone()
    if row is None:
        return {
            "article_id": int(article_id),
            "status": "missing",
            "processed": False,
            "lock_skipped": False,
        }
    if row["stage"] == "processed":
        return {
            "article_id": int(article_id),
            "status": "skipped",
            "processed": True,
            "lock_skipped": False,
        }

    failed = {
        "article_id": int(article_id),
        "status": "failed",
        "processed": False,
        "lock_skipped": False,
    }
    if row["stage"] == STAGE_FAILED:
        return failed

    if not llm.get_key():
        raise RuntimeError("ZAI_API_KEY is not set")

    # Counted before the work, so a killed or hung run still uses an attempt.
    conn.execute(
        "UPDATE articles SET access_attempts = COALESCE(access_attempts, 0) + 1 "
        "WHERE id = ?",
        (row["id"],),
    )
    conn.commit()
    attempts = (row["access_attempts"] or 0) + 1
    if attempts > MAX_ACCESS_ATTEMPTS:
        _mark_failed(conn, row["id"])
        return failed

    translate = translate or llm.translate
    simplify = simplify or llm.simplify
    caption = caption or vision.caption_images
    synthesize = synthesize or tts.synthesize
    now = now or datetime.now(timezone.utc)
    directory = pathlib.Path(audio_dir) if audio_dir is not None else AUDIO_DIR

    processed = False
    lock_skipped = False
    try:
        processed, lock_skipped = _process_row(
            conn,
            row,
            translate=translate,
            simplify=simplify,
            caption=caption,
            synthesize=synthesize,
            audio_dir=directory,
            now=now,
            lock_wait=lock_wait,
        )
    finally:
        if lock_skipped:
            # The pass did no audio work (the lock was never acquired), so
            # the attempt charged up-front is refunded: lock contention
            # alone must not eat into MAX_ACCESS_ATTEMPTS.  A hang or crash
            # mid-pass still consumes one - that is what the up-front
            # charge is for.
            conn.execute(
                "UPDATE articles SET access_attempts = access_attempts - 1 "
                "WHERE id = ?",
                (row["id"],),
            )
            conn.commit()
        elif not processed and attempts >= MAX_ACCESS_ATTEMPTS:
            _mark_failed(conn, row["id"])
    if not lock_skipped and not processed and attempts >= MAX_ACCESS_ATTEMPTS:
        return failed
    return {
        "article_id": int(article_id),
        "status": "processed" if processed else "partial",
        "processed": processed,
        "lock_skipped": lock_skipped,
    }


def run(
    conn,
    *,
    translate: Callable[..., str] | None = None,
    simplify: Callable[..., str] | None = None,
    caption: Callable[..., list[str] | None] | None = None,
    synthesize: Callable[..., str | None] | None = None,
    now: datetime | None = None,
    limit: int | None = None,
    audio_dir: str | os.PathLike[str] | None = None,
) -> dict[str, int]:
    """Process eligible shortlisted articles; returns run counters."""
    if not llm.get_key():
        log.info("accessibility skipped: ZAI_API_KEY is not set")
        return {"processed": 0, "candidates": 0, "failed": 0}

    now = now or datetime.now(timezone.utc)
    directory = pathlib.Path(audio_dir) if audio_dir is not None else AUDIO_DIR

    budget = _max_per_run()
    if limit is not None:
        budget = min(budget, max(0, int(limit)))

    rows = candidates(conn, budget, now=now)
    processed = failed = 0
    for row in rows:
        try:
            result = process_article(
                conn,
                row["id"],
                translate=translate,
                simplify=simplify,
                caption=caption,
                synthesize=synthesize,
                now=now,
                audio_dir=directory,
            )
            if result["processed"] and result["status"] != "skipped":
                processed += 1
        except Exception as exc:
            failed += 1
            log.warning("accessibility failed for article %s: %s", row["id"], exc)
            if isinstance(exc, llm.LLMUnavailable):
                log.warning("LLM unavailable; skipping the rest of this run")
                break

    return {"processed": processed, "candidates": len(rows), "failed": failed}
