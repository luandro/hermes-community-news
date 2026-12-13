"""Telegram Bot API helpers (messages, photos and audio/voice uploads)."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import time

import httpx

from .config import bot_token

# Their INFO logs include the request URL, which contains the bot token.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

log = logging.getLogger("telegram")

TELEGRAM_LIMIT = 4096
PHOTO_CAPTION_LIMIT = 1024
API_BASE = "https://api.telegram.org/bot{token}/{method}"
# Backwards-compatible alias for the old module-level constant.
API_URL = API_BASE.format(token="{token}", method="sendMessage")

# Transport-level retries for _post: SSL/connect/read timeouts and
# connection resets are usually transient, so the request is replayed --
# accepting that a replay may duplicate an already-delivered message.
TELEGRAM_SEND_RETRIES = 3
TELEGRAM_RETRY_DELAYS = (2, 8)
_sleep = time.sleep


class TelegramError(RuntimeError):
    """Raised when the Bot API rejects a request.

    ``status_code`` is kept so callers can fall back on a specific HTTP error
    (for example ``sendAudio`` -> ``sendVoice`` on a 400).
    """

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _token_or_env(token: str | None) -> str:
    """Resolve an explicit token, else the pinned community-news bot token."""
    if token:
        return token
    try:
        return bot_token()
    except RuntimeError as exc:
        raise TelegramError(str(exc)) from exc


def _post(
    method: str,
    payload: dict,
    *,
    token: str | None = None,
    client: httpx.Client | None = None,
    files: dict | None = None,
    timeout: float = 30.0,
    retry: bool = True,
) -> dict:
    """POST one Bot API method and return the decoded JSON body.

    ``retry=False`` disables the transport-level replay.  Photo, album and
    weekly-podcast callers opt out: a replayed upload of theirs is not
    idempotent and can double-post the whole thing.  A single
    ``TransportError`` then surfaces wrapped as ``TelegramError`` exactly
    like an exhausted retry sequence.
    """
    bot_token = _token_or_env(token)
    url = API_BASE.format(token=bot_token, method=method)
    request_kwargs = {"timeout": timeout}
    if files is not None:
        request_kwargs["data"] = payload
        request_kwargs["files"] = files
    else:
        request_kwargs["json"] = payload

    # Transport-level failures (httpx.TransportError: SSL/connect/read
    # timeouts, connection reset) are retried because they are usually
    # transient.  A replay is not guaranteed safe: on a read timeout or
    # connection reset the server may have already processed the send and
    # only the answer was lost, so a retry can duplicate the message.
    # That risk is accepted because the Bot API has no idempotency key
    # and a duplicate post beats a missing one.  API-level errors
    # (HTTP 4xx/5xx or ok:false) are the server answering; 5xx and
    # ok:false can be transient, but they are deliberately not retried,
    # keeping caller-visible failure semantics: fail fast without
    # consuming the retry budget or sleeping.
    attempts = TELEGRAM_SEND_RETRIES if retry else 1
    last_transport_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            if client is not None:
                response = client.post(url, **request_kwargs)
            else:
                response = httpx.post(url, **request_kwargs)
            break
        except TelegramError:
            raise
        except httpx.TransportError as exc:
            last_transport_error = exc
            if attempt < attempts:
                delay = TELEGRAM_RETRY_DELAYS[
                    min(attempt - 1, len(TELEGRAM_RETRY_DELAYS) - 1)
                ]
                log.warning(
                    "telegram transport error, retry %d/%d: %s",
                    attempt,
                    attempts,
                    exc,
                )
                _sleep(delay)
        except Exception as exc:
            raise TelegramError(f"Telegram request failed: {exc}") from exc
    else:
        raise TelegramError(
            f"Telegram request failed: {last_transport_error}"
        ) from last_transport_error

    try:
        body = response.json()
    except ValueError as exc:
        raise TelegramError(
            f"Telegram returned non-JSON body: {response.text[:200]}"
        ) from exc

    if response.status_code >= 400 or not body.get("ok"):
        description = body.get("description", str(body)[:200])
        raise TelegramError(
            f"Telegram API error: {description}",
            status_code=response.status_code,
        )
    return body


def chunk_text(
    text: str, limit: int = TELEGRAM_LIMIT, parse_mode: str | None = None
) -> list[str]:
    """Split ``text`` into parts that fit Telegram's message limit.

    With ``parse_mode="HTML"`` a cut never lands inside a ``<...>`` tag,
    between an ``<a ...>`` and its closing ``</a>``, nor inside a character
    reference (``&...;``): Telegram rejects any message whose HTML is split
    mid-tag or mid-entity, so a chunk boundary that would do that is moved
    back to the start of the tag/element/reference.  The moved fragment is
    never discarded -- it starts the next chunk.  (Anchors are not nested
    in the messages this project sends.)
    """
    text = text or ""
    if len(text) <= limit:
        return [text]
    html_mode = parse_mode == "HTML"
    parts: list[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        if html_mode:
            # A character reference opened but not terminated before the
            # cut (an '&' with no ';' after it) would split the entity
            # across two messages; back up to before the '&'.  Ordered
            # first: the tag and anchor guards below only move the cut
            # further back, past any '&' inside the element they protect.
            ampersand = remaining.rfind("&", 0, cut)
            if ampersand > remaining.rfind(";", 0, cut):
                cut = ampersand
            # A '<' opened after the last '>': the cut would split that tag.
            if remaining.rfind("<", 0, cut) > remaining.rfind(">", 0, cut):
                cut = remaining.rfind("<", 0, cut)
            # An anchor opened but not closed before the cut would straddle
            # two messages; back up to before its opening tag.
            if remaining.rfind("<a ", 0, cut) > remaining.rfind("</a>", 0, cut):
                cut = remaining.rfind("<a ", 0, cut)
            if cut <= 0:
                raise TelegramError(
                    f"cannot chunk HTML message: one element spans more "
                    f"than {limit} characters"
                )
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        parts.append(remaining)
    return parts


def send_message(
    chat_id: str | int,
    text: str,
    *,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 30.0,
    parse_mode: str | None = None,
) -> str:
    """Send ``text`` to ``chat_id``, chunking if needed.

    ``parse_mode`` (e.g. ``"HTML"``) is included in every request body --
    chunked parts keep it -- and HTML chunks never split a tag.

    Returns the id of the last message sent (as a string).
    """
    message_ids: list[str] = []
    for part in chunk_text(text, parse_mode=parse_mode):
        payload: dict = {"chat_id": chat_id, "text": part}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        body = _post(
            "sendMessage",
            payload,
            token=token,
            client=client,
            timeout=timeout,
        )
        message_ids.append(str(body["result"]["message_id"]))
    return message_ids[-1] if message_ids else ""


def _send_media(
    method: str,
    field: str,
    chat_id: str | int,
    path: str | os.PathLike[str],
    *,
    caption: str | None = None,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
    retry: bool = True,
) -> str:
    """Upload one audio/voice file (multipart).

    Transport retries stay ON by default: a daily summary or DM voice note
    is a small, cheap upload where a blip must not lose the note, and a rare
    duplicate beats none.  ``retry=False`` is the opt-out for the weekly
    podcast: a replayed multi-minute upload double-posting the whole note
    is worse than one lost send that the claim logic retries next run.
    """
    file_path = pathlib.Path(path)
    if not file_path.exists():
        raise TelegramError(f"audio file not found: {file_path}")
    payload: dict = {"chat_id": chat_id}
    if caption:
        payload["caption"] = caption
    with file_path.open("rb") as handle:
        body = _post(
            method,
            payload,
            token=token,
            client=client,
            files={field: (file_path.name, handle, "audio/ogg")},
            timeout=timeout,
            retry=retry,
        )
    return str((body.get("result") or {}).get("message_id", ""))


def send_audio(
    chat_id: str | int,
    path: str | os.PathLike[str],
    *,
    caption: str | None = None,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
    retry: bool = True,
) -> str:
    """Upload a full audio file with ``sendAudio``."""
    return _send_media(
        "sendAudio", "audio", chat_id, path, caption=caption,
        token=token, client=client, timeout=timeout, retry=retry,
    )


def send_voice(
    chat_id: str | int,
    path: str | os.PathLike[str],
    *,
    caption: str | None = None,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
    retry: bool = True,
) -> str:
    """Upload a voice note with ``sendVoice``."""
    return _send_media(
        "sendVoice", "voice", chat_id, path, caption=caption,
        token=token, client=client, timeout=timeout, retry=retry,
    )


def _truncate_caption(caption: str) -> str:
    """Fit a media caption inside Telegram's 1024-character limit."""
    if len(caption) <= PHOTO_CAPTION_LIMIT:
        return caption
    return caption[: PHOTO_CAPTION_LIMIT - 1].rstrip() + "…"


def _image_mime(filename: str) -> str:
    suffix = pathlib.PurePosixPath(filename).suffix.lower()
    return "image/png" if suffix == ".png" else "image/jpeg"


def send_photo(
    chat_id: str | int,
    data: bytes,
    filename: str,
    *,
    caption: str | None = None,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
) -> str:
    """Upload one in-memory photo with ``sendPhoto``.

    Transport retries are disabled: a replayed multipart upload can
    double-post the photo.  Returns the sent message id (as a string).
    """
    payload: dict = {"chat_id": chat_id}
    if caption:
        payload["caption"] = _truncate_caption(caption)
    body = _post(
        "sendPhoto",
        payload,
        token=token,
        client=client,
        files={"photo": (filename, data, _image_mime(filename))},
        timeout=timeout,
        retry=False,
    )
    return str((body.get("result") or {}).get("message_id", ""))


def send_media_group(
    chat_id: str | int,
    photos: list[tuple[bytes, str, str | None]],
    *,
    token: str | None = None,
    client: httpx.Client | None = None,
    timeout: float = 120.0,
) -> list[str]:
    """Upload a photo album with ``sendMediaGroup``.

    ``photos`` is a list of ``(data, filename, caption)`` tuples in album
    order; captions are truncated to 1024 characters.  Transport retries
    are disabled: a replayed upload can double-post the whole album.
    Returns the sent message ids, one per photo.
    """
    if not photos:
        return []
    media: list[dict] = []
    files: dict = {}
    for index, (data, filename, caption) in enumerate(photos):
        attach = f"photo{index}"
        entry: dict = {"type": "photo", "media": f"attach://{attach}"}
        if caption:
            entry["caption"] = _truncate_caption(caption)
        media.append(entry)
        files[attach] = (filename, data, _image_mime(filename))
    body = _post(
        "sendMediaGroup",
        {"chat_id": chat_id, "media": json.dumps(media)},
        token=token,
        client=client,
        files=files,
        timeout=timeout,
        retry=False,
    )
    return [
        str(entry.get("message_id", "")) for entry in body.get("result") or []
    ]


def get_updates(
    *,
    token: str | None = None,
    offset: int | None = None,
    timeout: int = 0,
    client: httpx.Client | None = None,
    allowed_updates: list[str] | None = None,
) -> list[dict]:
    """Fetch one batch of Bot API updates (no long poll by default)."""
    payload: dict = {"timeout": timeout}
    if offset is not None:
        payload["offset"] = int(offset)
    # Telegram persists allowed_updates server-side: only send it when asked.
    if allowed_updates is not None:
        payload["allowed_updates"] = allowed_updates
    body = _post(
        "getUpdates", payload, token=token, client=client, timeout=timeout + 5
    )
    return list(body.get("result") or [])
