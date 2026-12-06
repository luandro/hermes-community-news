"""Wall-clock limit for blocking calls.

httpx timeouts apply to each connect/read/write, so a server that trickles
bytes can keep one request open forever.
"""

from __future__ import annotations

import threading
from typing import Any, Callable


def call_with_deadline(function: Callable[[], Any], seconds: float) -> Any:
    """Return ``function()``, raising ``TimeoutError`` after ``seconds``.

    The abandoned call stays on a daemon thread, which never blocks exit.
    """
    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["value"] = function()
        except BaseException as exc:  # re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise TimeoutError(f"no complete response within {seconds:g}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]
