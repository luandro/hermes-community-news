"""Full-news delivery shared by the DM handler and the ``send_full_news`` CLI.

Pure outbound: one text message plus the best available audio, no
``getUpdates`` and no polling, so it is safe to run next to the gateway.
"""

from __future__ import annotations

import logging
import os
import pathlib
from typing import Any

from . import embed as embeddings
from . import telegram
from .textutil import normalize_title, similarity
from .util import days_ago

log = logging.getLogger("dm")

NOT_READY = (
    "Essa notícia ainda está sendo preparada em versão acessível; "
    "tente em alguns minutos."
)
NOT_FOUND = (
    "Não encontrei essa notícia — tente novamente ou mande o título "
    "no privado do bot."
)
AUDIO_NOTE = "🔊 áudio completo segue a seguir"
AUDIO_NOTE_SUMMARY = "🔊 resumo em áudio segue a seguir"

TITLE_WINDOW_DAYS = 7
TITLE_EMBED_THRESHOLD = 0.82
TITLE_SIMILARITY_THRESHOLD = 0.85
TITLE_AMBIGUITY_MARGIN = 0.02
# A needle below both limits is too weak for anything but an exact title match.
TITLE_MIN_CHARS = 20
TITLE_MIN_WORDS = 3

DELIVERED = "delivered"
STATUS_NOT_READY = "not_ready"
STATUS_NOT_FOUND = "not_found"


def _title_candidates(conn) -> list[Any]:
    """Articles first seen in the last :data:`TITLE_WINDOW_DAYS` days."""
    cutoff = days_ago(TITLE_WINDOW_DAYS)
    return conn.execute(
        """
        SELECT id, title, title_pt, embedding
        FROM articles
        WHERE first_seen_at IS NOT NULL AND first_seen_at >= ?
        """,
        (cutoff,),
    ).fetchall()


def _pick_best(scored: list[tuple[float, int]], threshold: float) -> int | None:
    """Return the best scored id above ``threshold``, or ``None``.

    Two candidates whose scores are within :data:`TITLE_AMBIGUITY_MARGIN` are
    considered ambiguous and resolve to ``None`` rather than a coin flip.
    """
    if not scored:
        return None
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    best_score, best_id = scored[0]
    if best_score < threshold:
        return None
    if len(scored) > 1:
        second_score = scored[1][0]
        if (
            second_score >= threshold
            and best_score - second_score <= TITLE_AMBIGUITY_MARGIN
        ):
            return None
    return best_id


def _by_title_similarity(rows: list[Any], needle: str) -> int | None:
    scored: list[tuple[float, int]] = []
    for row in rows:
        score = max(
            similarity(needle, row["title"]),
            similarity(needle, row["title_pt"]),
        )
        scored.append((score, int(row["id"])))
    return _pick_best(scored, TITLE_SIMILARITY_THRESHOLD)


def _resolve_by_title(conn, title: str) -> int | None:
    needle = normalize_title(title)
    if not needle:
        return None

    rows = _title_candidates(conn)
    if not rows:
        return None

    normalized = [
        (row, normalize_title(row["title"]), normalize_title(row["title_pt"]))
        for row in rows
    ]

    # Exact match on the original or translated title wins outright.
    for row, original, translated in normalized:
        if needle == original or needle == translated:
            return int(row["id"])

    if len(needle) < TITLE_MIN_CHARS and len(needle.split()) < TITLE_MIN_WORDS:
        return None

    # A unique substring match (either direction) is the next best evidence.
    substrings = [
        int(row["id"])
        for row, original, translated in normalized
        if (original and (needle in original or original in needle))
        or (translated and (needle in translated or translated in needle))
    ]
    if len(substrings) == 1:
        return substrings[0]
    if substrings:
        return None

    # Embeddings: one query vector against the candidates' stored vectors.
    try:
        query_vectors = embeddings.embed([needle])
    except embeddings.EmbedError:
        return _by_title_similarity(rows, needle)

    if len(query_vectors) != 1:
        return _by_title_similarity(rows, needle)

    query = query_vectors[0]
    scored: list[tuple[float, int]] = []
    for row in rows:
        vector = embeddings.from_blob(row["embedding"])
        if vector is None:
            continue
        scored.append((embeddings.cosine(query, vector), int(row["id"])))

    if not scored:
        # No stored vectors: embeddings cannot decide, use titles.
        return _by_title_similarity(rows, needle)
    return _pick_best(scored, TITLE_EMBED_THRESHOLD)


def resolve_article(
    conn,
    article_id: int | None = None,
    forward_msg_id: str | int | None = None,
    title: str | None = None,
    forward_chat_id: str | int | None = None,
    channel_id: str | int | None = None,
) -> int | None:
    """Map an article id, a forwarded post or a title to an article id.

    ``forward_msg_id`` is the ``articles.message_id`` written by ``post_daily``
    (the per-item channel post) and only
    counts when ``forward_chat_id`` (the chat the post was forwarded from)
    equals ``channel_id`` (default ``CN_CHANNEL_ID``).  ``title`` matches exact/substring titles
    first, then embeddings (or title similarity when embeddings are
    unavailable) among articles from the last :data:`TITLE_WINDOW_DAYS` days.
    Returns ``None`` when nothing matches or the match is ambiguous.
    """
    if article_id is not None:
        row = conn.execute(
            "SELECT id FROM articles WHERE id = ? LIMIT 1", (int(article_id),)
        ).fetchone()
        if row is not None:
            return int(row["id"])

    if channel_id is None:
        channel_id = os.environ.get("CN_CHANNEL_ID")
    from_channel = bool(channel_id) and str(forward_chat_id) == str(channel_id)

    if forward_msg_id is not None and from_channel:
        row = conn.execute(
            "SELECT id FROM articles WHERE message_id = ? LIMIT 1",
            (str(forward_msg_id),),
        ).fetchone()
        if row is not None:
            return int(row["id"])

    if title is not None:
        return _resolve_by_title(conn, title)

    return None


def load_article(conn, article_id: int) -> Any:
    """Load one article with its source name and top theme name."""
    return conn.execute(
        """
        SELECT a.*, s.name AS source_name,
               (
                   SELECT t.name
                   FROM article_themes at
                   JOIN themes t ON t.id = at.theme_id
                   WHERE at.article_id = a.id
                   ORDER BY at.match DESC, t.id ASC
                   LIMIT 1
               ) AS theme_name
        FROM articles a
        LEFT JOIN sources s ON s.id = a.source_id
        WHERE a.id = ?
        """,
        (article_id,),
    ).fetchone()


def _available_audio(row: Any) -> tuple[str | None, str | None]:
    """The (full, summary) audio paths from ``row`` that exist on disk."""
    full = row["audio_full"]
    summary = row["audio_summary"]
    return (
        full if full and pathlib.Path(full).exists() else None,
        summary if summary and pathlib.Path(summary).exists() else None,
    )


def _audio_note(row: Any) -> str | None:
    """The closing audio promise matching what will actually be sent."""
    full, summary = _available_audio(row)
    if full:
        return AUDIO_NOTE
    if summary:
        log.warning(
            "article %s: full audio unavailable; delivering summary audio only",
            row["id"],
        )
        return AUDIO_NOTE_SUMMARY
    log.warning("article %s: no audio available; sending text only", row["id"])
    return None


def format_reply(row: Any) -> str:
    """Render the accessible text message for a processed article."""
    title = row["title_pt"] or row["title"] or "(sem título)"
    parts = [str(title)]

    meta = " · ".join(
        str(value) for value in (row["source_name"], row["theme_name"]) if value
    )
    if meta:
        parts.append(meta)

    body = row["summary_pt"] or str(row["body_pt"] or "")[:2000]
    if body:
        parts.append(str(body))

    note = _audio_note(row)
    if note:
        parts.append(note)
    return "\n\n".join(parts)


def _send_audio(
    row: Any, chat_id: str, *, token: str | None, client
) -> list[str]:
    """Send full audio, falling back to the summary voice note.

    Returns the Bot API message ids that were sent (possibly empty).
    """
    ids: list[str] = []
    full, summary = _available_audio(row)

    if full:
        if pathlib.Path(full).suffix.lower() == ".ogg":
            # Telegram's sendAudio rejects OGG (400), so go straight to
            # sendVoice instead of uploading the same file twice.
            ids.append(telegram.send_voice(chat_id, full, token=token, client=client))
            return ids
        try:
            ids.append(telegram.send_audio(chat_id, full, token=token, client=client))
            return ids
        except telegram.TelegramError as exc:
            if exc.status_code != 400:
                raise
            ids.append(telegram.send_voice(chat_id, full, token=token, client=client))
            return ids

    if summary:
        ids.append(telegram.send_voice(chat_id, summary, token=token, client=client))
    return ids


def send_full_news(
    conn,
    article_id: int | None,
    chat_id: str | int,
    *,
    token: str | None = None,
    client=None,
    forward_msg_id: str | int | None = None,
    title: str | None = None,
    forward_chat_id: str | int | None = None,
    channel_id: str | int | None = None,
) -> tuple[str, list[str]]:
    """Deliver one article to ``chat_id``; returns ``(status, message_ids)``.

    The article is addressed by ``article_id``, by the channel post message id
    (``forward_msg_id``) or by ``title``.  An unknown forward or title gets a
    polite not-found reply; processable articles get the text message followed
    by audio, and anything else gets the "still being prepared" notice.

    ``status`` is ``delivered``, ``not_ready`` or ``not_found``.  The ids also
    cover the notice messages, so only ``status`` says whether news was sent.
    """
    resolved_id = resolve_article(
        conn, article_id=article_id, forward_msg_id=forward_msg_id, title=title,
        forward_chat_id=forward_chat_id, channel_id=channel_id,
    )
    if resolved_id is None:
        unknown_article_id = (
            article_id is not None
            and forward_msg_id is None
            and title is None
        )
        notice = NOT_READY if unknown_article_id else NOT_FOUND
        return STATUS_NOT_FOUND, [
            telegram.send_message(chat_id, notice, token=token, client=client)
        ]

    row = load_article(conn, resolved_id)
    if row is not None and row["stage"] == "access_failed":
        return STATUS_NOT_FOUND, [
            telegram.send_message(chat_id, NOT_FOUND, token=token, client=client)
        ]
    if row is None or row["stage"] != "processed":
        return STATUS_NOT_READY, [
            telegram.send_message(chat_id, NOT_READY, token=token, client=client)
        ]

    ids = [
        telegram.send_message(
            chat_id, format_reply(row), token=token, client=client
        )
    ]
    ids.extend(_send_audio(row, chat_id, token=token, client=client))
    return DELIVERED, ids
