"""Widgets for all-moving fins: deflections, full results and control sweeps.

Kept apart from :mod:`gui.main_window` so the Aerodynamics tab only wires
them in. Everything here reads and writes the same models the MCP tools
take, so a fin set up in the interface is the fin the assistant sees.
"""

from __future__ import annotations

import math
from typing import Any

from PySide6 import QtCore, QtWidgets

from core.frames import Frame
from backend.control_sweep import cruciform_fins
from core.models import FinDeflection, HingeAxis
from gui.charts import HAVE_CHARTS, pg
from gui.theme import CHART_COLOURS

# Columns of the deflection table.
_COLUMNS = ("Name", "Point X", "Point Y", "Point Z", "Dir X", "Dir Y", "Dir Z", "Angle [deg]", "Solid #")


class FinDeflectionTable(QtWidgets.QWidget):
    """Editable list of movable fins: hinge axis (rocket frame), angle, solid."""

    changed = QtCore.Signal()

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.table = QtWidgets.QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(list(_COLUMNS))
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(110)
        self.table.setToolTip(
            "Hinge axes in rocket axes (metres, nose along +Z, origin at the "
            "nose tip). Positive angle turns the fin right-handed about the "
            "axis pointing out of the body: the +Y fin then pushes towards "
            "+X. 'Solid #' is the fin's solid in the STEP file (0-based); "
            "leave it empty to take the solid nearest the axis."
        )
        self.table.itemChanged.connect(lambda *_: self.changed.emit())
        layout.addWidget(self.table)

        row = QtWidgets.QHBoxLayout()
        add = QtWidgets.QPushButton("Add fin")
        add.clicked.connect(lambda: self.add_fin())
        cross = QtWidgets.QPushButton("4 fins (+)")
        cross.setToolTip("Four radial hinges at 0, 90, 180, 270 deg; edit Z and radius")
        cross.clicked.connect(self._add_cruciform)
        remove = QtWidgets.QPushButton("Remove")
        remove.clicked.connect(self._remove_selected)
        for button in (add, cross, remove):
            row.addWidget(button)
        layout.addLayout(row)

    def add_fin(self, fin: FinDeflection | None = None) -> None:
        """Append a row, from a fin or blank."""
        fin = fin or FinDeflection(
            hinge=HingeAxis(
                name=f"fin_{self.table.rowCount() + 1}",
                point=[0.0, 0.05, -0.9],
                direction=[0.0, 1.0, 0.0],
                frame=Frame.ROCKET,
            )
        )
        hinge = fin.hinge.in_frame(Frame.ROCKET) if fin.hinge.frame is not Frame.CAD else fin.hinge
        row = self.table.rowCount()
        self.table.blockSignals(True)
        self.table.insertRow(row)
        values = [hinge.name, *hinge.point, *hinge.direction, fin.angle_deg,
                  "" if fin.solid_index is None else fin.solid_index]
        for column, value in enumerate(values):
            text = f"{value:.6g}" if isinstance(value, float) else str(value)
            self.table.setItem(row, column, QtWidgets.QTableWidgetItem(text))
        self.table.blockSignals(False)
        self.changed.emit()

    def _add_cruciform(self) -> None:
        for fin in cruciform_fins(-0.9, 0.04):
            self.add_fin(fin)

    def _remove_selected(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()}, reverse=True)
        for row in rows or ([self.table.rowCount() - 1] if self.table.rowCount() else []):
            self.table.removeRow(row)
        self.changed.emit()

    def value(self) -> list[FinDeflection]:
        """The table as fin deflections; raises ValueError on a bad cell."""
        fins = []
        for row in range(self.table.rowCount()):
            cells = [
                (self.table.item(row, column).text().strip() if self.table.item(row, column) else "")
                for column in range(len(_COLUMNS))
            ]
            try:
                numbers = [float(text) for text in cells[1:8]]
            except ValueError as error:
                raise ValueError(f"fin row {row + 1}: {error}") from error
            fins.append(
                FinDeflection(
                    hinge=HingeAxis(
                        name=cells[0] or f"fin_{row + 1}",
                        point=numbers[0:3],
                        direction=numbers[3:6],
                        frame=Frame.ROCKET,
                    ),
                    angle_deg=numbers[6],
                    solid_index=int(cells[8]) if cells[8] else None,
                )
            )
        return fins

    def set_value(self, fins: list[FinDeflection]) -> None:
        """Replace the rows."""
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self.table.blockSignals(False)
        for fin in fins:
            self.add_fin(fin)


def _fmt(value: Any, digits: str = "{:.4g}") -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return "undefined" if not math.isfinite(number) else digits.format(number)


def result_rows(result: Any) -> list[tuple[str, str, str]]:
    """(quantity, value, unit) rows describing a result in full."""
    rows: list[tuple[str, str, str]] = []
    add = rows.append
    fx, fy, fz = result.force_rocket_n
    add(("Force X / Y / Z (rocket)", f"{_fmt(fx)} / {_fmt(fy)} / {_fmt(fz)}", "N"))
    mx, my, mz = getattr(result, "moment_rocket_nm", [0.0, 0.0, 0.0])
    point = getattr(result, "moment_reference_rocket_m", [0.0, 0.0, 0.0])
    add(("Moments about", ", ".join(_fmt(v) for v in point), "m (rocket)"))
    add(("Yaw M_x / pitch M_y / roll M_z", f"{_fmt(mx)} / {_fmt(my)} / {_fmt(mz)}", "N m"))
    add(("C_N (pitch-plane normal force)", _fmt(getattr(result, "cn_normal", math.nan)), "-"))
    add(("C_Y (side force)", _fmt(getattr(result, "cy_side", math.nan)), "-"))
    add(("C_m (pitch)", _fmt(getattr(result, "cm_pitch_rocket", math.nan)), "-"))
    add(("C_n (yaw)", _fmt(getattr(result, "cn_yaw", math.nan)), "-"))
    add(("C_l (roll)", _fmt(getattr(result, "cl_roll", math.nan)), "-"))
    cp = result.center_of_pressure_rocket[2]
    add(("Centre of pressure Z", _fmt(cp), "m"))
    margin = getattr(result, "static_margin_cal", None)
    add(("Static margin", _fmt(margin, "{:.2f}") if margin is not None else "needs CG", "cal"))
    for torque in result.hinge_torques:
        marker = f" ({torque.marker})" if getattr(torque, "marker", None) else ""
        add((f"Hinge torque {torque.name}{marker}", _fmt(torque.torque_nm), "N m"))
    for loads in getattr(result, "per_marker", []):
        f = loads.force_rocket_n
        m = loads.moment_rocket_nm
        add((
            f"{loads.marker} force",
            f"{_fmt(f[0])} / {_fmt(f[1])} / {_fmt(f[2])}",
            "N",
        ))
        add((
            f"{loads.marker} moment",
            f"{_fmt(m[0])} / {_fmt(m[1])} / {_fmt(m[2])}",
            "N m",
        ))
    increment = getattr(result, "control_increment", None)
    if increment is not None:
        add(("Control dC_N / dC_m / dC_l",
             f"{_fmt(increment.delta_cn)} / {_fmt(increment.delta_cm_pitch)} / "
             f"{_fmt(increment.delta_cl_roll)}", "-"))
    if getattr(result, "averaged_iterations", 0):
        add(("Averaged over", str(result.averaged_iterations), "iterations"))
        for name, value in result.oscillation_amplitude.items():
            add((f"Oscillation {name}", _fmt(value), "m" if name.endswith("_m") else "-"))
    return rows


class ResultTable(QtWidgets.QTableWidget):
    """Every moment, coefficient and per-surface load of a result."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(0, 3, parent)
        self.setHorizontalHeaderLabels(["Quantity", "Value", "Unit"])
        self.verticalHeader().setVisible(False)
        self.horizontalHeader().setStretchLastSection(True)
        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)

    def show_result(self, result: Any) -> None:
        rows = result_rows(result)
        self.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, text in enumerate(values):
                self.setItem(row, column, QtWidgets.QTableWidgetItem(text))
        self.resizeColumnToContents(0)


class ControlSweepChart(QtWidgets.QWidget):
    """Centre of pressure against alpha and coefficients against delta."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QtWidgets.QLabel("Run a fin deflection sweep to see its curves.")
        self.summary.setObjectName("hint")
        self.summary.setWordWrap(True)
        if HAVE_CHARTS:
            row = QtWidgets.QHBoxLayout()
            self.cp_plot = pg.PlotWidget(title="Centre of pressure behind the nose")
            self.cp_plot.setLabel("bottom", "alpha [deg]")
            self.cp_plot.setLabel("left", "x_cp [m]")
            self.cp_plot.addLegend()
            self.delta_plot = pg.PlotWidget(title="Coefficients against deflection")
            self.delta_plot.setLabel("bottom", "delta [deg]")
            self.delta_plot.addLegend()
            row.addWidget(self.cp_plot)
            row.addWidget(self.delta_plot)
            layout.addLayout(row, 1)
        else:  # pragma: no cover - optional dependency
            self.cp_plot = self.delta_plot = None
        layout.addWidget(self.summary)

    def show_sweep(self, sweep: Any) -> None:
        """Draw a ControlSweepResult."""
        derivatives = sweep.derivatives()["per_degree"]
        parts = [
            f"{key} = {value:.4g}/deg"
            for key, value in derivatives.items()
            if math.isfinite(value) and not key.startswith("CY")
        ]
        self.summary.setText(
            f"{sweep.mode} sweep: " + ("; ".join(parts) if parts else "no derivative available")
        )
        if self.cp_plot is None:
            return
        self.cp_plot.clear()
        self.delta_plot.clear()
        for index, (label, curve) in enumerate(sweep.cp_vs_alpha().items()):
            if curve["alpha_deg"]:
                self.cp_plot.plot(
                    curve["alpha_deg"], curve["cp_behind_nose_m"],
                    pen=CHART_COLOURS[index % len(CHART_COLOURS)], symbol="o",
                    name=f"delta {label}",
                )
        base_alpha = min(sweep.alphas_deg, key=abs)
        points = sorted(
            (p for p in sweep.points if p.result is not None and p.alpha_deg == base_alpha),
            key=lambda p: p.delta_deg,
        )
        deltas = [p.delta_deg for p in points]
        for index, (name, attribute) in enumerate(
            (("C_N", "cn_normal"), ("C_m", "cm_pitch_rocket"), ("C_n", "cn_yaw"), ("C_l", "cl_roll"))
        ):
            values = [getattr(p.result, attribute) for p in points]
            if values:
                self.delta_plot.plot(
                    deltas, values, pen=CHART_COLOURS[index % len(CHART_COLOURS)],
                    symbol="o", name=name,
                )
