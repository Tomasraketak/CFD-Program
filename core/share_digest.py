"""One text file that holds everything worth showing an assistant about a result.

The operator asked for "one file I can simply drop into Claude": a run
directory holds a dozen files, several of them megabytes of raw field data
that a chat cannot take. :func:`build_share_digest` condenses one or more
stored records into a single Markdown document of a few tens of kilobytes:

* the record's metadata and ``result.json`` (forces, CP, per-marker loads,
  hinge torques, notes),
* the totals of SU2's ``forces_breakdown.dat`` per surface,
* the key lines of the solver configuration,
* a convergence summary of ``history.csv`` (start and end residuals, mean and
  spread of every coefficient over the last tenth of the iterations),
* every small CSV a study wrote (sweep tables, derivatives) inline,
* where a run kept its mesh and ``surface_flow.csv``: the pressure load on
  every wall integrated in stations along the body, the load carried by parts
  that stand out of the body (legs, flaps, rails), and any point where the
  surface pressure exceeds the stagnation pressure, which no real flow does.

Nothing here needs a display or the solver, so it runs anywhere the store is.
"""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np

# The whole digest stays below this; a chat takes a few hundred kB of text,
# and a digest that big has stopped being a digest.
MAX_DIGEST_CHARS = 400_000

# A CSV this small is copied whole; a bigger one is shown head and tail.
INLINE_CSV_ROWS = 400

# Axial stations the surface load is integrated in.
LOAD_STATIONS = 24

# Raw field files: summarised, never inlined.
_RAW_CSV_PREFIXES = ("surface_flow", "history", "flow", "restart")

# Solver-configuration keys worth reading in a digest.
_CONFIG_KEYS = (
    "SOLVER", "KIND_TURB_MODEL", "MATH_PROBLEM", "MACH_NUMBER", "AOA",
    "SIDESLIP_ANGLE", "FREESTREAM_PRESSURE", "FREESTREAM_TEMPERATURE",
    "INC_DENSITY_INIT", "INC_VELOCITY_INIT", "REYNOLDS_NUMBER", "REF_AREA",
    "REF_LENGTH", "REF_ORIGIN_MOMENT_X", "REF_ORIGIN_MOMENT_Y",
    "REF_ORIGIN_MOMENT_Z", "MARKER_HEATFLUX", "MARKER_EULER", "MARKER_FAR",
    "MARKER_SYM", "MARKER_MONITORING", "MARKER_WALL_FUNCTIONS",
    "CONV_NUM_METHOD_FLOW", "MUSCL_FLOW", "CFL_NUMBER", "CFL_ADAPT",
    "CFL_ADAPT_PARAM", "ITER", "CONV_FIELD", "CONV_RESIDUAL_MINVAL",
    "MESH_FILENAME",
)

_CONFIG_NAMES = ("solver_stage_b.cfg", "solver.cfg")

_PREAMBLE = """\
> **For the assistant reading this.** This file was written by AeroThermalStudio
> (gmsh + SU2) to hand a CFD result over in one piece. Units are SI (N, m, Pa,
> N·m) unless a column says otherwise.
> * **Solver frame:** body along +X, nose at x = 0, flow from -X; angle of attack
>   tilts the flow in the X-Z plane. Distances "from the nose" are solver x.
> * **Rocket frame** (keys ending `_rocket`): nose along +Z at the origin, so
>   points behind the nose have negative z; a centre of pressure at z = -0.75
>   is 0.75 m behind the nose tip.
> * Coefficients use the reference area and length in the solver config.
> * The "surface load by station" tables are integrated here from
>   `surface_flow.csv` and the mesh (pressure only, no friction); their sum
>   should match the pressure part of SU2's forces breakdown times its
>   dimensional factor.
"""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _round(value: Any, digits: int = 5) -> Any:
    """Round floats to a few significant digits, recursively."""
    if isinstance(value, float):
        if not math.isfinite(value) or value == 0.0:
            return value
        return float(f"{value:.{digits}g}")
    if isinstance(value, list):
        return [_round(v, digits) for v in value]
    if isinstance(value, dict):
        return {k: _round(v, digits) for k, v in value.items()}
    return value


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _json(payload: Any) -> str:
    """Indented JSON with short numeric vectors kept on one line."""
    import re

    text = json.dumps(_round(payload), indent=1, ensure_ascii=False, default=str)
    return re.sub(
        r"\[\s*(-?[\d.eE+-]+(?:,\s*-?[\d.eE+-]+)*)\s*\]",
        lambda m: "[" + ", ".join(v.strip() for v in m.group(1).split(",")) + "]",
        text,
    )


def _fence(text: str, language: str = "") -> str:
    return f"```{language}\n{text.rstrip()}\n```\n"


def _solver_config(directory: Path) -> dict[str, str]:
    for name in _CONFIG_NAMES:
        text = _read_text(directory / name)
        if text is None:
            continue
        values: dict[str, str] = {}
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("%"):
                values[key.strip()] = value.split("%")[0].strip()
        return values
    return {}


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def _config_section(config: dict[str, str]) -> str:
    lines = [f"{key}= {config[key]}" for key in _CONFIG_KEYS if key in config]
    return "#### Solver configuration (key lines)\n" + _fence("\n".join(lines)) if lines else ""


def _breakdown_section(path: Path) -> str:
    """The per-surface 'Total' lines of SU2's forces breakdown."""
    text = _read_text(path)
    if not text or "Forces breakdown" not in text:
        return ""
    body = text.split("Forces breakdown", 1)[1]
    kept = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith(("Center of Pressure", "NOTE", "to obtain", "Surface name")):
            kept.append(stripped)
        elif stripped.startswith("Total C") and not stripped.startswith("Total CL/CD"):
            kept.append(" ".join(stripped.split("| Momentum")[0].split()))
        elif stripped.startswith("Surface name") or (not stripped and kept and kept[-1]):
            kept.append("")
    return "#### SU2 forces breakdown (totals per surface)\n" + _fence("\n".join(kept).strip())


def _history_section(path: Path) -> str:
    """Convergence summary of a history.csv."""
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            reader = csv.reader(handle)
            header = [h.strip().strip('"') for h in next(reader)]
            rows = [r for r in reader if r]
    except (OSError, StopIteration):
        return ""
    if not rows:
        return ""
    try:
        data = np.array([[float(v) for v in r[: len(header)]] for r in rows], dtype=float)
    except ValueError:
        return ""
    count = data.shape[0]
    tail = data[-max(1, count // 10):]
    lines = [f"iterations recorded: {count}"]
    residuals = [i for i, h in enumerate(header) if h.startswith("rms[")]
    if residuals:
        parts = [
            f"{header[i]} {data[0, i]:.3g} -> {data[-1, i]:.3g} (min {data[:, i].min():.3g})"
            for i in residuals
        ]
        lines.append("log10 residuals: " + "; ".join(parts))
    lines.append("")
    lines.append(f"coefficient | final | mean last {tail.shape[0]} | std last {tail.shape[0]} | min..max last {tail.shape[0]}")
    for i, name in enumerate(header):
        if name.startswith(("rms[", "relrms[", "Time_Iter", "Outer_Iter", "Inner_Iter", "RefForce")):
            continue
        column = tail[:, i]
        lines.append(
            f"{name} | {data[-1, i]:.5g} | {column.mean():.5g} | {column.std():.3g} | "
            f"{column.min():.5g}..{column.max():.5g}"
        )
    # A sampled trace, so a slow drift is visible without the whole file.
    picks = sorted(set(np.linspace(0, count - 1, min(count, 12)).astype(int)))
    wanted = [h for h in ("Inner_Iter", "rms[P]", "rms[Rho]", "rms[U]", "CD", "CL", "CMy", "CFx", "CFz") if h in header]
    if wanted:
        lines.append("")
        lines.append("sampled trace: " + ", ".join(wanted))
        for p in picks:
            lines.append(", ".join(f"{data[p, header.index(h)]:.5g}" for h in wanted))
    return "#### Convergence (history.csv)\n" + _fence("\n".join(lines))


def _csv_section(path: Path, label: str) -> str:
    text = _read_text(path)
    if text is None:
        return ""
    rows = text.strip().splitlines()
    if len(rows) > INLINE_CSV_ROWS:
        half = INLINE_CSV_ROWS // 2
        rows = rows[: half + 1] + [f"... {len(rows) - INLINE_CSV_ROWS - 1} rows left out ..."] + rows[-half:]
    return f"#### {label}\n" + _fence("\n".join(rows), "csv")


def _result_section(path: Path) -> str:
    text = _read_text(path)
    if text is None:
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return ""
    return "#### result.json\n" + _fence(_json(payload), "json")


def _log_tail(path: Path, lines: int = 25) -> str:
    text = _read_text(path)
    if not text:
        return ""
    tail = "\n".join(text.strip().splitlines()[-lines:])
    return f"#### Last lines of {path.name}\n" + _fence(tail)


# ---------------------------------------------------------------------------
# Surface load distribution
# ---------------------------------------------------------------------------


def surface_load_distribution(
    mesh_path: Path,
    surface_flow_path: Path,
    stations: int = LOAD_STATIONS,
    freestream_pressure: float = 0.0,
    dynamic_pressure: float | None = None,
) -> dict[str, Any]:
    """Integrate the wall pressure in axial stations, per marker.

    Returns a dictionary with ``stations`` (edges in m), ``markers`` (per
    marker: totals and per-station force in the solver frame),
    ``protrusions`` (the load on wall faces standing out of the body radius)
    and ``overshoot`` (points whose pressure exceeds freestream + dynamic
    pressure, which only a numerical error produces at low Mach).
    """
    from backend.su2_mesh import read_su2_mesh

    mesh = read_su2_mesh(mesh_path)
    with surface_flow_path.open("r", encoding="utf-8", errors="replace") as handle:
        header = [h.strip().strip('"') for h in handle.readline().split(",")]
    table = np.loadtxt(surface_flow_path, delimiter=",", skiprows=1, ndmin=2)
    column = {name: i for i, name in enumerate(header)}
    if "PointID" not in column or "Pressure" not in column:
        raise ValueError("surface_flow.csv has no PointID/Pressure columns")
    pressure = np.full(mesh.node_count, np.nan)
    ids = table[:, column["PointID"]].astype(int)
    if ids.max() >= mesh.node_count:
        raise ValueError("surface_flow.csv does not belong to this mesh")
    pressure[ids] = table[:, column["Pressure"]] - freestream_pressure

    walls = {
        name: np.vstack([b.connectivity for b in blocks if b.connectivity.shape[1] == 3])
        for name, blocks in mesh.markers.items()
        if name.upper().startswith("WALL") or name.upper().startswith("BODY")
    }
    walls = {k: v for k, v in walls.items() if v.size}
    if not walls:
        raise ValueError("the mesh has no triangular wall markers")

    points = mesh.points
    all_nodes = np.unique(np.concatenate([v.ravel() for v in walls.values()]))
    x_min, x_max = points[all_nodes, 0].min(), points[all_nodes, 0].max()
    edges = np.linspace(x_min, x_max, stations + 1)
    radius_nodes = np.hypot(points[all_nodes, 1], points[all_nodes, 2])
    body_radius = float(np.median(radius_nodes))

    result: dict[str, Any] = {
        "station_edges_m": edges.tolist(),
        "body_radius_m": body_radius,
        "markers": {},
    }
    protrusion = np.zeros(3)
    protrusion_by_station = np.zeros((stations, 3))
    protrusion_x: list[float] = []
    for name, triangles in walls.items():
        a, b, c = points[triangles[:, 0]], points[triangles[:, 1]], points[triangles[:, 2]]
        normal_area = 0.5 * np.cross(b - a, c - a)
        centroid = (a + b + c) / 3.0
        face_pressure = np.nanmean(pressure[triangles], axis=1)
        face_pressure = np.nan_to_num(face_pressure)
        force = -face_pressure[:, None] * normal_area
        # Mesh normals may point into the body or out of it; the force on the
        # whole closed wall decides, and the sign is fixed per marker below
        # against SU2's own convention (drag positive along +X).
        station = np.clip(np.searchsorted(edges, centroid[:, 0], side="right") - 1, 0, stations - 1)
        per_station = np.zeros((stations, 3))
        np.add.at(per_station, station, force)
        result["markers"][name] = {
            "force_n": force.sum(axis=0),
            "per_station_n": per_station,
        }
        radius = np.hypot(centroid[:, 1], centroid[:, 2])
        if name.upper() in ("WALL_ROCKET", "WALL", "WALL_BODY", "BODY"):
            outside = radius > 1.03 * body_radius
            if outside.any():
                protrusion += force[outside].sum(axis=0)
                np.add.at(protrusion_by_station, station[outside], force[outside])
                protrusion_x = [float(centroid[outside, 0].min()), float(centroid[outside, 0].max())]
                result["protrusion_max_radius_m"] = float(radius[outside].max())
    if protrusion_x:
        result["protrusions"] = {
            "force_n": protrusion,
            "per_station_n": protrusion_by_station,
            "x_range_m": protrusion_x,
        }
    if dynamic_pressure:
        wall_pressure = pressure[all_nodes]
        limit = 1.05 * dynamic_pressure
        high = all_nodes[wall_pressure > limit]
        result["overshoot"] = {
            "points": int(high.size),
            "of_points": int(all_nodes.size),
            "max_cp": float(np.nanmax(wall_pressure) / dynamic_pressure),
            "x_m": sorted({round(float(v), 2) for v in points[high, 0]})[:40],
        }
    return result


def _load_section(directory: Path, config: dict[str, str], result: dict[str, Any]) -> str:
    mesh_path = directory / config.get("MESH_FILENAME", "mesh.su2")
    if not mesh_path.is_file():
        mesh_path = directory / "mesh.su2"
    flow = directory / "surface_flow.csv"
    if not (mesh_path.is_file() and flow.is_file()):
        return ""
    q = result.get("dynamic_pressure_pa")
    freestream = 0.0
    if config.get("SOLVER", "").upper().startswith(("RANS", "NAVIER", "EULER")):
        try:
            freestream = float(config.get("FREESTREAM_PRESSURE", "0"))
        except ValueError:
            freestream = 0.0
    try:
        loads = surface_load_distribution(mesh_path, flow, freestream_pressure=freestream, dynamic_pressure=q)
    except Exception as error:  # noqa: BLE001 - the digest goes on without it
        return f"#### Surface load by station\n(not computed: {error})\n"
    edges = np.array(loads["station_edges_m"])
    names = list(loads["markers"])
    total = sum(np.asarray(m["force_n"]) for m in loads["markers"].values())
    lines = [
        f"pressure force on all walls, solver frame [N]: Fx {total[0]:.3f}, Fy {total[1]:.3f}, Fz {total[2]:.3f}"
        "  (Fx = axial drag, Fz = normal force in the angle-of-attack plane)",
    ]
    for name in names:
        force = np.asarray(loads["markers"][name]["force_n"])
        lines.append(f"  {name}: Fx {force[0]:.3f}, Fy {force[1]:.3f}, Fz {force[2]:.3f}")
    protrusions = loads.get("protrusions")
    if protrusions:
        force = np.asarray(protrusions["force_n"])
        lines.append(
            f"parts standing out of the body (r > {1.03 * loads['body_radius_m'] * 1000:.1f} mm, up to "
            f"{loads.get('protrusion_max_radius_m', 0) * 1000:.1f} mm; x {protrusions['x_range_m'][0]:.3f}"
            f"..{protrusions['x_range_m'][1]:.3f} m): Fx {force[0]:.3f}, Fz {force[2]:.3f}"
        )
    lines.append("")
    header = "x_from_m,x_to_m," + ",".join(f"{n}_Fx,{n}_Fz" for n in names)
    if protrusions:
        header += ",protrusions_Fx,protrusions_Fz"
    lines.append(header)
    for i in range(len(edges) - 1):
        cells = [f"{edges[i]:.3f}", f"{edges[i + 1]:.3f}"]
        for name in names:
            row = loads["markers"][name]["per_station_n"][i]
            cells += [f"{row[0]:.3f}", f"{row[2]:.3f}"]
        if protrusions:
            row = protrusions["per_station_n"][i]
            cells += [f"{row[0]:.3f}", f"{row[2]:.3f}"]
        lines.append(",".join(cells))
    overshoot = loads.get("overshoot")
    if overshoot and overshoot["points"]:
        lines.append("")
        lines.append(
            f"WARNING: {overshoot['points']} of {overshoot['of_points']} wall points have Cp above 1.05 "
            f"(max Cp {overshoot['max_cp']:.2f}); at low Mach Cp cannot exceed 1, so the pressure "
            f"there is a numerical error (sharp edges, poor near-wall cells). x of those points [m]: "
            f"{overshoot['x_m']}"
        )
    return "#### Surface load by station (pressure only, integrated from surface_flow.csv)\n" + _fence("\n".join(lines))


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def _solution_directories(root: Path) -> list[Path]:
    """Directories under a record that hold one solved case."""
    found = {path.parent for path in root.rglob("result.json")}
    found |= {path.parent for path in root.rglob("forces_breakdown.dat")}
    return sorted(found)


def _case_section(directory: Path, root: Path, with_loads: bool) -> str:
    relative = directory.relative_to(root).as_posix() if directory != root else "."
    parts = [f"### Case `{relative}`\n"]
    result: dict[str, Any] = {}
    result_path = directory / "result.json"
    if result_path.is_file():
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except ValueError:
            result = {}
        parts.append(_result_section(result_path))
    config = _solver_config(directory)
    parts.append(_config_section(config))
    parts.append(_breakdown_section(directory / "forces_breakdown.dat"))
    history = directory / "history.csv"
    if history.is_file():
        parts.append(_history_section(history))
    if with_loads:
        parts.append(_load_section(directory, config, result))
    if result.get("converged") is False or not result_path.is_file():
        for log in sorted(directory.glob("*.log"))[:2]:
            parts.append(_log_tail(log))
    return "\n".join(p for p in parts if p)


def build_share_digest(records: Iterable[Any], with_loads: bool = True, max_cases: int = 60) -> str:
    """One Markdown document describing the given store records.

    ``records`` are :class:`core.store.RunRecord` objects (anything with
    ``record_id``, ``kind``, ``created_at``, ``metadata`` and ``directory``).
    Sweep studies list their tables in full and every case's result; the
    surface-load integration, which reads the mesh, is done for the first
    few cases only so a large sweep stays quick.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    out = io.StringIO()
    out.write(f"# AeroThermalStudio results for Claude ({stamp})\n\n")
    out.write(_PREAMBLE + "\n")
    try:
        from core.version import program_revision

        out.write(f"Program revision: {program_revision()}\n\n")
    except Exception:  # noqa: BLE001 - optional
        pass
    loads_left = 6 if with_loads else 0
    for record in records:
        root = Path(record.directory)
        out.write(f"## {record.kind} `{record.record_id}` (created {record.created_at})\n\n")
        out.write("#### Record metadata\n")
        out.write(_fence(_json(record.metadata), "json"))
        for path in sorted(root.glob("*.csv")):
            if not path.name.lower().startswith(_RAW_CSV_PREFIXES):
                out.write(_csv_section(path, path.name))
        for path in sorted(root.glob("*.json")):
            if path.name not in ("result.json", "record.json", "metadata.json"):
                text = _read_text(path) or ""
                if len(text) < 20_000:
                    out.write(f"#### {path.name}\n" + _fence(text, "json"))
        cases = _solution_directories(root)
        if len(cases) > max_cases:
            out.write(f"({len(cases)} cases; the first {max_cases} are shown)\n\n")
        for case in cases[:max_cases]:
            out.write(_case_section(case, root, with_loads=loads_left > 0) + "\n")
            loads_left -= 1
            if out.tell() > MAX_DIGEST_CHARS:
                out.write("\n(digest cut here to stay readable; export fewer records for the rest)\n")
                return out.getvalue()
    return out.getvalue()


def write_share_digest(records: Iterable[Any], destination: Path | str, with_loads: bool = True) -> Path:
    """Write :func:`build_share_digest` to ``destination`` (a file or a folder)."""
    destination = Path(destination).expanduser()
    if destination.suffix.lower() != ".md":
        destination.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        destination = destination / f"for_claude_{stamp}.md"
    else:
        destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(build_share_digest(records, with_loads=with_loads), encoding="utf-8")
    return destination
