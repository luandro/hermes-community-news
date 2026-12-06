"""Amazon-region classifier used as a score input.

Order of decisions:

1. Keyword hints -> ``(1, 0.9)``, no LLM.  Unambiguous terms (biome, Manaus,
   Rondônia...) need one hit; ambiguous ones (Rio Branco, Palmas, Acre...) need two different ones, else the text goes on to the
   LLM / unknown.
2. Text shorter than 200 characters -> ``(0, 0.5)``, no LLM.
3. ``ZAI_API_KEY`` missing -> ``(0, 0.5)`` and a single log line.
4. Otherwise ask the LLM for ``{"amazon_region": 0|1, "confidence": float}``.

The result is cached by the caller in ``articles.region_amazon`` /
``articles.region_conf``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from . import llm as _llm
from .textutil import strip_accents

log = logging.getLogger("region")

HINT_CONFIDENCE = 0.9
DEFAULT_CONFIDENCE = 0.5
MIN_TEXT_CHARS = 200
MAX_BODY_CHARS = 4_000

# Full words / multi-word phrases are matched with word boundaries so that
# e.g. "acre" does not fire inside "acredita".
# Unambiguous: one hit is enough.
HINT_TERMS = (
    "amazonia",
    "amazonico",
    "amazonica",
    "floresta amazonica",
    "bioma amazonico",
    "amazonas",
    "amapa",
    "rondonia",
    "roraima",
    "manaus",
    "porto velho",
    "macapa",
    "estado do para",
)
# Ambiguous: also a town elsewhere (Rio Branco, Uruguai), a common word
# ("no para"), or a state that is only partly Amazon.  Needs a second,
# different hint; a lone one falls through to the LLM / unknown.
AMBIGUOUS_HINT_TERMS = (
    "tocantins",
    "mato grosso",
    "maranhao",
    "acre",
    "belem",
    "rio branco",
    "boa vista",
    "palmas",
    "no para",
    "do para",
)
# State codes count only in UPPER case ("PA", "AC"): lowercase "to", "am",
# "ma", "pa" are ordinary words.
STATE_CODES = ("AC", "AM", "AP", "PA", "RO", "RR", "TO", "MT", "MA")

_HINT_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in HINT_TERMS) + r")\b"
)
_AMBIGUOUS_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in AMBIGUOUS_HINT_TERMS) + r")\b"
)
_STATE_RE = re.compile(r"\b(?:" + "|".join(STATE_CODES) + r")\b")

REGION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["amazon_region", "confidence"],
    "properties": {
        "amazon_region": {"type": "integer", "enum": [0, 1]},
        "confidence": {"type": "number"},
    },
    "additionalProperties": False,
}

_no_key_logged = False


def _normalize(text: str | None) -> str:
    return strip_accents(str(text or "")).lower()


def _has_hint(text: str) -> bool:
    normalized = _normalize(text)
    if _HINT_RE.search(normalized):
        return True
    if _STATE_RE.search(strip_accents(text)):
        return True
    return len(set(_AMBIGUOUS_RE.findall(normalized))) >= 2


def _log_no_key_once() -> None:
    global _no_key_logged
    if not _no_key_logged:
        log.info(
            "ZAI_API_KEY not set; Amazon-region classifier disabled "
            "(all items -> 0, 0.5)"
        )
        _no_key_logged = True


def classify(
    title: str | None,
    body: str | None,
    llm: Any | None = None,
    *,
    client: Any | None = None,
) -> tuple[int, float]:
    """Return ``(amazon_region, confidence)`` for one article."""
    text = f"{title or ''} {body or ''}"
    if _has_hint(text):
        return (1, HINT_CONFIDENCE)

    if len(text) <= MIN_TEXT_CHARS:
        return (0, DEFAULT_CONFIDENCE)

    if not _llm.get_key():
        _log_no_key_once()
        return (0, DEFAULT_CONFIDENCE)

    messages = [
        {
            "role": "system",
            "content": (
                "You classify Brazilian news. The Legal Amazon covers AC, AM, "
                "AP, PA, RO, RR, TO and parts of MT and MA. Decide whether the "
                "article is about that region."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Title: {title or ''}\n\nBody:\n{(body or '')[:MAX_BODY_CHARS]}\n\n"
                "Respond with JSON fields amazon_region (0 or 1) and confidence "
                "(0.0 to 1.0)."
            ),
        },
    ]

    try:
        reply = (llm or _llm).chat(messages, REGION_SCHEMA, client=client)
    except Exception as exc:
        log.warning("region classifier failed: %s", exc)
        return (0, DEFAULT_CONFIDENCE)

    try:
        region = 1 if int(reply["amazon_region"]) else 0
        confidence = float(reply["confidence"])
    except (KeyError, TypeError, ValueError):
        return (0, DEFAULT_CONFIDENCE)

    return (region, min(1.0, max(0.0, confidence)))
