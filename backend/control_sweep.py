"""Sweeps over fin deflection, and the aerodynamic derivatives they give.

A flight simulator for a rocket with all-moving fins needs more than a drag
polar: how the normal force and the pitching moment grow with angle of
attack (C_N_alpha, C_m_alpha), how much a fin deflection buys (C_N_delta,
C_m_delta, C_n_delta, C_l_delta), what the servo has to hold
(C_h_alpha, C_h_delta), and where the centre of pressure goes as either
changes.

Unlike an angle-of-attack sweep, a deflection sweep changes the geometry,
so every deflection is meshed afresh. Angles of attack on one deflection
share its mesh, which is what makes a 2D sweep alpha x delta cost one mesh
per deflection rather than one per point.

Control modes, for a cruciform fin set (see :class:`core.models.FinDeflection`
for the sign of a single fin):

* ``pitch``: the fins whose span lies along rocket +-Y (perpendicular to the
  alpha plane X-Z) deflect so that all push towards rocket +X -- the same
  way a positive angle of attack does. The +Y fin turns by +delta, the -Y
  fin by -delta.
* ``yaw``: the fins along +-X deflect so all push towards rocket +Y, the
  way a positive sideslip does.
* ``roll``: every fin by +delta, which rolls the rocket clockwise seen from
  the nose (negative roll moment M_z).
* ``single``: only the named fins, each by +delta (or by its gain).
"""

from __future__ import annotations

import csv
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from backend.aero_solver import run_aero_case
from backend.runner import SolverRunner
from core.frames import Frame, to_rocket
from core.models import (
    AeroResult,
    AeroRunRequest,
    FinDeflection,
    HingeAxis,
    MeshRequest,
)

CONTROL_MODES = ("pitch", "yaw", "roll", "single")

# Gains smaller than this (after normalising) leave a fin out of a mode.
_GAIN_FLOOR = 0.2


def cruciform_fins(
    hinge_z_m: float, root_radius_m: float, first_azimuth_deg: float = 0.0
) -> list[FinDeflection]:
    """Four radial hinge axes, 90 degrees apart, in the rocket frame."""
    fins = []
    for index in range(4):
        phi = math.radians(first_azimuth_deg + 90.0 * index)
        direction = [math.cos(phi), math.sin(phi), 0.0]
        fins.append(
            FinDeflection(
                hinge=HingeAxis(
                    name=f"fin_{int(round(math.degrees(phi))) % 360:03d}",
                    point=[root_radius_m * direction[0], root_radius_m * direction[1], hinge_z_m],
                    direction=direction,
                    frame=Frame.ROCKET,
                ),
                angle_deg=0.0,
            )
        )
    return fins


class ControlSweepError(RuntimeError):
    """Raised when a deflection sweep cannot be set up."""


def fin_azimuth(hinge: HingeAxis) -> float:
    """Azimuth of a fin from its hinge, rocket frame, 0-360 deg from +X to +Y.

    Read from the hinge direction when it is radial, else from the point.
    """
    if hinge.frame is Frame.CAD:
        raise ControlSweepError(
            f"fin '{hinge.name}': give control-sweep hinges in the rocket frame "
            "so the fins' positions around the rocket are known"
        )
    direction = np.asarray(to_rocket(hinge.solver_direction()), dtype=float)
    point = np.asarray(to_rocket(hinge.solver_point()), dtype=float)
    radial = direction if math.hypot(direction[0], direction[1]) > 0.5 else point
    # Point outwards, so the azimuth is where the fin is, not opposite it.
    if float(np.dot(radial[:2], point[:2])) < 0.0 and math.hypot(point[0], point[1]) > 1e-9:
        radial = -radial
    return math.degrees(math.atan2(radial[1], radial[0])) % 360.0


def mode_gains(
    fins: Sequence[FinDeflection], mode: str, selected: Sequence[str] | None = None
) -> dict[str, float]:
    """How much of the commanded deflection each fin takes in a mode.

    A fin at azimuth phi deflected by +delta pushes towards
    (sin phi, -cos phi), so pitch (towards +X) takes sin phi and yaw
    (towards +Y) takes -cos phi, normalised so the strongest fin gets 1.
    For a cruciform set that is +-1 on the pair across the plane and 0 on
    the other pair; an X-configured set shares the command between all four.
    """
    mode = mode.strip().lower()
    if mode not in CONTROL_MODES:
        raise ControlSweepError(
            f"unknown control mode '{mode}'; choose one of {', '.join(CONTROL_MODES)}"
        )
    names = [fin.name for fin in fins]
    if len(set(names)) != len(names):
        raise ControlSweepError("every fin needs its own hinge name")
    if mode == "roll":
        return {name: 1.0 for name in names}
    if mode == "single":
        chosen = list(selected or names[:1])
        unknown = [name for name in chosen if name not in names]
        if unknown:
            raise ControlSweepError(f"no fin called {', '.join(unknown)}; fins are {', '.join(names)}")
        return {name: (1.0 if name in chosen else 0.0) for name in names}
    raw = {}
    for fin in fins:
        phi = math.radians(fin_azimuth(fin.hinge))
        raw[fin.name] = math.sin(phi) if mode == "pitch" else -math.cos(phi)
    peak = max(abs(value) for value in raw.values()) or 1.0
    gains = {name: value / peak for name, value in raw.items()}
    return {name: (gain if abs(gain) >= _GAIN_FLOOR else 0.0) for name, gain in gains.items()}


@dataclass
class ControlPoint:
    """One (deflection, angle of attack) point."""

    delta_deg: float
    alpha_deg: float
    result: AeroResult | None = None
    error: str | None = None
    mesh_id: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.result is not None


@dataclass
class ControlSweepResult:
    """Every point of a deflection sweep, and what follows from them."""

    mode: str
    gains: dict[str, float]
    deltas_deg: list[float]
    alphas_deg: list[float]
    points: list[ControlPoint] = field(default_factory=list)
    reference_length_m: float = 1.0
    wall_time_s: float = 0.0

    # -- tables ---------------------------------------------------------

    def _ok(self) -> list[ControlPoint]:
        return [point for point in self.points if point.result is not None]

    @staticmethod
    def hinge_coefficient(result: AeroResult, name: str) -> float:
        """C_h = T / (q S L_ref) for one hinge, NaN when not computed."""
        scale = result.dynamic_pressure_pa * result.reference_area_m2 * result.reference_length_m
        for torque in result.hinge_torques:
            if torque.name == name and scale:
                return float(torque.torque_nm) / scale
        return math.nan

    def rows(self) -> list[dict[str, Any]]:
        """One flat row per point, for CSV and the GUI table."""
        rows = []
        for point in self.points:
            row: dict[str, Any] = {"delta_deg": point.delta_deg, "alpha_deg": point.alpha_deg}
            result = point.result
            if result is None:
                row["error"] = point.error or ""
                rows.append(row)
                continue
            cp_z = result.center_of_pressure_rocket[2]
            row.update(
                {
                    "cn": result.cn_normal,
                    "cy": result.cy_side,
                    "cd": result.cd,
                    "cl_roll": result.cl_roll,
                    "cm_pitch": result.cm_pitch_rocket,
                    "cn_yaw": result.cn_yaw,
                    "cp_z_m": cp_z,
                    "cp_behind_nose_m": -cp_z if math.isfinite(cp_z) else math.nan,
                    "static_margin_cal": (
                        result.static_margin_cal if result.static_margin_cal is not None else math.nan
                    ),
                    "fx_n": result.force_rocket_n[0],
                    "fy_n": result.force_rocket_n[1],
                    "fz_n": result.force_rocket_n[2],
                    "mx_nm": result.moment_rocket_nm[0],
                    "my_nm": result.moment_rocket_nm[1],
                    "mz_nm": result.moment_rocket_nm[2],
                    "converged": result.converged,
                    "sim_id": result.sim_id,
                }
            )
            for name in self.gains:
                row[f"hinge_{name}_nm"] = next(
                    (t.torque_nm for t in result.hinge_torques if t.name == name), math.nan
                )
                row[f"ch_{name}"] = self.hinge_coefficient(result, name)
            rows.append(row)
        return rows

    def cp_vs_alpha(self) -> dict[str, dict[str, list[float]]]:
        """Centre of pressure behind the nose against alpha, one curve per delta."""
        curves: dict[str, dict[str, list[float]]] = {}
        for delta in self.deltas_deg:
            xs, ys = [], []
            for point in self._ok():
                if point.delta_deg == delta:
                    z = point.result.center_of_pressure_rocket[2]  # type: ignore[union-attr]
                    if math.isfinite(z):
                        xs.append(point.alpha_deg)
                        ys.append(-z)
            curves[f"{delta:g}"] = {"alpha_deg": xs, "cp_behind_nose_m": ys}
        return curves

    def cp_vs_delta(self) -> dict[str, dict[str, list[float]]]:
        """Centre of pressure behind the nose against delta, one curve per alpha."""
        curves: dict[str, dict[str, list[float]]] = {}
        for alpha in self.alphas_deg:
            xs, ys = [], []
            for point in self._ok():
                if point.alpha_deg == alpha:
                    z = point.result.center_of_pressure_rocket[2]  # type: ignore[union-attr]
                    if math.isfinite(z):
                        xs.append(point.delta_deg)
                        ys.append(-z)
            curves[f"{alpha:g}"] = {"delta_deg": xs, "cp_behind_nose_m": ys}
        return curves

    # -- derivatives ----------------------------------------------------

    def _slope(self, along: str, fixed: float, value: Callable[[AeroResult], float]) -> float:
        """Least-squares slope per degree of ``value`` along alpha or delta."""
        xs, ys = [], []
        for point in self._ok():
            other = point.delta_deg if along == "alpha" else point.alpha_deg
            if abs(other - fixed) > 1e-9:
                continue
            y = value(point.result)  # type: ignore[arg-type]
            if math.isfinite(y):
                xs.append(point.alpha_deg if along == "alpha" else point.delta_deg)
                ys.append(y)
        if len(set(xs)) < 2:
            return math.nan
        return float(np.polyfit(xs, ys, 1)[0])

    def derivatives(self) -> dict[str, Any]:
        """C_N, C_m, C_n, C_l, C_h derivatives, per degree and per radian.

        Alpha derivatives are taken at the deflection nearest zero, delta
        derivatives at the angle of attack nearest zero, each as the slope
        of a straight line fitted through every point on that line (a
        central difference when there are exactly the points either side of
        zero). Delta is the mode's command: in pitch mode C_m_delta is the
        pitching moment per degree of the pitch command.
        """
        base_delta = min(self.deltas_deg, key=abs) if self.deltas_deg else 0.0
        base_alpha = min(self.alphas_deg, key=abs) if self.alphas_deg else 0.0
        quantities: dict[str, Callable[[AeroResult], float]] = {
            "CN": lambda r: r.cn_normal,
            "CY": lambda r: r.cy_side,
            "Cm": lambda r: r.cm_pitch_rocket,
            "Cn": lambda r: r.cn_yaw,
            "Cl": lambda r: r.cl_roll,
        }
        for name in self.gains:
            quantities[f"Ch[{name}]"] = (lambda fin: (lambda r: self.hinge_coefficient(r, fin)))(name)
        per_degree: dict[str, float] = {}
        for label, value in quantities.items():
            per_degree[f"{label}_alpha"] = self._slope("alpha", base_delta, value)
            per_degree[f"{label}_delta"] = self._slope("delta", base_alpha, value)
        per_radian = {
            key: (value * 180.0 / math.pi if math.isfinite(value) else math.nan)
            for key, value in per_degree.items()
        }
        return {
            "at_delta_deg": base_delta,
            "at_alpha_deg": base_alpha,
            "per_degree": per_degree,
            "per_radian": per_radian,
            "reference_length_m": self.reference_length_m,
            "conventions": (
                "Rocket frame, nose along +Z. CN = F_x/(qS), CY = F_y/(qS); "
                "Cm = M_y/(qSL), Cn = M_x/(qSL), Cl = M_z/(qSL) about the moment "
                "reference point (the CG when given); Ch = hinge torque/(qSL), "
                "right-handed about the hinge direction. Delta is the mode "
                f"command ({self.mode}); fin gains {self.gains}."
            ),
        }

    # -- export ---------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        """JSON-serialisable report."""
        return {
            "mode": self.mode,
            "gains": self.gains,
            "deltas_deg": self.deltas_deg,
            "alphas_deg": self.alphas_deg,
            "points": _clean(self.rows()),
            "derivatives": _clean(self.derivatives()),
            "cp_vs_alpha": _clean(self.cp_vs_alpha()),
            "cp_vs_delta": _clean(self.cp_vs_delta()),
            "succeeded": len(self._ok()),
            "failed": len(self.points) - len(self._ok()),
            "wall_time_s": self.wall_time_s,
        }

    def write_json(self, path: Path | str) -> Path:
        """The whole report as JSON (NaN written as null), for a flight simulator."""
        path = Path(path)
        path.write_text(json.dumps(self.as_dict(), indent=2), encoding="utf-8")
        return path

    def write_csv(self, path: Path | str) -> tuple[Path, Path]:
        """Point table to ``path``, derivative table to ``<stem>_derivatives.csv``."""
        path = Path(path)
        rows = self.rows()
        columns: list[str] = []
        for row in rows:
            for key in row:
                if key not in columns:
                    columns.append(key)
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        derivatives = self.derivatives()
        table = path.with_name(path.stem + "_derivatives.csv")
        with table.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["derivative", "per_degree", "per_radian"])
            for key, value in derivatives["per_degree"].items():
                writer.writerow([key, value, derivatives["per_radian"][key]])
        return path, table


def _clean(value: Any) -> Any:
    """NaN and infinities to None, recursively, so JSON stays standard."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def run_control_sweep(
    mesh_request: MeshRequest,
    run_request: AeroRunRequest,
    fins: Sequence[FinDeflection],
    mode: str,
    deltas_deg: Sequence[float],
    output_root: Path | str,
    runner: SolverRunner,
    alphas_deg: Sequence[float] | None = None,
    selected: Sequence[str] | None = None,
    mesh_function: Callable | None = None,
    on_point: Callable[[ControlPoint], None] | None = None,
    on_line: Callable[[str], None] | None = None,
    on_iteration: Callable | None = None,
    stop_on_error: bool = False,
) -> ControlSweepResult:
    """Mesh each fin deflection and solve every angle of attack on it.

    Parameters
    ----------
    mesh_request:
        The geometry and meshing settings; its ``fin_deflections`` are
        replaced at every point.
    run_request:
        Flow, solver and reference settings. Its angle of attack is used when
        ``alphas_deg`` is not given. Hinge axes for torques are made from the
        fins, one per fin, and their surfaces found automatically.
    fins:
        Every movable fin: its hinge (rocket frame) and solid. Their
        ``angle_deg`` is ignored; the mode and the deltas set it.
    mode:
        'pitch', 'yaw', 'roll' or 'single' (see the module docstring).
    deltas_deg:
        Commanded deflections. 0 is solved first when present, so every
        other point at the same alpha carries its control increment.
    alphas_deg:
        Angles of attack per deflection; default the run request's.
    mesh_function:
        ``generate_mesh`` by default; injectable for tests.
    """
    if mesh_function is None:
        from backend.mesh_pipeline import generate_mesh as mesh_function  # type: ignore[no-redef]
    if not fins:
        raise ControlSweepError("a deflection sweep needs at least one movable fin")
    deltas = sorted({float(d) for d in deltas_deg}, key=lambda d: (d != 0.0, d))
    if not deltas:
        raise ControlSweepError("a deflection sweep needs at least one deflection")
    alphas = [float(a) for a in (alphas_deg or [run_request.flow.aoa_deg])]
    gains = mode_gains(fins, mode, selected)
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)

    sweep = ControlSweepResult(
        mode=mode, gains=gains, deltas_deg=deltas, alphas_deg=alphas
    )
    started = time.perf_counter()
    reference_area = run_request.reference.reference_area_m2
    reference_length = run_request.reference.reference_length_m
    hinges = [fin.hinge.model_copy(update={"marker": None}) for fin in fins]
    undeflected: dict[float, AeroResult] = {}

    for delta_index, delta in enumerate(deltas):
        deflections = [
            fin.model_copy(update={"angle_deg": gains[fin.name] * delta}) for fin in fins
        ]
        geometry = mesh_request.geometry.model_copy(update={"fin_deflections": deflections})
        request = mesh_request.model_copy(update={"geometry": geometry})
        mesh_dir = output_root / f"delta_{delta_index:02d}"
        mesh_dir.mkdir(parents=True, exist_ok=True)
        mesh_path = mesh_dir / "mesh.su2"
        try:
            if on_line is not None:
                on_line(f"meshing deflection {delta:+g} deg ({mode})")
            mesh = mesh_function(request, mesh_path)
        except Exception as error:  # noqa: BLE001 - recorded per point
            for alpha in alphas:
                point = ControlPoint(delta, alpha, error=f"meshing failed: {error}")
                sweep.points.append(point)
                if on_point is not None:
                    on_point(point)
            if stop_on_error:
                break
            continue
        # One normalisation for the whole sweep, from the first mesh: a
        # deflected fin changes the measured span, and a derivative across
        # points normalised differently is not a derivative.
        if reference_area is None:
            reference_area = mesh.reference_area_m2
        if reference_length is None:
            reference_length = mesh.reference_length_m
        sweep.reference_length_m = reference_length

        for alpha_index, alpha in enumerate(alphas):
            point = ControlPoint(delta, alpha, mesh_id=mesh_path.parent.name)
            flow = run_request.flow.model_copy(update={"aoa_deg": alpha})
            point_request = run_request.model_copy(update={"flow": flow, "hinge_axes": hinges})
            try:
                point.result = run_aero_case(
                    point_request,
                    mesh_path=mesh_path,
                    working_directory=mesh_dir / f"alpha_{alpha_index:02d}",
                    runner=runner,
                    reference_area_m2=reference_area,
                    reference_length_m=reference_length,
                    sim_id=f"{output_root.name}-d{delta_index:02d}-a{alpha_index:02d}",
                    on_line=on_line,
                    on_iteration=on_iteration,
                    reference_result=undeflected.get(alpha) if delta != 0.0 else None,
                )
                if delta == 0.0:
                    undeflected[alpha] = point.result
            except Exception as error:  # noqa: BLE001 - recorded per point
                point.error = f"{type(error).__name__}: {error}"
            sweep.points.append(point)
            if on_point is not None:
                on_point(point)
            if stop_on_error and not point.succeeded:
                break
        if stop_on_error and sweep.points and not sweep.points[-1].succeeded:
            break

    sweep.wall_time_s = time.perf_counter() - started
    return sweep
