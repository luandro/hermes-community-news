"""Small JSON state files shared by the interaction scripts."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import pathlib
import tempfile
import time
from datetime import datetime, timezone

from .util import runtime_root

log = logging.getLogger("state")

DEFAULT_STATE_DIR = runtime_root() / "state"
OFFSET_FILE = "reactions_offset"
QUOTA_FILE = "dm_quota.json"
DM_DAILY_LIMIT = 20
DM_GLOBAL_DAILY_LIMIT = 300
GLOBAL_QUOTA_KEY = "_global"


def state_dir(path: str | os.PathLike[str] | None = None) -> pathlib.Path:
    """Resolve the state directory, honouring ``CN_STATE_DIR``."""
    if path is not None:
        return pathlib.Path(path)
    override = os.environ.get("CN_STATE_DIR")
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_STATE_DIR


@contextlib.contextmanager
def _locked(path: pathlib.Path):
    """Hold an exclusive lock on ``path``'s sidecar lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{path}.lock", "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


# --- synthesis lock (moved here from accessibility; shared by the podcast) ---

MAX_LOCK_WAIT_SECONDS = 120
LOCK_RETRY_DELAY = 0.5


@contextlib.contextmanager
def synthesis_lock(
    lock_wait: int | None = None,
    *,
    max_wait: int | None = None,
    retry_delay: float | None = None,
):
    """Serialise TTS writes: chunked synthesis uses shared temp filenames.

    Yields ``True`` when the exclusive lock was acquired.  While another
    process holds it, acquisition is retried every ``retry_delay`` seconds
    (default ``LOCK_RETRY_DELAY``) for up to ``lock_wait`` seconds (``0``
    means a single non-blocking attempt; the default wait is ``max_wait``
    or ``MAX_LOCK_WAIT_SECONDS``); on timeout this yields ``False`` so the
    caller skips the audio for this run instead of blocking (the daily post
    calls inline and must not starve).
    """
    wait_limit = (
        lock_wait
        if lock_wait is not None
        else (max_wait if max_wait is not None else MAX_LOCK_WAIT_SECONDS)
    )
    delay = LOCK_RETRY_DELAY if retry_delay is None else retry_delay
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".accessibility.lock"
    acquired = False
    with lock_path.open("w") as handle:
        deadline = time.monotonic() + wait_limit
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    log.warning(
                        "synthesis lock still held after %ds; skipping audio "
                        "this run",
                        wait_limit,
                    )
                    break
                time.sleep(delay)
        try:
            yield acquired
        finally:
            if acquired:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _atomic_write(path: pathlib.Path, text: str) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(temp, path)
    finally:
        pathlib.Path(temp).unlink(missing_ok=True)


def read_offset(directory: str | os.PathLike[str] | None = None) -> int:
    path = state_dir(directory) / OFFSET_FILE
    try:
        return int(path.read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


def write_offset(
    value: int, directory: str | os.PathLike[str] | None = None
) -> None:
    path = state_dir(directory) / OFFSET_FILE
    with _locked(path):
        _atomic_write(path, f"{int(value)}\n")


def next_offset(current: int, updates: list[dict]) -> int:
    """Advance the offset past every update in ``updates``."""
    highest = int(current)
    for update in updates:
        try:
            highest = max(highest, int(update["update_id"]) + 1)
        except (KeyError, TypeError, ValueError):
            continue
    return highest


def _quota_path(directory: str | os.PathLike[str] | None) -> pathlib.Path:
    return state_dir(directory) / QUOTA_FILE


def _load_quota(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def bump_quota(
    chat_id: str | int,
    day: str | None = None,
    directory: str | os.PathLike[str] | None = None,
    limit: int = DM_DAILY_LIMIT,
    global_limit: int = DM_GLOBAL_DAILY_LIMIT,
) -> bool:
    """Consume one reply slot for ``chat_id`` on ``day`` (default: UTC today).

    The global cap (all chats) is checked before the per-chat one.  Returns
    ``False`` when either is already reached (and bumps neither counter).
    """
    day = day or datetime.now(timezone.utc).date().isoformat()
    path = _quota_path(directory)
    with _locked(path):
        data = _load_quota(path)
        total = data.get(GLOBAL_QUOTA_KEY)
        if not isinstance(total, dict) or total.get("date") != day:
            total = {"date": day, "count": 0}
        if int(total.get("count") or 0) >= global_limit:
            return False
        key = str(chat_id)
        entry = data.get(key)
        if not isinstance(entry, dict) or entry.get("date") != day:
            entry = {"date": day, "count": 0}
        count = int(entry.get("count") or 0)
        if count >= limit:
            return False
        entry["count"] = count + 1
        data[key] = entry
        total["count"] = int(total.get("count") or 0) + 1
        data[GLOBAL_QUOTA_KEY] = total
        _atomic_write(path, json.dumps(data))
    return True
