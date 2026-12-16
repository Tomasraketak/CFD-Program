"""The fin, CG and averaging controls of the Aerodynamics tab."""

from __future__ import annotations

import math
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.frames import Frame  # noqa: E402
from core.models import (  # noqa: E402
    AeroResult,
    FinDeflection,
    GeometryParams,
    HingeAxis,
    HingeTorqueResult,
    MarkerLoads,
)
from core.project import Project  # noqa: E402
from core.store import RunStore  # noqa: E402

pytest.importorskip("PySide6")
from gui.fin_controls import result_rows  # noqa: E402
from gui.main_window import AerodynamicsTab, _parse_points, build_application  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    app = build_application([])
    yield app
    app.processEvents()


@pytest.fixture
def tab(qt_app, store: RunStore):
    widget = AerodynamicsTab(store)
    widget.step_path.setText("/models/rocket.step")
    yield widget
    widget.deleteLater()


def test_fins_cg_and_averaging_reach_the_models(tab):
    tab.fin_table._add_cruciform()
    tab.fin_table.table.item(1, 7).setText("5")
    tab.fin_points.setText("0.06, 0, -0.9; 0, 0.06, -0.9")
    tab.use_cg.setChecked(True)
    tab.cg_point.set_value((0.0, 0.0, -0.62))
    tab.averaging.setValue(500)
    tab.hinge_marker.addItem("WALL_FIN_2", "WALL_FIN_2")
    tab.hinge_marker.setCurrentIndex(1)

    geometry = tab.geometry_params()
    assert len(geometry.fin_deflections) == 4
    assert geometry.fin_deflections[1].angle_deg == 5.0
    assert geometry.fin_deflections[1].hinge.frame is Frame.ROCKET
    assert geometry.fin_points == [[0.06, 0.0, -0.9], [0.0, 0.06, -0.9]]
    assert tab.reference_values().cg_rocket_m == [0.0, 0.0, -0.62]
    assert tab.solver_params().averaging_window_iterations == 500
    assert tab.hinge_axes()[0].marker == "WALL_FIN_2"


def test_the_project_round_trips_fins_and_cg(tab, qt_app, store):
    tab.fin_table.add_fin(FinDeflection(
        hinge=HingeAxis(name="up", point=[0, 0.04, -1.1], direction=[0, 1, 0], frame=Frame.ROCKET),
        angle_deg=-7.0, solid_index=3,
    ))
    tab.use_cg.setChecked(True)
    tab.cg_point.set_value((0.0, 0.0, -0.5))
    project = Project()
    tab.write_to_project(project)
    restored = AerodynamicsTab(store)
    restored.apply_project(Project.model_validate(project.model_dump()))
    fins = restored.fin_table.value()
    assert fins[0].angle_deg == -7.0 and fins[0].solid_index == 3
    assert restored.reference_values().cg_rocket_m == [0.0, 0.0, -0.5]
    restored.deleteLater()


def test_the_results_table_shows_moments_margin_and_fins(tab):
    result = AeroResult(
        sim_id="s", mesh_id="m", mach=0.15, speed_ms=50, aoa_deg=4, sideslip_deg=0,
        dynamic_pressure_pa=1500, reference_area_m2=0.005, reference_length_m=0.08,
        force_x_n=5, force_y_n=0, force_z_n=20, drag_n=5, lift_n=20, sideforce_n=0,
        cd=0.6, cl=2.6, cs=0, cm_pitch=-0.5, center_of_pressure=[0.8, 0, 0],
        force_rocket_n=[20, 0, -5], center_of_pressure_rocket=[0, 0, -0.8],
        moment_rocket_nm=[0, -4, 0.1], cl_roll=0.1, cm_pitch_rocket=-0.6, cn_yaw=0,
        static_margin_cal=2.5,
        hinge_torques=[HingeTorqueResult(name="fin", torque_nm=math.nan,
                                         moment_vector_nm=[math.nan] * 3, marker=None)],
        per_marker=[MarkerLoads(marker="WALL_FIN_2", force_rocket_n=[1, 0, 0],
                                moment_rocket_nm=[0, -0.3, 0], azimuth_deg=90)],
        iterations=100, final_residual_rho=-6, converged=True, wall_time_s=1,
    )
    rows = {name: value for name, value, _ in result_rows(result)}
    assert rows["Static margin"] == "2.50"
    assert rows["Hinge torque fin"] == "undefined"
    assert "WALL_FIN_2 force" in rows
    tab.show_result(result)
    assert tab.result_table.rowCount() == len(result_rows(result))


def test_fin_points_are_parsed_or_refused():
    assert _parse_points("") == []
    with pytest.raises(ValueError, match="three coordinates"):
        _parse_points("1, 2")
