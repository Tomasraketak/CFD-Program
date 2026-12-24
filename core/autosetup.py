"""What Setup.bat and Connect-Claude.bat do, done when the program opens.

Runs before anything outside the standard library is imported, because on a
first start none of it may be installed yet. Nothing here may stop the
program from opening: a failure is printed and tried again next time.

Set ``ATS_NO_AUTOSETUP=1`` to switch it off.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.platform_env import data_root

ROOT = Path(__file__).resolve().parent.parent
SETUP_INPUTS = ("requirements.txt", "setup_env.py")
STAMP_FILE = "autosetup.json"
# Checked on every start, in case the packages were removed since setup.
ESSENTIAL_MODULES = ("numpy", "scipy", "pydantic", "gmsh", "pyvista", "PySide6", "mcp")


def _say(message: str) -> None:
    print(f"AeroThermalStudio: {message}", flush=True)


def _fingerprint() -> str:
    """Changes when the interpreter or what setup installs changes."""
    digest = hashlib.sha256(sys.executable.encode())
    for name in SETUP_INPUTS:
        digest.update((ROOT / name).read_bytes())
    return digest.hexdigest()


def _read_stamp() -> dict[str, Any]:
    try:
        stamp = json.loads((data_root() / STAMP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return stamp if isinstance(stamp, dict) else {}


def _write_stamp(stamp: dict[str, Any]) -> None:
    try:
        data_root().mkdir(parents=True, exist_ok=True)
        (data_root() / STAMP_FILE).write_text(json.dumps(stamp), encoding="utf-8")
    except OSError as error:
        _say(f"could not remember the setup: {error}")


def _missing_modules() -> list[str]:
    return [name for name in ESSENTIAL_MODULES if importlib.util.find_spec(name) is None]


def run_setup_if_needed() -> bool:
    """Install packages and run setup_env.py. True when something was installed."""
    fingerprint = _fingerprint()
    stamp = _read_stamp()
    if stamp.get("setup") == fingerprint and not _missing_modules():
        return False

    _say("setting up (the first time takes a few minutes) ...")
    # pip first: setup_env.py only adds missing packages, it never upgrades a
    # version that has become too old.
    installed = subprocess.call(
        [sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")],
        cwd=ROOT,
    )
    # Its exit code is not used: it is non-zero whenever SU2 is missing.
    subprocess.call([sys.executable, str(ROOT / "setup_env.py")], cwd=ROOT)
    importlib.invalidate_caches()
    if installed != 0:
        _say("some packages could not be installed; will try again next time")
        return False
    _write_stamp({**stamp, "setup": fingerprint})
    return True


def connect_claude() -> None:
    """Keep Claude Desktop and Claude Code pointed at this installation."""
    from core import mcp_install

    for path in mcp_install.desktop_config_paths():
        try:
            outcome = mcp_install.write_desktop_config(path)
        except (OSError, ValueError) as error:
            _say(f"Claude Desktop not connected - {error}")
            continue
        if not outcome.startswith("already"):
            _say(f"Claude Desktop {outcome}. Restart Claude to see it.")

    # Registering starts the claude program, so only when something moved.
    stamp = _read_stamp()
    entry = mcp_install.server_entry()
    if stamp.get("claude_code") != entry:
        outcome = mcp_install.register_claude_code()
        if outcome:
            _say(outcome)
            if "failed" not in outcome:
                _write_stamp({**stamp, "claude_code": entry})


def prepare(argv: list[str]) -> int | None:
    """Set up and connect before the window opens.

    Returns None when the caller should carry on, or the exit code of the
    fresh interpreter that was started because packages were just installed.
    """
    if os.environ.get("ATS_NO_AUTOSETUP"):
        return None
    try:
        if run_setup_if_needed():
            return subprocess.call(
                [sys.executable, str(ROOT / "run_app.py"), *argv], cwd=ROOT
            )
        if importlib.util.find_spec("mcp") is not None:
            connect_claude()
    except Exception as error:  # noqa: BLE001 - the program must still open
        _say(f"automatic setup failed: {error}")
    return None
