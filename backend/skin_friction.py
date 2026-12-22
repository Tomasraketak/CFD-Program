"""Turbulent skin friction from a flat-plate law on the solved pressure field.

Below Mach 0.3 the pressure comes from the flow solver and the friction from
here. The mesh puts its first node at y+ 30-60, where the wall shear cannot be
read off the velocity gradient, so something has to model it. SU2's wall
functions did, and they broke the answer: at the blunt edges of fins and at a
sharp boattail their wall stress is applied along directions it was never
derived for, the momentum has nowhere to go but into pressure, and leading
edges came out at two to six times the dynamic pressure (one is the most
there can be). The same rocket went from C_d 0.55 to 1.7 by switching them on,
while the friction itself was still a third of what a flat plate has.

The law is the textbook component build-up: Schlichting's smooth turbulent
plate, driven by the local dynamic pressure outside the boundary layer, which
is known from the solved pressure through Bernoulli. It assumes a boundary
layer that is turbulent from the leading edge and a smooth surface, and leaves
out steep aft-facing faces, where the flow is separated.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from backend.su2_mesh import read_su2_mesh
from backend.su2_parser import parse_surface_csv

# Aft-facing slope from which the flow is taken as separated, and the
# friction as nil: a boattail of about 20 degrees.
SEPARATED_SLOPE = math.sin(math.radians(20.0))

# Below this the plate law runs away; the nose tip and a leading edge are a
# few square millimetres, so the exact floor does not matter.
MIN_REYNOLDS = 1.0e4

# Strips across a fin's span in which its leading edge is located.
SPAN_STRIPS = 12


def plate_friction_coefficient(reynolds: np.ndarray) -> np.ndarray:
    """Local friction coefficient of a smooth turbulent plate (Schlichting)."""
    reynolds = np.maximum(np.asarray(reynolds, dtype=float), MIN_REYNOLDS)
    return (2.0 * np.log10(reynolds) - 0.65) ** -2.3


def _run_length(centres: np.ndarray, is_fin: bool) -> np.ndarray:
    """Distance the boundary layer has grown over, per face, along +X."""
    x = centres[:, 0]
    if not is_fin:
        return x - x.min()
    radius = np.hypot(centres[:, 1], centres[:, 2])
    span = max(float(np.ptp(radius)), 1.0e-12)
    strip = np.minimum(
        ((radius - radius.min()) / span * SPAN_STRIPS).astype(int), SPAN_STRIPS - 1
    )
    leading = np.full(SPAN_STRIPS, np.inf)
    np.minimum.at(leading, strip, x)
    return x - leading[strip]


def friction_coefficients(
    mesh_path: Path | str,
    surface_csv: Path | str,
    *,
    direction: np.ndarray,
    speed_ms: float,
    density_kg_m3: float,
    kinematic_viscosity_m2_s: float,
    reference_area_m2: float,
    reference_length_m: float,
    moment_origin: np.ndarray,
) -> dict[str, dict[str, float]]:
    """Friction force and moment coefficients of every wall marker.

    ``direction`` is the unit vector the freestream moves along, in the solver
    frame. Pressures in ``surface_csv`` are gauge, as the incompressible
    solver writes them. Returns ``cfx`` ... ``cmz`` per marker, normalised
    like SU2's.

    Raises
    ------
    ValueError
        If the surface solution does not belong to the mesh.
    """
    mesh = read_su2_mesh(mesh_path)
    surface = parse_surface_csv(surface_csv)
    if not {"pointid", "x", "y", "z", "pressure"} <= surface.keys():
        raise ValueError("the surface solution has no point numbers or pressure")
    nodes = surface["pointid"].astype(np.int64)
    if not nodes.size or nodes.min() < 0 or nodes.max() >= mesh.node_count:
        raise ValueError("the surface solution is not from this mesh")
    written = np.column_stack([surface["x"], surface["y"], surface["z"]])
    if not np.allclose(mesh.points[nodes], written, atol=1.0e-5 * reference_length_m):
        raise ValueError("the surface solution is not from this mesh")
    pressure = np.full(mesh.node_count, np.nan)
    pressure[nodes] = surface["pressure"]

    direction = np.asarray(direction, dtype=float)
    direction = direction / np.linalg.norm(direction)
    freestream_q = 0.5 * density_kg_m3 * speed_ms**2

    faces: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    enclosed = 0.0
    for name, blocks in mesh.markers.items():
        if not name.upper().startswith("WALL"):
            continue
        triangles = np.concatenate(
            [block.connectivity[:, [0, k, k + 1]]
             for block in blocks for k in range(1, block.connectivity.shape[1] - 1)]
        )
        corners = mesh.points[triangles]
        area = 0.5 * np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
        centres = corners.mean(axis=1)
        enclosed += float(np.sum(area * centres))
        faces[name] = (area, centres, pressure[triangles].mean(axis=1))
    # The walls close on themselves, so the sign of the volume they enclose
    # says which way the triangles are wound.
    outward = 1.0 if enclosed >= 0.0 else -1.0

    scale = freestream_q * reference_area_m2
    result: dict[str, dict[str, float]] = {}
    for name, (vector, centres, local_pressure) in faces.items():
        size = np.linalg.norm(vector, axis=1)
        normal = outward * vector / np.maximum(size, 1.0e-300)[:, None]
        slope = normal @ direction
        tangent = direction - slope[:, None] * normal
        edge_q = np.clip(freestream_q - local_pressure, 0.0, 3.0 * freestream_q)
        edge_speed = np.sqrt(2.0 * edge_q / density_kg_m3)
        reynolds = (
            edge_speed
            * _run_length(centres, name.upper().startswith("WALL_FIN"))
            / kinematic_viscosity_m2_s
        )
        stress = plate_friction_coefficient(reynolds) * edge_q
        stress[(slope > SEPARATED_SLOPE) | ~np.isfinite(stress)] = 0.0
        force = (stress * size)[:, None] * tangent
        moment = np.cross(centres - np.asarray(moment_origin, dtype=float), force)
        total, turning = force.sum(axis=0) / scale, moment.sum(axis=0) / scale
        result[name] = {
            **{f"cf{axis}": float(v) for axis, v in zip("xyz", total)},
            **{f"cm{axis}": float(v / reference_length_m) for axis, v in zip("xyz", turning)},
        }
    return result
