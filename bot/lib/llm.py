"""Minimal client for the Z.AI coding chat-completions endpoint.

Keys are read **only** from the environment:

* ``ZAI_API_KEY``     - bearer token (required)
* ``ZAI_BASE_URL``    - defaults to https://api.z.ai/api/coding/paas/v4
* ``CN_LLM_MODEL``    - defaults to glm-5.3-flash
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from .deadline import call_with_deadline

DEFAULT_BASE_URL = "https://api.z.ai/api/coding/paas/v4"
DEFAULT_MODEL = "glm-5.3-flash"
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
DEADLINE_SECONDS = 180.0  # whole request; TIMEOUT only limits each read
TIMEOUT_RETRIES = 2
CONNECT_RETRIES = 1
RETRY_BACKOFF_SECONDS = 5.0


class LLMError(RuntimeError):
    """Raised when the LLM call fails or returns invalid structured output."""


class LLMUnavailable(LLMError):
    """The endpoint could not be reached or did not answer."""


class LLMTimeout(LLMUnavailable, TimeoutError):
    """Raised when every attempt at a request timed out."""


class LLMConnectionError(LLMUnavailable, ConnectionError):
    """Raised when the connection failed or dropped."""


def _post(client: Any | None, url: str, **kwargs: Any) -> Any:
    """POST with a total deadline.

    Connect failures are retried once; other timeouts ``TIMEOUT_RETRIES`` times.
    """
    post = client.post if client is not None else httpx.post
    connect_left, timeouts_left = CONNECT_RETRIES, TIMEOUT_RETRIES
    while True:
        try:
            return call_with_deadline(lambda: post(url, **kwargs), DEADLINE_SECONDS)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if not connect_left:
                raise LLMConnectionError(f"LLM connection failed: {exc}") from exc
            connect_left -= 1
        except (httpx.TimeoutException, TimeoutError) as exc:
            if not timeouts_left:
                raise LLMTimeout(f"LLM request timed out: {exc}") from exc
            timeouts_left -= 1
        except (httpx.TransportError, ConnectionError) as exc:
            raise LLMConnectionError(f"LLM connection failed: {exc}") from exc
        except Exception as exc:  # anything else is not retried
            raise LLMError(f"LLM request failed: {exc}") from exc
        time.sleep(RETRY_BACKOFF_SECONDS)


def get_key() -> str | None:
    """Return the Z.AI bearer token from the environment, if set."""
    return os.environ.get("ZAI_API_KEY")


def _validate(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a JSON value against the subset of JSON Schema we use."""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    expected = schema.get("type")
    if expected:
        types = expected if isinstance(expected, list) else [expected]
        ok = False
        for name in types:
            if name == "object" and isinstance(instance, dict):
                ok = True
            elif name == "array" and isinstance(instance, list):
                ok = True
            elif name == "string" and isinstance(instance, str):
                ok = True
            elif name == "integer" and isinstance(instance, int) and not isinstance(instance, bool):
                ok = True
            elif name == "number" and isinstance(instance, (int, float)) and not isinstance(instance, bool):
                ok = True
            elif name == "boolean" and isinstance(instance, bool):
                ok = True
            elif name == "null" and instance is None:
                ok = True
        if not ok:
            errors.append(f"{path}: expected {expected}, got {type(instance).__name__}")
            return errors

    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in {schema['enum']}")

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required property {key!r}")
        properties = schema.get("properties", {})
        for key, value in instance.items():
            if key in properties:
                errors.extend(_validate(value, properties[key], f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property {key!r}")

    if isinstance(instance, list) and "items" in schema:
        for index, value in enumerate(instance):
            errors.extend(_validate(value, schema["items"], f"{path}[{index}]"))

    return errors


def _extract_content(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError as exc:  # pragma: no cover - defensive
        raise LLMError(f"LLM returned non-JSON HTTP body: {response.text[:200]}") from exc
    if response.status_code >= 400:
        raise LLMError(f"LLM HTTP {response.status_code}: {str(payload)[:300]}")
    try:
        return payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError(f"Unexpected LLM response shape: {str(payload)[:300]}") from exc


def chat(
    messages: list[dict[str, str]],
    schema: dict[str, Any] | None = None,
    *,
    client: Any | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float | httpx.Timeout = TIMEOUT,
) -> str | dict[str, Any]:
    """Call the chat endpoint.

    Without ``schema`` the raw assistant text is returned.  With ``schema`` the
    request uses ``response_format={"type": "json_object"}``, the reply is
    parsed and validated, and one corrective retry is made before raising
    :class:`LLMError`.
    """
    api_key = get_key()
    if not api_key:
        raise LLMError("ZAI_API_KEY is not set")

    base = (base_url or os.environ.get("ZAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    model_name = model or os.environ.get("CN_LLM_MODEL") or DEFAULT_MODEL
    url = f"{base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    working = [dict(message) for message in messages]
    if schema is not None:
        instruction = (
            "Respond with a single JSON object and nothing else. "
            "It must match this JSON schema exactly:\n"
            + json.dumps(schema, ensure_ascii=False)
        )
        working.insert(0, {"role": "system", "content": instruction})

    last_error = "unknown error"
    for attempt in range(2):
        body: dict[str, Any] = {
            "model": model_name,
            "messages": working,
            "temperature": 0.2,
        }
        if schema is not None:
            body["response_format"] = {"type": "json_object"}

        response = _post(client, url, headers=headers, json=body, timeout=timeout)

        content = _extract_content(response)
        if schema is None:
            return content

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            last_error = "response was not valid JSON"
            working.append({"role": "assistant", "content": content})
            working.append(
                {
                    "role": "user",
                    "content": "That reply was not valid JSON. Return corrected JSON only.",
                }
            )
            continue

        errors = _validate(parsed, schema)
        if not errors:
            return parsed

        last_error = "; ".join(errors[:5])
        working.append({"role": "assistant", "content": content})
        working.append(
            {
                "role": "user",
                "content": "That JSON did not match the schema: "
                + last_error
                + ". Return corrected JSON only.",
            }
        )

    raise LLMError(f"LLM did not return valid structured output: {last_error}")


# --- Accessibility helpers (M2) -------------------------------------------

CHUNK_CHARS = 3000

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["result"],
    "properties": {"result": {"type": "string"}},
    "additionalProperties": False,
}


def chat_json(
    messages: list[dict[str, Any]],
    schema_hint: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Call :func:`chat` forcing a JSON object response."""
    return chat(messages, schema_hint or RESULT_SCHEMA, **kwargs)  # type: ignore[return-value]


def _split_long_block(block: str, limit: int) -> list[str]:
    """Split one oversized paragraph on sentence, then word, boundaries."""
    pieces: list[str] = []
    while len(block) > limit:
        window = block[:limit]
        cut = max(
            window.rfind(". "),
            window.rfind("! "),
            window.rfind("? "),
            window.rfind("\n"),
        )
        if cut >= limit // 2:
            cut += 1
        else:
            cut = window.rfind(" ")
            if cut < limit // 2:
                cut = limit
        piece = block[:cut].strip()
        if not piece:  # no usable boundary: hard cut
            piece = block[:limit]
            cut = limit
        pieces.append(piece)
        block = block[cut:].strip()
    if block:
        pieces.append(block)
    return pieces


def chunk_text(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Split text into ~``limit``-char chunks, preferring paragraph breaks."""
    text = str(text or "")
    if not text.strip():
        return []
    if len(text) <= limit:
        return [text]

    units: list[str] = []
    for paragraph in text.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= limit:
            units.append(paragraph)
        else:
            units.extend(_split_long_block(paragraph, limit))

    chunks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + 2 + len(unit) <= limit:
            current = f"{current}\n\n{unit}"
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    return chunks


def _result_text(reply: Any) -> str:
    if isinstance(reply, dict):
        return str(reply.get("result") or "").strip()
    return str(reply or "").strip()


def translate(text: str, target: str = "pt-BR", **kwargs: Any) -> str:
    """Translate ``text`` to ``target`` in paragraph-sized chat chunks."""
    source = str(text or "")
    if not source.strip():
        return ""
    language = (
        "Brazilian Portuguese (pt-BR)"
        if target.lower().startswith("pt")
        else target
    )
    system = (
        f"Translate news text into {language}. Preserve facts, numbers, names "
        "and paragraph order. Do not add commentary. "
        'Return JSON {"result": "<translated text>"}.'
    )
    translated = [
        _result_text(
            chat_json(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": chunk},
                ],
                **kwargs,
            )
        )
        for chunk in chunk_text(source)
    ]
    return "\n\n".join(part for part in translated if part)


def simplify(text: str, **kwargs: Any) -> str:
    """Rewrite ``text`` as a short, jargon-free Portuguese summary."""
    source = str(text or "")
    if not source.strip():
        return ""
    system = (
        "Você é um editor de notícias para uma comunidade. Escreva em "
        "português brasileiro simples: frases curtas, sem jargão. "
        "Mantenha os fatos, números e nomes. Resuma o texto em 3 a 6 frases "
        'curtas. Return JSON {"result": "<summary>"}.'
    )
    chunks = chunk_text(source)
    summaries = [
        _result_text(
            chat_json(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": chunk},
                ],
                **kwargs,
            )
        )
        for chunk in chunks
    ]
    joined = " ".join(part for part in summaries if part)
    if len(chunks) > 1 and joined:
        # Chunk summaries have no cross-chunk context; condense once more so
        # long bodies do not produce an oversized "summary".
        return _result_text(
            chat_json(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": joined},
                ],
                **kwargs,
            )
        )
    return joined
