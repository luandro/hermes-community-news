"""Embeddings for cross-source dedup.

Provider chain (first working provider wins):

1. **Ollama** (local, default) — ``POST $OLLAMA_URL/api/embed`` with
   ``{"model": ..., "input": [...]}``; the response carries ``embeddings``
   (a list of vectors). Model from ``CN_EMBED_MODEL``, default
   ``nomic-embed-text`` (768 dims).
2. **Z.AI** — the original coding endpoint. Kept for future use; an
   ``Unknown Model`` reply (code 1211) is not retried.
3. **Title similarity** — callers catch :class:`EmbedError` and fall back to
   :mod:`lib.textutil` title matching.

Configuration is read **only** from the environment:

* ``CN_EMBED_PROVIDER`` - ``auto`` (default, Ollama then Z.AI), ``ollama`` or
  ``zai``.
* ``OLLAMA_URL``        - defaults to http://localhost:11434
* ``CN_EMBED_MODEL``    - Ollama default ``nomic-embed-text``; Z.AI default
  ``embedding-3``.
* ``ZAI_API_KEY``       - bearer token for the Z.AI fallback.
* ``ZAI_BASE_URL``      - defaults to https://api.z.ai/api/coding/paas/v4

Requests are batched (<= :data:`BATCH_SIZE` inputs each) and retried once per
provider. The provider actually used is logged once per run.
"""

from __future__ import annotations

import logging
import math
import os
import struct
from typing import Any

import httpx

from .textutil import normalize_title

log = logging.getLogger("embed")

DEFAULT_BASE_URL = "https://api.z.ai/api/coding/paas/v4"
DEFAULT_MODEL = "embedding-3"
DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OLLAMA_MODEL = "nomic-embed-text"
DEFAULT_PROVIDER = "auto"
BATCH_SIZE = 32
MAX_BODY_CHARS = 500


class EmbedError(RuntimeError):
    """Raised when embeddings cannot be produced (no key, endpoint failure)."""


class _ProviderUnavailable(EmbedError):
    """A provider definitively cannot serve this request; skip it fast."""


def get_key() -> str | None:
    """Return the Z.AI bearer token from the environment, if set."""
    return os.environ.get("ZAI_API_KEY")


def build_input(title: str | None, text: str | None) -> str:
    """Embedding input: normalized title plus the first 500 text characters."""
    normalized = normalize_title(title)
    snippet = str(text or "")[:MAX_BODY_CHARS].strip()
    if not snippet:
        return normalized
    return f"{normalized}\n{snippet}"


def cosine(left: list[float], right: list[float]) -> float:
    """Cosine similarity in ``[-1, 1]``; 0.0 for empty/mismatched vectors."""
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if norm_left == 0.0 or norm_right == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_left * norm_right)))


def to_blob(vector: list[float]) -> bytes:
    """Pack a vector as little-endian float32 bytes for SQLite BLOB storage."""
    return struct.pack(f"<{len(vector)}f", *(float(value) for value in vector))


def from_blob(blob: Any) -> list[float] | None:
    """Unpack a float32 BLOB back into a list of floats."""
    if blob is None:
        return None
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    raw = bytes(blob)
    if not raw:
        return None
    count = len(raw) // 4
    if count * 4 != len(raw):
        return None
    return list(struct.unpack(f"<{count}f", raw))


def _chunks(items: list[str], size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _provider_order() -> list[str]:
    """Providers to try, in order, from ``CN_EMBED_PROVIDER``."""
    raw = (os.environ.get("CN_EMBED_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if raw == "ollama":
        return ["ollama"]
    if raw == "zai":
        return ["zai"]
    return ["ollama", "zai"]


def _post(client: Any | None, url: str, *, headers, body, timeout):
    if client is not None:
        return client.post(url, headers=headers, json=body, timeout=timeout)
    return httpx.post(url, headers=headers, json=body, timeout=timeout)


def _numeric_vector(vector: Any) -> list[float]:
    if not isinstance(vector, list) or not vector:
        raise EmbedError("embedding response contains an empty vector")
    try:
        return [float(value) for value in vector]
    except (TypeError, ValueError) as exc:
        raise EmbedError("embedding vector contains non-numeric values") from exc


def _parse_ollama_vectors(data: Any, expected: int) -> list[list[float]]:
    """Validate Ollama's ``{"embeddings": [[...], ...]}`` payload."""
    if not isinstance(data, list) or len(data) != expected:
        raise EmbedError(
            f"ollama returned {len(data) if isinstance(data, list) else '?'} "
            f"vectors, expected {expected}"
        )
    return [_numeric_vector(vector) for vector in data]


def _parse_zai_vectors(data: Any, expected: int) -> list[list[float]]:
    if not isinstance(data, list) or len(data) != expected:
        raise EmbedError(
            f"embedding response returned {len(data) if isinstance(data, list) else '?'} "
            f"vectors, expected {expected}"
        )
    indexed: list[tuple[int, list[float]]] = []
    for position, item in enumerate(data):
        try:
            vector = item["embedding"]
        except (KeyError, TypeError) as exc:
            raise EmbedError("embedding response item has no 'embedding'") from exc
        try:
            index = int(item.get("index", position))
        except (TypeError, ValueError) as exc:
            raise EmbedError("embedding response item has a bad index") from exc
        indexed.append((index, _numeric_vector(vector)))

    indexed.sort(key=lambda pair: pair[0])
    if [index for index, _ in indexed] != list(range(expected)):
        raise EmbedError("embedding response indices are not a permutation of inputs")
    return [values for _, values in indexed]


def _ollama_embed(
    items: list[str],
    *,
    client: Any | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 240.0,
) -> list[list[float]]:
    base = (
        base_url or os.environ.get("OLLAMA_URL") or DEFAULT_OLLAMA_URL
    ).rstrip("/")
    model_name = model or os.environ.get("CN_EMBED_MODEL") or DEFAULT_OLLAMA_MODEL
    url = f"{base}/api/embed"

    vectors: list[list[float]] = []
    for chunk in _chunks(items, BATCH_SIZE):
        body = {"model": model_name, "input": chunk}
        last_error = "unknown error"
        parsed: list[list[float]] | None = None
        for _attempt in range(2):
            try:
                response = _post(
                    client, url, headers=None, body=body, timeout=timeout
                )
                if response.status_code >= 400:
                    raise EmbedError(
                        f"ollama HTTP {response.status_code}: "
                        f"{str(response.text)[:200]}"
                    )
                payload = response.json()
                try:
                    data = payload["embeddings"]
                except (KeyError, TypeError) as exc:
                    raise EmbedError(
                        f"unexpected ollama response shape: {str(payload)[:200]}"
                    ) from exc
                parsed = _parse_ollama_vectors(data, len(chunk))
                break
            except Exception as exc:  # network errors, bad JSON, bad shape
                last_error = str(exc)
        if parsed is None:
            raise EmbedError(
                f"ollama embedding request failed after 2 attempts: {last_error}"
            )
        vectors.extend(parsed)

    return vectors


def _zai_embed(
    items: list[str],
    *,
    client: Any | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 30.0,
) -> list[list[float]]:
    api_key = get_key()
    if not api_key:
        raise _ProviderUnavailable("ZAI_API_KEY is not set")

    base = (base_url or os.environ.get("ZAI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    model_name = model or os.environ.get("CN_EMBED_MODEL") or DEFAULT_MODEL
    url = f"{base}/embeddings"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    vectors: list[list[float]] = []
    for chunk in _chunks(items, BATCH_SIZE):
        body = {"model": model_name, "input": chunk}
        last_error = "unknown error"
        parsed: list[list[float]] | None = None
        for _attempt in range(2):
            try:
                response = _post(
                    client, url, headers=headers, body=body, timeout=timeout
                )
                if response.status_code >= 400:
                    text = str(response.text)[:200]
                    if "1211" in text:
                        # Z.AI has no usable embedding model; do not retry.
                        raise _ProviderUnavailable(
                            f"zai has no usable embedding model (1211): {text}"
                        )
                    raise EmbedError(
                        f"embedding HTTP {response.status_code}: {text}"
                    )
                payload = response.json()
                try:
                    data = payload["data"]
                except (KeyError, TypeError) as exc:
                    raise EmbedError(
                        f"unexpected embedding response shape: {str(payload)[:200]}"
                    ) from exc
                parsed = _parse_zai_vectors(data, len(chunk))
                break
            except _ProviderUnavailable:
                raise
            except Exception as exc:  # network errors, bad JSON, bad shape
                last_error = str(exc)
        if parsed is None:
            raise EmbedError(
                f"embedding request failed after 2 attempts: {last_error}"
            )
        vectors.extend(parsed)

    return vectors


def _model_name(provider: str, model: str | None) -> str:
    if model:
        return model
    env_model = os.environ.get("CN_EMBED_MODEL")
    if env_model:
        return env_model
    return DEFAULT_OLLAMA_MODEL if provider == "ollama" else DEFAULT_MODEL


def embed(
    texts: list[str],
    *,
    client: Any | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> list[list[float]]:
    """Return one embedding vector per input text.

    Tries the configured providers in order (Ollama, then Z.AI under ``auto``)
    and raises :class:`EmbedError` when all of them fail, so callers can fall
    back to title similarity. Local CPU embeddings are slow, so Ollama gets a
    larger per-request budget than the Z.AI fallback.
    """
    items = [str(text) for text in texts]
    if not items:
        return []

    errors: list[str] = []
    for provider in _provider_order():
        if provider == "ollama":
            call = _ollama_embed
            call_timeout = timeout if timeout is not None else 240.0
        else:
            call = _zai_embed
            call_timeout = timeout if timeout is not None else 30.0
        try:
            vectors = call(
                items,
                client=client,
                model=model,
                base_url=base_url,
                timeout=call_timeout,
            )
        except EmbedError as exc:
            errors.append(f"{provider}: {exc}")
            continue
        log.info(
            "embedding provider: %s (model=%s)",
            provider,
            _model_name(provider, model),
        )
        return vectors

    raise EmbedError("; ".join(errors) or "no embedding provider available")
