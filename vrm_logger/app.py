from __future__ import annotations

import argparse
import csv
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from queue import Queue

import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets
from serial.tools import list_ports

def _bootstrap_common_imports() -> None:
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))


def _assets_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "assets"  # type: ignore[attr-defined]
    return asset_directory(
        "vrm_logger_assets",
        Path(__file__).resolve().parent.parent / "assets",
    )


_bootstrap_common_imports()

from .archive import archive_and_commit
from .config import AppConfig, _auto_find_ini, load_config, read_calibration_from_ini, save_config
from .designs import DesignHooks, DesignSpec, get_design, resolve_design, resolve_theme
from .designs.umn_soft import (
    current_theme as current_umn_theme,
    restore_workspace_layout,
    save_workspace_layout,
    switch_workspace_view,
)
from .history_view import HistoryView
from .models import MeasurementSample, normalize_display_unit
from .session_manifest import load_handoff_context, write_vrm_output_manifest
from .squid_serial import SimulatedSquidClient, SquidCommunicationError, SquidSerialClient
from rapidpy_common.ui import apply_liquid_glass_theme, apply_window_bounds_guard, set_app_icon, workspace_window_size
from rapidpy_common.resources import asset_directory
from rapidpy_common.paths import absolute_io_path


class AbsoluteTimeAxis(pg.AxisItem):
    """Top x-axis that displays wall-clock datetime from elapsed-second x values."""

    def __init__(self) -> None:
        super().__init__(orientation="top")
        self._session_start: float = 0.0
        tick_font = QtGui.QFont()
        tick_font.setPointSize(8)
        self.setStyle(tickFont=tick_font, autoExpandTextSpace=False)

    def set_session_start(self, epoch: float) -> None:
        self._session_start = epoch
        self.picture = None  # force redraw
        self.update()

    def tickStrings(self, values: list, scale: float, spacing: float) -> list[str]:
        if not self._session_start:
            return [""] * len(values)
        try:
            span = abs(self.range[1] - self.range[0])
        except Exception:
            span = spacing * max(len(values), 1)
        out = []
        for v in values:
            dt = datetime.fromtimestamp(self._session_start + v)
            if span < 120:          # < 2 min  → HH:MM:SS
                out.append(dt.strftime("%H:%M:%S"))
            elif span < 7_200:      # < 2 h    → HH:MM
                out.append(dt.strftime("%H:%M"))
            elif span < 172_800:    # < 2 days → HH:MM\nMon DD
                out.append(dt.strftime("%H:%M\n%b %d"))
            else:                   # ≥ 2 days → Mon DD\nYYYY
                out.append(dt.strftime("%b %d\n%Y"))
        return out


class AcquisitionWorker(QtCore.QObject):
    sample_ready = QtCore.Signal(object)
    status = QtCore.Signal(str)
    failed = QtCore.Signal(str)
    finished = QtCore.Signal()

    def __init__(
        self,
        client: SquidSerialClient | SimulatedSquidClient,
        interval_s: float,
        spacing_mode: str,
        parent: QtCore.QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._interval_s = max(interval_s, 0.05)
        self._spacing_mode = spacing_mode
        self._running = True
        self._stop_event = threading.Event()

    @QtCore.Slot()
    def run(self) -> None:
        started = time.monotonic()
        wait_s = self._interval_s
        self._stop_event.clear()
        self.status.emit("Acquisition started.")

        while self._running:
            # Interruptible sleep: wakes immediately when stop() is called
            if self._stop_event.wait(timeout=wait_s):
                break
            if not self._running:
                break

            elapsed = time.monotonic() - started
            try:
                x, y, z = self._client.read_xyz_volts()
            except (SquidCommunicationError, OSError) as exc:
                self.failed.emit(str(exc))
                break

            self.sample_ready.emit(
                MeasurementSample(
                    time_s=elapsed,
                    x_volts=x,
                    y_volts=y,
                    z_volts=z,
                )
            )

            if self._spacing_mode == "Log":
                wait_s = max(wait_s * self._interval_s, 0.05)
            else:
                wait_s = self._interval_s

        self.status.emit("Acquisition stopped.")
        self.finished.emit()

    def stop(self) -> None:
        self._running = False
        self._stop_event.set()  # wake the interruptible sleep immediately


def _run_archive_jobs(jobs: Queue[tuple[Path, str] | None], report: Callable[[str], None]) -> None:
    while (job := jobs.get()) is not None:
        message = archive_and_commit(*job)
        try:
            report(message)
        except RuntimeError:
            pass  # The window may have been destroyed after the shutdown timeout.


class MainWindow(QtWidgets.QMainWindow):
    MAX_POINTS = 2500
    _archive_result = QtCore.Signal(str)

    def __init__(
        self,
        *,
        design: DesignSpec | int | str | None = None,
        theme: str | None = None,
        force_simulated: bool = False,
        persist_layout: bool = True,
    ) -> None:
        super().__init__()
        self._design: DesignSpec | None = get_design(design)
        self._initial_theme: str | None = theme
        self._persist_layout: bool = bool(persist_layout)
        self._design_hooks: DesignHooks | None = None
        self.history_view: HistoryView | None = None
        self._active_view: str = "live"
        self._closing: bool = False
        self.setWindowTitle("RapidPy VRM Logger")
        if self._design is None:
            compact_font = QtGui.QFont(self.font())
            compact_size = compact_font.pointSizeF()
            if compact_size > 0:
                compact_font.setPointSizeF(max(8.0, compact_size - 1.5))
                self.setFont(compact_font)
        self._assets_dir = _assets_dir()

        self._handoff = load_handoff_context()
        self._simulated = force_simulated or (self._handoff.get("nocomm") is True)
        self._client: SquidSerialClient | SimulatedSquidClient | None = None
        if self._simulated:
            self.setWindowTitle("RapidPy VRM Logger — Simulated")
            self._client = SimulatedSquidClient()
        elif self._handoff["association_status"] != "invalid":
            self._client = SquidSerialClient()
        self._config = load_config() if self._client is not None and not self._simulated else AppConfig()
        self._thread: QtCore.QThread | None = None
        self._worker: AcquisitionWorker | None = None
        self._csv_handle = None
        self._csv_writer = None
        self._session_record: dict[str, object] | None = None
        self._archive_jobs: Queue[tuple[Path, str] | None] = Queue()
        self._archive_thread: threading.Thread | None = None
        self._archive_result.connect(self._append_console, QtCore.Qt.ConnectionType.QueuedConnection)

        self._baseline_raw: tuple[float, float, float] | None = None
        self._session_start_epoch: float = 0.0

        self._time = deque(maxlen=self.MAX_POINTS)
        # These buffers always hold baseline-subtracted volts.
        self._x_vals = deque(maxlen=self.MAX_POINTS)
        self._y_vals = deque(maxlen=self.MAX_POINTS)
        self._z_vals = deque(maxlen=self.MAX_POINTS)

        self._build_ui()
        self._apply_style()
        self._load_into_widgets()
        self.unit_combo.currentTextChanged.connect(self._refresh_plot_units)
        for spin in (self.cal_x, self.cal_y, self.cal_z, self.range_fact_spin):
            spin.valueChanged.connect(self._refresh_plot_units)
        self._refresh_plot_units()
        self._mount_history_view()
        if self._simulated or self._client is None:
            for widget in (self.port_combo, self.refresh_btn, self.connect_btn, self.disconnect_btn):
                widget.setEnabled(False)
        if self._simulated:
            self._set_status("Simulated SQUID ready. Take a baseline to begin.")
        elif self._client is None:
            self.baseline_btn.setEnabled(False)
            self._set_status(f"VRM launch blocked. {self._handoff['error']}")

        # resize() must come after _build_ui() so it isn't overridden by
        # the window's computed minimum size hint during the first show.
        if self._design is not None:
            self.setMinimumSize(960, 640)
            self.resize(1320, 840)
            if self._design.slug == "umn_soft" and self._persist_layout:
                restore_workspace_layout(self)
                if self.isMaximized() or self.isFullScreen():
                    self.showNormal()
                screen = QtWidgets.QApplication.primaryScreen()
                if screen is not None:
                    avail = screen.availableGeometry()
                    max_w, max_h = workspace_window_size(avail, (self.width(), self.height()))
                    if self.width() > max_w or self.height() > max_h:
                        self.resize(max_w, max_h)
        else:
            self.setMinimumSize(1160, 760)
            self.resize(1320, 864)

    @property
    def active_view(self) -> str:
        return self._active_view

    def _history_root_dir(self) -> Path:
        raw = self.file_edit.text().strip() if hasattr(self, "file_edit") else ""
        if not raw:
            raw = (self._config.output_file or "").strip()
        if not raw:
            return Path.cwd()
        path = Path(raw)
        if path.exists() and path.is_dir():
            return path
        parent = path.parent
        if str(parent) in ("", "."):
            return Path.cwd()
        return parent

    def _mount_history_view(self) -> None:
        if (
            self._design is None
            or self._design.slug != "umn_soft"
            or not hasattr(self, "_view_stack")
        ):
            return
        self.history_view = HistoryView(
            self._history_root_dir(),
            self._config.archive_dir,
            theme=current_umn_theme(self),
            include_simulated=self._simulated,
            show_theme_toggle=False,
            show_header_bar=False,
            auto_refresh=False,
            persist_layout=False,
            persist_mode=self._persist_layout,
            current_calibration=self._current_calibration,
            parent=self._view_stack,
        )
        self.history_view.set_display_unit(self.display_unit())
        self.history_view.unit_combo.currentTextChanged.connect(self.set_display_unit)
        self._view_stack.addWidget(self.history_view)

    def set_display_unit(self, unit: str) -> None:
        self.unit_combo.setCurrentText(normalize_display_unit(unit))

    def display_unit(self) -> str:
        return self.unit_combo.currentText()

    def set_active_view(self, view_name: str) -> None:
        if self.history_view is None or not hasattr(self, "_view_stack"):
            return
        selected = switch_workspace_view(self, view_name)
        self._active_view = selected
        if selected == "history":
            self.history_view.set_root_dir(self._history_root_dir())
            self.history_view.set_archive_dir(self._config.archive_dir)
            self.history_view.refresh()

    def _on_session_finalized(self, manifest_path: Path) -> None:
        if self._design_hooks and self._design_hooks.on_session_finalized:
            self._design_hooks.on_session_finalized(manifest_path)
        if self.history_view is not None and not self._closing:
            self.history_view.set_root_dir(self._history_root_dir())
            self.history_view.set_archive_dir(self._config.archive_dir)
            self.history_view.refresh()

    def _build_ui(self) -> None:
        if self._design is not None:
            self._design_hooks = self._design.build_ui(self, AbsoluteTimeAxis())
            return

        root = QtWidgets.QWidget()
        self.setCentralWidget(root)

        outer_layout = QtWidgets.QHBoxLayout(root)
        outer_layout.setContentsMargins(10, 10, 10, 10)
        outer_layout.setSpacing(0)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        outer_layout.addWidget(splitter)

        left_scroll = QtWidgets.QScrollArea()
        left_scroll.setObjectName("panelScroll")
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # Cap the minimum height so this scroll area does not force the window
        # to be as tall as all its content. The form will scroll instead.
        left_scroll.setMinimumHeight(100)
        left_scroll.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )

        left_host = QtWidgets.QWidget()
        left_host_layout = QtWidgets.QVBoxLayout(left_host)
        left_host_layout.setContentsMargins(0, 0, 6, 0)
        left_host_layout.setSpacing(0)

        controls_card = QtWidgets.QFrame()
        controls_card.setObjectName("card")
        controls_card.setMinimumWidth(260)
        controls_card.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        controls_layout = QtWidgets.QVBoxLayout(controls_card)
        controls_layout.setContentsMargins(12, 12, 12, 12)
        controls_layout.setSpacing(6)

        title = QtWidgets.QLabel("VRM Decay Logger")
        title.setObjectName("title")
        subtitle = QtWidgets.QLabel("Simulated SQUID · CSV output under SIMULATED" if self._simulated
                                    else "Three-axis SQUID live view + CSV logging")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        controls_layout.addWidget(title)
        controls_layout.addWidget(subtitle)

        self.port_combo = QtWidgets.QComboBox()
        self.refresh_btn = QtWidgets.QPushButton("Refresh Ports")
        self.connect_btn = QtWidgets.QPushButton("Connect")
        self.connect_btn.setObjectName("accent")
        self.disconnect_btn = QtWidgets.QPushButton("Disconnect")

        self.interval_spin = QtWidgets.QDoubleSpinBox()
        self.interval_spin.setRange(0.05, 3600.0)
        self.interval_spin.setDecimals(3)
        self.interval_spin.setSuffix(" s")

        self.read_delay_spin = QtWidgets.QDoubleSpinBox()
        self.read_delay_spin.setRange(0.0, 60.0)
        self.read_delay_spin.setDecimals(3)
        self.read_delay_spin.setSuffix(" s")
        self.read_delay_spin.setEnabled(not self._simulated)

        self.spacing_combo = QtWidgets.QComboBox()
        self.spacing_combo.addItems(["Linear", "Log"])

        self.unit_combo = QtWidgets.QComboBox()
        self.unit_combo.addItems(["Volts", "Moment"])

        self.cal_x = QtWidgets.QDoubleSpinBox()
        self.cal_y = QtWidgets.QDoubleSpinBox()
        self.cal_z = QtWidgets.QDoubleSpinBox()
        for spin in (self.cal_x, self.cal_y, self.cal_z):
            spin.setRange(-1_000_000.0, 1_000_000.0)
            spin.setDecimals(6)

        self.range_fact_spin = QtWidgets.QDoubleSpinBox()
        self.range_fact_spin.setRange(1e-12, 1.0)
        self.range_fact_spin.setDecimals(8)
        self.range_fact_spin.setSingleStep(1e-6)
        self.ini_path_edit = QtWidgets.QLineEdit()
        self.ini_path_edit.setPlaceholderText("Path to Paleomag_v3.INI")
        self.load_ini_btn = QtWidgets.QPushButton("Load from INI")

        self.baseline_btn = QtWidgets.QPushButton("Take Baseline")
        self.baseline_btn.setObjectName("accent")
        self.baseline_x_label = QtWidgets.QLabel("X: --")
        self.baseline_y_label = QtWidgets.QLabel("Y: --")
        self.baseline_z_label = QtWidgets.QLabel("Z: --")

        self.file_edit = QtWidgets.QLineEdit()
        self.browse_btn = QtWidgets.QPushButton("Choose CSV")

        self.start_btn = QtWidgets.QPushButton("Start Logging")
        self.start_btn.setObjectName("accent")
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setEnabled(False)

        form = QtWidgets.QFormLayout()
        form.setLabelAlignment(QtCore.Qt.AlignLeft)
        form.setFormAlignment(QtCore.Qt.AlignTop)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(5)

        port_row = QtWidgets.QHBoxLayout()
        port_row.addWidget(self.port_combo, stretch=1)
        port_row.addWidget(self.refresh_btn)
        form.addRow("Serial Port", port_row)

        conn_row = QtWidgets.QHBoxLayout()
        conn_row.addWidget(self.connect_btn)
        conn_row.addWidget(self.disconnect_btn)
        form.addRow("Connection", conn_row)

        form.addRow("Interval", self.interval_spin)
        form.addRow("SQUID settle per reading", self.read_delay_spin)
        form.addRow("Step Scale", self.spacing_combo)
        form.addRow("Display Units", self.unit_combo)
        form.addRow("X Calibration", self.cal_x)
        form.addRow("Y Calibration", self.cal_y)
        form.addRow("Z Calibration", self.cal_z)
        form.addRow("Range Factor", self.range_fact_spin)

        ini_row = QtWidgets.QHBoxLayout()
        ini_row.addWidget(self.ini_path_edit, stretch=1)
        ini_row.addWidget(self.load_ini_btn)
        form.addRow("Cal INI File", ini_row)

        file_row = QtWidgets.QHBoxLayout()
        file_row.addWidget(self.file_edit, stretch=1)
        file_row.addWidget(self.browse_btn)
        form.addRow("CSV Output", file_row)

        controls_layout.addLayout(form)

        actions = QtWidgets.QHBoxLayout()
        actions.addWidget(self.start_btn)
        actions.addWidget(self.stop_btn)
        controls_layout.addLayout(actions)

        # ---- Baseline section ----
        sep = QtWidgets.QFrame()
        sep.setFrameShape(QtWidgets.QFrame.Shape.HLine)
        sep.setStyleSheet("color: rgba(122,2,25,0.2);")
        controls_layout.addWidget(sep)

        baseline_header = QtWidgets.QHBoxLayout()
        baseline_lbl = QtWidgets.QLabel("Baseline")
        baseline_lbl.setObjectName("consoleTitle")
        baseline_header.addWidget(baseline_lbl)
        baseline_header.addStretch()
        baseline_header.addWidget(self.baseline_btn)
        controls_layout.addLayout(baseline_header)

        baseline_bar = QtWidgets.QHBoxLayout()
        for lbl in (self.baseline_x_label, self.baseline_y_label, self.baseline_z_label):
            lbl.setObjectName("valuePill")
            lbl.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Expanding,
                QtWidgets.QSizePolicy.Policy.Preferred,
            )
            baseline_bar.addWidget(lbl)
        controls_layout.addLayout(baseline_bar)

        self.status_label = QtWidgets.QLabel("Idle")
        self.status_label.setObjectName("status")
        self.status_label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        controls_layout.addWidget(self.status_label)

        console_title = QtWidgets.QLabel("Console")
        console_title.setObjectName("consoleTitle")
        controls_layout.addWidget(console_title)
        self.console_output = QtWidgets.QPlainTextEdit()
        self.console_output.setReadOnly(True)
        self.console_output.setMinimumHeight(80)
        self.console_output.setObjectName("console")
        self.console_output.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        controls_layout.addWidget(self.console_output, stretch=1)

        view_card = QtWidgets.QFrame()
        view_card.setObjectName("card")
        view_card.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        view_layout = QtWidgets.QVBoxLayout(view_card)
        view_layout.setContentsMargins(10, 10, 10, 10)
        view_layout.setSpacing(6)

        self._abs_axis = AbsoluteTimeAxis()
        self.plot = pg.PlotWidget(axisItems={"top": self._abs_axis})
        self.plot.setBackground("#f8f3e8")
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.getPlotItem().showAxis("top")
        _lbl_style = {"font-size": "13pt", "color": "#615250"}
        self.plot.setLabel("left", "Signal", **_lbl_style)
        self.plot.setLabel("bottom", "Time (s)", **_lbl_style)
        self.plot.getAxis("left").setPen(pg.mkPen("#766865", width=1))
        self.plot.getAxis("left").setTextPen(pg.mkPen("#615250"))
        self.plot.getAxis("bottom").setPen(pg.mkPen("#766865", width=1))
        self.plot.getAxis("bottom").setTextPen(pg.mkPen("#615250"))
        self.plot.addLegend(offset=(8, 8))
        view_box = self.plot.getViewBox()
        view_box.enableAutoRange(axis=pg.ViewBox.XAxis, enable=True)
        view_box.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)

        self.curve_x = self.plot.plot([], [], pen=pg.mkPen("#7A0219", width=2.2), name="X")
        self.curve_y = self.plot.plot([], [], pen=pg.mkPen("#FFCD34", width=2.2), name="Y")
        self.curve_z = self.plot.plot([], [], pen=pg.mkPen("#3a3231", width=2.2), name="Z")

        # Snap-to-point tooltip on hover
        self._mouse_proxy = pg.SignalProxy(
            self.plot.scene().sigMouseMoved, rateLimit=30, slot=self._on_mouse_moved
        )

        value_bar = QtWidgets.QHBoxLayout()
        self.value_x = QtWidgets.QLabel("X: --")
        self.value_y = QtWidgets.QLabel("Y: --")
        self.value_z = QtWidgets.QLabel("Z: --")
        for widget in (self.value_x, self.value_y, self.value_z):
            widget.setObjectName("valuePill")
            widget.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Expanding,
                QtWidgets.QSizePolicy.Policy.Preferred,
            )
            value_bar.addWidget(widget)

        view_layout.addWidget(self.plot, stretch=1)
        view_layout.addLayout(value_bar)

        left_host_layout.addWidget(controls_card)
        left_scroll.setWidget(left_host)
        splitter.addWidget(left_scroll)
        splitter.addWidget(view_card)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([560, 760])

        # Subtle card shadow to mimic layered liquid-glass depth.
        self._apply_card_shadow(controls_card)
        self._apply_card_shadow(view_card)

        self.refresh_btn.clicked.connect(self._refresh_ports)
        self.connect_btn.clicked.connect(self._connect)
        self.disconnect_btn.clicked.connect(self._disconnect)
        self.browse_btn.clicked.connect(self._pick_output_file)
        self.start_btn.clicked.connect(self._start_logging)
        self.stop_btn.clicked.connect(self._stop_logging)
        self.load_ini_btn.clicked.connect(self._load_ini_calibration)
        self.baseline_btn.clicked.connect(self._take_baseline)
        self.start_btn.setEnabled(False)  # Requires baseline first

    def _apply_style(self) -> None:
        if self._design is not None:
            self._design.apply_style(self)
            return

        app = QtWidgets.QApplication.instance()
        if app is None:
            return

        apply_liquid_glass_theme(app)
        app.setStyleSheet(
            app.styleSheet()
            + """
            QLabel#consoleTitle {
                color: #7A0219;
                font-weight: 720;
            }
            QSplitter::handle {
                background: rgba(122, 2, 25, 0.18);
                border-radius: 4px;
            }
            QSplitter::handle:hover {
                background: rgba(122, 2, 25, 0.35);
            }
            QPlainTextEdit#console {
                background: rgba(255, 248, 240, 0.95);
                color: #1a1410;
                border-radius: 14px;
                border: 1px solid rgba(122, 2, 25, 0.28);
                padding: 8px;
                selection-background-color: #7A0219;
                selection-color: #ffffff;
            }
            """
        )

    def _apply_card_shadow(self, card: QtWidgets.QFrame) -> None:
        shadow = QtWidgets.QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(34)
        shadow.setOffset(0, 10)
        shadow.setColor(QtGui.QColor(35, 25, 25, 48))
        card.setGraphicsEffect(shadow)

    def _load_into_widgets(self) -> None:
        self._refresh_ports()
        self.interval_spin.setValue(self._config.interval_s)
        self.read_delay_spin.setValue(self._config.read_delay_s)
        self.spacing_combo.setCurrentText(self._config.spacing_mode)
        self.unit_combo.setCurrentText(self._config.display_unit)
        self.cal_x.setValue(self._config.calibration_x)
        self.cal_y.setValue(self._config.calibration_y)
        self.cal_z.setValue(self._config.calibration_z)
        self.range_fact_spin.setValue(self._config.range_fact)
        self.ini_path_edit.setText(self._config.ini_path)
        self.file_edit.setText(self._config.output_file)
        if self._simulated:
            intended = self._handoff.get("intended_output_dir")
            if isinstance(intended, str) and intended.strip():
                self.file_edit.setText(str(Path(intended) / "vrm_log.csv"))

        # Auto-detect and apply INI calibration on first launch
        if self._client is not None and not self._simulated and not self._config.ini_path:
            auto_ini = _auto_find_ini()
            if auto_ini is not None:
                self.ini_path_edit.setText(str(auto_ini))
                self._apply_ini_calibration(auto_ini)

        if self._config.window_geometry:
            self.restoreGeometry(QtCore.QByteArray.fromHex(self._config.window_geometry.encode("ascii")))
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        screen = QtWidgets.QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            max_w, max_h = workspace_window_size(avail, (self.width(), self.height()))
            if self.width() > max_w or self.height() > max_h:
                self.resize(max_w, max_h)

    def _refresh_ports(self) -> None:
        if self._client is None or self._simulated:
            return
        current = self.port_combo.currentText()
        self.port_combo.clear()
        ports = sorted(p.device for p in list_ports.comports())
        self.port_combo.addItems(ports)

        preferred = self._config.port or current
        if preferred and preferred in ports:
            self.port_combo.setCurrentText(preferred)

    def _set_status(self, message: str) -> None:
        self.status_label.setText(message)
        self._append_console(message)
        if self._design_hooks and self._design_hooks.on_status_changed:
            self._design_hooks.on_status_changed(message)

    @QtCore.Slot(str)
    def _append_console(self, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        self.console_output.appendPlainText(f"[{timestamp}] {message}")

    def _connect(self) -> None:
        if self._client is None or self._simulated or self._thread is not None:
            return
        port = self.port_combo.currentText().strip()
        if not port:
            QtWidgets.QMessageBox.warning(self, "Missing Port", "Choose a serial port first.")
            return

        try:
            self._client.connect(port=port, timeout=1.0)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Connection Error", str(exc))
            return

        self._set_status(f"Connected to {port} at 1200,N,8,1")
        if self._design_hooks and self._design_hooks.on_connection_changed:
            self._design_hooks.on_connection_changed(True)

    def _disconnect(self) -> None:
        if self._client is None or self._simulated:
            return
        if self._thread is not None:
            QtWidgets.QMessageBox.information(
                self,
                "Acquisition Running",
                "Stop acquisition before disconnecting.",
            )
            return
        self._client.disconnect()
        self._baseline_raw = None
        self.baseline_x_label.setText("X: --")
        self.baseline_y_label.setText("Y: --")
        self.baseline_z_label.setText("Z: --")
        self.start_btn.setEnabled(False)
        self._set_status("Disconnected")
        if self._design_hooks and self._design_hooks.on_baseline_updated:
            self._design_hooks.on_baseline_updated(None, self.unit_combo.currentText())
        if self._design_hooks and self._design_hooks.on_connection_changed:
            self._design_hooks.on_connection_changed(False)

    def _pick_output_file(self) -> None:
        current = self.file_edit.text().strip() or "vrm_log.csv"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self,
            "Choose CSV Output",
            current,
            "CSV Files (*.csv)",
        )
        if path:
            self.file_edit.setText(path)

    def _take_baseline(self) -> None:
        """Take a single SQUID reading and store it as the baseline."""
        if self._client is None or not self._client.is_connected:
            QtWidgets.QMessageBox.warning(self, "Not Connected", "Connect to SQUID serial port first.")
            return
        if self._worker is not None:
            QtWidgets.QMessageBox.warning(self, "Acquisition Running",
                "Stop acquisition before taking a new baseline.")
            return

        self.baseline_btn.setEnabled(False)
        self._set_status("Taking baseline reading…")
        QtWidgets.QApplication.processEvents()
        try:
            if self._simulated:
                x, y, z = self._client.take_baseline()
            else:
                self._client.read_delay_s = self.read_delay_spin.value()
                x, y, z = self._client.read_xyz_volts()
        except Exception as exc:
            self._set_status(f"Baseline error: {exc}")
            self.baseline_btn.setEnabled(True)
            return

        self._baseline_raw = (x, y, z)
        self._update_baseline_labels()
        unit = self.unit_combo.currentText()
        self._set_status(
            f"Baseline taken — X:{x:+.4g}  Y:{y:+.4g}  Z:{z:+.4g} V  (displayed in {unit})"
        )
        self.baseline_btn.setEnabled(True)
        self.start_btn.setEnabled(True)

    def _load_ini_calibration(self) -> None:
        """Browse for (or use existing) INI path and load calibration."""
        current = self.ini_path_edit.text().strip()
        if not current or not Path(current).exists():
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Open Paleomag INI File", current or "", "INI Files (*.INI *.ini)"
            )
            if not path:
                return
            self.ini_path_edit.setText(path)
        self._apply_ini_calibration(Path(self.ini_path_edit.text().strip()))

    def _apply_ini_calibration(self, ini_path: Path) -> None:
        result = read_calibration_from_ini(ini_path)
        if result is None:
            QtWidgets.QMessageBox.warning(self, "INI Load Failed",
                f"Could not read [MagnetometerCalibration] from:\n{ini_path}")
            return
        xcal, ycal, zcal, rfact = result
        self.cal_x.setValue(xcal)
        self.cal_y.setValue(ycal)
        self.cal_z.setValue(zcal)
        self.range_fact_spin.setValue(rfact)
        self._append_console(
            f"Loaded calibration from INI: X={xcal}, Y={ycal}, Z={zcal}, RangeFact={rfact:.2e}"
        )

    def _start_logging(self) -> None:
        if self._thread is not None:
            return
        if self._client is None or not self._client.is_connected:
            QtWidgets.QMessageBox.warning(self, "Not Connected", "Connect to SQUID serial first.")
            return

        if self._baseline_raw is None:
            QtWidgets.QMessageBox.warning(self, "No Baseline",
                "Take a baseline reading before starting VRM logging.")
            return

        output_path = Path(self.file_edit.text().strip())
        if not output_path.name or output_path.name == "..":
            QtWidgets.QMessageBox.warning(self, "Output Missing", "Choose a CSV output path.")
            return

        # --- CSV exists check ---
        append_to_existing = False
        overwrite = False
        target = absolute_io_path(output_path)
        if not self._simulated and target.exists() and target.stat().st_size > 0:
            dlg = QtWidgets.QMessageBox(self)
            dlg.setWindowTitle("CSV File Already Exists")
            dlg.setText(f"<b>{output_path.name}</b> already exists.")
            dlg.setInformativeText("Append, overwrite, or choose a different file name?")
            append_btn = dlg.addButton("Append", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
            overwrite_btn = dlg.addButton("Overwrite", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
            new_btn = dlg.addButton("Choose New Name", QtWidgets.QMessageBox.ButtonRole.ActionRole)
            dlg.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
            dlg.setDefaultButton(append_btn)
            dlg.exec()
            clicked = dlg.clickedButton()
            if clicked is None or clicked.text() == "Cancel":
                return
            if clicked is new_btn:
                path, _ = QtWidgets.QFileDialog.getSaveFileName(
                    self, "Choose New CSV Output", str(output_path), "CSV Files (*.csv)"
                )
                if not path:
                    return
                self.file_edit.setText(path)
                output_path = Path(path)
            elif clicked is overwrite_btn:
                overwrite = True
            else:
                append_to_existing = True

        try:
            session_id = str(uuid.uuid4())
            if self._simulated:
                simulated_dir = output_path.parent.resolve() / "SIMULATED"
                directory = absolute_io_path(simulated_dir)
                if directory.resolve() != directory:
                    raise ValueError("Choose an output folder with a local SIMULATED directory.")
                output_path = simulated_dir / session_id / f"{output_path.stem}.csv"
            target = absolute_io_path(output_path)
            target.parent.mkdir(parents=True, exist_ok=not self._simulated)
            is_new_file = not append_to_existing
            open_mode = "x" if self._simulated else ("w" if overwrite else "a")
            self._csv_handle = target.open(open_mode, newline="", encoding="utf-8")
            self._csv_writer = csv.writer(self._csv_handle)
            if is_new_file:
                self._csv_writer.writerow(
                    [
                        "time_s",
                        "datetime_local",
                        "x_volts",
                        "y_volts",
                        "z_volts",
                        "x_baseline_v",
                        "y_baseline_v",
                        "z_baseline_v",
                        "x_display",
                        "y_display",
                        "z_display",
                        "display_unit",
                    ]
                )
        except (OSError, ValueError) as exc:
            if self._csv_handle is not None:
                self._csv_handle.close()
                self._csv_handle = self._csv_writer = None
            QtWidgets.QMessageBox.critical(self, "File Error", str(exc))
            return

        self._session_start_epoch = time.time()
        self._abs_axis.set_session_start(self._session_start_epoch)
        handoff_context = self._handoff
        run_association = str(
            handoff_context.get("run_association_status", "unassociated")
        )
        if run_association != "associated":
            self._append_console(
                "VRM session is not associated with a validated main-app run: "
                + str(
                    handoff_context.get("error")
                    or handoff_context.get("reason")
                    or "the launch context contains no run_id"
                )
            )
        self._session_record = {
            "session_id": session_id,
            "output_path": output_path,
            "write_mode": (
                "overwrite" if overwrite else "append" if append_to_existing else "new"
            ),
            "row_count": 0,
            "outcome": "operator_stopped",
            "error": "",
            "interval_s": float(self.interval_spin.value()),
            "spacing_mode": self.spacing_combo.currentText(),
            "display_unit": self.display_unit(),
            "baseline_volts": tuple(self._baseline_raw),
            "calibration": {
                "x": float(self.cal_x.value()),
                "y": float(self.cal_y.value()),
                "z": float(self.cal_z.value()),
                "range_factor": float(self.range_fact_spin.value()),
            },
            "handoff_context": handoff_context,
            "device_port": "" if self._simulated else self.port_combo.currentText().strip(),
        }

        self._time.clear()
        self._x_vals.clear()
        self._y_vals.clear()
        self._z_vals.clear()
        self._render_series(self.display_unit(), reset_view=True)
        for label, axis in zip((self.value_x, self.value_y, self.value_z), "XYZ"):
            label.setText(f"{axis}: --")
        if self._design_hooks and self._design_hooks.on_reset_plot:
            self._design_hooks.on_reset_plot()

        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.baseline_btn.setEnabled(False)
        self.read_delay_spin.setEnabled(False)
        if not self._simulated:
            self._client.read_delay_s = self.read_delay_spin.value()
        if self._design_hooks and self._design_hooks.on_logging_state_changed:
            self._design_hooks.on_logging_state_changed(True)

        self._thread = QtCore.QThread(self)
        self._worker = AcquisitionWorker(
            client=self._client,
            interval_s=self.interval_spin.value(),
            spacing_mode=self.spacing_combo.currentText(),
        )
        self._worker.moveToThread(self._thread)

        self._thread.started.connect(self._worker.run)
        self._worker.sample_ready.connect(self._handle_sample)
        self._worker.failed.connect(self._handle_worker_error)
        self._worker.status.connect(self._set_status)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._worker_finished)
        self._thread.finished.connect(self._thread.deleteLater)

        self._thread.start()
        self._append_console(f"Logging to {output_path}")

    def _stop_logging(self) -> None:
        if self._worker is not None:
            self.stop_btn.setEnabled(False)  # immediate visual feedback
            self._append_console("Stopping acquisition…")
            self._worker.stop()

    def _finalize_session(self) -> None:
        """Publish immutable session evidence only after the CSV is closed."""

        record = self._session_record
        if record is None:
            return
        self._session_record = None
        try:
            row_count = int(record["row_count"])
            provenance = "simulated" if self._simulated else "live_hardware"
            manifest_path = write_vrm_output_manifest(
                record["output_path"],
                session_start_epoch=self._session_start_epoch,
                session_end_epoch=time.time(),
                session_id=str(record["session_id"]),
                outcome=str(record["outcome"]),
                row_count=row_count,
                write_mode=str(record["write_mode"]),
                interval_s=float(record["interval_s"]),
                spacing_mode=str(record["spacing_mode"]),
                display_unit=str(record["display_unit"]),
                baseline_volts=record["baseline_volts"],
                calibration=record["calibration"],
                handoff_context=record["handoff_context"],
                device_port=str(record["device_port"]),
                provenance=provenance,
                error=str(record["error"]),
            )
            self._append_console(f"Finalized VRM session manifest: {manifest_path}")
        except Exception as exc:
            self._append_console(f"VRM session manifest could not be finalized: {exc}")
            return

        if provenance == "live_hardware" and row_count > 0:
            try:
                if archive_dir := self._config.archive_dir.strip():
                    if self._archive_thread is None:
                        worker = threading.Thread(
                            target=_run_archive_jobs,
                            args=(self._archive_jobs, self._archive_result.emit),
                            name="VRM archive",
                            daemon=True,
                        )
                        worker.start()
                        self._archive_thread = worker
                    self._archive_jobs.put((manifest_path, archive_dir))
            except Exception as exc:
                self._append_console(f"VRM auto-archive could not start: {exc}")

        # UI refresh runs last and in isolation: a History refresh failure must
        # never mask a finalized manifest or skip the auto-archive above.
        try:
            self._on_session_finalized(manifest_path)
        except Exception as exc:
            self._append_console(f"History refresh after session failed: {exc}")

    def _worker_finished(self) -> None:
        self.read_delay_spin.setEnabled(not self._simulated)
        # Baseline must be refreshed before the next logging run.
        self._baseline_raw = None
        self.baseline_x_label.setText("X: -- (take new baseline)")
        self.baseline_y_label.setText("Y: --")
        self.baseline_z_label.setText("Z: --")
        self.baseline_btn.setEnabled(True)
        self.start_btn.setEnabled(False)  # Disabled until fresh baseline taken
        self.stop_btn.setEnabled(False)
        if self._design_hooks and self._design_hooks.on_baseline_updated:
            self._design_hooks.on_baseline_updated(None, self.unit_combo.currentText())
        if self._design_hooks and self._design_hooks.on_logging_state_changed:
            self._design_hooks.on_logging_state_changed(False)

        if self._csv_handle is not None:
            self._csv_handle.close()
            self._csv_handle = None
            self._csv_writer = None
        self._finalize_session()

        self._worker = None
        self._thread = None

    def _current_calibration(self) -> tuple[float, float, float, float]:
        return (
            self.cal_x.value(), self.cal_y.value(), self.cal_z.value(), self.range_fact_spin.value()
        )

    def _display_values(
        self, x: float, y: float, z: float, unit: str
    ) -> tuple[float, float, float]:
        if unit == "Moment":
            cx, cy, cz, rf = self._current_calibration()
            return x * cx * rf, y * cy * rf, z * cz * rf
        return x, y, z

    def _update_value_labels(self, x: float, y: float, z: float, unit: str) -> None:
        suffix = "emu" if unit == "Moment" else "V"
        self.value_x.setText(f"X: {x:+.6g} {suffix}")
        self.value_y.setText(f"Y: {y:+.6g} {suffix}")
        self.value_z.setText(f"Z: {z:+.6g} {suffix}")

    def _render_series(self, unit: str, *, reset_view: bool = False) -> None:
        times = list(self._time)
        if unit == "Moment":
            cx, cy, cz, rf = self._current_calibration()
            xs = [v * cx * rf for v in self._x_vals]
            ys = [v * cy * rf for v in self._y_vals]
            zs = [v * cz * rf for v in self._z_vals]
        else:
            xs, ys, zs = list(self._x_vals), list(self._y_vals), list(self._z_vals)

        self.curve_x.setData(times, xs)
        self.curve_y.setData(times, ys)
        self.curve_z.setData(times, zs)
        if reset_view and times:
            view_box = self.plot.getViewBox()
            view_box.enableAutoRange(x=True, y=True)
            view_box.updateAutoRange()
        if self._design_hooks and self._design_hooks.on_series_changed:
            self._design_hooks.on_series_changed(times, xs, ys, zs, unit, reset_view)

    @QtCore.Slot(object)
    def _handle_sample(self, sample: MeasurementSample) -> None:
        unit = self.display_unit()
        # Subtract baseline (always in volts before any unit conversion)
        bx, by, bz = self._baseline_raw if self._baseline_raw else (0.0, 0.0, 0.0)
        x, y, z = sample.x_volts - bx, sample.y_volts - by, sample.z_volts - bz
        x_disp, y_disp, z_disp = self._display_values(x, y, z, unit)
        self._update_value_labels(x_disp, y_disp, z_disp, unit)

        self._time.append(sample.time_s)
        self._x_vals.append(x)
        self._y_vals.append(y)
        self._z_vals.append(z)

        self._render_series(unit)
        if self._design_hooks and self._design_hooks.on_sample:
            self._design_hooks.on_sample(sample.time_s, x_disp, y_disp, z_disp, unit)
        # autorange was enabled at startup and stays enabled — no need to re-call per sample

        if self._csv_writer is not None:
            try:
                abs_dt = datetime.fromtimestamp(self._session_start_epoch + sample.time_s)
                self._csv_writer.writerow(
                    [
                        f"{sample.time_s:.6f}",
                        abs_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],  # ms precision
                        f"{sample.x_volts:.9g}",
                        f"{sample.y_volts:.9g}",
                        f"{sample.z_volts:.9g}",
                        f"{bx:.9g}",
                        f"{by:.9g}",
                        f"{bz:.9g}",
                        f"{x_disp:.9g}",
                        f"{y_disp:.9g}",
                        f"{z_disp:.9g}",
                        unit,
                    ]
                )
                self._csv_handle.flush()
                if self._session_record is not None:
                    self._session_record["row_count"] = int(
                        self._session_record["row_count"]
                    ) + 1
            except OSError as exc:
                self._handle_worker_error(f"CSV write failed: {exc}")

    @QtCore.Slot(str)
    def _handle_worker_error(self, message: str) -> None:
        if self._session_record is not None:
            self._session_record["outcome"] = "error"
            self._session_record["error"] = str(message)
        self._set_status(f"Error: {message}")
        QtWidgets.QMessageBox.critical(self, "Acquisition Error", message)
        self._stop_logging()

    def _refresh_plot_units(self) -> None:
        lbl_style = (
            dict(self._design_hooks.plot_label_style)
            if self._design_hooks is not None
            else {"font-size": "13pt", "color": "#615250"}
        )
        unit = self.display_unit()
        if unit == "Moment":
            self.plot.setLabel("left", "Moment (emu)", **lbl_style)
        else:
            self.plot.setLabel("left", "Voltage (V)", **lbl_style)
        self._update_baseline_labels()
        if self._design_hooks and self._design_hooks.on_units_changed:
            self._design_hooks.on_units_changed(unit)
        QtWidgets.QToolTip.hideText()
        self._render_series(unit, reset_view=True)
        if self._time:
            x, y, z = self._display_values(
                self._x_vals[-1], self._y_vals[-1], self._z_vals[-1], unit
            )
            self._update_value_labels(x, y, z, unit)
        if self.history_view is not None:
            if self.history_view.display_unit() != unit:
                self.history_view.set_display_unit(unit)
            else:
                self.history_view.refresh_current_calibration()

    def _update_baseline_labels(self) -> None:
        """Redisplay baseline in whichever unit is currently selected."""
        if self._baseline_raw is None:
            return
        unit = self.display_unit()
        xd, yd, zd = self._display_values(*self._baseline_raw, unit)
        suffix = "emu" if unit == "Moment" else "V"
        self.baseline_x_label.setText(f"X: {xd:+.6g} {suffix}")
        self.baseline_y_label.setText(f"Y: {yd:+.6g} {suffix}")
        self.baseline_z_label.setText(f"Z: {zd:+.6g} {suffix}")
        if self._design_hooks and self._design_hooks.on_baseline_updated:
            self._design_hooks.on_baseline_updated((xd, yd, zd), unit)

    def _on_mouse_moved(self, evt: tuple) -> None:
        pos = evt[0]
        if not self.plot.sceneBoundingRect().contains(pos):
            QtWidgets.QToolTip.hideText()
            return
        times = list(self._time)
        if not times:
            QtWidgets.QToolTip.hideText()
            return
        mouse_pt = self.plot.getViewBox().mapSceneToView(pos)
        t_cursor = mouse_pt.x()
        idx = min(range(len(times)), key=lambda i: abs(times[i] - t_cursor))
        # Only show tooltip when cursor is within 2% of plot width from a point
        vb_rect = self.plot.getViewBox().viewRect()
        snap_tol = vb_rect.width() * 0.02
        if abs(times[idx] - t_cursor) > snap_tol:
            QtWidgets.QToolTip.hideText()
            return
        unit = self.display_unit()
        x, y, z = self._display_values(
            self._x_vals[idx], self._y_vals[idx], self._z_vals[idx], unit
        )
        suffix = "emu" if unit == "Moment" else "V"
        tip = (
            f"t = {times[idx]:.3f} s\n"
            f"X: {x:+.5g} {suffix}\n"
            f"Y: {y:+.5g} {suffix}\n"
            f"Z: {z:+.5g} {suffix}"
        )
        global_pos = self.plot.mapToGlobal(
            self.plot.mapFromScene(pos)
        )
        QtWidgets.QToolTip.showText(global_pos, tip, self.plot)

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802
        self._closing = True
        if self._worker is not None:
            if self._session_record is not None and self._session_record["outcome"] != "error":
                self._session_record["outcome"] = "window_closed"
            self._worker.stop()
            while self._thread is not None and self._thread.isRunning():
                QtWidgets.QApplication.processEvents()
                time.sleep(0.02)

        if self._csv_handle is not None:
            self._csv_handle.close()
            self._csv_handle = None
            self._csv_writer = None
        self._finalize_session()

        if self._archive_thread is not None:
            self._archive_jobs.put(None)
            self._archive_thread.join(timeout=30)
            QtCore.QCoreApplication.sendPostedEvents(self, QtCore.QEvent.Type.MetaCall)
            if self._archive_thread.is_alive():
                self._append_console("VRM auto-archive is still running after the 30-second shutdown wait.")
            else:
                self._archive_thread = None

        if self._client is not None and not self._simulated:
            self._client.disconnect()
            self._save_from_widgets()
        if self._design is not None and self._design.slug == "umn_soft" and self._persist_layout:
            save_workspace_layout(self)
        event.accept()

    def _save_from_widgets(self) -> None:
        self._config = replace(
            self._config,
            port=self.port_combo.currentText().strip(),
            interval_s=self.interval_spin.value(),
            read_delay_s=self.read_delay_spin.value(),
            spacing_mode=self.spacing_combo.currentText(),
            output_file=self.file_edit.text().strip(),
            display_unit=self.display_unit(),
            calibration_x=self.cal_x.value(),
            calibration_y=self.cal_y.value(),
            calibration_z=self.cal_z.value(),
            range_fact=self.range_fact_spin.value(),
            ini_path=self.ini_path_edit.text().strip(),
            window_geometry=self.saveGeometry().toHex().data().decode("ascii"),
        )
        save_config(self._config)


def _parse_cli_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(prog="vrm_logger", add_help=True)
    parser.add_argument(
        "--design",
        default=None,
        help="Optional UI design proposal (1-6 or slug). Overrides VRM_DESIGN.",
    )
    parser.add_argument(
        "--theme",
        type=str.lower,
        choices=("light", "dark"),
        default=None,
        help="Optional UI theme for theme-capable designs (light or dark). Overrides VRM_THEME.",
    )
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="Connect, take a baseline, and start logging automatically.",
    )
    return parser.parse_known_args(argv)


def main() -> int:
    from rapidpy_common.updates import add_update_button, update_config
    from .updates import busy_reason

    cli_args, qt_args = _parse_cli_args(sys.argv[1:])
    try:
        selected_design = resolve_design(cli_args.design)
        selected_theme = (
            resolve_theme(cli_args.theme, argv=())
            if selected_design is not None and selected_design.themes
            else cli_args.theme
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    app = QtWidgets.QApplication([sys.argv[0], *qt_args])
    apply_window_bounds_guard(app)
    if selected_design is None:
        apply_liquid_glass_theme(app)
    set_app_icon(app, "vrm_icon.png", _assets_dir())
    pg.setConfigOptions(antialias=True)
    window = MainWindow(design=selected_design, theme=selected_theme)
    set_app_icon(window, "vrm_icon.png", _assets_dir())
    window.show()
    updater = add_update_button(
        window, update_config(vrm=True), busy_reason=lambda: busy_reason(window), allow_install=False,
    )
    updater.start()
    if cli_args.autostart:
        # Unattended start: connect to the configured port, take a baseline,
        # then begin logging, exactly as the Connect / Take Baseline /
        # Start Logging buttons would.
        def _autostart() -> None:
            window._connect()
            if window._client is not None and window._client.is_connected:
                window._take_baseline()
                if window._baseline_raw is not None:
                    window._start_logging()

        QtCore.QTimer.singleShot(1500, _autostart)
    return app.exec()
