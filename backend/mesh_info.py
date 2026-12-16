"""The small description of a mesh that travels beside the ``.su2`` file.

The solver needs to know things about a mesh that the ``.su2`` format has no
place for: which wall marker is which fin, where that fin sits around the
rocket, and at what angle it was meshed. The mesher writes them to
``<mesh>.markers.json`` next to the mesh, and the solver reads them back.
A mesh without the file -- one written before fins had markers of their
own -- still solves; only the per-fin conveniences are missing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.models import FinMarkerInfo

SIDECAR_SUFFIX = ".markers.json"


def sidecar_path(mesh_path: Path | str) -> Path:
    """Where the description of ``mesh_path`` lives."""
    mesh_path = Path(mesh_path)
    return mesh_path.with_name(mesh_path.stem + SIDECAR_SUFFIX)


def write_mesh_info(
    mesh_path: Path | str,
    fin_markers: list[FinMarkerInfo],
    fin_deflections_deg: dict[str, float] | None = None,
    extra: dict[str, Any] | None = None,
) -> Path:
    """Write the description next to the mesh."""
    path = sidecar_path(mesh_path)
    payload = {
        "fin_markers": [marker.model_dump() for marker in fin_markers],
        "fin_deflections_deg": dict(fin_deflections_deg or {}),
        **(extra or {}),
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def read_mesh_info(mesh_path: Path | str) -> dict[str, Any]:
    """Read the description of a mesh; empty when there is none."""
    path = sidecar_path(mesh_path)
    if not path.is_file():
        return {"fin_markers": [], "fin_deflections_deg": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"fin_markers": [], "fin_deflections_deg": {}}
    payload["fin_markers"] = [
        FinMarkerInfo.model_validate(item) for item in payload.get("fin_markers", [])
    ]
    payload.setdefault("fin_deflections_deg", {})
    return payload
