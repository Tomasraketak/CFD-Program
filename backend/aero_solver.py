"""Aerodynamic simulation: run SU2 and reduce its output to engineering data.

The solver itself is only half the job. What the operator needs is dimensional
forces, the centre of pressure, and the torque a servo must hold against at
each fin hinge. Those reductions are implemented here, with the geometry done
explicitly rather than leaning on SU2's own moment output, because the hinge
axis is an arbitrary line that SU2 knows nothing about.

Conventions
-----------
* Frames: see :mod:`core.frames`. Results are reported in the rocket frame
  (nose along +Z). A positive angle of attack produces a force along rocket
  +X; a positive sideslip one along rocket +Y.
* Moments are ``M = sum (r - P) x F`` about the reference point ``P`` (the
  centre of gravity when given). In the rocket frame M_z is roll, M_y pitch
  and M_x yaw. A statically stable rocket at positive alpha has M_y < 0
  (C_m_alpha < 0) and at positive sideslip M_x > 0 (C_n_beta > 0).
* A hinge torque is integrated from the forces on that fin's OWN surface
  marker, transferred to the hinge point and projected on the hinge
  direction (right-hand rule). The whole-rocket force never enters it.
* Fin deflection: positive is right-handed about the hinge axis pointing out
  of the body (see :class:`core.models.FinDeflection`).
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from backend.runner import RunOutcome, SolverFailedError, SolverRunner, SolverTimeoutError
from backend.mesh_info import read_mesh_info
from backend.skin_friction import friction_coefficients
from backend.su2_config import (
    INCOMPRESSIBLE_MACH_MAX,
    build_config_for_request,
    solver_moment_origin,
    solves_incompressible,
    wall_markers_of_mesh,
    write_config,
)
from backend.su2_mesh import MeshAssemblyError
from backend.su2_parser import (
    AVERAGED_COEFFICIENTS,
    ConvergenceMonitor,
    SU2OutputParser,
    cp_mean_drift,
    history_per_marker,
    parse_forces_breakdown,
    parse_forces_breakdown_per_marker,
    parse_friction_breakdown,
    parse_history_csv,
    relative_residual_drop,
    window_statistics,
)

# A solve reported as converged must have run at least this long; below it
# the forces have not formed, whatever the residual says.
MIN_CONVERGED_ITERATIONS = 100

# Below this Mach number a result carries a warning about its accuracy.
LOW_MACH_LIMIT = 0.3
from core.frames import Frame, to_rocket, to_solver
from core.models import (
    RELIABLE_ANGLE_DEG,
    AeroResult,
    ControlIncrement,
    FinMarkerInfo,
    MarkerLoads,
    ConvectiveScheme,
    AeroRunRequest,
    HingeAxis,
    HingeTorqueResult,
    ReferenceValues,
    SolverParams,
)
from core.units import dynamic_pressure

# Name of the config file written into each run directory. The rescue stages
# get their own names rather than overwriting this, so a post-mortem shows
# what was actually run at each attempt.
CONFIG_FILENAME = "solver.cfg"
# How the first-order rescue stage ramps its CFL: slowly, and not far. It is
# there to put a plausible flow field in place, not to converge quickly.
RESCUE_CFL_GROWTH = 1.05
RESCUE_CFL_MAX = 10.0

RESCUE_A_CONFIG_FILENAME = "solver_stage_a.cfg"
RESCUE_B_CONFIG_FILENAME = "solver_stage_b.cfg"
FORCES_BREAKDOWN_FILENAME = "forces_breakdown.dat"

# SU2 writes its restart here; stage B reads a copy under a distinct name.
# Aliasing the two usually works serially and is one MPI-IO ordering change
# away from reading a file that was just truncated.
RESTART_FILENAME = "restart_flow.dat"
SOLUTION_FILENAME = "solution_flow.dat"

# Marker emitted on the line stream when a rescue stage begins, so the live
# residual plot can start a new series instead of drawing a sawtooth when the
# iteration counter restarts at 1.
STAGE_MARKER_PREFIX = "### AeroThermalStudio stage:"


class AeroSolverError(RuntimeError):
    """Raised when an aerodynamic run cannot be completed or interpreted."""


# ---------------------------------------------------------------------------
# Geometric reductions
# ---------------------------------------------------------------------------


def transfer_moment(
    moment_about_origin: np.ndarray,
    force: np.ndarray,
    origin: np.ndarray,
    new_point: np.ndarray,
) -> np.ndarray:
    """Transfer a moment to a different reference point.

    ``M_new = M_old + (r_old - r_new) x F``

    SU2 reports moments about the configured reference origin. A fin hinge is
    somewhere else entirely, and the torque a servo feels is the moment about
    *that* line, so the parallel-axis transfer is not optional.

    Parameters
    ----------
    moment_about_origin:
        Moment vector about ``origin``, N m.
    force:
        Total force vector, N.
    origin:
        Point the moment is currently referenced to.
    new_point:
        Point to transfer the moment to.

    Returns
    -------
    ndarray
        Moment vector about ``new_point``, N m.
    """
    offset = np.asarray(origin, dtype=float) - np.asarray(new_point, dtype=float)
    return np.asarray(moment_about_origin, dtype=float) + np.cross(
        offset, np.asarray(force, dtype=float)
    )


def hinge_torque(
    moment_about_origin: np.ndarray,
    force: np.ndarray,
    moment_origin: np.ndarray,
    hinge: HingeAxis,
    marker: str | None = None,
) -> HingeTorqueResult:
    """Scalar servo torque about a fin hinge axis.

    The moment is transferred to the hinge point and then projected onto the
    hinge direction. Only the component along the axis can drive rotation; the
    perpendicular components are reacted by the bearing.

    The force and moment passed in must be those on the fin's own surface
    (see :func:`fin_hinge_torque`). Fed the whole rocket's, as this function
    once was, it returns the moment of the body's drag about the hinge line
    -- a number with no relation to what the servo holds.

    Parameters
    ----------
    moment_about_origin:
        Aerodynamic moment of the fin about ``moment_origin``, N m.
    force:
        Aerodynamic force on the fin, N.
    moment_origin:
        Point the supplied moment refers to.
    hinge:
        The hinge axis, giving a point and a direction.

    Returns
    -------
    HingeTorqueResult
        The scalar torque and the full moment vector about the hinge point.
    """
    # The forces and moments are in the solver frame; the hinge may have
    # been given in the rocket frame. The scalar torque is the same in both,
    # but only if point and direction are brought across first.
    point = np.asarray(hinge.solver_point(), dtype=float)
    direction = np.asarray(hinge.solver_direction(), dtype=float)
    moment_at_hinge = transfer_moment(
        moment_about_origin, force, moment_origin, point
    )
    moment_vector = (
        to_rocket(moment_at_hinge)
        if hinge.frame is Frame.ROCKET
        else [float(v) for v in moment_at_hinge]
    )
    return HingeTorqueResult(
        name=hinge.name,
        torque_nm=float(np.dot(moment_at_hinge, direction)),
        moment_vector_nm=moment_vector,
        frame=hinge.frame,
        marker=marker,
    )


def _distance_to_ray(point: np.ndarray, start: np.ndarray, direction: np.ndarray) -> float:
    offset = np.asarray(point, float) - np.asarray(start, float)
    along = float(np.dot(offset, direction))
    if along < 0.0:
        return float(np.linalg.norm(offset))
    return float(np.linalg.norm(offset - along * direction))


def _distance_to_line(point: np.ndarray, line_point: np.ndarray, direction: np.ndarray) -> float:
    offset = np.asarray(point, float) - np.asarray(line_point, float)
    direction = np.asarray(direction, float) / np.linalg.norm(direction)
    return float(np.linalg.norm(offset - np.dot(offset, direction) * direction))


def select_fin_marker(
    hinge: HingeAxis, fin_markers: list[FinMarkerInfo]
) -> tuple[FinMarkerInfo | None, str]:
    """The fin marker a hinge axis belongs to, chosen by geometry.

    The fin whose surface centroid lies closest to the hinge line is taken.
    A radial axis passes through the fin it carries and well clear of the
    others (a cruciform set puts them 90 degrees away), so the choice is
    unambiguous in practice; when the two nearest are within 20 % of each
    other the note says so.
    """
    if not fin_markers:
        return None, ""
    point = np.asarray(to_rocket(hinge.solver_point()), dtype=float)
    direction = np.asarray(to_rocket(hinge.solver_direction()), dtype=float)
    direction = direction / np.linalg.norm(direction)
    # A radial line through one fin also passes through the fin opposite;
    # only the half running out of the body counts.
    radial = np.array([point[0], point[1], 0.0])
    if float(np.dot(direction, radial)) < 0.0:
        direction = -direction
    ranked = sorted(
        (
            (_distance_to_ray(np.asarray(info.centroid_rocket_m), point, direction), info)
            for info in fin_markers
        ),
        key=lambda pair: pair[0],
    )
    distance, chosen = ranked[0]
    note = (
        f"Hinge '{hinge.name}' had no marker; its torque was integrated over "
        f"{chosen.name} (azimuth {chosen.azimuth_deg:.0f} deg), the fin whose "
        f"centre lies nearest the axis ({distance * 1000:.1f} mm)."
    )
    if len(ranked) > 1 and ranked[1][0] < 1.2 * distance:
        note += (
            f" {ranked[1][1].name} is almost as close "
            f"({ranked[1][0] * 1000:.1f} mm); set the marker explicitly if that "
            "is the fin meant."
        )
    return chosen, note


def fin_hinge_torque(
    hinge: HingeAxis,
    marker_loads: dict[str, tuple[np.ndarray, np.ndarray]],
    moment_origin: np.ndarray,
    fin_markers: list[FinMarkerInfo] | None = None,
) -> tuple[HingeTorqueResult, list[str]]:
    """Torque about a hinge from the forces on that fin's surface alone.

    Parameters
    ----------
    hinge:
        The hinge axis. Its ``marker`` names the fin surface; without one the
        fin is chosen by :func:`select_fin_marker`.
    marker_loads:
        Marker name to ``(force, moment about moment_origin)``, solver frame,
        N and N m -- SU2's per-marker forces breakdown, dimensionalised.
    moment_origin:
        The point the per-marker moments refer to (SU2's REF_ORIGIN_MOMENT).
    fin_markers:
        Where each fin marker sits, from the mesh description.

    Returns
    -------
    tuple
        The torque, and notes for the result. When no fin surface can be
        identified the torque is NaN: a whole-rocket number in its place
        would look plausible and be wrong.
    """
    notes: list[str] = []
    marker = hinge.marker
    if marker is None:
        chosen, note = select_fin_marker(hinge, list(fin_markers or []))
        if chosen is not None:
            marker = chosen.name
            notes.append(note)
    if marker is None or marker not in marker_loads:
        if marker is None:
            legacy = [name for name in marker_loads if name.upper() == "WALL_FINS"]
            reason = (
                "this mesh has all fins in one marker (WALL_FINS); remesh to "
                "get one marker per fin"
                if legacy
                else "no fin marker could be identified for it (no per-fin "
                "markers in the mesh, or no forces per marker from the solver)"
            )
        else:
            reason = (
                f"the solver reported no forces for marker '{marker}' "
                f"(it reported: {', '.join(sorted(marker_loads)) or 'none'})"
            )
        notes.append(
            f"Hinge '{hinge.name}': torque not computed -- {reason}. It is "
            "never taken from the whole rocket."
        )
        nan = [math.nan, math.nan, math.nan]
        return (
            HingeTorqueResult(
                name=hinge.name,
                torque_nm=math.nan,
                moment_vector_nm=nan,
                frame=hinge.frame,
                marker=marker,
            ),
            notes,
        )
    force, moment = marker_loads[marker]
    return hinge_torque(moment, force, moment_origin, hinge, marker=marker), notes


def center_of_pressure(
    force: np.ndarray,
    moment_about_origin: np.ndarray,
    moment_origin: np.ndarray,
    axis: int = 0,
) -> np.ndarray:
    """Locate the centre of pressure along the body axis.

    The centre of pressure is where the resultant force produces no moment.
    That condition defines a line rather than a point, so the conventional
    choice is taken: the point on the body axis (``y = z = 0`` for a rocket)
    at the axial station where the transverse moments vanish.

    For a body aligned with +X, the station follows from the pitching moment
    and the normal force as ``x_cp = x_ref - M_y / F_z``.

    Parameters
    ----------
    force:
        Total aerodynamic force vector, N.
    moment_about_origin:
        Moment about ``moment_origin``, N m.
    moment_origin:
        Reference point of the moment.
    axis:
        Index of the body axis (0 for +X).

    Returns
    -------
    ndarray
        Centre-of-pressure coordinates. Non-finite where the transverse force
        is too small to define one, which is the honest answer at zero
        incidence on a symmetric body.
    """
    force = np.asarray(force, dtype=float)
    moment = np.asarray(moment_about_origin, dtype=float)
    origin = np.asarray(moment_origin, dtype=float)

    result = origin.astype(float).copy()
    # Transverse axes: the two that are not the body axis.
    transverse = [index for index in range(3) if index != axis]
    first, second = transverse

    normal_force = math.hypot(force[first], force[second])
    if normal_force < 1.0e-12:
        result[axis] = math.nan
        return result

    # Use whichever transverse component is better conditioned.
    if abs(force[second]) >= abs(force[first]):
        # x_cp = x_ref - M_y / F_z for axis=0, first=1 (y), second=2 (z).
        shift = -moment[first] / force[second]
    else:
        shift = moment[second] / force[first]

    result[axis] = origin[axis] + shift
    result[first] = 0.0
    result[second] = 0.0
    return result


@dataclass
class ForceSet:
    """Dimensional forces and moments recovered from coefficients."""

    force: np.ndarray
    moment: np.ndarray
    drag_n: float
    lift_n: float
    sideforce_n: float

    @property
    def magnitude_n(self) -> float:
        """Resultant force magnitude, N."""
        return float(np.linalg.norm(self.force))


def dimensionalise(
    coefficients: dict[str, float],
    dynamic_pressure_pa: float,
    reference_area_m2: float,
    reference_length_m: float,
) -> ForceSet:
    """Convert SU2 coefficients into dimensional forces and moments.

    Force coefficients scale by ``q * S``; moment coefficients additionally by
    the reference length.
    """
    scale = dynamic_pressure_pa * reference_area_m2
    moment_scale = scale * reference_length_m

    force = np.array(
        [
            coefficients.get("cfx", 0.0) * scale,
            coefficients.get("cfy", 0.0) * scale,
            coefficients.get("cfz", 0.0) * scale,
        ]
    )
    moment = np.array(
        [
            coefficients.get("cmx", 0.0) * moment_scale,
            coefficients.get("cmy", 0.0) * moment_scale,
            coefficients.get("cmz", 0.0) * moment_scale,
        ]
    )
    return ForceSet(
        force=force,
        moment=moment,
        drag_n=coefficients.get("cd", 0.0) * scale,
        lift_n=coefficients.get("cl", 0.0) * scale,
        sideforce_n=coefficients.get("cs", 0.0) * scale,
    )


# ---------------------------------------------------------------------------
# Running a case
# ---------------------------------------------------------------------------


def _repair_mesh_once(mesh_path: Path) -> str | None:
    """Repair a mesh SU2 would stop on, once per file, and say what changed.

    Meshes written by older versions can carry nodes or boundary faces that
    no cell uses; SU2 then stops with "Mismatch between NPOIN and number of
    points" on one rank and crashes (0xc0000005) on several. The check reads
    the whole file, so a marker next to it records that it was done.
    """
    marker = mesh_path.with_name(mesh_path.name + ".checked")
    if marker.is_file() and marker.stat().st_mtime >= mesh_path.stat().st_mtime:
        return None
    from backend.su2_mesh import repair_su2_file

    try:
        removed_nodes, removed_faces = repair_su2_file(mesh_path)
    except Exception:  # noqa: BLE001 - an unreadable file is SU2's to report
        return None
    try:
        marker.write_text("ok\n", encoding="ascii")
    except OSError:
        pass
    if removed_nodes or removed_faces:
        return (
            f"mesh repaired before solving: removed {removed_nodes} node(s) and "
            f"{removed_faces} boundary face(s) that no cell uses (SU2 stops or "
            "crashes on them)"
        )
    return None


def run_aero_case(
    request: AeroRunRequest,
    mesh_path: Path | str,
    working_directory: Path | str,
    runner: SolverRunner,
    reference_area_m2: float,
    reference_length_m: float,
    sim_id: str | None = None,
    on_iteration: callable | None = None,
    on_line: callable | None = None,
    reference_result: AeroResult | None = None,
) -> AeroResult:
    """Run one aerodynamic simulation point and reduce the results.

    Parameters
    ----------
    request:
        Flow conditions, solver settings and hinge axes.
    mesh_path:
        Path to the ``.su2`` mesh. Copied into the working directory if it is
        not already there, since SU2 resolves the mesh relative to its own
        working directory.
    working_directory:
        Directory the solver runs in and writes its outputs to.
    runner:
        Solver backend. Inject a ``FakeRunner`` to test without SU2.
    reference_area_m2, reference_length_m:
        Measured reference quantities, used unless overridden in the request.
    sim_id:
        Identifier recorded in the result.
    on_iteration:
        Called with each parsed :class:`IterationRecord`, for live plotting.
    on_line:
        Called with each raw output line.
    reference_result:
        An undeflected run at the same alpha and sideslip. When given, the
        result carries the control increment against it.

    Returns
    -------
    AeroResult
        Forces, coefficients, centre of pressure and hinge torques.
    """
    mesh_path = Path(mesh_path)
    working_directory = Path(working_directory)
    working_directory.mkdir(parents=True, exist_ok=True)

    if not mesh_path.is_file():
        raise AeroSolverError(f"mesh file not found: {mesh_path}")

    solver = request.solver
    started = time.perf_counter()
    notes: list[str] = []
    repair_note = _repair_mesh_once(mesh_path)
    if repair_note:
        notes.append(repair_note)

    local_mesh = working_directory / mesh_path.name
    if mesh_path.resolve() != local_mesh.resolve():
        local_mesh.write_bytes(mesh_path.read_bytes())
    mesh_info = read_mesh_info(mesh_path)
    declared = wall_markers_of_mesh(local_mesh)
    has_symmetry = _mesh_has_symmetry(local_mesh)

    def run_stage(
        stage_solver,
        config_name: str,
        allow_early_stop: bool,
        history_filename: str = "history",
        restart_from: str | None = None,
        write_frequency: int = 250,
    ) -> _StageOutcome:
        return _run_stage(
            request=request,
            solver=stage_solver,
            mesh_filename=local_mesh.name,
            reference_area_m2=reference_area_m2,
            reference_length_m=reference_length_m,
            working_directory=working_directory,
            runner=runner,
            config_name=config_name,
            allow_early_stop=allow_early_stop,
            history_filename=history_filename,
            restart_from=restart_from,
            write_frequency=write_frequency,
            on_line=on_line,
            on_iteration=on_iteration,
            wall_markers=declared,
            has_symmetry=has_symmetry,
        )

    try:
        stage = run_stage(solver, CONFIG_FILENAME, allow_early_stop=True)
    except SolverTimeoutError as error:
        # An MPI job that hangs before its first iteration -- a rank that
        # never joined, a stuck startup -- is not the case's fault, and on
        # the operator's machine a Mach 1.3 run did exactly that and then
        # ran cleanly when repeated by hand. Once, and only when nothing
        # was computed; a solve that stalls mid-run is a real problem.
        if error.limit != "stall" or _reported_iterations(error.tail):
            raise
        _announce(
            on_line,
            "retry",
            f"The solver produced no output for {error.limit_s:.0f} s before "
            "its first iteration; starting it again once.",
        )
        stage = run_stage(solver, CONFIG_FILENAME, allow_early_stop=True)
        startup_retried = True
    except SolverFailedError as error:
        # SU2 crashing while it distributes the partitions (MS-MPI reports
        # 0xc0000005 and "process exited without calling finalize") is a
        # crash, not an error SU2 explains; on the operator's machine it hit
        # every angle of a study. A single process skips the partitioning,
        # so one retry on one rank turns a lost case into a slower one. An
        # error SU2 itself reports ("Error in ...") is the case's and stands.
        ranks = int(solver.mpi_ranks or 1)
        if ranks <= 1 or _reported_iterations(error.tail) or _su2_reported_error(error.tail):
            raise
        message = (
            f"SU2 crashed on {ranks} MPI processes before its first iteration "
            f"(exit status {error.return_code}); it was run again on one "
            "process, which is slower but avoids the parallel partitioning."
        )
        _announce(on_line, "retry", message)
        solver = solver.model_copy(update={"mpi_ranks": 1})
        stage = run_stage(solver, CONFIG_FILENAME, allow_early_stop=True)
        notes.append(message)
        startup_retried = True
    else:
        startup_retried = False

    if stage.diverged:
        if not solver.rescue_on_divergence:
            raise AeroSolverError(
                f"the solve diverged ({stage.divergence_reason}). Automatic "
                "rescue is disabled; lower the CFL number, turn off MUSCL "
                "reconstruction, or refine the mesh."
            )
        stage, rescue_notes = _rescue(
            request=request,
            first_attempt=stage,
            working_directory=working_directory,
            run_stage=run_stage,
            on_line=on_line,
        )
        notes.extend(rescue_notes)

    wall_time = time.perf_counter() - started
    parser = stage.parser

    if parser.errors:
        raise AeroSolverError(
            "SU2 reported an error:\n" + "\n".join(parser.errors[:5])
        )
    if not parser.records:
        raise AeroSolverError(
            "no iteration history was parsed from the solver output; the run "
            "probably failed to start.\n" + "\n".join(stage.outcome.tail(15))
        )

    notes.extend(_warning_notes(parser))
    if solves_incompressible(request.flow.mach(), request.solver):
        notes.append(
            f"Mach {request.flow.mach():.2f} is below "
            f"{INCOMPRESSIBLE_MACH_MAX:g}, so this was solved incompressible "
            "(constant density)."
        )
    elif request.flow.mach() < LOW_MACH_LIMIT:
        notes.append(
            f"Mach {request.flow.mach():.2f} was solved compressible because a "
            "convective scheme was chosen by name. Below Mach "
            f"{LOW_MACH_LIMIT:g} that overstates drag several times; leave the "
            "scheme automatic to get the incompressible solver."
        )
    steepest = max(abs(request.flow.aoa_deg), abs(request.flow.sideslip_deg))
    if steepest > RELIABLE_ANGLE_DEG:
        notes.append(
            f"At {steepest:g} deg incidence the flow separates massively; a "
            "steady RANS solution of it is only indicative (beyond "
            f"+/-{RELIABLE_ANGLE_DEG:g} deg the forces can be well off)."
        )
    if startup_retried:
        notes.insert(
            0,
            "The first start of the solver hung before any iteration and was "
            "restarted automatically; the result is from the second start.",
        )

    if reached_iteration_limit(parser, request.solver.max_iterations):
        drop = relative_residual_drop(parser)
        fallen = f"; the residual fell {-drop:.1f} orders" if drop is not None else ""
        notes.append(
            f"Stopped at the iteration limit of {request.solver.max_iterations} "
            f"and taken as the result{fallen}. Raise the limit if the forces "
            "were still changing."
        )

    coefficients = _collect_coefficients(parser, working_directory)
    marker_coefficients = _collect_marker_coefficients(working_directory)
    averaging = _average_history(
        request, working_directory, coefficients, marker_coefficients,
        reference_length_m=request.reference.reference_length_m or reference_length_m,
    )
    notes.extend(averaging.notes)
    if solves_incompressible(request.flow.mach(), request.solver):
        notes.append(
            _model_skin_friction(
                request, local_mesh, working_directory, coefficients,
                marker_coefficients,
                reference_area_m2=request.reference.reference_area_m2 or reference_area_m2,
                reference_length_m=(
                    request.reference.reference_length_m or reference_length_m
                ),
            )
        )
    result = _build_result(
        request=request,
        sim_id=sim_id or working_directory.name,
        mesh_path=mesh_path,
        coefficients=coefficients,
        parser=parser,
        monitor=stage.monitor,
        reference_area_m2=(
            request.reference.reference_area_m2 or reference_area_m2
        ),
        reference_length_m=(
            request.reference.reference_length_m or reference_length_m
        ),
        wall_time_s=wall_time,
        stopped_early=stage.outcome.stopped_early,
        marker_coefficients=marker_coefficients,
        mesh_info=mesh_info,
        averaging=averaging,
        reference_result=reference_result,
    )
    if stage.outcome.stopped_early and stage.monitor.reason:
        notes.append(f"Stopped as converged: {stage.monitor.reason}.")
    return result.model_copy(
        update={"rescued": stage.rescued, "notes": notes + result.notes}
    )


def _model_skin_friction(
    request: AeroRunRequest,
    mesh_path: Path,
    working_directory: Path,
    coefficients: dict[str, float],
    marker_coefficients: dict[str, dict[str, float]],
    reference_area_m2: float,
    reference_length_m: float,
) -> str:
    """Swap the solver's unresolved friction for the plate law's, in place.

    Returns the note that says what was done, or why it could not be: without
    it the drag is short of its friction, and that must not pass unsaid.
    """
    flow = request.flow
    state = flow.atmosphere()
    alpha, beta = math.radians(flow.aoa_deg), math.radians(flow.sideslip_deg)
    drag_axis = np.array(
        [math.cos(alpha) * math.cos(beta), math.sin(beta), math.sin(alpha) * math.cos(beta)]
    )
    lift_axis = np.array([-math.sin(alpha), 0.0, math.cos(alpha)])
    side_axis = np.array(
        [-math.sin(beta) * math.cos(alpha), math.cos(beta), -math.sin(beta) * math.sin(alpha)]
    )
    try:
        resolved = parse_friction_breakdown(working_directory / FORCES_BREAKDOWN_FILENAME)
        modelled = friction_coefficients(
            mesh_path,
            working_directory / "surface_flow.csv",
            direction=drag_axis,
            speed_ms=flow.speed_ms(),
            density_kg_m3=state.density_kg_m3,
            kinematic_viscosity_m2_s=state.kinematic_viscosity_m2_s,
            reference_area_m2=reference_area_m2,
            reference_length_m=reference_length_m,
            moment_origin=np.asarray(solver_moment_origin(request), dtype=float),
        )
    except (OSError, ValueError, MeshAssemblyError) as error:
        return (
            f"Skin friction could not be added ({error}). The drag is pressure "
            "drag only and comes out too low; the centre of pressure is unaffected."
        )

    for values in modelled.values():
        force = np.array([values["cfx"], values["cfy"], values["cfz"]])
        values["cd"] = float(force @ drag_axis)
        values["cl"] = float(force @ lift_axis)
        values["cs"] = float(force @ side_axis)
    total = {
        name: sum(values[name] for values in modelled.values())
        for name in AVERAGED_COEFFICIENTS
    }

    def swap(target: dict[str, float], new: dict[str, float], old: dict[str, float]) -> None:
        for name, value in new.items():
            if name in target:
                target[name] += value - old.get(name, 0.0)

    swap(coefficients, total, resolved.get("", {}))
    for marker, target in marker_coefficients.items():
        if marker in modelled:
            swap(target, modelled[marker], resolved.get(marker, {}))
    return (
        f"C_d {coefficients['cd']:.3f} = {coefficients['cd'] - total['cd']:.3f} pressure "
        f"(solved) + {total['cd']:.3f} skin friction (smooth turbulent plate law on "
        "the solved pressure field)."
    )


def _mesh_has_symmetry(mesh_path: Path) -> bool:
    from backend.mesh_pipeline import MARKER_SYMMETRY
    from backend.su2_mesh import read_su2_header

    try:
        return MARKER_SYMMETRY in read_su2_header(mesh_path)["markers"]  # type: ignore[operator]
    except (OSError, ValueError, UnicodeDecodeError):
        return False


@dataclass
class _StageOutcome:
    """What one solver invocation produced."""

    parser: SU2OutputParser
    monitor: ConvergenceMonitor
    outcome: RunOutcome
    diverged: bool
    divergence_reason: str = ""
    rescued: bool = False

    @property
    def last_iteration(self) -> int:
        """The last iteration the solver reported, 0 if it reported none."""
        return self.parser.records[-1].iteration if self.parser.records else 0


def _run_stage(
    request: AeroRunRequest,
    solver,
    mesh_filename: str,
    reference_area_m2: float,
    reference_length_m: float,
    working_directory: Path,
    runner: SolverRunner,
    config_name: str,
    allow_early_stop: bool,
    history_filename: str,
    restart_from: str | None,
    write_frequency: int,
    on_line: callable | None,
    on_iteration: callable | None,
    wall_markers: tuple[str, ...] | None = None,
    has_symmetry: bool = False,
) -> _StageOutcome:
    """Write a config, run it, and parse the stream it produces.

    Each stage gets a fresh parser and monitor. Sharing them would leave a
    previous stage's blown-up rows in the history, so divergence would re-fire
    immediately and the reported iteration count would belong to the wrong
    attempt.
    """
    config_text = build_config_for_request(
        request,
        mesh_filename=mesh_filename,
        reference=request.reference,
        measured_area_m2=reference_area_m2,
        measured_length_m=reference_length_m,
        solver=solver,
        restart_filename=restart_from,
        history_filename=history_filename,
        output_write_frequency=write_frequency,
        wall_markers=wall_markers,
        has_symmetry=has_symmetry,
    )
    config_path = write_config(config_text, working_directory / config_name)

    parser = SU2OutputParser()
    length = request.reference.reference_length_m or reference_length_m
    monitor = ConvergenceMonitor(
        residual_threshold=solver.convergence_residual,
        force_window=solver.force_stabilization_window,
        force_tolerance=solver.force_stabilization_tol,
        mean_window=solver.averaging_window_iterations,
        cp_of=_screen_cp_function(request, length),
        cp_tolerance_m=solver.cp_steady_tolerance_m,
        cp_lag=solver.cp_steady_lag_iterations,
    )
    state = {"diverged": False, "reason": ""}

    def handle_line(line: str) -> None:
        record = parser.feed(line)
        if on_line is not None:
            on_line(line)
        if record is not None and on_iteration is not None:
            on_iteration(record)

    def should_stop(_: str) -> bool:
        if monitor.diverged(parser):
            state["diverged"] = True
            state["reason"] = monitor.reason
            # Stopping here is what keeps a blow-up cheap: the alternative is
            # grinding to ITER= 5000 or wedging on an aborted MPI job.
            return True
        return allow_early_stop and monitor.should_stop(parser)

    outcome: RunOutcome = runner.run(
        config_path=config_path,
        working_directory=working_directory,
        ranks=solver.mpi_ranks,
        on_line=handle_line,
        should_stop=should_stop,
        stall_timeout_s=solver.stall_timeout_s,
        wall_time_limit_s=solver.wall_time_limit_s,
    )

    # A divergence message can arrive after the last line the predicate saw,
    # so the parser gets the final word.
    if not state["diverged"] and monitor.diverged(parser):
        state["diverged"] = True
        state["reason"] = monitor.reason

    return _StageOutcome(
        parser=parser,
        monitor=monitor,
        outcome=outcome,
        diverged=bool(state["diverged"]),
        divergence_reason=str(state["reason"]),
    )


def _rescue(
    request: AeroRunRequest,
    first_attempt: _StageOutcome,
    working_directory: Path,
    run_stage: callable,
    on_line: callable | None,
) -> tuple[_StageOutcome, list[str]]:
    """Retry a diverged solve as first order, then restart at second order.

    A cold supersonic start is the fragile part; once a first-order solution
    exists there is a shock in roughly the right place and the second-order
    scheme has something sane to reconstruct from.
    """
    solver = request.solver
    # The first stage hands its solution to the second, so both must solve the
    # same equations: naming Roe for a low-Mach case would run it compressible
    # and restart the incompressible solver from density and energy.
    incompressible = solves_incompressible(request.flow.mach(), solver)
    scheme = "upwind" if incompressible else "Roe"
    notes = [
        f"The first attempt diverged ({first_attempt.divergence_reason}). "
        f"It was retried automatically as a first-order {scheme} stage starting "
        f"at CFL {solver.rescue_cfl:g}, growing {RESCUE_CFL_GROWTH:g}x per "
        f"iteration to at most {RESCUE_CFL_MAX:g}, for "
        f"{solver.rescue_iterations} iterations, followed by a second-order "
        "restart from that solution."
    ]
    _announce(on_line, "rescue-a", notes[0])

    # Genuinely first order, whatever the original scheme. Turning MUSCL off
    # only lowers the order of an upwind scheme; JST has no MUSCL to turn
    # off, so a JST case used to be "rescued" by running the identical
    # second-order central scheme again. And genuinely low CFL: the start
    # alone is not enough when the regime's ramp would take it straight back
    # up.
    stage_a = run_stage(
        replace(
            solver,
            convective_scheme=None if incompressible else ConvectiveScheme.ROE,
            muscl=False,
            cfl_number=solver.rescue_cfl,
            cfl_growth=RESCUE_CFL_GROWTH,
            cfl_max=RESCUE_CFL_MAX,
            max_iterations=solver.rescue_iterations,
            restart=False,
        ),
        RESCUE_A_CONFIG_FILENAME,
        # Divergence detection only. The force-steadiness predicate trips
        # easily on a first-order stage, where drag plateaus quickly and
        # falsely -- and a stage killed mid-run never writes the final restart
        # that stage B needs.
        allow_early_stop=False,
        history_filename="history_firstorder",
        write_frequency=100,
    )
    if stage_a.diverged:
        # Worded with care: this message is read by the assistant, and an
        # earlier version that declared "a mesh or boundary-condition
        # problem" sent it remeshing and resizing the domain four times over
        # a fault that was in the numerics all along.
        raise AeroSolverError(
            "the solve diverged twice: first with the regular settings "
            f"({first_attempt.divergence_reason}), then again in the "
            f"first-order {scheme} rescue at CFL {solver.rescue_cfl:g} growing "
            f"{RESCUE_CFL_GROWTH:g}x to {RESCUE_CFL_MAX:g} "
            f"({stage_a.divergence_reason}), at iteration "
            f"{stage_a.last_iteration}. A first-order scheme at that CFL "
            "rarely fails on numerics alone. Look first at the mesh quality "
            "(a minimum below about 0.2 is suspect), then retry with a "
            "smaller rescue_cfl or cfl_max."
        )

    restart = working_directory / RESTART_FILENAME
    if not restart.is_file():
        raise AeroSolverError(
            "the first-order rescue stage finished but wrote no restart file "
            f"({RESTART_FILENAME}), so the second-order stage has nothing to "
            "continue from."
        )
    solution = working_directory / SOLUTION_FILENAME
    solution.write_bytes(restart.read_bytes())

    # A stale breakdown from stage A would otherwise be picked up silently if
    # stage B failed before writing its own, reporting a first-order number as
    # if it were the answer.
    breakdown = working_directory / FORCES_BREAKDOWN_FILENAME
    if breakdown.is_file():
        breakdown.unlink()

    _announce(
        on_line,
        "rescue-b",
        "First-order stage converged; restarting at second order.",
    )
    stage_b = run_stage(
        replace(solver, restart=True),
        RESCUE_B_CONFIG_FILENAME,
        allow_early_stop=True,
        restart_from=SOLUTION_FILENAME,
    )
    if stage_b.diverged:
        raise AeroSolverError(
            "the second-order stage diverged even when restarted from a "
            f"converged first-order solution ({stage_b.divergence_reason}). "
            "Lower the CFL number or turn off MUSCL reconstruction for this "
            "case."
        )
    stage_b.rescued = True
    return stage_b, notes


def _reported_iterations(tail) -> bool:
    """True when the solver's last output includes an iteration row."""
    parser = SU2OutputParser()
    lines = tail.splitlines() if isinstance(tail, str) else list(tail or [])
    for line in lines:
        parser.feed(line)
    return bool(parser.records)


def replace(solver: SolverParams, **changes) -> SolverParams:
    """A ``dataclasses.replace`` for the Pydantic solver settings.

    Reconstructing rather than copying keeps the field validators in play, so
    a rescue cannot quietly produce settings the operator could not have typed
    themselves.
    """
    return SolverParams(**{**solver.model_dump(), **changes})


def _su2_reported_error(tail) -> bool:
    """Whether SU2 itself explained the failure (an "Error in ..." block)."""
    return any("Error in" in line or "Error Exit" in line for line in tail)


def _announce(on_line: callable | None, stage: str, message: str) -> None:
    """Put a stage boundary on the line stream, for the log and the plot."""
    if on_line is not None:
        on_line(f"{STAGE_MARKER_PREFIX} {stage}")
        on_line(message)


def _warning_notes(parser: SU2OutputParser) -> list[str]:
    """Solver warnings worth carrying into the result.

    SU2 telling the operator something about their mesh is not ours to
    swallow, which is what used to happen to every one of these.
    """
    # The last occurrence of each kind, not the first few lines. SU2 repeats
    # its y+ warning every iteration, and the first one describes the
    # freestream start: a Mach 1.3 run reported "y+ < 5 in 12252 points"
    # from iteration one while its converged wall had a few hundred.
    latest: dict[str, str] = {}
    for text in parser.warnings:
        kind = re.sub(r"\d+(\.\d+)?", "#", text)
        latest.pop(kind, None)
        latest[kind] = text
    return [f"Solver warning: {text}" for text in list(latest.values())[-5:]]


def _collect_coefficients(
    parser: SU2OutputParser, working_directory: Path
) -> dict[str, float]:
    """Prefer the forces breakdown file, falling back to screen output.

    The breakdown file carries the full coefficient set including the body
    force components; the screen table may omit some of them depending on
    what was requested.
    """
    coefficients: dict[str, float] = {}
    breakdown_path = working_directory / FORCES_BREAKDOWN_FILENAME
    if breakdown_path.is_file():
        try:
            coefficients.update(parse_forces_breakdown(breakdown_path))
        except (OSError, ValueError):  # pragma: no cover - malformed file
            pass

    for name in ("cd", "cl", "cs", "cmx", "cmy", "cmz", "cfx", "cfy", "cfz"):
        if name not in coefficients or not math.isfinite(coefficients[name]):
            value = parser.final_value(name)
            if math.isfinite(value):
                coefficients[name] = value

    if "cd" not in coefficients:
        raise AeroSolverError(
            "no drag coefficient found in either forces_breakdown.dat or the "
            "solver screen output"
        )
    return coefficients


@dataclass
class _Averaging:
    """What averaging over the history window produced."""

    window: int = 0
    amplitudes: dict = None  # type: ignore[assignment]
    cp_drift_m: float | None = None
    notes: list = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.amplitudes = dict(self.amplitudes or {})
        self.notes = list(self.notes or [])


def _collect_marker_coefficients(working_directory: Path) -> dict[str, dict[str, float]]:
    """Per-marker coefficients from the breakdown file, if it has them."""
    path = working_directory / FORCES_BREAKDOWN_FILENAME
    if not path.is_file():
        return {}
    try:
        return parse_forces_breakdown_per_marker(path)
    except (OSError, ValueError):  # pragma: no cover - malformed file
        return {}


def _cp_axial_series(
    columns: dict[str, np.ndarray], origin: np.ndarray, length: float
) -> np.ndarray:
    """Solver-frame axial centre of pressure for every history row, metres."""
    count = len(next(iter(columns.values()))) if columns else 0
    series = np.full(count, math.nan)
    needed = ("cfx", "cfy", "cfz", "cmx", "cmy", "cmz")
    if not all(name in columns for name in needed):
        return series
    force = np.column_stack([columns[name] for name in needed[:3]])
    moment = np.column_stack([columns[name] for name in needed[3:]]) * length
    for row in range(count):
        if not (np.all(np.isfinite(force[row])) and np.all(np.isfinite(moment[row]))):
            continue
        if math.hypot(force[row, 1], force[row, 2]) < 0.01 * abs(force[row, 0]):
            continue
        series[row] = center_of_pressure(force[row], moment[row], origin)[0]
    return series


def _average_history(
    request: AeroRunRequest,
    working_directory: Path,
    coefficients: dict[str, float],
    marker_coefficients: dict[str, dict[str, float]],
    reference_length_m: float,
) -> _Averaging:
    """Replace last-iteration coefficients by their window averages, in place.

    A blunt body -- a rocket with its nose cut off -- sheds vortices that a
    steady RANS solve never damps: the forces oscillate for ever and the
    last iteration is wherever the cycle happened to stop. The average over
    the last N iterations is the answer, and max - min over the window says
    how much the number is worth.
    """
    window = request.solver.averaging_window_iterations
    if window <= 0:
        return _Averaging()
    path = working_directory / "history.csv"
    if not path.is_file():
        return _Averaging(
            notes=[
                f"Averaging over {window} iterations was asked for but the solver "
                "wrote no history.csv; the last iteration is reported."
            ]
        )
    try:
        history = parse_history_csv(path)
    except (OSError, ValueError):  # pragma: no cover - malformed file
        return _Averaging(notes=["history.csv could not be read; not averaged."])

    rows = len(next(iter(history.values()))) if history else 0
    used = min(window, rows)
    totals = {name: history[name] for name in AVERAGED_COEFFICIENTS if name in history}
    means, amplitudes = window_statistics(totals, used)
    coefficients.update(means)

    for marker, columns in history_per_marker(history, list(marker_coefficients) or _markers_in(history)).items():
        marker_means, _ = window_statistics(columns, used)
        marker_coefficients.setdefault(marker, {}).update(marker_means)

    origin = np.asarray(solver_moment_origin(request), dtype=float)
    cp = _cp_axial_series(totals, origin, reference_length_m)
    tail = cp[-used:] if used else cp
    tail = tail[np.isfinite(tail)]
    if tail.size:
        amplitudes["cp_z_m"] = float(tail.max() - tail.min())
    drift = cp_mean_drift(cp, used, request.solver.cp_steady_lag_iterations)

    notes = [
        f"Forces and moments are averages over the last {used} iterations"
        + (f" (fewer than the {window} asked for: the run had {rows})" if used < window else "")
        + "."
    ]
    if drift is not None and drift > request.solver.cp_steady_tolerance_m:
        notes.append(
            f"The averaged centre of pressure was still moving: {drift * 1000:.1f} mm "
            f"over the last {request.solver.cp_steady_lag_iterations} iterations "
            f"(tolerance {request.solver.cp_steady_tolerance_m * 1000:.1f} mm)."
        )
    return _Averaging(window=used, amplitudes=amplitudes, cp_drift_m=drift, notes=notes)


def _markers_in(history: dict[str, np.ndarray]) -> list[str]:
    """Marker names appearing in per-surface history columns, as spelled there."""
    import re as _re

    found = []
    for column in history:
        match = _re.match(r"^c[a-z]+\((?P<m>[^)]+)\)$", column)
        if match and match.group("m") not in found:
            found.append(match.group("m").upper())
    return found


def _screen_cp_function(request: AeroRunRequest, length: float):
    """Centre of pressure of one screen row, for the averaged-steadiness test.

    The screen carries lift, drag, side force and the three moments; the
    body-frame force follows from the attitude.
    """
    if request.solver.averaging_window_iterations <= 0:
        return None
    origin = np.asarray(solver_moment_origin(request), dtype=float)
    flow = request.flow

    def cp_of(record) -> float:
        force = _body_forces_from_wind_axes(
            record.get("cd"), record.get("cl"), record.get("cs", 0.0), flow
        )
        moment = np.array(
            [record.get("cmx", 0.0), record.get("cmy", 0.0), record.get("cmz", 0.0)]
        ) * length
        if not (np.all(np.isfinite(force)) and np.all(np.isfinite(moment))):
            return math.nan
        if math.hypot(force[1], force[2]) < 0.01 * abs(force[0]):
            return math.nan
        return float(center_of_pressure(force, moment, origin)[0])

    return cp_of


def _marker_loads(
    marker_coefficients: dict[str, dict[str, float]],
    q: float,
    area: float,
    length: float,
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Dimensional (force, moment) per marker, solver frame."""
    loads = {}
    for marker, values in marker_coefficients.items():
        if not all(name in values for name in ("cfx", "cfy", "cfz")):
            continue
        set_ = dimensionalise(values, q, area, length)
        loads[marker] = (set_.force, set_.moment)
    return loads


def _build_result(
    request: AeroRunRequest,
    sim_id: str,
    mesh_path: Path,
    coefficients: dict[str, float],
    parser: SU2OutputParser,
    monitor: ConvergenceMonitor,
    reference_area_m2: float,
    reference_length_m: float,
    wall_time_s: float,
    stopped_early: bool,
    marker_coefficients: dict[str, dict[str, float]] | None = None,
    mesh_info: dict | None = None,
    averaging: _Averaging | None = None,
    reference_result: AeroResult | None = None,
) -> AeroResult:
    """Assemble the final result from parsed coefficients."""
    flow = request.flow
    state = flow.atmosphere()
    speed = flow.speed_ms()
    q = dynamic_pressure(state.density_kg_m3, speed)
    mesh_info = mesh_info or {"fin_markers": [], "fin_deflections_deg": {}}
    averaging = averaging or _Averaging()
    notes: list[str] = []

    forces = dimensionalise(
        coefficients, q, reference_area_m2, reference_length_m
    )

    # Body-axis force components are not always reported; recover them from
    # the wind-axis coefficients when missing.
    if "cfx" not in coefficients:
        forces.force = _body_forces_from_wind_axes(
            forces.drag_n, forces.lift_n, forces.sideforce_n, flow
        )

    moment_origin = _resolve_moment_origin(request)
    fin_markers: list[FinMarkerInfo] = list(mesh_info.get("fin_markers") or [])
    loads = _marker_loads(
        marker_coefficients or {}, q, reference_area_m2, reference_length_m
    )
    torques = []
    for hinge in request.hinge_axes:
        torque, hinge_notes = fin_hinge_torque(hinge, loads, moment_origin, fin_markers)
        torques.append(torque)
        notes.extend(hinge_notes)

    # Moments about the centre of gravity when there is one: that is the
    # point a flight simulator and a stability margin both need.
    cg = request.reference.cg_rocket_m
    reference_point = (
        np.asarray(to_solver(cg), dtype=float) if cg is not None else moment_origin
    )
    moment_at_reference = transfer_moment(
        forces.moment, forces.force, moment_origin, reference_point
    )
    moment_rocket = np.asarray(to_rocket(moment_at_reference), dtype=float)
    force_rocket = np.asarray(to_rocket(forces.force), dtype=float)
    q_s = q * reference_area_m2
    q_s_l = q_s * reference_length_m

    azimuths = {info.name: info.azimuth_deg for info in fin_markers}
    per_marker = [
        MarkerLoads(
            marker=name,
            force_rocket_n=to_rocket(force),
            moment_rocket_nm=to_rocket(
                transfer_moment(moment, force, moment_origin, reference_point)
            ),
            azimuth_deg=azimuths.get(name),
        )
        for name, (force, moment) in loads.items()
    ]

    deflections = {
        str(name): float(angle)
        for name, angle in (mesh_info.get("fin_deflections_deg") or {}).items()
    }
    deflected = any(abs(angle) > 1.0e-9 for angle in deflections.values())

    cop = center_of_pressure(forces.force, forces.moment, moment_origin)
    # At zero incidence the transverse force is numerical noise -- a few
    # newtons against hundreds of drag from an unstructured mesh that is not
    # perfectly symmetric -- and M / N divides one noise by another. A sweep
    # reported the centre of pressure 5.9 m ahead of the nose that way. Said
    # plainly instead: undefined, as it physically is. With fins deflected
    # the transverse force is real -- it is the control force -- and the
    # centre of pressure is computed, unless the deflection is a pure roll
    # command that turns the rocket without pushing it sideways.
    if _transverse_force_is_noise(forces.force, flow, deflected):
        cop = np.array([math.nan if index == 0 else 0.0 for index in range(3)])
        if deflected:
            notes.append(
                "The fin deflection produces a roll moment "
                f"({moment_rocket[2]:.4g} N m) but no net side force: a pure roll "
                "command has no centre of pressure. Read the moment."
            )
    cop_rocket = to_rocket(cop)

    static_margin = None
    if cg is not None and math.isfinite(cop_rocket[2]):
        diameter = math.sqrt(4.0 * reference_area_m2 / math.pi)
        static_margin = (float(cg[2]) - float(cop_rocket[2])) / diameter

    residual = parser.final_value("rms_rho")

    result = AeroResult(
        sim_id=sim_id,
        mesh_id=mesh_path.stem,
        mach=flow.mach(),
        speed_ms=speed,
        aoa_deg=flow.aoa_deg,
        sideslip_deg=flow.sideslip_deg,
        dynamic_pressure_pa=q,
        reference_area_m2=reference_area_m2,
        reference_length_m=reference_length_m,
        force_x_n=float(forces.force[0]),
        force_y_n=float(forces.force[1]),
        force_z_n=float(forces.force[2]),
        drag_n=forces.drag_n,
        lift_n=forces.lift_n,
        sideforce_n=forces.sideforce_n,
        cd=coefficients.get("cd", math.nan),
        cl=coefficients.get("cl", math.nan),
        cs=coefficients.get("cs", 0.0),
        cm_pitch=coefficients.get("cmy", 0.0),
        center_of_pressure=[float(v) for v in cop],
        force_rocket_n=[float(v) for v in force_rocket],
        center_of_pressure_rocket=cop_rocket,
        hinge_torques=torques,
        moment_reference_rocket_m=to_rocket(reference_point),
        moment_rocket_nm=[float(v) for v in moment_rocket],
        cl_roll=_ratio(moment_rocket[2], q_s_l),
        cm_pitch_rocket=_ratio(moment_rocket[1], q_s_l),
        cn_yaw=_ratio(moment_rocket[0], q_s_l),
        cn_normal=_ratio(force_rocket[0], q_s),
        cy_side=_ratio(force_rocket[1], q_s),
        cg_rocket_m=list(cg) if cg is not None else None,
        static_margin_cal=static_margin,
        per_marker=per_marker,
        fin_deflections_deg=deflections,
        averaged_iterations=averaging.window,
        oscillation_amplitude=averaging.amplitudes,
        cp_mean_drift_m=averaging.cp_drift_m,
        iterations=parser.records[-1].iteration if parser.records else 0,
        final_residual_rho=residual,
        converged=bool(
            stopped_early
            # The operator's iteration limit is their definition of "enough":
            # a run that reaches it is taken as final (and says so in a note).
            or reached_iteration_limit(parser, request.solver.max_iterations)
            or (
                (drop := relative_residual_drop(parser)) is not None
                and len(parser.records) >= MIN_CONVERGED_ITERATIONS
                and drop <= request.solver.convergence_residual
            )
        ),
        wall_time_s=wall_time_s,
        notes=notes,
    )
    if reference_result is not None:
        increment = control_increment(result, reference_result)
        if increment is not None:
            result = result.model_copy(update={"control_increment": increment})
    return result


def _ratio(value: float, scale: float) -> float:
    return float(value) / scale if scale else math.nan


def control_increment(
    result: AeroResult, reference: AeroResult
) -> ControlIncrement | None:
    """What a fin deflection adds, against the same attitude undeflected.

    Both runs must share the flow attitude and the moment reference point;
    the difference of two runs on different points would mix a moment
    transfer into the control moment. Returns None when they do not match.
    """
    same_attitude = (
        abs(result.aoa_deg - reference.aoa_deg) < 1.0e-6
        and abs(result.sideslip_deg - reference.sideslip_deg) < 1.0e-6
    )
    same_point = np.allclose(
        result.moment_reference_rocket_m, reference.moment_reference_rocket_m, atol=1e-9
    )
    if not (same_attitude and same_point):
        return None
    force = np.asarray(result.force_rocket_n) - np.asarray(reference.force_rocket_n)
    moment = np.asarray(result.moment_rocket_nm) - np.asarray(reference.moment_rocket_nm)
    q_s = result.dynamic_pressure_pa * result.reference_area_m2
    q_s_l = q_s * result.reference_length_m

    # Where on the rocket axis the control force acts: for a force applied
    # at (0, 0, z), M = (z - z_ref) e_z x F, so M_y = dz F_x, M_x = -dz F_y.
    point = [0.0, 0.0, math.nan]
    transverse = math.hypot(force[0], force[1])
    roll = abs(moment[2])
    if transverse > 0.0 and transverse * result.reference_length_m > 0.05 * roll:
        if abs(force[0]) >= abs(force[1]):
            dz = moment[1] / force[0]
        else:
            dz = -moment[0] / force[1]
        point = [0.0, 0.0, float(result.moment_reference_rocket_m[2] + dz)]
    return ControlIncrement(
        reference_sim_id=reference.sim_id,
        delta_force_rocket_n=[float(v) for v in force],
        delta_moment_rocket_nm=[float(v) for v in moment],
        delta_cn=_ratio(force[0], q_s),
        delta_cy=_ratio(force[1], q_s),
        delta_cl_roll=_ratio(moment[2], q_s_l),
        delta_cm_pitch=_ratio(moment[1], q_s_l),
        delta_cn_yaw=_ratio(moment[0], q_s_l),
        point_of_action_rocket_m=point,
    )


def reached_iteration_limit(parser: SU2OutputParser, limit: int) -> bool:
    """Whether the solve ran all the iterations it was allowed."""
    return bool(parser.records) and parser.records[-1].iteration + 1 >= limit


# Below this fraction of the axial force, a transverse force is treated as
# noise rather than as something with a point of action.
TRANSVERSE_NOISE_FRACTION = 0.05


# With fins deflected the side force is a control force and is believed far
# lower down; below this fraction of the axial force it is a pure roll
# command (or nothing).
DEFLECTED_NOISE_FRACTION = 0.01


def _transverse_force_is_noise(force: np.ndarray, flow, deflected: bool = False) -> bool:
    """True when the centre of pressure cannot mean anything.

    Undeflected at zero alpha and sideslip there is no side force but noise,
    so the answer is always yes. With fins deflected a side force at zero
    incidence is real -- it is what the control surfaces are for -- and only
    one too small to tell from the axial force's noise (a pure roll command)
    leaves the centre of pressure undefined.
    """
    zero_incidence = abs(flow.aoa_deg) < 1.0e-9 and abs(flow.sideslip_deg) < 1.0e-9
    if zero_incidence and not deflected:
        return True
    axial = abs(float(force[0]))
    normal = math.hypot(float(force[1]), float(force[2]))
    fraction = DEFLECTED_NOISE_FRACTION if deflected else TRANSVERSE_NOISE_FRACTION
    return normal < fraction * axial


def _resolve_moment_origin(request: AeroRunRequest) -> np.ndarray:
    """The point SU2 referenced its moments to, mirroring the config writer."""
    return np.array(solver_moment_origin(request), dtype=float)


def _body_forces_from_wind_axes(
    drag_n: float, lift_n: float, sideforce_n: float, flow
) -> np.ndarray:
    """Rotate wind-axis forces into the mesh frame.

    SU2 defines drag along the freestream direction, which is inclined from
    the body axis by the angle of attack and sideslip.

    The frame here is the mesh's, not the textbook body frame, and the two
    are not the same: meshing places the nose at minimum X with the flow
    running in +X, so drag pushes the body towards +X. The classical
    wind-to-body matrix assumes a body axis pointing forward out of the
    nose and returns the negatives of these components -- which is fine
    until the result is combined with SU2's moments, which arrive in the
    mesh frame, and the centre of pressure lands on the wrong side of the
    rocket.

    At zero incidence this reduces to a pure drag force along +X and
    nothing else, which is the check worth remembering.
    """
    alpha = math.radians(flow.aoa_deg)
    beta = math.radians(flow.sideslip_deg)

    cos_a, sin_a = math.cos(alpha), math.sin(alpha)
    cos_b, sin_b = math.cos(beta), math.sin(beta)

    # Freestream direction, and the lift and side directions perpendicular
    # to it, all expressed in the mesh frame.
    x = drag_n * cos_a * cos_b - lift_n * sin_a - sideforce_n * cos_a * sin_b
    y = drag_n * sin_b + sideforce_n * cos_b
    z = drag_n * sin_a * cos_b + lift_n * cos_a - sideforce_n * sin_a * sin_b
    return np.array([x, y, z])
