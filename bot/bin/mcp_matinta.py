#!/usr/bin/env python3
"""Stdio MCP server exposing exactly one tool: ``send_full_news``.

The agent gets no shell: the tool runs ``bin/send_full_news.py`` with an argv
list, passing the headline through a temp file.  Every call is appended to
``state/dm_audit.log``.

Register as: ``.venv/bin/python bin/mcp_matinta.py``
"""

from __future__ import annotations

import os
import sys

if __name__ == "__main__" and os.environ.get("PYTHONPATH"):
    # A host's PYTHONPATH can shadow the venv with another Python's packages.
    del os.environ["PYTHONPATH"]
    os.execv(sys.executable, [sys.executable, *sys.argv])

import json  # noqa: E402
import pathlib  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import dm, state  # noqa: E402
from lib.util import iso_utc  # noqa: E402

PYTHON = ROOT / ".venv" / "bin" / "python"
SCRIPT = ROOT / "bin" / "send_full_news.py"
AUDIT_FILE = "dm_audit.log"
SCRIPT_TIMEOUT = 600
STATUSES = {"delivered", "not_ready", "not_found", "quota"}
REFUSED_EXIT = 5
NOTICES = {
    "delivered": "",
    "not_ready": dm.NOT_READY,
    "not_found": dm.NOT_FOUND,
    "quota": "Limite diário de envios atingido; tente novamente amanhã.",
    "refused": "Envio recusado: só é possível enviar para um chat privado.",
    "error": "Falha ao enviar a notícia; o envio pode estar incompleto.",
}


def _run_script(title: str, chat_id: int) -> tuple[str, list[str]]:
    """Run the CLI once; returns ``(status, message_ids)``."""
    fd, name = tempfile.mkstemp(prefix="matinta-title-", suffix=".txt")
    path = pathlib.Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as handle:
            handle.write(title)
        done = subprocess.run(
            [str(PYTHON), str(SCRIPT), "--title-file", name, "--chat", str(chat_id)],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,  # stdin carries the MCP protocol
            timeout=SCRIPT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"send_full_news failed: {type(exc).__name__}", file=sys.stderr)
        return "error", []
    finally:
        path.unlink(missing_ok=True)

    for line in done.stdout.splitlines():
        if line.startswith("status="):
            status, _, ids = line[len("status="):].partition(" ids=")
            if status in STATUSES:
                return status, [item for item in ids.strip().split(",") if item]
    # The script's stderr goes to the server log, never back to the agent.
    print(done.stderr, file=sys.stderr)
    return ("refused" if done.returncode == REFUSED_EXIT else "error"), []


def _audit(chat_id: int, title: str, status: str) -> None:
    # json.dumps escapes newlines and tabs, so a title cannot forge a line.
    line = (
        f"{iso_utc()}\tchat={chat_id}\t"
        f"title={json.dumps(title[:80])}\tstatus={status}\n"
    )
    try:
        path = state.state_dir() / AUDIT_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError as exc:
        # Raising here would invite a retry of a message that was already sent.
        print(f"audit write failed: {exc}", file=sys.stderr)


def send_full_news(title: str, chat_id: int) -> dict:
    """Send one full news item (text and audio) to a private Telegram chat.

    ``title`` is the headline as the person wrote or forwarded it; ``chat_id``
    is the requester's private chat id.  Returns ``status`` (delivered,
    not_ready, not_found, quota, refused or error), the sent message ``ids``
    and a ``notice`` in Portuguese.
    """
    status, ids = "error", []
    try:
        status, ids = _run_script(title, chat_id)
    finally:
        _audit(chat_id, title, status)
    return {"status": status, "ids": ids, "notice": NOTICES[status]}


def main() -> None:
    # Imported here so the tool function can be tested without the MCP stack.
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("matinta")
    server.tool()(send_full_news)
    server.run("stdio")


if __name__ == "__main__":
    main()
