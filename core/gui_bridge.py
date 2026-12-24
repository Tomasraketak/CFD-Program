"""Lets another process drive a running desktop window.

The MCP server is a separate process from the GUI. They talk through files in
the data directory: the server drops a command, the window picks it up on a
timer and writes the reply. No network port is opened, so nothing outside
this user account can reach the window.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from core.platform_env import data_root

BRIDGE_DIRECTORY = "gui_bridge"
HEARTBEAT_FILE = "heartbeat.json"

# A window busy for longer than this without beating is taken as gone.
HEARTBEAT_STALE_S = 10.0


def bridge_directory(root: Path | str | None = None) -> Path:
    base = Path(root) if root is not None else data_root()
    return base / BRIDGE_DIRECTORY


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write atomically, so the reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, default=str), encoding="utf-8")
    temporary.replace(path)


def gui_is_running(root: Path | str | None = None) -> bool:
    """Whether a window has reported in recently."""
    try:
        beat = json.loads(
            (bridge_directory(root) / HEARTBEAT_FILE).read_text(encoding="utf-8")
        )
        return time.time() - float(beat["time"]) < HEARTBEAT_STALE_S
    except (OSError, ValueError, KeyError, TypeError):
        return False


def send_command(
    action: str,
    arguments: dict[str, Any] | None = None,
    root: Path | str | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Hand a command to the window and wait for its reply."""
    base = bridge_directory(root)
    command_id = f"{time.time_ns():020d}-{uuid.uuid4().hex[:6]}"
    command = base / "commands" / f"{command_id}.json"
    reply = base / "replies" / f"{command_id}.json"
    write_json(command, {"action": action, "arguments": arguments or {}})

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if reply.is_file():
            try:
                payload = json.loads(reply.read_text(encoding="utf-8"))
            finally:
                reply.unlink(missing_ok=True)
            return payload
        time.sleep(0.1)

    # Withdrawn, so a command nobody waits for is not carried out later.
    command.unlink(missing_ok=True)
    return {"ok": False, "error": "the window did not answer; it may be busy or closed"}
