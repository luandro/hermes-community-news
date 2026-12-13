"""Weekly podcast: a two-host voice note built from the weekly recap items.

The script is a deterministic dialogue between Matinta (female voice) and
Zé (male voice): intro and outro are fixed template lines (persona
consistency -- never LLM-generated), while the item segments come from one
structured LLM call.  Every LLM segment is validated against its item (id,
length, grounding of numbers and names in ``summary_pt``); anything invalid
falls back to a template segment, and a total LLM failure still ships an
all-template podcast.

Synthesis runs per turn through :func:`lib.tts._synthesize_turn` (the engine
seam phase 2b will back with Canora) under the accessibility synthesis lock,
concatenates the surviving turns with 0.7s silence gaps into one OGG/Opus
file, and caches it at ``data/audio/weekly-<period>.ogg``.  The failure
budget drops bad segments, but skips the whole podcast when an intro turn
fails or more than 30% of the item segments failed -- and never lets a
partial result poison the cache.
"""

from __future__ import annotations

import logging
import os
import pathlib
import re
import unicodedata
from typing import Any

from . import llm, tts
from .state import synthesis_lock as _synthesis_lock

log = logging.getLogger("podcast")

PODCAST_ENV = "CN_WEEKLY_PODCAST"
MIN_PODCAST_ITEMS = 3
SEGMENT_MIN_CHARS = 250
SEGMENT_MAX_CHARS = 600
# More than this fraction of item segments failing skips the whole podcast.
MAX_SEGMENT_FAILURE_RATE = 0.3
SPEAKERS = ("matinta", "ze")
AUDIO_DIR = tts.AUDIO_DIR

INTRO_TURNS: tuple[tuple[str, str], ...] = (
    (
        "matinta",
        "Olá, comunidade! Aqui é a Matinta com o rádio da nossa semana. "
        "Eu e o Zé vamos conversar sobre as notícias mais importantes dos "
        "últimos sete dias lá da nossa terra.",
    ),
    (
        "ze",
        "Boa, Matinta! Eu sou o Zé, e está todo mundo convidado. Pega o "
        "cafezinho, senta, e bora ouvir o que rolou por aqui.",
    ),
)

OUTRO_TURNS: tuple[tuple[str, str], ...] = (
    (
        "matinta",
        "E por hoje é só, gente. Essas foram as notícias da nossa semana, "
        "direto do nosso jornal da comunidade.",
    ),
    (
        "ze",
        "Valeu pela companhia! A gente volta na semana que vem com mais "
        "notícias da nossa terra. Um abraço apertado a todos!",
    ),
)

_SYSTEM_PROMPT = (
    "Você é roteirista de um podcast comunitário semanal em português "
    "brasileiro, gravado por duas vozes fixas: Matinta (apresentadora) e "
    'Zé (convidado). Para CADA notícia listada (identificada pelo id entre '
    "colchetes), escreva um segmento de diálogo com 250 a 600 caracteres: "
    "natural, falado, em tom de conversa entre os dois. Use APENAS fatos, "
    "números e nomes que aparecem no resumo da notícia; não invente nada, "
    'não acrescente opinião. Alterne o falante entre segmentos (speaker '
    '"matinta" ou "ze"). Responda em JSON: {"segments": [{"id": <id da '
    'notícia>, "speaker": "matinta"|"ze", "text": "..."}]}'
)

SEGMENTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["segments"],
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "speaker", "text"],
                "properties": {
                    "id": {"type": "integer"},
                    "speaker": {"type": "string", "enum": list(SPEAKERS)},
                    "text": {"type": "string"},
                },
                "additionalProperties": False,
            },
        }
    },
    "additionalProperties": False,
}

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_WORD_RE = re.compile(r"\w+(?:['\-]\w+)*", re.UNICODE)
# Host names are not item facts; they never count against grounding.
_HOST_WORDS = {"matinta", "ze"}


def podcast_enabled() -> bool:
    """``CN_WEEKLY_PODCAST`` defaults to on; ``0``/``false`` disable it."""
    return os.environ.get(PODCAST_ENV, "").strip().lower() not in {"0", "false"}


def _first_sentences(text: str | None, count: int = 2) -> str:
    """The first ``count`` sentences of ``text`` (whatever is there)."""
    parts = [part.strip() for part in _SENTENCE_BREAK.split(str(text or "").strip())]
    return " ".join(part for part in parts[:count] if part)


def template_segment(item: dict[str, Any], index: int) -> tuple[str, str]:
    """The deterministic fallback turn for the ``index``-th (1-based) item."""
    title = item.get("title_pt") or item.get("title") or "(sem título)"
    body = _first_sentences(item.get("summary_pt"), 2)
    text = f"Notícia {index}. {title}." + (f" {body}" if body else "")
    return SPEAKERS[(index - 1) % 2], text


def _normalize(text: str | None) -> str:
    """Case-fold and strip diacritics so grounding is accent-insensitive."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _grounding_tokens(text: str) -> list[str]:
    """Digits-bearing words plus capitalized non-sentence-initial names.

    Sentence-initial capitals are just Portuguese orthography, and the host
    names belong to the frame rather than the item, so neither is checked.
    """
    tokens: list[str] = []
    previous_end = 0
    for match in _WORD_RE.finditer(text):
        gap = text[previous_end : match.start()]
        previous_end = match.end()
        word = match.group(0)
        if any(character.isdigit() for character in word):
            tokens.append(_normalize(word))
            continue
        starts_sentence = match.start() == 0 or any(mark in gap for mark in ".!?\n")
        if (
            word[0].isupper()
            and not starts_sentence
            and _normalize(word) not in _HOST_WORDS
        ):
            tokens.append(_normalize(word))
    return tokens


def grounded(text: str, summary: str | None) -> bool:
    """Are all numbers/names in ``text`` present in ``summary``? (lenient)

    Matching is on whole normalized words (the same ``_WORD_RE`` +
    ``_normalize`` as the check tokens): ``1`` must not pass against a
    summary that only contains ``2021``, nor ``Ana`` against ``Santana``.
    """
    summary_words = {
        _normalize(match.group(0)) for match in _WORD_RE.finditer(str(summary or ""))
    }
    return all(token in summary_words for token in _grounding_tokens(text))


def _accepted(segment: dict[str, Any], item: dict[str, Any]) -> bool:
    speaker = segment.get("speaker")
    text = str(segment.get("text") or "").strip()
    if speaker not in SPEAKERS:
        return False
    if not SEGMENT_MIN_CHARS <= len(text) <= SEGMENT_MAX_CHARS:
        return False
    return grounded(text, item.get("summary_pt") or "")


def _request_segments(
    items: list[dict[str, Any]], llm_chat: Any
) -> dict[int, dict[str, Any]]:
    """One structured LLM call for all items; ``{}`` whenever it fails.

    Duplicate ids keep the first occurrence; unknown ids are simply never
    looked up, so those items fall back to their template segment.
    """
    if not items:
        return {}
    catalog = "\n\n".join(
        f"[{item.get('id')}] "
        f"{item.get('title_pt') or item.get('title') or '(sem título)'}\n"
        + (_first_sentences(item.get("summary_pt"), 3) or "(sem resumo)")
        for item in items
    )
    try:
        payload = llm_chat(
            [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": catalog},
            ],
            SEGMENTS_SCHEMA,
        )
    except Exception as exc:
        log.warning("podcast script LLM call failed; using templates: %s", exc)
        return {}
    segments = payload.get("segments") if isinstance(payload, dict) else None
    if not isinstance(segments, list):
        log.warning("podcast script LLM returned no segments; using templates")
        return {}
    by_id: dict[int, dict[str, Any]] = {}
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        segment_id = segment.get("id")
        if isinstance(segment_id, bool) or not isinstance(segment_id, int):
            continue
        if segment_id not in by_id:  # duplicates: first occurrence wins
            by_id[segment_id] = segment
    return by_id


def build_dialogue_script(
    items: list[dict[str, Any]], llm_chat: Any = None
) -> list[tuple[str, str]]:
    """Build the full dialogue as ``[(speaker, text), ...]``.

    Intro/outro are the fixed template turns; each item uses its LLM segment
    when it validates, else its template segment (all templates when the LLM
    call fails entirely).
    """
    llm_chat = llm_chat or llm.chat_json
    items = list(items)
    segments = _request_segments(items, llm_chat)
    turns: list[tuple[str, str]] = list(INTRO_TURNS)
    for index, item in enumerate(items, start=1):
        segment = segments.get(item["id"])
        if segment is not None and _accepted(segment, item):
            turns.append((segment["speaker"], str(segment["text"]).strip()))
        else:
            turns.append(template_segment(item, index))
    turns.extend(OUTRO_TURNS)
    return turns


def _non_empty_file(path: pathlib.Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _discard(path: str | None) -> None:
    """Remove a rejected podcast (the hidden ``.pending`` sibling) so the
    failed run leaves nothing behind."""
    if not path:
        return
    try:
        pathlib.Path(path).unlink(missing_ok=True)
    except OSError as exc:  # pragma: no cover - unlink rarely fails
        log.warning("could not discard partial podcast %s: %s", path, exc)


def synthesize_podcast(
    items: list[dict[str, Any]],
    period: str,
    out_dir: str | os.PathLike[str],
    *,
    llm_chat: Any = None,
) -> str | None:
    """Synthesize the week's podcast to ``out_dir/weekly-<period>.ogg``.

    Returns the audio path, or ``None`` when the podcast must be skipped
    (lock timeout, no audio produced, a non-OGG concat, an intro turn
    failed, or more than ``MAX_SEGMENT_FAILURE_RATE`` of the item segments
    failed).  A cached
    non-empty file is returned without regenerating anything.

    The dialogue is synthesized to a hidden ``.weekly-<period>.pending``
    sibling, and the intro + budget checks run inside the synthesis lock:
    only a podcast that passes them is ``os.replace``d onto the cache name,
    so a partial or over-budget result is never observable at (and never
    poisons) ``weekly-<period>.ogg`` -- not even to a concurrent reader or
    a run killed between synthesis and the verdict.
    """
    out_dir = pathlib.Path(out_dir)
    out_path = out_dir / f"weekly-{period}.ogg"
    if _non_empty_file(out_path):
        return str(out_path)

    turns = build_dialogue_script(items, llm_chat)
    intro_count, item_count = len(INTRO_TURNS), len(items)
    # The cache name only ever receives a fully valid podcast via os.replace.
    pending = out_path.with_name(f".{out_path.stem}.pending{out_path.suffix}")

    with _synthesis_lock() as acquired:
        if not acquired:
            log.warning("synthesis lock still held; skipping the podcast this run")
            return None
        if _non_empty_file(out_path):  # a concurrent run finished first
            return str(out_path)
        final, ok_flags = tts.dialogue_synthesize(turns, pending)

        if final is None:
            log.warning("weekly %s podcast: dialogue synthesis produced no audio", period)
            return None
        if not final.lower().endswith(".ogg"):
            # Without ffmpeg the concat lands as MP3: never promote (or send)
            # mistyped audio under the podcast's .ogg cache name.
            _discard(final)
            log.warning(
                "weekly %s podcast skipped: concat produced %s audio, not OGG",
                period,
                pathlib.Path(final).suffix.lstrip(".") or "untyped",
            )
            return None

        intro_flags = ok_flags[:intro_count]
        item_flags = ok_flags[intro_count : intro_count + item_count]
        failures = item_flags.count(False)
        if not all(intro_flags):
            _discard(final)
            log.warning(
                "weekly %s podcast skipped: an intro turn failed to synthesize", period
            )
            return None
        if item_count and failures > MAX_SEGMENT_FAILURE_RATE * item_count:
            _discard(final)
            log.warning(
                "weekly %s podcast skipped: %d/%d segments failed synthesis",
                period,
                failures,
                item_count,
            )
            return None
        os.replace(final, out_path)
        if failures:
            log.warning(
                "weekly %s podcast: dropped %d failed segment(s)", period, failures
            )
        return str(out_path)
