#!/usr/bin/env python3
"""Send the weekly recap as one Telegram message, then a photo album.

The window is the last seven days (the Friday 18:00 cron run anchors it to
that instant) and the claim is the ISO week (``2026-W49``), so a retry after a
successful send is harmless.  A failed text send deletes its claim row so the
next run can try again.

Photos follow the text as a second, independent claim (``weekly_photos``):
an album when at least two photos are usable, a single photo when exactly
one is, and nothing otherwise.  A photo failure is a warning, never exit 1.
It marks its claim ``failed`` (same-week rerun retries) only when the
upload definitely did not reach Telegram; an ambiguous transport outcome
-- a read timeout *after* the body was sent may mean the album is already
live -- closes the claim as ``sent`` so no rerun can duplicate it.

The podcast follows as a third claim (``weekly_audio``): one OGG/Opus voice
note of the recap as a Matinta/Zé dialogue (see :mod:`lib.podcast`).  Same
rules as the photos: only after a fresh sent text recap, a failure is a
warning (never exit 1), a definite upload rejection marks the claim
``failed`` for a same-week rerun and an ambiguous outcome closes it as
``sent`` so a maybe-live voice note is never re-uploaded.

Before ANY channel send, the recap goes through the review gate: the
rendered text is previewed to the maintainer DM and reviewed by the
``claude`` CLI against the channel standards; only an ``APPROVE`` verdict
lets the sends happen.  Anything else (``REQUEST_CHANGES``, a missing
verdict, a CLI failure or timeout) keeps the channel untouched, marks the
weekly claim ``failed`` so a rerun re-previews, tells the maintainer in
the DM and exits non-zero.

Environment:

- ``CN_WEEKLY_REVIEW``: the review gate, default ON.  ``0``/``false``
  restores the direct channel send (no DM preview, no gate).
- ``CN_MAINTAINER_DM_ID``: the maintainer chat id that receives the recap
  preview and every gate notice (a bare numeric user id works).  Required
  when the gate is on: without it nothing is posted and the run exits 1.
- ``CN_WEEKLY_PHOTOS`` / ``CN_WEEKLY_PODCAST``: media follow-ups, default
  on; ``0``/``false`` disables each.

Usage::

    python bin/post_weekly.py --dry-run
    python bin/post_weekly.py
"""

from __future__ import annotations

import argparse
import html
import json
import os
import pathlib
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import db, podcast, telegram  # noqa: E402
from lib.select import (  # noqa: E402
    claim_post,
    finish_post,
    local_tz,
    select_weekly,
    weekly_window,
)
from lib.textutil import display_source_name  # noqa: E402
from lib.util import iso_utc, parse_iso  # noqa: E402

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")

# Weekday words (accented and plain, with or without "-feira") that make a
# "nesta/neste <weekday>" phrase a relative date.
_WEEKDAY_WORD = (
    r"(?:(?:segunda|ter[çc]a|quarta|quinta|sexta)(?:-feira)?|s[áa]bado|domingo)"
)
# "nesta sexta-feira (4)" reads as THIS Friday once the recap is live, but
# the recap is compiled before it posts: demote the demonstrative so the
# phrase stays correct whenever it goes out.  Purely textual -- the weekday
# and the tense around it are untouched.  Weekly only; the daily digest is
# rendered and sent in one step, so its "nesta ..." is still true.
_NESTA_WEEKDAY_RE = re.compile(
    rf"\bnest[ae](?=\s+{_WEEKDAY_WORD}\b)", re.IGNORECASE
)


def demote_nesta_weekday(text: str | None) -> str:
    """Demote ``nesta/neste <weekday>`` to ``na/no <weekday>`` (see above)."""

    def _replace(match: re.Match[str]) -> str:
        word = match.group(0)
        replacement = "na" if word.lower().endswith("a") else "no"
        if word.isupper():
            return replacement.upper()
        if word[:1].isupper():
            return replacement.capitalize()
        return replacement

    if not text:
        return ""
    return _NESTA_WEEKDAY_RE.sub(_replace, str(text))

# Photos only follow a text recap sent at most this long ago; an older recap
# (e.g. a manual rerun days later) gets no album.  Module-level so tests and
# ops can patch it.
WEEKLY_PHOTOS_STALENESS = timedelta(hours=6)
# The podcast follows the same freshness rule as the photos.
WEEKLY_AUDIO_STALENESS = timedelta(hours=6)
PHOTO_DOWNLOAD_TIMEOUT = 20.0
PHOTO_MAX_BYTES = 10 * 1024 * 1024  # Telegram per-photo upload limit
# Telegram rejects PHOTO_INVALID_DIMENSIONS (one bad photo fails the whole
# album forever): width + height must not exceed 10000 and the aspect ratio
# is capped at 20.  Only PNG dimensions are sniffed for now (IHDR is at a
# fixed offset); JPEG needs an SOF-marker walk -- deferred to phase 2.
PHOTO_MAX_DIMENSION_SUM = 10000
PHOTO_MAX_ASPECT_RATIO = 20.0
# sendMediaGroup hard max; the cap keeps a raised select_weekly limit from
# producing a 10+ album (a 400 the rerun would hit forever).
PHOTO_ALBUM_LIMIT = 10
PHOTOS_ENV = "CN_WEEKLY_PHOTOS"
WEEKLY_PHOTOS_HEADER = "📸 Fotos da semana"

_JPEG_SOI = b"\xff\xd8\xff"  # JPEG SOI + first marker
_JPEG_SOS = b"\xff\xda"      # start of scan (real image data)
_JPEG_EOI = b"\xff\xd9"      # JPEG EOI trailer
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR = b"IHDR"
_PNG_IEND = b"IEND\xaeB`\x82"


def first_sentence(text: str | None) -> str:
    """Return just the first sentence of ``text`` (empty when missing)."""
    if not text:
        return ""
    parts = [part.strip() for part in _SENTENCE_BREAK.split(str(text).strip())]
    return next((part for part in parts if part), "")


def _meta(item: dict[str, Any]) -> str:
    # Only the stored SOURCE name carries internal feed labels; the theme
    # name is curated and renders as-is.
    parts = []
    if item.get("source_name"):
        parts.append(display_source_name(str(item["source_name"])))
    if item.get("theme_name"):
        parts.append(str(item["theme_name"]))
    return " · ".join(parts)


def build_recap(
    items: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    *,
    limit: int = telegram.TELEGRAM_LIMIT,
) -> tuple[str, list[dict[str, Any]]]:
    """Render the weekly message and report which items survived the budget.

    The message is Telegram HTML: each item's title links to the article
    URL (http(s) only; anything else falls back to the plain title).
    Titles, summaries and meta lines are escaped with ``html.escape`` so a
    stray ``<``, ``&`` or ``"`` in article data can never break the parse.

    Telegram's ``limit`` applies to the RENDERED text (after entity
    parsing), but the budget here measures the UNLINKED SERIALIZED
    length: html.escape inflation (``&quot;``, ``&#x27;``, ``&amp;``)
    makes every serialized form at least as long as what the channel
    shows, and the unlinked variant (plain titles, no URLs, no anchor
    markup) is the smallest one -- fitting it satisfies both constraints
    at once, and long article URLs still cannot drive trimming.  Titles
    and source/theme lines are kept; summaries are shortened, then
    dropped, and only as a last resort are trailing items removed.

    After trimming, the linked recap is preferred whenever its
    serialized HTML also fits ``limit`` (a hard backstop, so
    ``telegram.chunk_text`` only guards and never fires for the weekly);
    otherwise the message ships with plain, unlinked titles -- dropping
    the URLs beats dropping items.  When even a single unlinked item
    overflows, the final raw slice can only cut that one item, so the
    retained list stays aligned with the numbered entries the channel
    sees.

    Returns ``(text, retained_items)`` -- the retained list is what the
    recap actually numbered, so callers can persist it and hand it to the
    media steps instead of the untrimmed selection.
    """
    items = list(items)
    summaries = [
        demote_nesta_weekday(first_sentence(item.get("summary_pt")))
        for item in items
    ]
    header = f"📰 Resumo da semana ({start:%d/%m}–{end:%d/%m})"

    def render(linked: bool = True) -> str:
        blocks = [header]
        for index, item in enumerate(items, start=1):
            title = html.escape(
                str(item.get("title_pt") or item.get("title") or "(sem título)"),
                quote=True,
            )
            url = item.get("url")
            if (
                linked
                and isinstance(url, str)
                and url.startswith(("http://", "https://"))
            ):
                title = f'<a href="{html.escape(url, quote=True)}">{title}</a>'
            lines = [f"{index}. {title}"]
            summary = summaries[index - 1]
            if summary:
                lines.append(html.escape(summary, quote=True))
            meta = _meta(item)
            if meta:
                lines.append(html.escape(meta, quote=True))
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def fits() -> bool:
        # Budget against the UNLINKED serialized length: html.escape
        # inflation makes it always >= the rendered length Telegram
        # counts, and it is the smallest serialized variant (no URLs, no
        # anchor markup) -- fitting it satisfies every constraint the
        # final text can be held to.
        #
        # UTF-16 edge (documented, not fixed): len() counts code points
        # while Telegram counts UTF-16 code units, so astral-plane emoji
        # (header 📰, or emoji inside titles/summaries) count 1+ units
        # MORE than len() -- a shortfall escape inflation usually covers.
        # (Deferred with the rendered-length chunking question, dist
        # issue #7).
        return len(render(linked=False)) <= limit

    while not fits() and any(summaries):
        longest = max(
            (index for index, summary in enumerate(summaries) if summary),
            key=lambda index: len(summaries[index]),
        )
        summary = summaries[longest]
        if len(summary) > 41:
            summaries[longest] = summary[: max(40, len(summary) // 2)].rstrip() + "…"
        else:
            # Also the fallthrough for a 41-character summary, whose
            # re-trim reproduces itself: dropping it is the only way the
            # loop keeps making progress toward fitting the limit.
            summaries[longest] = ""

    # Extreme fallback: drop items from the end until the message fits.
    while not fits() and len(items) > 1:
        items.pop()
        summaries.pop()

    # Prefer the linked recap whenever its serialized HTML fits (the
    # loops only guaranteed the unlinked form does); otherwise ship
    # plain escaped titles -- no anchors for the raw slice to cut open,
    # no URLs inflating the wire length.
    linked = render()
    text = linked if len(linked) <= limit else render(linked=False)

    if len(text) > limit:
        text = text[:limit]
        # A raw slice could still end inside an HTML entity (Telegram
        # would reject the message): shed the dangling fragment.
        ampersand = text.rfind("&")
        if ampersand != -1 and ";" not in text[ampersand:]:
            text = text[:ampersand]
        if text.rfind("<") > text.rfind(">"):
            text = text[: text.rfind("<")]
    return text, items


def build_message(
    items: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    *,
    limit: int = telegram.TELEGRAM_LIMIT,
) -> str:
    """Render the single weekly message (see :func:`build_recap`).

    Kept for callers that only need the text (dry-run, tests); the
    posting flow uses :func:`build_recap` so media follow the retained
    items.
    """
    return build_recap(items, start, end, limit=limit)[0]


def weekly_photos_enabled() -> bool:
    """``CN_WEEKLY_PHOTOS`` defaults to on; ``0``/``false`` disable it."""
    return os.environ.get(PHOTOS_ENV, "").strip().lower() not in {"0", "false"}


# --- the review gate: DM preview + senior approval before any channel send --

REVIEW_ENV = "CN_WEEKLY_REVIEW"
MAINTAINER_DM_ENV = "CN_MAINTAINER_DM_ID"
GATE_TIMEOUT_SECONDS = 120.0
# ``subprocess.TimeoutExpired`` embeds the whole command line — and the
# review prompt carries the recap — so an unbounded rendering floods the
# maintainer DM (the notice repeats the error in its reason and detail).
GATE_ERROR_TEXT_LIMIT = 200
# A verdict line: the exact verdict word (an optional "Verdict:" label in
# front) followed by end-of-line or punctuation — never by another word
# glued with a space, which is the reviewer deliberating ("APPROVE or
# REQUEST_CHANGES? Checking") rather than deciding.
_VERDICT_LINE_RE = re.compile(
    r"(?:verdict\s*:\s*)?(APPROVE|REQUEST_CHANGES)\b\s*(?:$|[:;,.!].*)",
    re.IGNORECASE,
)

_REVIEW_PROMPT = """\
You are the senior editor gating what a Telegram channel publishes.  The
channel only receives finished products, and this weekly recap is the last
check before it goes out.

Channel standards for the recap:
- neutral, warm pt-BR addressing the reader as "você";
- no slang, no opinions, no editorializing;
- no facts beyond what the item summaries state;
- no internal plumbing may leak (feed names, system labels, debug text);
- links are clean http(s) anchors on the titles.

Weekly recap to review (Telegram HTML):

---

{message}

---

Reply with a single line starting with APPROVE or REQUEST_CHANGES.\
"""


def weekly_review_enabled() -> bool:
    """``CN_WEEKLY_REVIEW`` defaults to on; ``0``/``false`` disable it."""
    return os.environ.get(REVIEW_ENV, "").strip().lower() not in {"0", "false"}


def maintainer_dm_id() -> str | None:
    """The maintainer chat id for previews and gate notices, if configured."""
    value = os.environ.get(MAINTAINER_DM_ENV, "").strip()
    return value or None


def _run_claude_review(review_prompt: str) -> str:
    """Run the senior-review ``claude`` CLI; return its output text.

    The ambient ``ANTHROPIC_*`` variables are unset so the review always
    runs on the pinned account.  Any failure (binary missing, crash,
    :class:`subprocess.TimeoutExpired` past ``GATE_TIMEOUT_SECONDS``)
    raises; the gate treats every exception as a rejection, so the channel
    never sees an unreviewed recap.
    """
    completed = subprocess.run(
        [
            "env", "-u", "ANTHROPIC_AUTH_TOKEN", "-u", "ANTHROPIC_BASE_URL",
            "claude", "-p", review_prompt,
            "--model", "opus",
            "--effort", "low",
            "--max-budget-usd", "0.75",
            "--allowedTools", "",
            # Reviewer isolation: no MCP servers and no settings files from
            # this machine's user/project/local config — only the flags here.
            "--strict-mcp-config",
            "--setting-sources", "",
            "--output-format", "text",
        ],
        capture_output=True,
        text=True,
        timeout=GATE_TIMEOUT_SECONDS,
        check=False,
    )
    return completed.stdout or completed.stderr or ""


def _gate_error_text(exc: Exception) -> str:
    """One bounded rendering of a gate failure, reused by every DM field."""
    return f"{type(exc).__name__}: {exc}"[:GATE_ERROR_TEXT_LIMIT]


def _verdict_from_output(output: str | None) -> str | None:
    """The verdict word opening its own non-empty line, exactly.

    A verdict line is the verdict word (optionally behind a ``Verdict:``
    label) followed by end-of-line or punctuation and commentary —
    ``REQUEST_CHANGES: datas relativas envelhecem`` counts.  Anything
    else — deliberation (``APPROVE or REQUEST_CHANGES? Checking``),
    longer words (``APPROVED``), mid-sentence mentions — is no verdict,
    so the gate fails closed.  The first verdict line decides.
    """
    if not output:
        return None
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _VERDICT_LINE_RE.fullmatch(stripped)
        if match:
            return match.group(1).upper()
    return None


def _review_gate(conn, post_id: int, period: str, text: str) -> bool:
    """Preview the recap to the maintainer DM, then run the senior gate.

    Returns ``True`` only on an ``APPROVE`` verdict.  Every other outcome
    (a ``REQUEST_CHANGES`` verdict, a missing verdict, a CLI failure or
    timeout, even a failed preview send) keeps the channel untouched: the
    weekly claim is marked ``failed`` so a rerun re-previews after the
    issue is fixed, the maintainer hears about it in the DM, and the
    caller exits non-zero.  Photos and the podcast are the caller's next
    steps, so a rejection never reaches them either.
    """
    dm_id = maintainer_dm_id()
    if dm_id is None:  # defensive: main() refuses earlier when missing
        finish_post(conn, post_id, "failed")
        print(
            "error: CN_MAINTAINER_DM_ID is not set; cannot preview the "
            "weekly recap",
            file=sys.stderr,
        )
        return False

    preview = (
        f"Prévia do resumo semanal {period} — ainda não publicado no "
        f"canal; a revisão de qualidade roda a seguir.\n\n{text}"
    )
    try:
        telegram.send_message(dm_id, preview, parse_mode="HTML")
    except Exception as exc:
        finish_post(conn, post_id, "failed")
        print(
            f"error: weekly {period} maintainer preview failed: {exc}",
            file=sys.stderr,
        )
        return False

    gate_error: str | None = None
    output = ""
    try:
        output = _run_claude_review(_REVIEW_PROMPT.format(message=text))
    except Exception as exc:  # CLI missing, crash, timeout: never post
        gate_error = _gate_error_text(exc)
    verdict = _verdict_from_output(output)

    if verdict == "APPROVE":
        print(f"weekly {period}: review gate approved the recap")
        return True

    if gate_error is not None:
        reason = f"a revisão falhou ao rodar ({gate_error})"
    elif verdict is None:
        reason = "a revisão não devolveu um veredito (esperava APPROVE)"
    else:
        reason = "a revisão pediu mudanças"
    detail = (output or gate_error or "").strip()[-2000:]
    notice = (
        f"O resumo semanal {period} NÃO foi publicado no canal: {reason}. "
        f"Veredito: {verdict or 'ausente'}\n\n{detail}"
    )
    try:
        telegram.send_message(dm_id, notice)
    except Exception as exc:  # the channel stays clean whatever happens
        print(
            f"warning: weekly {period} rejection notice failed: {exc}",
            file=sys.stderr,
        )
    finish_post(conn, post_id, "failed")
    print(
        f"error: weekly {period} review gate rejected the recap "
        f"(verdict: {verdict or 'none'})",
        file=sys.stderr,
    )
    return False


def _stored_selection_ids(conn, period: str) -> list[int] | None:
    """The ordered article ids persisted with the sent weekly text recap.

    ``None`` when the recap has not been sent (or is a legacy row written
    before the column existed), so the caller keeps its fresh selection.
    """
    row = conn.execute(
        "SELECT selection FROM posts "
        "WHERE kind = 'weekly' AND period = ? AND status = 'sent'",
        (period,),
    ).fetchone()
    if row is None or row["selection"] is None:
        return None
    try:
        ids = json.loads(row["selection"])
    except (TypeError, ValueError):
        return None  # a corrupt selection falls back to a fresh select
    if not isinstance(ids, list) or not all(
        isinstance(value, int) and not isinstance(value, bool) for value in ids
    ):
        return None
    return ids


def _hydrate_selection(conn, ids: list[int]) -> list[dict[str, Any]]:
    """Load the selected articles by id, keeping the stored order.

    Ids that no longer resolve (purged rows) are dropped: the survivors
    keep their stored order and are never re-ranked against a database
    that drifted since the text recap went out.
    """
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""
        SELECT a.*, s.name AS source_name, s.rank AS source_rank
        FROM articles a
        JOIN sources s ON s.id = a.source_id
        WHERE a.id IN ({placeholders})
        """,
        ids,
    ).fetchall()
    by_id = {row["id"]: dict(row) for row in rows}
    return [by_id[value] for value in ids if value in by_id]


def _save_selection(conn, post_id: int, items: list[dict[str, Any]]) -> None:
    """Persist the sent recap's item order for the media retries."""
    conn.execute(
        "UPDATE posts SET selection = ? WHERE id = ?",
        (json.dumps([item["id"] for item in items]), post_id),
    )
    conn.commit()


def _download_photo(url: str) -> bytes | None:
    """Fetch one image; any failure returns ``None`` (never raises).

    The body is streamed and aborted as soon as the accumulated size passes
    ``PHOTO_MAX_BYTES``, so an oversized image is never buffered whole.
    """
    try:
        chunks: list[bytes] = []
        received = 0
        with httpx.stream(
            "GET", url, timeout=PHOTO_DOWNLOAD_TIMEOUT, follow_redirects=True
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                received += len(chunk)
                if received > PHOTO_MAX_BYTES:
                    print(
                        f"warning: photo over {PHOTO_MAX_BYTES} bytes "
                        f"({url}); aborted download",
                        file=sys.stderr,
                    )
                    return None
                chunks.append(chunk)
        return b"".join(chunks)
    except Exception as exc:
        print(f"warning: photo download failed ({url}): {exc}", file=sys.stderr)
        return None


def _usable_photo(data: bytes | None) -> str | None:
    """Return ``"jpeg"``/``"png"`` when ``data`` is a usable photo.

    Usable means downloaded, within the size limit and a structurally
    plausible JPEG or PNG.  Pillow is not a project dependency, so
    "decodes" is enforced by signature and frame sniffing (SOI/SOS/EOI
    markers for JPEG, signature/IHDR/IEND for PNG) rather than a full
    decode; anything else (GIF, WebP, SVG, truncated junk) is rejected.
    """
    if not data or len(data) > PHOTO_MAX_BYTES:
        return None
    if data.startswith(_JPEG_SOI) and data.endswith(_JPEG_EOI) and _JPEG_SOS in data:
        # JPEG dimensions need an SOF-marker walk; deferred to phase 2.
        return "jpeg"
    if data.startswith(_PNG_SIG) and data[12:16] == _PNG_IHDR and data.endswith(_PNG_IEND):
        if len(data) < 24:
            return None
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        if not width or not height:
            return None
        if width + height > PHOTO_MAX_DIMENSION_SUM:
            return None
        if max(width, height) / min(width, height) > PHOTO_MAX_ASPECT_RATIO:
            return None
        return "png"
    return None


def _collect_photos(items: list[dict[str, Any]]) -> list[tuple[bytes, str, str]]:
    """Download and validate each item's first image, in ranking order.

    Captions use ``N · Título — Fonte`` where ``N`` is the item's number in
    the text recap's numbered list; the first collected photo additionally
    carries the album header line.
    """
    photos: list[tuple[bytes, str, str]] = []
    for index, item in enumerate(items, start=1):
        try:
            urls = json.loads(item["images"]) if item.get("images") else []
        except (TypeError, ValueError):
            urls = []
        urls = [
            url
            for url in urls
            if isinstance(url, str) and url.startswith(("http://", "https://"))
        ]
        if not urls:
            continue
        data = _download_photo(urls[0])
        kind = _usable_photo(data)
        if kind is None:
            continue
        title = item.get("title_pt") or item.get("title") or "(sem título)"
        source = display_source_name(item.get("source_name"))
        caption = f"{index} · {title} — {source}" if source else f"{index} · {title}"
        extension = "jpg" if kind == "jpeg" else kind
        photos.append((data, f"weekly-{index}.{extension}", caption))
    photos = photos[:PHOTO_ALBUM_LIMIT]  # sendMediaGroup max is 10
    if photos:
        data, filename, caption = photos[0]
        photos[0] = (data, filename, f"{WEEKLY_PHOTOS_HEADER}\n{caption}")
    return photos


def _photo_upload_failed_definitely(exc: Exception) -> bool:
    """Decide whether a failed photo upload is safe to retry.

    Retry only when the upload certainly did not reach Telegram: a definite
    API rejection (``TelegramError`` carrying ``status_code``) or a
    connect-phase failure (the request never landed).  A read timeout or
    dropped connection *after* the body was sent may mean the album is
    already live, and re-uploading would duplicate it, so those cases must
    not mark the claim ``failed``.  Anything that is not a
    ``TelegramError`` is a bug in this code, not transport ambiguity, and
    keeps the ``failed`` path.
    """
    if not isinstance(exc, telegram.TelegramError):
        return True
    if exc.status_code is not None:
        return True
    return isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout))


def send_weekly_photos(
    conn,
    chat_id: str,
    period: str,
    items: list[dict[str, Any]],
    now: datetime,
) -> None:
    """Send the week's photo album after the text recap (best effort).

    Never raises and never affects the exit code: any failure only warns on
    stderr.  A failure that definitely did not reach Telegram marks the
    ``weekly_photos`` claim ``failed`` so a same-week rerun retries it
    (``claim_post`` reuses failed rows); an ambiguous transport outcome
    closes the claim as ``sent`` because the album may already be live and
    a rerun would duplicate it.
    """
    if not weekly_photos_enabled():
        return
    text_row = conn.execute(
        "SELECT status, sent_at FROM posts WHERE kind = 'weekly' AND period = ?",
        (period,),
    ).fetchone()
    if text_row is None or text_row["status"] != "sent":
        return  # photos only follow a completed text send
    sent_at = parse_iso(text_row["sent_at"])
    if sent_at is None or now - sent_at > WEEKLY_PHOTOS_STALENESS:
        print(
            f"warning: weekly {period} photos skipped: text recap is stale "
            f"(sent_at={text_row['sent_at']})",
            file=sys.stderr,
        )
        return

    photo_post_id = claim_post(conn, "weekly_photos", period, chat_id)
    if photo_post_id is None:
        return  # already sent, or another run is sending

    try:
        photos = _collect_photos(items)
        if len(photos) >= 2:
            message_id = ",".join(telegram.send_media_group(chat_id, photos))
            print(f"weekly {period}: sent {len(photos)} photo(s) as an album")
        elif len(photos) == 1:
            data, filename, caption = photos[0]
            message_id = telegram.send_photo(
                chat_id, data, filename, caption=caption
            )
            print(f"weekly {period}: sent 1 photo")
        else:
            # Nothing usable is a valid outcome for the week, not an error:
            # the claim is closed so reruns do not re-download dead URLs.
            message_id = None
            print(
                f"warning: weekly {period} photos skipped: no usable photos",
                file=sys.stderr,
            )
        finish_post(conn, photo_post_id, "sent", message_id, sent_at=iso_utc(now))
    except Exception as exc:
        if _photo_upload_failed_definitely(exc):
            finish_post(conn, photo_post_id, "failed")
        else:
            # Outcome unknown (e.g. read timeout after the body was sent):
            # close the claim so no rerun re-uploads a maybe-live album.
            finish_post(
                conn, photo_post_id, "sent", None, sent_at=iso_utc(now)
            )
        print(f"warning: weekly {period} photos failed: {exc}", file=sys.stderr)


def send_weekly_podcast(
    conn,
    chat_id: str,
    period: str,
    items: list[dict[str, Any]],
    now: datetime,
) -> None:
    """Send the week's podcast voice note after the text recap (best effort).

    Mirrors :func:`send_weekly_photos`: never raises and never affects the
    exit code.  The voice upload goes out with transport retries disabled,
    so a definite API rejection/connect failure marks the ``weekly_audio``
    claim ``failed`` (a same-week rerun retries it) while an ambiguous
    transport outcome closes the claim as ``sent`` -- a maybe-live voice
    note must never be re-uploaded.
    """
    if not podcast.podcast_enabled():
        return
    if len(items) < podcast.MIN_PODCAST_ITEMS:
        print(
            f"warning: weekly {period} podcast skipped: fewer than "
            f"{podcast.MIN_PODCAST_ITEMS} items",
            file=sys.stderr,
        )
        return
    text_row = conn.execute(
        "SELECT status, sent_at FROM posts WHERE kind = 'weekly' AND period = ?",
        (period,),
    ).fetchone()
    if text_row is None or text_row["status"] != "sent":
        return  # the podcast only follows a completed text send
    sent_at = parse_iso(text_row["sent_at"])
    if sent_at is None or now - sent_at > WEEKLY_AUDIO_STALENESS:
        print(
            f"warning: weekly {period} podcast skipped: text recap is stale "
            f"(sent_at={text_row['sent_at']})",
            file=sys.stderr,
        )
        return

    audio_post_id = claim_post(conn, "weekly_audio", period, chat_id)
    if audio_post_id is None:
        return  # already sent, or another run is sending

    try:
        path = podcast.synthesize_podcast(items, period, podcast.AUDIO_DIR)
        if path is None:
            # Nothing was synthesized (lock timeout, budget skip, TTS down):
            # nothing was sent, so a rerun may safely retry.
            print(
                f"warning: weekly {period} podcast skipped: "
                "synthesis produced no audio",
                file=sys.stderr,
            )
            finish_post(conn, audio_post_id, "failed")
            return
        # retry=False: a replayed multi-minute upload could double-post the
        # whole voice note; the claim semantics handle the retry instead.
        message_id = telegram.send_voice(chat_id, path, retry=False)
        finish_post(conn, audio_post_id, "sent", message_id, sent_at=iso_utc(now))
        print(f"weekly {period}: sent podcast voice note")
    except Exception as exc:
        if _photo_upload_failed_definitely(exc):
            finish_post(conn, audio_post_id, "failed")
        else:
            # Outcome unknown (e.g. read timeout after the body was sent):
            # close the claim so no rerun re-uploads a maybe-live note.
            finish_post(
                conn, audio_post_id, "sent", None, sent_at=iso_utc(now)
            )
        print(f"warning: weekly {period} podcast failed: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Post the weekly recap.")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the recap, send nothing"
    )
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    start_iso, end_iso, period = weekly_window(now)
    tz = local_tz()
    start_local = parse_iso(start_iso).astimezone(tz)
    end_local = parse_iso(end_iso).astimezone(tz)

    conn = db.connect()
    try:
        items = select_weekly(conn, start_iso, end_iso)

        if args.dry_run:
            print(
                f"[dry-run] weekly {period}: {len(items)} item(s) "
                f"in window {start_iso} .. {end_iso}"
            )
            print(build_message(items, start_local, end_local))
            return 0

        # A rerun after the text recap was sent must reuse the selection the
        # recap numbered: the database may have drifted (new processed items,
        # the window edge moved) and a fresh ranking would attach photos and
        # podcast items that no longer match the live message.  Legacy rows
        # without a stored selection keep the fresh select.
        stored_ids = _stored_selection_ids(conn, period)
        if stored_ids is not None:
            items = _hydrate_selection(conn, stored_ids)
        elif not items:
            print("weekly: nothing to send")
            return 0

        chat_id = os.environ.get("CN_CHANNEL_ID")
        if not chat_id:
            print("error: CN_CHANNEL_ID is not set", file=sys.stderr)
            return 1
        if weekly_review_enabled() and maintainer_dm_id() is None:
            # No maintainer DM means no preview and no gate: refuse to post
            # rather than send something unreviewed to the channel.
            print(
                "error: CN_MAINTAINER_DM_ID is not set; the weekly review "
                "gate cannot preview the recap (nothing was posted)",
                file=sys.stderr,
            )
            return 1

        post_id = claim_post(conn, "weekly", period, chat_id)
        if post_id is None:
            # Another run already claimed this ISO week.  The text may have
            # been sent by it (or is still in flight): photos and the podcast
            # get their turn only when the text row is actually `sent` and
            # not stale.
            send_weekly_photos(conn, chat_id, period, items, now)
            send_weekly_podcast(conn, chat_id, period, items, now)
            return 0

        try:
            text, retained = build_recap(items, start_local, end_local)
        except Exception as exc:
            # Remove the claim so a later run (or a manual retry) can send.
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.commit()
            print(f"error: weekly {period} build failed: {exc}", file=sys.stderr)
            return 1

        # The channel only receives finished products: maintainer DM
        # preview first, then the senior gate, and only an APPROVE verdict
        # reaches the sends below.  A rejection has already marked the
        # claim ``failed`` (a rerun re-previews) and exited non-zero.
        if weekly_review_enabled() and not _review_gate(
            conn, post_id, period, text
        ):
            return 1

        try:
            message_id = telegram.send_message(chat_id, text, parse_mode="HTML")
        except Exception as exc:
            # Remove the claim so a later run (or a manual retry) can send.
            conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
            conn.commit()
            print(f"error: weekly {period} send failed: {exc}", file=sys.stderr)
            return 1

        finish_post(conn, post_id, "sent", message_id, sent_at=iso_utc(now))
        # Persist and fan out exactly what the recap retained: photos and
        # the podcast number their output against the live message, so
        # trimmed-away items must stay out of the selection and the media.
        _save_selection(conn, post_id, retained)
        print(
            f"weekly {period}: sent {len(retained)} of {len(items)} "
            f"item(s) to {chat_id}"
        )
        send_weekly_photos(conn, chat_id, period, retained, now)
        send_weekly_podcast(conn, chat_id, period, retained, now)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
