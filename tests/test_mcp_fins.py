"""The fin, moment and deflection options as the MCP tools (and so the
in-program assistant) see them."""

from __future__ import annotations

import json

import pytest

import mcp_server as server
from backend.mesh_info import write_mesh_info
from backend.runner import FakeRunner
from core.models import FinMarkerInfo, GeometryParams, MeshRequest
from core.store import RunStore
from tests.test_control_sweep import fake_mesher, output_for
from tests.test_fin_control import breakdown, cruciform_markers, screen_rows

FIN_BLOCK = {"cfx": 0.01, "cfy": 0.0, "cfz": 0.02, "cmx": 0.0, "cmy": -0.01, "cmz": 0.001}


@pytest.fixture
def fin_mesh(store: RunStore, tmp_path) -> str:
    record = store.create("mesh", {"step_file_path": str(tmp_path / "r.step")})
    path = record.path("mesh.su2")
    lines = ["NDIME= 3", "NELEM= 0", "NPOIN= 0", "NMARK= 3"]
    for name in ("WALL_ROCKET", "WALL_FIN_2", "FARFIELD"):
        lines += [f"MARKER_TAG= {name}", "MARKER_ELEMS= 0"]
    path.write_text("\n".join(lines) + "\n")
    write_mesh_info(path, cruciform_markers(), {})
    store.update_metadata(record.record_id, {
        "mesh_path": str(path), "reference_area_m2": 0.005, "reference_length_m": 0.08,
        "nose_at_origin": True,
    })
    store.write_json(record.record_id, "mesh_request.json",
                     MeshRequest(geometry=GeometryParams(step_file_path=str(tmp_path / "r.step"))))
    return record.record_id


@pytest.fixture(autouse=True)
def runner():
    server.set_runner(FakeRunner(lines=screen_rows(), artifacts={
        "forces_breakdown.dat": breakdown(
            {"cd": 0.42, "cl": 0.25, "cfx": 0.41, "cfz": 0.26, "cmy": -0.05},
            {"WALL_FIN_2": FIN_BLOCK},
        )
    }))
    yield
    server.set_runner(None)


def test_moments_per_marker_and_the_fin_torque_come_back(fin_mesh):
    reply = server.run_aerodynamic_simulation(
        mesh_id=fin_mesh, velocity_type="tas", velocity_val=50.0, aoa_deg=4.0,
        cg_rocket_m=[0.0, 0.0, -0.6],
        hinge_axes=[{"name": "fin_y", "point": [0, 0.04, -0.94], "direction": [0, 1, 0]}],
    )
    assert reply["ok"], reply
    assert reply["cg_rocket_m"] == [0.0, 0.0, -0.6]
    assert set(reply["moment_rocket_nm"]) == {"mx_yaw", "my_pitch", "mz_roll"}
    assert {"cl_roll", "cm_pitch_rocket", "cn_yaw", "cn_normal"} <= set(reply["coefficients"])
    assert {item["marker"] for item in reply["per_marker"]} == {"WALL_FIN_2"}
    torque = reply["hinge_torques"][0]
    assert torque["marker"] == "WALL_FIN_2" and torque["torque_nm"] is not None
    assert reply["static_margin_cal"] is not None
    json.dumps(reply)  # nothing that JSON cannot carry


def test_a_torque_without_a_fin_surface_is_null_with_a_reason(fin_mesh):
    server.set_runner(FakeRunner(lines=screen_rows(), artifacts={
        "forces_breakdown.dat": breakdown({"cd": 0.42, "cfx": 0.41}, {})
    }))
    reply = server.run_aerodynamic_simulation(
        mesh_id=fin_mesh, velocity_type="tas", velocity_val=50.0, aoa_deg=4.0,
        hinge_axes=[{"name": "fin_y", "point": [0, 0.04, -0.94], "direction": [0, 1, 0]}],
    )
    assert reply["hinge_torques"][0]["torque_nm"] is None
    assert any("never taken from the whole rocket" in note for note in reply["notes"])


def test_fin_deflections_arrive_as_models_and_change_the_key(tmp_path):
    items = [{"name": "up", "point": [0, 0.04, -0.94], "direction": [0, 1, 0], "angle_deg": 5}]
    deflections = server._fin_deflections(items)
    assert deflections[0].hinge.frame.value == "rocket" and deflections[0].angle_deg == 5.0
    nested = server._fin_deflections([{"hinge": {"name": "x", "point": [1, 2, 3],
                                                  "direction": [0, 0, 1], "frame": "cad"},
                                       "angle_deg": -3, "solid_index": 2}])
    assert nested[0].hinge.frame.value == "cad" and nested[0].solid_index == 2
    plain = GeometryParams(step_file_path=str(tmp_path / "r.step"))
    turned = plain.model_copy(update={"fin_deflections": deflections})
    assert server._geometry_key(plain) != server._geometry_key(turned)


def test_the_deflection_sweep_tool_writes_tables(fin_mesh, monkeypatch):
    import backend.mesh_pipeline as pipeline

    monkeypatch.setattr(pipeline, "generate_mesh", fake_mesher([]))
    server.set_runner(FakeRunner(lines=screen_rows(), scripted=[
        {"artifacts": {"forces_breakdown.dat": output_for(alpha, delta)}}
        for delta in (0.0, -5.0, 5.0) for alpha in (0.0, 4.0)
    ]))
    reply = server.run_fin_deflection_sweep(
        mesh_id=fin_mesh,
        fins=[{"name": f"fin_{a}", "point": p, "direction": d} for a, p, d in (
            (0, [0.04, 0, -0.94], [1, 0, 0]), (90, [0, 0.04, -0.94], [0, 1, 0]),
            (180, [-0.04, 0, -0.94], [-1, 0, 0]), (270, [0, -0.04, -0.94], [0, -1, 0]))],
        mode="pitch", deflections_deg=[-5, 0, 5], alphas_deg=[0, 4],
        velocity_type="tas", velocity_val=40.0, cg_rocket_m=[0, 0, -0.6],
    )
    assert reply["ok"], reply
    assert reply["succeeded"] == 6
    assert reply["derivatives"]["per_degree"]["CN_delta"] == pytest.approx(0.05, rel=1e-6)
    for key in ("csv_path", "derivatives_csv_path", "json_path"):
        assert reply[key].endswith((".csv", ".json"))
    json.dumps(reply)


def test_the_tool_needs_fins(fin_mesh):
    reply = server.run_fin_deflection_sweep(mesh_id=fin_mesh, fins=[])
    assert reply["ok"] is False
