"""The modelled skin friction of low-Mach runs."""

from __future__ import annotations

import math

import numpy as np
import pytest

from backend.aero_solver import run_aero_case
from backend.runner import FakeRunner
from backend.skin_friction import friction_coefficients, plate_friction_coefficient
from backend.su2_mesh import VTK_TETRA, VTK_TRIANGLE, SU2Mesh
from backend.su2_parser import parse_friction_breakdown
from core.models import AeroRunRequest, FlowParams
from tests.test_aero_solver import FORCES_BREAKDOWN, make_request, screen_rows

LENGTH, WIDTH, THICKNESS = 1.0, 0.4, 0.002
SPEED, DENSITY, VISCOSITY = 50.0, 1.225, 1.46e-5


def plate_mesh(path, marker="WALL_ROCKET", cells=60) -> SU2Mesh:
    """A thin plate along the flow, its surface triangulated."""
    points, triangles = [], []

    def sheet(corner, along, across, n, m):
        start = len(points)
        for i in range(n + 1):
            for j in range(m + 1):
                points.append(corner + along * i / n + across * j / m)
        for i in range(n):
            for j in range(m):
                a = start + i * (m + 1) + j
                b, c, d = a + m + 1, a + m + 2, a + 1
                triangles.extend([(a, b, c), (a, c, d)])

    x, y, z = np.diag([LENGTH, WIDTH, THICKNESS])
    zero = np.zeros(3)
    # Every sheet wound with its normal outwards.
    sheet(z, x, y, cells, 4)
    sheet(zero, y, x, 4, cells)
    sheet(zero, z, y, 1, 4)
    sheet(x, y, z, 4, 1)
    sheet(zero, x, z, cells, 1)
    sheet(y, z, x, 1, cells)
    mesh = SU2Mesh(points=np.array(points))
    mesh.add_volume(VTK_TETRA, np.array([[0, 1, 5, 300]]))
    mesh.add_marker(marker, VTK_TRIANGLE, np.array(triangles))
    mesh.write(path)
    return mesh


def write_surface(path, mesh, pressure) -> None:
    rows = ['"PointID","x","y","z","Pressure"']
    rows += [
        f"{i},{x:.9g},{y:.9g},{z:.9g},{p:.9g}"
        for i, ((x, y, z), p) in enumerate(zip(mesh.points, pressure))
    ]
    path.write_text("\n".join(rows) + "\n")


def solve(tmp_path, pressure=0.0, **mesh_options):
    mesh = plate_mesh(tmp_path / "mesh.su2", **mesh_options)
    write_surface(tmp_path / "surface_flow.csv", mesh, np.full(mesh.node_count, pressure))
    return friction_coefficients(
        tmp_path / "mesh.su2",
        tmp_path / "surface_flow.csv",
        direction=np.array([1.0, 0.0, 0.0]),
        speed_ms=SPEED,
        density_kg_m3=DENSITY,
        kinematic_viscosity_m2_s=VISCOSITY,
        reference_area_m2=2.0 * LENGTH * WIDTH,
        reference_length_m=LENGTH,
        moment_origin=np.zeros(3),
    )


@pytest.mark.parametrize("marker", ["WALL_ROCKET", "WALL_FIN_1"])
def test_a_flat_plate_gets_the_plate_law(tmp_path, marker):
    """The integrated drag of a plate is the textbook turbulent value."""
    loads = solve(tmp_path, marker=marker)[marker]
    reynolds = SPEED * LENGTH / VISCOSITY
    # Prandtl-Schlichting for the whole plate: 0.455 / log10(Re)^2.58.
    assert loads["cfx"] == pytest.approx(0.455 / math.log10(reynolds) ** 2.58, rel=0.05)
    assert loads["cfz"] == pytest.approx(0.0, abs=1e-6)


def test_faster_flow_over_a_low_pressure_surface_rubs_harder(tmp_path):
    base = solve(tmp_path)["WALL_ROCKET"]["cfx"]
    q = 0.5 * DENSITY * SPEED**2
    assert 1.7 * base < solve(tmp_path, pressure=-q)["WALL_ROCKET"]["cfx"] < 2.0 * base
    # Stagnant flow has nothing to rub with.
    assert solve(tmp_path, pressure=q)["WALL_ROCKET"]["cfx"] == pytest.approx(0.0)


def test_a_surface_from_another_mesh_is_refused(tmp_path):
    mesh = plate_mesh(tmp_path / "mesh.su2")
    mesh.points[:, 0] += 0.1
    write_surface(tmp_path / "surface_flow.csv", mesh, np.zeros(mesh.node_count))
    with pytest.raises(ValueError, match="not from this mesh"):
        friction_coefficients(
            tmp_path / "mesh.su2", tmp_path / "surface_flow.csv",
            direction=np.array([1.0, 0.0, 0.0]), speed_ms=SPEED, density_kg_m3=DENSITY,
            kinematic_viscosity_m2_s=VISCOSITY, reference_area_m2=1.0,
            reference_length_m=1.0, moment_origin=np.zeros(3),
        )


def test_the_plate_law_is_the_published_one():
    # Schlichting, local friction at Re = 1e6 and 1e7.
    assert plate_friction_coefficient(1e6) == pytest.approx(0.00375, rel=0.02)
    assert plate_friction_coefficient(1e7) == pytest.approx(0.00260, rel=0.02)


def test_friction_is_read_from_the_breakdown(tmp_path):
    path = tmp_path / "forces_breakdown.dat"
    path.write_text(FORCES_BREAKDOWN)
    friction = parse_friction_breakdown(path)
    assert friction[""]["cd"] == pytest.approx(0.126)
    assert friction["WALL_FIN_1"]["cfx"] == pytest.approx(0.0123)


def test_a_low_mach_run_reports_pressure_plus_modelled_friction(tmp_path):
    """The solver's own friction is replaced, not added to."""
    mesh = plate_mesh(tmp_path / "mesh.su2")
    write_surface(tmp_path / "s.csv", mesh, np.zeros(mesh.node_count))
    # The plate has no cells behind its faces; keep the repair from dropping them.
    (tmp_path / "mesh.su2.checked").write_text("ok\n")
    runner = FakeRunner(
        lines=screen_rows(120),
        artifacts={
            "forces_breakdown.dat": FORCES_BREAKDOWN,
            "surface_flow.csv": (tmp_path / "s.csv").read_text(),
        },
    )
    request: AeroRunRequest = make_request(flow=FlowParams(velocity_value=0.1))
    result = run_aero_case(
        request, mesh_path=tmp_path / "mesh.su2", working_directory=tmp_path / "run",
        runner=runner, reference_area_m2=0.8, reference_length_m=1.0,
    )
    # 0.42 in all, of which 0.126 was the solver's friction.
    friction = result.cd - (0.42 - 0.126)
    reynolds = 0.1 * 340.29 * LENGTH / VISCOSITY
    assert friction == pytest.approx(0.455 / math.log10(reynolds) ** 2.58, rel=0.05)
    assert any("plate law" in note for note in result.notes)
