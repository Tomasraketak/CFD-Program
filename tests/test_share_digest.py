"""The one-file digest the operator drops into a chat with Claude."""

from __future__ import annotations

import json

import numpy as np

from backend.su2_mesh import VTK_TETRA, VTK_TRIANGLE, SU2Mesh
from core.share_digest import build_share_digest, surface_load_distribution, write_share_digest

# A closed tetrahedron, its four faces one wall, wound outward.
POINTS = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=float)
FACES = np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]])


def _write_case(directory, pressures):
    mesh = SU2Mesh(points=POINTS)
    mesh.add_volume(VTK_TETRA, np.array([[0, 1, 2, 3]]))
    mesh.add_marker("WALL_ROCKET", VTK_TRIANGLE, FACES)
    mesh.write(directory / "mesh.su2")
    rows = ['"PointID","x","y","z","Pressure"']
    for index, (point, pressure) in enumerate(zip(POINTS, pressures)):
        rows.append(f"{index}, {point[0]}, {point[1]}, {point[2]}, {pressure}")
    (directory / "surface_flow.csv").write_text("\n".join(rows) + "\n")


def test_a_uniform_pressure_puts_no_net_load_on_a_closed_wall(tmp_path):
    _write_case(tmp_path, [100.0] * 4)
    loads = surface_load_distribution(tmp_path / "mesh.su2", tmp_path / "surface_flow.csv", stations=4)
    assert np.allclose(loads["markers"]["WALL_ROCKET"]["force_n"], 0.0, atol=1e-9)


def test_pressure_above_stagnation_is_flagged(tmp_path):
    _write_case(tmp_path, [3000.0, 0.0, 0.0, 0.0])
    loads = surface_load_distribution(
        tmp_path / "mesh.su2", tmp_path / "surface_flow.csv", stations=4, dynamic_pressure=1500.0
    )
    assert loads["overshoot"]["points"] == 1
    assert loads["overshoot"]["max_cp"] == 2.0
    # The high pressure on the nose point pushes the body towards +X.
    assert loads["markers"]["WALL_ROCKET"]["force_n"][0] > 0


def test_the_digest_holds_results_convergence_tables_and_loads(store):
    record = store.create("aero", {"mesh_id": "mesh-x", "aoa_deg": 6.0})
    directory = record.directory
    (directory / "result.json").write_text(
        json.dumps({"cd": 2.62, "dynamic_pressure_pa": 1500.0, "notes": ["wall functions used"]})
    )
    (directory / "solver.cfg").write_text("SOLVER= INC_RANS\nAOA= 6.0\nREF_AREA= 0.0082\nMESH_FILENAME= mesh.su2\n")
    (directory / "history.csv").write_text(
        '"Inner_Iter","rms[P]","CD","CL"\n'
        + "\n".join(f"{i}, {-4 - i / 100:.3f}, {2.6 + 1 / (i + 1):.4f}, 2.4" for i in range(200))
    )
    (directory / "forces_breakdown.dat").write_text(
        "banner\nForces breakdown:\n\nTotal CD: 2.62 | Pressure (92%): 2.4 | Friction (8%): 0.2 | Momentum (0%): 0.0\n"
    )
    (directory / "control_sweep.csv").write_text("delta,cp\n0,0.578\n10,0.60\n")
    _write_case(directory, [3000.0, 0.0, 0.0, 0.0])

    text = build_share_digest([store.get(record.record_id)])
    assert record.record_id in text
    assert '"cd": 2.62' in text
    assert "SOLVER= INC_RANS" in text
    assert "Total CD: 2.62" in text and "Momentum" not in text
    assert "iterations recorded: 200" in text
    assert "control_sweep.csv" in text and "10,0.60" in text
    assert "Surface load by station" in text and "WARNING" in text

    written = write_share_digest([store.get(record.record_id)], store.root / "out")
    assert written.suffix == ".md" and written.is_file()
