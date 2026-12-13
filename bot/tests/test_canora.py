"""Canora engine: faked kokoro/torch/soundfile, layout, failure modes."""

from __future__ import annotations

import contextlib
import os
import pathlib
import sys
import types
from types import SimpleNamespace

import pytest

from lib import canora
from lib.util import runtime_root


# A stand-in for the canora repo's g2p_pt.py: returns the LIST phoneme form
# (the real module returns either, the engine must join lists itself).
G2P_SOURCE = '''
CALLS = []


class PortugueseG2P:
    def __init__(self):
        CALLS.append("init")

    def __call__(self, text):
        CALLS.append(text)
        return (["k", "a", "d", "a"], None)
'''


# A g2p whose PortugueseG2P() init fails -- the "espeak is broken" shape.
# Each init attempt appends a line to the file named by G2P_INIT_MARKER so
# the test can count build attempts.
G2P_BROKEN_SOURCE = '''
import os


class PortugueseG2P:
    def __init__(self):
        with open(os.environ["G2P_INIT_MARKER"], "a") as fh:
            fh.write("init\\n")
        raise RuntimeError("espeak-ng is broken")
'''


# A g2p that maps every non-space character to one vocab phoneme symbol, so
# phoneme length == text length and the chunk math is directly observable.
G2P_CHAR_SOURCE = '''
CALLS = []


class PortugueseG2P:
    def __init__(self):
        pass

    def __call__(self, text):
        CALLS.append(text)
        return ("".join(" " if ch == " " else "k" for ch in text), None)
'''


class FakeTensor:
    """Just enough tensor: ``.shape[0]`` and row indexing."""

    def __init__(self, rows=8):
        self._rows = rows

    @property
    def shape(self):
        return (self._rows,)

    def __getitem__(self, index):
        return ("style-row", index)


class FakeKModel:
    instances = []
    calls = []

    def __init__(self, repo_id=None, config=None, model=None):
        self.args = (repo_id, config, model)
        FakeKModel.instances.append(self)

    def eval(self):
        return self

    def __call__(self, phonemes, style_row, speed):
        FakeKModel.calls.append((phonemes, style_row, speed))
        return [0.1, 0.2, 0.3, 0.4]


class ContextCapKModel:
    """Mirrors kokoro's KModel (kokoro/model.py): ``context_length`` comes
    from ``plbert.max_position_embeddings`` in the model's config.json and
    ``__call__`` asserts ``len(input_ids) + 2 <= context_length``."""

    instances = []
    calls = []

    def __init__(self, repo_id=None, config=None, model=None):
        import json

        with open(config) as fh:
            cfg = json.load(fh)
        self.context_length = cfg.get("plbert", {}).get(
            "max_position_embeddings", 512
        )
        ContextCapKModel.instances.append(self)

    def eval(self):
        return self

    def __call__(self, phonemes, style_row, speed):
        ContextCapKModel.calls.append(phonemes)
        assert len(phonemes) + 2 <= self.context_length, (
            f"len(input_ids)+2 = {len(phonemes) + 2} > context_length "
            f"{self.context_length}"
        )
        return [0.1, 0.2, 0.3, 0.4]


@pytest.fixture(autouse=True)
def _clean_engine_state():
    """Engine singleton and the espeak env export never leak between tests."""
    canora.reset()
    saved_espeak = os.environ.get(canora.ESPEAK_ENV)
    yield
    canora.reset()
    if saved_espeak is None:
        os.environ.pop(canora.ESPEAK_ENV, None)
    else:
        os.environ[canora.ESPEAK_ENV] = saved_espeak


@pytest.fixture
def model_dir(tmp_path):
    """A complete fake model layout: config, weights, voices, g2p."""
    directory = tmp_path / "canora"
    (directory / "voices").mkdir(parents=True)
    (directory / "config.json").write_text(
        '{"plbert": {"max_position_embeddings": 512}}'
    )
    (directory / "canora-portuguese.pth").write_bytes(b"weights")
    for name in canora.VOICES:
        (directory / "voices" / f"{name}.pt").write_bytes(b"voice")
    (directory / "g2p_pt.py").write_text(G2P_SOURCE)
    return directory


@pytest.fixture
def espeak(tmp_path):
    wrapper = tmp_path / "espeak-ng-wrapper.sh"
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    wrapper.chmod(0o755)
    return wrapper


@pytest.fixture
def fake_deps(monkeypatch):
    """kokoro/torch/soundfile stand-ins installed into ``sys.modules``."""
    FakeKModel.instances = []
    FakeKModel.calls = []
    sf_writes = []
    torch_loads = []

    kokoro = types.ModuleType("kokoro")
    kokoro.KModel = FakeKModel

    torch = types.ModuleType("torch")

    def fake_load(path, weights_only=True):
        torch_loads.append((str(path), weights_only))
        return FakeTensor()

    torch.load = fake_load

    @contextlib.contextmanager
    def fake_no_grad():
        yield

    torch.no_grad = fake_no_grad

    soundfile = types.ModuleType("soundfile")

    def fake_write(path, data, samplerate, **kwargs):
        sf_writes.append((str(path), data, samplerate))
        pathlib.Path(path).write_bytes(b"RIFF-fake-wav")

    soundfile.write = fake_write

    numpy = types.ModuleType("numpy")

    class _FakeArray(list):
        def reshape(self, *_args, **_kwargs):
            return self

    def fake_concat(arrays):
        merged = _FakeArray()
        for array in arrays:
            merged.extend(array)
        return merged

    numpy.asarray = lambda audio, dtype=None: _FakeArray(audio)
    numpy.concatenate = fake_concat

    for name, module in (
        ("kokoro", kokoro),
        ("torch", torch),
        ("soundfile", soundfile),
        ("numpy", numpy),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return SimpleNamespace(sf_writes=sf_writes, torch_loads=torch_loads)


def _usable(model_dir, espeak, monkeypatch):
    monkeypatch.setenv(canora.MODEL_DIR_ENV, str(model_dir))
    monkeypatch.setenv(canora.ESPEAK_ENV, str(espeak))


def _no_wrapper(monkeypatch, tmp_path):
    """Point the wrapper lookup at an empty tree (isolates from a repo that
    already ran scripts/setup_canora.sh)."""
    monkeypatch.setattr(
        canora, "default_espeak_wrapper", lambda: tmp_path / "nowhere" / "wrapper.sh"
    )


def _executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


# --- espeak resolution: env var, then PATH, then the repo wrapper ------------


def test_resolve_espeak_env_wins_over_which_and_wrapper(
    tmp_path, espeak, monkeypatch
):
    system = _executable(tmp_path / "system-espeak-ng")
    monkeypatch.setenv(canora.ESPEAK_ENV, str(espeak))
    monkeypatch.setattr(canora.shutil, "which", lambda name: str(system))

    assert canora.resolve_espeak() == str(espeak)


def test_resolve_espeak_which_wins_over_wrapper(tmp_path, espeak, monkeypatch):
    system = _executable(tmp_path / "system-espeak-ng")
    monkeypatch.delenv(canora.ESPEAK_ENV, raising=False)
    monkeypatch.setattr(canora.shutil, "which", lambda name: str(system))
    monkeypatch.setattr(
        canora,
        "default_espeak_wrapper",
        lambda: _executable(tmp_path / "data" / "espeak-ng" / "wrapper.sh"),
    )

    assert canora.resolve_espeak() == str(system)


def test_resolve_espeak_falls_back_to_repo_wrapper(tmp_path, monkeypatch):
    # Nothing exports ESPEAK_NG_BIN in prod cron and no system espeak-ng
    # exists: the setup script's wrapper under data/espeak-ng must be found.
    monkeypatch.delenv(canora.ESPEAK_ENV, raising=False)
    monkeypatch.setattr(canora.shutil, "which", lambda name: None)
    wrapper = _executable(
        tmp_path / "data" / "espeak-ng" / "espeak-ng-wrapper.sh"
    )
    monkeypatch.setattr(canora, "default_espeak_wrapper", lambda: wrapper)

    assert canora.resolve_espeak() == str(wrapper)


def test_resolve_espeak_wrapper_must_be_executable(tmp_path, monkeypatch):
    monkeypatch.delenv(canora.ESPEAK_ENV, raising=False)
    monkeypatch.setattr(canora.shutil, "which", lambda name: None)
    dead = tmp_path / "data" / "espeak-ng" / "espeak-ng-wrapper.sh"
    dead.parent.mkdir(parents=True)
    dead.write_text("#!/bin/sh\nexit 0\n")  # present but not executable
    monkeypatch.setattr(canora, "default_espeak_wrapper", lambda: dead)

    with pytest.raises(canora.CanoraUnavailable):
        canora.resolve_espeak()


# --- model dir resolution ---------------------------------------------------


def test_model_dir_env_overrides_default(monkeypatch, tmp_path):
    monkeypatch.setenv(canora.MODEL_DIR_ENV, str(tmp_path / "elsewhere"))

    assert canora.resolve_model_dir() == tmp_path / "elsewhere"


def test_model_dir_defaults_to_runtime_data(monkeypatch):
    monkeypatch.delenv(canora.MODEL_DIR_ENV, raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    assert canora.resolve_model_dir() == runtime_root() / "data" / "models" / "canora"


# --- synthesis through the faked engine -------------------------------------


def test_synthesize_writes_24k_mono_wav(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    _usable(model_dir, espeak, monkeypatch)
    requested = tmp_path / "audio" / "turn00.ogg"

    result = canora.CanoraTTS().synthesize("Olá comunidade!", "beatriz", requested)

    # The WAV keeps a .wav name even when handed an .ogg path (soundfile
    # picks the container from the extension; concat expects WAV).
    assert result == str(tmp_path / "audio" / "turn00.wav")
    assert (tmp_path / "audio" / "turn00.wav").read_bytes() == b"RIFF-fake-wav"
    assert len(fake_deps.sf_writes) == 1
    path, data, samplerate = fake_deps.sf_writes[0]
    assert samplerate == 24000
    # flat mono samples (plain floats: the fake numpy does no float32 math)
    assert list(data) == [0.1, 0.2, 0.3, 0.4]

    # The model loads with the repo recipe: config + weights from the dir.
    assert len(FakeKModel.instances) == 1
    assert FakeKModel.instances[0].args == (
        canora.REPO_ID,
        str(model_dir / "config.json"),
        str(model_dir / "canora-portuguese.pth"),
    )
    # Phonemes are joined from the g2p list; the style row is picked by
    # phoneme length; speed 1.0.
    assert FakeKModel.calls == [("k a d a", ("style-row", 6), 1.0)]


def test_synthesize_maps_each_voice_file(tmp_path, model_dir, espeak, fake_deps, monkeypatch):
    _usable(model_dir, espeak, monkeypatch)

    canora.CanoraTTS().synthesize("olá", "rafael", tmp_path / "t.wav")

    loaded = {path: weights_only for path, weights_only in fake_deps.torch_loads}
    assert set(loaded) == {
        str(model_dir / "voices" / f"{name}.pt") for name in canora.VOICES
    }
    assert all(loaded.values())  # weights_only tensors, per the QA recipe


def test_engine_loads_once_per_process(tmp_path, model_dir, espeak, fake_deps, monkeypatch):
    _usable(model_dir, espeak, monkeypatch)

    canora.CanoraTTS().synthesize("a", "beatriz", tmp_path / "t1.wav")
    canora.CanoraTTS().synthesize("b", "rafael", tmp_path / "t2.wav")

    assert len(FakeKModel.instances) == 1  # module-level singleton


def test_synthesize_empty_text_raises_unavailable(tmp_path, monkeypatch):
    monkeypatch.delenv(canora.MODEL_DIR_ENV, raising=False)

    with pytest.raises(canora.CanoraUnavailable):
        canora.CanoraTTS().synthesize("   ", "beatriz", tmp_path / "t.wav")


def test_synthesize_unknown_voice_raises_unavailable(tmp_path):
    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "joana", tmp_path / "t.wav")

    assert "joana" in str(excinfo.value)


# --- CanoraUnavailable cases --------------------------------------------------


def test_missing_model_dir_raises_unavailable(tmp_path, monkeypatch, espeak):
    monkeypatch.setenv(canora.MODEL_DIR_ENV, str(tmp_path / "nope"))
    monkeypatch.setenv(canora.ESPEAK_ENV, str(espeak))

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "setup_canora" in str(excinfo.value)


def test_missing_voice_file_raises_unavailable(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    (model_dir / "voices" / "rafael.pt").unlink()
    _usable(model_dir, espeak, monkeypatch)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "rafael.pt" in str(excinfo.value)


def test_missing_torch_raises_unavailable(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    _usable(model_dir, espeak, monkeypatch)
    # None in sys.modules makes ``import torch`` fail deterministically,
    # whatever the real venv has installed.
    monkeypatch.setitem(sys.modules, "torch", None)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "torch" in str(excinfo.value)


def test_missing_kokoro_raises_unavailable(
    tmp_path, model_dir, espeak, monkeypatch, fake_deps
):
    _usable(model_dir, espeak, monkeypatch)
    monkeypatch.setitem(sys.modules, "kokoro", None)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "kokoro" in str(excinfo.value)


def test_missing_espeak_raises_unavailable(
    tmp_path, model_dir, fake_deps, monkeypatch
):
    monkeypatch.setenv(canora.MODEL_DIR_ENV, str(model_dir))
    monkeypatch.delenv(canora.ESPEAK_ENV, raising=False)
    monkeypatch.setattr(canora.shutil, "which", lambda name: None)
    _no_wrapper(monkeypatch, tmp_path)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "espeak" in str(excinfo.value)


def test_bogus_espeak_env_raises_unavailable(
    tmp_path, model_dir, fake_deps, monkeypatch
):
    monkeypatch.setenv(canora.MODEL_DIR_ENV, str(model_dir))
    monkeypatch.setenv(canora.ESPEAK_ENV, str(tmp_path / "not-there"))
    monkeypatch.setattr(canora.shutil, "which", lambda name: None)
    _no_wrapper(monkeypatch, tmp_path)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "ESPEAK_NG_BIN" in str(excinfo.value)


def test_model_failure_is_wrapped_unavailable(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    _usable(model_dir, espeak, monkeypatch)

    class ExplodingModel:
        def __init__(self, **kwargs):
            pass

        def eval(self):
            return self

        def __call__(self, phonemes, style_row, speed):
            raise RuntimeError("inference blew up")

    monkeypatch.setitem(
        sys.modules, "kokoro", types.SimpleNamespace(KModel=ExplodingModel)
    )

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")

    assert "inference blew up" in str(excinfo.value)


def test_broken_g2p_caches_failure_without_loading_weights(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    """Broken g2p: weights never load, and the failure is cached.

    Two turns with a build that fails at g2p init: kokoro's 327MB .pth must
    never load (g2p loads first), and the second turn must re-raise from the
    engine cache instead of rebuilding (exactly one g2p init).
    """
    (model_dir / "g2p_pt.py").write_text(G2P_BROKEN_SOURCE)
    marker = tmp_path / "g2p-inits.txt"
    monkeypatch.setenv("G2P_INIT_MARKER", str(marker))
    _usable(model_dir, espeak, monkeypatch)

    for _ in range(2):
        with pytest.raises(canora.CanoraUnavailable) as excinfo:
            canora.CanoraTTS().synthesize("olá", "beatriz", tmp_path / "t.wav")
        assert "espeak-ng is broken" in str(excinfo.value)

    assert len(FakeKModel.instances) == 0  # g2p loads before the .pth/KModel
    assert fake_deps.torch_loads == []  # voice tensors never load either
    assert marker.read_text().count("init") == 1  # failure cached, one build


# --- over-limit turns split at sentence breaks (kokoro context cap) ----------


def _three_sentence_text(per_sentence=200):
    """Three sentences of ``per_sentence`` chars, space-separated."""
    sentence = "a" * (per_sentence - 1) + "."
    return " ".join([sentence] * 3)


def test_over_limit_turn_splits_at_sentences(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    # kokoro asserts len(input_ids)+2 <= 512; a 600-char turn phonemizes to
    # ~602 symbols -> the turn must split at sentence ends into <=510-symbol
    # chunks instead of silently falling back to edge-tts mid-podcast.
    (model_dir / "g2p_pt.py").write_text(G2P_CHAR_SOURCE)
    (model_dir / "config.json").write_text(
        '{"plbert": {"max_position_embeddings": 512}}'
    )
    ContextCapKModel.instances = []
    ContextCapKModel.calls = []
    monkeypatch.setitem(
        sys.modules, "kokoro", types.SimpleNamespace(KModel=ContextCapKModel)
    )
    _usable(model_dir, espeak, monkeypatch)

    result = canora.CanoraTTS().synthesize(
        _three_sentence_text(), "beatriz", tmp_path / "turn00.ogg"
    )

    # Multiple model calls, every one inside the 510-symbol budget
    # (a violation raises AssertionError inside the fake -> CanoraUnavailable).
    lengths = [len(phonemes) for phonemes in ContextCapKModel.calls]
    assert lengths == [401, 200]  # sentence 1+2 packed, sentence 3 alone
    # One output file, both chunks' audio concatenated in order.
    assert result == str(tmp_path / "turn00.wav")
    assert (tmp_path / "turn00.wav").read_bytes() == b"RIFF-fake-wav"
    assert len(fake_deps.sf_writes) == 1
    path, data, samplerate = fake_deps.sf_writes[0]
    assert samplerate == 24000
    assert list(data) == [0.1, 0.2, 0.3, 0.4] * 2


def test_chunk_budget_comes_from_model_config_not_hardcoded(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    # Same text, tighter cap in config.json (300): the chunker must follow
    # the config value, not a hardcoded 512.
    (model_dir / "g2p_pt.py").write_text(G2P_CHAR_SOURCE)
    (model_dir / "config.json").write_text(
        '{"plbert": {"max_position_embeddings": 300}}'
    )
    ContextCapKModel.instances = []
    ContextCapKModel.calls = []
    monkeypatch.setitem(
        sys.modules, "kokoro", types.SimpleNamespace(KModel=ContextCapKModel)
    )
    _usable(model_dir, espeak, monkeypatch)

    canora.CanoraTTS().synthesize(_three_sentence_text(), "rafael", tmp_path / "t.wav")

    lengths = [len(phonemes) for phonemes in ContextCapKModel.calls]
    assert lengths == [200, 200, 200]  # budget 298: no packing possible


def test_oversized_single_sentence_falls_back(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    # One sentence longer than the whole context: nothing to split at, so the
    # turn falls back to edge-tts (CanoraUnavailable), model never called.
    (model_dir / "g2p_pt.py").write_text(G2P_CHAR_SOURCE)
    ContextCapKModel.instances = []
    ContextCapKModel.calls = []
    monkeypatch.setitem(
        sys.modules, "kokoro", types.SimpleNamespace(KModel=ContextCapKModel)
    )
    _usable(model_dir, espeak, monkeypatch)

    with pytest.raises(canora.CanoraUnavailable) as excinfo:
        canora.CanoraTTS().synthesize("b" * 600, "beatriz", tmp_path / "t.wav")

    assert "context" in str(excinfo.value)
    assert ContextCapKModel.calls == []


def test_short_turn_stays_one_chunk(
    tmp_path, model_dir, espeak, fake_deps, monkeypatch
):
    (model_dir / "g2p_pt.py").write_text(G2P_CHAR_SOURCE)
    ContextCapKModel.instances = []
    ContextCapKModel.calls = []
    monkeypatch.setitem(
        sys.modules, "kokoro", types.SimpleNamespace(KModel=ContextCapKModel)
    )
    _usable(model_dir, espeak, monkeypatch)

    canora.CanoraTTS().synthesize("olá comunidade!", "beatriz", tmp_path / "t.wav")

    assert len(ContextCapKModel.calls) == 1  # under budget: untouched path
