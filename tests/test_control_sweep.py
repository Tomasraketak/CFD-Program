"""Fin deflection sweeps and the derivatives taken from them, without SU2.

The mesher is replaced by a function that writes a stand-in mesh and its
fin description; the solver by a fake that replays a forces breakdown whose
numbers follow a known linear model of alpha and delta. The derivatives
must come back as that model's slopes.
"""

from __future__ import annotations

import csv
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

from backend.control_sweep import (
    ControlSweepError,
    cruciform_fins,
    mode_gains,
    run_control_sweep,
)
from backend.mesh_info import write_mesh_info
from backend.runner import FakeRunner
from core.frames import to_solver
from core.models import (
    AeroRunRequest,
    FinMarkerInfo,
    FlowParams,
    GeometryParams,
    MeshRequest,
    ReferenceValues,
    SolverParams,
    VelocityType,
)
from core.units import dynamic_pressure
from tests.test_fin_control import AREA, LENGTH, breakdown, coefficients_for, screen_rows

FLOW = FlowParams(velocity_type=VelocityType.TAS, velocity_value=40.0)
CG = [0.0, 0.0, -0.6]
# The "true" aerodynamics, per degree: normal force from alpha and from the
# pitch command, acting at fixed stations behind the nose.
CN_ALPHA, CN_DELTA = 0.12, 0.05
X_ALPHA, X_DELTA = 0.75, 0.95  # metres behind the nose


def q() -> float:
    return dynamic_pressure(FLOW.atmosphere().density_kg_m3, FLOW.speed_ms())


def output_for(alpha: float, delta: float) -> str:
    """Forces breakdown for the linear model, moments about the CG."""
    scale = q() * AREA
    origin = np.array(to_solver(CG))
    force = np.array([0.4 * scale, 0.0, 0.0])
    moment = np.zeros(3)
    for coefficient, station in ((CN_ALPHA * alpha, X_ALPHA), (CN_DELTA * delta, X_DELTA)):
        normal = np.array(to_solver([coefficient * scale, 0.0, 0.0]))
        force += normal
        moment += np.cross(np.array([station, 0.0, 0.0]) - origin, normal)
    # The +Y fin (WALL_FIN_2) carries a hinge moment growing with both.
    fin_force = np.array(to_solver([0.5 * CN_DELTA * delta * scale, 0.0, 0.0]))
    fin_point = np.array(to_solver([0.0, 0.07, -0.94 - 0.01]))  # 10 mm aft of the hinge
    fin_moment = np.cross(fin_point - origin, fin_force)
    return breakdown(
        coefficients_for(force, moment, q()),
        {"WALL_FIN_2": coefficients_for(fin_force, fin_moment, q())},
    )


def fake_mesher(calls):
    def mesh(request, path):
        calls.append([round(f.angle_deg, 6) for f in request.geometry.fin_deflections])
        markers = [
            FinMarkerInfo(
                name=f"WALL_FIN_{i + 1}", azimuth_deg=90.0 * i,
                centroid_rocket_m=[0.07 * math.cos(math.pi / 2 * i), 0.07 * math.sin(math.pi / 2 * i), -0.95],
            )
            for i in range(4)
        ]
        lines = ["NDIME= 3", "NELEM= 0", "NPOIN= 0", "NMARK= 5"]
        for name in ["WALL_ROCKET"] + [m.name for m in markers]:
            lines += [f"MARKER_TAG= {name}", "MARKER_ELEMS= 0"]
        path.write_text("\n".join(lines) + "\n")
        write_mesh_info(path, markers, {})
        return SimpleNamespace(reference_area_m2=AREA, reference_length_m=LENGTH)
    return mesh


def run_sweep(tmp_path, deltas, alphas, mode="pitch"):
    order = sorted(set(deltas), key=lambda d: (d != 0.0, d))
    scripted = [
        {"lines": screen_rows(), "artifacts": {"forces_breakdown.dat": output_for(a, d)}}
        for d in order
        for a in alphas
    ]
    calls: list = []
    sweep = run_control_sweep(
        MeshRequest(geometry=GeometryParams(step_file_path=str(tmp_path / "r.step"))),
        AeroRunRequest(
            mesh_id="m", flow=FLOW,
            solver=SolverParams(mpi_ranks=1, force_stabilization_window=10),
            reference=ReferenceValues(cg_rocket_m=CG),
        ),
        cruciform_fins(-0.94, 0.04),
        mode=mode,
        deltas_deg=deltas,
        alphas_deg=alphas,
        output_root=tmp_path / "sweep",
        runner=FakeRunner(scripted=scripted),
        mesh_function=fake_mesher(calls),
    )
    return sweep, calls


def test_each_deflection_is_meshed_once_with_the_mode_gains(tmp_path):
    sweep, calls = run_sweep(tmp_path, [-5.0, 0.0, 5.0], [0.0, 4.0])
    # Zero first; pitch moves the +Y fin by +delta and the -Y fin by -delta.
    assert calls == [[0.0, 0.0, 0.0, 0.0], [0.0, -5.0, 0.0, 5.0], [0.0, 5.0, 0.0, -5.0]]
    assert len(sweep.points) == 6 and all(p.succeeded for p in sweep.points)


def test_derivatives_recover_the_model(tmp_path):
    sweep, _ = run_sweep(tmp_path, [-5.0, 0.0, 5.0, 10.0], [0.0, 2.0, 4.0])
    d = sweep.derivatives()["per_degree"]
    assert d["CN_alpha"] == pytest.approx(CN_ALPHA, rel=1e-6)
    assert d["CN_delta"] == pytest.approx(CN_DELTA, rel=1e-6)
    # C_m = -C_N * (x - x_cg) / L: stable for both.
    assert d["Cm_alpha"] == pytest.approx(-CN_ALPHA * (X_ALPHA - 0.6) / LENGTH, rel=1e-6)
    assert d["Cm_delta"] == pytest.approx(-CN_DELTA * (X_DELTA - 0.6) / LENGTH, rel=1e-6)
    assert d["Cl_delta"] == pytest.approx(0.0, abs=1e-9)
    assert d["Cn_delta"] == pytest.approx(0.0, abs=1e-9)
    # Hinge moment of the +Y fin: 0.5 C_N_delta acting 10 mm behind its hinge.
    assert d["Ch[fin_090]_delta"] == pytest.approx(-0.5 * CN_DELTA * 0.01 / LENGTH, rel=1e-6)
    assert d["Ch[fin_090]_alpha"] == pytest.approx(0.0, abs=1e-12)
    rad = sweep.derivatives()["per_radian"]
    assert rad["CN_alpha"] == pytest.approx(CN_ALPHA * 180 / math.pi, rel=1e-6)


def test_cp_curves_and_control_increments(tmp_path):
    sweep, _ = run_sweep(tmp_path, [0.0, 5.0], [2.0, 4.0])
    curves = sweep.cp_vs_alpha()
    assert curves["0"]["cp_behind_nose_m"] == pytest.approx([X_ALPHA, X_ALPHA])
    # With delta, the centre of pressure moves aft towards the fins.
    assert all(x > X_ALPHA for x in curves["5"]["cp_behind_nose_m"])
    deflected = [p for p in sweep.points if p.delta_deg == 5.0]
    for point in deflected:
        increment = point.result.control_increment
        assert increment is not None
        assert increment.delta_cn == pytest.approx(CN_DELTA * 5.0, rel=1e-6)
        assert increment.point_of_action_rocket_m[2] == pytest.approx(-X_DELTA, rel=1e-6)


def test_tables_are_written_as_csv_and_json(tmp_path):
    sweep, _ = run_sweep(tmp_path, [0.0, 5.0], [0.0, 4.0])
    table, derivatives = sweep.write_csv(tmp_path / "out.csv")
    rows = list(csv.DictReader(table.open()))
    assert len(rows) == 4
    assert {"delta_deg", "alpha_deg", "cn", "cm_pitch", "cl_roll", "cn_yaw", "cp_z_m",
            "hinge_fin_090_nm", "ch_fin_090", "static_margin_cal"} <= set(rows[0])
    names = [row["derivative"] for row in csv.DictReader(derivatives.open())]
    assert "Cm_delta" in names and "Ch[fin_090]_delta" in names
    report = json.loads(sweep.write_json(tmp_path / "out.json").read_text())
    assert report["mode"] == "pitch" and report["succeeded"] == 4
    assert report["derivatives"]["per_degree"]["CN_delta"] == pytest.approx(CN_DELTA, rel=1e-6)


def test_a_failed_mesh_is_recorded_and_the_sweep_goes_on(tmp_path):
    def mesher(request, path):
        if any(f.angle_deg for f in request.geometry.fin_deflections):
            raise RuntimeError("fused into 2 solids")
        return fake_mesher([])(request, path)

    sweep = run_control_sweep(
        MeshRequest(geometry=GeometryParams(step_file_path=str(tmp_path / "r.step"))),
        AeroRunRequest(mesh_id="m", flow=FLOW, solver=SolverParams(mpi_ranks=1, force_stabilization_window=10)),
        cruciform_fins(-0.94, 0.04), "roll", [0.0, 5.0], tmp_path / "s",
        FakeRunner(lines=screen_rows(), artifacts={"forces_breakdown.dat": output_for(0, 0)}),
        mesh_function=mesher,
    )
    assert [p.succeeded for p in sweep.points] == [True, False]
    assert "meshing failed" in sweep.points[1].error


def test_modes_and_their_errors():
    fins = cruciform_fins(-0.9, 0.04, first_azimuth_deg=45.0)
    # An X-configured set shares a pitch command between all four fins.
    gains = mode_gains(fins, "pitch")
    assert sorted(gains.values()) == pytest.approx([-1.0, -1.0, 1.0, 1.0])
    with pytest.raises(ControlSweepError, match="unknown control mode"):
        mode_gains(fins, "flap")
    with pytest.raises(ControlSweepError, match="no fin called"):
        mode_gains(fins, "single", ["nope"])
