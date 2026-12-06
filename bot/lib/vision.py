"""Image captions for blind readers via the Z.AI vision chat endpoint.

Captions are optional: a missing key, no images, or any model error simply
returns ``None`` so the accessibility run can continue without them.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

from .deadline import call_with_deadline

log = logging.getLogger("vision")

DEFAULT_BASE_URL = "https://api.z.ai/api/coding/paas/v4"
DEFAULT_VISION_MODEL = "glm-4.6v"
MAX_IMAGES = 3
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
DEADLINE_SECONDS = 180.0

PROMPT = (
    "Describe this image for a blind person in simple Brazilian Portuguese: "
    "what/who is in it, setting, mood. 2-3 sentences."
)

_logged_once: set[str] = set()


def reset_log_once() -> None:
    """Allow tests (and long-lived processes) to log each condition again."""
    _logged_once.clear()


def _log_once(key: str, message: str, *args: Any) -> None:
    if key in _logged_once:
        return
    _logged_once.add(key)
    log.warning(message, *args)


def _value(article: Any, name: str) -> Any:
    if isinstance(article, dict):
        return article.get(name)
    try:
        return article[name]
    except (KeyError, IndexError, TypeError):
        return None


def _images(article: Any) -> list[str]:
    raw = _value(article, "images")
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [str(url) for url in raw if str(url).strip()][:MAX_IMAGES]


def _caption(image_url: str, *, client: Any | None, api_key: str, base: str, model: str) -> str | None:
    body = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }
        ],
        "temperature": 0.2,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    url = f"{base}/chat/completions"
    post = client.post if client is not None else httpx.post
    response = call_with_deadline(
        lambda: post(url, headers=headers, json=body, timeout=TIMEOUT),
        DEADLINE_SECONDS,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"vision HTTP {response.status_code}")
    payload = response.json()
    content = payload["choices"][0]["message"]["content"]
    text = str(content or "").strip()
    return text or None


def caption_images(article: Any, *, client: Any | None = None) -> list[str] | None:
    """Return one caption per article image, or ``None`` when unavailable."""
    images = _images(article)
    if not images:
        _log_once("no_images", "vision captions skipped: article has no images")
        return None

    api_key = os.environ.get("ZAI_API_KEY")
    if not api_key:
        _log_once("no_key", "vision captions skipped: ZAI_API_KEY is not set")
        return None

    base = (
        os.environ.get("ZAI_BASE_URL") or DEFAULT_BASE_URL
    ).rstrip("/")
    model = os.environ.get("CN_VISION_MODEL") or DEFAULT_VISION_MODEL

    captions: list[str] = []
    for image_url in images:
        try:
            caption = _caption(
                image_url,
                client=client,
                api_key=api_key,
                base=base,
                model=model,
            )
        except Exception as exc:
            _log_once(
                f"caption_error:{type(exc).__name__}",
                "vision caption failed: %s",
                exc,
            )
            continue
        if caption:
            captions.append(caption)

    return captions or None
