"""Which revision of the program is running.

The operator updates with ``git pull``; when a report comes back it matters
whether the fix in question was already in. Read from the ``.git`` folder
directly, so no git executable is needed.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


@lru_cache(maxsize=1)
def program_revision() -> str:
    """The short commit hash of the checkout, or "unknown"."""
    git = _ROOT / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="ascii").strip()
        if not head.startswith("ref:"):
            return head[:7]
        ref = head.split(None, 1)[1]
        loose = git / ref
        if loose.is_file():
            return loose.read_text(encoding="ascii").strip()[:7]
        packed = git / "packed-refs"
        for line in packed.read_text(encoding="ascii").splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:7]
    except OSError:
        pass
    return "unknown"
