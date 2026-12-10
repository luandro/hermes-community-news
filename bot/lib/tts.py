"""Text-to-speech for article audio via edge-tts + optional ffmpeg.

``synthesize`` writes MP3 (chunked on sentence boundaries) and converts to
OGG/Opus when ffmpeg is available; otherwise it keeps the MP3.  Any failure
returns ``None`` so the accessibility stage can continue without audio.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import pathlib
import shutil
import subprocess
import time
from typing import Any

from .util import runtime_root

try:  # pragma: no cover - exercised through mocks in tests
    import edge_tts
except ImportError:  # pragma: no cover - graceful when the extra is absent
    edge_tts = None  # type: ignore[assignment]

log = logging.getLogger("tts")

DEFAULT_VOICE = "pt-BR-FranciscaNeural"
CHUNK_CHARS = 3000
CONNECT_TIMEOUT = 10
RECEIVE_TIMEOUT = 120
DEADLINE_SECONDS = 180.0  # per chunk
CHUNK_RETRY_BACKOFF = 0.5  # seconds before the single retry of a chunk
FFMPEG_TIMEOUT = 300
AUDIO_DIR = runtime_root() / "data" / "audio"

_logged_once: set[str] = set()


def reset_log_once() -> None:
    _logged_once.clear()


def _log_once(key: str, message: str, *args: Any) -> None:
    if key in _logged_once:
        return
    _logged_once.add(key)
    log.warning(message, *args)


def _split_long_block(block: str, limit: int) -> list[str]:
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
        if not piece:
            piece = block[:limit]
            cut = limit
        pieces.append(piece)
        block = block[cut:].strip()
    if block:
        pieces.append(block)
    return pieces


def chunk_text(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Split text into <= ~``limit``-char chunks on sentence boundaries."""
    text = str(text or "")
    if not text.strip():
        return []
    if len(text) <= limit:
        return [text.strip()]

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


def summarize_audio_text(text: str, limit: int = CHUNK_CHARS) -> str:
    """Trim summary text to ``limit`` chars ending on a sentence boundary."""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    window = text[:limit]
    cut = max(
        window.rfind(". "),
        window.rfind("! "),
        window.rfind("? "),
        window.rfind("\n"),
    )
    if cut >= limit // 2:
        return window[: cut + 1].strip()
    space = window.rfind(" ")
    if space > 0:
        return window[:space].strip()
    return window.strip()


def _tmp_sibling(path: pathlib.Path) -> pathlib.Path:
    """A sibling temp name that keeps ``path``'s extension (ffmpeg needs it)."""
    return path.with_name(f"{path.stem}.tmp{path.suffix}")


def _speak(text: str, voice: str, path: pathlib.Path) -> None:
    if edge_tts is None:
        raise RuntimeError("edge-tts is not installed")
    last_exc: Exception | None = None
    for attempt in range(2):
        if attempt:
            log.warning("chunk synthesis failed (%s); retrying once", last_exc)
            time.sleep(CHUNK_RETRY_BACKOFF)
        try:
            communicate = edge_tts.Communicate(
                text,
                voice,
                connect_timeout=CONNECT_TIMEOUT,
                receive_timeout=RECEIVE_TIMEOUT,
            )
            result = communicate.save(str(path))
            if inspect.isawaitable(result):
                asyncio.run(asyncio.wait_for(result, DEADLINE_SECONDS))
            return
        except Exception as exc:
            last_exc = exc
    raise last_exc  # noqa: B904 - re-raising the original chunk failure


def synthesize(
    text: str,
    out_path: str | os.PathLike[str],
    voice: str | None = None,
) -> str | None:
    """Synthesize ``text`` to ``out_path`` (OGG when ffmpeg is available)."""
    source = str(text or "").strip()
    if not source:
        return None

    voice = voice or os.environ.get("CN_TTS_VOICE") or DEFAULT_VOICE
    out = pathlib.Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    chunks = chunk_text(source)
    parts: list[pathlib.Path] = []

    try:
        for index, chunk in enumerate(chunks):
            part = out.with_name(f".{out.stem}_part{index}.mp3")
            # Track the part before synthesis: a chunk that dies mid-write
            # must still be cleaned up (zero-byte part files, 2026-12-09).
            parts.append(part)
            _speak(chunk, voice, part)

        mp3_path = out if out.suffix.lower() == ".mp3" else out.with_suffix(".mp3")
        if len(parts) == 1:
            os.replace(parts[0], mp3_path)
        else:
            mp3_tmp = _tmp_sibling(mp3_path)
            with open(mp3_tmp, "wb") as combined:
                for part in parts:
                    combined.write(part.read_bytes())
            os.replace(mp3_tmp, mp3_path)
            for part in parts:
                part.unlink(missing_ok=True)

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            _log_once(
                "no_ffmpeg",
                "ffmpeg not found; keeping MP3 audio at %s",
                mp3_path,
            )
            return str(mp3_path)

        final = (
            out
            if out.suffix.lower() in (".ogg", ".opus")
            else out.with_suffix(".ogg")
        )
        # ffmpeg and the concat write to a tmp sibling: a process killed
        # mid-encode would otherwise leave a half-written file at the final
        # name that the resume check treats as finished audio.
        final_tmp = _tmp_sibling(final)
        try:
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(mp3_path),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "32k",
                    "-application",
                    "voip",
                    str(final_tmp),
                ],
                check=True,
                capture_output=True,
                timeout=FFMPEG_TIMEOUT,  # run() kills ffmpeg on expiry
            )
            os.replace(final_tmp, final)
        except Exception as exc:
            # A partial file would be reused as finished audio by the next run.
            final_tmp.unlink(missing_ok=True)
            if final != mp3_path:
                final.unlink(missing_ok=True)
            _log_once(
                f"ffmpeg_error:{type(exc).__name__}",
                "ffmpeg conversion failed; keeping MP3: %s",
                exc,
            )
            return str(mp3_path)

        if mp3_path != final:
            mp3_path.unlink(missing_ok=True)
        return str(final)
    except Exception as exc:
        for part in parts:
            part.unlink(missing_ok=True)
        for path in (out, out.with_suffix(".mp3"), out.with_suffix(".ogg")):
            _tmp_sibling(path).unlink(missing_ok=True)
        _log_once(
            f"tts_error:{type(exc).__name__}", "text-to-speech failed: %s", exc
        )
        return None
