"""All-moving fins: per-fin forces, hinge torques, moments, deflection, sweeps.

Everything here runs without SU2: the solver's output is synthetic
(forces_breakdown.dat and history.csv written by the fake runner), and the
geometry comes from small STEP files built on the spot.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest

from backend.aero_solver import (
    control_increment,
    fin_hinge_torque,
    hinge_torque,
    run_aero_case,
    select_fin_marker,
)
from backend.mesh_info import read_mesh_info, write_mesh_info
from backend.runner import FakeRunner
from backend.su2_config import parse_config, wall_markers_of_mesh
from backend.su2_parser import (
    ConvergenceMonitor,
    SU2OutputParser,
    cp_mean_drift,
    history_per_marker,
    parse_forces_breakdown,
    parse_forces_breakdown_per_marker,
    parse_history_csv,
    window_statistics,
)
from core.frames import Frame, to_rocket, to_solver
from core.models import (
    AeroRunRequest,
    FinDeflection,
    FinMarkerInfo,
    FlowParams,
    GeometryParams,
    HingeAxis,
    ReferenceValues,
    SolverParams,
    VelocityType,
)
from core.units import dynamic_pressure

# ---------------------------------------------------------------------------
# Synthetic solver output
# ---------------------------------------------------------------------------

SCREEN_HEADER = (
    "|  Inner_Iter|    rms[Rho]|   rms[RhoE]|          CL|          CD|"
    "        CSF|        CMx|        CMy|        CMz|"
)

AREA = 0.005
LENGTH = 0.08


def screen_rows(count: int = 120, final_residual: float = -6.0) -> list[str]:
    lines = ["+" + "-" * 70 + "+", SCREEN_HEADER, "+" + "-" * 70 + "+"]
    for index in range(count):
        fraction = (index + 1) / count
        residual = -1.0 + (final_residual + 1.0) * fraction
        lines.append(
            "|{:12d}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}"
            "|{:12.6f}|{:12.6f}|{:12.6f}|".format(
                index, residual, residual - 1.0, 0.25, 0.42, 0.0, 0.0, -0.05, 0.0
            )
        )
    return lines


def coefficient_block(values: dict[str, float], surface: str | None = None) -> str:
    """Lines of a forces breakdown, in SU2's total or per-surface spelling."""
    names = {"cl": "CL", "cd": "CD", "cs": "CSF", "cmx": "CMx", "cmy": "CMy",
             "cmz": "CMz", "cfx": "CFx", "cfy": "CFy", "cfz": "CFz"}
    lines = [] if surface is None else ["", f"Surface name: {surface}", ""]
    for key, label in names.items():
        value = values.get(key, 0.0)
        share = "" if surface is None else " (  25.000%)"
        lines.append(
            f"Total {label}{share}:   {value: .9f} | Pressure (  90.000%):   "
            f"{0.9 * value: .9f} | Friction (  10.000%):  {0.1 * value: .9f}"
        )
    return "\n".join(lines)


def breakdown(total: dict[str, float], markers: dict[str, dict[str, float]]) -> str:
    text = ["-" * 70, "Forces breakdown", "-" * 70, coefficient_block(total)]
    for name, values in markers.items():
        text.append(coefficient_block(values, surface=name))
    return "\n".join(text) + "\n"


def coefficients_for(force: np.ndarray, moment: np.ndarray, q: float) -> dict[str, float]:
    """Solver-frame force (N) and moment (N m) as SU2 coefficients."""
    scale = q * AREA
    return {
        "cfx": force[0] / scale, "cfy": force[1] / scale, "cfz": force[2] / scale,
        "cmx": moment[0] / (scale * LENGTH), "cmy": moment[1] / (scale * LENGTH),
        "cmz": moment[2] / (scale * LENGTH),
        "cd": force[0] / scale, "cl": force[2] / scale, "cs": force[1] / scale,
    }


def write_mesh(tmp_path: Path, markers: list[str], fin_markers: list[FinMarkerInfo] | None = None,
               deflections: dict[str, float] | None = None) -> Path:
    """A stand-in .su2 declaring markers, plus its description file."""
    path = tmp_path / "mesh.su2"
    lines = ["NDIME= 3", "NELEM= 0", "NPOIN= 0", f"NMARK= {len(markers) + 1}"]
    for name in markers + ["FARFIELD"]:
        lines += [f"MARKER_TAG= {name}", "MARKER_ELEMS= 0"]
    path.write_text("\n".join(lines) + "\n")
    if fin_markers is not None:
        write_mesh_info(path, fin_markers, deflections or {})
    return path


def cruciform_markers(z: float = -0.9, radius: float = 0.07) -> list[FinMarkerInfo]:
    """Four fins at 0, 90, 180, 270 deg, rocket frame."""
    return [
        FinMarkerInfo(
            name=f"WALL_FIN_{index + 1}",
            azimuth_deg=90.0 * index,
            centroid_rocket_m=[
                radius * math.cos(math.radians(90 * index)),
                radius * math.sin(math.radians(90 * index)),
                z,
            ],
        )
        for index in range(4)
    ]


FLOW = FlowParams(velocity_type=VelocityType.TAS, velocity_value=50.0, aoa_deg=4.0)


def q_of(flow: FlowParams) -> float:
    return dynamic_pressure(flow.atmosphere().density_kg_m3, flow.speed_ms())


def request(**overrides) -> AeroRunRequest:
    return AeroRunRequest(
        mesh_id="m",
        flow=overrides.pop("flow", FLOW),
        solver=overrides.pop("solver", SolverParams(mpi_ranks=1, force_stabilization_window=10)),
        reference=overrides.pop("reference", ReferenceValues()),
        hinge_axes=overrides.pop("hinge_axes", []),
    )


def run(tmp_path, req, text, mesh, extra=None, **kwargs):
    artifacts = {"forces_breakdown.dat": text}
    artifacts.update(extra or {})
    return run_aero_case(
        req,
        mesh_path=mesh,
        working_directory=tmp_path / "run",
        runner=FakeRunner(lines=screen_rows(), artifacts=artifacts),
        reference_area_m2=AREA,
        reference_length_m=LENGTH,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. The hinge torque comes from the fin's own surface
# ---------------------------------------------------------------------------


def test_per_marker_blocks_are_read_from_the_breakdown(tmp_path):
    path = tmp_path / "forces_breakdown.dat"
    path.write_text(breakdown(
        {"cd": 0.4, "cfx": 0.4},
        {"WALL_ROCKET": {"cfx": 0.3, "cmy": -0.1}, "WALL_FIN_1": {"cfx": 0.025, "cfz": 0.01, "cmz": 0.002}},
    ))
    per_marker = parse_forces_breakdown_per_marker(path)
    assert set(per_marker) == {"WALL_ROCKET", "WALL_FIN_1"}
    assert per_marker["WALL_FIN_1"]["cfz"] == pytest.approx(0.01)
    assert per_marker["WALL_FIN_1"]["cmz"] == pytest.approx(0.002)
    # The totals are still the totals, untouched by the surface blocks.
    assert parse_forces_breakdown(path)["cfx"] == pytest.approx(0.4)


def test_the_hinge_torque_uses_only_the_fins_own_forces(tmp_path):
    """Known forces on a body and a fin: the old reduction is wrong, the new right.

    The body carries a large axial drag on the axis; the fin carries a side
    load at a known point off its hinge line. The servo feels the fin's load
    times its arm and nothing of the body's drag.
    """
    from backend.su2_config import solver_moment_origin

    q = q_of(FLOW)
    hinge = HingeAxis(name="fin_py", point=[0.0, 0.04, -0.9], direction=[0, 1, 0],
                      frame=Frame.ROCKET, marker="WALL_FIN_2")
    # SU2 reports every moment about its REF_ORIGIN_MOMENT -- here the hinge
    # point, the historic default when no CG is given.
    origin = np.array(solver_moment_origin(request(hinge_axes=[hinge])))
    # Fin: a 12 N force along rocket +X acting 20 mm behind the hinge line.
    fin_point = np.array(to_solver([0.0, 0.07, -0.92]))
    fin_force = np.array(to_solver([12.0, 0.0, 0.0]))
    fin_moment = np.cross(fin_point - origin, fin_force)
    # Body: 80 N of drag along solver +X acting on the axis 0.5 m back,
    # plus 30 N of lift at the nose.
    body_point = np.array([0.5, 0.0, 0.0])
    body_force = np.array([80.0, 0.0, 30.0])
    body_moment = np.cross(body_point - origin, body_force)
    total_force, total_moment = fin_force + body_force, fin_moment + body_moment
    text = breakdown(
        coefficients_for(total_force, total_moment, q),
        {
            "WALL_ROCKET": coefficients_for(body_force, body_moment, q),
            "WALL_FIN_2": coefficients_for(fin_force, fin_moment, q),
        },
    )
    mesh = write_mesh(tmp_path, ["WALL_ROCKET", "WALL_FIN_2"])
    result = run(tmp_path, request(hinge_axes=[hinge], flow=FLOW), text, mesh)

    # Right answer by hand: about the hinge axis (rocket +Y through the
    # hinge point) a +X force 20 mm aft gives r x F = (0,0,-0.02) x (12,0,0)
    # = (0, -0.24, 0): -0.24 N m about +Y.
    expected = -0.24
    torque = result.hinge_torques[0]
    assert torque.marker == "WALL_FIN_2"
    assert torque.torque_nm == pytest.approx(expected, rel=1e-6, abs=1e-9)

    # What the old code did: the whole rocket's force and moment about the
    # hinge. Different by far more than rounding.
    old = hinge_torque(total_moment, total_force, origin, hinge).torque_nm
    assert abs(old - expected) > 1.0


def test_a_hinge_without_a_marker_picks_the_fin_it_runs_through(tmp_path):
    q = q_of(FLOW)
    loads = {
        name: (np.array([1.0, 0.0, 0.0]) * index, np.zeros(3))
        for index, name in enumerate(["WALL_FIN_1", "WALL_FIN_2", "WALL_FIN_3", "WALL_FIN_4"], 1)
    }
    markers = cruciform_markers()
    # Radial axis through the -Y fin (azimuth 270): rocket direction (0,-1,0).
    hinge = HingeAxis(name="h", point=[0.0, -0.04, -0.9], direction=[0, -1, 0], frame=Frame.ROCKET)
    torque, notes = fin_hinge_torque(hinge, loads, np.zeros(3), markers)
    assert torque.marker == "WALL_FIN_4"
    assert any("WALL_FIN_4" in note for note in notes)
    # An inward-pointing axis through the same fin finds the same fin, not
    # the one opposite that the line also passes through.
    inward = hinge.model_copy(update={"direction": [0, 1, 0]})
    chosen, _ = select_fin_marker(inward, markers)
    assert chosen.name == "WALL_FIN_4"
    del q


def test_without_a_fin_surface_the_torque_is_nan_not_the_whole_rocket(tmp_path):
    legacy = {"WALL_ROCKET": (np.ones(3), np.ones(3)), "WALL_FINS": (np.ones(3), np.ones(3))}
    hinge = HingeAxis(name="h", point=[0.0, 0.04, -0.9], direction=[0, 1, 0], frame=Frame.ROCKET)
    torque, notes = fin_hinge_torque(hinge, legacy, np.zeros(3), [])
    assert math.isnan(torque.torque_nm)
    assert any("WALL_FINS" in note and "remesh" in note for note in notes)

    named = hinge.model_copy(update={"marker": "WALL_FIN_9"})
    torque, notes = fin_hinge_torque(named, legacy, np.zeros(3), [])
    assert math.isnan(torque.torque_nm)
    assert any("WALL_FIN_9" in note for note in notes)


# ---------------------------------------------------------------------------
# 2. One marker per fin reaches the solver configuration
# ---------------------------------------------------------------------------


def test_every_fin_marker_is_a_wall_plotted_and_monitored(tmp_path):
    names = ["WALL_ROCKET", "WALL_FIN_1", "WALL_FIN_2", "WALL_FIN_3", "WALL_FIN_4"]
    mesh = write_mesh(tmp_path, list(reversed(names)))
    assert wall_markers_of_mesh(mesh) == tuple(names)
    run(tmp_path, request(), breakdown({"cd": 0.4, "cfx": 0.4}, {}), mesh)
    settings = parse_config((tmp_path / "run" / "solver.cfg").read_text())
    for key in ("MARKER_HEATFLUX", "MARKER_PLOTTING", "MARKER_MONITORING", "MARKER_WALL_FUNCTIONS"):
        for name in names:
            assert name in settings[key], (key, name)
    assert settings["WRT_FORCES_BREAKDOWN"] == "YES"
    assert "AERO_COEFF_SURF" in settings["HISTORY_OUTPUT"]


def test_a_legacy_mesh_with_wall_fins_still_configures(tmp_path):
    mesh = write_mesh(tmp_path, ["WALL_ROCKET", "WALL_FINS"])
    run(tmp_path, request(), breakdown({"cd": 0.4, "cfx": 0.4}, {}), mesh)
    settings = parse_config((tmp_path / "run" / "solver.cfg").read_text())
    assert "WALL_FINS" in settings["MARKER_MONITORING"]
    assert read_mesh_info(mesh)["fin_markers"] == []


# ---------------------------------------------------------------------------
# 4. Moments about the CG, coefficients and the static margin
# ---------------------------------------------------------------------------


def stable_rocket_output(
    flow: FlowParams, cp_behind_nose: float = 0.8, origin=(0.0, 0.0, 0.0)
) -> tuple[str, np.ndarray, np.ndarray]:
    """Totals for a normal force at a known station on the axis.

    The moment is about ``origin`` (solver frame): SU2's REF_ORIGIN_MOMENT.
    """
    q = q_of(flow)
    normal = np.array(to_solver([20.0, 0.0, 0.0]))  # +X rocket: lift at +alpha
    drag = np.array([5.0, 0.0, 0.0])  # solver +X, along the axis
    force = normal + drag
    point = np.array([cp_behind_nose, 0.0, 0.0])  # solver frame, on the axis
    moment = np.cross(point - np.asarray(origin), force)
    return breakdown(coefficients_for(force, moment, q), {}), force, moment


def test_moments_about_the_cg_and_the_static_margin(tmp_path):
    cg = [0.0, 0.0, -0.6]
    text, force, _ = stable_rocket_output(FLOW, cp_behind_nose=0.8, origin=to_solver(cg))
    mesh = write_mesh(tmp_path, ["WALL_ROCKET"])
    result = run(tmp_path, request(reference=ReferenceValues(cg_rocket_m=cg)), text, mesh)

    q = q_of(FLOW)
    # 20 N along +X acting 0.2 m behind the CG: M_y = -0.2 * 20 = -4 N m.
    assert result.moment_reference_rocket_m == pytest.approx(cg)
    assert result.moment_rocket_nm[1] == pytest.approx(-4.0, rel=1e-6)
    assert result.moment_rocket_nm[0] == pytest.approx(0.0, abs=1e-9)
    assert result.cm_pitch_rocket == pytest.approx(-4.0 / (q * AREA * LENGTH), rel=1e-6)
    assert result.cm_pitch_rocket < 0.0  # positive alpha, CP behind CG: stable
    assert result.cn_normal == pytest.approx(20.0 / (q * AREA), rel=1e-6)
    assert result.center_of_pressure_rocket[2] == pytest.approx(-0.8, rel=1e-6)
    diameter = math.sqrt(4 * AREA / math.pi)
    assert result.static_margin_cal == pytest.approx(0.2 / diameter, rel=1e-6)
    # The CG becomes SU2's moment origin too.
    settings = parse_config((tmp_path / "run" / "solver.cfg").read_text())
    assert float(settings["REF_ORIGIN_MOMENT_X"]) == pytest.approx(0.6)


def test_a_cp_ahead_of_the_cg_is_a_negative_margin(tmp_path):
    text, _, _ = stable_rocket_output(FLOW, cp_behind_nose=0.4, origin=to_solver([0, 0, -0.6]))
    mesh = write_mesh(tmp_path, ["WALL_ROCKET"])
    result = run(tmp_path, request(reference=ReferenceValues(cg_rocket_m=[0, 0, -0.6])), text, mesh)
    assert result.static_margin_cal < 0.0
    assert result.cm_pitch_rocket > 0.0


def test_positive_alpha_gives_force_along_rocket_plus_x(tmp_path):
    """The sign convention the whole fin module rests on."""
    from backend.aero_solver import _body_forces_from_wind_axes

    solver_force = _body_forces_from_wind_axes(drag_n=1.0, lift_n=10.0, sideforce_n=0.0, flow=FLOW)
    assert to_rocket(solver_force)[0] > 0.0


def test_per_marker_loads_come_back_in_rocket_axes(tmp_path):
    q = q_of(FLOW)
    fin_force = np.array(to_solver([3.0, 0.0, -1.0]))
    text = breakdown({"cd": 0.4, "cfx": 0.4}, {"WALL_FIN_2": coefficients_for(fin_force, np.zeros(3), q)})
    mesh = write_mesh(tmp_path, ["WALL_ROCKET", "WALL_FIN_2"], cruciform_markers())
    result = run(tmp_path, request(), text, mesh)
    loads = {item.marker: item for item in result.per_marker}
    assert loads["WALL_FIN_2"].force_rocket_n == pytest.approx([3.0, 0.0, -1.0], rel=1e-6, abs=1e-9)
    assert loads["WALL_FIN_2"].azimuth_deg == pytest.approx(90.0)


# ---------------------------------------------------------------------------
# 5. The centre of pressure with fins deflected
# ---------------------------------------------------------------------------


def test_deflected_fins_at_zero_alpha_have_a_centre_of_pressure(tmp_path):
    flow = FLOW.model_copy(update={"aoa_deg": 0.0})
    text, _, _ = stable_rocket_output(flow, cp_behind_nose=0.9)
    deflected = write_mesh(tmp_path, ["WALL_ROCKET", "WALL_FIN_2"], cruciform_markers(), {"WALL_FIN_2": 5.0})
    result = run(tmp_path, request(flow=flow), text, deflected)
    assert result.center_of_pressure_rocket[2] == pytest.approx(-0.9, rel=1e-6)
    assert result.fin_deflections_deg["WALL_FIN_2"] == 5.0

    # The same output on an undeflected mesh stays "undefined": there the
    # side force is noise.
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain = write_mesh(plain_dir, ["WALL_ROCKET"])
    result = run(plain_dir, request(flow=flow), text, plain)
    assert math.isnan(result.center_of_pressure_rocket[2])


def test_a_pure_roll_command_has_a_moment_but_no_centre_of_pressure(tmp_path):
    flow = FLOW.model_copy(update={"aoa_deg": 0.0})
    q = q_of(flow)
    force = np.array([5.0, 0.0, 0.0])  # drag only
    moment = np.array([-0.3, 0.0, 0.0])  # about solver X: the rocket's roll axis
    text = breakdown(coefficients_for(force, moment, q), {})
    markers = cruciform_markers()
    mesh = write_mesh(tmp_path, ["WALL_ROCKET"], markers, {m.name: 5.0 for m in markers})
    result = run(tmp_path, request(flow=flow), text, mesh)
    assert math.isnan(result.center_of_pressure_rocket[2])
    # Solver X is rocket -Z, so a moment of -0.3 about solver X is +0.3 roll.
    assert result.moment_rocket_nm[2] == pytest.approx(0.3, rel=1e-6)
    assert any("pure roll" in note for note in result.notes)


def test_the_control_increment_against_the_undeflected_run(tmp_path):
    flow = FLOW.model_copy(update={"aoa_deg": 0.0})
    q = q_of(flow)
    base_force = np.array([5.0, 0.0, 0.0])
    base = breakdown(coefficients_for(base_force, np.zeros(3), q), {})
    # The deflection adds 2 N along rocket +X acting 0.95 m behind the nose.
    extra_force = np.array(to_solver([2.0, 0.0, 0.0]))
    extra_moment = np.cross([0.95, 0.0, 0.0], extra_force)
    deflected = breakdown(coefficients_for(base_force + extra_force, extra_moment, q), {})

    mesh = write_mesh(tmp_path, ["WALL_ROCKET"])
    reference = run(tmp_path, request(flow=flow), base, mesh, sim_id="undeflected")
    other = tmp_path / "deflected"
    other.mkdir()
    mesh2 = write_mesh(other, ["WALL_ROCKET"], cruciform_markers(), {"WALL_FIN_2": 5.0})
    result = run(other, request(flow=flow), deflected, mesh2, reference_result=reference)

    increment = result.control_increment
    assert increment is not None and increment.reference_sim_id == "undeflected"
    assert increment.delta_force_rocket_n == pytest.approx([2.0, 0.0, 0.0], abs=1e-9)
    assert increment.delta_cn == pytest.approx(2.0 / (q * AREA), rel=1e-6)
    assert increment.point_of_action_rocket_m[2] == pytest.approx(-0.95, rel=1e-6)
    # Not comparable at another alpha: no increment rather than a wrong one.
    assert control_increment(result, reference.model_copy(update={"aoa_deg": 3.0})) is None


# ---------------------------------------------------------------------------
# 7. Averaging an oscillating solution
# ---------------------------------------------------------------------------


def oscillating_history(rows: int = 600, amplitude: float = 0.05) -> str:
    header = ['"Inner_Iter"', '"rms[Rho]"', '"CD"', '"CL"', '"CSF"', '"CFx"', '"CFy"',
              '"CFz"', '"CMx"', '"CMy"', '"CMz"', '"CFx(WALL_FIN_1)"', '"CFy(WALL_FIN_1)"',
              '"CFz(WALL_FIN_1)"', '"CMx(WALL_FIN_1)"', '"CMy(WALL_FIN_1)"', '"CMz(WALL_FIN_1)"']
    lines = [",".join(header)]
    for i in range(rows):
        wobble = amplitude * math.sin(2 * math.pi * i / 50.0)
        cfx = 0.40 + wobble
        cfz = 0.25 + 0.5 * wobble
        values = [i, -3.0, cfx, cfz, 0.0, cfx, 0.0, cfz, 0.0, -0.05 - 0.1 * wobble, 0.0,
                  0.02 + wobble, 0.0, 0.01, 0.0, 0.0, 0.001]
        lines.append(",".join(f"{v}" for v in values))
    return "\n".join(lines) + "\n"


def test_history_statistics_and_per_marker_columns(tmp_path):
    path = tmp_path / "history.csv"
    path.write_text(oscillating_history())
    history = parse_history_csv(path)
    means, amplitudes = window_statistics({"cfx": history["cfx"]}, 500)
    assert means["cfx"] == pytest.approx(0.40, abs=1e-3)
    assert amplitudes["cfx"] == pytest.approx(0.10, rel=0.02)
    per_marker = history_per_marker(history, ["WALL_FIN_1"])
    assert set(per_marker["WALL_FIN_1"]) >= {"cfx", "cfy", "cfz", "cmx", "cmy", "cmz"}


def test_forces_are_averaged_over_the_window_with_the_amplitude(tmp_path):
    q = q_of(FLOW)
    # The breakdown holds the LAST iteration -- a crest of the oscillation.
    last = breakdown({"cd": 0.45, "cfx": 0.45, "cfz": 0.275, "cmy": -0.1, "cl": 0.275},
                     {"WALL_FIN_1": {"cfx": 0.07, "cfz": 0.01, "cmz": 0.001}})
    mesh = write_mesh(tmp_path, ["WALL_ROCKET", "WALL_FIN_1"], cruciform_markers())
    solver = SolverParams(mpi_ranks=1, force_stabilization_window=10, averaging_window_iterations=500)
    result = run(tmp_path, request(solver=solver), last, mesh,
                 extra={"history.csv": oscillating_history()})
    assert result.averaged_iterations == 500
    assert result.cd == pytest.approx(0.40, abs=1e-3)
    assert result.oscillation_amplitude["cfx"] == pytest.approx(0.10, rel=0.02)
    assert "cp_z_m" in result.oscillation_amplitude
    fin = next(item for item in result.per_marker if item.marker == "WALL_FIN_1")
    assert fin.force_rocket_n[2] == pytest.approx(-0.02 * q * AREA, rel=0.05)
    assert any("averages over the last 500" in note for note in result.notes)


def test_the_averaged_cp_must_settle_for_an_early_stop():
    def feed(rows, drift_per_row):
        parser = SU2OutputParser()
        parser.feed(SCREEN_HEADER)
        for i in range(rows):
            wobble = 0.05 * math.sin(2 * math.pi * i / 40.0)
            parser.feed(
                "|{:12d}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|{:12.6f}|".format(
                    i, -3.0, -4.0, 0.3, 0.4 + wobble, 0.0, 0.0, -0.3 - drift_per_row * i, 0.0
                )
            )
        return parser

    def cp(record):
        return -record.get("cmy") / record.get("cl")  # x_cp of a normal force

    steady = ConvergenceMonitor(force_window=10_000, mean_window=200, cp_of=cp, cp_lag=200,
                                cp_tolerance_m=0.001, minimum_iterations=10)
    assert steady.should_stop(feed(600, 0.0))
    assert "average" in steady.reason

    moving = ConvergenceMonitor(force_window=10_000, mean_window=200, cp_of=cp, cp_lag=200,
                                cp_tolerance_m=0.001, minimum_iterations=10)
    assert not moving.should_stop(feed(600, 1e-4))
    assert cp_mean_drift(np.arange(10.0), 3, 2) == pytest.approx(2.0)


# ---------------------------------------------------------------------------
# 3. Deflection as geometry: models, sign, cache key
# ---------------------------------------------------------------------------


def test_cad_frame_hinges_cannot_reach_the_solver():
    hinge = HingeAxis(name="h", point=[1, 2, 3], direction=[0, 1, 0], frame=Frame.CAD)
    with pytest.raises(ValueError, match="CAD coordinates"):
        hinge.solver_point()
    deflection = FinDeflection(hinge=hinge, angle_deg=5.0)
    assert deflection.name == "h"
    with pytest.raises(ValueError):
        FinDeflection(hinge=hinge, angle_deg=60.0)


def test_deflection_changes_the_mesh_cache_key(tmp_path):
    import mcp_server

    step = str(tmp_path / "r.step")
    plain = GeometryParams(step_file_path=step)
    turned = plain.model_copy(update={"fin_deflections": [FinDeflection(
        hinge=HingeAxis(name="f", point=[0, 0.04, -0.9], direction=[0, 1, 0], frame=Frame.ROCKET),
        angle_deg=5.0,
    )]})
    other = turned.model_copy(update={"fin_deflections": [
        turned.fin_deflections[0].model_copy(update={"angle_deg": -5.0})
    ]})
    keys = {json.dumps(mcp_server._geometry_key(g)) for g in (plain, turned, other)}
    assert len(keys) == 3
    # An undeflected geometry keeps the key it always had.
    assert len(mcp_server._geometry_key(plain)) == 4


def test_mode_gains_follow_the_sign_convention():
    from backend.control_sweep import cruciform_fins, mode_gains

    fins = cruciform_fins(-0.9, 0.04)
    pitch = mode_gains(fins, "pitch")
    assert pitch == {"fin_000": 0.0, "fin_090": 1.0, "fin_180": 0.0, "fin_270": -1.0}
    yaw = mode_gains(fins, "yaw")
    assert yaw == {"fin_000": -1.0, "fin_090": 0.0, "fin_180": 1.0, "fin_270": 0.0}
    assert set(mode_gains(fins, "roll").values()) == {1.0}
    assert mode_gains(fins, "single", ["fin_090"])["fin_090"] == 1.0
