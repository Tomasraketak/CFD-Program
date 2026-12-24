"""Background jobs, window control and the Claude installer."""

from __future__ import annotations

import json
import threading
import time

import pytest

pytest.importorskip("mcp")

import mcp_server as server_module  # noqa: E402
from backend.mcp_jobs import JobManager  # noqa: E402
from core import gui_bridge, mcp_install  # noqa: E402
from core.store import RunStore  # noqa: E402


@pytest.fixture
def store(tmp_path, monkeypatch):
    instance = RunStore(tmp_path)
    monkeypatch.setattr(server_module, "_store", lambda: instance)
    return instance


def finished(job_id):
    reply = server_module.call_tool("job_status", {"job_id": job_id, "wait_seconds": 30})
    assert reply["state"] in ("done", "failed", "cancelled"), reply
    return reply


def test_job_returns_the_tools_own_reply(store):
    started = server_module.start_job("list_runs")
    assert started["ok"]
    reply = finished(started["job_id"])
    assert reply["state"] == "done"
    assert reply["result"]["ok"]


def test_failed_tool_makes_a_failed_job(store):
    started = server_module.start_job("run_aerodynamic_simulation", {"mesh_id": "nope"})
    assert finished(started["job_id"])["state"] == "failed"


def test_jobs_cannot_nest():
    assert not server_module.start_job("start_job")["ok"]
    assert not server_module.start_job("no_such_tool")["ok"]


def test_queued_job_can_be_cancelled_and_running_one_is_marked():
    manager = JobManager()
    release = threading.Event()
    ran = []
    first = manager.submit("a", lambda: release.wait(30) and {"ok": True})
    second = manager.submit("b", lambda: ran.append(1) or {"ok": True})
    manager.cancel(second.job_id)
    manager.cancel(first.job_id)
    release.set()
    assert first.done.wait(10)
    assert (first.state, second.state, ran) == ("cancelled", "cancelled", [])


def test_delete_needs_confirmation_and_valid_ids(store):
    record = store.create("aero", {})
    unconfirmed = server_module.delete_records([record.record_id])
    assert not unconfirmed["ok"] and record.directory.is_dir()
    assert not server_module.delete_records([record.record_id, "../x"], True)["ok"]
    assert record.directory.is_dir()
    assert server_module.delete_records([record.record_id], True)["ok"]
    assert not record.directory.exists()


def test_control_window_without_a_window(store):
    reply = server_module.control_window("state")
    assert not reply["ok"] and "launch" in reply["error"]


def test_window_is_driven_through_the_bridge(tmp_path, monkeypatch, qapp_window):
    window, control = qapp_window
    replies = {}

    def client():
        replies["tab"] = gui_bridge.send_command(
            "show_tab", {"tab": "graphics"}, tmp_path
        )
        replies["bad"] = gui_bridge.send_command(
            "open_project", {"path": str(tmp_path / "missing.atsproj")}, tmp_path
        )
        replies["shot"] = gui_bridge.send_command(
            "screenshot", {"path": str(tmp_path / "shot.png")}, tmp_path
        )

    from PySide6 import QtWidgets

    control.poll()
    assert gui_bridge.gui_is_running(tmp_path)
    thread = threading.Thread(target=client)
    thread.start()
    deadline = time.monotonic() + 60
    while thread.is_alive() and time.monotonic() < deadline:
        control.poll()
        QtWidgets.QApplication.processEvents()
        time.sleep(0.02)
    thread.join(5)

    assert replies["tab"]["ok"] and replies["tab"]["tab"] == "Graphics"
    assert not replies["bad"]["ok"]
    assert (tmp_path / "shot.png").stat().st_size > 0


@pytest.fixture
def qapp_window(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6 import QtWidgets

    from core.settings import AppSettings
    from gui.main_window import MainWindow
    from gui.remote_control import RemoteControl

    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = MainWindow(RunStore(tmp_path), AppSettings(confirm_on_exit=False))
    yield window, RemoteControl(window, tmp_path)
    window.close()
    application.processEvents()


def test_installer_keeps_other_servers_and_backs_up(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "a": 1}))
    mcp_install.write_desktop_config(config)
    written = json.loads(config.read_text())
    assert written["a"] == 1
    assert written["mcpServers"]["other"] == {"command": "x"}
    assert written["mcpServers"]["aerothermalstudio"]["args"][-1] == "--mcp"
    assert len(list(tmp_path.glob("*.bak"))) == 1
    assert "already" in mcp_install.write_desktop_config(config)


def test_installer_leaves_a_broken_config_alone(tmp_path):
    config = tmp_path / "claude_desktop_config.json"
    config.write_text("{broken")
    with pytest.raises(ValueError):
        mcp_install.write_desktop_config(config)
    assert config.read_text() == "{broken"
