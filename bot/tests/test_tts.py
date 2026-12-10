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


def test_failed_chunk_part_file_is_cleaned_up(monkeypatch, tmp_path):
    """A chunk that fails mid-write must not leak its part file.

    Source of the zero-byte ``.mp3`` part files seen 2026-12-09: the part was
    only appended to ``parts`` after a successful ``_speak``.
    """
    class MidWriteFailure:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            pathlib.Path(path).write_bytes(b"ID3-par")  # partial write
            raise RuntimeError("connection reset mid-stream")

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=MidWriteFailure))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)

    assert tts.synthesize("Olá mundo.", tmp_path / "x.mp3") is None

    leftovers = [p.name for p in tmp_path.iterdir() if "_part" in p.name]
    assert leftovers == []


def test_ffmpeg_writes_tmp_sibling_then_replaces(monkeypatch, tmp_path, fake_ffmpeg):
    """ffmpeg must never write the final name.

    A process killed mid-encode would leave a half-written ``.ogg`` that the
    ``_non_empty_file`` resume check treats as finished audio.
    """
    FakeCommunicate.calls = []
    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    out = tmp_path / "7_full.ogg"

    result = tts.synthesize("Olá mundo.", out)

    assert result == str(out)
    output_arg = pathlib.Path(fake_ffmpeg[0][-1])
    assert output_arg != out
    assert output_arg.parent == out.parent
    assert output_arg.suffix == out.suffix
    assert ".tmp" in output_arg.stem
    assert out.exists()
    assert not output_arg.exists()
    assert [p.name for p in tmp_path.iterdir() if ".tmp" in p.name] == []


def test_concat_failure_leaves_no_final_mp3(monkeypatch, tmp_path):
    """A failure mid-concat must not leave a half-written final file."""
    class Ok:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            pathlib.Path(path).write_bytes(b"ID3-fake-mp3")

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=Ok))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    real_read_bytes = pathlib.Path.read_bytes

    def read_bytes_except_second_part(self):
        if "_part1" in self.name:
            raise OSError("disk error mid-concat")
        return real_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes_except_second_part)
    out = tmp_path / "x.mp3"
    text = "Uma frase curta sobre a comunidade. " * 300  # more than one chunk

    assert tts.synthesize(text, out) is None

    assert not out.exists()
    leftovers = [
        p.name for p in tmp_path.iterdir() if "_part" in p.name or ".tmp" in p.name
    ]
    assert leftovers == []


def test_speak_retries_one_failed_chunk(monkeypatch, tmp_path):
    """One transient chunk failure is retried instead of losing the article."""
    attempts = []

    class FlakyOnce:
        def __init__(self, text, voice, **kwargs):
            pass

        async def save(self, path):
            attempts.append(path)
            if len(attempts) == 1:
                raise RuntimeError("transient blip")
            pathlib.Path(path).write_bytes(b"ID3-fake-mp3")

    monkeypatch.setattr(tts, "edge_tts", SimpleNamespace(Communicate=FlakyOnce))
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    monkeypatch.setattr(tts, "CHUNK_RETRY_BACKOFF", 0, raising=False)

    result = tts.synthesize("Olá mundo.", tmp_path / "x.mp3")

    assert result is not None
    assert len(attempts) == 2
