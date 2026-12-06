"""Runtime data lives under HERMES_HOME when set, else inside the repo.

Paths are module constants, so each case imports them in a fresh interpreter.
"""

import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

PROBE = """
import json
from bin import purge
from lib import accessibility, config, db, state, tts
print(json.dumps({
    "db": str(db.default_path()),
    "state": str(state.state_dir()),
    "tts_audio": str(tts.AUDIO_DIR),
    "accessibility_audio": str(accessibility.AUDIO_DIR),
    "purge_audio": str(purge.DEFAULT_DIRS["audio"]),
    "purge_raw": str(purge.DEFAULT_DIRS["raw"]),
    "purge_text": str(purge.DEFAULT_DIRS["text"]),
    "sources": str(config.DEFAULT_SOURCES),
    "themes": str(config.DEFAULT_THEMES),
}))
"""


def _paths(**env):
    clean = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HERMES_HOME", "CN_DB_PATH", "CN_STATE_DIR")
    }
    done = subprocess.run(
        [sys.executable, "-c", PROBE],
        cwd=ROOT,
        env={**clean, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


def _expected(base):
    audio = str(base / "data" / "audio")
    return {
        "db": str(base / "db" / "news.sqlite"),
        "state": str(base / "state"),
        "tts_audio": audio,
        "accessibility_audio": audio,
        "purge_audio": audio,
        "purge_raw": str(base / "data" / "raw"),
        "purge_text": str(base / "data" / "text"),
        "sources": str(ROOT / "config" / "sources.yaml"),
        "themes": str(ROOT / "config" / "themes.yaml"),
    }


@pytest.mark.parametrize("env", [{}, {"HERMES_HOME": ""}], ids=["unset", "empty"])
def test_runtime_paths_default_to_repo(env):
    assert _paths(**env) == _expected(ROOT)


def test_runtime_paths_follow_hermes_home_but_config_stays(tmp_path):
    assert _paths(HERMES_HOME=str(tmp_path)) == _expected(tmp_path)


def test_explicit_overrides_beat_hermes_home(tmp_path):
    got = _paths(
        HERMES_HOME=str(tmp_path / "home"),
        CN_DB_PATH=str(tmp_path / "x.sqlite"),
        CN_STATE_DIR=str(tmp_path / "s"),
    )
    assert got["db"] == str(tmp_path / "x.sqlite")
    assert got["state"] == str(tmp_path / "s")
