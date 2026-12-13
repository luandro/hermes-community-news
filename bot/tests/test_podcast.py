"""Weekly podcast: script validation, synthesis budget, concat, claims."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import pathlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from bin import post_weekly
from lib import canora, podcast, state, telegram, tts
from lib.util import iso_utc


def _item(item_id, title, summary):
    return {
        "id": item_id,
        "title_pt": title,
        "summary_pt": summary,
        "source_name": "Fonte A",
    }


def _items(count=3):
    return [
        _item(
            100 + index,
            f"Título {index}",
            f"A prefeitura de Manaus anunciou {index * 10} milhões de reais "
            f"para obras na região. As obras começam no mês que vem. "
            f"Uma terceira frase extra. E uma quarta frase.",
        )
        for index in range(1, count + 1)
    ]


def _llm_text(number, length=300):
    """Grounded, in-bounds segment text: numbers/names come from the summary."""
    text = (
        f"Olha que notícia boa! A prefeitura de Manaus anunciou um "
        f"investimento de {number} milhões de reais para a região, e as obras "
        f"devem começar já no mês que vem."
    )
    pad = (
        " a comunidade acompanha cada etapa com interesse e espera muita "
        "geração de emprego na região"
    )
    while len(text) < length:
        text += pad
    return text[:length]


def _llm_segments(items):
    return [
        {
            "id": item["id"],
            "speaker": "matinta" if index % 2 == 0 else "ze",
            "text": _llm_text((index + 1) * 10),
        }
        for index, item in enumerate(items)
    ]


def _fake_llm(segments):
    def llm_chat(messages, schema):
        return {"segments": [dict(segment) for segment in segments]}

    return llm_chat


def _broken_llm(messages, schema):
    raise RuntimeError("llm down")


def _item_turns(turns):
    head, tail = len(podcast.INTRO_TURNS), len(podcast.OUTRO_TURNS)
    return turns[head : len(turns) - tail]


# --- script validation ----------------------------------------------------


def test_build_script_uses_valid_llm_segments():
    items = _items(3)
    segments = _llm_segments(items)

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    assert len(turns) == 2 + 3 + 2
    assert turns[:2] == list(podcast.INTRO_TURNS)
    assert turns[-2:] == list(podcast.OUTRO_TURNS)
    assert _item_turns(turns) == [
        (segment["speaker"], segment["text"]) for segment in segments
    ]
    assert {speaker for speaker, _text in turns} == {"matinta", "ze"}


def test_build_script_bad_id_falls_back_to_template():
    items = _items(2)
    segments = [
        {"id": 999, "speaker": "matinta", "text": _llm_text(10)},
        {"id": items[1]["id"], "speaker": "ze", "text": _llm_text(20)},
    ]

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    first, second = _item_turns(turns)
    assert first[1].startswith("Notícia 1. Título 1.")
    assert second == (segments[1]["speaker"], segments[1]["text"])


def test_build_script_duplicate_id_keeps_first_occurrence_only():
    items = _items(2)
    segments = [
        {"id": items[0]["id"], "speaker": "matinta", "text": _llm_text(10)},
        {"id": items[0]["id"], "speaker": "ze", "text": _llm_text(20)},
    ]

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    first, second = _item_turns(turns)
    assert first == (segments[0]["speaker"], segments[0]["text"])
    assert second[1].startswith("Notícia 2. Título 2.")


def test_build_script_ungrounded_name_or_number_falls_back():
    items = _items(1)
    ungrounded_name = _llm_text(10) + " O prefeito de Xenoblavia confirmou."
    ungrounded_number = _llm_text(10).replace("10 milhões", "999 milhões")

    for bad_text in (ungrounded_name, ungrounded_number):
        segments = [{"id": items[0]["id"], "speaker": "ze", "text": bad_text}]
        turns = podcast.build_dialogue_script(items, _fake_llm(segments))
        assert _item_turns(turns)[0][1].startswith("Notícia 1. Título 1.")


# --- grounding: whole words, not substrings -------------------------------


def test_grounded_number_requires_whole_word_match():
    # "1" is a substring of "2021" but not a word in the summary.
    assert not podcast.grounded("Chegaram 1 caminhão de ajuda", "Em 2021 a região recebeu obras.")
    # The full number, as a word, is grounded.
    assert podcast.grounded("Em 2021 veio ajuda", "Em 2021 a região recebeu obras.")


def test_grounded_name_requires_whole_word_match():
    # "Ana" is a substring of "Santana" but not a name in the summary.
    assert not podcast.grounded("A Ana cantou ontem", "O show de Santana foi ótimo.")
    # Whole-word names (accent-insensitive) are grounded.
    assert podcast.grounded("Conversamos com Ana Paula", "ana paula visitou a comunidade")


def test_build_script_substring_number_is_not_grounded():
    """A segment citing ``1`` against a summary that only contains ``2021``
    must fall back to the template, not leak an invented number.  The only
    grounding check-token in the segment is the ``1`` itself."""
    items = [
        _item(
            1,
            "Verba antiga",
            "O fundo foi criado em 2021 e seguiu sem repasses por anos.",
        )
    ]
    segment_text = (
        "olha só que notícia importante para a nossa comunidade nesta "
        "semana: o fundo criado para a região repassou 1 milhão de reais "
        "em novas obras e a previsão é de que os trabalhos comecem já no "
        "mês que vem, com muita gente local empregada e acompanhando cada "
        "etapa de perto, além de fiscalização conjunta e prestação de "
        "contas aberta para todo mundo que quiser participar"
    )
    assert 250 <= len(segment_text) <= 600
    segments = [{"id": 1, "speaker": "ze", "text": segment_text}]

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    assert _item_turns(turns)[0][1].startswith("Notícia 1. Verba antiga.")


@pytest.mark.parametrize("length, kept", [(249, False), (250, True), (601, False)])
def test_build_script_length_bounds(length, kept):
    items = _items(1)
    segments = [
        {"id": items[0]["id"], "speaker": "matinta", "text": _llm_text(10, length)}
    ]
    assert len(segments[0]["text"]) == length

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    text = _item_turns(turns)[0][1]
    assert text.startswith("Olha que notícia") if kept else text.startswith("Notícia 1.")


def test_build_script_invalid_speaker_falls_back():
    items = _items(1)
    segments = [{"id": items[0]["id"], "speaker": "locutor", "text": _llm_text(10)}]

    turns = podcast.build_dialogue_script(items, _fake_llm(segments))

    speaker, text = _item_turns(turns)[0]
    assert speaker in podcast.SPEAKERS
    assert text.startswith("Notícia 1. Título 1.")


def test_build_script_llm_failure_uses_all_templates():
    items = _items(3)

    turns = podcast.build_dialogue_script(items, _broken_llm)

    item_turns = _item_turns(turns)
    assert len(item_turns) == 3
    assert all(text.startswith(f"Notícia {index}. Título {index}.")
               for index, (_speaker, text) in enumerate(item_turns, start=1))
    assert turns[0] == podcast.INTRO_TURNS[0]
    assert turns[-1] == podcast.OUTRO_TURNS[-1]


def test_template_segment_uses_two_first_sentences():
    item = _item(7, "Ponte nova", "Primeira frase. Segunda frase. Terceira frase.")

    _speaker, text = podcast.template_segment(item, 3)

    assert text == "Notícia 3. Ponte nova. Primeira frase. Segunda frase."


def test_template_speakers_alternate():
    items = _items(3)

    turns = podcast.build_dialogue_script(items, _broken_llm)

    speakers = [speaker for speaker, _text in _item_turns(turns)]
    assert speakers == ["matinta", "ze", "matinta"]


# --- tts: per-turn engine seam and dialogue concat -------------------------


def test_synthesize_turn_voice_per_speaker_and_env_override(monkeypatch, tmp_path):
    seen = []

    def fake_synthesize(text, path, voice=None):
        seen.append(voice)
        pathlib.Path(path).write_bytes(b"x")
        return str(path)

    monkeypatch.setenv("CN_WEEKLY_ENGINE", "edge")  # the edge voice map under test
    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    tts._synthesize_turn("matinta", "olá", tmp_path / "a.ogg")
    tts._synthesize_turn("ze", "olá", tmp_path / "b.ogg")
    assert seen == ["pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"]

    monkeypatch.setenv("CN_WEEKLY_VOICE_ZE", "pt-BR-OtherNeural")
    tts._synthesize_turn("ze", "olá", tmp_path / "c.ogg")
    assert seen[-1] == "pt-BR-OtherNeural"


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    recorded = SimpleNamespace(commands=[], listings=[])

    def fake_run(command, **kwargs):
        recorded.commands.append(command)
        if "concat" in command:
            listing = pathlib.Path(command[command.index("-i") + 1])
            recorded.listings.append(listing.read_text())
        pathlib.Path(command[-1]).write_bytes(b"OggS-fake")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(tts.subprocess, "run", fake_run)
    return recorded


def _listing_files(listing):
    return [line.split("'", 2)[1] for line in listing.splitlines()]


def _fake_turn_synth(fail=None):
    """A _synthesize_turn fake that writes real part files; ``fail`` picks."""
    calls = []

    def synth(speaker, text, path):
        calls.append((speaker, text))
        if fail and fail(speaker, text):
            return None
        pathlib.Path(path).write_bytes(b"OggSturn")
        return str(path)

    return synth, calls


def test_dialogue_synthesize_concat_with_gaps_and_codec(monkeypatch, tmp_path, fake_ffmpeg):
    _synth, calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize(
        [("matinta", "a"), ("ze", "b"), ("matinta", "c")], out
    )

    assert final == str(out)
    assert flags == [True, True, True]
    assert out.read_bytes() == b"OggS-fake"
    # gap wav, one normalization per turn, then the concat encode
    commands = fake_ffmpeg.commands
    silence, normalize, concat = commands[0], commands[1:-1], commands[-1]
    assert len(normalize) == 3
    assert any("anullsrc" in arg for arg in silence) and "0.7" in silence
    assert "pcm_s16le" in silence  # the gap is a WAV like the normalized turns
    for command in normalize:
        assert command[command.index("-ar") + 1] == "24000"
        assert command[command.index("-ac") + 1] == "1"
        assert "pcm_s16le" in command
    assert "libopus" in concat and "32k" in concat and "voip" in concat
    assert "-ac" in concat and "1" in concat  # mono
    files = _listing_files(fake_ffmpeg.listings[0])
    assert len(files) == 5  # 3 turns + 2 gaps
    assert all(name.endswith(".wav") for name in files)  # uniform intermediates
    assert files[0].endswith("_turn00.norm.wav") and files[2].endswith("_turn01.norm.wav")
    assert files[1].endswith("_gap.wav") and files[3].endswith("_gap.wav")
    assert list(tmp_path.glob(".*")) == []  # parts, gap and listing cleaned up


def test_dialogue_synthesize_drops_failed_turn(monkeypatch, tmp_path, fake_ffmpeg):
    _synth, _calls = _fake_turn_synth(fail=lambda speaker, text: text == "b")
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize(
        [("matinta", "a"), ("ze", "b"), ("matinta", "c")], out
    )

    assert final == str(out)
    assert flags == [True, False, True]
    files = _listing_files(fake_ffmpeg.listings[0])
    assert len(files) == 3  # 2 turns + 1 gap: the failed turn never concat'd
    assert not any(name.endswith("_turn01.norm.wav") for name in files)


def test_dialogue_synthesize_without_ffmpeg_concats_mp3(monkeypatch, tmp_path):
    _synth, _calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize([("matinta", "a"), ("ze", "b")], out)

    assert final == str(tmp_path / "weekly-2026-W50.mp3")
    assert flags == [True, True]
    merged = tmp_path / "weekly-2026-W50.mp3"
    assert merged.read_bytes() == b"OggSturnOggSturn"
    assert list(tmp_path.glob(".*")) == []


def test_dialogue_synthesize_all_turns_fail(monkeypatch, tmp_path, fake_ffmpeg):
    _synth, _calls = _fake_turn_synth(fail=lambda speaker, text: True)
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize([("matinta", "a"), ("ze", "b")], out)

    assert final is None
    assert flags == [False, False]
    assert not out.exists()
    assert fake_ffmpeg.commands == []


# --- phase 2b: engine selection, fallback, uniform concat input ---------------


def test_synthesize_turn_uses_canora_engine_by_default(monkeypatch, tmp_path):
    calls = []

    class FakeCanora:
        def synthesize(self, text, voice, path):
            calls.append((text, voice, str(path)))
            out = pathlib.Path(path).with_suffix(".wav")
            out.write_bytes(b"RIFF-fake")
            return str(out)

    edge_calls = []

    def edge_synthesize(text, path, voice=None):  # pragma: no cover - must not run
        edge_calls.append(voice)
        return str(path)

    monkeypatch.delenv("CN_WEEKLY_ENGINE", raising=False)
    monkeypatch.setattr(canora, "CanoraTTS", FakeCanora)
    monkeypatch.setattr(tts, "synthesize", edge_synthesize)

    result_m = tts._synthesize_turn("matinta", "olá", tmp_path / "t0.ogg")
    result_z = tts._synthesize_turn("ze", "oi", tmp_path / "t1.ogg")

    assert [call[:2] for call in calls] == [("olá", "beatriz"), ("oi", "rafael")]
    assert result_m == str(tmp_path / "t0.wav")
    assert result_z == str(tmp_path / "t1.wav")
    assert edge_calls == []


def test_synthesize_turn_edge_engine_via_env(monkeypatch, tmp_path):
    class NoCanora:  # pragma: no cover - must not be touched
        def __init__(self):
            raise AssertionError("canora must not load with CN_WEEKLY_ENGINE=edge")

    seen = []

    def fake_synthesize(text, path, voice=None):
        seen.append(voice)
        pathlib.Path(path).write_bytes(b"x")
        return str(path)

    monkeypatch.setenv("CN_WEEKLY_ENGINE", "edge")
    monkeypatch.setattr(canora, "CanoraTTS", NoCanora)
    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    tts._synthesize_turn("matinta", "olá", tmp_path / "a.ogg")
    tts._synthesize_turn("ze", "olá", tmp_path / "b.ogg")

    assert seen == ["pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"]


def test_synthesize_turn_unknown_engine_warns_once_and_uses_edge(
    monkeypatch, tmp_path, caplog
):
    class NoCanora:  # pragma: no cover - must not be touched
        def __init__(self):
            raise AssertionError("canora must not load with an unknown engine")

    seen = []

    def fake_synthesize(text, path, voice=None):
        seen.append(voice)
        pathlib.Path(path).write_bytes(b"x")
        return str(path)

    tts.reset_log_once()
    monkeypatch.setenv("CN_WEEKLY_ENGINE", "midnight")
    monkeypatch.setattr(canora, "CanoraTTS", NoCanora)
    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    with caplog.at_level(logging.WARNING, logger="tts"):
        tts._synthesize_turn("matinta", "olá", tmp_path / "a.ogg")
        tts._synthesize_turn("ze", "oi", tmp_path / "b.ogg")

    assert seen == ["pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"]
    warned = [r for r in caplog.records if "CN_WEEKLY_ENGINE" in r.message]
    assert len(warned) == 1  # once, not once per turn
    assert "midnight" in warned[0].message


def test_synthesize_turn_canora_unavailable_falls_back_to_edge(
    monkeypatch, tmp_path, caplog
):
    class Unavailable:
        def synthesize(self, text, voice, path):
            raise canora.CanoraUnavailable("kokoro is not installed")

    seen = []

    def fake_synthesize(text, path, voice=None):
        seen.append(voice)
        pathlib.Path(path).write_bytes(b"x")
        return str(path)

    tts.reset_log_once()
    monkeypatch.delenv("CN_WEEKLY_ENGINE", raising=False)
    monkeypatch.setattr(canora, "CanoraTTS", Unavailable)
    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    with caplog.at_level(logging.WARNING, logger="tts"):
        result = tts._synthesize_turn("matinta", "olá", tmp_path / "a.ogg")
        tts._synthesize_turn("ze", "oi", tmp_path / "b.ogg")

    assert result == str(tmp_path / "a.ogg")
    assert seen == ["pt-BR-FranciscaNeural", "pt-BR-AntonioNeural"]
    warnings = [r for r in caplog.records if "Canora" in r.message]
    assert len(warnings) == 1  # one warning, not one per turn


def _mixed_turn_synth():
    """A turn synth that emits WAV for turn 0 (canora) and OGG for turn 1
    (edge-tts): exactly the mixed-format hazard the concat must survive."""
    calls = []

    def synth(speaker, text, path):
        calls.append((speaker, text))
        out = pathlib.Path(path)
        if text == "a":
            out = out.with_suffix(".wav")
        out.write_bytes(b"turn-bytes")
        return str(out)

    return synth, calls


def test_dialogue_concat_normalizes_mixed_turn_formats_to_wav(
    monkeypatch, tmp_path, fake_ffmpeg
):
    synth, _calls = _mixed_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", synth)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize([("matinta", "a"), ("ze", "b")], out)

    assert final == str(out)
    assert flags == [True, True]
    commands = fake_ffmpeg.commands
    normalize = commands[1:-1]
    assert len(normalize) == 2
    # Each turn -- whatever its source container -- becomes one 24 kHz mono
    # WAV before it reaches the concat demuxer.
    expected_inputs = (
        ".weekly-2026-W50_turn00.wav",  # canora turn
        ".weekly-2026-W50_turn01.ogg",  # edge-tts turn
    )
    for command, expected in zip(normalize, expected_inputs):
        assert command[command.index("-i") + 1].endswith(expected)
        assert command[-1].endswith(pathlib.Path(expected).stem + ".norm.wav")
        assert command[command.index("-ar") + 1] == "24000"
        assert command[command.index("-ac") + 1] == "1"
    files = _listing_files(fake_ffmpeg.listings[0])
    assert all(name.endswith(".wav") for name in files)
    assert [name.rsplit("_", 1)[-1] for name in files] == [
        "turn00.norm.wav",
        "gap.wav",
        "turn01.norm.wav",
    ]
    assert list(tmp_path.glob(".*")) == []  # parts, norms, gap, listing cleaned


def test_dialogue_without_ffmpeg_refuses_mixed_formats(monkeypatch, tmp_path):
    """No ffmpeg means no normalization: byte-concating a WAV with an OGG
    would produce garbage, so the dialogue must produce nothing instead."""
    synth, _calls = _mixed_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", synth)
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    out = tmp_path / "weekly-2026-W50.ogg"

    final, flags = tts.dialogue_synthesize([("matinta", "a"), ("ze", "b")], out)

    assert final is None
    assert flags == [True, True]
    assert not out.exists()
    assert not (tmp_path / "weekly-2026-W50.mp3").exists()
    assert list(tmp_path.glob(".*")) == []  # turn parts cleaned up too


def test_synthesize_podcast_skips_when_ffmpeg_missing(monkeypatch, tmp_path):
    """Without ffmpeg the concat lands as ``.mp3``: the podcast must be
    skipped, never promoted to the ``.ogg`` cache name (and never sent)."""
    _synth, _calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    out = tmp_path / "weekly-2026-W50.ogg"

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    assert path is None
    assert not out.exists()
    assert list(tmp_path.glob(".*")) == []  # the .pending.mp3 was discarded too


# --- podcast.synthesize_podcast: budget, lock, cache ------------------------


def test_synthesize_podcast_produces_and_caches(monkeypatch, tmp_path, fake_ffmpeg):
    _synth, calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    assert path == str(out)
    assert out.exists()
    assert len(calls) == 7  # 2 intro + 3 items + 2 outro
    assert {speaker for speaker, _text in calls} == {"matinta", "ze"}

    path_again = podcast.synthesize_podcast(
        _items(3), "2026-W50", tmp_path, llm_chat=_broken_llm
    )
    assert path_again == str(out)
    assert len(calls) == 7  # cache hit: no resynthesis


def test_synthesize_podcast_drops_failed_segment_under_budget(
    monkeypatch, tmp_path, fake_ffmpeg
):
    _synth, _calls = _fake_turn_synth(fail=lambda s, text: text.startswith("Notícia 5."))
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)

    path = podcast.synthesize_podcast(_items(10), "2026-W50", tmp_path, llm_chat=_broken_llm)

    # 1 of 10 item segments failed (10% <= 30%): the podcast still ships.
    assert path == str(tmp_path / "weekly-2026-W50.ogg")
    files = _listing_files(fake_ffmpeg.listings[0])
    assert len(files) == 25  # 13 surviving turns + 12 gaps
    assert not any(name.endswith("_turn06.norm.wav") for name in files)  # item 5 dropped


def test_synthesize_podcast_skips_when_over_30_percent_fail(
    monkeypatch, tmp_path, fake_ffmpeg
):
    _synth, _calls = _fake_turn_synth(fail=lambda s, text: text.startswith("Notícia 2."))
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"
    pending = tmp_path / ".weekly-2026-W50.pending.ogg"

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    # 1 of 3 item segments failed (33% > 30%): skip, and leave no cache.
    assert path is None
    assert not out.exists()
    assert not pending.exists()  # the rejected podcast is not left around either
    assert list(tmp_path.glob(".*")) == []  # no hidden temp of any kind survives


def test_over_budget_podcast_never_lands_on_the_cache_name(
    monkeypatch, tmp_path, fake_ffmpeg
):
    """A partial podcast must never be observable at ``weekly-<period>.ogg``.

    The concat writes to a hidden ``.pending`` sibling and only a podcast
    that passes the intro + 30% budget checks is promoted onto the cache
    name: a crash, kill or concurrent cache read between synthesis and the
    verdict must never see an over-budget file at ``weekly-<period>.ogg``.
    """
    _synth, _calls = _fake_turn_synth(fail=lambda s, text: text.startswith("Notícia 2."))
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    out = tmp_path / "weekly-2026-W50.ogg"
    pending = tmp_path / ".weekly-2026-W50.pending.ogg"

    real_dialogue = tts.dialogue_synthesize

    def spying_dialogue(turns, out_path):
        final, flags = real_dialogue(turns, out_path)
        # The instant synthesis returns -- before any budget verdict -- the
        # cache name must still be untouched.
        assert not out.exists(), "partial podcast visible at the cache name"
        return final, flags

    monkeypatch.setattr(tts, "dialogue_synthesize", spying_dialogue)

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    assert path is None
    assert not out.exists()
    assert not pending.exists()
    assert list(tmp_path.glob(".*")) == []


def test_synthesize_podcast_skips_when_intro_fails(monkeypatch, tmp_path, fake_ffmpeg):
    calls = []

    def synth(speaker, text, path):
        calls.append((speaker, text))
        if len(calls) == 1:  # the first intro turn
            return None
        pathlib.Path(path).write_bytes(b"OggSturn")
        return str(path)

    monkeypatch.setattr(tts, "_synthesize_turn", synth)
    out = tmp_path / "weekly-2026-W50.ogg"
    pending = tmp_path / ".weekly-2026-W50.pending.ogg"

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    assert path is None
    assert not out.exists()
    assert not pending.exists()
    assert list(tmp_path.glob(".*")) == []


def test_synthesize_podcast_lock_timeout_returns_none(monkeypatch, tmp_path):
    _synth, calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)

    @contextlib.contextmanager
    def locked_out():
        yield False

    monkeypatch.setattr(podcast, "_synthesis_lock", locked_out)

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=_broken_llm)

    assert path is None
    assert calls == []  # no TTS happened without the lock
    assert not (tmp_path / "weekly-2026-W50.ogg").exists()


def test_synthesize_podcast_cache_hit_skips_llm_and_synthesis(monkeypatch, tmp_path):
    out = tmp_path / "weekly-2026-W50.ogg"
    out.write_bytes(b"previous podcast")

    def no_llm(messages, schema):
        raise AssertionError("llm must not be called on a cache hit")

    _synth, calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)

    path = podcast.synthesize_podcast(_items(3), "2026-W50", tmp_path, llm_chat=no_llm)

    assert path == str(out)
    assert calls == []


# --- bin/post_weekly podcast step ------------------------------------------


def _processed(add_article, add_article_theme, source_id, theme_id, when, index):
    article_id = add_article(
        source_id,
        f"Item {index}",
        stage="processed",
        score=1.0 - index * 0.01,
        first_seen_at=when,
        title_pt=f"Título {index}",
        summary_pt=(
            f"A prefeitura de Manaus anunciou {index * 10} milhões de reais "
            f"para obras. As obras começam no mês que vem. Terceira frase."
        ),
    )
    add_article_theme(article_id, theme_id, 1.0)
    return article_id


def _podcast_env(conn, monkeypatch, add_source, add_theme):
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    monkeypatch.setenv("CN_DB_PATH", db_file)
    monkeypatch.setenv("CN_CHANNEL_ID", "-100123")
    monkeypatch.setenv("CN_WEEKLY_PHOTOS", "0")  # isolate the podcast step
    source = add_source(name="Fonte A")
    theme = add_theme("T1")
    when = iso_utc(datetime.now(timezone.utc) - timedelta(days=1))
    return source, theme, when


def _seed_items(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme, count=3):
    source, theme, when = _podcast_env(conn, monkeypatch, add_source, add_theme)
    for index in range(1, count + 1):
        _processed(add_article, add_article_theme, source, theme, when, index)
    return source, theme, when


def test_weekly_podcast_sends_voice_after_text(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)
    audio = tmp_path / "weekly-2026-W50.ogg"
    audio.write_bytes(b"OggSpodcast")

    synth_calls = []
    sends = []
    voice_kwargs = {}
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: synth_calls.append((len(items), period)) or str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: sends.append(("text", text)) or "500",
    )

    def fake_voice(chat_id, path, **kwargs):
        voice_kwargs.update(kwargs)
        sends.append(("voice", path))
        return "90"

    monkeypatch.setattr(post_weekly.telegram, "send_voice", fake_voice)

    assert post_weekly.main([]) == 0

    assert [kind for kind, _payload in sends] == ["text", "voice"]
    assert sends[1][1] == str(audio)
    assert voice_kwargs == {"retry": False}  # the podcast path never replays an upload
    assert len(synth_calls) == 1 and synth_calls[0][0] == 3  # all selected items
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    text_row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly'").fetchone()
    assert row["status"] == "sent"
    assert row["message_id"] == "90"
    assert row["period"] == text_row["period"]


def test_weekly_podcast_env_gate_off_disables_send(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")

    synth_calls = []
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: synth_calls.append(1) or str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_voice",
        lambda chat_id, path: synth_calls.append("sent") or "90",
    )

    for value in ("0", "false"):
        monkeypatch.setenv("CN_WEEKLY_PODCAST", value)
        assert post_weekly.main([]) == 0

    assert synth_calls == []
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM posts WHERE kind = 'weekly_audio'"
        ).fetchone()[0]
        == 0
    )


def test_weekly_podcast_min_items_skip(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path,
    capsys
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article,
                add_article_theme, count=2)
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")

    synth_calls = []
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: synth_calls.append(1) or str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_voice",
        lambda chat_id, path: synth_calls.append("sent") or "90",
    )

    assert post_weekly.main([]) == 0

    assert synth_calls == []
    assert "podcast" in capsys.readouterr().err
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM posts WHERE kind = 'weekly_audio'"
        ).fetchone()[0]
        == 0
    )


def test_weekly_podcast_skipped_when_recap_is_stale(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path,
    capsys
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")

    synth_calls = []
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: synth_calls.append(1) or str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_voice",
        lambda chat_id, path: synth_calls.append("sent") or "90",
    )

    monkeypatch.setenv("CN_WEEKLY_PODCAST", "0")
    assert post_weekly.main([]) == 0
    assert synth_calls == []

    stale = iso_utc(datetime.now(timezone.utc) - timedelta(hours=7))
    conn.execute("UPDATE posts SET sent_at = ? WHERE kind = 'weekly'", (stale,))
    conn.commit()
    monkeypatch.setenv("CN_WEEKLY_PODCAST", "1")

    assert post_weekly.main([]) == 0

    assert synth_calls == []
    assert "stale" in capsys.readouterr().err
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM posts WHERE kind = 'weekly_audio'"
        ).fetchone()[0]
        == 0
    )


def test_weekly_podcast_definite_failure_marks_failed_and_rerun_succeeds(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path,
    capsys
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")

    texts = []
    attempts = {"n": 0}

    def flaky_voice(chat_id, path, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise telegram.TelegramError("boom", status_code=400)
        return "94"

    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: texts.append(text) or "500",
    )
    monkeypatch.setattr(post_weekly.telegram, "send_voice", flaky_voice)

    assert post_weekly.main([]) == 0  # podcast failure is a warning, never exit 1
    assert "podcast failed: boom" in capsys.readouterr().err
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    assert row["status"] == "failed"

    # Rerun: text already claimed; the failed audio claim is reused and sent.
    assert post_weekly.main([]) == 0
    assert len(texts) == 1
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    assert row["status"] == "sent"
    assert row["message_id"] == "94"
    assert attempts["n"] == 2


def test_weekly_podcast_ambiguous_failure_closes_claim_and_rerun_sends_nothing(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, tmp_path,
    capsys
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)
    audio = tmp_path / "weekly.ogg"
    audio.write_bytes(b"OggS")

    attempts = {"n": 0}

    def ambiguous_voice(chat_id, path, **kwargs):
        attempts["n"] += 1
        cause = httpx.ReadTimeout("Read timed out")
        raise telegram.TelegramError(f"Telegram request failed: {cause}") from cause

    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: str(audio),
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )
    monkeypatch.setattr(post_weekly.telegram, "send_voice", ambiguous_voice)

    assert post_weekly.main([]) == 0
    assert "podcast failed" in capsys.readouterr().err
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    assert row["status"] == "sent"  # NOT failed: the upload may already be live
    assert row["message_id"] is None

    assert post_weekly.main([]) == 0  # rerun re-uploads nothing
    assert attempts["n"] == 1


def test_weekly_podcast_synthesis_none_marks_failed(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)

    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: None,
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )

    assert post_weekly.main([]) == 0
    assert "podcast" in capsys.readouterr().err
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    assert row["status"] == "failed"  # nothing was sent: a rerun may retry


def test_weekly_podcast_unexpected_error_marks_claim_failed(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch, capsys
):
    """A non-TelegramError escaping synthesize_podcast is a bug in this
    code, not transport ambiguity: the claim must close as ``failed`` so a
    same-week rerun retries (nothing was uploaded)."""
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)

    def exploding(items, period, out_dir):
        raise RuntimeError("unexpected synthesis crash")

    monkeypatch.setattr(post_weekly.podcast, "synthesize_podcast", exploding)
    monkeypatch.setattr(
        post_weekly.telegram, "send_message", lambda chat_id, text, parse_mode=None: "500"
    )

    assert post_weekly.main([]) == 0  # still a warning, never exit 1
    assert "podcast failed: unexpected synthesis crash" in capsys.readouterr().err
    row = conn.execute("SELECT * FROM posts WHERE kind = 'weekly_audio'").fetchone()
    assert row["status"] == "failed"


# --- shared synthesis lock (accessibility and the podcast serialize) -------


def test_podcast_skips_when_the_shared_lock_file_is_held(
    monkeypatch, tmp_path, fake_ffmpeg
):
    """The podcast contends on the real ``<state dir>/.accessibility.lock``.

    The lock is held through a real second file descriptor and the real
    ``_synthesis_lock`` stays in place (only its wait is bounded), so a skip
    here proves the podcast serializes on the very file the accessibility
    stage uses.  Releasing the lock lets the podcast synthesize normally.
    """
    state_dir = state.state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state, "MAX_LOCK_WAIT_SECONDS", 0)
    monkeypatch.setattr(state, "LOCK_RETRY_DELAY", 0)

    _synth, calls = _fake_turn_synth()
    monkeypatch.setattr(tts, "_synthesize_turn", _synth)
    audio_dir = tmp_path / "audio"

    blocker = (state_dir / ".accessibility.lock").open("w")
    try:
        fcntl.flock(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)

        assert (
            podcast.synthesize_podcast(
                _items(3), "2026-W50", audio_dir, llm_chat=_broken_llm
            )
            is None
        )
        assert calls == []  # no turn was synthesized while the lock was held
        assert not (audio_dir / "weekly-2026-W50.ogg").exists()
    finally:
        fcntl.flock(blocker, fcntl.LOCK_UN)
        blocker.close()

    # Same call with the lock free: the podcast synthesizes and caches.
    assert (
        podcast.synthesize_podcast(_items(3), "2026-W50", audio_dir, llm_chat=_broken_llm)
        == str(audio_dir / "weekly-2026-W50.ogg")
    )
    assert len(calls) == 7


def test_weekly_podcast_not_attempted_when_text_send_fails(
    conn, add_source, add_theme, add_article, add_article_theme, monkeypatch
):
    _seed_items(conn, monkeypatch, add_source, add_theme, add_article, add_article_theme)

    synth_calls = []
    monkeypatch.setattr(
        post_weekly.podcast, "synthesize_podcast",
        lambda items, period, out_dir: synth_calls.append(1) or "/tmp/x.ogg",
    )
    monkeypatch.setattr(
        post_weekly.telegram, "send_message",
        lambda chat_id, text, parse_mode=None: (
            (_ for _ in ()).throw(telegram.TelegramError("boom"))
        ),
    )

    assert post_weekly.main([]) == 1  # only a text-send failure is exit 1
    assert synth_calls == []
    assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
