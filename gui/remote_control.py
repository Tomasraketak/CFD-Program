"""The window's side of :mod:`core.gui_bridge`."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from PySide6 import QtCore

from core.gui_bridge import HEARTBEAT_FILE, bridge_directory, write_json
from core.project import Project

POLL_INTERVAL_MS = 300


class RemoteControl(QtCore.QObject):
    """Carries out commands sent by the MCP server, on the GUI thread."""

    def __init__(self, window: Any, root: Path | str | None = None) -> None:
        super().__init__(window)
        self.window = window
        self.directory = bridge_directory(root if root is not None else window.store.root)
        # Commands left over from before this window opened are not its own.
        for stale in (self.directory / "commands").glob("*.json"):
            stale.unlink(missing_ok=True)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)

    def start(self) -> None:
        self.poll()
        self.timer.start(POLL_INTERVAL_MS)

    def poll(self) -> None:
        """Report in, then carry out whatever is waiting."""
        try:
            write_json(
                self.directory / HEARTBEAT_FILE, {"time": time.time(), "pid": os.getpid()}
            )
            waiting = sorted((self.directory / "commands").glob("*.json"))
        except OSError:
            return
        for command in waiting:
            try:
                payload = json.loads(command.read_text(encoding="utf-8"))
                command.unlink()
            except (OSError, ValueError):
                continue
            try:
                reply = self.execute(payload["action"], payload.get("arguments") or {})
            except Exception as error:  # noqa: BLE001 - reported to the caller
                reply = {"ok": False, "error": f"{type(error).__name__}: {error}"}
            write_json(self.directory / "replies" / command.name, reply)

    def execute(self, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One command. Anything that would open a modal dialog is checked first."""
        window = self.window
        if action == "state":
            pass
        elif action == "show_tab":
            index = self._tab_index(arguments["tab"])
            window.tabs.setCurrentIndex(index)
        elif action == "open_project":
            path = Path(arguments["path"]).expanduser()
            Project.load(path)  # raises here rather than in a message box
            if not window.open_project(path):
                return {"ok": False, "error": f"could not open {path}"}
        elif action == "open_run":
            if not window.aero_tab.open_run(arguments["record_id"]):
                return {"ok": False, "error": f"cannot open '{arguments['record_id']}'"}
            window.tabs.setCurrentWidget(window.aero_tab)
        elif action == "show_study":
            study = arguments["record_id"]
            kind = window.store.get(study).kind
            if kind not in ("shield", "sps30"):
                return {"ok": False, "error": f"'{study}' is not a study"}
            window._study_from_assistant(kind, study)
            window.tabs.setCurrentWidget(window.sensor_tab)
        elif action == "show_image":
            path = self._existing_file(arguments["path"])
            window.graphics_tab.refresh(force=True)
            window.show_graphics(str(path))
        elif action == "load_cad":
            path = self._existing_file(arguments["path"])
            window.aero_tab.step_path.setText(str(path))
            window.aero_tab._on_step_path_changed()
            window.tabs.setCurrentWidget(window.aero_tab)
        elif action == "screenshot":
            path = Path(arguments["path"]).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            if not window.grab().save(str(path), "PNG"):
                return {"ok": False, "error": f"could not write {path}"}
            return {"ok": True, "image_path": str(path), **self._state()}
        elif action == "close":
            # Deferred so the reply is written first; no "save?" question,
            # because nobody may be there to answer it.
            QtCore.QTimer.singleShot(200, window.close)
        else:
            return {"ok": False, "error": f"unknown window command '{action}'"}
        return {"ok": True, **self._state()}

    def _state(self) -> dict[str, Any]:
        window = self.window
        return {
            "tab": window.tabs.tabText(window.tabs.currentIndex()).replace("&&", "&"),
            "tabs": [
                window.tabs.tabText(i).replace("&&", "&")
                for i in range(window.tabs.count())
            ],
            "project_name": window.project.metadata.name,
            "project_path": str(window.project_path) if window.project_path else None,
            "cad_file": window.aero_tab.step_path.text() or None,
            "mesh_id": window.aero_tab.mesh_id,
        }

    def _tab_index(self, name: str) -> int:
        widgets = {
            "aerodynamics": self.window.aero_tab,
            "sensor": self.window.sensor_tab,
            "assistant": self.window.ai_tab,
            "graphics": self.window.graphics_tab,
        }
        if name not in widgets:
            raise ValueError(f"unknown tab '{name}'; use {', '.join(widgets)}")
        return self.window.tabs.indexOf(widgets[name])

    @staticmethod
    def _existing_file(path: str) -> Path:
        resolved = Path(path).expanduser()
        if not resolved.is_file():
            raise FileNotFoundError(f"no such file: {resolved}")
        return resolved
