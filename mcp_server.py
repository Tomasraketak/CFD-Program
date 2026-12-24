"""Model Context Protocol server exposing the whole platform to an AI agent.

Every capability the GUI offers is reachable here, because both surfaces are
thin clients over the same typed parameter core in :mod:`core.models`. That is
what keeps the two in step: a field added to a model appears in the GUI form
and in this server's tool schema at once, with its bounds, units and
description intact.

Tools are deliberately coarse -- one per workflow step rather than one per
setting -- so an agent can go from a STEP file to a rendered result in four
calls, while still being able to override any individual parameter through the
structured arguments.
"""

from __future__ import annotations

import json
import math
import re
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Sequence

from mcp.server.mcpserver import MCPServer

from backend.aero_solver import run_aero_case
from backend.mcp_jobs import JobManager
from backend.mesh_pipeline import generate_mesh
from backend.runner import SolverRunner, SU2Runner
from backend.sweep import run_parametric_sweep
from backend.thermal_solver import (
    LumpedGeometry,
    estimate_sensor_bias,
    run_thermal_case,
)
from core import gui_bridge
from core.version import program_revision
from core.frames import AXIS_CONVENTION, Frame
from core.models import (
    AeroRunRequest,
    AxisDirection,
    BodyKind,
    ConvectiveScheme,
    DomainParams,
    DomainShape,
    FinDeflection,
    FlowParams,
    GeometryParams,
    HingeAxis,
    MeshParams,
    MeshRequest,
    MeshResolution,
    ReferenceValues,
    SimulationTrack,
    SolverParams,
    ThermalParams,
    VelocityType,
)
from core.platform_env import data_root, probe_environment
from core.shield_models import (
    ShieldCfdOverrides,
    ShieldCondition,
    ShieldSetupOverrides,
    ShieldStudyOverrides,
    ShieldVariablesOverrides,
)
from core.sps30_models import (
    Sps30CfdOverrides,
    Sps30Condition,
    Sps30SetupOverrides,
    Sps30StudyOverrides,
    Sps30VariablesOverrides,
)
from core.project import (
    PROJECT_EXTENSION,
    Project,
    ProjectError,
    SweepSettings,
    default_project,
)
from core.project import list_projects as _list_project_files
from core.project import projects_directory
from core.settings import AppSettings, load_settings, save_settings
from core.step_inspect import (
    StepInspectionError,
    detect_body_axis,
    suggest_scale_to_meters,
)
from core.store import RUN_ID_PATTERN, RecordNotFoundError, RunStore, default_store
from core.workspace import active_geometry, active_study, set_active_geometry

SERVER_NAME = "aerothermalstudio"

server = MCPServer(
    SERVER_NAME,
    instructions=(
        "Rocket aerodynamics and sensor-microclimate CFD. Typical workflow: "
        "set_geometry_and_mesh to prepare a mesh, then "
        "run_aerodynamic_simulation or run_sensor_thermal_simulation, then "
        "generate_cfd_visualization to render the result. Use "
        "run_parametric_sweep for drag polars and Mach curves. Run anything "
        "long through start_job, then job_status. control_window drives the "
        "desktop window the operator sees. All lengths "
        "are metres, angles degrees, temperatures Celsius unless a field name "
        "says otherwise."
    ),
)


def _store() -> RunStore:
    """The shared run registry, also used by the GUI."""
    return default_store()


# Whoever wants to watch a solve the assistant started -- the in-app chat's
# live convergence chart. Called on the solver's thread; listeners marshal
# to their own. A listener that raises is dropped rather than allowed to
# kill the solve it was only watching.
_solver_listeners: list[Any] = []


def add_solver_listener(listener: Any) -> None:
    """Receive ``("iteration", record)`` and ``("line", text)`` events."""
    if listener not in _solver_listeners:
        _solver_listeners.append(listener)


def remove_solver_listener(listener: Any) -> None:
    """Stop receiving solver events."""
    if listener in _solver_listeners:
        _solver_listeners.remove(listener)


def _broadcast(kind: str, payload: Any) -> None:
    for listener in list(_solver_listeners):
        try:
            listener(kind, payload)
        except Exception:  # noqa: BLE001 - a watcher must not stop a solve
            remove_solver_listener(listener)


def _broadcast_iteration(record: Any) -> None:
    _broadcast("iteration", record)


def _broadcast_line(line: str) -> None:
    _broadcast("line", line)


def _broadcast_finished() -> None:
    """The solve is over: the live chart has nothing more to show."""
    _broadcast("finished", None)


def _runner() -> SolverRunner:
    """Solver backend, overridable for testing via a module attribute."""
    return _RUNNER_OVERRIDE if _RUNNER_OVERRIDE is not None else SU2Runner()


# Tests inject a FakeRunner here so tools can be exercised without SU2.
_RUNNER_OVERRIDE: SolverRunner | None = None


def set_runner(runner: SolverRunner | None) -> None:
    """Install a solver backend, or restore the default when given None."""
    global _RUNNER_OVERRIDE
    _RUNNER_OVERRIDE = runner


def _error(message: str, **extra: Any) -> dict[str, Any]:
    """A structured failure an agent can act on rather than a raw traceback."""
    payload: dict[str, Any] = {"ok": False, "error": message}
    payload.update(extra)
    # When the operator sends a failure back, this says whether a fix was
    # already in the version they ran.
    payload.setdefault("program_revision", program_revision())
    return payload


def _ok(**payload: Any) -> dict[str, Any]:
    """A structured success response."""
    return {"ok": True, **payload}


# ---------------------------------------------------------------------------
# Showing the operator the setup before paying for it
# ---------------------------------------------------------------------------

# The in-app assistant turns this on. A setup -- which way the air comes
# from, what the model tilts about, at what angle -- must have been drawn by
# preview_orientation and the operator must have replied since, before it is
# meshed or solved. External MCP clients leave it off: they have their own
# conversation with the operator and no chat panel to draw into.
_confirmation_required = False
# Setups drawn but not yet answered, and setups the operator has seen.
_shown_setups: set[str] = set()
_confirmed_setups: set[str] = set()


def require_orientation_confirmation(required: bool) -> None:
    """Make meshing and solving wait for an approved preview (or not)."""
    global _confirmation_required
    _confirmation_required = bool(required)


def acknowledge_orientation_previews() -> None:
    """The operator has replied: what they were shown is theirs to have approved.

    Called when the operator sends a message. If the reply was "no, the air
    comes from the other end", the assistant changes the setup, and a
    changed setup is a new key that has not been shown -- so it must draw it
    again before it can mesh.
    """
    _confirmed_setups.update(_shown_setups)
    _shown_setups.clear()


def reset_orientation_confirmations() -> None:
    """Forget every approval, as a new conversation should."""
    _shown_setups.clear()
    _confirmed_setups.clear()


def _geometry_key(geometry: GeometryParams) -> list[Any]:
    """What about a geometry decides how the air meets it."""
    pitch = _pitch_or_none(geometry)
    key: list[Any] = [
        str(Path(geometry.step_file_path).expanduser().resolve()),
        [round(float(v), 4) for v in geometry.resolved_nose_vector()],
        pitch,
        geometry.body_kind.value,
    ]
    # A deflected fin is a different geometry: a mesh of the undeflected
    # rocket must never be reused for it, nor an approval of one stand in
    # for the other. Appended only when present, so the keys of every
    # existing mesh stay what they were.
    if geometry.fin_deflections:
        key.append(
            [
                [
                    item.name,
                    round(float(item.angle_deg), 3),
                    [round(float(v), 5) for v in item.hinge.point],
                    [round(float(v), 4) for v in item.hinge.unit_direction()],
                    item.hinge.frame.value,
                    item.solid_index,
                ]
                for item in geometry.fin_deflections
            ]
        )
    if geometry.fin_points:
        key.append([[round(float(v), 4) for v in point] for point in geometry.fin_points])
    return key


def _pitch_or_none(geometry: GeometryParams) -> list[float] | None:
    if geometry.pitch_axis is None:
        return None
    return [round(float(v), 4) for v in geometry.pitch_axis.to_vector()]


def _setup_key(geometry_key: Any, aoa_deg: float | None, sideslip_deg: float | None) -> str:
    angles = (
        None
        if aoa_deg is None
        else [round(float(aoa_deg), 3), round(float(sideslip_deg or 0.0), 3)]
    )
    return json.dumps([geometry_key, angles])


def _orientation_of(geometry_key: Any) -> Any:
    """The part of a geometry key the operator actually checks in a preview.

    That is which way the nose points, what the model pitches about and what
    kind of body it is -- not the file name, a fin deflection or the angle.
    """
    if not isinstance(geometry_key, list) or len(geometry_key) < 4:
        return None
    return json.dumps(geometry_key[1:4])


def _setup_confirmed(geometry_key: Any, aoa_deg: float | None, sideslip_deg: float | None) -> bool:
    # The operator answers one picture: where the air comes from and what the
    # model tilts about. Asking again for every angle, every sign, the
    # comparison file without legs or a deflected fin made the assistant
    # stop a dozen times in one study, and the operator asked for the first
    # approval to stand. So once a preview has been approved, any setup that
    # orients the model the same way -- same nose direction, pitch axis and
    # body kind -- is approved too, whatever the file, angle or deflection.
    # A changed orientation (the operator said "the nose is the other end")
    # is a new key and still needs its own picture.
    if _setup_key(geometry_key, aoa_deg, sideslip_deg) in _confirmed_setups:
        return True
    if geometry_key is None:
        # A mesh from an older version that kept no key: an approval of
        # anything in this conversation is the best that can be said of it.
        return bool(_confirmed_setups)
    orientation = _orientation_of(geometry_key)
    for key in _confirmed_setups:
        stored_geometry, _angles = json.loads(key)
        if stored_geometry == geometry_key:
            return True
        if orientation is not None and _orientation_of(stored_geometry) == orientation:
            return True
    return False


def _orientation_gate(
    geometry_key: Any,
    aoa_deg: float | None = None,
    sideslip_deg: float | None = None,
    **where: Any,
) -> dict[str, Any] | None:
    """A refusal when this setup has not been shown and approved, else None."""
    if not _confirmation_required:
        return None
    if _setup_confirmed(geometry_key, aoa_deg, sideslip_deg):
        return None
    angles = (
        ""
        if aoa_deg is None
        else f" with aoa_deg={aoa_deg:g}, sideslip_deg={float(sideslip_deg or 0.0):g}"
    )
    return _error(
        "the operator has not approved this setup yet. Call preview_orientation"
        f"{angles} with the same geometry settings, tell the operator what the "
        "picture shows (where the air comes from, what the model tilts "
        "about), ask whether that is what they want, and END YOUR TURN. Mesh "
        "or solve only after they reply; if they correct it, preview the "
        "corrected setup again.",
        needs=["operator_confirmation"],
        **where,
    )


def _mesh_geometry_key(store: Any, mesh_record: Any) -> Any:
    """The geometry key a mesh was built with, or None if unknown."""
    key = mesh_record.metadata.get("geometry_key")
    if key is not None:
        return key
    try:
        request = MeshRequest.model_validate(
            store.read_json(mesh_record.record_id, "mesh_request.json")
        )
        return _geometry_key(request.geometry)
    except Exception:  # noqa: BLE001 - an old record: fall back to the angles
        return None


# ---------------------------------------------------------------------------
# Tool 1: geometry and meshing
# ---------------------------------------------------------------------------


def _resolve_geometry(
    step_file_path: str,
    nose_vector: list[float] | None,
    nose_direction: str | None,
    reference_origin: list[float] | None,
    scale_to_meters: float | None,
    body_kind: str | None,
    pitch_axis: str | None,
    fin_deflections: list[dict[str, Any]] | None = None,
    fin_points: list[list[float]] | None = None,
    fuse_solids: bool = True,
) -> dict[str, Any]:
    """Work out file, scale, nose, body kind and tilt axis as meshing will.

    Shared by the mesher and the orientation preview, so the picture the
    operator approves is exactly the setup that is then meshed. Returns
    ``{"error": reply}`` when something has to be asked first.
    """
    loaded = active_geometry()
    scale_note = ""
    nose_note = ""
    # No default: a deliberate "+X" used to be indistinguishable from an
    # unset one, so a fin whose air arrives at its -X edge could not be set.
    nose_given = nose_direction is not None or nose_vector is not None

    if not step_file_path:
        if loaded is None:
            return {"error": _error(
                "no STEP file given and none is loaded. Pass step_file_path, "
                "or open a file in the application's Rocket Aerodynamics tab "
                "and call get_active_geometry to confirm it."
            )}
        step_file_path = loaded.step_file_path
        if scale_to_meters is None:
            scale_to_meters = loaded.scale_to_meters
            scale_note = loaded.scale_reason

    if scale_to_meters is None:
        # Reading the file's declared unit beats assuming metres: a
        # millimetre model taken at face value is a kilometre-long rocket,
        # and nothing downstream would flag it.
        try:
            decision = suggest_scale_to_meters(step_file_path)
            scale_to_meters = decision.scale
            scale_note = decision.reason
        except StepInspectionError as error:
            return {"error": _error(f"could not read '{step_file_path}': {error}")}

    if (
        not nose_given
        and loaded is not None
        and loaded.step_file_path == step_file_path
        and loaded.nose_is_confident
    ):
        # The operator may have set it in the interface; that beats reading
        # it off the shape again.
        nose_direction = loaded.nose_direction
        nose_note = loaded.nose_reason
        nose_given = True

    same_file = loaded is not None and loaded.step_file_path == step_file_path
    if body_kind is None:
        if same_file:
            body_kind = loaded.body_kind
            pitch_axis = pitch_axis or loaded.pitch_axis
        else:
            try:
                shape = detect_body_axis(step_file_path)
            except StepInspectionError:
                shape = None
            body_kind = shape.kind if shape is not None else "rocket"
            if pitch_axis is None and shape is not None and shape.tilt_axis:
                pitch_axis = f"+{shape.tilt_axis}"

    if not nose_given:
        # Which way the body points is not a default worth having. A rocket
        # meshed backwards returns a full set of plausible forces for a
        # vehicle flying tail-first, and nothing downstream objects.
        try:
            axis = detect_body_axis(step_file_path)
        except StepInspectionError as error:
            return {"error": _error(f"could not read '{step_file_path}': {error}")}
        if axis.nose_direction is None and body_kind == "fin":
            return {"error": _error(
                f"this is a fin; which edge faces the oncoming air? {axis.reason}. "
                f"Ask the operator, then pass nose_direction: '+{axis.axis}' if "
                f"the air arrives at the -{axis.axis} edge, or '-{axis.axis}' "
                f"if it arrives at the +{axis.axis} edge.",
                axis=axis.axis,
                needs=["nose_direction"],
                geometry=axis.as_dict(),
            )}
        if axis.nose_direction is None:
            return {"error": _error(
                f"which end is the nose? {axis.reason}. Ask the operator, "
                f"then pass nose_direction: '+{axis.axis}' if the nose is at "
                f"the -{axis.axis} end of the CAD model, or '-{axis.axis}' "
                f"if it is at the +{axis.axis} end.",
                axis=axis.axis,
                needs=["nose_direction"],
                geometry=axis.as_dict(),
            )}
        nose_direction = axis.nose_direction
        nose_note = axis.reason

    try:
        geometry = GeometryParams(
            step_file_path=step_file_path,
            nose_direction=AxisDirection(nose_direction) if nose_vector is None else None,
            nose_vector=nose_vector,
            reference_origin=reference_origin or [0.0, 0.0, 0.0],
            scale_to_meters=scale_to_meters,
            body_kind=BodyKind(body_kind),
            pitch_axis=AxisDirection(pitch_axis) if pitch_axis else None,
            fin_deflections=_fin_deflections(fin_deflections),
            fin_points=fin_points or [],
            fuse_solids=fuse_solids,
        )
    except Exception as error:
        return {"error": _error(f"invalid parameters: {error}")}
    return {
        "loaded": loaded,
        "geometry": geometry,
        "nose_direction": (
            geometry.nose_direction.value if geometry.nose_direction else nose_direction
        ),
        "nose_note": nose_note,
        "scale_note": scale_note,
        "body_kind": body_kind,
        "pitch_axis": geometry.pitch_axis.value if geometry.pitch_axis else None,
    }


def _fin_deflections(items: list[dict[str, Any]] | None) -> list[FinDeflection]:
    """Fin deflections from tool arguments, hinges in the rocket frame by default.

    Each item: {"name", "point", "direction", "angle_deg", "frame"
    ('rocket', 'solver' or 'cad'), "solid_index" (optional)}; a nested
    {"hinge": {...}} is accepted too.
    """
    deflections = []
    for index, item in enumerate(items or []):
        hinge = dict(item.get("hinge") or {})
        for key in ("name", "point", "direction", "frame"):
            if key in item and key not in hinge:
                hinge[key] = item[key]
        hinge.setdefault("name", f"fin_{index + 1}")
        hinge.setdefault("frame", Frame.ROCKET.value)
        deflections.append(
            FinDeflection(
                hinge=HingeAxis(**hinge),
                angle_deg=float(item.get("angle_deg", 0.0)),
                solid_index=item.get("solid_index"),
            )
        )
    return deflections


@server.tool(
    name="set_geometry_and_mesh",
    description=(
        "Import a STEP/STP CAD file, align it to the wind-tunnel frame, build "
        "the farfield domain and generate an optimised hybrid mesh with prism "
        "boundary layers. The characteristic cell size is bisected until the "
        "cell count lands inside the band for the chosen track and resolution "
        "(250k-750k for aerodynamics, 150k-400k for thermal), which keeps a "
        "solve inside the 3-8 minute target. Returns a mesh_id to pass to the "
        "simulation tools, plus the cell count, boundary marker report and "
        "achieved y+."
    ),
)
def set_geometry_and_mesh(
    step_file_path: str = "",
    nose_vector: list[float] | None = None,
    nose_direction: str | None = None,
    reference_origin: list[float] | None = None,
    domain_multipliers: dict[str, float] | None = None,
    domain_shape: str = "cylinder",
    mesh_resolution: str = "medium",
    track: str = "aerodynamic",
    boundary_layers: int = 7,
    target_yplus: float = 45.0,
    scale_to_meters: float | None = None,
    sizing_mach: float = 1.0,
    sizing_altitude_m: float = 0.0,
    max_targeting_iterations: int = 4,
    body_kind: str | None = None,
    pitch_axis: str | None = None,
    fin_deflections: list[dict[str, Any]] | None = None,
    fin_points: list[list[float]] | None = None,
    fuse_solids: bool = True,
) -> dict[str, Any]:
    """Prepare a solver-ready mesh from a CAD file.

    Parameters
    ----------
    step_file_path:
        Absolute path to the .step/.stp file. Leave it out to mesh the file
        currently loaded in the desktop application; get_active_geometry
        reports what that is.
    nose_vector:
        Arbitrary forward direction [nx, ny, nz] in CAD coordinates. Takes
        precedence over nose_direction when given.
    nose_direction:
        The CAD axis the body runs along **from the nose towards the
        tail**: '+X', '-X', '+Y', '-Y', '+Z' or '-Z'. A model drawn
        nose-up along +Y takes '-Y'. Omit it and the shape decides -- the
        tapering end is the nose -- and when the shape does not say, the
        call fails asking which end it is rather than guessing.
    reference_origin:
        Point [x0, y0, z0] moved to the tunnel origin, e.g. the CG. Omit it
        and the nose tip is put at the origin, so the centre of pressure and
        hinge points read as distances from the nose.
    domain_multipliers:
        Farfield envelope as multiples of body length, e.g.
        {"upstream": 5, "downstream": 10, "radial": 5}.
    domain_shape:
        'cylinder' for rockets or 'box' for enclosures.
    mesh_resolution:
        'coarse', 'medium' or 'fine'; selects the target cell band.
    track:
        'aerodynamic' or 'thermal'; selects the cell band and marker set.
    boundary_layers:
        Prism layers on wall surfaces, 5-8.
    target_yplus:
        y+ at the first cell centroid; 30-60 keeps wall functions valid.
    scale_to_meters:
        Multiplier converting CAD units to metres (0.001 for millimetres).
        Omit it to use the unit the file declares, checked against the
        model's size; the reply says which was used and why.
    sizing_mach, sizing_altitude_m:
        Flight condition the boundary layer is sized for.
    max_targeting_iterations:
        Remesh attempts allowed to reach the target cell band.
    body_kind:
        'rocket' or 'fin'. Omit it and the shape decides: a body whose
        longest side is more than 3.5 times each of the others is a
        rocket; a thin plate-like one is a fin. For a fin, nose_direction
        is the direction the air flows along it, leading edge to trailing
        edge, and the coefficients are referenced to chord and planform.
    pitch_axis:
        CAD axis the model tilts about when the angle of attack changes,
        e.g. '+Z' for a fin whose span runs along Z. It must be across the
        flow. Omit it: a fin tilts about its span, a rocket keeps the
        orientation that follows from its nose.
    fin_deflections:
        All-moving fins to turn before meshing, each {"name": "fin_up",
        "point": [x, y, z], "direction": [u, v, w], "angle_deg": 5,
        "frame": "rocket", "solid_index": null}. The point and direction
        describe the fin's hinge axis, in the rocket frame (metres, nose
        along +Z, origin at the nose tip) unless frame is 'cad' (STEP
        coordinates). Positive angle_deg turns the fin right-handed about
        the axis pointing OUT of the body: the fin on +Y then pushes the
        rocket towards +X, the fin on +X towards -Y. Each fin must be its
        own solid in the STEP file; solid_index (0-based, file order) picks
        it, null takes the solid nearest the axis. The solids are fused into
        one body afterwards.
    fin_points:
        Optional points [x, y, z] in the rocket frame, one on each fin, to
        say which protruding parts are fins. Without them fins are
        recognised by shape (thin plates in a plane through the rocket
        axis); legs and rail buttons stay with the body.
    fuse_solids:
        Fuse a file of several solids (body and fins exported separately)
        into one body. Default true.

    The reply lists fin_markers: WALL_FIN_1..N numbered by azimuth from
    rocket +X counter-clockwise seen from the nose, each with its azimuth
    and deflection. Use those names as hinge markers.
    """
    resolved = _resolve_geometry(
        step_file_path, nose_vector, nose_direction, reference_origin,
        scale_to_meters, body_kind, pitch_axis,
        fin_deflections, fin_points, fuse_solids,
    )
    if "error" in resolved:
        return resolved["error"]
    loaded = resolved["loaded"]
    geometry = resolved["geometry"]
    step_file_path = geometry.step_file_path
    scale_to_meters = geometry.scale_to_meters
    nose_direction = resolved["nose_direction"]
    nose_note = resolved["nose_note"]
    scale_note = resolved["scale_note"]
    body_kind = resolved["body_kind"]
    pitch_axis = resolved["pitch_axis"]

    gate = _orientation_gate(_geometry_key(geometry))
    if gate is not None:
        return gate

    try:
        multipliers = domain_multipliers or {}
        domain = DomainParams(
            shape=DomainShape(domain_shape),
            upstream_multiplier=float(multipliers.get("upstream", 5.0)),
            downstream_multiplier=float(multipliers.get("downstream", 10.0)),
            radial_multiplier=float(multipliers.get("radial", 5.0)),
        )
        mesh = MeshParams(
            resolution=MeshResolution(mesh_resolution),
            track=SimulationTrack(track),
            boundary_layers=boundary_layers,
            target_yplus=target_yplus,
            max_targeting_iterations=max_targeting_iterations,
        )
        request = MeshRequest(
            geometry=geometry,
            domain=domain,
            mesh=mesh,
            sizing_flow=FlowParams(
                velocity_type=VelocityType.MACH,
                velocity_value=sizing_mach,
                altitude_m=sizing_altitude_m,
            ),
        )
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    # Whichever surface named the file, both now agree on it: the operator
    # sees the assistant's choice in the interface, and a later call needs
    # no path.
    if loaded is None or loaded.step_file_path != step_file_path:
        set_active_geometry(
            step_file_path,
            scale_to_meters=scale_to_meters,
            nose_direction=nose_direction if nose_vector is None else None,
            source="mcp",
        )

    store = _store()
    record = store.create("mesh", {"step_file_path": step_file_path})

    try:
        result = generate_mesh(request, record.path("mesh.su2"))
    except Exception as error:
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), mesh_id=record.record_id)

    store.update_metadata(
        record.record_id,
        {
            "mesh_path": str(record.path("mesh.su2")),
            "cell_count": result.cell_count,
            "reference_area_m2": result.reference_area_m2,
            "reference_length_m": result.reference_length_m,
            "reference_diameter_m": result.reference_diameter_m,
            "track": track,
            "geometry_key": _geometry_key(geometry),
            # The mesher put the nose tip at the origin (see _apply_alignment).
            "nose_at_origin": not any(geometry.reference_origin),
            "fin_markers": [info.model_dump() for info in result.fin_markers],
        },
    )
    store.write_json(record.record_id, "mesh_request.json", request)
    store.write_json(record.record_id, "mesh_result.json", result)

    return _ok(
        program_revision=program_revision(),
        mesh_id=record.record_id,
        mesh_path=str(record.path("mesh.su2")),
        step_file_path=step_file_path,
        scale_to_meters=scale_to_meters,
        scale_note=scale_note,
        nose_direction=nose_direction,
        nose_note=nose_note,
        body_kind=body_kind,
        pitch_axis=pitch_axis,
        cell_count=result.cell_count,
        node_count=result.node_count,
        target_band=list(result.target_band),
        within_target_band=result.within_target_band,
        reference_length_m=result.reference_length_m,
        reference_diameter_m=result.reference_diameter_m,
        reference_area_m2=result.reference_area_m2,
        first_cell_height_m=result.first_cell_height_m,
        estimated_yplus=result.estimated_yplus,
        boundary_markers=result.boundary_markers,
        min_quality=result.min_quality,
        poor_prism_count=result.poor_prism_count,
        targeting_iterations=result.targeting_iterations,
        wall_time_s=result.wall_time_s,
        fin_markers=[
            {
                "marker": info.name,
                "azimuth_deg": info.azimuth_deg,
                "centroid_rocket_m": info.centroid_rocket_m,
                "deflection_deg": info.deflection_deg,
            }
            for info in result.fin_markers
        ],
        notes=result.notes,
    )


def _nose_end(nose_direction: str) -> str:
    """'+Y' (nose-to-tail along +Y) puts the nose at the CAD -Y end."""
    if len(nose_direction) == 2 and nose_direction[0] in "+-":
        return ("-" if nose_direction[0] == "+" else "+") + nose_direction[1]
    return "custom"


@server.tool(
    name="preview_orientation",
    description=(
        "Draw a quick low-resolution picture of the model with the oncoming "
        "air (blue arrows) and the tilt axis (orange rod and curved arrow), "
        "exactly as a mesh or solve with these settings would use them. "
        "Takes the same geometry arguments as set_geometry_and_mesh (or a "
        "mesh_id), plus aoa_deg and sideslip_deg. In the desktop assistant a "
        "new setup must be previewed and the operator must answer before it "
        "can be meshed or solved: call this, describe the picture, ask "
        "whether it is right, and end the turn."
    ),
)
def preview_orientation(
    step_file_path: str = "",
    nose_vector: list[float] | None = None,
    nose_direction: str | None = None,
    reference_origin: list[float] | None = None,
    scale_to_meters: float | None = None,
    body_kind: str | None = None,
    pitch_axis: str | None = None,
    mesh_id: str | None = None,
    aoa_deg: float = 0.0,
    sideslip_deg: float = 0.0,
    pivot_height_m: float = 0.0,
    fin_deflections: list[dict[str, Any]] | None = None,
    fin_points: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Show the operator how the air will meet the model, before any solve.

    Parameters
    ----------
    step_file_path, nose_vector, nose_direction, reference_origin,
    scale_to_meters, body_kind, pitch_axis, fin_deflections, fin_points:
        As for set_geometry_and_mesh; leave them out to use the loaded file
        and what the shape says. Pass the same fin_deflections you will mesh
        with: a deflected rocket is a different setup to approve.
    mesh_id:
        Preview the geometry an existing mesh was built from instead.
    aoa_deg, sideslip_deg:
        The flow angles to draw.
    pivot_height_m:
        Moves the tilt axis (the pivot) up (+) or down (-) from the body
        axis, in metres, relative to the air at zero angle of attack: "up"
        is the side a positive angle of attack lifts the model towards
        (rocket +X). The flow is unchanged -- the solver tilts the air, not
        the model -- but pitching moments (cm_pitch) are taken about the
        pivot.
    """
    store = _store()
    if mesh_id:
        try:
            mesh_record = store.get(mesh_id)
            request = MeshRequest.model_validate(
                store.read_json(mesh_id, "mesh_request.json")
            )
        except Exception as error:  # noqa: BLE001 - reported
            return _error(f"cannot preview mesh {mesh_id}: {error}", mesh_id=mesh_id)
        geometry = request.geometry
        key = _mesh_geometry_key(store, mesh_record)
        nose_label = (
            geometry.nose_direction.value if geometry.nose_direction else "custom vector"
        )
        kind = geometry.body_kind.value
        pitch_label = geometry.pitch_axis.value if geometry.pitch_axis else None
    else:
        resolved = _resolve_geometry(
            step_file_path, nose_vector, nose_direction, reference_origin,
            scale_to_meters, body_kind, pitch_axis, fin_deflections, fin_points,
        )
        if "error" in resolved:
            return resolved["error"]
        geometry = resolved["geometry"]
        key = _geometry_key(geometry)
        nose_label = resolved["nose_direction"] if nose_vector is None else "custom vector"
        kind = resolved["body_kind"]
        pitch_label = resolved["pitch_axis"]

    from gui.flow_overlay import describe

    tilt = f"CAD {pitch_label}" if pitch_label else "the automatic axis"
    nose_end = _nose_end(nose_label)
    front = "leading edge" if kind == "fin" else "nose"
    caption = (
        f"{kind}, {front} at the {nose_end} end of the CAD model | tilt about "
        f"{tilt} | alpha {aoa_deg:g} deg, beta {sideslip_deg:g} deg"
    )
    if pivot_height_m:
        caption += f" | pivot {pivot_height_m:+g} m"

    folder = data_root() / "previews"
    stem = f"orientation-{time.strftime('%Y%m%d-%H%M%S')}"
    destination = folder / f"{stem}.png"
    counter = 2
    while destination.exists():
        destination = folder / f"{stem}-{counter}.png"
        counter += 1
    try:
        from backend.orientation_preview import render_orientation_preview

        path = render_orientation_preview(
            geometry, destination, aoa_deg, sideslip_deg, caption=caption,
            pivot_height_m=pivot_height_m,
        )
    except Exception as error:  # noqa: BLE001 - reported
        return _error(f"could not draw the preview: {error}")

    _shown_setups.add(_setup_key(key, aoa_deg, sideslip_deg))
    return _ok(
        image_path=str(path),
        body_kind=kind,
        nose_direction=nose_label,
        nose_at=f"the {nose_end} end of the CAD model",
        pitch_axis=pitch_label,
        aoa_deg=aoa_deg,
        sideslip_deg=sideslip_deg,
        pivot_height_m=pivot_height_m,
        shows=describe(aoa_deg, sideslip_deg, pitch_label, pivot_height_m)
        + " The model is drawn in rocket axes: nose up along +Z.",
        next_step=(
            "Tell the operator what the picture shows and ask whether the air "
            "direction and tilt axis are what they want. Then stop and wait "
            "for their answer."
        ),
    )


# ---------------------------------------------------------------------------
# Tool 2: aerodynamic simulation
# ---------------------------------------------------------------------------

def _ranks(requested: int | None) -> int:
    """MPI ranks for a solve: the operator's number, else this machine's.

    The tools used to default to 10 whatever the computer: a 16- or 24-thread
    machine ran at half speed, a 4-core laptop oversubscribed. The default
    now comes from the settings, which start at the logical cores minus two.
    """
    if requested:
        return int(requested)
    try:
        return max(1, int(load_settings(_store().root, refresh=True).default_mpi_ranks))
    except Exception:  # noqa: BLE001 - fall back to the hardware
        from core.platform_env import recommended_mpi_ranks

        return recommended_mpi_ranks()


def _iteration_limit() -> int:
    """The operator's iteration limit (AI Assistant tab, or update_settings)."""
    try:
        return load_settings(_store().root, refresh=True).solver_max_iterations
    except Exception:  # noqa: BLE001 - a broken settings file is not fatal
        return AppSettings().solver_max_iterations


def _nose_at_origin(mesh_record: Any) -> bool:
    """Whether the mesh's origin is the nose tip.

    True for meshes where the mesher placed the nose there itself, and also
    when the operator gave ``reference_origin`` and it is the nose tip: the
    Daidalos study passed the tip ([0, -255.7, 0]) and was told its centre of
    pressure was "relative to the CAD origin", which it was not. Measured
    once from the wall nodes (the foremost one must sit at x = 0 within
    1 mm) and remembered on the record.
    """
    metadata = mesh_record.metadata
    if metadata.get("nose_at_origin"):
        return True
    if "nose_offset_m" in metadata:
        return abs(float(metadata["nose_offset_m"])) <= 1.0e-3
    path = metadata.get("mesh_path")
    if not path or not Path(path).is_file():
        return False
    try:
        import numpy as np

        from backend.su2_mesh import read_su2_mesh

        mesh = read_su2_mesh(path)
        wall_nodes = np.unique(
            np.concatenate(
                [
                    block.connectivity.ravel()
                    for name, blocks in mesh.markers.items()
                    if name.upper().startswith("WALL")
                    for block in blocks
                ]
            )
        )
        offset = float(mesh.points[wall_nodes, 0].min())
    except Exception:  # noqa: BLE001 - unreadable: keep the cautious answer
        return False
    try:
        _store().update_metadata(mesh_record.record_id, {"nose_offset_m": offset})
    except Exception:  # noqa: BLE001 - caching is a convenience
        pass
    return abs(offset) <= 1.0e-3


def _cop_from_nose(cop_rocket: Any, mesh_record: Any) -> dict[str, Any]:
    """The centre of pressure as a distance behind the nose tip.

    Only for meshes whose nose tip sits at the origin; on older meshes the
    origin is wherever the CAD had it, and a number that looks like a
    distance from the nose would not be one.
    """
    if not _nose_at_origin(mesh_record):
        return {
            "center_of_pressure_note": (
                "this mesh predates nose-at-origin meshing: the centre of "
                "pressure is relative to the CAD origin, not the nose tip. "
                "Remesh to get it measured from the nose."
            )
        }
    try:
        behind = -float(cop_rocket[2])
    except (TypeError, IndexError, ValueError):
        return {}
    if not math.isfinite(behind):
        return {"center_of_pressure_behind_nose_m": None}
    length = float(mesh_record.metadata.get("reference_length_m") or 0.0)
    reply: dict[str, Any] = {"center_of_pressure_behind_nose_m": behind}
    if length > 0.0:
        reply["center_of_pressure_fraction_of_length"] = behind / length
    return reply


def _hinge_axes(hinge_axes: list[dict[str, Any]] | None) -> list[HingeAxis]:
    """Build hinge axes from tool arguments, in the rocket frame by default.

    The model default is the solver frame, because projects saved before the
    rocket frame existed are in it. Anything arriving through a tool now is
    in the frame the operator is shown, unless it says otherwise.
    """
    return [
        HingeAxis(
            name=axis.get("name", f"hinge_{index + 1}"),
            point=axis["point"],
            direction=axis["direction"],
            marker=axis.get("marker"),
            frame=Frame(axis.get("frame", Frame.ROCKET.value)),
        )
        for index, axis in enumerate(hinge_axes or [])
    ]



def _finite_or_none(value: Any) -> Any:
    """NaN means 'not defined'; JSON says that with null."""
    try:
        return value if math.isfinite(float(value)) else None
    except (TypeError, ValueError):
        return value


def _aero_extras(result: Any) -> dict[str, Any]:
    """Moments, per-surface loads and the rest of the moment-related output."""
    extras: dict[str, Any] = {
        "moment_reference_rocket_m": result.moment_reference_rocket_m,
        "moment_rocket_nm": {
            "mx_yaw": result.moment_rocket_nm[0],
            "my_pitch": result.moment_rocket_nm[1],
            "mz_roll": result.moment_rocket_nm[2],
        },
        "static_margin_cal": _finite_or_none(result.static_margin_cal),
        "per_marker": [
            {
                "marker": loads.marker,
                "force_rocket_n": loads.force_rocket_n,
                "moment_rocket_nm": loads.moment_rocket_nm,
                "azimuth_deg": loads.azimuth_deg,
            }
            for loads in result.per_marker
        ],
        "fin_deflections_deg": result.fin_deflections_deg,
    }
    if result.cg_rocket_m is not None:
        extras["cg_rocket_m"] = result.cg_rocket_m
    if result.control_increment is not None:
        increment = result.control_increment.model_dump()
        increment["point_of_action_rocket_m"] = [
            _finite_or_none(v) for v in increment["point_of_action_rocket_m"]
        ]
        extras["control_increment"] = increment
    if result.averaged_iterations:
        extras["averaged_over_iterations"] = result.averaged_iterations
        extras["oscillation_amplitude"] = result.oscillation_amplitude
        extras["cp_mean_drift_m"] = _finite_or_none(result.cp_mean_drift_m)
    return extras


def _pivot_origin(
    moment_origin: list[float] | None, pivot_height_m: float | None
) -> list[float] | None:
    """An explicit moment origin wins; otherwise the pivot, if one is set."""
    if moment_origin is not None or not pivot_height_m:
        return moment_origin
    from gui.flow_overlay import pivot_moment_origin

    return pivot_moment_origin(pivot_height_m)


@server.tool(
    name="run_aerodynamic_simulation",
    description=(
        "Run a RANS aerodynamic simulation on a previously generated mesh. "
        "The solver is selected from the Mach number (incompressible below "
        "0.3, with skin friction from a flat-plate law; JST central to 0.8, Roe upwind with MUSCL and the "
        "Venkatakrishnan limiter above), with the SST k-omega turbulence model. Returns dimensional "
        "force components, drag/lift/side coefficients, the centre of "
        "pressure, and the scalar servo torque about each fin hinge axis. "
        "Force components come in the ROCKET frame (nose along +Z, so drag on "
        "a rocket flying nose-first is a negative F_z and lift from a "
        "positive angle of attack is +F_x) and, for reference, in the solver "
        "frame (body along +X, flow along +X). Quote the rocket frame to the "
        "operator."
    ),
)
def run_aerodynamic_simulation(
    mesh_id: str,
    velocity_type: str = "mach",
    velocity_val: float = 2.0,
    aoa_deg: float = 0.0,
    sideslip_deg: float = 0.0,
    altitude_m: float = 0.0,
    hinge_axes: list[dict[str, Any]] | None = None,
    reference_area_m2: float | None = None,
    reference_length_m: float | None = None,
    moment_origin: list[float] | None = None,
    pivot_height_m: float | None = None,
    mpi_ranks: int | None = None,
    max_iterations: int | None = None,
    convergence_residual: float = -5.0,
    turbulence_model: str = "SST",
    cfl_number: float | None = None,
    cfl_growth: float | None = None,
    cfl_max: float | None = None,
    convective_scheme: str | None = None,
    cg_rocket_m: list[float] | None = None,
    averaging_window_iterations: int = 0,
) -> dict[str, Any]:
    """Execute one aerodynamic simulation point.

    Parameters
    ----------
    mesh_id:
        Identifier returned by set_geometry_and_mesh.
    velocity_type:
        'mach' interprets velocity_val as a Mach number, 'tas' as m/s.
    velocity_val:
        Mach number (0.05-3.5) or true airspeed in m/s.
    aoa_deg, sideslip_deg:
        Angle of attack and sideslip in degrees, each within +/-90 (beyond
        +/-20 the result carries a note that it is only indicative).
    altitude_m:
        Geopotential altitude for the standard atmosphere.
    hinge_axes:
        Fin hinge definitions, each {"name": str, "point": [x,y,z],
        "direction": [u,v,w], "frame": "rocket", "marker": "WALL_FIN_2"}, in
        the rocket frame (nose along +Z, origin at the nose tip) unless
        "frame" is "solver". The torque is integrated from the forces on
        that fin's own surface (marker) only, moved to the point and
        projected onto the direction (right-hand rule). Leave "marker" out
        and the fin whose surface the axis passes nearest is used; the
        notes say which. A mesh with all fins in one WALL_FINS marker gives
        no torque (null) until remeshed.
    cg_rocket_m:
        Centre of gravity [x, y, z] in the rocket frame, e.g. [0, 0, -0.62]
        for a CG 0.62 m behind the nose tip. Moments (moment_rocket_nm), the
        roll/pitch/yaw coefficients and the static margin in calibres are
        taken about it.
    averaging_window_iterations:
        Average forces and moments over the last N iterations and report the
        oscillation amplitude -- for blunt bodies (a cut-off nose) whose
        solution keeps oscillating. 0 (default) takes the last iteration.
    velocity_type, velocity_val format:
        Always a plain number plus its unit in velocity_type -- never a
        string such as "300 m/s" or "M2". Mach 0.8 is velocity_type='mach',
        velocity_val=0.8; 250 m/s true airspeed is velocity_type='tas',
        velocity_val=250. km/h and knots must be converted to m/s first
        (km/h / 3.6, kn * 0.5144).
    pivot_height_m:
        Moves the tilt axis (the pivot) up (+) or down (-) from the body
        axis, in metres, relative to the air at zero angle of attack: "up"
        is the side a positive angle of attack lifts the model towards
        (rocket +X). The flow is unchanged -- the solver tilts the air, not
        the model -- but pitching moments (cm_pitch) are taken about the
        pivot. Ignored when moment_origin is given.
    reference_area_m2, reference_length_m, moment_origin:
        Override the values measured from the CAD.
    mpi_ranks:
        MPI ranks for the solver. Leave it out: it defaults to this
        machine's logical cores minus two (the operator's setting).
    max_iterations, convergence_residual, turbulence_model:
        convergence_residual is the drop in log10 RMS[Rho] from its peak.
        max_iterations defaults to the operator's iteration limit
        (solver_max_iterations, 1000 unless changed); a run that reaches it
        is taken as the result, with a note. Change the default for good
        with update_settings. Solver controls.
    cfl_number:
        Starting CFL. Leave null to pick it from the flow regime: a cold
        supersonic start needs a far more cautious one than a subsonic run,
        and pinning a number here is how a Mach 1.3 case blows up at
        iteration six. A diverged run is retried automatically at first
        order, and the reply says so when that happened.
    cfl_growth, cfl_max:
        How fast the adaptive CFL grows per iteration (1.0-3.0) and where it
        stops. Null picks them from the regime. A low cfl_number alone is
        not a low CFL: the ramp decides where it goes, so to run cautiously
        lower cfl_max and keep cfl_growth near 1.05.
    convective_scheme:
        'JST', 'ROE', 'AUSM' or 'HLLC' to override the automatic choice
        (incompressible below Mach 0.3, JST to 0.8, Roe above). Naming one
        always solves compressible. Null keeps the automatic choice.
    """
    store = _store()
    try:
        mesh_path = store.resolve_mesh_path(mesh_id)
        mesh_record = store.get(mesh_id)
    except RecordNotFoundError as error:
        return _error(str(error), mesh_id=mesh_id)

    gate = _orientation_gate(
        _mesh_geometry_key(store, mesh_record), aoa_deg, sideslip_deg, mesh_id=mesh_id
    )
    if gate is not None:
        return gate

    try:
        axes = _hinge_axes(hinge_axes)
        request = AeroRunRequest(
            mesh_id=mesh_id,
            flow=FlowParams(
                velocity_type=VelocityType(velocity_type),
                velocity_value=velocity_val,
                aoa_deg=aoa_deg,
                sideslip_deg=sideslip_deg,
                altitude_m=altitude_m,
            ),
            solver=SolverParams(
                mpi_ranks=_ranks(mpi_ranks),
                max_iterations=max_iterations or _iteration_limit(),
                convergence_residual=convergence_residual,
                turbulence_model=turbulence_model,
                cfl_number=cfl_number,
                cfl_growth=cfl_growth,
                cfl_max=cfl_max,
                convective_scheme=(
                    ConvectiveScheme(convective_scheme.upper())
                    if convective_scheme
                    else None
                ),
                averaging_window_iterations=averaging_window_iterations,
            ),
            reference=ReferenceValues(
                reference_area_m2=reference_area_m2,
                reference_length_m=reference_length_m,
                moment_origin=_pivot_origin(moment_origin, pivot_height_m),
                cg_rocket_m=cg_rocket_m,
            ),
            hinge_axes=axes,
        )
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    record = store.create("aero", {"mesh_id": mesh_id})
    try:
        result = run_aero_case(
            request,
            mesh_path=mesh_path,
            working_directory=record.directory,
            runner=_runner(),
            reference_area_m2=float(
                mesh_record.metadata.get("reference_area_m2", 1.0)
            ),
            reference_length_m=float(
                mesh_record.metadata.get("reference_length_m", 1.0)
            ),
            sim_id=record.record_id,
            on_iteration=_broadcast_iteration,
            on_line=_broadcast_line,
        )
    except Exception as error:
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), sim_id=record.record_id)
    finally:
        _broadcast_finished()

    store.write_json(record.record_id, "result.json", result)
    store.update_metadata(
        record.record_id,
        {
            "cd": result.cd,
            "cl": result.cl,
            "mach": result.mach,
            "aoa_deg": result.aoa_deg,
        },
    )

    return _ok(
        sim_id=result.sim_id,
        mesh_id=mesh_id,
        mach=result.mach,
        speed_ms=result.speed_ms,
        aoa_deg=result.aoa_deg,
        sideslip_deg=result.sideslip_deg,
        dynamic_pressure_pa=result.dynamic_pressure_pa,
        # The rocket frame first, because it is the one the operator sees:
        # asked for "the force along each axis" of a rocket flying straight
        # up, the assistant used to quote the solver frame, where the body
        # lies along X, and call X the axial direction.
        axis_convention=AXIS_CONVENTION,
        forces_rocket_frame_n={
            "fx": result.force_rocket_n[0],
            "fy": result.force_rocket_n[1],
            "fz": result.force_rocket_n[2],
        },
        forces_solver_frame_n={
            "fx": result.force_x_n,
            "fy": result.force_y_n,
            "fz": result.force_z_n,
        },
        drag_n=result.drag_n,
        lift_n=result.lift_n,
        sideforce_n=result.sideforce_n,
        coefficients={
            "cd": result.cd,
            "cl": result.cl,
            "cs": result.cs,
            "cm_pitch": result.cm_pitch,
            "cn_normal": result.cn_normal,
            "cy_side": result.cy_side,
            "cl_roll": result.cl_roll,
            "cm_pitch_rocket": result.cm_pitch_rocket,
            "cn_yaw": result.cn_yaw,
        },
        center_of_pressure_rocket_frame=result.center_of_pressure_rocket,
        center_of_pressure_solver_frame=result.center_of_pressure,
        **_cop_from_nose(result.center_of_pressure_rocket, mesh_record),
        **_aero_extras(result),
        hinge_torques=[
            {
                "name": torque.name,
                "torque_nm": _finite_or_none(torque.torque_nm),
                "moment_vector_nm": [_finite_or_none(v) for v in torque.moment_vector_nm],
                "frame": torque.frame.value,
                "marker": torque.marker,
            }
            for torque in result.hinge_torques
        ],
        iterations=result.iterations,
        final_residual_rho=result.final_residual_rho,
        converged=result.converged,
        wall_time_s=result.wall_time_s,
        # An operator who is handed a silently rescued number will over-trust
        # it, so the assistant is told and asked to pass it on.
        rescued=result.rescued,
        notes=result.notes,
    )


# ---------------------------------------------------------------------------
# Tool 3: sensor thermal simulation
# ---------------------------------------------------------------------------


@server.tool(
    name="run_sensor_thermal_simulation",
    description=(
        "Predict the temperature a BMP580 sensor reads inside a 3D-printed "
        "enclosure with a ram-air sampling tube, mounted above a "
        "solar-irradiated surface such as a tram roof. Solves the coupled "
        "roof, housing, tube-flow and chamber energy balances, and runs the "
        "SU2 multizone conjugate solve when a thermal mesh_id is supplied. "
        "Returns the die temperature and the measurement bias relative to "
        "true ambient. Set analytic_only for an instant estimate with no mesh."
    ),
)
def run_sensor_thermal_simulation(
    enclosure_step: str = "",
    mesh_id: str | None = None,
    vehicle_speed_ms: float = 2.0,
    ambient_temp_c: float = 25.0,
    solar_flux_w_m2: float = 800.0,
    height_above_roof_m: float = 0.1,
    sensor_xyz: list[float] | None = None,
    housing_conductivity_w_mk: float = 0.18,
    housing_solar_absorptivity: float = 0.30,
    housing_emissivity: float = 0.90,
    roof_solar_absorptivity: float = 0.65,
    roof_emissivity: float = 0.85,
    sensor_power_w: float = 1.0e-3,
    analytic_only: bool = False,
    mpi_ranks: int | None = None,
) -> dict[str, Any]:
    """Predict the BMP580 reading and its bias.

    Parameters
    ----------
    enclosure_step:
        Path to the enclosure CAD, recorded with the run.
    mesh_id:
        Thermal mesh to solve on. Omit, or set analytic_only, to use the
        analytical model alone.
    vehicle_speed_ms:
        Vehicle speed driving ram air through the sampling tube.
    ambient_temp_c:
        True ambient air temperature in Celsius.
    solar_flux_w_m2:
        Global solar irradiance on the roof.
    height_above_roof_m:
        Intake height above the irradiated surface. Compared against the
        roof's thermal boundary-layer thickness to decide whether the intake
        samples ambient air.
    sensor_xyz:
        BMP580 die coordinate [x, y, z] in metres, in the enclosure frame.
    housing_* , roof_*:
        Material optical and thermal properties.
    sensor_power_w:
        Self-heating dissipation, typically 1 mW.
    analytic_only:
        Skip the CFD solve and return the analytical prediction.
    """
    try:
        params = ThermalParams(
            enclosure_step_path=enclosure_step or "(not supplied)",
            vehicle_speed_ms=vehicle_speed_ms,
            ambient_temp_c=ambient_temp_c,
            solar_flux_w_m2=solar_flux_w_m2,
            height_above_roof_m=height_above_roof_m,
            sensor_xyz=sensor_xyz or [0.03, 0.02, 0.015],
            housing_conductivity_w_mk=housing_conductivity_w_mk,
            housing_solar_absorptivity=housing_solar_absorptivity,
            housing_emissivity=housing_emissivity,
            roof_solar_absorptivity=roof_solar_absorptivity,
            roof_emissivity=roof_emissivity,
            sensor_power_w=sensor_power_w,
        )
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    analytic = estimate_sensor_bias(params)

    if analytic_only or mesh_id is None:
        return _ok(
            method="analytic",
            sensor_temp_c=analytic.sensor_temp_k - 273.15,
            sensor_temp_k=analytic.sensor_temp_k,
            ambient_temp_c=ambient_temp_c,
            delta_t_error_k=analytic.delta_t_error_k,
            roof_temp_c=analytic.roof_temp_k - 273.15,
            housing_temp_c=analytic.housing_temp_k - 273.15,
            tube_mass_flow_kg_s=analytic.tube_mass_flow_kg_s,
            tube_velocity_ms=analytic.tube_velocity_ms,
            roof_thermal_boundary_layer_m=analytic.thermal_boundary_layer_m,
            intake_in_roof_plume=analytic.intake_in_roof_plume,
            self_heating_rise_k=analytic.self_heating_rise_k,
            wall_coupling_rise_k=analytic.wall_coupling_rise_k,
        )

    store = _store()
    try:
        mesh_path = store.resolve_mesh_path(mesh_id)
    except RecordNotFoundError as error:
        return _error(str(error), mesh_id=mesh_id)

    record = store.create("thermal", {"mesh_id": mesh_id})
    try:
        result = run_thermal_case(
            params,
            mesh_path=mesh_path,
            working_directory=record.directory,
            runner=_runner(),
            solver=SolverParams(mpi_ranks=_ranks(mpi_ranks)),
            sim_id=record.record_id,
        )
    except Exception as error:
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), sim_id=record.record_id)

    store.write_json(record.record_id, "result.json", result)
    return _ok(
        method="conjugate_cfd",
        sim_id=result.sim_id,
        mesh_id=mesh_id,
        sensor_temp_c=result.sensor_temp_c,
        sensor_temp_k=result.sensor_temp_k,
        ambient_temp_c=result.ambient_temp_c,
        delta_t_error_k=result.delta_t_error_k,
        roof_temp_c=result.roof_temp_k - 273.15,
        housing_max_temp_c=result.housing_max_temp_k - 273.15,
        chamber_mean_temp_c=result.chamber_mean_temp_k - 273.15,
        tube_mass_flow_kg_s=result.tube_mass_flow_kg_s,
        analytic_delta_t_error_k=analytic.delta_t_error_k,
        iterations=result.iterations,
        converged=result.converged,
        wall_time_s=result.wall_time_s,
    )


# ---------------------------------------------------------------------------
# Tool: radiation-shield study (DoE -> response surface -> Monte Carlo)
# ---------------------------------------------------------------------------


def _geometry_image(kind: str, setup: Any) -> dict[str, Any]:
    """A picture of the study geometry for a reply, or nothing if it fails.

    Best effort: a study result is worth returning even when the drawing
    cannot be made (no OpenGL, an unreadable STEP).
    """
    try:
        from backend.study_preview import cached_preview

        return {"geometry_image_path": str(cached_preview(kind, setup))}
    except Exception as error:  # noqa: BLE001 - optional extra
        return {"geometry_image_note": f"geometry picture unavailable: {error}"}


def _study_preview(kind: str, setup: Any) -> dict[str, Any]:
    """Draw the study geometry with its loads."""
    try:
        from backend.study_preview import cached_preview

        path = cached_preview(kind, setup)
    except Exception as error:  # noqa: BLE001 - reported
        return _error(f"could not draw the geometry: {error}")
    shows = (
        "The radiation shield cut open along the wind (louvre plates, the "
        "thermometer point in red, sun from above, long-wave or hot roof from "
        "below, wind from the left) and the shield in its fluid domain."
        if kind == "shield"
        else "The SPS30 housing from outside with the oncoming air, and cut "
        "open lengthwise: side slit, plenum, baffle, sensor chamber, the SPS30 "
        "intake (green) with the fan suction, the weep hole and the air's path."
    )
    return _ok(image_path=str(path), shows=shows)


def _conditions(value: Any, model: Any) -> list[Any]:
    """A list of conditions from objects, dicts or JSON text."""
    from pydantic import BaseModel

    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        value = json.loads(text) if text else []
    if isinstance(value, (dict, BaseModel)):
        value = [value]
    return [item if isinstance(item, model) else model.model_validate(
        item.model_dump() if isinstance(item, BaseModel) else item) for item in value]


def _render_quantities(value: Any) -> list[str]:
    from backend.study_render import SINGLE_QUANTITIES

    if value is None or value == "" or value == []:
        return ["overview"]
    if isinstance(value, str):
        value = [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]
    if "all" in value:
        return list(SINGLE_QUANTITIES)
    return list(value)


def _study_extra_action(
    kind: str, store: Any, workflow: Any, action: str, study_id: str | None,
    params: Any, extra: dict[str, Any],
) -> dict[str, Any]:
    """evaluate, add_points and render, for either study kind."""
    condition_model = ShieldCondition if kind == "shield" else Sps30Condition
    if action == "evaluate":
        conditions = _conditions(extra.get("conditions"), condition_model) or [condition_model()]
        rows = workflow.evaluate_conditions(params.setup, conditions)
        return _ok(
            evaluator="analytic", rows=rows,
            note="Each row is the analytical model solved directly at that condition "
            "(missing inputs = the setup baseline); not CFD.",
        )
    if not study_id:
        return _error(f"action '{action}' needs study_id (a study prepared with prepare_cfd)")
    if action == "add_points":
        added = workflow.add_cfd_points(
            store, study_id, _conditions(extra.get("conditions"), condition_model),
            bool(extra.get("worst_case")),
        )
        return _ok(
            study_id=study_id,
            added=[p.model_dump(mode="json") for p in added],
            next_step="Run action 'solve_cfd' with this study_id to solve them; its reply "
            "compares the response surface with CFD at these points (surface_check).",
        )
    # render
    from backend.study_render import render_study_point

    folder = store.get(study_id).path("cfd")
    point = (extra.get("point") or "").strip()
    reports = workflow.point_reports(store, study_id)
    if not point or point.lower() == "worst":
        if not reports:
            return _error("no point of this study is solved yet; run solve_cfd first")
        point = _worst_point(reports) if point.lower() == "worst" else reports[0]["name"]
    plane = (extra.get("render_plane") or "y").strip().lower()
    images = []
    for quantity in _render_quantities(extra.get("render_quantity")):
        destination = store.get(study_id).path("renders", f"{point}_{quantity}_{plane}.png")
        images.append(str(render_study_point(folder, kind, point, quantity, destination, plane)))
    return _ok(study_id=study_id, point=point, image_path=images[0], image_paths=images,
               plane=plane)


def _worst_point(reports: list[dict]) -> str:
    from backend.study_render import worst_point

    return worst_point(reports)


def _auto_renders(kind: str, store: Any, workflow: Any, study_id: str) -> dict[str, Any]:
    from backend.study_render import render_solved_study

    return render_solved_study(store, kind, workflow, study_id)


def _study_sweep(
    kind: str,
    setup: Any,
    variable: str | None,
    start: float | None,
    stop: float | None,
    step: float | None,
) -> dict[str, Any]:
    """Solve the analytical model at fixed steps of one input."""
    from backend import parameter_sweep as sweeps

    if not variable or start is None or stop is None or step is None:
        return _error(
            "action 'sweep' needs sweep_variable, sweep_start, sweep_stop and sweep_step"
        )
    run = sweeps.shield_sweep if kind == "shield" else sweeps.sps30_sweep
    try:
        result = run(setup, variable.strip(), float(start), float(stop), float(step))
        sweeps.save_sweep(result, data_root() / "sweeps")
    except sweeps.SweepError as error:
        return _error(str(error))
    payload = sweeps.as_dict(result)
    payload.update(_geometry_image(kind, setup))
    return _ok(**payload)


def _as_overrides(value: Any, model: Any, label: str) -> dict[str, Any]:
    """A tool's override argument as a plain dict of the fields it sets.

    Accepts the typed object, a dict, or JSON text (some models send
    objects as strings); unknown keys are refused by name.
    """
    from pydantic import BaseModel

    if value is None:
        return {}
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except ValueError as error:
            raise ValueError(f"{label} must be an object (or its JSON text): {error}") from error
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return model.model_validate(value).model_dump(mode="json", exclude_none=True)
    raise ValueError(f"{label} must be an object, not {type(value).__name__}")


def _clean_variables(variables: dict[str, Any]) -> dict[str, Any]:
    """Drop distribution details that do not apply, instead of refusing them.

    A model filling every field of a typed object sends ``std: 0`` or a
    ``mean`` for a uniform range; those mean "not used", not an error.
    """
    cleaned = {}
    for name, overrides in variables.items():
        overrides = dict(overrides or {})
        distribution = overrides.get("distribution", "uniform")
        for key in ("std", "mean", "mode"):
            value = overrides.get(key)
            if value is None:
                continue
            unused = (
                (key == "std" and value <= 0.0)
                or (distribution == "uniform")
                or (distribution == "normal" and key == "mode")
                or (distribution == "triangular" and key in ("mean", "std"))
            )
            if unused:
                overrides.pop(key)
        cleaned[name] = overrides
    return cleaned


TAB_NAMES = {"shield": "the Radiation shield study tab", "sps30": "the SPS30 housing study tab"}


def _study_base(kind: str, study_id: str | None, load: Any) -> tuple[Any, str]:
    """What a call's overrides apply to, and where it came from.

    An existing study when one is named; otherwise whatever the operator
    has open on the study tab (their STEP file, optics, ranges), so "the
    shield I have open" means exactly that; otherwise the defaults.
    """
    if study_id:
        return load(_store(), study_id), f"study {study_id}"
    from core.workspace import active_study

    data = active_study(kind)
    if data:
        model = _study_model(kind)
        try:
            return model.model_validate(data), TAB_NAMES[kind]
        except Exception:  # noqa: BLE001 - a stale file is ignored
            pass
    return None, "program defaults"


def _study_model(kind: str) -> Any:
    if kind == "shield":
        from core.shield_models import ShieldStudyParams

        return ShieldStudyParams
    from core.sps30_models import Sps30StudyParams

    return Sps30StudyParams


def _with_applied(reply: dict[str, Any], applied: dict[str, Any]) -> dict[str, Any]:
    """Tell the caller what was actually used, so it can check its request."""
    if isinstance(reply, dict):
        reply.update(applied)
    return reply


def _applied_shield(params: Any, source: str) -> dict[str, Any]:
    setup = params.setup
    return {
        "setup_source": source,
        "applied_setup": setup.model_dump(mode="json"),
        "sky_longwave_used_w_m2": round(setup.sky_flux_w_m2(), 1),
        **({"sky_warning": setup.sky_note()} if setup.sky_note() else {}),
        "applied_optics": {side: {"solar_absorptivity": a, "emissivity": e}
                           for side, (a, e) in setup.side_optics().items()},
        "applied_variables": {
            name: {"minimum": v.minimum, "maximum": v.maximum,
                   "distribution": v.distribution.value, "scale": v.scale.value}
            for name, v in params.variables().items()
        },
        "applied_study": {
            "doe": params.doe.value, "doe_points": params.doe_points,
            "surrogate": params.surrogate.value,
            "monte_carlo_samples": params.monte_carlo_samples,
            "tolerance_k": params.tolerance_k, "seed": params.seed,
        },
    }


def _applied_sps30(params: Any, source: str) -> dict[str, Any]:
    return {
        "setup_source": source,
        "applied_setup": params.setup.model_dump(mode="json"),
        "applied_variables": {
            name: {"minimum": v.minimum, "maximum": v.maximum, "log": v.log}
            for name, v in params.variables().items()
        },
        "applied_study": {
            "doe": params.doe, "doe_points": params.doe_points,
            "surrogate": params.surrogate,
            "monte_carlo_samples": params.monte_carlo_samples, "seed": params.seed,
        },
    }


def _shield_params(
    base: Any,
    setup: dict[str, Any] | None,
    variables: dict[str, Any] | None,
    study: dict[str, Any] | None,
) -> Any:
    """Merge partial dictionaries onto a study definition and validate it."""
    from core.shield_models import ShieldStudyParams

    data = base.model_dump(mode="json") if base is not None else ShieldStudyParams().model_dump(mode="json")
    setup = dict(setup or {})
    from core.shield_models import MATERIAL_PRESETS

    preset = MATERIAL_PRESETS.get(setup.get("shield_material") or "")
    if preset:
        # A material named here sets its properties over the base study's;
        # anything given alongside it still wins.
        setup = {**preset, **setup}
    data["setup"].update(setup)
    for name, overrides in (variables or {}).items():
        if name not in ("wind_speed_ms", "solar_flux_w_m2", "bottom_flux_w_m2"):
            raise ValueError(
                f"unknown variable '{name}'; use wind_speed_ms, solar_flux_w_m2 "
                "or bottom_flux_w_m2"
            )
        data[name].update(overrides or {})
    data.update(study or {})
    return ShieldStudyParams.model_validate(data)


def _shield_summary(result: Any) -> dict[str, Any]:
    """The parts of a study result worth reading, flattened for the assistant."""
    mc = result.monte_carlo
    return {
        "study_id": result.study_id,
        "evaluator": result.evaluator.value,
        "design_points": [
            {
                "name": p.name,
                "wind_speed_ms": p.wind_speed_ms,
                "solar_flux_w_m2": p.solar_flux_w_m2,
                "bottom_flux_w_m2": p.bottom_flux_w_m2,
                "delta_t_k": p.delta_t_k,
            }
            for p in result.design_points
        ],
        "response_surface": {
            "kind": result.surrogate.kind.value,
            "points": result.surrogate.points,
            "r_squared": result.surrogate.r_squared,
            "leave_one_out_rmse_k": result.surrogate.loo_rmse_k,
        },
        "monte_carlo": {
            "samples": mc.samples,
            "mean_k": mc.mean_k,
            "std_k": mc.std_k,
            "p05_k": mc.p05_k,
            "p95_k": mc.p95_k,
            "p99_k": mc.p99_k,
            "abs_p95_k": mc.abs_p95_k,
            "worst_case": mc.worst_case,
            "reliability": mc.reliability,
            "tolerance_k": mc.tolerance_k,
            "sensitivities": mc.sensitivities,
        },
        "worst_case_rechecked_k": result.worst_case_check_k,
        "notes": result.notes,
    }


@server.tool(
    name="radiation_shield_study",
    description=(
        "Radiation-shield (thermometer screen) study after the reference "
        "methodology: a Design of Experiments over inlet wind speed, top solar "
        "radiation and bottom radiation, a response surface fitted to the "
        "solved points, and a Monte Carlo analysis on that surface giving the "
        "spread, the worst case and the reliability of T_monitor - T_inlet. "
        "action: 'analytic' (instant, analytical model), 'evaluate' (the "
        "model at given conditions), 'render' (pictures of a solved CFD point: "
        "air temperature, speed, streamlines, wall temperature), 'add_points' "
        "(extra CFD points, e.g. the worst case, to verify the surface), "
        "'sweep' (the "
        "analytical model solved directly at fixed steps of one input, e.g. "
        "wind 0.2-5 m/s every 0.2: sweep_variable, sweep_start, sweep_stop, "
        "sweep_step), 'preview' (a picture of the shield and its loads), "
        "'prepare_cfd' (mesh "
        "the 2 x 2 x 1.44 m domain, SU2 cases, Fluent/Workbench package), "
        "'solve_cfd' (run SU2 on the design points of study_id -- long), "
        "'import' (analyse design points solved elsewhere, e.g. Fluent, from "
        "results_csv), 'export_fluent', 'status'. solve_cfd and status return "
        "point_results (dT, convergence, wall change per radiation pass, "
        "oscillation per point); prepare_cfd returns the narrowest air gap and "
        "the cell size. Two-sided plates ARE supported: setup "
        "top_side_*/bottom_side_* absorptivity and emissivity."
    ),
)
def radiation_shield_study(
    action: str = "analytic",
    study_id: str | None = None,
    setup: ShieldSetupOverrides | str | None = None,
    variables: ShieldVariablesOverrides | str | None = None,
    study: ShieldStudyOverrides | str | None = None,
    cfd: ShieldCfdOverrides | str | None = None,
    results_csv: str | None = None,
    max_points: int | None = None,
    sweep_variable: str | None = None,
    sweep_start: float | None = None,
    sweep_stop: float | None = None,
    sweep_step: float | None = None,
    conditions: list[ShieldCondition] | str | None = None,
    worst_case: bool = False,
    point: str | None = None,
    render_quantity: list[str] | str | None = None,
    render_plane: str | None = None,
    render_after: bool = True,
) -> dict[str, Any]:
    """Run or continue a radiation-shield study.

    Parameters
    ----------
    action:
        'analytic', 'sweep', 'preview', 'prepare_cfd', 'solve_cfd',
        'import', 'export_fluent' or 'status'.
        'sweep' solves the analytical model directly at every value of ONE
        input from sweep_start to sweep_stop in steps of sweep_step (e.g.
        wind 0.2-5 m/s every 0.2) with the other inputs at the setup's
        baseline (setup.wind_speed_ms / solar_flux_w_m2 / bottom_flux_w_m2,
        defaults 1 m/s, 1000, 300 W/m2) and returns every row as a table.
        Use it whenever the operator asks for values at given steps -- never
        read such a table off the response surface. 'preview' draws the
        shield geometry with the sun, bottom flux, wind, thermometer and
        domain (image_path); 'analytic' and 'sweep' also return it as
        geometry_image_path.
    study_id:
        An existing study ('shield-...'): required for solve_cfd,
        export_fluent and status; optional for import (its parameters are
        reused).
    setup:
        Overrides of the setup (only the fields to change; the base is the
        study_id's study, else what the operator has open on the Radiation
        shield study tab, else the defaults -- see setup_source and
        applied_setup in the reply). Any of: shield_step_path, scale_to_meters,
        shield_size_m [x,y,z], plate_count, domain_size_m [length along the
        wind, width, height] (default [2.0, 2.0, 1.44]), thermometer_xyz_m
        (monitor point relative to the shield centre), ambient_temp_c,
        wind_speed_ms, solar_flux_w_m2, bottom_mode ('ground_flux' or
        'roof_temperature'), bottom_flux_w_m2, bottom_temperature_k (343 K
        = 70 C roof), roof_emissivity, sky_longwave_w_m2, ground_albedo,
        shield_solar_absorptivity, shield_emissivity,
        top_side_solar_absorptivity, top_side_emissivity,
        bottom_side_solar_absorptivity, bottom_side_emissivity (two-sided
        plates: faces looking up / down; null = the shield values),
        shield_conductivity_w_mk, ventilation_coefficient.
    variables:
        Ranges and distributions of the three inputs, keyed
        'wind_speed_ms', 'solar_flux_w_m2', 'bottom_flux_w_m2', each
        {"minimum", "maximum", "distribution": uniform|normal|triangular,
        "mean", "std", "mode", "scale": linear|log}. Defaults: wind 0.5-5
        m/s (log), solar 800-1200 W/m2, bottom 300-800 W/m2, all uniform.
    study:
        doe ('ccd' face-centred, 15 points; or 'lhs'), doe_points (LHS),
        surrogate ('quadratic' or 'rbf'), monte_carlo_samples (default
        10000), tolerance_k (reliability threshold, default 0.5), seed.
    cfd:
        SU2 settings for prepare_cfd: mesh_resolution (coarse/medium/fine),
        turbulence_model (SST/SA; SU2 has no standard k-epsilon, the
        Fluent package uses it), buoyancy, radiation_passes,
        iterations_first_pass, iterations_later_passes,
        radiation_classes, rays_per_face, mpi_ranks.
    results_csv:
        For 'import': a CSV of solved design points (this program's
        design_points.csv with delta_t_k filled in, or a Workbench export).
    max_points:
        For 'solve_cfd': solve at most this many points in this call.
    conditions:
        For 'evaluate' (the analytical model at each condition, one row
        each) and 'add_points' (extra CFD points X1, X2, ... for the next
        solve_cfd): a list of {"wind_speed_ms", "solar_flux_w_m2",
        "bottom_flux_w_m2"}; missing inputs = the setup baseline.
    worst_case:
        For 'add_points': also add the study's Monte Carlo worst case.
    point, render_quantity, render_plane:
        For 'render' on a solved CFD study: the point ('DP7', 'X1',
        'worst' = largest |dT|; default the first solved), what to draw
        ('overview' = all four in one 2x2 picture, 'temperature',
        'velocity', 'streamlines', 'wall_temperature', a list of them, or
        'all'; default overview) and the cutting plane ('y' along the wind
        through the thermometer, 'x', 'z').
    render_after:
        For 'solve_cfd': draw overview pictures of the baseline point and
        the worst solved point when the solve ends (default true); they
        come back in image_paths -- show them to the user.
    sweep_variable, sweep_start, sweep_stop, sweep_step:
        For 'sweep': 'wind_speed_ms', 'solar_flux_w_m2' or
        'bottom_flux_w_m2', and its first value, last value and increment
        (plain numbers in m/s or W/m2).
    """
    from backend import shield_workflow as workflow
    from core.shield_models import ShieldCfdSettings

    store = _store()
    action = (action or "").strip().lower()
    known = (
        "analytic", "sweep", "evaluate", "preview", "prepare_cfd", "solve_cfd",
        "add_points", "render", "import",
        "export_fluent", "status",
    )
    if action not in known:
        return _error(f"unknown action '{action}'; use {', '.join(known)}")
    try:
        base, source = _study_base("shield", study_id, workflow.load_params)
        params = _shield_params(
            base,
            _as_overrides(setup, ShieldSetupOverrides, "setup"),
            _clean_variables(_as_overrides(variables, ShieldVariablesOverrides, "variables")),
            _as_overrides(study, ShieldStudyOverrides, "study"),
        )
        settings = ShieldCfdSettings.model_validate(
            _as_overrides(cfd, ShieldCfdOverrides, "cfd")
        )
    except RecordNotFoundError as error:
        return _error(str(error))
    except Exception as error:  # noqa: BLE001 - validation message is the point
        return _error(f"invalid parameters: {error}")
    return _with_applied(
        _run_shield_action(
            store, workflow, action, study_id, params, settings, results_csv,
            max_points, sweep_variable, sweep_start, sweep_stop, sweep_step,
            {"conditions": conditions, "worst_case": worst_case, "point": point,
             "render_quantity": render_quantity, "render_plane": render_plane,
             "render_after": render_after},
        ),
        _applied_shield(params, source),
    )


def _run_shield_action(
    store, workflow, action, study_id, params, settings, results_csv,
    max_points, sweep_variable, sweep_start, sweep_stop, sweep_step, extra=None,
) -> dict[str, Any]:
    """One action of radiation_shield_study, with validated parameters."""
    extra = extra or {}
    try:
        if action in ("evaluate", "add_points", "render"):
            return _study_extra_action("shield", store, workflow, action, study_id, params, extra)
        if action == "sweep":
            return _study_sweep(
                "shield", params.setup, sweep_variable, sweep_start, sweep_stop, sweep_step
            )
        if action == "preview":
            return _study_preview("shield", params.setup)
        if action == "analytic":
            result = workflow.run_analytic(store, params)
            return _ok(**_shield_summary(result), **_geometry_image("shield", params.setup))
        if action == "import":
            if not results_csv:
                return _error("action 'import' needs results_csv")
            result = workflow.analyse_imported(store, params, results_csv, study_id)
            return _ok(**_shield_summary(result))
        if action == "prepare_cfd":
            prepared = workflow.prepare_cfd(store, params, settings, on_line=_broadcast_line)
            return _ok(
                **prepared,
                next_step=(
                    "Run action 'solve_cfd' with this study_id to solve the design "
                    "points here, or run the script on the solving computer; the "
                    "Fluent package is in fluent_folder."
                ),
            )
        if not study_id:
            return _error(f"action '{action}' needs study_id")
        if action == "solve_cfd":
            summary = workflow.solve_cfd(
                store, study_id, _runner(), on_line=_broadcast_line, max_points=max_points
            )
            _broadcast_finished()
            result = summary.pop("result")
            if result is not None:
                summary.update(_shield_summary(result))
            if extra.get("render_after", True):
                summary.update(_auto_renders("shield", store, workflow, study_id))
            return _ok(**summary)
        if action == "export_fluent":
            folder = workflow.export_package(store, study_id)
            return _ok(study_id=study_id, fluent_folder=str(folder))
        if action == "status":
            result = workflow.load_result(store, study_id)
            payload: dict[str, Any] = {"study_id": study_id, "params": params.model_dump(mode="json")}
            try:
                points = workflow.cfd_points(store, study_id)
                payload["cfd_points_solved"] = sum(p.delta_t_k is not None for p in points)
                payload["cfd_points_total"] = len(points)
                reports = workflow.point_reports(store, study_id)
                payload["point_results"] = workflow.point_table(reports)
                payload["checks"] = workflow.point_checks(reports)
            except Exception:  # noqa: BLE001 - not a CFD study
                pass
            if result is not None:
                payload.update(_shield_summary(result))
            return _ok(**payload)
    except Exception as error:  # noqa: BLE001 - reported to the caller
        return _error(str(error), study_id=study_id)
    return _error(f"unknown action '{action}'")  # pragma: no cover - listed above


# ---------------------------------------------------------------------------
# Tool: SPS30 housing study (static ports, plenum, water impactor)
# ---------------------------------------------------------------------------


def _sps30_summary(result: Any) -> dict[str, Any]:
    return {
        "study_id": result.study_id,
        "evaluator": result.evaluator.value,
        "design_points": [p.model_dump(mode="json") for p in result.points],
        "reliability": result.reliability,
        "reliability_by_goal": result.reliability_by_goal,
        "worst_failing_condition": result.first_failure,
        "outputs": {
            name: {
                "mean": o.mean, "p05": o.p05, "p95": o.p95, "min": o.minimum, "max": o.maximum,
                "worst_case": o.worst_case, "sensitivities": o.sensitivities,
                "r_squared": o.r_squared, "leave_one_out_rmse": o.loo_rmse,
            }
            for name, o in result.outputs.items()
        },
        "notes": result.notes,
    }


@server.tool(
    name="sps30_housing_study",
    description=(
        "SPS30 particulate-sensor housing study: static side ports, a plenum and "
        "a baffle that stops water droplets. A DoE over platform speed, yaw "
        "(crosswind) and droplet diameter, response surfaces and a Monte Carlo "
        "give the maximum air velocity at the sensor face (goal < 1 m/s), the "
        "share of droplets reaching the face (goal 0) and the chamber exchange "
        "flow. action: 'analytic' (instant lumped model), 'evaluate', "
        "'render', 'add_points' (as for the shield), 'sweep' (the lumped "
        "model solved directly at fixed steps of one input: sweep_variable, "
        "sweep_start, sweep_stop, sweep_step), 'preview' (a picture of the "
        "housing outside and cut open, with the fan), 'prepare_cfd' (mesh, "
        "SU2 cases, Fluent/Workbench package), 'solve_cfd' (SU2 SST air flow "
        "plus droplet tracking per design point -- long), 'import' (points "
        "solved in Fluent, from results_csv), 'export_fluent', 'status'. "
        "solve_cfd and status return point_results (face velocity, penetration, "
        "exchange flow, convergence, oscillation per point)."
    ),
)
def sps30_housing_study(
    action: str = "analytic",
    study_id: str | None = None,
    setup: Sps30SetupOverrides | str | None = None,
    variables: Sps30VariablesOverrides | str | None = None,
    study: Sps30StudyOverrides | str | None = None,
    cfd: Sps30CfdOverrides | str | None = None,
    results_csv: str | None = None,
    max_points: int | None = None,
    sweep_variable: str | None = None,
    sweep_start: float | None = None,
    sweep_stop: float | None = None,
    sweep_step: float | None = None,
    conditions: list[Sps30Condition] | str | None = None,
    worst_case: bool = False,
    point: str | None = None,
    render_quantity: list[str] | str | None = None,
    render_plane: str | None = None,
    render_after: bool = True,
) -> dict[str, Any]:
    """Run or continue an SPS30 housing study.

    Parameters
    ----------
    action:
        'analytic', 'sweep', 'preview', 'prepare_cfd', 'solve_cfd', 'import',
        'export_fluent', 'status'.
        'sweep' solves the analytical model directly at every value of ONE
        input from sweep_start to sweep_stop in steps of sweep_step, the
        other inputs at the setup's baseline (setup.speed_ms 20 m/s,
        yaw_deg 0, droplet_um 100), and returns every row as a table. Use it
        whenever the operator asks for values at given steps -- never read
        such a table off the response surface. 'preview' draws the housing
        outside and cut open (slits, plenum, baffle, sensor chamber, SPS30
        intake with the fan, weep hole) as image_path; 'analytic' and
        'sweep' also return it as geometry_image_path.
    study_id:
        An existing 'sps30-...' study (solve_cfd, export_fluent, status; optional for import).
    setup:
        Overrides (only the fields to change; the base is the study_id's
        study, else what the operator has open on the SPS30 housing study
        tab, else the defaults -- see setup_source and applied_setup in the
        reply) of: housing_step_path (empty = built-in housing),
        scale_to_meters, sensor_face_center_m, sensor_face_normal ('-x'...),
        sensor_face_size_m [a, b], chamber_plane_x_m, fan_enabled,
        fan_flow_lpm, forward_axis (travel direction in the CAD, '+x', '-x',
        '+y', '-y'), domain_multipliers {upstream, downstream, lateral,
        vertical}, ambient_temp_c, water_density_kg_m3, speed_ms, yaw_deg,
        droplet_um, port_area_m2, port_width_m, plenum_area_m2,
        baffle_gap_m, chamber_area_m2, chamber_fraction,
        max_face_velocity_ms (goal, 1.0), max_penetration (goal, 0),
        min_exchange_flow_lpm (goal, 0 = off).
    variables:
        Ranges keyed 'speed_ms' (default 5-35), 'yaw_deg' (-20..20),
        'droplet_um' (10-2000, log), each {"minimum", "maximum",
        "distribution": uniform|normal|triangular, "mean", "std", "mode", "log"}.
    study:
        doe ('ccd' 15 points or 'lhs'), doe_points, surrogate ('rbf' or
        'quadratic'), monte_carlo_samples, seed.
    cfd:
        mesh_resolution, iterations, mpi_ranks, droplets (per point),
        random_walk, seed.
    results_csv:
        For 'import': design_points.csv filled in, or a Workbench export.
    max_points:
        For 'solve_cfd': solve at most this many points in this call.
    conditions, worst_case, point, render_quantity, render_plane:
        As for radiation_shield_study: 'evaluate' and 'add_points' take
        conditions [{"speed_ms", "yaw_deg", "droplet_um"}] (worst_case = the
        worst failing condition); 'render' draws a solved point ('y' plane
        through the SPS30 intake by default).
    sweep_variable, sweep_start, sweep_stop, sweep_step:
        For 'sweep': 'speed_ms', 'yaw_deg' or 'droplet_um', and its first
        value, last value and increment (plain numbers in m/s, degrees or
        micrometres).
    """
    from backend import sps30_workflow as workflow
    from core.sps30_models import Sps30CfdSettings, Sps30StudyParams

    store = _store()
    action = (action or "").strip().lower()
    known = (
        "analytic", "sweep", "evaluate", "preview", "prepare_cfd", "solve_cfd",
        "add_points", "render", "import",
        "export_fluent", "status",
    )
    if action not in known:
        return _error(f"unknown action '{action}'; use {', '.join(known)}")
    try:
        base, source = _study_base("sps30", study_id, workflow.load_params)
        data = (base or Sps30StudyParams()).model_dump(mode="json")
        data["setup"].update(_as_overrides(setup, Sps30SetupOverrides, "setup"))
        for name, overrides in _clean_variables(
            _as_overrides(variables, Sps30VariablesOverrides, "variables")
        ).items():
            data[name].update(overrides or {})
        data.update(_as_overrides(study, Sps30StudyOverrides, "study"))
        params = Sps30StudyParams.model_validate(data)
        settings = Sps30CfdSettings.model_validate(_as_overrides(cfd, Sps30CfdOverrides, "cfd"))
    except RecordNotFoundError as error:
        return _error(str(error))
    except Exception as error:  # noqa: BLE001
        return _error(f"invalid parameters: {error}")
    return _with_applied(
        _run_sps30_action(
            store, workflow, action, study_id, params, settings, results_csv,
            max_points, sweep_variable, sweep_start, sweep_stop, sweep_step,
            {"conditions": conditions, "worst_case": worst_case, "point": point,
             "render_quantity": render_quantity, "render_plane": render_plane,
             "render_after": render_after},
        ),
        _applied_sps30(params, source),
    )


def _run_sps30_action(
    store, workflow, action, study_id, params, settings, results_csv,
    max_points, sweep_variable, sweep_start, sweep_stop, sweep_step, extra=None,
) -> dict[str, Any]:
    """One action of sps30_housing_study, with validated parameters."""
    extra = extra or {}
    try:
        if action in ("evaluate", "add_points", "render"):
            return _study_extra_action("sps30", store, workflow, action, study_id, params, extra)
        if action == "sweep":
            return _study_sweep(
                "sps30", params.setup, sweep_variable, sweep_start, sweep_stop, sweep_step
            )
        if action == "preview":
            return _study_preview("sps30", params.setup)
        if action == "analytic":
            return _ok(
                **_sps30_summary(workflow.run_analytic(store, params)),
                **_geometry_image("sps30", params.setup),
            )
        if action == "import":
            if not results_csv:
                return _error("action 'import' needs results_csv")
            return _ok(**_sps30_summary(workflow.analyse_imported(store, params, results_csv, study_id)))
        if action == "prepare_cfd":
            return _ok(**workflow.prepare_cfd(store, params, settings, on_line=_broadcast_line))
        if not study_id:
            return _error(f"action '{action}' needs study_id")
        if action == "solve_cfd":
            summary = workflow.solve_cfd(store, study_id, _runner(), _broadcast_line, max_points)
            _broadcast_finished()
            result = summary.pop("result")
            if result is not None:
                summary.update(_sps30_summary(result))
            if extra.get("render_after", True):
                summary.update(_auto_renders("sps30", store, workflow, study_id))
            return _ok(**summary)
        if action == "export_fluent":
            return _ok(study_id=study_id, fluent_folder=str(workflow.export_package(store, study_id)))
        payload: dict[str, Any] = {"study_id": study_id, "params": params.model_dump(mode="json")}
        try:
            payload["point_results"] = workflow.point_table(workflow.point_reports(store, study_id))
        except Exception:  # noqa: BLE001 - not a CFD study
            pass
        result = workflow.load_result(store, study_id)
        if result is not None:
            payload.update(_sps30_summary(result))
        return _ok(**payload)
    except Exception as error:  # noqa: BLE001
        return _error(str(error), study_id=study_id)


# ---------------------------------------------------------------------------
# Tool 4: visualisation
# ---------------------------------------------------------------------------


@server.tool(
    name="generate_cfd_visualization",
    description=(
        "Render a publication-quality image from a completed simulation. "
        "Modes: 'surface_pressure' (body Cp or absolute pressure), "
        "'mach_slice' (cutting plane showing oblique shocks and "
        "Prandtl-Meyer expansion; Mach is computed from the velocity for "
        "incompressible runs, which write none), 'velocity_slice' (air "
        "speed in m/s on the cutting plane -- the clearer picture below "
        "Mach 0.3), 'schlieren' (density gradient on the "
        "cutting plane, like a wind-tunnel schlieren photograph -- the "
        "clearest picture of a shock wave, and the one to use when asked to "
        "show one), 'streamlines' (seeded flow paths coloured "
        "by velocity or temperature) and 'thermal' (temperature contours with "
        "the sensor marked). Saves a PNG and returns its path; the image "
        "also appears in the program's Graphics tab, where the operator can "
        "view and export it. Rocket results are drawn standing up, nose "
        "along +Z; for a Mach slice use camera_view 'side', which looks "
        "straight at the cutting plane."
    ),
)
def generate_cfd_visualization(
    sim_id: str,
    visualization_type: str = "surface_pressure",
    camera_view: str = "isometric",
    slice_normal: list[float] | None = None,
    colormap: str = "turbo",
    resolution: str = "4k",
    output_path: str | None = None,
    frame: str | None = None,
) -> dict[str, Any]:
    """Render a result image.

    Parameters
    ----------
    sim_id:
        Identifier of a completed simulation, or of one point of a sweep
        as the sweep lists it ("<sweep_id>-003"): every sweep point keeps
        its full solution, so there is no need to re-run it to draw it.
    visualization_type:
        'surface_pressure', 'mach_slice', 'velocity_slice', 'schlieren',
        'streamlines' or 'thermal'.
    camera_view:
        'isometric', 'front', 'back', 'side', 'top', 'bottom',
        'nose_quarter' or 'tail_quarter'.
    slice_normal:
        Cutting-plane normal for slice modes, in the frame drawn; defaults
        to [0, 1, 0], the pitch plane an angle of attack tilts the rocket in.
    colormap:
        'turbo', 'coolwarm', 'viridis', 'jet', 'plasma' or 'inferno'.
    resolution:
        'preview', 'hd', '2k' or '4k'.
    output_path:
        Destination PNG; defaults to a file inside the run directory, which
        is where the Graphics tab looks. Give a path to export elsewhere.
    frame:
        'rocket' (nose along +Z, as the program shows it) or 'solver' (body
        along +X). Null picks 'rocket' for aerodynamic runs and 'solver'
        for thermal ones.
    """
    return render_run_image(
        _store(),
        sim_id,
        visualization_type=visualization_type,
        camera_view=camera_view,
        slice_normal=slice_normal,
        colormap=colormap,
        resolution=resolution,
        output_path=output_path,
        frame=frame,
    )


def render_run_image(
    store: RunStore,
    sim_id: str,
    visualization_type: str = "surface_pressure",
    camera_view: str = "isometric",
    slice_normal: list[float] | None = None,
    colormap: str = "turbo",
    resolution: str = "4k",
    output_path: str | None = None,
    frame: str | None = None,
) -> dict[str, Any]:
    """Render one image of a stored run, as the tool does.

    Shared with the Graphics tab, so a picture drawn from the interface and
    one the assistant asks for come out identical: same frame, same caption,
    same place in the registry.
    """
    solution_directory: Path | None = None
    point_label = ""
    try:
        record = store.get(sim_id)
    except RecordNotFoundError as error:
        # A sweep point: "<sweep_id>-003" lives in the sweep's point_003
        # folder, with a full volume solution of its own. The assistant used
        # to conclude that sweeps kept no solutions, and re-ran every point
        # as a separate simulation just to draw it.
        match = re.fullmatch(rf"({RUN_ID_PATTERN})-(\d{{3}})", sim_id)
        control = re.fullmatch(rf"({RUN_ID_PATTERN})-d(\d{{2}})-a(\d{{2}})", sim_id)
        if control:
            # A fin-deflection sweep point ("<sweep>-d04-a01", the sim_id its
            # table reports) lives in delta_04/alpha_01. The assistant was
            # told "no record" for every one of them and drew nothing.
            try:
                record = store.get(control.group(1))
            except RecordNotFoundError:
                return _error(str(error), sim_id=sim_id)
            solution_directory = record.path(
                f"delta_{control.group(2)}", f"alpha_{control.group(3)}"
            )
            if not solution_directory.is_dir():
                return _error(
                    f"sweep {control.group(1)} has no point d{control.group(2)}-a{control.group(3)}",
                    sim_id=sim_id,
                )
            match = None
            point_label = f"d{control.group(2)}_a{control.group(3)}"
        elif not match:
            return _error(str(error), sim_id=sim_id)
        if match:
            try:
                record = store.get(match.group(1))
            except RecordNotFoundError:
                return _error(str(error), sim_id=sim_id)
            solution_directory = record.path(f"point_{match.group(2)}")
            if not solution_directory.is_dir():
                return _error(f"sweep {match.group(1)} has no point {match.group(2)}", sim_id=sim_id)
            point_label = f"point_{match.group(2)}"

    frame = frame or ("rocket" if record.kind in ("aero", "sweep") else "solver")
    title = _render_title(record, visualization_type)
    if point_label:
        title = f"{title}  |  {point_label}"

    try:
        from backend.visualizer import render_visualization
    except Exception as error:  # pragma: no cover - optional dependency
        return _error(f"visualisation unavailable: {error}")

    stem = f"{point_label + '_' if point_label else ''}{visualization_type}_{camera_view}"
    destination = Path(output_path or record.path("renders", f"{stem}.png"))

    try:
        path = render_visualization(
            solution_directory or record.directory,
            visualization_type,
            destination,
            camera_view=camera_view,
            slice_normal=tuple(slice_normal or (0.0, 1.0, 0.0)),
            colormap=colormap,
            resolution=resolution,
            frame=frame,
            title=title,
        )
    except Exception as error:
        return _error(str(error), sim_id=sim_id)

    return _ok(
        sim_id=sim_id,
        image_path=str(path),
        visualization_type=visualization_type,
        camera_view=camera_view,
        colormap=colormap,
        resolution=resolution,
        frame=frame,
        axis_convention=AXIS_CONVENTION if frame == "rocket" else None,
    )


def _render_title(record: Any, visualization_type: str) -> str:
    """A caption naming the case, so an exported image stands on its own."""
    # The flow condition is added by the renderer from the run's own solver
    # configuration, which sweep points have too.
    label = visualization_type.replace("_", " ")
    parts = [label, record.record_id]
    return "  |  ".join(parts)


# ---------------------------------------------------------------------------
# Tool 5: parametric sweep
# ---------------------------------------------------------------------------


@server.tool(
    name="run_parametric_sweep",
    description=(
        "Run a batch of aerodynamic simulations across a swept parameter "
        "('mach', 'aoa', 'sideslip' or 'altitude'), reusing one mesh. Cases "
        "run sequentially so memory stays within a 16 GB budget, and a point "
        "that fails is recorded without discarding the rest. Returns summary "
        "curves plus the peak values a designer sizes hardware from, "
        "including the maximum hinge torque across the sweep."
    ),
)
def run_parametric_sweep_tool(
    mesh_id: str,
    param_name: str = "mach",
    values: list[float] | None = None,
    fixed_params: dict[str, Any] | None = None,
    hinge_axes: list[dict[str, Any]] | None = None,
    mpi_ranks: int | None = None,
    stop_on_error: bool = False,
    pivot_height_m: float | None = None,
    cg_rocket_m: list[float] | None = None,
) -> dict[str, Any]:
    """Sweep one parameter across a list of values.

    Parameters
    ----------
    mesh_id:
        Mesh shared by every point.
    param_name:
        Parameter to vary: 'mach', 'aoa', 'sideslip' or 'altitude'.
    values:
        Values to run, e.g. [0.5, 1.0, 1.5, 2.0, 2.5].
    fixed_params:
        Conditions held constant, e.g.
        {"aoa_deg": 5, "altitude_m": 1000, "velocity_type": "mach",
         "velocity_val": 2.0}.
    hinge_axes:
        Fin hinge definitions, as for run_aerodynamic_simulation.
    mpi_ranks:
        MPI ranks per case.
    stop_on_error:
        Abort at the first failure instead of continuing.
    pivot_height_m:
        Moves the tilt axis (the pivot) up (+) or down (-) from the body
        axis, in metres, relative to the air at zero angle of attack: "up"
        is the side a positive angle of attack lifts the model towards
        (rocket +X). The flow is unchanged -- the solver tilts the air, not
        the model -- but pitching moments (cm_pitch) are taken about the
        pivot.
    cg_rocket_m:
        Centre of gravity in the rocket frame; moments, coefficients and the
        static margin of every point are taken about it.
    """
    store = _store()
    try:
        mesh_path = store.resolve_mesh_path(mesh_id)
        mesh_record = store.get(mesh_id)
    except RecordNotFoundError as error:
        return _error(str(error), mesh_id=mesh_id)

    if not values:
        return _error("a sweep needs at least one value in 'values'")

    gate = _orientation_gate(_mesh_geometry_key(store, mesh_record), mesh_id=mesh_id)
    if gate is not None:
        return gate

    fixed = dict(fixed_params or {})
    try:
        axes = _hinge_axes(hinge_axes)
        base = AeroRunRequest(
            mesh_id=mesh_id,
            flow=FlowParams(
                velocity_type=VelocityType(fixed.get("velocity_type", "mach")),
                velocity_value=float(fixed.get("velocity_val", 2.0)),
                aoa_deg=float(fixed.get("aoa_deg", 0.0)),
                sideslip_deg=float(fixed.get("sideslip_deg", 0.0)),
                altitude_m=float(fixed.get("altitude_m", 0.0)),
            ),
            solver=SolverParams(
                mpi_ranks=_ranks(mpi_ranks),
                max_iterations=int(fixed.get("max_iterations") or _iteration_limit()),
            ),
            reference=ReferenceValues(
                moment_origin=_pivot_origin(None, pivot_height_m),
                cg_rocket_m=cg_rocket_m,
            ),
            hinge_axes=axes,
        )
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    record = store.create("sweep", {"mesh_id": mesh_id, "parameter": param_name})
    try:
        sweep = run_parametric_sweep(
            base,
            parameter=param_name,
            values=values,
            mesh_path=mesh_path,
            output_root=record.directory,
            runner=_runner(),
            reference_area_m2=float(
                mesh_record.metadata.get("reference_area_m2", 1.0)
            ),
            reference_length_m=float(
                mesh_record.metadata.get("reference_length_m", 1.0)
            ),
            stop_on_error=stop_on_error,
            on_iteration=_broadcast_iteration,
            on_line=_broadcast_line,
        )
    except Exception as error:
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), sweep_id=record.record_id)
    finally:
        _broadcast_finished()

    report = sweep.as_dict()
    for point in report["points"]:
        if point.get("succeeded"):
            point.update(_cop_from_nose(point.get("center_of_pressure_rocket"), mesh_record))
    store.write_json(record.record_id, "sweep.json", report)
    return _ok(sweep_id=record.record_id, **report)


@server.tool(
    name="run_fin_deflection_sweep",
    description=(
        "Sweep the deflection of all-moving fins -- in 'pitch', 'yaw' or "
        "'roll' mode, or 'single' fins -- optionally against several angles "
        "of attack (a 2D alpha x delta sweep). Every deflection is re-meshed "
        "from the geometry of mesh_id with the fins turned, then solved. "
        "Returns the aerodynamic derivatives CN_alpha, Cm_alpha, CN_delta, "
        "Cm_delta, Cn_delta, Cl_delta, Ch_alpha and Ch_delta (hinge moment "
        "per fin), the centre of pressure against alpha and against delta, "
        "and writes the tables as CSV and JSON for a flight simulator. Slow: "
        "one mesh per deflection plus one solve per point."
    ),
)
def run_fin_deflection_sweep(
    mesh_id: str,
    fins: list[dict[str, Any]],
    mode: str = "pitch",
    deflections_deg: list[float] | None = None,
    alphas_deg: list[float] | None = None,
    selected_fins: list[str] | None = None,
    velocity_type: str = "tas",
    velocity_val: float = 50.0,
    sideslip_deg: float = 0.0,
    altitude_m: float = 0.0,
    cg_rocket_m: list[float] | None = None,
    mpi_ranks: int | None = None,
    max_iterations: int | None = None,
    averaging_window_iterations: int = 0,
    stop_on_error: bool = False,
) -> dict[str, Any]:
    """Fin deflection sweep and the derivatives it gives.

    Parameters
    ----------
    mesh_id:
        A mesh of the UNDEFLECTED rocket; its geometry settings (file, nose,
        scale, mesh resolution) are reused for every deflected mesh. The STEP
        file must hold each movable fin as its own solid.
    fins:
        Every movable fin: {"name": "fin_py", "point": [x, y, z],
        "direction": [u, v, w], "frame": "rocket", "solid_index": null}.
        Hinge axes in the rocket frame (metres, nose +Z, origin at the nose
        tip); for a cruciform rocket the four radial axes. The torque about
        each is reported as hinge_<name>_nm and Ch[<name>].
    mode:
        'pitch': the fins along rocket +-Y deflect so all push towards +X
        (like a positive alpha); 'yaw': the fins along +-X push towards +Y;
        'roll': all fins +delta (rolls clockwise seen from the nose,
        negative M_z); 'single': only selected_fins, each +delta. Positive
        deflection of one fin is right-handed about its axis pointing out of
        the body.
    deflections_deg:
        Commanded deflections, e.g. [-10, -5, 0, 5, 10]. Include 0: each
        deflected point then carries its control increment against it.
    alphas_deg:
        Angles of attack solved on every deflection; default [0]. Give
        several for a 2D sweep and for CN_alpha / Cm_alpha.
    selected_fins:
        For mode 'single', the fin names to move.
    velocity_type, velocity_val, sideslip_deg, altitude_m:
        Flight condition, as for run_aerodynamic_simulation. 20-80 m/s is
        solved incompressible.
    cg_rocket_m:
        Centre of gravity, rocket frame; moments and the static margin are
        taken about it. Strongly recommended.
    averaging_window_iterations:
        Average forces over the last N iterations (oscillating blunt bodies).
    """
    from backend.control_sweep import ControlSweepError, run_control_sweep

    store = _store()
    try:
        mesh_record = store.get(mesh_id)
        mesh_request = MeshRequest.model_validate(
            store.read_json(mesh_id, "mesh_request.json")
        )
    except RecordNotFoundError as error:
        return _error(str(error), mesh_id=mesh_id)
    except Exception as error:  # noqa: BLE001 - reported
        return _error(
            f"mesh {mesh_id} has no stored geometry settings to re-mesh from: {error}",
            mesh_id=mesh_id,
        )
    if not fins:
        return _error("give the movable fins: their hinge axes and names")

    gate = _orientation_gate(_mesh_geometry_key(store, mesh_record), mesh_id=mesh_id)
    if gate is not None:
        return gate

    try:
        movable = _fin_deflections(fins)
        run_request = AeroRunRequest(
            mesh_id=mesh_id,
            flow=FlowParams(
                velocity_type=VelocityType(velocity_type),
                velocity_value=velocity_val,
                aoa_deg=float((alphas_deg or [0.0])[0]),
                sideslip_deg=sideslip_deg,
                altitude_m=altitude_m,
            ),
            solver=SolverParams(
                mpi_ranks=_ranks(mpi_ranks),
                max_iterations=max_iterations or _iteration_limit(),
                averaging_window_iterations=averaging_window_iterations,
            ),
            reference=ReferenceValues(
                reference_area_m2=mesh_record.metadata.get("reference_area_m2"),
                reference_length_m=mesh_record.metadata.get("reference_length_m"),
                cg_rocket_m=cg_rocket_m,
            ),
        )
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    record = store.create("sweep", {"mesh_id": mesh_id, "parameter": f"fin_{mode}"})
    try:
        sweep = run_control_sweep(
            mesh_request,
            run_request,
            movable,
            mode=mode,
            deltas_deg=deflections_deg or [-10.0, -5.0, 0.0, 5.0, 10.0],
            alphas_deg=alphas_deg or [0.0],
            selected=selected_fins,
            output_root=record.directory,
            runner=_runner(),
            stop_on_error=stop_on_error,
            on_iteration=_broadcast_iteration,
            on_line=_broadcast_line,
        )
    except ControlSweepError as error:
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), sweep_id=record.record_id)
    except Exception as error:  # noqa: BLE001 - reported
        store.update_metadata(record.record_id, {"failed": str(error)})
        return _error(str(error), sweep_id=record.record_id)
    finally:
        _broadcast_finished()

    csv_path, derivatives_csv = sweep.write_csv(record.path("control_sweep.csv"))
    json_path = sweep.write_json(record.path("control_sweep.json"))
    report = sweep.as_dict()
    store.write_json(record.record_id, "sweep.json", report)
    return _ok(
        sweep_id=record.record_id,
        csv_path=str(csv_path),
        derivatives_csv_path=str(derivatives_csv),
        json_path=str(json_path),
        **report,
    )


# ---------------------------------------------------------------------------
# Supporting tools
# ---------------------------------------------------------------------------


@server.tool(
    name="list_runs",
    description=(
        "List stored meshes and simulations, newest first. Use this to "
        "rediscover a mesh_id or sim_id from an earlier session; the GUI and "
        "this server share one registry."
    ),
)
def list_runs(kind: str | None = None, limit: int = 25) -> dict[str, Any]:
    """List stored records.

    Parameters
    ----------
    kind:
        Filter by 'mesh', 'aero', 'thermal' or 'sweep'.
    limit:
        Maximum records to return.
    """
    store = _store()
    # The assistant asked for kind='simulation', got an empty list and told
    # the operator that the night's sweeps did not exist.
    aliases = {
        "simulation": ("aero", "sweep"),
        "simulations": ("aero", "sweep"),
        "sim": ("aero", "sweep"),
        "aerodynamic": ("aero",),
        "meshes": ("mesh",),
        "sweeps": ("sweep",),
    }
    kinds = aliases.get(str(kind).lower(), (kind,)) if kind else (None,)
    known = {"mesh", "aero", "thermal", "sweep", "shield", "sps30"}
    unknown = [k for k in kinds if k is not None and k not in known]
    if unknown:
        return _error(f"unknown kind {kind!r}; use one of {sorted(known)} or leave it out")
    try:
        records = sorted(
            (r for k in kinds for r in store.list_records(k)),  # type: ignore[arg-type]
            key=lambda r: r.created_at,
            reverse=True,
        )
    except Exception as error:
        return _error(str(error))
    return _ok(
        records=[
            {
                "record_id": record.record_id,
                "kind": record.kind,
                "created_at": record.created_at,
                "metadata": record.metadata,
            }
            for record in records[: max(1, limit)]
        ]
    )


# Result files an export copies; meshes, restarts and flow fields are left
# behind unless asked for, because they run to hundreds of megabytes.
_EXPORT_LIGHT_SUFFIXES = (".csv", ".json", ".dat", ".txt", ".png", ".cfg", ".log")


@server.tool(
    name="export_results",
    description=(
        "Copy stored results (CSV, JSON, forces breakdowns, configs, images) "
        "into a folder of the operator's choice, one subfolder per record, and "
        "write summary.csv with one row per aerodynamic run. Use it when the "
        "operator asks to save or export results somewhere, e.g. next to the "
        "STEP files. destination: absolute folder path (created if missing). "
        "record_ids: ids from list_runs or earlier tool replies; empty = the "
        "last 20 aero and sweep records. include_meshes also copies mesh.su2 "
        "and flow-field files (large). It also writes ONE Markdown file, "
        "for_claude_<time>.md, that condenses every exported record (results, "
        "per-surface forces, convergence, sweep tables, surface load along "
        "the body, warnings) so the operator can hand the whole result to an "
        "assistant as a single file; give its path to the operator."
    ),
)
def export_results(
    destination: str,
    record_ids: list[str] | None = None,
    include_meshes: bool = False,
    claude_file: bool = True,
) -> dict[str, Any]:
    """Copy records' result files to ``destination``.

    With ``claude_file`` a single digest of all the records is written too
    (:func:`core.share_digest.write_share_digest`).
    """
    import csv
    import shutil

    store = _store()
    target = Path(destination).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return _error(f"cannot create {target}: {error}")
    try:
        if record_ids:
            records = [store.get(record_id) for record_id in record_ids]
        else:
            records = [
                record
                for record in store.list_records()
                if record.kind in ("aero", "sweep")
            ][:20]
    except Exception as error:  # noqa: BLE001 - an unknown id
        return _error(str(error))

    copied: dict[str, list[str]] = {}
    summary_rows: list[dict[str, Any]] = []
    for record in records:
        source = record.path()
        if not source.is_dir():
            continue
        folder = target / record.record_id
        folder.mkdir(parents=True, exist_ok=True)
        names = []
        for item in sorted(source.rglob("*")):
            if not item.is_file():
                continue
            if not include_meshes and item.suffix.lower() not in _EXPORT_LIGHT_SUFFIXES:
                continue
            relative = item.relative_to(source)
            (folder / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, folder / relative)
            names.append(str(relative))
        copied[record.record_id] = names
        if record.kind == "aero":
            row: dict[str, Any] = {"record_id": record.record_id}
            try:
                result = json.loads((source / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            for key, value in {**record.metadata, **result}.items():
                if isinstance(value, (int, float, str, bool)) or value is None:
                    row.setdefault(key, value)
                elif isinstance(value, list) and len(value) == 3 and all(
                    isinstance(v, (int, float)) for v in value
                ):
                    for axis, component in zip("xyz", value):
                        row.setdefault(f"{key}_{axis}", component)
            summary_rows.append(row)

    summary_path = None
    if summary_rows:
        columns: list[str] = []
        for row in summary_rows:
            columns.extend(key for key in row if key not in columns)
        summary_path = target / "summary.csv"
        with summary_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(summary_rows)
    digest_path = None
    digest_error = None
    if claude_file and records:
        from core.share_digest import write_share_digest

        try:
            digest_path = write_share_digest(records, target)
        except Exception as error:  # noqa: BLE001 - the copies are still useful
            digest_error = str(error)
    return _ok(
        destination=str(target),
        records=copied,
        summary_csv=str(summary_path) if summary_path else None,
        claude_file=str(digest_path) if digest_path else None,
        claude_file_error=digest_error,
        files_copied=sum(len(v) for v in copied.values()),
    )


@server.tool(
    name="check_environment",
    description=(
        "Report whether the native solver toolchain is installed and ready: "
        "Microsoft MPI, the SU2 binaries, CPU count and the data directory. "
        "Call this first when a simulation tool reports that SU2 is missing."
    ),
)
def check_environment() -> dict[str, Any]:
    """Report the detected toolchain."""
    return _ok(**probe_environment(probe_versions=True).as_dict())


@server.tool(
    name="get_active_geometry",
    description=(
        "Report the CAD file the operator currently has loaded in the "
        "desktop application: its path, the length unit read out of the "
        "file, the model's overall size, and which end of it the nose is "
        "on. Call this before asking the user for a path: when a STEP file "
        "has been imported in the interface, set_geometry_and_mesh can mesh "
        "it with no path at all. The 'ask_the_operator' list holds anything "
        "the geometry could not settle by itself -- put those questions to "
        "the user rather than guessing, because a wrong unit or a reversed "
        "nose produces confident, plausible, entirely wrong numbers. Also "
        "use this tool to record a file an agent was given, so the "
        "interface and later tool calls agree on the geometry in hand."
    ),
)
def get_active_geometry(
    step_file_path: str | None = None,
    nose_direction: str | None = None,
    scale_to_meters: float | None = None,
) -> dict[str, Any]:
    """Read, or set, the CAD file being worked on.

    Parameters
    ----------
    step_file_path:
        When given, record this file as the loaded one and report it.
        When omitted, report whatever is already loaded.
    nose_direction:
        Forward axis to record alongside the file.
    scale_to_meters:
        Override the unit. Omit to read the file's own declaration.
    """
    tabs = _study_steps()
    if step_file_path:
        typed = Path(step_file_path).expanduser()
        note = None
        if not typed.is_file():
            # A bare or mistyped name: take the file open in a study tab
            # with the same name rather than recording a path that is not there.
            match = [t for t in tabs if Path(t["path"]).name.lower() == typed.name.lower()]
            if not match:
                return _error(
                    f"{step_file_path} does not exist. Ask the operator for the full path.",
                    files_open_in_study_tabs=tabs,
                )
            note = f"'{step_file_path}' not found; using the same file open in the {match[0]['tab']}"
            step_file_path = match[0]["path"]
            if scale_to_meters is None:
                scale_to_meters = match[0]["scale_to_meters"]
        record = set_active_geometry(
            step_file_path,
            scale_to_meters=scale_to_meters,
            nose_direction=nose_direction,
            source="mcp",
        )
        payload = {"loaded": True, "geometry": record.as_dict(),
                   "ask_the_operator": record.open_questions(),
                   "files_open_in_study_tabs": tabs}
        if note:
            payload["note"] = note
        return _ok(**payload)

    record = active_geometry()
    if (record is None or not record.exists()) and tabs:
        tab = tabs[0]
        record = set_active_geometry(
            tab["path"], scale_to_meters=tab["scale_to_meters"],
            nose_direction=nose_direction, source=tab["kind"],
        )
        return _ok(
            loaded=True, geometry=record.as_dict(),
            ask_the_operator=record.open_questions(),
            source=tab["tab"], files_open_in_study_tabs=tabs,
        )
    if record is None:
        return _ok(
            loaded=False,
            geometry=None,
            ask_the_operator=[],
            detail=(
                "no CAD file is loaded. The operator can import one in the "
                "Rocket Aerodynamics tab, or you can pass step_file_path to "
                "this tool or to set_geometry_and_mesh."
            ),
        )
    return _ok(
        loaded=True,
        geometry=record.as_dict(),
        ask_the_operator=record.open_questions(),
        files_open_in_study_tabs=tabs,
    )


def _study_steps() -> list[dict[str, Any]]:
    """STEP files open in the Radiation Shield and SPS30 study tabs that exist."""
    found = []
    for kind, tab, key in (("shield", "Radiation Shield tab", "shield_step_path"),
                           ("sps30", "SPS30 Housing tab", "housing_step_path")):
        params = active_study(kind) or {}
        setup = params.get("setup") or {}
        path = setup.get(key) or ""
        if path and Path(path).is_file():
            found.append({"kind": kind, "tab": tab, "path": str(Path(path)),
                          "scale_to_meters": setup.get("scale_to_meters")})
    return found


# ---------------------------------------------------------------------------
# Project and settings tools
# ---------------------------------------------------------------------------


@server.tool(
    name="save_project",
    description=(
        "Save a complete simulation setup to a .atsproj project file: "
        "geometry, farfield domain, meshing, flight condition, solver "
        "settings, fin hinges, the sensor scenario and the sweep definition. "
        "Projects are plain JSON and open in the desktop GUI, so an agent can "
        "prepare a study and hand it to a human operator, or reload it in a "
        "later session. Omit a field to keep the default."
    ),
)
def save_project(
    name: str,
    path: str | None = None,
    description: str = "",
    author: str = "",
    notes: str = "",
    step_file_path: str | None = None,
    nose_direction: str = "+X",
    nose_vector: list[float] | None = None,
    reference_origin: list[float] | None = None,
    scale_to_meters: float = 1.0,
    domain_multipliers: dict[str, float] | None = None,
    domain_shape: str = "cylinder",
    mesh_resolution: str = "medium",
    boundary_layers: int = 7,
    target_yplus: float = 45.0,
    velocity_type: str = "mach",
    velocity_val: float = 2.0,
    aoa_deg: float = 0.0,
    sideslip_deg: float = 0.0,
    altitude_m: float = 0.0,
    hinge_axes: list[dict[str, Any]] | None = None,
    mpi_ranks: int | None = None,
    sweep_parameter: str = "mach",
    sweep_values: list[float] | None = None,
    thermal: dict[str, Any] | None = None,
    mesh_id: str | None = None,
) -> dict[str, Any]:
    """Write a project file describing a complete setup.

    Parameters
    ----------
    name:
        Project name, also used for the filename when no path is given.
    path:
        Destination file. Defaults to the projects folder in the data
        directory, which is where the GUI looks first.
    description, author, notes:
        Provenance and working notes carried with the project.
    step_file_path, nose_direction, nose_vector, reference_origin,
    scale_to_meters:
        Geometry and orientation, as for set_geometry_and_mesh.
    domain_multipliers, domain_shape:
        Farfield envelope.
    mesh_resolution, boundary_layers, target_yplus:
        Meshing settings.
    velocity_type, velocity_val, aoa_deg, sideslip_deg, altitude_m:
        Flight condition.
    hinge_axes:
        Fin hinge definitions.
    mpi_ranks:
        Solver parallelism.
    sweep_parameter, sweep_values:
        Batch sweep definition stored with the project.
    thermal:
        Sensor scenario, e.g. {"vehicle_speed_ms": 2, "ambient_temp_c": 25,
        "solar_flux_w_m2": 800, "height_above_roof_m": 0.1,
        "sensor_xyz": [0.03, 0.02, 0.015]}.
    mesh_id:
        Mesh to associate with the project for reuse later.
    """
    try:
        project = default_project(name)
        project.metadata.description = description
        project.metadata.author = author
        project.notes = notes

        if step_file_path:
            project.geometry = GeometryParams(
                step_file_path=step_file_path,
                nose_direction=(
                    AxisDirection(nose_direction) if nose_vector is None else None
                ),
                nose_vector=nose_vector,
                reference_origin=reference_origin or [0.0, 0.0, 0.0],
                scale_to_meters=scale_to_meters,
            )

        multipliers = domain_multipliers or {}
        project.domain = DomainParams(
            shape=DomainShape(domain_shape),
            upstream_multiplier=float(multipliers.get("upstream", 5.0)),
            downstream_multiplier=float(multipliers.get("downstream", 10.0)),
            radial_multiplier=float(multipliers.get("radial", 5.0)),
        )
        project.mesh = MeshParams(
            resolution=MeshResolution(mesh_resolution),
            track=SimulationTrack.AERODYNAMIC,
            boundary_layers=boundary_layers,
            target_yplus=target_yplus,
        )
        project.flow = FlowParams(
            velocity_type=VelocityType(velocity_type),
            velocity_value=velocity_val,
            aoa_deg=aoa_deg,
            sideslip_deg=sideslip_deg,
            altitude_m=altitude_m,
        )
        project.solver = SolverParams(mpi_ranks=_ranks(mpi_ranks))
        project.hinge_axes = _hinge_axes(hinge_axes)
        project.sweep = SweepSettings(
            parameter=sweep_parameter,
            values=sweep_values or [0.5, 1.0, 1.5, 2.0, 2.5],
        )
        if thermal is not None:
            project.thermal = ThermalParams(
                enclosure_step_path=thermal.get("enclosure_step_path", ""),
                vehicle_speed_ms=float(thermal.get("vehicle_speed_ms", 2.0)),
                ambient_temp_c=float(thermal.get("ambient_temp_c", 25.0)),
                solar_flux_w_m2=float(thermal.get("solar_flux_w_m2", 800.0)),
                height_above_roof_m=float(
                    thermal.get("height_above_roof_m", 0.1)
                ),
                sensor_xyz=thermal.get("sensor_xyz", [0.03, 0.02, 0.015]),
                housing_solar_absorptivity=float(
                    thermal.get("housing_solar_absorptivity", 0.30)
                ),
                roof_solar_absorptivity=float(
                    thermal.get("roof_solar_absorptivity", 0.65)
                ),
                housing_conductivity_w_mk=float(
                    thermal.get("housing_conductivity_w_mk", 0.18)
                ),
            )
        project.last_mesh_id = mesh_id
    except Exception as error:
        return _error(f"invalid parameters: {error}")

    destination = (
        Path(path)
        if path
        else projects_directory(_store().root) / f"{_safe_filename(name)}{PROJECT_EXTENSION}"
    )
    try:
        written = project.save(destination)
    except ProjectError as error:
        return _error(str(error))

    return _ok(project_path=str(written), **project.summary())


@server.tool(
    name="load_project",
    description=(
        "Read a .atsproj project file and return every setting it contains. "
        "Use it to continue a study prepared earlier or by a human operator "
        "in the GUI: the returned mesh_id, flow conditions and hinge axes can "
        "be passed straight to the simulation tools."
    ),
)
def load_project(path: str) -> dict[str, Any]:
    """Load a project file.

    Parameters
    ----------
    path:
        Path to the .atsproj file.
    """
    try:
        project = Project.load(path)
    except ProjectError as error:
        return _error(str(error), path=path)

    return _ok(
        project_path=str(Path(path).resolve()),
        summary=project.summary(),
        metadata=project.metadata.model_dump(mode="json"),
        geometry=(
            project.geometry.model_dump(mode="json") if project.geometry else None
        ),
        domain=project.domain.model_dump(mode="json"),
        mesh=project.mesh.model_dump(mode="json"),
        flow=project.flow.model_dump(mode="json"),
        solver=project.solver.model_dump(mode="json"),
        reference=project.reference.model_dump(mode="json"),
        hinge_axes=[axis.model_dump(mode="json") for axis in project.hinge_axes],
        thermal=(
            project.thermal.model_dump(mode="json") if project.thermal else None
        ),
        sweep=project.sweep.model_dump(mode="json"),
        notes=project.notes,
        last_mesh_id=project.last_mesh_id,
    )


@server.tool(
    name="list_saved_projects",
    description=(
        "List the project files in the data directory, newest first, with a "
        "one-line summary of each. Unreadable files are reported with their "
        "error rather than omitted, so a corrupted project is visible."
    ),
)
def list_saved_projects(directory: str | None = None) -> dict[str, Any]:
    """List available projects.

    Parameters
    ----------
    directory:
        Folder to scan. Defaults to the projects folder in the data
        directory, which is where the GUI saves.
    """
    target = Path(directory) if directory else projects_directory(_store().root)
    try:
        entries = _list_project_files(target)
    except Exception as error:
        return _error(str(error), directory=str(target))
    return _ok(directory=str(target), projects=entries, count=len(entries))


@server.tool(
    name="get_settings",
    description=(
        "Read the persistent application preferences: default MPI ranks, "
        "default colormap and resolutions, recent projects and interface "
        "behaviour. These are the same settings the GUI's Preferences dialog "
        "edits."
    ),
)
def get_settings() -> dict[str, Any]:
    """Return the current application settings."""
    settings = load_settings(_store().root, refresh=True)
    return _ok(settings_path=str(AppSettings.path(_store().root)), **settings.as_dict())


@server.tool(
    name="update_settings",
    description=(
        "Change persistent application preferences. Only the fields supplied "
        "are modified; everything else is left alone. The GUI picks the "
        "changes up the next time it reads its settings."
    ),
)
def update_settings(
    default_mpi_ranks: int | None = None,
    default_colormap: str | None = None,
    default_render_resolution: str | None = None,
    default_mesh_resolution: str | None = None,
    confirm_on_exit: bool | None = None,
    autosave_projects: bool | None = None,
    live_thermal_preview: bool | None = None,
    show_environment_warning: bool | None = None,
    solver_max_iterations: int | None = None,
    ai_model: str | None = None,
    ai_confirm_long_tools: bool | None = None,
    ai_retry_attempts: int | None = None,
    ai_max_tool_rounds: int | None = None,
) -> dict[str, Any]:
    """Update selected preferences.

    Parameters
    ----------
    default_mpi_ranks:
        MPI ranks a new run starts with.
    default_colormap, default_render_resolution:
        Presentation defaults for renders.
    default_mesh_resolution:
        Mesh density a new project starts with.
    confirm_on_exit, autosave_projects, live_thermal_preview,
    show_environment_warning:
        Interface behaviour toggles.
    solver_max_iterations:
        Iteration limit for solves started through these tools.
    ai_model, ai_confirm_long_tools, ai_retry_attempts, ai_max_tool_rounds:
        Behaviour of the assistant built into the program. Its API key is
        deliberately not reachable from here.
    """
    settings = load_settings(_store().root, refresh=True)
    changes = {
        "default_mpi_ranks": default_mpi_ranks,
        "default_colormap": default_colormap,
        "default_render_resolution": default_render_resolution,
        "default_mesh_resolution": default_mesh_resolution,
        "confirm_on_exit": confirm_on_exit,
        "autosave_projects": autosave_projects,
        "live_thermal_preview": live_thermal_preview,
        "show_environment_warning": show_environment_warning,
        "solver_max_iterations": solver_max_iterations,
        "ai_model": ai_model,
        "ai_confirm_long_tools": ai_confirm_long_tools,
        "ai_retry_attempts": ai_retry_attempts,
        "ai_max_tool_rounds": ai_max_tool_rounds,
    }
    applied = {key: value for key, value in changes.items() if value is not None}

    try:
        updated = AppSettings(**{**settings.model_dump(), **applied})
    except Exception as error:
        return _error(f"invalid settings: {error}")

    save_settings(updated, _store().root)
    return _ok(changed=applied, **updated.as_dict())


# ---------------------------------------------------------------------------
# Running the whole program from outside
# ---------------------------------------------------------------------------

_jobs = JobManager()


@server.tool(
    name="start_job",
    description=(
        "Run any other tool of this server in the background and return a "
        "job_id at once. Use it for everything long -- meshing, solves, "
        "sweeps, studies with action 'prepare_cfd' or 'solve_cfd' -- so the "
        "call does not time out. Jobs run one at a time, in order. Then call "
        "job_status; cancel_job stops one."
    ),
)
def start_job(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Queue a tool call.

    Parameters
    ----------
    tool:
        Name of the tool to run, e.g. 'run_parametric_sweep'.
    arguments:
        That tool's arguments, exactly as for a direct call.
    """
    if tool not in TOOL_FUNCTIONS or tool in _JOB_TOOLS:
        allowed = sorted(set(TOOL_FUNCTIONS) - _JOB_TOOLS)
        return _error(f"cannot run '{tool}' as a job; use one of: {', '.join(allowed)}")
    add_solver_listener(_jobs.observe)
    job = _jobs.submit(tool, lambda: call_tool(tool, dict(arguments or {})))
    return _ok(**job.as_dict())


@server.tool(
    name="job_status",
    description=(
        "State of a background job (queued, running, done, failed, "
        "cancelled), its elapsed time, solver progress and -- once finished -- "
        "the tool's full reply. Without job_id, lists every job of this "
        "session. wait_seconds (up to 50) waits for the job to finish before "
        "answering, instead of polling repeatedly."
    ),
)
def job_status(
    job_id: str | None = None, wait_seconds: float = 0.0, log_lines: int = 10
) -> dict[str, Any]:
    """Report on background jobs.

    Parameters
    ----------
    job_id:
        Job returned by start_job; omit to list all.
    wait_seconds:
        How long to wait for it to finish, at most 50.
    log_lines:
        How many recent solver output lines to include.
    """
    if job_id is None:
        jobs = [{k: v for k, v in job.as_dict().items() if k != "result"}
                for job in _jobs.all()]
        return _ok(jobs=jobs)
    job = _jobs.get(job_id)
    if job is None:
        return _error(f"no job '{job_id}'; jobs do not survive a server restart")
    job.done.wait(min(max(wait_seconds, 0.0), 50.0))
    return _ok(**job.as_dict(log_lines))


@server.tool(
    name="cancel_job",
    description=(
        "Stop a background job. A queued job never starts and a running "
        "solver is killed. Meshing cannot be interrupted: it finishes its "
        "current mesh, and no solve follows."
    ),
)
def cancel_job(job_id: str) -> dict[str, Any]:
    """Cancel a background job.

    Parameters
    ----------
    job_id:
        Job returned by start_job.
    """
    job = _jobs.cancel(job_id)
    if job is None:
        return _error(f"no job '{job_id}'")
    return _ok(**job.as_dict())


@server.tool(
    name="delete_records",
    description=(
        "Permanently delete stored runs (meshes, simulations, sweeps, "
        "studies) with all their files. Cannot be undone: ask the operator "
        "first, then pass confirm=true."
    ),
)
def delete_records(record_ids: list[str], confirm: bool = False) -> dict[str, Any]:
    """Delete records from the run registry.

    Parameters
    ----------
    record_ids:
        Ids as shown by list_runs.
    confirm:
        Must be true; set it only after the operator agreed.
    """
    if not record_ids:
        return _error("no record_ids given")
    store = _store()
    # All ids are checked before anything is removed, so a typo deletes nothing.
    for record_id in record_ids:
        if not re.fullmatch(RUN_ID_PATTERN, record_id):
            return _error(f"'{record_id}' is not a record id")
        try:
            store.get(record_id)
        except RecordNotFoundError as error:
            return _error(str(error))
    if not confirm:
        return _error(
            "nothing deleted: ask the operator, then repeat with confirm=true",
            would_delete=record_ids,
        )
    for record_id in record_ids:
        store.delete(record_id)
    return _ok(deleted=record_ids)


@server.tool(
    name="create_sample_geometry",
    description=(
        "Write one of the program's sample STEP files, to try the tools "
        "without CAD of your own: 'rocket' (finned reference rocket) or "
        "'enclosure' (BMP580 sensor housing)."
    ),
)
def create_sample_geometry(kind: str = "rocket", path: str | None = None) -> dict[str, Any]:
    """Create sample CAD.

    Parameters
    ----------
    kind:
        'rocket' or 'enclosure'.
    path:
        Destination .step file; defaults to the samples folder.
    """
    from backend.sample_geometry import (
        create_reference_rocket_step,
        create_sensor_enclosure_step,
    )

    builders = {
        "rocket": (create_reference_rocket_step, "reference_rocket.step"),
        "enclosure": (create_sensor_enclosure_step, "sensor_enclosure.step"),
    }
    if kind not in builders:
        return _error(f"unknown kind '{kind}'; use rocket or enclosure")
    build, filename = builders[kind]
    target = Path(path).expanduser() if path else _store().root / "samples" / filename
    if path and target.suffix.lower() not in (".step", ".stp"):
        return _error(f"path must end in .step or .stp, got {target.name}")
    try:
        build(target)
    except Exception as error:  # noqa: BLE001
        return _error(str(error))
    return _ok(step_file_path=str(target), kind=kind)


_WINDOW_ACTIONS = (
    "launch", "state", "screenshot", "show_tab", "open_project", "open_run",
    "show_study", "show_image", "load_cad", "close",
)


def _launch_window() -> dict[str, Any]:
    """Start the desktop program and wait until it reports in."""
    root = _store().root
    if gui_bridge.gui_is_running(root):
        return _ok(already_running=True)
    project_root = Path(__file__).resolve().parent
    # Standard streams are cut off: the server's own carry the MCP protocol.
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(project_root),
        # This server already runs, so setup is done; installing now would
        # also outlast the wait below.
        "env": {**os.environ, "ATS_NO_AUTOSETUP": "1"},
    }
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(
        [sys.executable, str(project_root / "run_app.py"), "--gui", "--no-update"],
        **options,
    )
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        if gui_bridge.gui_is_running(root):
            return _ok(launched=True)
        if process.poll() is not None:
            return _error(
                f"the window closed while starting (exit code {process.returncode}); "
                "run AeroThermalStudio.bat by hand to see why"
            )
        time.sleep(0.25)
    return _error("the window did not report in within 45 s")


@server.tool(
    name="control_window",
    description=(
        "Drive the desktop window the operator sees. action: 'launch' (open "
        "the program), 'state' (current tab, project, CAD file, mesh), "
        "'screenshot' (PNG of the window, returned as image_path), 'show_tab' "
        "(tab: aerodynamics, sensor, assistant, graphics), 'open_project' "
        "(path; replaces what is in the window, unsaved changes are lost), "
        "'open_run' (record_id of a mesh or simulation), 'show_study' "
        "(record_id of a shield or SPS30 study), 'show_image' (path), "
        "'load_cad' (path of a STEP file), 'close' (no save question). To fill "
        "in the window's settings, save_project then open_project."
    ),
)
def control_window(
    action: str,
    path: str | None = None,
    record_id: str | None = None,
    tab: str | None = None,
) -> dict[str, Any]:
    """Operate the running desktop program.

    Parameters
    ----------
    action:
        What to do; see the tool description.
    path:
        File for open_project, show_image and load_cad, or where to write
        the screenshot.
    record_id:
        For open_run and show_study.
    tab:
        For show_tab.
    """
    action = (action or "").strip().lower()
    if action not in _WINDOW_ACTIONS:
        return _error(f"unknown action '{action}'; use {', '.join(_WINDOW_ACTIONS)}")
    if action == "launch":
        return _launch_window()
    needed = {
        "open_project": ("path", path), "show_image": ("path", path),
        "load_cad": ("path", path), "open_run": ("record_id", record_id),
        "show_study": ("record_id", record_id), "show_tab": ("tab", tab),
    }.get(action)
    if needed and not needed[1]:
        return _error(f"action '{action}' needs {needed[0]}")
    root = _store().root
    if not gui_bridge.gui_is_running(root):
        return _error("the program is not open; call control_window with action='launch'")
    if action == "screenshot":
        path = path or str(root / "screenshots" / f"window-{time.time_ns()}.png")
        if Path(path).suffix.lower() != ".png":
            return _error("the screenshot path must end in .png")
    # Relative paths would be resolved against the window's folder, not ours.
    if path:
        path = str(Path(path).expanduser().resolve())
    arguments = {
        key: value
        for key, value in {"path": path, "record_id": record_id, "tab": tab}.items()
        if value
    }
    return gui_bridge.send_command(action, arguments, root)


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

# Maps each registered tool name to the Python function behind it.
#
# The in-application AI helper (backend/ai_agent.py) drives exactly these
# capabilities, so it reads schemas from the MCP server's own registration and
# dispatches through this table. That keeps one definition serving three
# surfaces -- GUI, MCP and the built-in assistant -- rather than three that
# drift apart.
#
# The mapping is explicit rather than derived from function names because one
# of them differs: the tool registered as "run_parametric_sweep" is
# implemented by run_parametric_sweep_tool, since the plain name is already
# taken by the imported backend function. A test asserts this table matches
# what the server actually registered.
TOOL_FUNCTIONS: dict[str, Any] = {
    "set_geometry_and_mesh": set_geometry_and_mesh,
    "preview_orientation": preview_orientation,
    "run_aerodynamic_simulation": run_aerodynamic_simulation,
    "run_sensor_thermal_simulation": run_sensor_thermal_simulation,
    "radiation_shield_study": radiation_shield_study,
    "sps30_housing_study": sps30_housing_study,
    "generate_cfd_visualization": generate_cfd_visualization,
    "run_parametric_sweep": run_parametric_sweep_tool,
    "run_fin_deflection_sweep": run_fin_deflection_sweep,
    "list_runs": list_runs,
    "export_results": export_results,
    "check_environment": check_environment,
    "get_active_geometry": get_active_geometry,
    "save_project": save_project,
    "load_project": load_project,
    "list_saved_projects": list_saved_projects,
    "get_settings": get_settings,
    "update_settings": update_settings,
    "start_job": start_job,
    "job_status": job_status,
    "cancel_job": cancel_job,
    "delete_records": delete_records,
    "create_sample_geometry": create_sample_geometry,
    "control_window": control_window,
}

_JOB_TOOLS = frozenset({"start_job", "job_status", "cancel_job"})

# For outside clients only. The built-in assistant already runs inside the
# window, asks before long work and has its own Stop button.
EXTERNAL_ONLY_TOOLS = _JOB_TOOLS | {"delete_records", "control_window"}

# Tools that start a long computation. The assistant asks before running one
# of these, because a sweep can occupy the machine for half an hour and a user
# who typed a vague request should not discover that by waiting.
LONG_RUNNING_TOOLS = frozenset(
    {
        "set_geometry_and_mesh",
        "run_aerodynamic_simulation",
        "run_parametric_sweep",
        "run_fin_deflection_sweep",
    }
)

# Actions of a multi-purpose tool that are long, keyed by tool name.
LONG_RUNNING_ACTIONS: dict[str, frozenset[str]] = {
    "radiation_shield_study": frozenset({"prepare_cfd", "solve_cfd"}),
    "sps30_housing_study": frozenset({"prepare_cfd", "solve_cfd"}),
}


def is_long_running(name: str, arguments: dict[str, Any] | None = None) -> bool:
    """Whether a call starts a long computation the operator should approve."""
    if name in LONG_RUNNING_TOOLS:
        return True
    actions = LONG_RUNNING_ACTIONS.get(name)
    if actions is None:
        return False
    return str((arguments or {}).get("action", "")).lower() in actions


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Invoke a registered tool by name.

    Parameters
    ----------
    name:
        Registered tool name, as it appears in the MCP tool list.
    arguments:
        Keyword arguments for the tool.

    Returns
    -------
    dict
        The tool's own structured response, or a structured error when the
        name is unknown or the arguments do not fit. Tools already return
        errors rather than raising, so a caller never has to catch.
    """
    function = TOOL_FUNCTIONS.get(name)
    if function is None:
        return _error(
            f"unknown tool '{name}'; available tools: "
            f"{', '.join(sorted(TOOL_FUNCTIONS))}"
        )
    try:
        return function(**arguments)
    except TypeError as error:
        return _error(f"wrong arguments for '{name}': {error}")
    except Exception as error:  # noqa: BLE001 - reported, never raised onward
        return _error(f"'{name}' failed: {type(error).__name__}: {error}")


def _safe_filename(name: str) -> str:
    """Turn a project name into a filename safe on Windows and POSIX."""
    keep = [
        character if (character.isalnum() or character in "-_ ") else "_"
        for character in name.strip()
    ]
    cleaned = "".join(keep).strip().replace(" ", "_")
    return cleaned or "project"


def main() -> None:
    """Run the MCP server on stdio."""
    server.run(transport="stdio")


if __name__ == "__main__":  # pragma: no cover - entry point
    main()
