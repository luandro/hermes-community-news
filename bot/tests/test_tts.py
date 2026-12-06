"""TTS: mocked edge-tts + ffmpeg, chunking and graceful failures."""

from __future__ import annotations

import pathlib
from types import SimpleNamespace

import pytest

from lib import tts


class FakeCommunicate:
    calls = []

    def __init__(self, text, voice, **kwargs):
        self.text = text
        self.voice = voice
        FakeCommunicate.calls.append((text, voice))

    async def save(self, path):
        pathlib.Path(path).write_bytes(b"ID3-fake-mp3")


@pytest.fixture
def fake_ffmpeg(monkeypatch, tmp_path):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        # The final argument is always the output file; create it so the caller
        # can verify the returned path.
        pathlib.Path(command[-1]).write_bytes(b"OggS-fake")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    return commands


def test_synthesize_short_text_writes_ogg_via_ffmpeg(monkeypatch, tmp_path, fake_ffmpeg):
    FakeCommunicate.calls = []
    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    out = tmp_path / "5_full.ogg"

    result = tts.synthesize("Olá, comunidade. Tudo bem?", out)

    assert result == str(out)
    assert out.exists()
    assert len(FakeCommunicate.calls) == 1
    assert FakeCommunicate.calls[0][1] == "pt-BR-FranciscaNeural"
    command = fake_ffmpeg[0]
    assert "libopus" in command
    assert "32k" in command
    assert "voip" in command


def test_synthesize_chunks_long_text(monkeypatch, tmp_path, fake_ffmpeg):
    FakeCommunicate.calls = []
    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    text = "Uma frase curta sobre a comunidade. " * 300

    result = tts.synthesize(text, tmp_path / "9_full.ogg")

    assert result
    assert len(FakeCommunicate.calls) > 1
    assert all(len(call[0]) <= tts.CHUNK_CHARS + 20 for call in FakeCommunicate.calls)


def test_synthesize_keeps_mp3_when_ffmpeg_is_missing(monkeypatch, tmp_path):
    FakeCommunicate.calls = []
    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)

    result = tts.synthesize("Olá mundo.", tmp_path / "3_summary.ogg")

    assert result is not None
    assert result.endswith(".mp3")
    assert pathlib.Path(result).exists()


def test_synthesize_returns_none_when_edge_tts_fails(monkeypatch, tmp_path):
    class Broken:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            raise RuntimeError("service unavailable")

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=Broken))

    assert tts.synthesize("Olá mundo.", tmp_path / "x.ogg") is None


def test_synthesize_empty_text_returns_none(tmp_path):
    assert tts.synthesize("   ", tmp_path / "x.ogg") is None


def test_summarize_audio_text_truncates_on_a_sentence_boundary():
    text = ("Uma frase com tamanho razoável. " * 200).strip()

    result = tts.summarize_audio_text(text, limit=300)

    assert len(result) <= 300
    assert result.endswith(".")
