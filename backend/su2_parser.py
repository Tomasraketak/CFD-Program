"""Parsing of SU2 solver output and result files.

Three things are read here:

* the live screen output, for residual and coefficient history as the solve
  runs (this is what drives the GUI's convergence chart and early
  termination);
* ``forces_breakdown.dat``, for the converged integrated coefficients;
* ``history.csv`` and the surface CSV files, for post-processing.

SU2's screen table is whitespace-aligned with a header row naming each column,
so the columns are located by name rather than position. Column sets differ
between releases and between solver types, and a fixed layout would silently
read the wrong quantity.
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Sequence

import numpy as np

# Screen-output column headings, lower-cased, mapped onto canonical names.
# SU2 has used several spellings across releases; all are accepted.
_COLUMN_ALIASES: dict[str, str] = {
    "inner_iter": "iteration",
    "iter": "iteration",
    "time_iter": "time_iteration",
    "outer_iter": "outer_iteration",
    "rms[rho]": "rms_rho",
    "rms[rhou]": "rms_rho_u",
    "rms[rhov]": "rms_rho_v",
    "rms[rhow]": "rms_rho_w",
    "rms[rhoe]": "rms_rho_e",
    "rms[e]": "rms_rho_e",
    "rms[p]": "rms_pressure",
    "rms[k]": "rms_k",
    "rms[w]": "rms_omega",
    "rms[nu]": "rms_nu",
    "cd": "cd",
    "cl": "cl",
    "csf": "cs",
    "cside": "cs",
    "cmx": "cmx",
    "cmy": "cmy",
    "cmz": "cmz",
    "cfx": "cfx",
    "cfy": "cfy",
    "cfz": "cfz",
    "cefficiency": "efficiency",
    "res[rho]": "rms_rho",
    "linsolres": "linear_residual",
    "time(sec)": "time_s",
}

# A screen row is a sequence of numeric fields separated by whitespace and/or
# the vertical bars SU2 draws between columns. ``nan`` and ``inf`` count: a
# blown-up iteration is data, and discarding it is what made divergence
# undetectable -- the row vanished and the last good value stood in for it.
_NUMERIC = re.compile(
    r"^[+-]?((\d+\.?\d*|\.\d+)([eEdD][+-]?\d+)?|nan|inf(inity)?)$",
    re.IGNORECASE,
)

# Lines announcing a failure that should abort the run rather than be parsed.
_ERROR_MARKERS = (
    "Error in",
    "SU2 encountered",
    "terminate called",
    "Segmentation fault",
    "MPI_ABORT",
)

# Divergence is deliberately NOT an error marker. Anything landing in
# ``errors`` aborts the run before the first-order rescue can start, and
# divergence is the one failure we can recover from. It gets its own channel.
_DIVERGENCE_MARKERS = (
    "SU2 has diverged",
    "NaN detected",
    "Non-physical",
)

# Solver remarks worth showing the operator but not worth failing over.
_WARNING_MARKERS = (
    "Warning",
    "WARNING",
    # The mesh writer orients every element the way SU2 wants, so a
    # re-orientation report now means genuinely inverted cells.
    "re-orientation of",
)


@dataclass
class IterationRecord:
    """One row of the solver's screen history."""

    iteration: int
    values: dict[str, float] = field(default_factory=dict)

    def get(self, name: str, default: float = math.nan) -> float:
        """Look up a canonical quantity, or ``default`` when absent."""
        return self.values.get(name, default)

    @property
    def rms_rho(self) -> float:
        """log10 of the RMS density residual."""
        return self.get("rms_rho")

    @property
    def cd(self) -> float:
        """Drag coefficient at this iteration."""
        return self.get("cd")

    @property
    def cl(self) -> float:
        """Lift coefficient at this iteration."""
        return self.get("cl")


class SU2OutputParser:
    """Incremental parser for SU2 screen output.

    Fed one line at a time while the solver runs. It locates the header row,
    then converts each subsequent numeric row into an
    :class:`IterationRecord`.
    """

    def __init__(self) -> None:
        self.columns: list[str] = []
        self.records: list[IterationRecord] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.divergence_messages: list[str] = []
        self._raw_headers: list[str] = []
        # Index of the error line just banked, in case the next line reveals
        # it to be the first half of a divergence announcement.
        self._pending_error_index: int | None = None

    def feed(self, line: str) -> IterationRecord | None:
        """Consume one output line.

        Returns
        -------
        IterationRecord or None
            The record parsed from this line, when it was a history row.
        """
        stripped = line.strip()
        if not stripped:
            return None

        lowered = stripped.lower()

        # Divergence is checked first: SU2 announces it as
        # 'Error in "void CSolver::SetResidual_RMS(...)": SU2 has diverged
        # (NaN detected).', which also matches an error marker. Recording it
        # as a hard error would abort before the rescue could run.
        for marker in _DIVERGENCE_MARKERS:
            if marker.lower() in lowered:
                self.divergence_messages.append(stripped)
                # SU2 wraps that announcement across two lines, so the
                # 'Error in "..."' half has usually been banked already.
                # Reclassify it: this failure is recoverable.
                if self.errors and self._pending_error_index is not None:
                    self.divergence_messages.insert(
                        -1, self.errors.pop(self._pending_error_index)
                    )
                self._pending_error_index = None
                return None

        for marker in _ERROR_MARKERS:
            if marker.lower() in lowered:
                self.errors.append(stripped)
                # Only the immediately preceding error can belong to a
                # divergence announcement on the next line.
                self._pending_error_index = len(self.errors) - 1
                return None

        self._pending_error_index = None

        for marker in _WARNING_MARKERS:
            if marker in stripped:
                self.warnings.append(stripped)
                return None

        fields = _split_row(stripped)
        if not fields:
            return None

        if _looks_like_header(fields):
            self._set_columns(fields)
            return None

        if not self.columns:
            return None
        if not all(_NUMERIC.match(f) for f in fields):
            return None
        if len(fields) != len(self.columns):
            return None

        values: dict[str, float] = {}
        for name, field_text in zip(self.columns, fields):
            value = _to_float(field_text)
            if value is not None:
                values[name] = value

        # A blown-up row can carry a non-finite iteration number, which int()
        # refuses; fall back to the position in the history.
        raw_iteration = values.get("iteration", float(len(self.records)))
        iteration = (
            int(raw_iteration) if math.isfinite(raw_iteration) else len(self.records)
        )
        record = IterationRecord(iteration=iteration, values=values)
        self.records.append(record)
        return record

    def _set_columns(self, fields: list[str]) -> None:
        """Record the header, mapping known headings to canonical names."""
        self._raw_headers = list(fields)
        self.columns = _primary_residual([
            _COLUMN_ALIASES.get(f.strip().lower(), f.strip().lower())
            for f in fields
        ])

    def history(self, name: str) -> np.ndarray:
        """All recorded values of one quantity, as an array."""
        return np.array(
            [record.get(name) for record in self.records], dtype=float
        )

    @property
    def iterations(self) -> np.ndarray:
        """Iteration numbers seen so far."""
        return np.array([record.iteration for record in self.records])

    @property
    def last(self) -> IterationRecord | None:
        """Most recent record, if any."""
        return self.records[-1] if self.records else None

    def final_value(self, name: str, default: float = math.nan) -> float:
        """The most recent finite value of a quantity."""
        for record in reversed(self.records):
            value = record.get(name)
            if value is not None and math.isfinite(value):
                return value
        return default


def _split_row(line: str) -> list[str]:
    """Split a screen row into fields, dropping SU2's separators."""
    if set(line) <= set("+-| ="):
        return []
    return [part for part in re.split(r"[|\s]+", line.strip()) if part]


def _primary_residual(columns: list[str]) -> list[str]:
    """Read the incompressible solver's pressure residual as the primary one.

    Everything that judges a solve -- convergence, divergence, the live
    chart -- follows ``rms_rho``, the continuity residual. The incompressible
    solver, used below Mach 0.3, has no density equation; its continuity
    residual is the pressure one, and it plays exactly the same part.
    """
    if "rms_rho" in columns or "rms_pressure" not in columns:
        return columns
    return ["rms_rho" if name == "rms_pressure" else name for name in columns]


def _looks_like_header(fields: list[str]) -> bool:
    """True when a row names columns rather than carrying values."""
    known = sum(1 for f in fields if f.strip().lower() in _COLUMN_ALIASES)
    return known >= 2


def _to_float(text: str) -> float | None:
    """Parse a float, accepting Fortran's ``D`` exponent marker."""
    try:
        return float(text.replace("D", "E").replace("d", "e"))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Convergence monitoring
# ---------------------------------------------------------------------------


def relative_residual_drop(parser: SU2OutputParser) -> float | None:
    """How far log10 RMS[Rho] has fallen from its peak, as a negative number.

    The absolute level means nothing across flight conditions. At Mach 0.1
    the density barely changes, and the residual *starts* at -4.8: a -5
    threshold stopped a Mach 0.1 solve after fifteen iterations, with the
    drag coefficient still swinging between -1 and 45, and reported it as
    converged. The drop from the peak is what measures convergence, and it
    is what SU2's own REL_RMS_DENSITY reports.
    """
    history = parser.history("rms_rho")
    finite = history[np.isfinite(history)]
    if finite.size < 2:
        return None
    return float(finite[-1] - np.max(finite))


class ConvergenceMonitor:
    """Decides when a solve has converged and can be stopped early.

    Two independent criteria, either of which ends the run:

    * the density residual has fallen to the requested threshold;
    * the drag coefficient has stopped changing, judged by the relative
      standard deviation over a trailing window.

    The second matters because a RANS solve often reaches steady forces well
    before the residual target, and the forces are what the operator wants.
    """

    def __init__(
        self,
        residual_threshold: float = -5.0,
        force_window: int = 250,
        force_tolerance: float = 1.0e-4,
        minimum_iterations: int = 100,
        mean_window: int = 0,
        cp_of: Callable[["IterationRecord"], float] | None = None,
        cp_tolerance_m: float = 0.001,
        cp_lag: int = 200,
        mean_force_tolerance: float = 1.0e-3,
    ) -> None:
        self.residual_threshold = residual_threshold
        self.force_window = force_window
        self.force_tolerance = force_tolerance
        self.minimum_iterations = minimum_iterations
        # Averaged-force steadiness, for a solution that never stops
        # oscillating (a blunt, cut-off nose): the window mean must settle,
        # and with it the averaged centre of pressure.
        self.mean_window = int(mean_window)
        self.cp_of = cp_of
        self.cp_tolerance_m = cp_tolerance_m
        self.cp_lag = int(cp_lag)
        self.mean_force_tolerance = mean_force_tolerance
        self._cp_cache: list[float] = []
        self.reason: str | None = None

    def should_stop(self, parser: SU2OutputParser) -> bool:
        """True once either convergence criterion is met."""
        if len(parser.records) < self.minimum_iterations:
            return False

        drop = relative_residual_drop(parser)
        if drop is not None and drop <= self.residual_threshold:
            self.reason = (
                f"density residual fell {-drop:.2f} orders "
                f"(target {-self.residual_threshold:.2f})"
            )
            return True

        if self.forces_are_steady(parser):
            return True
        if self.mean_window and self.averaged_forces_are_steady(parser):
            return True
        return False

    def _cp_history(self, parser: SU2OutputParser) -> np.ndarray:
        """Centre-of-pressure position per iteration, computed once each."""
        if self.cp_of is None:
            return np.full(len(parser.records), math.nan)
        for record in parser.records[len(self._cp_cache):]:
            try:
                value = float(self.cp_of(record))
            except Exception:  # noqa: BLE001 - an undefined point is NaN
                value = math.nan
            self._cp_cache.append(value)
        return np.asarray(self._cp_cache[: len(parser.records)], dtype=float)

    def averaged_forces_are_steady(self, parser: SU2OutputParser) -> bool:
        """True once the window-averaged C_d and centre of pressure settle.

        Compares the mean over the last ``mean_window`` iterations with the
        mean over the window ending ``cp_lag`` iterations earlier. An
        oscillating solution never passes the standard-deviation test above,
        but its average does stop moving, and the average is the answer.
        """
        window, lag = self.mean_window, self.cp_lag
        cd = parser.history("cd")
        if cd.size < window + lag or window < 2:
            return False
        recent = cd[-window:]
        earlier = cd[-window - lag : -lag]
        mean_now = float(np.nanmean(recent))
        mean_then = float(np.nanmean(earlier))
        if not (math.isfinite(mean_now) and math.isfinite(mean_then)) or abs(mean_now) < 1e-12:
            return False
        force_change = abs(mean_now - mean_then) / abs(mean_now)
        if force_change > self.mean_force_tolerance:
            return False
        drift = cp_mean_drift(self._cp_history(parser), window, lag)
        if drift is not None and drift > self.cp_tolerance_m:
            return False
        detail = (
            f", averaged centre of pressure moved {drift * 1000:.2f} mm"
            if drift is not None
            else ""
        )
        self.reason = (
            f"{window}-iteration average of the drag coefficient changed "
            f"{force_change:.1e} over {lag} iterations{detail}"
        )
        return True

    def forces_are_steady(self, parser: SU2OutputParser) -> bool:  # noqa: D401
        """True when C_d has been stable across the trailing window."""
        history = parser.history("cd")
        finite = history[np.isfinite(history)]
        if finite.size < self.force_window:
            return False

        window = finite[-self.force_window :]
        mean = float(np.mean(window))
        if abs(mean) < 1.0e-12:
            return False
        relative_spread = float(np.std(window)) / abs(mean)
        if relative_spread <= self.force_tolerance:
            self.reason = (
                f"drag coefficient steady to {relative_spread:.2e} over "
                f"{self.force_window} iterations"
            )
            return True
        return False

    def diverged(self, parser: SU2OutputParser) -> bool:
        """True when the solve has blown up and will not recover.

        This reads the *last* record rather than ``final_value``, which
        deliberately returns the most recent *finite* value -- a contract that
        is right for reporting and useless here, since it can never be
        non-finite by construction.
        """
        if parser.divergence_messages:
            self.reason = parser.divergence_messages[-1]
            return True

        last = parser.last
        if last is not None and not math.isfinite(last.rms_rho):
            self.reason = (
                f"density residual went non-finite at iteration {last.iteration}"
            )
            return True

        history = parser.history("rms_rho")
        finite = history[np.isfinite(history)]
        if finite.size < 20:
            return False
        # A residual five orders above its best value is not coming back.
        return bool(finite[-1] > finite.min() + 5.0)


# ---------------------------------------------------------------------------
# Result files
# ---------------------------------------------------------------------------

# forces_breakdown.dat lines look like:
#   Total CL:    0.123456 | Pressure (  85%):   0.104 | Friction (  15%): 0.019
_BREAKDOWN = re.compile(
    r"^\s*Total\s+(?P<name>C[A-Za-z_]+)\s*:\s*(?P<value>[-+0-9.eEdD]+)"
)

# Coefficient names as they appear in forces_breakdown.dat.
_BREAKDOWN_ALIASES = {
    "CL": "cl",
    "CD": "cd",
    "CSF": "cs",
    "CSide": "cs",
    "CMx": "cmx",
    "CMy": "cmy",
    "CMz": "cmz",
    "CFx": "cfx",
    "CFy": "cfy",
    "CFz": "cfz",
    "CEff": "efficiency",
}


def parse_forces_breakdown(path: Path | str) -> dict[str, float]:
    """Read integrated coefficients from ``forces_breakdown.dat``.

    Returns
    -------
    dict
        Canonical coefficient names mapped to values. Missing entries are
        simply absent rather than defaulted, so a caller can tell the
        difference between zero and not reported.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"no forces breakdown at {path}")

    coefficients: dict[str, float] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _BREAKDOWN.match(line)
        if not match:
            continue
        name = match.group("name")
        canonical = _BREAKDOWN_ALIASES.get(name)
        if canonical is None:
            continue
        value = _to_float(match.group("value"))
        if value is not None and canonical not in coefficients:
            # The first "Total" block is the whole body; per-marker blocks
            # follow and must not overwrite it.
            coefficients[canonical] = value
    return coefficients


# Per-surface lines carry the surface's share of the total in brackets:
#   Total CL (  21.123%):    0.052815 | Pressure (...)
# and come after a "Surface name: WALL_FIN_1" header.
_BREAKDOWN_ANY = re.compile(
    r"^\s*Total\s+(?P<name>C[A-Za-z_]+)\s*(?:\([^)]*\))?\s*:\s*(?P<value>[-+0-9.eEdD]+)"
)
_SURFACE_NAME = re.compile(r"^\s*Surface\s+name\s*:\s*(?P<name>\S+)")


def parse_forces_breakdown_per_marker(path: Path | str) -> dict[str, dict[str, float]]:
    """Forces and moments on each monitored marker from ``forces_breakdown.dat``.

    SU2 writes one block per entry of MARKER_MONITORING after the whole-body
    totals, each headed ``Surface name: <marker>``. Each block carries the
    marker's own force coefficients (CFx, CFy, CFz) and moment coefficients
    (CMx, CMy, CMz) about the configured REF_ORIGIN_MOMENT, in the solver
    frame, normalised by the same q, REF_AREA and REF_LENGTH as the totals.
    That is everything a hinge torque needs: the fin's own force and its own
    moment about a known point, integrated by SU2 with exactly the
    quadrature of the totals (pressure plus wall-function shear).

    Why this and not integrating ``surface_flow.csv`` / ``.vtu`` ourselves:
    the CSV carries point values without the triangles that join them, so a
    surface integral needs the mesh connectivity read back and matched node
    by node; the VTU needs a VTK reader in the loop; and with wall functions
    the wall shear SU2 integrates is the modelled one, which a re-integration
    of the output fields only approximates. The per-marker breakdown is
    SU2's own integral, consistent with the totals to the last digit, and
    costs one text file. Its one limit -- a single moment origin -- is no
    limit at all, since moving a moment to the hinge is exact.

    Returns
    -------
    dict
        Marker name to canonical coefficients (``cfx``, ``cmy``, ...). The
        whole-body totals are not included; see :func:`parse_forces_breakdown`.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"no forces breakdown at {path}")

    markers: dict[str, dict[str, float]] = {}
    current: dict[str, float] | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        surface = _SURFACE_NAME.match(line)
        if surface:
            current = markers.setdefault(surface.group("name").strip(), {})
            continue
        if current is None:
            continue
        match = _BREAKDOWN_ANY.match(line)
        if not match:
            continue
        canonical = _BREAKDOWN_ALIASES.get(match.group("name"))
        if canonical is None:
            continue
        value = _to_float(match.group("value"))
        if value is not None and canonical not in current:
            current[canonical] = value
    return {name: values for name, values in markers.items() if values}


_BREAKDOWN_FRICTION = re.compile(r"Friction\s*\([^)]*\)\s*:\s*(?P<value>\S+)")


def parse_friction_breakdown(path: Path | str) -> dict[str, dict[str, float]]:
    """The friction part of every coefficient in ``forces_breakdown.dat``.

    Keyed by marker like :func:`parse_forces_breakdown_per_marker`, with the
    whole-body totals under the empty string.
    """
    found: dict[str, dict[str, float]] = {}
    current = found.setdefault("", {})
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        surface = _SURFACE_NAME.match(line)
        if surface:
            current = found.setdefault(surface.group("name").strip(), {})
            continue
        match, friction = _BREAKDOWN_ANY.match(line), _BREAKDOWN_FRICTION.search(line)
        if not match or not friction:
            continue
        canonical = _BREAKDOWN_ALIASES.get(match.group("name"))
        value = _to_float(friction.group("value"))
        if canonical is not None and value is not None and canonical not in current:
            current[canonical] = value
    return found


# Coefficients the averaging and the per-marker history read.
AVERAGED_COEFFICIENTS = ("cd", "cl", "cs", "cfx", "cfy", "cfz", "cmx", "cmy", "cmz")


# Lower-cased per-surface history prefixes onto canonical coefficient names.
_HISTORY_SURFACE_COEFFICIENTS = {
    "cd": "cd", "cl": "cl", "csf": "cs", "cside": "cs",
    "cfx": "cfx", "cfy": "cfy", "cfz": "cfz",
    "cmx": "cmx", "cmy": "cmy", "cmz": "cmz",
}


def history_per_marker(
    history: dict[str, np.ndarray], markers: Sequence[str]
) -> dict[str, dict[str, np.ndarray]]:
    """Per-surface coefficient columns of ``history.csv``, by marker.

    With ``AERO_COEFF_SURF`` in HISTORY_OUTPUT, SU2 adds one column per
    coefficient and monitored marker, spelled ``CFx(WALL_FIN_1)`` -- or
    ``CFx_WALL_FIN_1`` in some releases. Column names arrive lower-cased
    from :func:`parse_history_csv`, so markers are matched without case.
    """
    found: dict[str, dict[str, np.ndarray]] = {}
    lowered = {marker.lower(): marker for marker in markers}
    pattern = re.compile(r"^(?P<coef>c[a-z]+)(?:\((?P<a>[^)]+)\)|[_:](?P<b>.+))$")
    for column, values in history.items():
        match = pattern.match(column)
        if not match:
            continue
        marker = lowered.get((match.group("a") or match.group("b") or "").strip().lower())
        coefficient = _HISTORY_SURFACE_COEFFICIENTS.get(match.group("coef"))
        if marker is None or coefficient is None:
            continue
        found.setdefault(marker, {})[coefficient] = values
    return found


def window_statistics(
    columns: dict[str, np.ndarray], window: int
) -> tuple[dict[str, float], dict[str, float]]:
    """Mean and amplitude (max - min) of each column over its last ``window`` rows.

    Non-finite rows are skipped. Columns with no finite value in the window
    are left out of both dictionaries.
    """
    means: dict[str, float] = {}
    amplitudes: dict[str, float] = {}
    for name, values in columns.items():
        tail = np.asarray(values, dtype=float)[-max(1, int(window)):]
        tail = tail[np.isfinite(tail)]
        if not tail.size:
            continue
        means[name] = float(tail.mean())
        amplitudes[name] = float(tail.max() - tail.min())
    return means, amplitudes


def cp_mean_drift(cp: np.ndarray, window: int, lag: int) -> float | None:
    """How far the window-averaged centre of pressure moved over ``lag`` rows.

    None when the history is too short or the centre of pressure is undefined
    (zero incidence) in either window.
    """
    cp = np.asarray(cp, dtype=float)
    if window < 1 or cp.size < window + lag:
        return None
    recent = cp[-window:]
    earlier = cp[-window - lag : cp.size - lag]
    recent, earlier = recent[np.isfinite(recent)], earlier[np.isfinite(earlier)]
    if recent.size < max(2, window // 2) or earlier.size < max(2, window // 2):
        return None
    return float(abs(recent.mean() - earlier.mean()))


def parse_history_csv(path: Path | str) -> dict[str, np.ndarray]:
    """Read SU2's ``history.csv`` into arrays keyed by canonical name."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"no history file at {path}")

    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return {}
        names = _primary_residual([
            _COLUMN_ALIASES.get(
                column.strip().strip('"').lower(), column.strip().strip('"').lower()
            )
            for column in header
        ])
        columns: list[list[float]] = [[] for _ in names]
        for row in reader:
            if len(row) != len(names):
                continue
            for index, cell in enumerate(row):
                value = _to_float(cell.strip())
                columns[index].append(math.nan if value is None else value)

    return {
        name: np.array(values, dtype=float)
        for name, values in zip(names, columns)
    }


def parse_surface_csv(path: Path | str) -> dict[str, np.ndarray]:
    """Read a SU2 surface solution CSV (``surface_flow.csv``).

    Column names are lower-cased and stripped of quotes but otherwise left
    alone, since the useful set depends on which outputs were requested.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"no surface solution at {path}")

    with path.open(newline="", encoding="utf-8", errors="replace") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return {}
        names = [column.strip().strip('"').lower() for column in header]
        columns: list[list[float]] = [[] for _ in names]
        for row in reader:
            if len(row) != len(names):
                continue
            for index, cell in enumerate(row):
                value = _to_float(cell.strip())
                columns[index].append(math.nan if value is None else value)

    return {
        name: np.array(values, dtype=float)
        for name, values in zip(names, columns)
    }
