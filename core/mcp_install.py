"""Register this installation with Claude Desktop and Claude Code.

Both start the server themselves, so all they need is the command: the
Python that runs this program now (which has its dependencies) and
``run_app.py --mcp``, both as absolute paths.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SERVER_KEY = "aerothermalstudio"
CONFIG_NAME = "claude_desktop_config.json"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def server_entry() -> dict[str, Any]:
    """The command an MCP client runs."""
    python = Path(sys.executable)
    # pythonw has no standard streams, which are the whole transport.
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    return {"command": str(python), "args": [str(PROJECT_ROOT / "run_app.py"), "--mcp"]}


def desktop_config_paths() -> list[Path]:
    """Every config file Claude Desktop on this machine may read."""
    home = Path.home()
    if sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        paths = [roaming / "Claude" / CONFIG_NAME]
        # The Microsoft Store package sees a private copy of AppData.
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        paths += [
            package / "LocalCache" / "Roaming" / "Claude" / CONFIG_NAME
            for package in (local / "Packages").glob("*Claude*")
        ]
        return paths
    if sys.platform == "darwin":
        return [home / "Library" / "Application Support" / "Claude" / CONFIG_NAME]
    return [home / ".config" / "Claude" / CONFIG_NAME]


def write_desktop_config(path: Path) -> str:
    """Add the server to one config file, keeping everything else in it.

    Raises
    ------
    ValueError
        When the file exists but cannot be understood. It is left untouched:
        overwriting it would delete the user's other connectors.
    """
    config: dict[str, Any] = {}
    original = ""
    if path.is_file():
        original = path.read_text(encoding="utf-8-sig")
        if original.strip():
            try:
                config = json.loads(original)
            except json.JSONDecodeError as error:
                raise ValueError(f"{path} is not valid JSON ({error})") from error
    if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
        raise ValueError(f"{path} does not have the expected structure")

    entry = server_entry()
    servers = config.setdefault("mcpServers", {})
    if servers.get(SERVER_KEY) == entry:
        return f"already connected: {path}"
    servers[SERVER_KEY] = entry

    path.parent.mkdir(parents=True, exist_ok=True)
    note = ""
    if original:
        backup = path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak")
        backup.write_text(original, encoding="utf-8")
        note = f" (previous file saved as {backup.name})"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return f"connected: {path}{note}"


def register_claude_code() -> str | None:
    """Add the server to Claude Code for this user, when it is installed."""
    claude = shutil.which("claude")
    if claude is None:
        return None
    entry = server_entry()
    scope = ["--scope", "user"]

    def run(*arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [claude, "mcp", *arguments], capture_output=True, text=True, timeout=60
        )

    try:
        run("remove", *scope, SERVER_KEY)  # so a moved installation is updated
        added = run("add", *scope, SERVER_KEY, "--", entry["command"], *entry["args"])
    except (OSError, subprocess.SubprocessError) as error:
        return f"Claude Code: registration failed ({error})"
    if added.returncode != 0:
        return f"Claude Code: registration failed ({added.stderr.strip()})"
    return "Claude Code: connected"


def connect_claude() -> int:
    """Register with every Claude client found. Returns a process exit code."""
    failed = False
    for path in desktop_config_paths():
        try:
            print(f"Claude Desktop: {write_desktop_config(path)}")
        except (OSError, ValueError) as error:
            failed = True
            print(f"Claude Desktop: NOT connected - {error}")
    code = register_claude_code()
    if code:
        failed = failed or "failed" in code
        print(code)
    if not failed:
        print(
            "\nQuit Claude completely (also from the tray icon), start it again,"
            "\nand ask it: \"Run check_environment in AeroThermalStudio.\""
        )
    return 1 if failed else 0
