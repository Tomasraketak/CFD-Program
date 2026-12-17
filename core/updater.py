"""Bring the checkout up to date when the desktop program starts.

The operator starts the program from a desktop icon and kept running a
version a day old while fixes were already merged. Starting the GUI now
pulls first; with no git, no ``.git`` folder (a ZIP download), local edits
or no network it quietly starts the version that is there.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# A change to either means the packages or SU2 must be set up again.
SETUP_INPUTS = ("requirements.txt", "setup_env.py")


@dataclass
class UpdateResult:
    updated: bool
    message: str
    old: str = ""
    new: str = ""


def _git(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        # No console window flashing up behind the GUI on Windows.
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _head() -> str:
    result = _git("rev-parse", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else ""


def pull_latest() -> UpdateResult:
    """``git pull --ff-only`` in the program folder; never raises."""
    if not (ROOT / ".git").exists():
        return UpdateResult(False, "not a git checkout; update by downloading again")
    if shutil.which("git") is None:
        return UpdateResult(False, "git not found; install Git for Windows to update")
    try:
        old = _head()
        pulled = _git("pull", "--ff-only", "--quiet")
        if pulled.returncode != 0:
            detail = (pulled.stderr or pulled.stdout).strip().splitlines()
            return UpdateResult(
                False, "update skipped: " + (detail[-1] if detail else "git pull failed"), old, old
            )
        new = _head()
    except (OSError, subprocess.SubprocessError) as error:
        return UpdateResult(False, f"update skipped: {error}")
    if not new or new == old:
        return UpdateResult(False, f"up to date ({old[:7]})", old, old)
    return UpdateResult(True, f"updated {old[:7]} -> {new[:7]}", old, new)


def setup_needed(result: UpdateResult) -> bool:
    """Whether the pull changed what setup_env.py installs."""
    if not result.updated:
        return False
    try:
        diff = _git("diff", "--quiet", result.old, result.new, "--", *SETUP_INPUTS)
    except (OSError, subprocess.SubprocessError):
        return True
    return diff.returncode != 0


def update_and_restart(argv: list[str]) -> int | None:
    """Pull; if anything changed, run the new version and return its exit code.

    Returns None when nothing changed and the caller should carry on in this
    process. The new code is started as a fresh interpreter because modules
    already imported here are the old ones.
    """
    result = pull_latest()
    print(f"AeroThermalStudio: {result.message}", flush=True)
    if not result.updated:
        return None
    if setup_needed(result):
        print("AeroThermalStudio: packages changed, running setup_env.py", flush=True)
        subprocess.call([sys.executable, str(ROOT / "setup_env.py")], cwd=ROOT)
    return subprocess.call(
        [sys.executable, str(ROOT / "run_app.py"), *argv, "--no-update"], cwd=ROOT
    )
