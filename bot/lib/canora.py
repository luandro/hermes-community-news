"""Canora Portuguese TTS engine (weekly-v2 phase 2b).

Wraps the ``empiriolabsai/canora-portuguese`` kokoro checkpoint: phonemes
come from the repo's own ``g2p_pt.PortugueseG2P``, style vectors from
``voices/*.pt`` tensors, and every turn is written as a 24 kHz mono WAV.

Everything heavy (kokoro, torch, soundfile) is imported lazily and every
failure mode -- missing dependency, missing model file, missing espeak-ng
-- raises :class:`CanoraUnavailable`, so :mod:`lib.tts` can fall back to
edge-tts for that turn.  ``scripts/setup_canora.sh`` prepares the layout:

* ``CN_CANORA_MODEL_DIR`` (default ``<repo>/data/models/canora``):
  ``config.json``, ``canora-portuguese.pth``, ``voices/*.pt``, ``g2p_pt.py``
* ``ESPEAK_NG_BIN``: an espeak-ng binary or the wrapper script the setup
  writes to ``data/espeak-ng/espeak-ng-wrapper.sh``
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
from typing import Any

MODEL_DIR_ENV = "CN_CANORA_MODEL_DIR"
ESPEAK_ENV = "ESPEAK_NG_BIN"  # also read by the g2p/espeak chain
ESPEAK_WRAPPER_NAME = "espeak-ng-wrapper.sh"  # written by scripts/setup_canora.sh
REPO_ID = "empiriolabsai/canora-portuguese"
CONFIG_NAME = "config.json"
WEIGHTS_NAME = "canora-portuguese.pth"
G2P_NAME = "g2p_pt.py"
VOICES_DIRNAME = "voices"
SAMPLE_RATE = 24000
SPEED = 1.0
SETUP_HINT = "run scripts/setup_canora.sh"
# Maintainer-approved voices: beatriz = Matinta, rafael = Zé.
VOICES = ("beatriz", "rafael")

# kokoro's KModel asserts ``len(input_ids)+2 <= self.context_length`` where
# ``context_length`` is ``plbert.max_position_embeddings`` taken from the
# model's own config.json (kokoro/model.py builds AlbertConfig(**plbert) and
# reads the field off it). Token probe against the real checkpoint:
#   $ python3 -c "import json; print(json.load(open(
#       'data/models/canora/config.json'))['plbert']['max_position_embeddings'])"
#   512
# So the limit is config-driven, never hardcoded; 512 below is only the
# transformers AlbertConfig default for a config that omits the field.
FALLBACK_CONTEXT_LENGTH = 512

# Sentence ends for the chunker: split on whitespace right after a period,
# question mark, exclamation or ellipsis mark.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])\s+")


class CanoraUnavailable(RuntimeError):
    """The Canora engine cannot run here (deps, model files, or espeak)."""


def default_model_dir() -> pathlib.Path:
    # Repo-relative (the bot runs from the repo checkout via the profile
    # symlink); scripts/setup_canora.sh downloads to this same location.
    return pathlib.Path(__file__).resolve().parent.parent / "data" / "models" / "canora"


def resolve_model_dir() -> pathlib.Path:
    """``CN_CANORA_MODEL_DIR`` overrides the ``data/models/canora`` default."""
    override = os.environ.get(MODEL_DIR_ENV, "").strip()
    return pathlib.Path(override) if override else default_model_dir()


# One engine (KModel + voices + g2p) per model dir per process; a failed
# build is stored as the CanoraUnavailable it raised, so later turns re-raise
# without touching torch or the weights again.
_engines: dict[str, Any] = {}


def reset() -> None:
    """Drop cached engines (test hook; the model reloads on next use)."""
    _engines.clear()


def _require_file(path: pathlib.Path, what: str) -> None:
    if not path.is_file():
        raise CanoraUnavailable(f"{what} missing at {path}; {SETUP_HINT}")


def default_espeak_wrapper() -> pathlib.Path:
    """The wrapper ``scripts/setup_canora.sh`` writes to ``<repo>/data/espeak-ng``.

    Repo-relative on purpose: unlike the model dir this is NOT affected by
    ``CN_CANORA_MODEL_DIR`` (the setup script always puts the wrapper in the
    checkout's ``data/``).
    """
    return (
        pathlib.Path(__file__).resolve().parent.parent
        / "data"
        / "espeak-ng"
        / ESPEAK_WRAPPER_NAME
    )


def resolve_espeak() -> str:
    """Locate espeak-ng.

    Precedence (prod cron exports nothing, so the last step is the one that
    actually fires there): ``ESPEAK_NG_BIN`` when it is a real executable;
    else an ``espeak-ng`` on PATH; else the wrapper script that
    ``scripts/setup_canora.sh`` writes to ``data/espeak-ng``.
    """
    candidate = os.environ.get(ESPEAK_ENV, "").strip()
    if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    found = shutil.which("espeak-ng")
    if found:
        return found
    wrapper = default_espeak_wrapper()
    if wrapper.is_file() and os.access(wrapper, os.X_OK):
        return str(wrapper)
    if candidate:
        raise CanoraUnavailable(
            f"ESPEAK_NG_BIN={candidate!r} is not an executable file; {SETUP_HINT}"
        )
    raise CanoraUnavailable(f"espeak-ng not found; set ESPEAK_NG_BIN or {SETUP_HINT}")


def _import_dep(name: str) -> Any:
    try:
        module = __import__(name)
    except Exception as exc:  # ImportError, but a broken install can raise more
        raise CanoraUnavailable(f"{name} is not installed: {exc}") from exc
    return module


def _context_limit(config_path: pathlib.Path) -> int:
    """kokoro's per-call phoneme budget base: ``plbert.max_position_embeddings``.

    Read from the model's config.json (the same file kokoro's KModel reads);
    a config without the field gets the transformers AlbertConfig default.
    """
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        limit = int(raw["plbert"]["max_position_embeddings"])
    except (OSError, ValueError, KeyError, TypeError):
        return FALLBACK_CONTEXT_LENGTH
    return limit if limit > 2 else FALLBACK_CONTEXT_LENGTH


def _phoneme_chunks(source: str, g2p: Any, budget: int) -> list[str]:
    """Phonemize ``source`` sentence by sentence and pack into ``budget`` chunks.

    The TEXT is split at sentence punctuation before g2p (each chunk
    phonemizes as whole sentences, keeping per-sentence prosody), and
    consecutive sentences are packed while the joined phoneme string fits.
    ``len(chunk)`` is the token count kokoro will see: its input_ids carry
    one id per vocab symbol, space is a vocab symbol, and the g2p output
    contains only vocab symbols -- so a chunk of at most ``budget`` symbols
    satisfies ``len(input_ids) + 2 <= context_length``.
    """
    chunks: list[str] = []
    for part in _SENTENCE_SPLIT.split(source):
        sentence = part.strip()
        if not sentence:
            continue
        phonemes, _langs = g2p(sentence)
        piece = phonemes if isinstance(phonemes, str) else " ".join(phonemes)
        piece = piece.strip()
        if not piece:
            continue
        if len(piece) > budget:
            raise CanoraUnavailable(
                f"a single sentence needs {len(piece)} phoneme symbols, over "
                f"kokoro's context limit of {budget + 2} (from the model's "
                f"config.json); the turn falls back to edge-tts"
            )
        if chunks and len(chunks[-1]) + 1 + len(piece) <= budget:
            chunks[-1] = f"{chunks[-1]} {piece}"
        else:
            chunks.append(piece)
    if not chunks:
        raise CanoraUnavailable("text produced no phonemes")
    return chunks


def _load_g2p(model_dir: pathlib.Path) -> Any:
    source = model_dir / G2P_NAME
    _require_file(source, "g2p module")
    spec = importlib.util.spec_from_file_location("canora_g2p_pt", source)
    if spec is None or spec.loader is None:  # pragma: no cover - pathological
        raise CanoraUnavailable(f"cannot import g2p module from {source}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise CanoraUnavailable(f"g2p_pt failed to import: {exc}") from exc
    factory = getattr(module, "PortugueseG2P", None)
    if factory is None:
        raise CanoraUnavailable(f"{source} does not define PortugueseG2P")
    try:
        return factory()
    except Exception as exc:
        raise CanoraUnavailable(f"PortugueseG2P() failed to init: {exc}") from exc


def _build_engine(model_dir: pathlib.Path) -> dict[str, Any]:
    config = model_dir / CONFIG_NAME
    weights = model_dir / WEIGHTS_NAME
    _require_file(config, "model config")
    _require_file(weights, "model weights")
    voices_dir = model_dir / VOICES_DIRNAME
    if not voices_dir.is_dir():
        raise CanoraUnavailable(f"voices directory missing at {voices_dir}; {SETUP_HINT}")

    # espeak before any heavy import: it is the cheapest failure to check and
    # the g2p chain needs it (the env is what the wrapper-based setup exports).
    binary = resolve_espeak()
    os.environ[ESPEAK_ENV] = binary

    # g2p next, still before the heavy imports and the 327MB .pth: when
    # espeak is broken the build must die before any weight is read.
    g2p = _load_g2p(model_dir)

    kokoro = _import_dep("kokoro")
    torch = _import_dep("torch")
    numpy = _import_dep("numpy")
    soundfile = _import_dep("soundfile")

    voices: dict[str, Any] = {}
    for name in VOICES:
        voice_file = voices_dir / f"{name}.pt"
        _require_file(voice_file, f"voice {name}")
        try:
            voices[name] = torch.load(voice_file, weights_only=True)
        except Exception as exc:
            raise CanoraUnavailable(f"voice {name} failed to load: {exc}") from exc

    try:
        model = kokoro.KModel(
            repo_id=REPO_ID, config=str(config), model=str(weights)
        ).eval()
    except Exception as exc:
        raise CanoraUnavailable(f"canora model failed to load: {exc}") from exc

    return {
        "model": model,
        "voices": voices,
        "g2p": g2p,
        "context_limit": _context_limit(config),
        "torch": torch,
        "numpy": numpy,
        "soundfile": soundfile,
    }


def _engine_for(model_dir: pathlib.Path) -> dict[str, Any]:
    key = str(model_dir)
    engine = _engines.get(key)
    if isinstance(engine, CanoraUnavailable):
        # Cached build failure: re-raise instantly instead of re-importing
        # torch and re-reading the 327MB weights on every failing turn.
        raise engine
    if engine is None:
        try:
            engine = _build_engine(model_dir)
        except CanoraUnavailable as exc:
            _engines[key] = exc
            raise
        _engines[key] = engine
    return engine


class CanoraTTS:
    """Canora Portuguese TTS backed by a shared, lazily built engine."""

    def __init__(self, model_dir: str | os.PathLike[str] | None = None):
        self.model_dir = pathlib.Path(model_dir) if model_dir else resolve_model_dir()

    def synthesize(
        self, text: str, voice: str, path: str | os.PathLike[str]
    ) -> str:
        """Synthesize ``text`` with ``voice`` to a 24 kHz mono WAV.

        The output always carries a ``.wav`` name (soundfile picks the
        container from the extension, and the concat stage expects WAV even
        when the caller hands us an ``.ogg`` turn name); returns the path
        written.  Every failure raises :class:`CanoraUnavailable`.
        """
        source = str(text or "").strip()
        if not source:
            raise CanoraUnavailable("empty text")
        if voice not in VOICES:
            raise CanoraUnavailable(
                f"unknown canora voice {voice!r}; expected one of {VOICES}"
            )
        out = pathlib.Path(path)
        if out.suffix.lower() != ".wav":
            out = out.with_suffix(".wav")

        engine = _engine_for(self.model_dir)
        try:
            # Sentence-level chunks so no model call exceeds kokoro's
            # context (its assert would otherwise surface as a wrapped
            # CanoraUnavailable and silently switch the turn to edge-tts).
            chunks = _phoneme_chunks(
                source, engine["g2p"], engine["context_limit"] - 2
            )
            style = engine["voices"][voice]
            audios = []
            with engine["torch"].no_grad():
                for chunk in chunks:
                    index = min(len(chunk) - 1, style.shape[0] - 1)
                    audio = engine["model"](chunk, style[index], SPEED)
                    audios.append(
                        engine["numpy"].asarray(audio, dtype="float32").reshape(-1)
                    )
            data = engine["numpy"].concatenate(audios)
            out.parent.mkdir(parents=True, exist_ok=True)
            engine["soundfile"].write(str(out), data, SAMPLE_RATE)
        except CanoraUnavailable:
            raise
        except Exception as exc:
            raise CanoraUnavailable(f"canora synthesis failed: {exc}") from exc
        return str(out)
