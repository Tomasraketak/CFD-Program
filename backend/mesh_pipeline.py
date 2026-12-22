"""CAD ingestion, orientation, domain construction and hybrid mesh generation.

The pipeline takes a STEP file to a solver-ready ``.su2`` mesh:

1. Import and heal the CAD through OpenCASCADE.
2. Rotate the body so the operator's nose vector lies along +X and translate
   the reference origin to the wind-tunnel origin.
3. Measure the reference length and diameter, and classify wall faces into
   the airframe and the fins.
4. Surface-mesh the body with curvature and feature-based sizing, bisecting
   the characteristic size until the cell count lands inside the target band.
5. Extrude prism boundary layers off the wall (see
   :mod:`backend.prism_layers`, which exists because Gmsh cannot do this).
6. Build the farfield envelope and tetrahedralise the gap between it and the
   prism shell.
7. Stitch prisms and tetrahedra together and write the tagged ``.su2``.

The cell-count bisection in step 4 is what delivers the 250k-750k (aerodynamic)
and 150k-400k (thermal) guarantees, rather than hoping a fixed preset lands in
range on arbitrary geometry.
"""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import gmsh
import numpy as np

from backend.gmsh_session import gmsh_session
from backend.prism_layers import (
    PrismExtrusionError,
    PrismLayerResult,
    diagnose_surface,
    extrude_prism_layers,
    front_self_intersections,
)
from backend.su2_mesh import (
    VTK_PYRAMID,
    VTK_TETRA,
    VTK_TRIANGLE,
    VTK_WEDGE,
    SU2Mesh,
    merge_nodes,
)
from core.atmosphere import isa_state
from backend.mesh_info import write_mesh_info
from core.frames import to_rocket
from core.models import (
    DomainShape,
    FinMarkerInfo,
    GeometryParams,
    MeshRequest,
    MeshResult,
    SimulationTrack,
)
from core.units import first_cell_height, yplus_from_first_cell_height

# Marker names SU2 configurations reference.
MARKER_WALL_ROCKET = "WALL_ROCKET"
MARKER_WALL_FINS = "WALL_FINS"
MARKER_FARFIELD = "FARFIELD"
MARKER_SYMMETRY = "SYMMETRY"

# Gmsh entity tag reserved for the discrete prism outer shell. Kept far above
# anything OpenCASCADE allocates so the two never collide -- a collision
# silently drops the shell and meshes the farfield as if the body were absent.
_SHELL_SURFACE_TAG = 900_001

# A face is treated as a fin when it reaches beyond this multiple of the
# airframe radius.
DEFAULT_FIN_RADIUS_RATIO = 1.12

# Bisection tolerance: stop once the count is within the band.
_MIN_SIZE_SCALE = 0.05
_MAX_SIZE_SCALE = 20.0


class MeshPipelineError(RuntimeError):
    """Raised when a mesh cannot be produced from the given inputs."""


@contextmanager
def _timed(notify: callable, message: str):
    """Announce a step, then report how long it took.

    Meshing spends minutes inside single Gmsh calls that say nothing while
    they run. Announcing before and reporting after turns a frozen-looking
    log into one that shows where the time actually goes — and the pair of
    lines is what lets the interface put a clock on the current step.
    """
    notify(f"{message} …")
    started = time.perf_counter()
    yield
    notify(f"{message} — {time.perf_counter() - started:.1f} s")


@dataclass
class GeometryMetrics:
    """Measurements taken from the aligned body."""

    reference_length_m: float
    reference_diameter_m: float
    reference_area_m2: float
    bounding_box_min: tuple[float, float, float]
    bounding_box_max: tuple[float, float, float]
    surface_area_m2: float
    volume_m3: float

    def scaled(self, factor: float) -> "GeometryMetrics":
        """The same measurements converted from CAD units to metres.

        Lengths scale linearly, areas with the square and volumes with the
        cube, which is why this is one method rather than a multiplication
        at each use site.
        """
        if factor == 1.0:
            return self
        return GeometryMetrics(
            reference_length_m=self.reference_length_m * factor,
            reference_diameter_m=self.reference_diameter_m * factor,
            reference_area_m2=self.reference_area_m2 * factor**2,
            bounding_box_min=tuple(v * factor for v in self.bounding_box_min),
            bounding_box_max=tuple(v * factor for v in self.bounding_box_max),
            surface_area_m2=self.surface_area_m2 * factor**2,
            volume_m3=self.volume_m3 * factor**3,
        )

    def as_dict(self) -> dict[str, float | list[float]]:
        """JSON-serialisable form for the mesh report."""
        return {
            "reference_length_m": self.reference_length_m,
            "reference_diameter_m": self.reference_diameter_m,
            "reference_area_m2": self.reference_area_m2,
            "bounding_box_min": list(self.bounding_box_min),
            "bounding_box_max": list(self.bounding_box_max),
            "surface_area_m2": self.surface_area_m2,
            "volume_m3": self.volume_m3,
        }


@dataclass
class HealingReport:
    """What CAD healing found and fixed."""

    volumes_imported: int = 0
    surfaces: int = 0
    curves: int = 0
    removed_degenerate: int = 0
    healed: bool = False
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, int | bool | list[str]]:
        """JSON-serialisable form for the mesh report."""
        return {
            "volumes_imported": self.volumes_imported,
            "surfaces": self.surfaces,
            "curves": self.curves,
            "removed_degenerate": self.removed_degenerate,
            "healed": self.healed,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Orientation
# ---------------------------------------------------------------------------


def rotation_matrix_from_vectors(
    source: np.ndarray, target: np.ndarray
) -> np.ndarray:
    """Rotation taking unit vector ``source`` onto unit vector ``target``.

    Uses Rodrigues' formula. The antiparallel case has no unique axis, so a
    deterministic perpendicular is chosen and a 180 degree rotation applied;
    without that branch the cross product vanishes and the formula returns a
    singular matrix.

    Parameters
    ----------
    source, target:
        Vectors to rotate between. Normalised internally.

    Returns
    -------
    ndarray
        A ``(3, 3)`` rotation matrix ``R`` with ``R @ source == target``.
    """
    source = np.asarray(source, dtype=float)
    target = np.asarray(target, dtype=float)
    source = source / np.linalg.norm(source)
    target = target / np.linalg.norm(target)

    axis = np.cross(source, target)
    sine = float(np.linalg.norm(axis))
    cosine = float(np.dot(source, target))

    if sine < 1.0e-12:
        if cosine > 0.0:
            return np.eye(3)
        # Antiparallel: rotate 180 degrees about any perpendicular axis.
        fallback = np.array([1.0, 0.0, 0.0])
        if abs(source[0]) > 0.9:
            fallback = np.array([0.0, 1.0, 0.0])
        axis = np.cross(source, fallback)
        axis /= np.linalg.norm(axis)
        skew = _skew(axis)
        return np.eye(3) + 2.0 * skew @ skew

    axis /= sine
    skew = _skew(axis)
    return np.eye(3) + sine * skew + (1.0 - cosine) * skew @ skew


def _is_fin(geometry) -> bool:
    kind = getattr(geometry, "body_kind", None)
    return getattr(kind, "value", kind) == "fin"


def _reference_values(geometry, metrics, airframe_diameter: float) -> dict:
    """Reference length, diameter and area for the coefficients.

    A rocket is referenced to its body cross-section, a fin to its planform:
    chord times span. Using a fin's "diameter" -- the airframe radius
    estimate has nothing to measure on a flat plate -- would make every
    coefficient meaningless.
    """
    if not _is_fin(geometry):
        return {
            "reference_length_m": metrics.reference_length_m,
            "reference_diameter_m": airframe_diameter,
            "reference_area_m2": math.pi * 0.25 * airframe_diameter**2,
        }
    low = np.asarray(metrics.bounding_box_min, dtype=float)
    high = np.asarray(metrics.bounding_box_max, dtype=float)
    extent = high - low
    chord = float(extent[0])
    # Aligned, Y is the pitch axis -- the span -- when one was given.
    span = float(extent[1]) if geometry.pitch_axis is not None else float(max(extent[1:]))
    thickness = float(extent[2]) if geometry.pitch_axis is not None else float(min(extent[1:]))
    return {
        "reference_length_m": chord,
        "reference_diameter_m": thickness,
        "reference_area_m2": chord * span,
    }


def _pitch_vector(geometry) -> tuple[float, float, float] | None:
    """The geometry's pitch axis as a vector, if it has one."""
    axis = getattr(geometry, "pitch_axis", None)
    return None if axis is None else axis.to_vector()


def _skew(vector: np.ndarray) -> np.ndarray:
    """Skew-symmetric cross-product matrix of a 3-vector."""
    x, y, z = vector
    return np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]])


def alignment_rotation(
    nose_vector: tuple[float, float, float],
    pitch_axis: tuple[float, float, float] | None = None,
) -> np.ndarray:
    """The rotation from CAD coordinates into the solver frame.

    The flow direction goes onto +X. With a pitch axis, that axis goes onto
    +Y as well -- the axis SU2's angle of attack turns the flow about -- so
    "tilt about the fin's span" means exactly that. Without one, the
    smallest rotation that lines up the flow is used, as it always was.
    """
    flow = np.asarray(nose_vector, dtype=float)
    flow = flow / np.linalg.norm(flow)
    if pitch_axis is None:
        return rotation_matrix_from_vectors(flow, np.array([1.0, 0.0, 0.0]))
    axis = np.asarray(pitch_axis, dtype=float)
    axis = axis - np.dot(axis, flow) * flow
    if np.linalg.norm(axis) < 1.0e-9:
        raise MeshPipelineError("the pitch axis cannot lie along the flow")
    axis = axis / np.linalg.norm(axis)
    third = np.cross(flow, axis)
    # Rows are the solver axes in CAD coordinates, so R @ flow = +X.
    return np.array([flow, axis, third])


@dataclass
class AlignmentTransform:
    """How CAD coordinates were carried into the solver frame (CAD units).

    ``aligned = rotation @ (cad - origin) - shift``
    """

    rotation: np.ndarray
    origin: np.ndarray
    shift: np.ndarray

    def point(self, cad_point) -> np.ndarray:
        """A CAD point in aligned coordinates (still CAD units)."""
        return self.rotation @ (np.asarray(cad_point, float) - self.origin) - self.shift

    def direction(self, cad_direction) -> np.ndarray:
        """A CAD direction in aligned coordinates."""
        return self.rotation @ np.asarray(cad_direction, float)


def _apply_alignment(
    entities: list[tuple[int, int]],
    nose_vector: tuple[float, float, float],
    reference_origin: tuple[float, float, float],
    pitch_axis: tuple[float, float, float] | None = None,
) -> np.ndarray:
    """Translate and rotate the model into wind-tunnel coordinates.

    Returns the rotation; :func:`_apply_alignment_tracked` returns the whole
    transform.
    """
    return _apply_alignment_tracked(
        entities, nose_vector, reference_origin, pitch_axis
    ).rotation


def _apply_alignment_tracked(
    entities: list[tuple[int, int]],
    nose_vector: tuple[float, float, float],
    reference_origin: tuple[float, float, float],
    pitch_axis: tuple[float, float, float] | None = None,
) -> AlignmentTransform:
    """Translate and rotate the model into wind-tunnel coordinates.

    The body axis ends up along +X with the reference origin at (0, 0, 0),
    which is the frame the domain, the solver's AoA convention and the force
    integration all assume.

    Both the model and ``reference_origin`` stay in the CAD file's own
    units here; the conversion to metres happens once the geometry has
    become a triangulation. See :func:`_mesh_once`.
    """
    occ = gmsh.model.occ

    origin = np.asarray(reference_origin, dtype=float)
    if np.any(origin != 0.0):
        occ.translate(entities, *(-origin))

    rotation = alignment_rotation(nose_vector, pitch_axis)
    # Convert the matrix to an axis-angle pair for Gmsh's rotate().
    angle = math.acos(max(-1.0, min(1.0, (np.trace(rotation) - 1.0) / 2.0)))
    if angle > 1.0e-12:
        axis = np.array(
            [
                rotation[2, 1] - rotation[1, 2],
                rotation[0, 2] - rotation[2, 0],
                rotation[1, 0] - rotation[0, 1],
            ]
        )
        norm = np.linalg.norm(axis)
        if norm < 1.0e-12:
            # 180 degree rotation: recover the axis from the symmetric part.
            eigenvalues, eigenvectors = np.linalg.eigh(rotation)
            axis = eigenvectors[:, int(np.argmax(eigenvalues))]
            norm = np.linalg.norm(axis)
        axis /= norm
        occ.rotate(entities, 0.0, 0.0, 0.0, *axis, angle)

    occ.synchronize()

    shift = np.zeros(3)
    if not np.any(origin != 0.0):
        # No reference point given: put the nose tip at the origin, on the
        # body's axis. Everything downstream -- the centre of pressure, the
        # pitching moment, hinge points "1.2 m behind the nose" -- is read
        # from the nose, and the CAD origin is wherever the designer happened
        # to leave it. On the Sapphire it was at the tail, so a centre of
        # pressure 0.83 m behind the nose was reported as 0.47 m *ahead* of
        # the origin, and looked like a point in front of the rocket.
        low = np.full(3, np.inf)
        high = np.full(3, -np.inf)
        # OpenCASCADE pads its boxes by the shape tolerance -- half a
        # millimetre on a curved nose. The triangulated bound is tight.
        gmsh.option.setNumber("Geometry.OCCBoundsUseStl", 1)
        for dim, tag in entities:
            box = gmsh.model.getBoundingBox(dim, tag)
            low = np.minimum(low, box[:3])
            high = np.maximum(high, box[3:])
        if np.all(np.isfinite(low)) and np.all(np.isfinite(high)):
            shift = np.array([low[0], 0.5 * (low[1] + high[1]), 0.5 * (low[2] + high[2])])
            if np.any(np.abs(shift) > 0.0):
                occ.translate(entities, *(-shift))
                occ.synchronize()

    return AlignmentTransform(rotation=rotation, origin=origin, shift=shift)


# ---------------------------------------------------------------------------
# Import, healing and measurement
# ---------------------------------------------------------------------------


# OpenCASCADE options that change what an import produces. They are global
# and sticky, so every import sets all of them rather than trusting whatever
# a previous call left behind.
_OCC_IMPORT_FIXES = (
    "Geometry.OCCSewFaces",
    "Geometry.OCCFixDegenerated",
    "Geometry.OCCFixSmallEdges",
    "Geometry.OCCFixSmallFaces",
)


def _plain_import(step_path: Path, tolerance: float, sew: bool) -> None:
    """Import a STEP file into the current model under known options.

    ``sew`` is off for the first attempt and that is deliberate. Sewing
    rebuilds the faces into a shell, and OpenCASCADE does not promote that
    shell back to a solid: turning it on for a file that already contains a
    solid throws the solid away. It is a repair for surface-only CAD, not a
    routine safety measure.
    """
    gmsh.option.setNumber("Geometry.Tolerance", tolerance)
    for option in _OCC_IMPORT_FIXES:
        gmsh.option.setNumber(option, 1 if sew else 0)
    # Sticky and global. The reader can convert units itself, and must not:
    # the pipeline meshes in the file's own units on purpose (see _mesh_once).
    gmsh.option.setString("Geometry.OCCTargetUnit", "")
    try:
        gmsh.model.occ.importShapes(str(step_path))
    except Exception as error:  # pragma: no cover - depends on the CAD file
        raise MeshPipelineError(
            f"could not import '{step_path.name}': {error}"
        ) from error
    gmsh.model.occ.synchronize()


def _rebuild_volume_from_shell(
    step_path: Path, tolerance: float, report: HealingReport
) -> bool:
    """Sew a surface-only import into a closed shell and cap it with a volume.

    This is the rescue path for CAD exported as a skin rather than a solid.
    It only succeeds when the sewn faces actually close; an open shell makes
    OpenCASCADE refuse, which is the correct answer for geometry that has a
    hole in it.
    """
    gmsh.model.remove()
    gmsh.model.add("aerothermal_mesh")
    _plain_import(step_path, tolerance, sew=True)

    surfaces = [tag for _, tag in gmsh.model.getEntities(2)]
    if not surfaces:
        return False
    try:
        loop = gmsh.model.occ.addSurfaceLoop(surfaces)
        gmsh.model.occ.addVolume([loop])
        gmsh.model.occ.synchronize()
    except Exception as error:
        report.notes.append(f"could not close the surface model: {error}")
        return False

    volumes = [tag for _, tag in gmsh.model.getEntities(3)]
    if not volumes:
        return False

    # OpenCASCADE will happily build a "volume" from a shell that encloses
    # nothing -- a single flat face becomes a solid of zero content. Such a
    # body meshes into a sheet of degenerate cells, so measure it instead of
    # trusting that a volume entity exists.
    box = gmsh.model.getBoundingBox(-1, -1)
    diagonal = math.dist(box[:3], box[3:])
    content = 0.0
    for tag in volumes:
        try:
            content += float(gmsh.model.occ.getMass(3, tag))
        except Exception:  # pragma: no cover - degenerate solid
            continue
    if content <= 1.0e-9 * diagonal**3:
        report.notes.append(
            "the sewn surfaces enclose no volume; they do not form a closed body"
        )
        return False

    report.notes.append(
        f"no solid in the file; its {len(surfaces)} faces were sewn into a "
        "closed shell and filled to make one"
    )
    return True


def _import_and_heal(
    step_path: Path, heal: bool, tolerance: float
) -> HealingReport:
    """Import a STEP file and optionally run OpenCASCADE healing."""
    if not step_path.is_file():
        raise MeshPipelineError(f"STEP file not found: {step_path}")

    occ = gmsh.model.occ
    report = HealingReport()
    _plain_import(step_path, tolerance, sew=False)

    volumes = gmsh.model.getEntities(3)
    if not volumes and not gmsh.model.getEntities(2):
        # Nothing at all came through -- not a solid, not even a face. There
        # is nothing to sew, and attempting the rescue anyway re-imports the
        # file into a fresh model, which OpenCASCADE answers by aborting the
        # *process*. A file this empty gets a sentence, not a crash.
        raise MeshPipelineError(
            f"'{step_path.name}' contains no geometry that OpenCASCADE can "
            "read. Check that it is a real STEP export and not an empty or "
            "truncated file."
        )
    if not volumes and not _rebuild_volume_from_shell(
        step_path, tolerance, report
    ):
        raise MeshPipelineError(
            f"'{step_path.name}' contains no solid volumes, and its surfaces "
            "do not close into one. The pipeline needs a watertight body: "
            "re-export from CAD as a solid, or sew and cap the surfaces there."
        )
    volumes = gmsh.model.getEntities(3)
    report.volumes_imported = len(volumes)

    if heal:
        before_surfaces = len(gmsh.model.getEntities(2))
        try:
            occ.healShapes(
                dimTags=volumes,
                tolerance=tolerance,
                fixDegenerated=True,
                fixSmallEdges=True,
                fixSmallFaces=True,
                # Never sew a body that is already solid; see _plain_import.
                sewFaces=False,
            )
            occ.synchronize()
            report.healed = True
            report.removed_degenerate = max(
                0, before_surfaces - len(gmsh.model.getEntities(2))
            )
        except Exception as error:  # pragma: no cover - CAD dependent
            report.notes.append(f"healing skipped: {error}")

        # Healing can still destroy the solid outright -- OpenCASCADE does
        # exactly this to a plain sphere -- so verify afterwards and fall back
        # to the unhealed import rather than proceeding with an empty model.
        if not gmsh.model.getEntities(3):
            gmsh.model.remove()
            gmsh.model.add("aerothermal_mesh")
            _plain_import(step_path, tolerance, sew=False)
            report.healed = False
            report.removed_degenerate = 0
            report.notes.append(
                "healing removed all solids and was rolled back; the "
                "geometry is used as imported"
            )
            if not gmsh.model.getEntities(3):
                raise MeshPipelineError(
                    f"'{step_path.name}' yielded no solid volumes after import"
                )

    report.surfaces = len(gmsh.model.getEntities(2))
    report.curves = len(gmsh.model.getEntities(1))
    if len(gmsh.model.getEntities(3)) > 1:
        report.notes.append(
            f"{len(gmsh.model.getEntities(3))} separate solids present; all "
            "are treated as wall geometry"
        )
    return report


def _measure_geometry(volume_tags: list[int]) -> GeometryMetrics:
    """Measure reference dimensions of the aligned body.

    The body axis is +X by this point, so the reference length is the axial
    extent and the reference diameter is taken from the maximum radial extent
    of the airframe.
    """
    if not volume_tags:
        raise MeshPipelineError(
            "no solid volumes to measure; the CAD import produced no solids"
        )
    boxes = np.array(
        [gmsh.model.getBoundingBox(3, tag) for tag in volume_tags], dtype=float
    ).reshape(-1, 6)
    low = boxes[:, :3].min(axis=0)
    high = boxes[:, 3:].max(axis=0)

    length = float(high[0] - low[0])
    # Radial extent includes the fins; the airframe diameter is recovered
    # separately from the face classification.
    diameter = float(max(high[1] - low[1], high[2] - low[2]))

    if length <= 0.0:
        raise MeshPipelineError(
            "aligned body has zero axial extent; check the nose vector and "
            "the CAD units (scale_to_meters)"
        )

    surface_area = 0.0
    for _, tag in gmsh.model.getEntities(2):
        try:
            surface_area += float(gmsh.model.occ.getMass(2, tag))
        except Exception:  # pragma: no cover - degenerate faces
            continue
    volume = 0.0
    for tag in volume_tags:
        try:
            volume += float(gmsh.model.occ.getMass(3, tag))
        except Exception:  # pragma: no cover
            continue

    return GeometryMetrics(
        reference_length_m=length,
        reference_diameter_m=diameter,
        reference_area_m2=math.pi * 0.25 * diameter * diameter,
        bounding_box_min=(float(low[0]), float(low[1]), float(low[2])),
        bounding_box_max=(float(high[0]), float(high[1]), float(high[2])),
        surface_area_m2=surface_area,
        volume_m3=volume,
    )



def _wall_surface_tags(volume_tags: list[int]) -> list[int]:
    """Surfaces forming the outer boundary of the body.

    Taking every surface in the model is wrong: fusing solids leaves internal
    interface faces behind, and meshing those makes edges shared by four
    triangles and coincident duplicate nodes, which no prism march or
    tetrahedraliser can consume. On the reference rocket this is the
    difference between 102 non-manifold edges and one (the cone apex).
    """
    boundary = gmsh.model.getBoundary(
        [(3, tag) for tag in volume_tags], oriented=False, combined=True
    )
    return sorted({abs(int(tag)) for _, tag in boundary})


def classify_wall_surfaces(
    surface_tags: list[int], fin_radius_ratio: float = DEFAULT_FIN_RADIUS_RATIO
) -> tuple[list[int], list[int], float]:
    """Split wall faces into airframe and fin groups by radial extent.

    A body of revolution wraps the axis, so its faces span a similar radius
    everywhere; fins stick out past that. The airframe radius is estimated as
    the area-weighted median of per-face maximum radii, and any face reaching
    beyond ``fin_radius_ratio`` times that is called a fin.

    Parameters
    ----------
    surface_tags:
        Tags of the wall surfaces, in the aligned (+X) frame.
    fin_radius_ratio:
        Multiple of the airframe radius beyond which a face counts as a fin.

    Returns
    -------
    tuple
        Airframe tags, fin tags, and the estimated airframe radius in metres.
    """
    radii: list[float] = []
    areas: list[float] = []
    for tag in surface_tags:
        box = gmsh.model.getBoundingBox(2, tag)
        radius = max(
            abs(box[1]), abs(box[2]), abs(box[4]), abs(box[5])
        )
        radii.append(float(radius))
        try:
            areas.append(float(gmsh.model.occ.getMass(2, tag)))
        except Exception:  # pragma: no cover
            areas.append(0.0)

    if not radii:
        return [], [], 0.0

    radius_array = np.array(radii)
    area_array = np.array(areas)
    if area_array.sum() <= 0.0:
        airframe_radius = float(np.median(radius_array))
    else:
        order = np.argsort(radius_array)
        cumulative = np.cumsum(area_array[order])
        midpoint = 0.5 * cumulative[-1]
        airframe_radius = float(radius_array[order][np.searchsorted(cumulative, midpoint)])

    threshold = fin_radius_ratio * airframe_radius
    # A face that wraps the axis -- the base disk, which OpenCASCADE unites
    # with the flush trailing-edge faces of the fins into one face reaching
    # out to the fin tips -- is body, however far it reaches. Left with the
    # fins it would join all of them into one "fin" and put the base drag
    # into the fin forces.
    wraps_axis = [
        _bbox_wraps_axis(gmsh.model.getBoundingBox(2, tag), airframe_radius)
        for tag in surface_tags
    ]
    airframe = [
        tag
        for tag, radius, wraps in zip(surface_tags, radii, wraps_axis)
        if radius <= threshold or wraps
    ]
    fins = [
        tag
        for tag, radius, wraps in zip(surface_tags, radii, wraps_axis)
        if radius > threshold and not wraps
    ]
    return airframe, fins, airframe_radius


def _bbox_wraps_axis(box, airframe_radius: float) -> bool:
    """True when a face's box straddles the axis in both transverse directions."""
    margin = 0.25 * airframe_radius
    return (
        box[1] < -margin and box[4] > margin and box[2] < -margin and box[5] > margin
    )


# ---------------------------------------------------------------------------
# Fins: deflection, fusing, recognition and per-fin markers
# ---------------------------------------------------------------------------

# Marker name prefix of the individual fins: WALL_FIN_1 .. WALL_FIN_N.
MARKER_WALL_FIN_PREFIX = "WALL_FIN_"


def fin_marker_name(index: int) -> str:
    """The marker of the ``index``-th fin, counted from 1 by azimuth."""
    return f"{MARKER_WALL_FIN_PREFIX}{index}"


def is_fin_marker(name: str) -> bool:
    """True for WALL_FIN_<n>, and for the legacy all-fins WALL_FINS."""
    return name == MARKER_WALL_FINS or (
        name.startswith(MARKER_WALL_FIN_PREFIX) and name[len(MARKER_WALL_FIN_PREFIX):].isdigit()
    )


@dataclass
class DeflectedFin:
    """A fin that was turned before meshing, in the solver frame (metres)."""

    name: str
    angle_deg: float
    point: np.ndarray
    direction: np.ndarray


def _volume_mass(tag: int) -> float:
    try:
        return float(gmsh.model.occ.getMass(3, tag))
    except Exception:  # pragma: no cover - degenerate solid
        return 0.0


def _hinge_in_aligned_cad(
    hinge, transform: AlignmentTransform, scale: float
) -> tuple[np.ndarray, np.ndarray]:
    """A hinge's point and unit direction in aligned coordinates, CAD units."""
    from core.frames import Frame

    if hinge.frame is Frame.CAD:
        point = transform.point(hinge.point)
        direction = transform.direction(hinge.unit_direction())
    else:
        point = np.asarray(hinge.solver_point(), dtype=float) / scale
        direction = np.asarray(hinge.solver_direction(), dtype=float)
    return point, direction / np.linalg.norm(direction)


def _outward(direction: np.ndarray, point: np.ndarray, fallback: np.ndarray) -> np.ndarray:
    """Flip a hinge direction so it points away from the body axis (+X)."""
    radial = np.array([0.0, point[1], point[2]])
    if np.linalg.norm(radial) < 1.0e-9 * max(1.0, float(np.linalg.norm(point))):
        radial = np.array([0.0, fallback[1], fallback[2]])
    return -direction if float(np.dot(direction, radial)) < 0.0 else direction


def _deflect_and_fuse(
    geometry: GeometryParams,
    transform: AlignmentTransform,
    report: "HealingReport",
    notify: callable,
) -> list[DeflectedFin]:
    """Turn the selected fins about their hinges, then fuse every solid.

    Runs on the aligned model, still in CAD units. Rotating after alignment
    rather than before keeps the frame identical between a deflected and an
    undeflected mesh of the same file, so their forces can be subtracted:
    centring the model on its bounding box after turning a fin would move
    the origin by a fraction of a millimetre, and that is a moment arm.

    The fin root may reach into the tube; the fuse cuts it off cleanly. What
    must come out is exactly one solid. Anything else -- a fin turned so far
    it no longer touches the body, or a boolean OpenCASCADE could not do --
    stops here with an explanation rather than producing a mesh of floating
    parts.
    """
    occ = gmsh.model.occ
    scale = geometry.scale_to_meters
    volumes = sorted(tag for _, tag in gmsh.model.getEntities(3))
    deflections = list(geometry.fin_deflections)
    if not deflections and (len(volumes) <= 1 or not geometry.fuse_solids):
        return []
    if deflections and len(volumes) <= 1:
        raise MeshPipelineError(
            "fin deflection needs each fin as a solid of its own in the STEP "
            "file, and this file holds a single solid with the fins already "
            "merged into the body. Export the body and the fins as separate "
            "bodies (in Fusion 360: do not combine them), or use the "
            "undeflected geometry."
        )

    masses = {tag: _volume_mass(tag) for tag in volumes}
    body = max(volumes, key=lambda tag: masses[tag])
    centres = {tag: np.asarray(occ.getCenterOfMass(3, tag), dtype=float) for tag in volumes}
    turned: list[DeflectedFin] = []
    used: set[int] = set()
    for item in deflections:
        point, direction = _hinge_in_aligned_cad(item.hinge, transform, scale)
        # Outward first: a radial hinge line also passes through the fin on
        # the opposite side of the body, so the nearest solid is measured to
        # the half-line running out of the body, not to the whole line.
        direction = _outward(direction, point, point)
        if item.solid_index is not None:
            if item.solid_index >= len(volumes):
                raise MeshPipelineError(
                    f"fin '{item.name}': solid_index {item.solid_index} does not "
                    f"exist; the file holds {len(volumes)} solids (0-"
                    f"{len(volumes) - 1})."
                )
            solid = volumes[item.solid_index]
        else:
            candidates = [tag for tag in volumes if tag != body and tag not in used]
            if not candidates:
                raise MeshPipelineError(
                    f"fin '{item.name}': no solid left to turn -- every solid "
                    "other than the body is already assigned to another fin."
                )
            solid = min(
                candidates,
                key=lambda tag: _distance_to_ray(centres[tag], point, direction),
            )
        if solid == body:
            raise MeshPipelineError(
                f"fin '{item.name}' selects the largest solid, which is the "
                "body; choose the fin's own solid_index."
            )
        if solid in used:
            raise MeshPipelineError(
                f"fin '{item.name}' selects a solid already turned by another fin."
            )
        used.add(solid)
        direction = _outward(direction, point, centres[solid])
        if abs(item.angle_deg) > 1.0e-12:
            occ.rotate(
                [(3, solid)], *(float(v) for v in point), *(float(v) for v in direction),
                math.radians(item.angle_deg),
            )
        turned.append(
            DeflectedFin(
                name=item.name,
                angle_deg=float(item.angle_deg),
                point=point * scale,
                direction=direction,
            )
        )
    occ.synchronize()
    if turned:
        notify(
            "turned "
            + ", ".join(f"{fin.name} by {fin.angle_deg:+g} deg" for fin in turned)
        )

    others = [(3, tag) for tag in volumes if tag != body]
    if others and (geometry.fuse_solids or deflections):
        try:
            occ.fuse([(3, body)], others)
            occ.synchronize()
        except Exception as error:
            raise MeshPipelineError(
                f"fusing the body and {len(others)} other solid(s) into one "
                f"failed in OpenCASCADE: {error}"
            ) from error
        count = len(gmsh.model.getEntities(3))
        if count != 1:
            message = (
                f"fusing the {len(volumes)} solids of the file left {count} "
                "separate solids instead of one body. A part does not touch "
                "the body"
                + (
                    " -- most likely a fin turned so far its root left the tube; "
                    "check the hinge point (it should lie on the root, inside or "
                    "on the tube) and the angle"
                    if deflections
                    else ""
                )
                + "."
            )
            if deflections:
                raise MeshPipelineError(message)
            report.notes.append(message)
        else:
            report.notes = [note for note in report.notes if "separate solids present" not in note]
            report.notes.append(
                f"{len(volumes)} solids fused into one body"
                + (f", {len(turned)} fin(s) turned first" if turned else "")
            )
    return turned


def _distance_to_ray(point: np.ndarray, start: np.ndarray, direction: np.ndarray) -> float:
    """Distance from a point to the half-line ``start + t * direction``, t >= 0."""
    offset = np.asarray(point, float) - np.asarray(start, float)
    along = float(np.dot(offset, direction))
    if along < 0.0:
        return float(np.linalg.norm(offset))
    return float(np.linalg.norm(offset - along * direction))


def _distance_to_axis(point: np.ndarray, line_point: np.ndarray, direction: np.ndarray) -> float:
    offset = np.asarray(point, float) - np.asarray(line_point, float)
    return float(np.linalg.norm(offset - np.dot(offset, direction) * direction))


def connected_face_groups(face_tags: list[int]) -> list[list[int]]:
    """Split faces into groups that share edges: one group per fin.

    Two fins never share an edge -- each meets only the body -- while the
    faces of one fin do, so the connected components of the face-edge graph
    are the individual fins (and any other appendage).
    """
    parent = {tag: tag for tag in face_tags}

    def find(tag: int) -> int:
        while parent[tag] != tag:
            parent[tag] = parent[parent[tag]]
            tag = parent[tag]
        return tag

    owner: dict[int, int] = {}
    for tag in face_tags:
        for _, curve in gmsh.model.getBoundary([(2, tag)], oriented=False, combined=False):
            curve = abs(int(curve))
            if curve in owner:
                parent[find(tag)] = find(owner[curve])
            else:
                owner[curve] = tag
    groups: dict[int, list[int]] = {}
    for tag in face_tags:
        groups.setdefault(find(tag), []).append(tag)
    return sorted(groups.values(), key=lambda group: min(group))


@dataclass
class FaceGroupShape:
    """Area-weighted shape of a group of faces."""

    area: float
    centroid: np.ndarray
    extents: np.ndarray  # principal standard deviations, ascending
    axes: np.ndarray  # columns: principal directions, matching extents


def face_group_shape(face_tags: list[int]) -> FaceGroupShape:
    """Second moments of a group of faces, from OpenCASCADE's own integrals.

    The covariance of the surface about its centroid is recovered from the
    inertia tensor ``J = integral (r^2 I - r r^T) dA`` that OpenCASCADE
    reports about each face's own centre, carried to the group centroid by
    the parallel-axis theorem. Its eigenvalues are the squared spreads of the
    surface along its principal directions: a fin is thin in one of them and
    long in two, a leg long in one only, a rail button in none.
    """
    occ = gmsh.model.occ
    areas, centres, tensors = [], [], []
    for tag in face_tags:
        try:
            area = float(occ.getMass(2, tag))
        except Exception:  # pragma: no cover - degenerate face
            continue
        if area <= 0.0:
            continue
        areas.append(area)
        centres.append(np.asarray(occ.getCenterOfMass(2, tag), dtype=float))
        tensors.append(np.asarray(occ.getMatrixOfInertia(2, tag), dtype=float).reshape(3, 3))
    if not areas:
        return FaceGroupShape(0.0, np.zeros(3), np.zeros(3), np.eye(3))
    total = float(sum(areas))
    centroid = sum(a * c for a, c in zip(areas, centres)) / total
    inertia = np.zeros((3, 3))
    for area, centre, tensor in zip(areas, centres, tensors):
        d = centre - centroid
        inertia += tensor + area * (float(d @ d) * np.eye(3) - np.outer(d, d))
    covariance = 0.5 * np.trace(inertia) * np.eye(3) - inertia
    values, vectors = np.linalg.eigh(covariance / total)
    return FaceGroupShape(
        area=total,
        centroid=centroid,
        extents=np.sqrt(np.clip(values, 0.0, None)),
        axes=vectors,
    )


# A fin is flat: its thickness spread is under this fraction of its chord
# or span spread (a 4 mm plate 70 mm wide is about 0.05).
FIN_FLATNESS = 0.25


def is_fin_shaped(shape: FaceGroupShape, airframe_radius: float) -> bool:
    """A thin, flat plate in a plane that contains the rocket axis (+X).

    That is what a fin is and what a landing leg (thin in two directions),
    a rail button (thin in none) or a camera pod (not flat) is not.
    """
    if shape.area <= 0.0:
        return False
    thin, middle, _ = shape.extents
    if middle <= 0.0 or thin > FIN_FLATNESS * middle:
        return False
    normal = shape.axes[:, 0]
    if abs(normal[0]) > 0.35:  # plate across the flow, not along it
        return False
    # Distance of the rocket axis from the plate's plane.
    offset = abs(normal[1] * shape.centroid[1] + normal[2] * shape.centroid[2])
    return offset <= max(0.5 * airframe_radius, 2.0 * thin)


def select_fin_groups(
    groups: list[list[int]],
    airframe_radius: float,
    fin_points: list[np.ndarray] | None = None,
) -> tuple[list[list[int]], list[list[int]], list[str]]:
    """Decide which protruding face groups are fins.

    With ``fin_points`` (aligned coordinates, CAD units) the group nearest
    each point is a fin and nothing else is. Without them a group is a fin
    when it is shaped like one (:func:`is_fin_shaped`).

    Returns fins, other appendages, and notes.
    """
    notes: list[str] = []
    if not groups:
        return [], [], notes
    if fin_points:
        chosen: set[int] = set()
        for point in fin_points:
            best = min(
                range(len(groups)),
                key=lambda index: _group_distance(groups[index], np.asarray(point, float)),
            )
            chosen.add(best)
        fins = [groups[index] for index in sorted(chosen)]
        others = [group for index, group in enumerate(groups) if index not in chosen]
        notes.append(
            f"{len(fins)} fin(s) taken from the {len(fin_points)} fin point(s) given"
        )
        return fins, others, notes
    fins, others = [], []
    for group in groups:
        (fins if is_fin_shaped(face_group_shape(group), airframe_radius) else others).append(group)
    if others:
        notes.append(
            f"{len(others)} protruding part(s) are not shaped like fins (legs, "
            "rail buttons, pods) and stay with the body marker"
        )
    return fins, others, notes


def _group_distance(group: list[int], point: np.ndarray) -> float:
    """Shortest distance from a point to any face of a group."""
    occ = gmsh.model.occ
    probe = occ.addPoint(*(float(v) for v in point))
    occ.synchronize()
    try:
        best = math.inf
        for tag in group:
            try:
                best = min(best, float(occ.getDistance(0, probe, 2, tag)[0]))
            except Exception:  # pragma: no cover - fall back to the centre
                best = min(
                    best,
                    float(np.linalg.norm(np.asarray(occ.getCenterOfMass(2, tag)) - point)),
                )
        return best
    finally:
        occ.remove([(0, probe)])
        occ.synchronize()


def fin_azimuth_deg(centroid_solver: np.ndarray) -> float:
    """Azimuth of a point about the rocket axis, rocket frame, 0-360 deg.

    Rocket X is solver Z and rocket Y is solver Y; the angle runs from rocket
    +X towards +Y, counter-clockwise seen from the nose.
    """
    x_rocket, y_rocket = float(centroid_solver[2]), float(centroid_solver[1])
    angle = round(math.degrees(math.atan2(y_rocket, x_rocket)) % 360.0, 6)
    # A fin on +X must not come out at 359.999999 and be numbered last.
    return 0.0 if angle >= 360.0 - 1e-6 else angle


def surface_centroid(points: np.ndarray, triangles: np.ndarray) -> tuple[np.ndarray, float]:
    """Area centroid and area of a triangulated surface."""
    if len(triangles) == 0:
        return np.zeros(3), 0.0
    a, b, c = (points[triangles[:, k]] for k in range(3))
    areas = 0.5 * np.linalg.norm(np.cross(b - a, c - a), axis=1)
    total = float(areas.sum())
    if total <= 0.0:
        return points[triangles].reshape(-1, 3).mean(axis=0), 0.0
    return ((a + b + c) / 3.0 * areas[:, None]).sum(axis=0) / total, total


# ---------------------------------------------------------------------------
# Sizing fields
# ---------------------------------------------------------------------------


# Cells across the thickness of a fin at its leading, trailing and tip edges.
CELLS_ACROSS_FIN_EDGE = 6.0

# Floors on that size, so a knife-edged fin cannot spend the whole cell budget
# on its rim: a fraction of the nominal surface size, and the size at which the
# fin would carry this many triangles if all of it were meshed that finely.
MIN_RIM_SIZE = 0.08
MAX_TRIANGLES_PER_FIN = 15_000

# Bodies of more CAD faces than this keep the general sizes on their fins too.
MAX_FACES_FOR_RIMS = 500

# How fast the triangles grow away from the rim, metre per metre.
RIM_GROWTH = 0.25


def _fin_rim_curves(faces: list[int]) -> list[int]:
    """Boundary curves of a fin's faces: its leading, trailing and tip edges."""
    curves = gmsh.model.getBoundary(
        [(2, tag) for tag in faces], combined=False, oriented=False
    )
    return sorted({abs(tag) for dimension, tag in curves if dimension == 1})


def _refine_fin_rims(
    fin_groups: list[list[int]], nominal: float, general_minimum: float
) -> None:
    """Size the edges of each fin by its thickness.

    A fin's edges are only as thick as the fin. Sized like its flat sides, a
    7 mm blunt leading edge gets two cells across; the solver then piles up
    pressures of several times the dynamic pressure on it (the physical
    maximum is one), and four such fins alone reported more drag than the
    whole rocket has.

    Done with a size callback rather than another field, because the global
    minimum size, which has to come down for the rim, is also what holds back
    the curvature sizing on 6 mm landing-leg tubes: a legged model of 1,700
    faces must keep the sizes it had, or it stops meshing at all. Gmsh also
    carries the size of a face's edges far into the face; that is switched
    off on the fins, or they fill with rim-sized triangles.
    """
    from scipy.spatial import cKDTree

    rims: dict[tuple[int, int], tuple[cKDTree, float, float]] = {}
    for group in fin_groups:
        shape = face_group_shape(group)
        # Principal half-spread of a plate: its thickness is about twice it.
        thickness = 2.0 * float(shape.extents[0])
        rim_size = max(
            thickness / CELLS_ACROSS_FIN_EDGE,
            nominal * MIN_RIM_SIZE,
            math.sqrt(4.0 / math.sqrt(3.0) * shape.area / MAX_TRIANGLES_PER_FIN),
        )
        curves = _fin_rim_curves(group)
        if not curves or thickness <= 0.0 or rim_size >= general_minimum:
            continue
        samples = []
        for tag in curves:
            low, high = gmsh.model.getParametrizationBounds(1, tag)
            samples.append(
                np.reshape(gmsh.model.getValue(1, tag, np.linspace(low[0], high[0], 200)), (-1, 3))
            )
        entry = (cKDTree(np.concatenate(samples)), rim_size, 0.5 * thickness)
        rims.update({(1, tag): entry for tag in curves})
        rims.update({(2, tag): entry for tag in group})
        # The faces on both sides of the rim follow the sizes given to them.
        touching = {
            int(tag) for curve in curves for tag in gmsh.model.getAdjacencies(1, curve)[0]
        }
        for tag in touching | set(group):
            gmsh.model.mesh.setSizeFromBoundary(2, tag, 0)
    if not rims:
        return
    gmsh.option.setNumber("Mesh.MeshSizeMin", min(size for _, size, _ in rims.values()))

    def size(dim: int, tag: int, x: float, y: float, z: float, lc: float) -> float:
        entry = rims.get((dim, tag))
        if entry is None:
            return max(lc, general_minimum)
        tree, rim_size, margin = entry
        if dim == 1:
            return rim_size
        distance = float(tree.query((x, y, z))[0])
        return min(general_minimum, rim_size + RIM_GROWTH * max(0.0, distance - margin))

    gmsh.model.mesh.setSizeCallback(size)


def _apply_sizing_fields(
    wall_tags: list[int],
    fin_tags: list[int],
    metrics: GeometryMetrics,
    request: MeshRequest,
    size_scale: float,
    fin_groups: list[list[int]] | None = None,
) -> float:
    """Install curvature and feature-distance sizing fields.

    ``fin_groups`` is one face list per fin; with it, the rims of the fins
    are resolved against each fin's own thickness.

    Returns the nominal surface element size the fields were built around.
    """
    mesh = request.mesh
    nominal = size_scale * metrics.reference_diameter_m / 12.0
    nominal = max(nominal, 1.0e-6)

    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", mesh.curvature_points_per_2pi)
    gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 1)
    gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
    gmsh.option.setNumber("Mesh.MeshSizeMin", nominal * mesh.leading_edge_refinement)
    gmsh.option.setNumber("Mesh.MeshSizeMax", nominal * mesh.farfield_size_multiplier)

    fields: list[int] = []

    # Refine towards the fins, whose leading and trailing edges carry the
    # sharpest gradients on the body.
    if fin_tags:
        distance = gmsh.model.mesh.field.add("Distance")
        gmsh.model.mesh.field.setNumbers(distance, "SurfacesList", fin_tags)
        gmsh.model.mesh.field.setNumber(distance, "Sampling", 100)
        threshold = gmsh.model.mesh.field.add("Threshold")
        gmsh.model.mesh.field.setNumber(threshold, "InField", distance)
        gmsh.model.mesh.field.setNumber(
            threshold, "SizeMin", nominal * mesh.leading_edge_refinement
        )
        gmsh.model.mesh.field.setNumber(threshold, "SizeMax", nominal)
        gmsh.model.mesh.field.setNumber(threshold, "DistMin", 0.0)
        gmsh.model.mesh.field.setNumber(
            threshold, "DistMax", 0.5 * metrics.reference_diameter_m
        )
        fields.append(threshold)

    _refine_fin_rims(fin_groups or [], nominal, nominal * mesh.leading_edge_refinement)

    # Hold a fine size on the body itself, coarsening outwards.
    if wall_tags:
        body_distance = gmsh.model.mesh.field.add("Distance")
        gmsh.model.mesh.field.setNumbers(body_distance, "SurfacesList", wall_tags)
        gmsh.model.mesh.field.setNumber(body_distance, "Sampling", 100)
        body_threshold = gmsh.model.mesh.field.add("Threshold")
        gmsh.model.mesh.field.setNumber(body_threshold, "InField", body_distance)
        gmsh.model.mesh.field.setNumber(body_threshold, "SizeMin", nominal)
        gmsh.model.mesh.field.setNumber(
            body_threshold, "SizeMax", nominal * mesh.farfield_size_multiplier
        )
        gmsh.model.mesh.field.setNumber(
            body_threshold, "DistMin", 0.5 * metrics.reference_diameter_m
        )
        gmsh.model.mesh.field.setNumber(
            body_threshold,
            "DistMax",
            max(
                request.domain.radial_multiplier * metrics.reference_length_m * 0.5,
                metrics.reference_length_m,
            ),
        )
        fields.append(body_threshold)

    # Keep the wake refined so the base recirculation and plume resolve.
    if mesh.wake_refinement_length > 0.0:
        wake = gmsh.model.mesh.field.add("Box")
        gmsh.model.mesh.field.setNumber(wake, "VIn", nominal * 2.0)
        gmsh.model.mesh.field.setNumber(
            wake, "VOut", nominal * mesh.farfield_size_multiplier
        )
        gmsh.model.mesh.field.setNumber(wake, "XMin", metrics.bounding_box_max[0])
        gmsh.model.mesh.field.setNumber(
            wake,
            "XMax",
            metrics.bounding_box_max[0]
            + mesh.wake_refinement_length * metrics.reference_length_m,
        )
        radial = 1.5 * metrics.reference_diameter_m
        for axis in ("Y", "Z"):
            gmsh.model.mesh.field.setNumber(wake, f"{axis}Min", -radial)
            gmsh.model.mesh.field.setNumber(wake, f"{axis}Max", radial)
        fields.append(wake)

    if fields:
        minimum = gmsh.model.mesh.field.add("Min")
        gmsh.model.mesh.field.setNumbers(minimum, "FieldsList", fields)
        gmsh.model.mesh.field.setAsBackgroundMesh(minimum)

    return nominal


# ---------------------------------------------------------------------------
# Surface mesh extraction
# ---------------------------------------------------------------------------


def extract_triangulation(
    surface_tags: list[int],
) -> tuple[np.ndarray, np.ndarray, dict[int, np.ndarray]]:
    """Extract a contiguous triangulation of the given surfaces.

    Gmsh node tags are sparse and one-based, so they are remapped onto dense
    zero-based indices usable with NumPy.

    Returns
    -------
    tuple
        ``(N, 3)`` points, ``(T, 3)`` triangles over all surfaces, and a
        mapping of surface tag to that surface's own triangles.
    """
    node_tags, coordinates, _ = gmsh.model.mesh.getNodes()
    points = np.array(coordinates, dtype=float).reshape(-1, 3)
    index_of = {int(tag): index for index, tag in enumerate(node_tags)}

    per_surface: dict[int, np.ndarray] = {}
    blocks: list[np.ndarray] = []
    for tag in surface_tags:
        element_types, _, node_lists = gmsh.model.mesh.getElements(2, tag)
        surface_blocks = []
        for element_type, nodes in zip(element_types, node_lists):
            if element_type != 2:  # 3-node triangles only
                continue
            indices = np.array(
                [index_of[int(n)] for n in nodes], dtype=np.int64
            ).reshape(-1, 3)
            surface_blocks.append(indices)
        if surface_blocks:
            joined = np.concatenate(surface_blocks)
            per_surface[tag] = joined
            blocks.append(joined)

    triangles = (
        np.concatenate(blocks) if blocks else np.empty((0, 3), dtype=np.int64)
    )
    return points, triangles, per_surface


def close_wall_cracks(
    points: np.ndarray,
    triangles: np.ndarray,
    counts: list[int],
    reference_diameter: float,
) -> tuple[np.ndarray, np.ndarray, list[int], str]:
    """Weld near-coincident nodes and fill the tiny holes left in the wall.

    Gmsh meshes each CAD face on its own; where a boolean left a sliver
    face a few microns wide, neighbouring faces can end on nodes that are a
    fraction of a micron apart instead of on shared ones. The wall then has
    a crack, the prism shell built on it has the same crack, and the tet
    mesher leaks through it and fills the inside of the body -- SU2 then
    diverges at the first iteration. Nodes closer than a micron-scale
    tolerance are merged, triangles that collapse are dropped, and any hole
    still open is closed with a fan if it is small; the new triangles go to
    the body block.

    ``counts`` are the consecutive marker block sizes (body first). Returns
    the repaired points, triangles and counts, and a note ("" if nothing
    was done).
    """
    if not len(triangles):
        return points, triangles, counts, ""

    def open_edges(tris: np.ndarray) -> np.ndarray:
        edges = np.sort(np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]], tris[:, [2, 0]]]), axis=1)
        unique, used = np.unique(edges, axis=0, return_counts=True)
        return unique[used == 1]

    if not len(open_edges(triangles)):
        return points, triangles, counts, ""

    tolerance = 1.0e-5 * reference_diameter
    from scipy.spatial import cKDTree

    tree = cKDTree(points)
    parent = np.arange(len(points))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, j in tree.query_pairs(tolerance, output_type="ndarray"):
        a, b = find(int(i)), find(int(j))
        if a != b:
            parent[max(a, b)] = min(a, b)
    roots = np.array([find(i) for i in range(len(points))])
    welded = int(np.count_nonzero(roots != np.arange(len(points))))
    triangles = roots[triangles]

    block = np.repeat(np.arange(len(counts)), counts)
    keep = (
        (triangles[:, 0] != triangles[:, 1])
        & (triangles[:, 1] != triangles[:, 2])
        & (triangles[:, 0] != triangles[:, 2])
    )
    triangles, block = triangles[keep], block[keep]
    # A pair of triangles that welded onto the same three nodes would leave
    # a double layer; keep one.
    _, first = np.unique(np.sort(triangles, axis=1), axis=0, return_index=True)
    first = np.sort(first)
    triangles, block = triangles[first], block[first]
    dropped = int(len(keep) - len(triangles))

    filled = 0
    remaining = open_edges(triangles)
    if len(remaining):
        neighbours: dict[int, list[int]] = {}
        for a, b in remaining:
            neighbours.setdefault(int(a), []).append(int(b))
            neighbours.setdefault(int(b), []).append(int(a))
        seen: set[int] = set()
        patches = []
        limit = 0.1 * reference_diameter
        for start in list(neighbours):
            if start in seen or len(neighbours[start]) != 2:
                continue
            loop, previous, current = [start], None, start
            seen.add(start)
            while True:
                options = [n for n in neighbours[current] if n != previous]
                if not options or len(neighbours[current]) != 2:
                    loop = []
                    break
                previous, current = current, options[0]
                if current == start:
                    break
                if current in seen:
                    loop = []
                    break
                seen.add(current)
                loop.append(current)
            if len(loop) < 3:
                continue
            ring = points[loop]
            perimeter = float(np.linalg.norm(np.roll(ring, -1, axis=0) - ring, axis=1).sum())
            if perimeter > limit:
                continue
            # Wind the fan like the triangles around the hole: an edge a->b
            # used by a triangle is closed by the fan as b->a.
            a, b = loop[0], loop[1]
            used_forward = np.any(
                (triangles == a) & (np.roll(triangles, -1, axis=1) == b)
            )
            order = loop[::-1] if used_forward else loop
            patches.extend([order[0], order[k], order[k + 1]] for k in range(1, len(order) - 1))
        if patches:
            patch = np.asarray(patches, dtype=triangles.dtype)
            triangles = np.concatenate([triangles, patch])
            block = np.concatenate([block, np.zeros(len(patch), dtype=block.dtype)])
            filled = len(patch)

    order = np.argsort(block, kind="stable")
    triangles, block = triangles[order], block[order]
    counts = [int(np.count_nonzero(block == k)) for k in range(len(counts))]
    points, triangles, _ = compact_triangulation(points, triangles)
    still_open = len(open_edges(triangles))
    note = (
        f"closed cracks in the wall mesh: welded {welded} near-coincident nodes, "
        f"dropped {dropped} collapsed triangles, filled {filled} triangles of small holes"
        + (f"; {still_open} edges are still open" if still_open else "")
    )
    return points, triangles, counts, note


def compact_triangulation(
    points: np.ndarray, triangles: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Drop unreferenced nodes and reindex.

    The whole-model node array contains nodes belonging to other entities;
    the extruder needs a self-contained surface.

    Returns
    -------
    tuple
        Compacted points, reindexed triangles, and the original indices kept.
    """
    if triangles.size == 0:
        return np.empty((0, 3)), triangles, np.empty(0, dtype=np.int64)
    used = np.unique(triangles)
    remap = np.full(points.shape[0], -1, dtype=np.int64)
    remap[used] = np.arange(used.size)
    return points[used], remap[triangles], used


# ---------------------------------------------------------------------------
# Farfield construction
# ---------------------------------------------------------------------------


def _build_farfield(
    request: MeshRequest, metrics: GeometryMetrics
) -> tuple[int, list[int]]:
    """Create the farfield envelope around the (already removed) body.

    Returns the volume tag and the farfield boundary surface tags.
    """
    domain = request.domain
    occ = gmsh.model.occ
    length = metrics.reference_length_m

    upstream = domain.upstream_multiplier * length
    downstream = domain.downstream_multiplier * length
    radial = domain.radial_multiplier * length

    nose_x = metrics.bounding_box_min[0]
    base_x = metrics.bounding_box_max[0]
    x_min = nose_x - upstream
    x_max = base_x + downstream

    if domain.shape is DomainShape.CYLINDER:
        volume = occ.addCylinder(
            x_min, 0.0, 0.0, x_max - x_min, 0.0, 0.0, radial
        )
    else:
        volume = occ.addBox(
            x_min, -radial, -radial, x_max - x_min, 2.0 * radial, 2.0 * radial
        )
    occ.synchronize()
    surfaces = [tag for _, tag in gmsh.model.getBoundary([(3, volume)], oriented=False)]
    # Drop the solid envelope, keeping only its boundary surfaces. The fluid
    # region is defined further up as a surface loop of these plus the prism
    # shell; leaving this volume in place would also mesh the space the body
    # occupies.
    gmsh.model.removeEntities([(3, volume)])
    return volume, surfaces


# ---------------------------------------------------------------------------
# Quick look at the geometry
# ---------------------------------------------------------------------------


@dataclass
class GeometryPreview:
    """A coarse triangulation of the body, for looking at."""

    points: np.ndarray
    triangles: np.ndarray
    metrics: GeometryMetrics
    split: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def nose_x(self) -> float:
        """Axial position of the foremost point, metres."""
        return float(self.points[:, 0].min()) if self.points.size else 0.0


def tessellate_geometry(
    geometry: GeometryParams,
    target_triangles: int = 20_000,
    notify: callable | None = None,
) -> GeometryPreview:
    """Triangulate a CAD file coarsely, aligned to the wind-tunnel frame.

    This is for showing the operator what they just imported, so it skips
    everything that makes meshing slow: no curvature sizing, no boundary
    layers, no farfield, no cell-count targeting. A few seconds, not a few
    minutes.

    **Aligning it is the point.** The body comes back in the frame the
    solver will use -- nose at minimum X -- so a picture of it is a check on
    the nose direction that was inferred from the shape. A picture of the
    raw CAD would check nothing.

    Parameters
    ----------
    geometry:
        The same parameters meshing takes, so the preview shows the
        orientation and scale that a solve would actually use.
    target_triangles:
        Roughly how many triangles to aim for. Only sets the element size;
        the real count depends on the body.
    notify:
        Optional progress callback.

    Returns
    -------
    GeometryPreview
        Points in metres and their triangulation.

    Raises
    ------
    MeshPipelineError
        If the file cannot be imported or tessellated at all.
    """
    report = notify or (lambda message: None)
    step_path = Path(geometry.step_file_path)
    scale = geometry.scale_to_meters
    split = False

    with gmsh_session("aerothermal_preview", threads=0):
        report(f"reading {step_path.name} …")
        healing = _import_and_heal(step_path, False, geometry.heal_tolerance_m / scale)

        volumes = [tag for _, tag in gmsh.model.getEntities(3)]
        transform = _apply_alignment_tracked(
            [(3, tag) for tag in volumes],
            geometry.resolved_nose_vector(),
            tuple(geometry.reference_origin),
            _pitch_vector(geometry),
        )
        # The preview shows the fins as they will be meshed: turned.
        _deflect_and_fuse(geometry, transform, healing, report)

        cad_metrics = _measure_geometry(
            [tag for _, tag in gmsh.model.getEntities(3)]
        )
        # Aim for the requested triangle count by area: a surface of A square
        # units carries about 2A/s² triangles of characteristic size s.
        area = max(cad_metrics.surface_area_m2, 1.0e-12)
        size = math.sqrt(2.0 * area / max(target_triangles, 64))
        for attempt in range(2):
            gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)
            gmsh.option.setNumber("Mesh.MeshSizeMin", size * 0.05)
            gmsh.option.setNumber("Mesh.MeshSizeMax", size)
            try:
                report("tessellating the surface …")
                gmsh.model.mesh.generate(2)
                break
            except Exception as error:
                if attempt or not _is_closed_face_failure(error):
                    raise MeshPipelineError(
                        f"could not tessellate '{step_path.name}': {error}"
                    ) from error
                # The same face-closes-on-itself case the mesher handles.
                gmsh.model.mesh.clear()
                _split_closed_faces(
                    [tag for _, tag in gmsh.model.getEntities(3)], healing
                )
                split = True

        wall_tags = _wall_surface_tags(
            [tag for _, tag in gmsh.model.getEntities(3)]
        )
        points, _, per_surface = extract_triangulation(wall_tags)
        triangles = (
            np.concatenate(list(per_surface.values()))
            if per_surface
            else np.empty((0, 3), dtype=np.int64)
        )
        if triangles.size == 0:
            raise MeshPipelineError(
                f"'{step_path.name}' produced no surface triangles to show"
            )
        points, triangles, _ = compact_triangulation(points, triangles)

    if scale != 1.0:
        points = points * scale

    return GeometryPreview(
        points=points,
        triangles=triangles,
        metrics=cad_metrics.scaled(scale),
        split=split,
        notes=list(healing.notes),
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def generate_mesh(
    request: MeshRequest,
    output_path: Path | str,
    progress: callable | None = None,
) -> MeshResult:
    """Produce a solver-ready ``.su2`` mesh from a STEP file.

    Parameters
    ----------
    request:
        Geometry, domain and meshing parameters.
    output_path:
        Destination ``.su2`` path.
    progress:
        Optional callback receiving human-readable status strings, used by the
        GUI to drive its progress display.

    Returns
    -------
    MeshResult
        Cell counts, boundary report, achieved y+ and quality metrics.

    Raises
    ------
    MeshPipelineError
        If the CAD cannot be imported, aligned or meshed.
    """
    started = time.perf_counter()
    output_path = Path(output_path)
    notify = progress or (lambda message: None)

    band_low, band_high = request.mesh.target_band()
    target_cells = 0.5 * (band_low + band_high)

    size_scale = 1.0
    best: dict | None = None
    attempts = 0
    # Whether this body turned out to need splitting. Discovering it costs a
    # failed surface mesh, and the loop below runs up to five times, so the
    # answer is remembered rather than rediscovered on every attempt.
    needs_split = False
    history: list[tuple[float, int]] = []

    for iteration in range(request.mesh.max_targeting_iterations + 1):
        attempts = iteration + 1
        notify(f"meshing attempt {attempts} (size scale {size_scale:.3f})")
        try:
            # While further attempts remain, an attempt that misses the band
            # is thrown away, so it is not worth optimising.
            last = iteration == request.mesh.max_targeting_iterations
            attempt = _mesh_once(
                request,
                size_scale,
                notify,
                split=needs_split,
                optimise_band=None if last else (band_low, band_high),
            )
        except MeshPipelineError as error:
            if best is None:
                raise
            # A finished mesh from an earlier attempt is worth far more than
            # a closer cell count: a size that happens to put a triangle
            # across a narrow gap must not throw away a mesh that works.
            notify(
                f"attempt {attempts} failed ({error}) — keeping the mesh of "
                f"{best['cell_count']} cells from the earlier attempt"
            )
            break
        needs_split = bool(attempt["split"])
        cells = attempt["cell_count"]

        if best is None or abs(cells - target_cells) < abs(
            best["cell_count"] - target_cells
        ):
            best = attempt

        if band_low <= cells <= band_high:
            break
        if iteration == request.mesh.max_targeting_iterations:
            break

        notify(
            f"attempt {attempts}: {cells} cells, outside the target band "
            f"{band_low}-{band_high}"
        )
        history.append((size_scale, cells))
        # Every attempt is a full mesh (minutes on a detailed body), so the
        # next size is aimed as well as the attempts so far allow. With two
        # attempts behind us, the slope of log(cells) against log(size) is
        # measured rather than assumed: the boundary-layer prisms do not
        # follow the volumetric size^-3 law, and assuming it took three or
        # four attempts on a rocket with legs where one correction would do.
        exponent = -3.0
        if len(history) >= 2:
            (s0, c0), (s1, c1) = history[-2], history[-1]
            if s0 != s1 and c0 > 0 and c1 > 0:
                measured = math.log(c1 / c0) / math.log(s1 / s0)
                if -4.0 <= measured <= -0.5:
                    exponent = measured
        step = (target_cells / cells) ** (1.0 / exponent)
        if len(history) < 2:
            # First correction: damped, because the law is only a guess.
            step = step**0.85
        size_scale = float(
            np.clip(size_scale * step, _MIN_SIZE_SCALE, _MAX_SIZE_SCALE)
        )

    if best is None:  # pragma: no cover - loop always runs once
        raise MeshPipelineError("meshing produced no result")

    mesh: SU2Mesh = best["mesh"]
    with _timed(notify, "writing SU2 mesh"):
        mesh.write(output_path)
    fin_markers = best.get("fin_markers", [])
    write_mesh_info(
        output_path,
        fin_markers,
        {info.name: info.deflection_deg for info in fin_markers},
    )

    metrics: GeometryMetrics = best["metrics"]
    prisms: PrismLayerResult = best["prisms"]
    cells = best["cell_count"]

    state = (
        request.sizing_flow.atmosphere() if request.sizing_flow else isa_state(0.0)
    )
    speed = (
        request.sizing_flow.speed_ms()
        if request.sizing_flow
        else state.speed_of_sound_ms
    )
    achieved_yplus = yplus_from_first_cell_height(
        state, speed, metrics.reference_length_m, best["first_height"]
    )

    return MeshResult(
        mesh_id=output_path.stem,
        mesh_path=str(output_path),
        cell_count=cells,
        node_count=mesh.node_count,
        surface_element_count=sum(mesh.marker_counts().values()),
        target_band=(band_low, band_high),
        within_target_band=band_low <= cells <= band_high,
        **_reference_values(request.geometry, metrics, best["airframe_diameter"]),
        first_cell_height_m=best["first_height"],
        estimated_yplus=achieved_yplus,
        boundary_markers=mesh.marker_counts(),
        healing_report={
            key: value
            for key, value in best["healing"].as_dict().items()
            if isinstance(value, int)
        },
        min_quality=best["min_quality"],
        poor_prism_count=best.get("poor_prisms", 0),
        targeting_iterations=attempts,
        wall_time_s=time.perf_counter() - started,
        fin_markers=fin_markers,
        notes=list(best["healing"].notes) + list(best.get("prism_warnings", [])),
    )


# Gmsh's wording when its periodic-surface path gives up. The message is the
# only signal it offers: the exception type is the same for every meshing
# failure.
_CLOSED_FACE_FAILURES = (
    "periodic surface",
    "closed loop",
)


def _is_closed_face_failure(error: Exception) -> bool:
    """True when a meshing failure looks like a self-closing face."""
    text = str(error).lower()
    return any(phrase in text for phrase in _CLOSED_FACE_FAILURES)


@dataclass
class SurfaceStage:
    """What the CAD half of the pipeline hands to the numerical half.

    Everything in it is in metres; nothing in it refers to a Gmsh entity, so
    the session can close before the prism stack is built.

    ``wall_triangles`` are ordered marker by marker as ``marker_counts``
    lists them -- the body first, then the fins by azimuth -- because the
    markers are cut from the array by count alone.
    """

    wall_points: np.ndarray
    wall_triangles: np.ndarray
    airframe_triangle_count: int
    fin_triangle_count: int
    metrics: GeometryMetrics
    airframe_radius: float
    healing: HealingReport
    marker_counts: list[tuple[str, int]] = field(default_factory=list)
    fin_markers: list = field(default_factory=list)


def _split_closed_faces(volumes: list[int], report: HealingReport) -> bool:
    """Cut the body along two axial planes so no face closes on itself.

    Gmsh meshes a surface of revolution through a separate periodic path
    that needs the seam to resolve cleanly, and on an imported body whose
    faces are interrupted by fin roots it can fail outright -- "Impossible
    to mesh periodic surface". Splitting the solid on the y=0 and z=0 planes
    replaces each closed face with open quarters that the ordinary mesher
    handles.

    The cut runs along the body axis, so the pieces meet on planes the flow
    is symmetric about anyway, and the interface faces are interior: the
    wall extraction takes the boundary of the combined solid and never sees
    them.

    Returns True when the body was actually split.
    """
    occ = gmsh.model.occ
    box = np.asarray(
        [gmsh.model.getBoundingBox(3, tag) for tag in volumes], dtype=float
    ).reshape(-1, 6)
    low = box[:, :3].min(axis=0)
    high = box[:, 3:].max(axis=0)
    span = high - low
    pad = 0.2 * float(np.max(span)) + 1.0e-9
    low, high = low - pad, high + pad

    try:
        # The body axis is +X by this point, so both planes contain it.
        horizontal = occ.addRectangle(
            low[0], low[1], 0.0, high[0] - low[0], high[1] - low[1]
        )
        vertical = occ.addRectangle(
            low[0], low[2], 0.0, high[0] - low[0], high[2] - low[2]
        )
        occ.rotate([(2, vertical)], 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, math.pi / 2.0)
        occ.synchronize()
        occ.fragment(
            [(3, tag) for tag in volumes], [(2, horizontal), (2, vertical)]
        )
        occ.synchronize()
    except Exception as error:
        report.notes.append(f"could not split the closed faces: {error}")
        return False

    pieces = [tag for _, tag in gmsh.model.getEntities(3)]
    if not pieces:
        raise MeshPipelineError(
            "splitting the body along its axis left no solid; the geometry "
            "cannot be prepared for meshing"
        )

    # A boolean that swallows part of the body is the dangerous failure
    # here, because the result still meshes and every force computed from
    # it is quietly wrong. Measure rather than assume: the pieces must
    # together occupy exactly the space the body did.
    after = np.asarray(
        [gmsh.model.getBoundingBox(3, tag) for tag in pieces], dtype=float
    ).reshape(-1, 6)
    grown = np.concatenate([after[:, :3].min(axis=0), after[:, 3:].max(axis=0)])
    original = np.concatenate([low + pad, high - pad])
    # A tenth of a percent of the body: far tighter than any feature worth
    # losing, far looser than the fraction of a millimetre OpenCASCADE pads
    # a spline's bounding box by.
    if not np.allclose(grown, original, rtol=0.0, atol=1.0e-3 * float(np.max(span))):
        raise MeshPipelineError(
            "splitting the body along its axis changed its extent, from "
            f"{np.round(original, 6).tolist()} to {np.round(grown, 6).tolist()}. "
            "The CAD kernel dropped part of the geometry instead of dividing "
            "it, so no mesh is built from it."
        )

    report.notes.append(
        f"the body was cut along two axial planes into {len(pieces)} pieces, "
        "because a face that closes on itself could not be meshed as imported"
    )
    # The two axial planes only open the faces that wrap the rocket's own
    # axis. A landing leg, a launch-lug tube or a torus fillet wraps an axis
    # of its own and stays closed; each gets a cut through its own axis.
    extra = _split_remaining_closed_faces(low, high, report)
    if extra:
        _check_extent_unchanged(low + pad, high - pad, span)
    _drop_free_surfaces()
    return True


def closed_faces(volumes: list[int]) -> list[int]:
    """Wall faces that close on themselves: some edge bounds them twice.

    That repeated edge is the seam of a periodic face -- a cylinder, cone,
    torus, sphere or closed B-spline -- which is exactly what Gmsh's
    periodic-surface path chokes on.
    """
    found = []
    for tag in _wall_surface_tags(volumes):
        curves = [abs(int(c)) for _, c in gmsh.model.getBoundary([(2, tag)], oriented=True, combined=False)]
        if len(curves) != len(set(curves)):
            found.append(tag)
    return found


def closed_face_axis(tag: int) -> tuple[np.ndarray, np.ndarray] | None:
    """The axis a closed face wraps: a point on it and its direction.

    Samples the face along its periodic parameter at mid-height and fits a
    circle; the circle's centre and normal are the axis. None when the
    samples are not a circle (a closed face that is not a surface of
    revolution), which is left uncut rather than cut somewhere arbitrary.
    """
    try:
        low, high = gmsh.model.getParametrizationBounds(2, tag)
    except Exception:  # pragma: no cover - not parametrisable
        return None
    low, high = np.asarray(low, float), np.asarray(high, float)
    mid = 0.5 * (low + high)

    def value(u: float, v: float) -> np.ndarray:
        return np.asarray(gmsh.model.getValue(2, tag, [u, v]), dtype=float)

    periodic = None
    for index in (0, 1):
        a, b = mid.copy(), mid.copy()
        a[index], b[index] = low[index], high[index]
        span = np.linalg.norm(value(*mid) - value(*a)) + 1e-30
        if np.linalg.norm(value(*a) - value(*b)) < 1e-6 * span:
            periodic = index
            break
    if periodic is None:
        return None
    samples = []
    for t in np.linspace(low[periodic], high[periodic], 13)[:-1]:
        uv = mid.copy()
        uv[periodic] = t
        samples.append(value(*uv))
    samples = np.asarray(samples)
    centre = samples.mean(axis=0)
    _, _, vt = np.linalg.svd(samples - centre)
    normal = vt[2]
    e1, e2 = vt[0], vt[1]
    xy = np.column_stack([(samples - centre) @ e1, (samples - centre) @ e2])
    # Algebraic circle fit: x^2 + y^2 + D x + E y + F = 0.
    matrix = np.column_stack([xy, np.ones(len(xy))])
    rhs = -(xy ** 2).sum(axis=1)
    (d, e, f), *_ = np.linalg.lstsq(matrix, rhs, rcond=None)
    cx, cy = -0.5 * d, -0.5 * e
    radius_sq = cx * cx + cy * cy - f
    if radius_sq <= 0.0:
        return None
    radii = np.linalg.norm(xy - [cx, cy], axis=1)
    if radii.std() > 0.05 * radii.mean():
        return None
    return centre + cx * e1 + cy * e2, normal / np.linalg.norm(normal)


def _cut_plane_through(point: np.ndarray, axis: np.ndarray) -> tuple[np.ndarray, np.ndarray] | None:
    """A plane containing a face's axis, through the rocket axis if it can.

    Cutting a leg along the plane that also holds the rocket axis meets the
    body tube square on, as the two standard axial cuts do, instead of
    grazing it and leaving slivers. None for a face already around the
    rocket's own axis, which the standard cuts open.
    """
    x_axis = np.array([1.0, 0.0, 0.0])
    radial = np.array([0.0, point[1], point[2]])
    across = np.cross(axis, x_axis)
    if np.linalg.norm(across) < 1.0e-3:  # parallel to the rocket axis
        if np.linalg.norm(radial) < 1.0e-9 * (1.0 + np.linalg.norm(point)):
            return None
        normal = np.cross(x_axis, radial)
    else:
        normal = across
    return point, normal / np.linalg.norm(normal)


def _split_remaining_closed_faces(low: np.ndarray, high: np.ndarray, report: HealingReport) -> int:
    """Cut every remaining closed wall face through its own axis."""
    occ = gmsh.model.occ
    volumes = [tag for _, tag in gmsh.model.getEntities(3)]
    planes: list[tuple[np.ndarray, np.ndarray]] = []
    size = float(np.max(high - low))
    for tag in closed_faces(volumes):
        axis = closed_face_axis(tag)
        if axis is None:
            continue
        plane = _cut_plane_through(*axis)
        if plane is None:
            continue
        point, normal = plane
        duplicate = any(
            abs(float(normal @ other_normal)) > 0.9999
            and abs(float(other_normal @ (point - other_point))) < 1e-6 * size
            for other_point, other_normal in planes
        )
        if not duplicate:
            planes.append(plane)
    if not planes:
        return 0
    cutters = []
    for point, normal in planes:
        # Two in-plane directions, and a square spanning the whole model.
        helper = np.array([1.0, 0.0, 0.0]) if abs(normal[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
        e1 = np.cross(normal, helper)
        e1 /= np.linalg.norm(e1)
        e2 = np.cross(normal, e1)
        corners = [point + size * (sx * e1 + sy * e2) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
        tags = [occ.addPoint(*(float(v) for v in corner)) for corner in corners]
        lines = [occ.addLine(tags[i], tags[(i + 1) % 4]) for i in range(4)]
        cutters.append((2, occ.addPlaneSurface([occ.addCurveLoop(lines)])))
    occ.synchronize()
    try:
        occ.fragment([(3, tag) for tag in volumes], cutters)
        occ.synchronize()
    except Exception as error:
        report.notes.append(f"could not cut the remaining closed faces: {error}")
        return 0
    report.notes.append(
        f"{len(planes)} further closed face(s) (legs, tubes, fillets) were cut "
        "through their own axes"
    )
    return len(planes)


def _check_extent_unchanged(low: np.ndarray, high: np.ndarray, span: np.ndarray) -> None:
    """Refuse a cut that changed what the body occupies."""
    pieces = [tag for _, tag in gmsh.model.getEntities(3)]
    after = np.asarray(
        [gmsh.model.getBoundingBox(3, tag) for tag in pieces], dtype=float
    ).reshape(-1, 6)
    grown = np.concatenate([after[:, :3].min(axis=0), after[:, 3:].max(axis=0)])
    original = np.concatenate([low, high])
    if not np.allclose(grown, original, rtol=0.0, atol=1.0e-3 * float(np.max(span))):
        raise MeshPipelineError(
            "cutting the closed faces changed the body's extent, from "
            f"{np.round(original, 6).tolist()} to {np.round(grown, 6).tolist()}. "
            "The CAD kernel dropped part of the geometry instead of dividing "
            "it, so no mesh is built from it."
        )


def _drop_free_surfaces() -> None:
    """Remove the parts of the cutting planes that lie outside the body."""
    free = [
        (2, tag)
        for _, tag in gmsh.model.getEntities(2)
        if len(gmsh.model.getAdjacencies(2, tag)[0]) == 0
    ]
    if free:
        gmsh.model.occ.remove(free, recursive=True)
        gmsh.model.occ.synchronize()


def _build_surface_mesh(
    request: MeshRequest, size_scale: float, notify: callable, split: bool
) -> SurfaceStage:
    """Import the CAD and surface-mesh the body, in the file's own units.

    The CAD stage works in the units the file was drawn in and converts to
    metres at the end, once the body is a triangulation. Rescaling the CAD
    instead is worse twice over: OpenCASCADE cannot reliably transform
    trimmed spline surfaces, and Gmsh's periodic-surface mesher fails on a
    metre-scale model whose seam tolerances were built at millimetre scale --
    it refuses a body that meshes without complaint in the units it was drawn
    in. Scaling a node array has neither failure mode.
    """
    from core.frames import to_solver

    geometry = request.geometry
    step_path = Path(geometry.step_file_path)
    scale = geometry.scale_to_meters

    with gmsh_session("aerothermal_mesh", threads=0):
        # Healing subdivides faces, and a subdivided body confuses the
        # boolean that splits it -- on the rocket this cost the nose cone,
        # 200 mm of it, silently. The split is itself a repair, so when one
        # is needed the healing pass is skipped rather than fought.
        with _timed(notify, f"importing {step_path.name}"):
            healing = _import_and_heal(
                step_path,
                geometry.heal_geometry and not split,
                geometry.heal_tolerance_m / scale,
            )

        body_volumes = [tag for _, tag in gmsh.model.getEntities(3)]
        transform = _apply_alignment_tracked(
            [(3, tag) for tag in body_volumes],
            geometry.resolved_nose_vector(),
            tuple(geometry.reference_origin),
            _pitch_vector(geometry),
        )

        with _timed(notify, "preparing solids (fin deflection, fusing)"):
            turned = _deflect_and_fuse(geometry, transform, healing, notify)

        if split:
            with _timed(notify, "splitting closed faces along the body axis"):
                _split_closed_faces(
                    [tag for _, tag in gmsh.model.getEntities(3)], healing
                )

        def classify_and_size(report_notes: bool):
            """Classify the wall faces and install the sizing fields on them."""
            body_volumes = [tag for _, tag in gmsh.model.getEntities(3)]
            cad_metrics = _measure_geometry(body_volumes)
            metrics = cad_metrics.scaled(scale)

            wall_tags = _wall_surface_tags(body_volumes)
            airframe_tags, candidate_tags, cad_airframe_radius = classify_wall_surfaces(
                wall_tags
            )
            if _is_fin(geometry):
                # A fin on its own is all "fin"; splitting its faces by distance
                # from an axis it does not have would be meaningless.
                airframe_tags, candidate_tags = list(wall_tags), []
            fin_points = [
                np.asarray(to_solver(point), dtype=float) / scale for point in geometry.fin_points
            ]
            fin_groups, appendages, group_notes = select_fin_groups(
                connected_face_groups(candidate_tags), cad_airframe_radius, fin_points
            )
            if report_notes:
                for note in group_notes:
                    notify(note)
                    healing.notes.append(note)
            airframe_tags = sorted(airframe_tags + [tag for group in appendages for tag in group])
            fin_tags = [tag for group in fin_groups for tag in group]
            airframe_radius = cad_airframe_radius * scale
            notify(
                f"classified {len(airframe_tags)} airframe faces and {len(fin_groups)} "
                f"fins of {len(fin_tags)} faces (airframe radius "
                f"{airframe_radius * 1000:.1f} mm)"
            )

            # Sizing fields live in the model's coordinates, so they are built
            # from the unscaled measurements.
            _apply_sizing_fields(
                airframe_tags, fin_tags, cad_metrics, request, size_scale,
                # Not on a rocket with legs: its surface barely meshes as it
                # is, and finer rims made it fail or run for ever.
                fin_groups=[] if len(wall_tags) > MAX_FACES_FOR_RIMS else fin_groups,
            )
            return (
                body_volumes, cad_metrics, metrics, wall_tags, airframe_tags,
                fin_groups, fin_tags, cad_airframe_radius, airframe_radius,
            )

        (
            body_volumes, cad_metrics, metrics, wall_tags, airframe_tags,
            fin_groups, fin_tags, cad_airframe_radius, airframe_radius,
        ) = classify_and_size(report_notes=True)

        with _timed(notify, "generating surface mesh"):
            healed = _generate_surface_mesh(wall_tags, healing, notify, split)

        if healed:
            # Healing a face rebuilds it, and OpenCASCADE hands the rebuilt
            # faces new tags: every tag collected above -- the wall list, the
            # fin groups, the faces the sizing fields measure from -- may now
            # name a face that no longer exists ("Surface 4863 does not
            # exist"). Collect them again from the healed model, rebuild the
            # sizing fields on the new faces and mesh once more, so the
            # markers and the sizes follow the healed geometry.
            previous = set(wall_tags)
            for field in gmsh.model.mesh.field.list():
                gmsh.model.mesh.field.remove(field)
            (
                body_volumes, cad_metrics, metrics, wall_tags, airframe_tags,
                fin_groups, fin_tags, cad_airframe_radius, airframe_radius,
            ) = classify_and_size(report_notes=False)
            rebuilt = [tag for tag in wall_tags if tag not in previous]
            for tag in rebuilt:
                gmsh.model.mesh.setAlgorithm(2, tag, 1)
            with _timed(notify, "re-meshing after healing (face tags changed)"):
                gmsh.model.mesh.clear()
                try:
                    gmsh.model.mesh.generate(2)
                except Exception as error:
                    raise MeshPipelineError(
                        "surface meshing failed again after healing "
                        f"{len(rebuilt)} rebuilt face(s): {error}"
                    ) from error

        points, _, per_surface = extract_triangulation(wall_tags)

        def triangles_of(tags: list[int]) -> np.ndarray:
            blocks = [per_surface[tag] for tag in tags if tag in per_surface]
            return np.concatenate(blocks) if blocks else np.empty((0, 3), dtype=np.int64)

        # Body first, then one block per fin: the markers are cut from this
        # array by count alone, so the order is the tagging. Concatenating in
        # CAD face order -- body and fin faces interleaved -- once put
        # thousands of body triangles in the fin marker.
        mixed_tags = [
            tag
            for tag in airframe_tags
            if _is_mixed_body_face(gmsh.model.getBoundingBox(2, tag), cad_airframe_radius)
        ] if fin_groups else []
        body_triangles = triangles_of([tag for tag in airframe_tags if tag not in mixed_tags])
        fin_blocks = [triangles_of(group) for group in fin_groups]
        mixed_body, fin_blocks = _hand_fin_ends_to_fins(
            points, triangles_of(mixed_tags), fin_blocks, cad_airframe_radius
        )
        if len(mixed_body):
            body_triangles = np.concatenate([body_triangles, mixed_body])
        all_points_m = points * scale
        layout = []
        for block in fin_blocks:
            centroid, area = surface_centroid(all_points_m, block)
            layout.append((fin_azimuth_deg(centroid), centroid, area, block))
        layout.sort(key=lambda item: item[0])

        fin_markers = []
        for index, (azimuth, centroid, area, block) in enumerate(layout, start=1):
            fin_markers.append(
                FinMarkerInfo(
                    name=fin_marker_name(index),
                    azimuth_deg=azimuth,
                    centroid_rocket_m=to_rocket(centroid),
                    area_m2=area,
                    triangle_count=len(block),
                    deflection_deg=_deflection_of(centroid, turned),
                )
            )

        ordered = [body_triangles] + [item[3] for item in layout]
        all_triangles = np.concatenate([block for block in ordered if len(block)]) if any(
            len(block) for block in ordered
        ) else np.empty((0, 3), dtype=np.int64)
        if all_triangles.size == 0:
            raise MeshPipelineError("surface meshing produced no wall triangles")
        notify(f"surface mesh has {len(all_triangles)} wall triangles")

        wall_points, wall_triangles, _ = compact_triangulation(points, all_triangles)
        # Everything from here on is metres: prism heights come from y+, the
        # farfield from the reference length, and the solver reads SI.
        if scale != 1.0:
            wall_points = wall_points * scale

        counts = [len(body_triangles)] + [info.triangle_count for info in fin_markers]
        wall_points, wall_triangles, counts, closed = close_wall_cracks(
            wall_points, wall_triangles, counts, metrics.reference_diameter_m
        )
        if closed:
            notify(closed)
            healing.notes.append(closed)
        for info, count in zip(fin_markers, counts[1:]):
            info.triangle_count = count
        body_count = counts[0]

        marker_counts = [(MARKER_WALL_ROCKET, body_count)] + [
            (info.name, info.triangle_count) for info in fin_markers
        ]
        fin_triangle_count = sum(info.triangle_count for info in fin_markers)

    return SurfaceStage(
        wall_points=wall_points,
        wall_triangles=wall_triangles,
        airframe_triangle_count=body_count,
        fin_triangle_count=fin_triangle_count,
        metrics=metrics,
        airframe_radius=airframe_radius,
        healing=healing,
        marker_counts=marker_counts,
        fin_markers=fin_markers,
    )


def _is_mixed_body_face(box, airframe_radius: float) -> bool:
    """A face wrapping the axis that also reaches out to the fin tips."""
    reach = max(abs(v) for v in (box[1], box[2], box[4], box[5]))
    return _bbox_wraps_axis(box, airframe_radius) and (
        reach > DEFAULT_FIN_RADIUS_RATIO * airframe_radius
    )


def _hand_fin_ends_to_fins(
    points: np.ndarray,
    body_triangles: np.ndarray,
    fin_blocks: list[np.ndarray],
    airframe_radius: float,
) -> tuple[np.ndarray, list[np.ndarray]]:
    """Give the fin-tip part of a body face back to the fins.

    A fin whose trailing edge is flush with the base has its aft face united
    with the base disk into one OpenCASCADE face, which wraps the axis and so
    is classified as body. Its triangles beyond the tube radius are fin
    surface, though: each goes to the fin at the same azimuth, so no fin
    surface ends up in the body marker and no base drag in a fin's.
    """
    if not fin_blocks or not len(body_triangles):
        return body_triangles, fin_blocks
    centres = points[body_triangles].mean(axis=1)
    radius = np.hypot(centres[:, 1], centres[:, 2])
    outside = radius > 1.02 * airframe_radius
    if not np.any(outside):
        return body_triangles, fin_blocks
    fin_angles = []
    for block in fin_blocks:
        centre = points[block].reshape(-1, 3).mean(axis=0)
        fin_angles.append(math.atan2(centre[1], centre[2]))
    angles = np.arctan2(centres[outside, 1], centres[outside, 2])
    gaps = np.abs(
        (angles[:, None] - np.asarray(fin_angles)[None, :] + np.pi) % (2.0 * np.pi) - np.pi
    )
    owner = np.argmin(gaps, axis=1)
    moved = body_triangles[outside]
    fin_blocks = [
        np.concatenate([block, moved[owner == index]]) if np.any(owner == index) else block
        for index, block in enumerate(fin_blocks)
    ]
    return body_triangles[~outside], fin_blocks


def _deflection_of(centroid_solver: np.ndarray, turned: list[DeflectedFin]) -> float:
    """The deflection of the turned fin whose hinge passes nearest a centroid."""
    azimuth = fin_azimuth_deg(centroid_solver)
    for fin in turned:
        radial = fin.direction if np.hypot(fin.direction[1], fin.direction[2]) > 0.5 else fin.point
        gap = abs((fin_azimuth_deg(radial) - azimuth + 180.0) % 360.0 - 180.0)
        if gap < 30.0:
            return fin.angle_deg
    return 0.0


def _generate_surface_mesh(
    wall_tags: list[int], report: HealingReport, notify: callable, split: bool
) -> bool:
    """Surface-mesh the model, repairing only the faces that refuse.

    A failure is first narrowed down to the faces that cause it by meshing
    the faces one at a time. Those -- and only those -- are retried with the
    MeshAdapt algorithm, which parametrises a periodic face differently from
    the default and often meshes what the default rejects; and, once the
    body has been split already, with OpenCASCADE healing of just that face.
    A failure that survives all that is reported with the face's tag and
    type rather than as Gmsh's bare message.

    Returns True when faces were healed: healing rebuilds them under new
    tags, so the caller must collect its face tags again.
    """
    try:
        gmsh.model.mesh.generate(2)
        return False
    except Exception as error:
        first_error = error
    failing = _failing_faces(wall_tags)
    if not failing:
        raise first_error
    notify(
        f"{len(failing)} face(s) would not mesh ("
        + ", ".join(f"{tag}: {gmsh.model.getType(2, tag)}" for tag in failing[:6])
        + ") -- retrying them with the MeshAdapt algorithm"
    )
    for tag in failing:
        gmsh.model.mesh.setAlgorithm(2, tag, 1)
    gmsh.model.mesh.clear()
    try:
        gmsh.model.mesh.generate(2)
        report.notes.append(
            f"{len(failing)} face(s) were meshed with MeshAdapt after the "
            "default algorithm failed on them"
        )
        return False
    except Exception:
        pass
    if not split:
        # The caller splits the body along its axes and tries again; that
        # cures most of these and must get its chance first.
        raise first_error
    try:
        gmsh.model.occ.healShapes(
            dimTags=[(2, tag) for tag in failing],
            tolerance=gmsh.option.getNumber("Geometry.Tolerance"),
            fixDegenerated=True,
            fixSmallEdges=True,
            fixSmallFaces=True,
            sewFaces=False,
        )
        gmsh.model.occ.synchronize()
        gmsh.model.mesh.clear()
        gmsh.model.mesh.generate(2)
        report.notes.append(f"{len(failing)} face(s) healed individually before meshing")
        return True
    except Exception:
        pass
    raise MeshPipelineError(
        "surface meshing failed on "
        + ", ".join(f"face {tag} ({gmsh.model.getType(2, tag)})" for tag in failing[:6])
        + f" even after splitting closed faces, MeshAdapt and healing: {first_error}"
    ) from first_error


def _failing_faces(face_tags: list[int]) -> list[int]:
    """The faces that fail to mesh on their own."""
    failing = []
    everything = gmsh.model.getEntities()
    try:
        gmsh.option.setNumber("Mesh.MeshOnlyVisible", 1)
        for tag in face_tags:
            gmsh.model.mesh.clear()
            gmsh.model.setVisibility(everything, 0)
            gmsh.model.setVisibility([(2, tag)], 1, recursive=True)
            try:
                gmsh.model.mesh.generate(2)
            except Exception:
                failing.append(tag)
    finally:
        gmsh.option.setNumber("Mesh.MeshOnlyVisible", 0)
        gmsh.model.setVisibility(everything, 1)
        gmsh.model.mesh.clear()
    return failing


def _mesh_once(
    request: MeshRequest,
    size_scale: float,
    notify: callable,
    split: bool = False,
    optimise_band: tuple[int, int] | None = None,
) -> dict:
    """Run one complete meshing attempt at a given characteristic size.

    ``split`` says the caller already knows this body has a face that closes
    on itself, so the attempt goes straight to the split form. Discovering
    that costs a failed surface mesh, and the targeting loop runs this
    several times; there is no reason to pay for the same discovery twice.
    """
    try:
        stage = _build_surface_mesh(request, size_scale, notify, split=split)
    except Exception as error:
        # A body that fails *after* splitting has a different problem, and
        # retrying the same thing would only waste more of the operator's
        # afternoon.
        if split or not _is_closed_face_failure(error):
            raise
        notify(
            "a face of this body closes on itself, which Gmsh cannot mesh "
            f"directly ({error}) — meshing it split along its axis instead"
        )
        stage = _build_surface_mesh(request, size_scale, notify, split=True)
        split = True

    metrics = stage.metrics
    first_height = _first_layer_height(request, metrics)
    healing = stage.healing
    airframe_radius = stage.airframe_radius
    airframe_triangle_count = stage.airframe_triangle_count
    fin_triangle_count = stage.fin_triangle_count

    layers = request.mesh.boundary_layers
    while True:
        with _timed(
            notify,
            f"extruding {layers} prism layers from "
            f"{len(stage.wall_triangles)} wall triangles",
        ):
            prisms = _extrude(
                request,
                stage.wall_points,
                stage.wall_triangles,
                first_height,
                notify,
                layers=layers,
            )
        # The prism shell is handed to a fresh session for the tet region, so
        # the farfield is meshed against the outer layer rather than the body.
        try:
            tet_points, tets, farfield_triangles, shell_indices = _mesh_farfield(
                request, metrics, prisms, notify, size_scale,
                optimise_band=optimise_band,
            )
            break
        except MeshPipelineError as error:
            # The extrusion already refuses to fold its front over itself,
            # so this should not happen; if a corner still defeats it, a
            # thinner stack is a far better answer than no mesh at all.
            # Tetgen words a wall that crosses itself in more than one way
            # ("overlapping facets", "could not recover boundary mesh"), so
            # the wall is checked whatever the message.
            crossing = _wall_crossing_summary(stage.wall_points, stage.wall_triangles)
            if crossing:
                # The wall itself crosses itself, so the shell built on it
                # will too however thin the stack: fewer layers only spends
                # more minutes failing the same way.
                raise MeshPipelineError(
                    f"{error}. The body surface itself crosses itself {crossing}; "
                    "this is a geometry problem (a part lying on the body with a "
                    "sliver gap or a tangential contact), so fewer prism layers "
                    "cannot fix it. Sink the part a few millimetres into the body "
                    "or lift it clear of it."
                ) from error
            if not _is_shell_intersection(error) or layers <= _MIN_FALLBACK_LAYERS:
                raise
            layers -= 1
            notify(
                f"the prism shell crosses itself ({error}) — retrying with "
                f"{layers} layers"
            )

    mesh, (min_quality, poor_prisms) = _assemble(
        prisms=prisms,
        tet_points=tet_points,
        tets=tets,
        farfield_triangles=farfield_triangles,
        shell_indices=shell_indices,
        airframe_triangle_count=airframe_triangle_count,
        fin_triangle_count=fin_triangle_count,
        marker_counts=stage.marker_counts or None,
    )

    return {
        "mesh": mesh,
        "cell_count": mesh.cell_count,
        "metrics": metrics,
        "prisms": prisms,
        "healing": healing,
        "first_height": first_height,
        "airframe_diameter": 2.0 * airframe_radius,
        "min_quality": min_quality,
        "poor_prisms": poor_prisms,
        "split": split,
        "fin_markers": list(stage.fin_markers),
        "prism_warnings": list(prisms.warnings),
    }


def _first_layer_height(request: MeshRequest, metrics: GeometryMetrics) -> float:
    """First prism height for the requested y+ at the sizing condition."""
    if request.sizing_flow is not None:
        state = request.sizing_flow.atmosphere()
        speed = request.sizing_flow.speed_ms()
    else:
        # Conservative default: sonic at sea level sits at the thin end of the
        # supported envelope, so the resulting spacing is valid across it.
        state = isa_state(0.0)
        speed = state.speed_of_sound_ms
    return first_cell_height(
        state, speed, metrics.reference_length_m, request.mesh.target_yplus
    )


# Tetgen's wording when the surface handed to it crosses itself.
_SHELL_INTERSECTION_FAILURES = ("intersect", "plc error", "overlapping facets")

# Fewest prism layers the farfield fallback will go down to.
_MIN_FALLBACK_LAYERS = 3


def _is_shell_intersection(error: Exception) -> bool:
    """True when the tet mesher rejected a self-intersecting prism shell."""
    text = str(error).lower()
    return any(phrase in text for phrase in _SHELL_INTERSECTION_FAILURES)


def _wall_crossing_summary(points: np.ndarray, triangles: np.ndarray) -> str:
    """Where the wall triangulation crosses itself, or "" when it does not.

    Reported as distances from the nose (solver x) and azimuths, grouped in
    10 mm bands, so the operator can find the offending part in CAD.
    """
    crossing = front_self_intersections(points, triangles)
    if not len(crossing):
        return ""
    centres = points[triangles[crossing]].mean(axis=1)
    bands: dict[int, list[float]] = {}
    for centre in centres:
        band = int(round(centre[0] * 100.0))
        bands.setdefault(band, []).append(
            math.degrees(math.atan2(centre[1], centre[2])) % 360.0
        )
    busiest = sorted(bands.items(), key=lambda item: -len(item[1]))[:5]
    places = ", ".join(
        f"{band * 10} mm from the nose ({len(angles)} triangles)"
        for band, angles in sorted(busiest)
    )
    return f"at {len(crossing)} triangles, mostly {places}"


def _extrude(
    request: MeshRequest,
    wall_points: np.ndarray,
    wall_triangles: np.ndarray,
    first_height: float,
    notify: callable | None = None,
    layers: int | None = None,
) -> PrismLayerResult:
    """Extrude the boundary layer, tolerating CAD defects on a second pass."""
    arguments = {
        "first_height": first_height,
        "layers": layers if layers is not None else request.mesh.boundary_layers,
        "growth_rate": request.mesh.boundary_layer_growth,
        "notify": notify,
    }
    try:
        return extrude_prism_layers(wall_points, wall_triangles, **arguments)
    except PrismExtrusionError as error:
        if "not a closed manifold" not in str(error):
            raise MeshPipelineError(str(error)) from error
        # Sharp tips make Gmsh emit non-manifold edges. Freezing that handful
        # of vertices costs a locally thinner stack and nothing else.
        try:
            return extrude_prism_layers(
                wall_points, wall_triangles, tolerate_defects=True, **arguments
            )
        except PrismExtrusionError as second:
            raise MeshPipelineError(
                f"boundary-layer extrusion failed: {second}"
            ) from second


def _mesh_farfield(
    request: MeshRequest,
    metrics: GeometryMetrics,
    prisms: PrismLayerResult,
    notify: callable,
    size_scale: float = 1.0,
    optimise_band: tuple[int, int] | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Tetrahedralise between the prism outer shell and the farfield.

    ``optimise_band``: when given, the Netgen pass is skipped if the cell
    count already misses this band -- the targeting loop will discard the
    attempt, and the optimiser is the slowest single step of a mesh.
    """
    offset = prisms.layers_built * prisms.wall_node_count
    shell_points = prisms.points[offset:]
    shell_triangles = prisms.outer_triangles - offset

    with gmsh_session("aerothermal_farfield", threads=0):
        _, farfield_surfaces = _build_farfield(request, metrics)

        nominal = metrics.reference_diameter_m / 4.0
        gmsh.option.setNumber("Mesh.MeshSizeMin", nominal)
        gmsh.option.setNumber(
            "Mesh.MeshSizeMax", nominal * request.mesh.farfield_size_multiplier
        )
        with _timed(notify, "meshing the farfield boundary"):
            gmsh.model.mesh.generate(2)

        # Insert the prism shell as a discrete surface with an explicit tag.
        gmsh.model.addDiscreteEntity(2, _SHELL_SURFACE_TAG)
        existing = gmsh.model.mesh.getNodes()[0]
        base_tag = int(max(existing)) + 1 if len(existing) else 1
        shell_tags = np.arange(base_tag, base_tag + len(shell_points))
        gmsh.model.mesh.addNodes(
            2, _SHELL_SURFACE_TAG, shell_tags, shell_points.ravel()
        )
        gmsh.model.mesh.addElementsByType(
            _SHELL_SURFACE_TAG, 2, [], shell_tags[shell_triangles.ravel()]
        )

        loop = gmsh.model.geo.addSurfaceLoop(
            farfield_surfaces + [_SHELL_SURFACE_TAG]
        )
        gmsh.model.geo.addVolume([loop])
        gmsh.model.geo.synchronize()
        _grow_with_distance_from_body(
            nominal * size_scale,
            nominal * request.mesh.farfield_size_multiplier,
            FARFIELD_GROWTH_RATE.get(request.mesh.resolution.value, 0.09),
        )

        try:
            with _timed(notify, "generating tetrahedral farfield mesh"):
                gmsh.model.mesh.generate(3)
        except MeshPipelineError:  # pragma: no cover - re-raised below
            raise
        except Exception as error:
            raise MeshPipelineError(
                f"farfield tetrahedralisation failed: {error}"
            ) from error

        optimise = request.mesh.optimize_netgen
        if optimise and optimise_band is not None:
            element_types, element_tags, _ = gmsh.model.mesh.getElements(3)
            tet_count = sum(
                len(tags) for kind, tags in zip(element_types, element_tags) if kind == _GMSH_TETRA
            )
            estimate = tet_count + prisms.wedge_count
            if not optimise_band[0] <= estimate <= optimise_band[1]:
                optimise = False
                notify(
                    f"about {estimate} cells, outside the target band: skipping "
                    "the optimiser for this attempt"
                )
        if optimise:
            try:
                with _timed(notify, "optimising the tetrahedra"):
                    gmsh.model.mesh.optimize("Netgen")
            except Exception:  # pragma: no cover - optimiser is optional
                pass

        node_tags, coordinates, _ = gmsh.model.mesh.getNodes()
        tet_points = np.array(coordinates, dtype=float).reshape(-1, 3)
        index_of = {int(tag): index for index, tag in enumerate(node_tags)}

        tets = _tetrahedra(index_of)
        farfield_triangles = np.concatenate(
            [
                _surface_elements(tag, index_of)
                for tag in farfield_surfaces
            ]
        ) if farfield_surfaces else np.empty((0, 3), dtype=np.int64)

        shell_indices = np.array(
            [index_of[int(tag)] for tag in shell_tags], dtype=np.int64
        )

    return tet_points, tets, farfield_triangles, shell_indices


# How fast the tetrahedra may grow with distance from the body: each metre
# away adds this many metres to the cell size. Without any field Gmsh simply
# interpolated between the prism shell and the farfield, and the cells a
# hand's width off a 75 mm rocket's nose were 130-400 mm across -- larger
# than the rocket, and far too coarse to hold a shock wave, which is why a
# Mach 1.3 solution showed none.
#
# Per resolution, so a finer mesh refines the air around the rocket and not
# only its surface. Measured on a 1.3 m finned rocket, coarse lands near
# 350k cells; 0.03 would be 1.8 million.
FARFIELD_GROWTH_RATE = {"coarse": 0.09, "medium": 0.065, "fine": 0.05}


def _grow_with_distance_from_body(
    near_size: float, far_size: float, growth_rate: float
) -> None:
    """Make the tetrahedron size grow linearly with distance from the body."""
    field = gmsh.model.mesh.field
    distance = field.add("Distance")
    field.setNumbers(distance, "SurfacesList", [_SHELL_SURFACE_TAG])
    growth = field.add("MathEval")
    field.setString(
        growth,
        "F",
        f"Min({far_size:.9g}, {near_size:.9g} + {growth_rate:.9g} * F{distance})",
    )
    field.setAsBackgroundMesh(growth)
    # The field decides; boundary interpolation would otherwise win wherever
    # it is smaller, which is only near the shell anyway.
    gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
    gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)


# Gmsh element type 4 is the 4-node tetrahedron.
_GMSH_TETRA = 4


def _tetrahedra(index_of: dict[int, int]) -> np.ndarray:
    """Collect every tetrahedron in the model, on dense node indices."""
    element_types, _, node_lists = gmsh.model.mesh.getElements(3)
    blocks = []
    for element_type, nodes in zip(element_types, node_lists):
        if element_type != _GMSH_TETRA:
            continue
        blocks.append(
            np.array([index_of[int(n)] for n in nodes], dtype=np.int64).reshape(-1, 4)
        )
    if not blocks:
        return np.empty((0, 4), dtype=np.int64)
    return np.concatenate(blocks)


def _surface_elements(tag: int, index_of: dict[int, int]) -> np.ndarray:
    """Triangles of one surface, remapped onto dense node indices."""
    element_types, _, node_lists = gmsh.model.mesh.getElements(2, tag)
    blocks = []
    for element_type, nodes in zip(element_types, node_lists):
        if element_type != 2:
            continue
        blocks.append(
            np.array([index_of[int(n)] for n in nodes], dtype=np.int64).reshape(-1, 3)
        )
    if not blocks:
        return np.empty((0, 3), dtype=np.int64)
    return np.concatenate(blocks)


def _assemble(
    prisms: PrismLayerResult,
    tet_points: np.ndarray,
    tets: np.ndarray,
    farfield_triangles: np.ndarray,
    shell_indices: np.ndarray,
    airframe_triangle_count: int,
    fin_triangle_count: int,
    marker_counts: list[tuple[str, int]] | None = None,
) -> tuple[SU2Mesh, float]:
    """Stitch prisms and tetrahedra into one tagged SU2 mesh.

    ``marker_counts`` names the consecutive blocks of wall triangles -- the
    body, then each fin. Without it the legacy split into WALL_ROCKET and a
    single WALL_FINS is written.
    """
    merged_points, mappings = merge_nodes([prisms.points, tet_points])
    prism_map, tet_map = mappings

    mesh = SU2Mesh(points=merged_points)
    # VTK and SU2 want the base triangle wound so its normal points away
    # from the top one. The extruder winds it towards the top (its volume
    # and quality checks rely on that), so the order is flipped here, where
    # the mesh is written. Unflipped, SU2 re-oriented every prism on every
    # run -- and a handful that genuinely were inverted could not be told
    # from the rest in its report.
    wedges, pyramids, collapsed_tets = split_collapsed_wedges(
        merged_points, prism_map[prisms.wedges]
    )
    mesh.add_volume(VTK_WEDGE, wedges[:, [0, 2, 1, 3, 5, 4]])
    if pyramids.size:
        mesh.add_volume(VTK_PYRAMID, pyramids)
    if tets.size or collapsed_tets.size:
        mesh.add_volume(
            VTK_TETRA, np.concatenate([tet_map[tets].reshape(-1, 4), collapsed_tets])
        )

    # Wall markers come from the original wall triangulation, which occupies
    # the first node block of the prism stack.
    wall = prism_map[prisms.wall_triangles]
    if marker_counts and sum(count for _, count in marker_counts) == len(wall):
        offset = 0
        for name, count in marker_counts:
            if count:
                mesh.add_marker(name, VTK_TRIANGLE, wall[offset : offset + count])
            offset += count
    elif fin_triangle_count and airframe_triangle_count:
        mesh.add_marker(MARKER_WALL_ROCKET, VTK_TRIANGLE, wall[:airframe_triangle_count])
        mesh.add_marker(MARKER_WALL_FINS, VTK_TRIANGLE, wall[airframe_triangle_count:])
    else:
        mesh.add_marker(MARKER_WALL_ROCKET, VTK_TRIANGLE, wall)

    if farfield_triangles.size:
        # Wound to face out of the domain, as SU2 expects; Gmsh's own
        # orientation of the envelope was the other way round.
        mesh.add_marker(
            MARKER_FARFIELD, VTK_TRIANGLE, tet_map[farfield_triangles][:, ::-1]
        )

    # Quality is measured on the merged numbering the wedges were built in,
    # before orphan nodes are dropped and the mesh renumbered.
    quality = prism_quality(merged_points, wedges)
    removed_nodes, removed_faces = mesh.drop_unused_nodes()
    if removed_nodes or removed_faces:
        prisms.warnings.append(
            f"dropped {removed_nodes} nodes and {removed_faces} wall faces no "
            "cell touches (pockets sealed off by the boundary layers)"
        )
    mesh.validate()
    return mesh, quality


def _tet_volumes(points: np.ndarray, tets: np.ndarray) -> np.ndarray:
    """Signed volumes; positive when the first three nodes face the fourth."""
    a, b, c, d = (points[tets[:, k]] for k in range(4))
    return np.einsum("ij,ij->i", np.cross(b - a, c - a), d - a) / 6.0


def split_collapsed_wedges(
    points: np.ndarray, wedges: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Write prisms that lost a column as the pyramid or tet they really are.

    Where the extrusion holds a vertex still -- two walls too close, or a
    front that would fold over itself in a fin root -- that column of the
    prism has zero height, and once coincident nodes are merged the prism
    names the same node twice. SU2 reports each one as a distorted element
    whose orientation it cannot check. With one column gone the cell is a
    pyramid on the quadrilateral side face; with two, a tetrahedron.

    ``wedges`` are in the extruder's order (base, then top, the base wound
    towards the top). Returns the intact prisms in that same order, and the
    pyramids and tetrahedra in VTK order, oriented to positive volume.
    """
    collapsed = wedges[:, :3] == wedges[:, 3:]
    count = collapsed.sum(axis=1)
    intact = wedges[count == 0]

    pyramids = []
    for k in range(3):
        rows = wedges[(count == 1) & collapsed[:, k]]
        if not len(rows):
            continue
        i, j = (k + 1) % 3, (k + 2) % 3
        pyramids.append(
            np.column_stack([rows[:, i], rows[:, j], rows[:, 3 + j], rows[:, 3 + i], rows[:, k]])
        )
    pyramids = (
        np.concatenate(pyramids) if pyramids else np.empty((0, 5), dtype=wedges.dtype)
    )
    if len(pyramids):
        # Split into two tets sharing the apex to read the sign of the volume;
        # a quad wound the wrong way round is simply reversed.
        volume = _tet_volumes(points, pyramids[:, [0, 1, 2, 4]]) + _tet_volumes(
            points, pyramids[:, [0, 2, 3, 4]]
        )
        backwards = volume < 0.0
        pyramids[backwards] = pyramids[backwards][:, [0, 3, 2, 1, 4]]

    rows = wedges[count == 2]
    standing = np.argmin(collapsed[count == 2], axis=1)
    tets = np.column_stack([rows[:, 0], rows[:, 1], rows[:, 2], rows[np.arange(len(rows)), 3 + standing]])
    tets = tets.reshape(-1, 4)
    if len(tets):
        backwards = _tet_volumes(points, tets) < 0.0
        tets[backwards] = tets[backwards][:, [0, 2, 1, 3]]
    return intact, pyramids, tets


# Prisms below this normalised volume are counted as poor in the report.
POOR_PRISM_QUALITY = 0.3


def prism_quality(points: np.ndarray, wedges: np.ndarray) -> tuple[float, int]:
    """The worst prism quality, and how many prisms are poor.

    The minimum alone reads as a verdict on the whole mesh, and it is not:
    one concave corner -- a nozzle meeting a flat base, a fin root -- squeezes
    a handful of prisms whatever the rest of the mesh looks like. A 400k-cell
    mesh was thrown away over a minimum of 0.22 set by fourteen prisms in one
    such corner.
    """
    if wedges.size == 0:
        return 0.0, 0
    from backend.prism_layers import _wedge_volumes, triangle_normals_and_areas

    volumes = _wedge_volumes(points, wedges)
    _, areas = triangle_normals_and_areas(points, wedges[:, :3])
    heights = np.linalg.norm(points[wedges[:, 3]] - points[wedges[:, 0]], axis=1)
    ideal = areas * heights
    valid = ideal > 0.0
    if not np.any(valid):
        return 0.0, 0
    ratios = volumes[valid] / ideal[valid]
    return float(np.min(ratios)), int(np.count_nonzero(ratios < POOR_PRISM_QUALITY))

