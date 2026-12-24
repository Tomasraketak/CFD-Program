"""Opening the program sets it up and connects Claude by itself."""

from __future__ import annotations

import pytest

from core import autosetup, mcp_install


@pytest.fixture
def calls(tmp_path, monkeypatch):
    """Record the processes instead of running them."""
    made: list[list[str]] = []
    monkeypatch.delenv("ATS_NO_AUTOSETUP", raising=False)
    monkeypatch.setattr(autosetup, "data_root", lambda: tmp_path)
    monkeypatch.setattr(autosetup, "_missing_modules", lambda: [])
    monkeypatch.setattr(
        autosetup.subprocess, "call", lambda command, **_: made.append(command) or 0
    )
    config = tmp_path / "claude_desktop_config.json"
    monkeypatch.setattr(mcp_install, "desktop_config_paths", lambda: [config])
    monkeypatch.setattr(mcp_install, "register_claude_code", lambda: None)
    return made


def test_first_start_installs_and_restarts_then_connects(calls, tmp_path):
    assert autosetup.prepare(["--gui", "--no-update"]) == 0
    assert "pip" in calls[0] and calls[1][-1].endswith("setup_env.py")
    assert calls[2][-2:] == ["--gui", "--no-update"]

    calls.clear()
    assert autosetup.prepare(["--gui", "--no-update"]) is None
    assert calls == []
    assert (tmp_path / "claude_desktop_config.json").is_file()


def test_failed_install_does_not_loop_and_is_retried(calls, monkeypatch):
    monkeypatch.setattr(
        autosetup.subprocess, "call", lambda command, **_: calls.append(command) or 1
    )
    assert autosetup.prepare(["--gui"]) is None
    first = len(calls)
    autosetup.prepare(["--gui"])
    assert len(calls) == 2 * first


def test_it_can_be_switched_off(calls, monkeypatch):
    monkeypatch.setenv("ATS_NO_AUTOSETUP", "1")
    assert autosetup.prepare(["--gui"]) is None
    assert calls == []
