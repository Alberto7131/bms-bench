"""Main window: toolbar, status badges, banners, tabs, menus, polling,
background analysis and exports. Owns one Controller (the data source)."""
from __future__ import annotations

import csv
import sys
import time
from datetime import datetime
from html import escape
from pathlib import Path

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from .. import __version__
from ..analysis.energy import effective_gap
from ..analysis.events import all_events
from ..analysis.predict import choose_capacity, eta, soc_forecast
from ..analysis.report import build_report, render_html, render_json, render_text, science
from ..analysis.summary import TIPS, compare, range_summary
from ..config import Config, get_tz, load_config
from ..i2c_source import GUI_MAX_DEVICES as MAX_DEVICES, format_targets, other_bus_users
from ..controller import Controller
from ..fmt import NULL, dur, num, signed, uptime
from .. import ble
from ..live import list_serial_ports
from .. import projects
from ..runs import read_annotations
from .analysis_tabs import (CompareTab, EnergyTab, FindingsTab, PredictionsTab, ScienceTab, SummaryTab,
                            fill, table)
from .cards import (HOST_CONTROL_BLOCKS_TIP, BatteryCard, CompareStrip, InfoCard, gauge_fresh,
                    parallel_status, spark_arrays)
from .dialogs import FirstRunSetupDialog, ProjectBrowserDialog, RunsDialog, SettingsDialog, shortcuts_dialog
from .history import HistoryPanel
from .icon import app_icon
from .notify import Notifier
from .data_tab import DataTab
from .run_tabs import CrashesTab, EventsPanel, HealthTab, IncidentsTab, ReportTab, ThreadsTab
from .theme import apply_theme, battery_colour, tok
from .widgets import Badge, BannerArea, ToggleSwitch
from .workers import TaskRunner

RANGE_HEAD = ["Battery", "Charged mAh", "Discharged mAh", "Net mAh", "Wh in", "Wh out", "Equiv. cycles",
              "Voltage mV", "Temp °C", "Current mA (peak)", "Average current", "Avg SOC %", "Coverage", "Samples"]
ANALYSIS_EVERY_S = 60.0


def _s(v) -> str:
    """Display text for a raw health field (None -> the null mark)."""
    return NULL if v is None else str(v)


def _rate(v) -> str:
    """Compact per-second display for the MCU card."""
    return f"{float(v or 0):.1f}"


def _byte_rate(v) -> str:
    v = max(0.0, float(v or 0))
    if v >= 1024 * 1024:
        return f"{v / (1024 * 1024):.1f} MiB/s"
    if v >= 1024:
        return f"{v / 1024:.1f} KiB/s"
    return f"{v:.0f} B/s"


def _period_current(v) -> str:
    """Adaptive signed current: microamps below 1 mA, otherwise mA."""
    if not isinstance(v, (int, float)) or not np.isfinite(v):
        return NULL
    return f"{signed(v * 1000.0, 0)} µA" if abs(v) < 1.0 else f"{signed(v, 3)} mA"


class _StickyMenu(QtWidgets.QMenu):
    """A menu whose checkable entries toggle without closing it."""

    def mouseReleaseEvent(self, ev):
        act = self.actionAt(ev.position().toPoint())
        if act is not None and act.isCheckable() and act.isEnabled():
            act.toggle()
            return
        super().mouseReleaseEvent(ev)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, cfg: Config, controller: Controller | None = None):
        super().__init__()
        self.cfg = cfg
        self.tz = get_tz(cfg.tz)
        self.ctl = controller or Controller(cfg)
        self.runner = TaskRunner(self)
        self.charge_runner = TaskRunner(self, 1)      # gauge writes never wait behind analysis
        self._balance_pending = False
        self._ship_pending: set[int] = set()
        self._others, self._others_at = [], 0.0       # other LogMon processes on the I²C bus
        self.engine_id = None
        self.versions = {}
        self.rep = None
        self.capacity = {1: (cfg.reference_capacity_mah, "reference"), 2: (cfg.reference_capacity_mah, "reference")}
        self.last_analysis = 0.0
        self.processing_errors = 0
        self.setWindowTitle(f"BMS Bench {__version__}")
        self.setWindowIcon(app_icon())
        self.setAcceptDrops(True)
        self.resize(1600, 1000)
        self.scan_hits, self.scan_errors, self.scan_buses = [], {}, []
        self._ble_found: list = []
        self._saved_targets = []
        self._target_actions = []
        self._build()
        self._menus()
        self.notifier = Notifier(self, app_icon(), cfg.notify)
        self.refresh_ports()
        settings = QtCore.QSettings("logmon", "logmon")
        last_port = str(settings.value("last_port", "") or "")
        if last_port:
            self.port_box.setCurrentText(last_port)
        last_baud = str(settings.value("last_baud", "115200") or "115200")
        self.baud.setCurrentText(last_baud)
        i = self.source_box.findData(str(settings.value("last_source", "uart") or "uart"))
        self.source_box.setCurrentIndex(max(i, 0))
        try:
            from ..i2c_source import parse_targets
            self._saved_targets = parse_targets(str(settings.value("last_targets", "") or ""))
        except ValueError:
            self._saved_targets = []
        self._fill_targets([], [])
        self._source_changed()
        self.timer = QtCore.QTimer(self, interval=1000)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        settings = QtCore.QSettings("logmon", "logmon")
        geo = settings.value("geometry")
        if geo is not None:
            self.restoreGeometry(geo)
        self.poll()

    # ---- layout ------------------------------------------------------------------------------
    def _build(self):
        central = QtWidgets.QWidget()
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 6)
        root.setSpacing(0)
        root.addWidget(self._toolbar())
        root.addWidget(self._status_row())
        self.banners = BannerArea()
        root.addWidget(self.banners)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setDocumentMode(False)
        wrap = QtWidgets.QWidget()
        wl = QtWidgets.QVBoxLayout(wrap)
        wl.setContentsMargins(12, 8, 12, 0)
        wl.addWidget(self.tabs)
        root.addWidget(wrap, 1)
        self.setCentralWidget(central)
        self.tabs.addTab(self._dashboard(), "Dashboard")
        self.tabs.addTab(self._history_tab(), "History")
        self.analysis = QtWidgets.QTabWidget()
        self.summary_tab, self.energy_tab = SummaryTab(), EnergyTab()
        self.pred_tab, self.sci_tab, self.find_tab, self.cmp_tab = PredictionsTab(), ScienceTab(), FindingsTab(), CompareTab()
        for w, name in ((self.summary_tab, "Summary"), (self.energy_tab, "Energy for a period"),
                        (self.pred_tab, "Predictions"), (self.sci_tab, "Battery science"),
                        (self.find_tab, "Findings"), (self.cmp_tab, "Compare runs")):
            self.analysis.addTab(w, name)
        self.tabs.addTab(self.analysis, "Analysis")
        self.events_tab = QtWidgets.QWidget()
        el = QtWidgets.QHBoxLayout(self.events_tab)
        self.events_full = EventsPanel()
        self.incidents = IncidentsTab()
        el.addWidget(self.events_full, 2)
        el.addWidget(self.incidents, 3)
        self.tabs.addTab(self.events_tab, "Events")
        self.health_tab = HealthTab()
        self.tabs.addTab(self.health_tab, "MCU health")
        self.data_tab = DataTab()
        self.data_tab.chartExportRequested.connect(self.export_csv)
        self.tabs.addTab(self.data_tab, "Data")
        self.threads_tab = ThreadsTab()
        self.tabs.addTab(self.threads_tab, "Threads && modules")
        self.crashes_tab = CrashesTab()
        self.tabs.addTab(self.crashes_tab, "Crashes")
        self.report_tab = ReportTab()
        self.tabs.addTab(self.report_tab, "Report")
        # wiring
        self.energy_tab.calculate.connect(self._energy)
        self.find_tab.jump.connect(self.jump_to)
        self.events_full.jump.connect(self.jump_to)
        self.events_mini.jump.connect(self.jump_to)
        self.events_full.scope.currentIndexChanged.connect(lambda _i: self._refresh_events())
        self.events_mini.scope.currentIndexChanged.connect(lambda _i: self._refresh_events())
        self.cmp_tab.compare.connect(self._compare)
        self.cmp_tab.out_dir = self.cfg.out_dir
        self.report_tab.export.connect(self.export_report)
        self.report_tab.refresh.connect(lambda: self.run_analysis(force=True))
        for panel in (self.history, self.mini):
            panel.annotateRequested.connect(self.annotate)
            panel.axisChanged.connect(lambda _m: self._push_views(force=True))
        self.history.windowChanged.connect(self._range_table)
        self.history.exportRequested.connect(self.export_csv)

    def _toolbar(self):
        bar = QtWidgets.QFrame()
        bar.setObjectName("toolbar")
        h = QtWidgets.QHBoxLayout(bar)
        h.setContentsMargins(12, 8, 12, 8)
        brand = QtWidgets.QLabel(f"<b style='font-size:14pt'>BMS Bench</b> <span style='color:{tok('muted')}'>"
                                 f"battery monitor</span>")
        h.addWidget(brand)
        h.addSpacing(16)
        h.addWidget(QtWidgets.QLabel("Source"))
        self.source_box = QtWidgets.QComboBox()
        for label, key in (("UART / BLE", "uart"), ("Bridge", "bridge"),
                           ("MAX17332 I²C", "i2c"), ("UART / BLE + I²C", "both")):
            self.source_box.addItem(label, key)
        self.source_box.setToolTip("What Connect records: the DK UART, the MAX17332 fuel gauge over I²C "
                                   "(read-only), or both")
        self.source_box.currentIndexChanged.connect(self._source_changed)
        h.addWidget(self.source_box)
        self.i2c_label = QtWidgets.QLabel("Batteries")
        h.addWidget(self.i2c_label)
        self.i2c_scan_btn = QtWidgets.QPushButton("Scan")
        self.i2c_scan_btn.setToolTip("Read-only scan of every I²C bus. Only MAX17332 BMS devices that answer are listed")
        self.i2c_scan_btn.clicked.connect(self.scan_i2c)
        h.addWidget(self.i2c_scan_btn)
        self.i2c_pick = QtWidgets.QToolButton()
        self.i2c_pick.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.i2c_pick.setMinimumWidth(230)
        self.i2c_pick.setToolTip(f"Tick up to {MAX_DEVICES} BMS to monitor. ★ lists only MAX17332 devices that answered")
        self.i2c_menu = _StickyMenu(self.i2c_pick)
        self.i2c_pick.setMenu(self.i2c_menu)
        h.addWidget(self.i2c_pick)
        h.addSpacing(8)
        self.port_label = QtWidgets.QLabel("Port")
        h.addWidget(self.port_label)
        self.port_box = QtWidgets.QComboBox()
        self.port_box.setMinimumWidth(380)
        self.port_box.setEditable(True)
        self.port_box.setToolTip("Serial port of the nRF54L15 DK, or a BLE device (ble:ADDRESS) after Scan BLE. "
                                 "F5 refreshes serial ports")
        self.port_box.currentTextChanged.connect(lambda _t: self._update_ble_controls())
        h.addWidget(self.port_box)
        ref = QtWidgets.QPushButton("↻")
        ref.setToolTip("Refresh ports (F5)")
        ref.clicked.connect(self.refresh_ports)
        h.addWidget(ref)
        self.refresh_btn = ref
        self.ble_btn = QtWidgets.QPushButton("Scan BLE")
        self.ble_btn.setToolTip("Find nearby BLE devices (the target sends its records over the Nordic UART Service)")
        self.ble_btn.clicked.connect(self.scan_ble)
        h.addWidget(self.ble_btn)
        self.baud_label = QtWidgets.QLabel("Baud")
        h.addWidget(self.baud_label)
        self.baud = QtWidgets.QComboBox()
        self.baud.setEditable(True)
        self.baud.addItems(["115200", "230400", "460800", "921600", "1000000"])
        h.addWidget(self.baud)
        self.connect_btn = QtWidgets.QPushButton("Connect")
        self.connect_btn.setObjectName("accent")
        self.connect_btn.clicked.connect(self.connect_port)
        h.addWidget(self.connect_btn)
        self.disconnect_btn = QtWidgets.QPushButton("Disconnect")
        self.disconnect_btn.clicked.connect(self.disconnect_port)
        h.addWidget(self.disconnect_btn)
        self.auto_reset = QtWidgets.QCheckBox("Auto reset")
        self.auto_reset.setChecked(self.cfg.auto_reset)
        self.auto_reset.setToolTip("Send the DK reset only after the target has been silent for "
                                   f"{self.cfg.reset_on_silence_s:.0f} s (no health record, boot or reset)")
        self.auto_reset.toggled.connect(self.ctl.set_auto_reset)
        h.addWidget(self.auto_reset)
        self.reset_btn = QtWidgets.QPushButton("Reset target…")
        self.reset_btn.setObjectName("danger")
        self.reset_btn.setToolTip("Sends only @DKCTL,RESET to the DK; the target UART stays receive-only")
        self.reset_btn.clicked.connect(self.reset_target)
        h.addWidget(self.reset_btn)
        h.addStretch(1)
        for text, fn, tip in (("New project", self.create_project, "Create a project (separate from Connect)"),
                              ("View project", self.open_project_dialog, "Browse old projects and sessions"),
                              ("End session", self.end_session, "Explicitly finish the current session")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            h.addWidget(b)
        for text, fn, tip in (("Open run…", self.open_run_dialog, "Ctrl+O"),
                              ("Open log…", self.open_log_dialog, "Ctrl+L")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            h.addWidget(b)
        theme = QtWidgets.QPushButton("☾")
        theme.setToolTip("Toggle light / dark theme")
        theme.clicked.connect(self.toggle_theme)
        h.addWidget(theme)
        gear = QtWidgets.QPushButton("⚙")
        gear.setToolTip("Settings (Ctrl+,)")
        gear.clicked.connect(self.open_settings)
        h.addWidget(gear)
        return bar

    def _status_row(self):
        row = QtWidgets.QFrame()
        row.setObjectName("statusrow")
        h = QtWidgets.QHBoxLayout(row)
        h.setContentsMargins(12, 4, 12, 4)
        self.conn_badge, self.qual_badge, self.chg_badge, self.boot_badge = Badge("Idle"), Badge(""), Badge(""), Badge("")
        for b in (self.conn_badge, self.qual_badge, self.chg_badge, self.boot_badge):
            h.addWidget(b)
        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setMaximumWidth(220)
        self.progress.hide()
        h.addWidget(self.progress)
        self.cancel_btn = QtWidgets.QPushButton("Cancel")
        self.cancel_btn.hide()
        self.cancel_btn.clicked.connect(self.ctl.stop)
        h.addWidget(self.cancel_btn)
        h.addStretch(1)
        self.rec = QtWidgets.QLabel("")
        self.rec.setObjectName("muted")
        self.rec.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        h.addWidget(self.rec)
        return row

    def _dashboard(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        ship_row = QtWidgets.QHBoxLayout()
        self.balance_label = QtWidgets.QLabel("Allow charging (both batteries)")
        self.balance_switch = ToggleSwitch()
        self.balance_switch.setAccessibleName("Charge both batteries, lower remaining capacity first")
        self.balance_switch.setEnabled(False)
        self.balance_switch.setToolTip(
            "ON: charge the lower-capacity battery first, then both when level.\n"
            "OFF: stop balanced charging and block charging on every connected battery.")
        self.balance_switch.clicked.connect(self._balance_toggled)
        self.balance_note = QtWidgets.QLabel("Needs a live I²C connection")
        self.balance_note.setObjectName("muted")
        for widget in (self.balance_label, self.balance_switch, self.balance_note):
            ship_row.addWidget(widget)
        ship_row.addStretch(1)
        self.cross_test_btn = QtWidgets.QPushButton("Block cross-charge (test)")
        self.cross_test_btn.setEnabled(False)
        self.cross_test_btn.setToolTip(
            "Manual test: stop balanced charging and stop the charge heartbeat "
            "on all connected batteries (no register writes).\n"
            "Watch battery currents to confirm the result. Use Allow charging to resume.")
        self.cross_test_btn.clicked.connect(self._cross_test_requested)
        ship_row.addWidget(self.cross_test_btn)
        self.ship_btn = QtWidgets.QPushButton("Ship batteries…")
        self.ship_btn.setAccessibleName("Enter ship mode for connected batteries")
        self.ship_btn.setEnabled(False)
        self.ship_btn.setToolTip("Needs a responding live I²C connection")
        self.ship_btn.clicked.connect(self._ship_requested)
        ship_row.addWidget(self.ship_btn)
        lay.addLayout(ship_row)
        cards = QtWidgets.QHBoxLayout()
        self.card1, self.card2 = BatteryCard(1, self.cfg), BatteryCard(2, self.cfg)
        for card in (self.card1, self.card2):
            card.host_control_requested.connect(self._host_control_requested)
            card.charge_requested.connect(self._battery_control_requested)
        self.mcu_card = InfoCard("MCU", "#7c3aed")
        self.modem_card = InfoCard("Modem / RAM", "#0f766e")
        self.quality_card = InfoCard("Data quality", tok("faint"))
        for c, s in ((self.card1, 3), (self.card2, 3), (self.mcu_card, 2), (self.modem_card, 2),
                     (self.quality_card, 2)):
            cards.addWidget(c, s)
        lay.addLayout(cards)
        self.compare_strip = CompareStrip()
        lay.addWidget(self.compare_strip)
        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self.mini = HistoryPanel(self.cfg, compact=True)
        self.mini.state.range_s = 3600
        split.addWidget(self.mini)
        side = QtWidgets.QWidget()
        sl = QtWidgets.QVBoxLayout(side)
        sl.setContentsMargins(6, 0, 0, 0)
        sl.addWidget(QtWidgets.QLabel("<b>Predictions</b>"))
        self.pred_text = QtWidgets.QLabel("Waiting for data…")
        self.pred_text.setWordWrap(True)
        sl.addWidget(self.pred_text)
        sl.addWidget(QtWidgets.QLabel("<b>Latest findings</b>"))
        self.find_list = QtWidgets.QListWidget()
        self.find_list.setMaximumHeight(150)
        self.find_list.itemDoubleClicked.connect(
            lambda it: self.jump_to(*it.data(QtCore.Qt.UserRole)) if it.data(QtCore.Qt.UserRole) else None)
        sl.addWidget(self.find_list)
        self.events_mini = EventsPanel(compact=True)
        sl.addWidget(self.events_mini, 1)
        split.addWidget(side)
        split.setSizes([1000, 480])
        lay.addWidget(split, 1)
        return w

    def _history_tab(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(w)
        left = QtWidgets.QVBoxLayout()
        self.history = HistoryPanel(self.cfg)
        left.addWidget(self.history, 1)
        self.range_tbl = table(RANGE_HEAD, [], TIPS)
        self.range_tbl.setMaximumHeight(96)
        left.addWidget(self.range_tbl)
        self.range_fine = QtWidgets.QLabel("")
        self.range_fine.setObjectName("muted")
        self.range_fine.setWordWrap(True)
        left.addWidget(self.range_fine)
        lay.addLayout(left, 4)
        self.events_side = EventsPanel()
        self.events_side.jump.connect(self.jump_to)
        self.events_side.scope.setCurrentIndex(1)
        self.events_side.scope.currentIndexChanged.connect(lambda _i: self._refresh_events())
        lay.addWidget(self.events_side, 1)
        return w

    def _menus(self):
        mb = self.menuBar()
        f = mb.addMenu("&File")
        self._act(f, "New project…", None, self.create_project)
        self._act(f, "View project…", None, self.open_project_dialog)
        self._act(f, "End session", None, self.end_session)
        f.addSeparator()
        self._act(f, "Open run…", "Ctrl+O", self.open_run_dialog)
        self._act(f, "Open log…", "Ctrl+L", self.open_log_dialog)
        f.addSeparator()
        self._act(f, "Export visible window (CSV)…", "Ctrl+E", self.export_csv)
        self._act(f, "Export report…", "Ctrl+P", lambda: self.export_report("html"))
        f.addSeparator()
        self._act(f, "Quit", "Ctrl+Q", self.close)
        v = mb.addMenu("&View")
        self._act(v, "Toggle light / dark theme", None, self.toggle_theme)
        self._act(v, "Reset zoom", "Home", self.history.reset_zoom)
        t = mb.addMenu("&Tools")
        self._act(t, "Settings…", "Ctrl+,", self.open_settings)
        self._act(t, "Refresh ports", "F5", self.refresh_ports)
        self._act(t, "Annotate at cursor…", "Ctrl+M",
                  lambda: self.annotate(self.history.hover_x if self.history.hover_x is not None
                                        else (self.history.current_window().mid if self.history.current_window() else None)))
        self._act(t, "Refresh analysis", "Ctrl+R", lambda: self.run_analysis(force=True))
        h = mb.addMenu("&Help")
        self._act(h, "Keyboard and mouse…", "F1", lambda: shortcuts_dialog(self).exec())
        self._act(h, "About logmon", None, self.about)

    def _act(self, menu, text, keys, fn):
        a = QtGui.QAction(text, self)
        if keys:
            a.setShortcut(QtGui.QKeySequence(keys))
        a.triggered.connect(fn)
        menu.addAction(a)
        return a

    # ---- sources -------------------------------------------------------------------------------
    def refresh_ports(self):
        cur = self.port_box.currentText()
        self.port_box.clear()
        try:
            for dev, desc in list_serial_ports():
                self.port_box.addItem(f"{dev} – {desc}", dev)
        except RuntimeError as exc:
            self.banners.show_banner("pyserial", "bad", str(exc))
        if self.source_box.currentData() in ("uart", "both"):
            for d in self._ble_found:
                self.port_box.addItem(d.label(), d.port)
        if cur:
            self.port_box.setCurrentText(cur)

    def _port(self) -> str:
        # An editable combo can retain stale item data after its visible text
        # is changed (for example COM5 -> COM14).  The displayed value is the
        # user's actual selection and must win over currentData().
        text = self.port_box.currentText().strip()
        if text:
            return text.split()[0].strip()
        data = self.port_box.currentData()
        return str(data or "").strip()

    def scan_ble(self):
        """Scan for BLE devices in the background and list them in the port box."""
        self.ble_btn.setEnabled(False)
        self.ble_btn.setText("Scanning…")
        self.runner.submit("ble_scan", lambda: ble.scan(5.0), self._ble_scanned)

    def _ble_scanned(self, result, error):
        self.ble_btn.setEnabled(True)
        self.ble_btn.setText("Scan BLE")
        if error or result is None:
            self.banners.show_banner("ble", "bad", f"BLE scan failed: {(error or '').splitlines()[0] if error else ''}")
            return
        self._ble_found = result
        self.refresh_ports()
        nus = [d for d in result if d.nus]
        if nus:
            self.port_box.setCurrentText(nus[0].label())
            self.banners.show_banner("ble", "ok", f"{len(nus)} BLE device(s) with the Nordic UART Service: "
                                                  + ", ".join(d.name or d.address for d in nus))
        elif result:
            self.banners.show_banner("ble", "warn", f"{len(result)} BLE device(s) found, none advertising the Nordic UART "
                                                    "Service. Pick yours by name if the firmware does not advertise it.")
        else:
            self.banners.show_banner("ble", "warn", "No named BLE devices found. Is the target powered and advertising?")

    def _source_changed(self, _i=0):
        key = self.source_box.currentData()
        old = getattr(self, "_last_source_key", None)
        if old is not None and old != key and self.ctl.mode in ("live", "resuming"):
            self.ctl.stop()
        self._last_source_key = key
        serial, i2c = key in ("uart", "bridge", "both"), key in ("i2c", "both")
        for w in (self.port_label, self.port_box, self.refresh_btn):
            w.setVisible(serial)
        self.ble_btn.setVisible(key in ("uart", "both"))
        for w in (self.i2c_label, self.i2c_scan_btn, self.i2c_pick):
            w.setVisible(i2c)
        if key == "bridge" and old != "bridge":
            self.baud.setCurrentText("115200")
            self.port_box.setCurrentText("")
        if old is not None and old != key:
            self.refresh_ports()
        if i2c and not self.scan_hits and not self.runner.busy("i2c_scan"):
            self.scan_i2c()
        self._update_ble_controls()

    def _update_ble_controls(self):
        """Baud and the DK reset are serial-only: hide them while a BLE device is chosen."""
        if not hasattr(self, "reset_btn"):
            return
        source = self.source_box.currentData()
        serial = source == "bridge" or (source in ("uart", "both") and not ble.is_ble_port(self._port()))
        self.baud_label.setVisible(serial)
        self.baud.setVisible(serial)
        controls = serial and source != "bridge"
        self.auto_reset.setVisible(controls)
        self.reset_btn.setVisible(controls)

    # ---- I2C scan ------------------------------------------------------------------------------
    def scan_i2c(self):
        """Scan all buses in the background; fill the bus and address lists with what answers."""
        if self._ship_pending or self.ctl.ship_silenced:
            return
        from ..i2c_scan import list_buses, scan_all
        self.i2c_scan_btn.setEnabled(False)
        self.i2c_scan_btn.setText("Scanning…")
        buses = list_buses()
        self.runner.submit("i2c_scan", lambda: (buses, *scan_all(buses)), self._i2c_scanned)

    def _i2c_scanned(self, result, error):
        self.i2c_scan_btn.setEnabled(True)
        self.i2c_scan_btn.setText("Scan")
        if error or result is None:
            self.banners.show_banner("i2c", "bad", f"I²C scan failed: {(error or '').splitlines()[0] if error else ''}")
            return
        buses, hits, errors = result
        self.scan_hits, self.scan_errors, self.scan_buses = hits, errors, buses
        found = sorted(((h.bus, h.address) for h in hits if h.bms))
        previous = set(self._checked_targets()) or set(self._saved_targets)
        keep = [t for t in found if t in previous][:MAX_DEVICES]
        self._fill_targets(found, keep or found[:MAX_DEVICES])
        if not buses:
            self.banners.show_banner("i2c", "warn", "No /dev/i2c-* buses found. Enable I²C (raspi-config) "
                                                    "and add the user to the i2c group.")
        elif found:
            self.banners.show_banner("i2c", "ok", f"{len(found)} MAX17332 BMS found: " + ", ".join(
                f"bus {b} 0x{a:02X}" for b, a in found) + (f" (selected {MAX_DEVICES})" if len(found) > MAX_DEVICES else ""))
        else:
            msg = "No MAX17332 answered on any bus."
            if errors:
                msg += " Could not open: " + ", ".join(f"bus {b}" for b in errors)
            self.banners.show_banner("i2c", "warn", msg)

    def _fill_targets(self, found, checked):
        self.i2c_menu.clear()
        self._target_actions = []
        for bus, addr in found:
            act = self.i2c_menu.addAction(f"★ bus {bus} · 0x{addr:02X} · MAX17332")
            act.setCheckable(True)
            act.setChecked((bus, addr) in checked)
            act.setData((bus, addr))
            act.toggled.connect(self._targets_changed)
            self._target_actions.append(act)
        if not found:
            none = self.i2c_menu.addAction("no BMS found — press Scan")
            none.setEnabled(False)
        self._targets_changed()

    def _checked_targets(self) -> list[tuple[int, int]]:
        return sorted(a.data() for a in getattr(self, "_target_actions", []) if a.isChecked())

    def _targets_changed(self, _checked=None):
        chosen = self._checked_targets()
        full = len(chosen) >= MAX_DEVICES
        for act in getattr(self, "_target_actions", []):
            act.setEnabled(act.isChecked() or not full)        # at most MAX_DEVICES ticked
        if chosen:
            text = ", ".join(f"bus {b} · 0x{a:02X}" for b, a in chosen)
        else:
            text = "no BMS selected" if getattr(self, "_target_actions", []) else "press Scan"
        self.i2c_pick.setText(text + " ▾")

    def _apply_i2c_settings(self) -> bool:
        chosen = self._checked_targets()
        if not chosen:
            self.banners.show_banner("i2c", "warn", "Press Scan and tick the BMS to monitor (up to "
                                                    f"{MAX_DEVICES}).")
            return False
        self.banners.hide_banner("i2c")
        self.cfg.i2c_targets = format_targets(chosen)
        self.cfg.i2c_bus, self.cfg.i2c_address = chosen[0]
        return True

    def connect_port(self):
        if self.ctl.project_dir is None:
            self.banners.show_banner("project", "warn", "Create or select a project before connecting.")
            return
        if self.ctl.session_dir is None:
            self.ctl.new_session()
            self._new_source()
        elif projects.session_info(self.ctl.session_dir).state == "ended":
            self.ctl.new_session()
            self._new_source()
        sources = self.source_box.currentData()
        port, baud = "", 115200
        if sources in ("i2c", "both") and not self._apply_i2c_settings():
            return
        if sources in ("uart", "bridge", "both"):
            port = self._port()
            if not port:
                self.banners.show_banner("port", "warn", "Choose a serial port first.")
                return
            if sources == "bridge" or not ble.is_ble_port(port):
                try:
                    baud = int(self.baud.currentText())
                except ValueError:
                    self.banners.show_banner("port", "warn", "Baud must be a whole number.")
                    return
        self.banners.hide_banner("port")
        QtCore.QSettings("logmon", "logmon").setValue("last_source", sources)
        QtCore.QSettings("logmon", "logmon").setValue("last_targets", self.cfg.i2c_targets)
        try:
            self.ctl.connect(port, baud, self.auto_reset.isChecked() and not ble.is_ble_port(port), sources=sources)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "logmon", f"Could not start the session:\n{exc}")
            return
        self._new_source()

    def disconnect_port(self):
        try:
            self.ctl.stop()
        except RuntimeError as exc:
            self.banners.show_banner("stopping", "warn", str(exc))
        self.poll()

    def create_project(self):
        name, ok = QtWidgets.QInputDialog.getText(self, "Create project", "Project name:")
        if not ok or not name.strip():
            return
        try:
            info = self.ctl.new_project(name.strip())
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "logmon", str(exc))
            return
        self.banners.show_banner("project", "ok", f"Project selected: {info.name}")
        self.poll()

    def first_run_setup(self) -> bool:
        ports = [(self.port_box.itemData(i) or self.port_box.itemText(i), "")
                 for i in range(self.port_box.count())]
        d = FirstRunSetupDialog(self.cfg.out_dir, ports, self)
        if d.exec() != QtWidgets.QDialog.Accepted:
            return False
        vals = d.values()
        self.cfg.out_dir = Path(vals["storage"])
        self.cfg.forensic_log = vals["forensic_log"]
        try:
            from ..config import save_config
            save_config(self.cfg)
            info = self.ctl.new_project(vals["project_name"])
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "logmon", f"Could not create the project:\n{exc}")
            return False
        self.port_box.setCurrentText(vals["port"])
        self.baud.setCurrentText(str(vals["baud"]))
        settings = QtCore.QSettings("logmon", "logmon")
        settings.setValue("last_port", vals["port"])
        settings.setValue("last_baud", str(vals["baud"]))
        self.banners.show_banner("project", "ok", f"Project created: {info.name}")
        self.poll()
        return True

    def open_project_dialog(self):
        d = ProjectBrowserDialog(self.cfg.out_dir, self)
        d.view_session.connect(lambda p: self.open_project_session(p, True))
        d.select_session.connect(lambda p: self.open_project_session(p, False))
        d.exec()

    def open_project_session(self, path: str, view_only: bool):
        try:
            self.ctl.select_session(path, view_only=view_only)
            if self.ctl.session_dir is not None:
                self.ctl.annotations = read_annotations(self.ctl.session_dir)
            self._new_source()
        except (OSError, RuntimeError) as exc:
            QtWidgets.QMessageBox.critical(self, "logmon", str(exc))

    def end_session(self):
        if self.ctl.session_dir is None:
            self.banners.show_banner("session", "warn", "There is no selected session.")
            return
        if self.ctl.mode == "live":
            ok = QtWidgets.QMessageBox.question(
                self, "End session", "End this session permanently? It will remain viewable but cannot be resumed.",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if ok != QtWidgets.QMessageBox.Yes:
                return
        self.ctl.end_session()
        self.banners.show_banner("session", "ok", "Session ended. It remains available in View project.")
        self.poll()

    def startup_project_prompt(self):
        pending = projects.unfinished_sessions(self.cfg.out_dir)
        if not pending:
            return
        project, session = pending[0]
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("Unfinished BMS Bench session")
        box.setText(f"Unfinished session found\n\nProject: {project.name}\nSession: {session.name}\n"
                    f"Status: {session.state}\nLast update: {session.updated_at}")
        box.setInformativeText("Starting a new session or project will close this unfinished session.")
        cont = box.addButton("Continue session", QtWidgets.QMessageBox.AcceptRole)
        view = box.addButton("View only", QtWidgets.QMessageBox.ActionRole)
        fresh_session = box.addButton("Start new session", QtWidgets.QMessageBox.DestructiveRole)
        fresh_project = box.addButton("Start new project", QtWidgets.QMessageBox.DestructiveRole)
        box.setEscapeButton(fresh_session)     # closing the popup starts fresh in the same project
        box.exec()
        clicked = box.clickedButton()
        if clicked is cont:
            self.open_project_session(str(session.path), False)
        elif clicked is view:
            self.open_project_session(str(session.path), True)
        else:
            new_project_name = None
            if clicked is fresh_project:
                name, ok = QtWidgets.QInputDialog.getText(self, "Create project", "Project name:")
                if not ok or not name.strip():
                    return                    # cancelled: leave the unfinished session untouched
                new_project_name = name.strip()
            try:
                projects.update_session(session.path, "ended")
                if new_project_name is None:  # "Start new session" or the popup was closed
                    self.ctl.select_project(project.path)
                else:
                    self.ctl.new_project(new_project_name)
                self.ctl.new_session()
            except (OSError, RuntimeError) as exc:
                QtWidgets.QMessageBox.critical(self, "logmon", f"Could not start the new session:\n{exc}")
                return
            self._new_source()

    def reset_target(self):
        if self.ctl.mode != "live":
            self.banners.show_banner("reset", "warn", "Connect to the DK before resetting the target.")
            return
        ok = QtWidgets.QMessageBox.question(
            self, "Reset target", "Send @DKCTL,RESET to the DK now?\n\nThe DK pulses the target's reset line. "
            "Evidence already received is kept.", QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No)
        if ok != QtWidgets.QMessageBox.Yes:
            return
        if self.ctl.reset_target():
            self.banners.show_banner("reset", "info", "Reset requested.")
        else:
            self.banners.show_banner("reset", "warn", "A reset was sent less than 5 s ago; try again shortly.")

    def open_run_dialog(self):
        d = RunsDialog(self.cfg.out_dir, self)
        d.open_run.connect(self.open_run)
        d.reprocess.connect(lambda p: self.open_log(p))
        d.exec()

    def open_log_dialog(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open a raw.log or Zephyr log", str(self.cfg.out_dir),
                                                        "Logs (*.log *.txt);;All files (*)")
        if path:
            self.open_log(path)

    def open_log(self, path: str):
        try:
            self.ctl.open_log(path)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, "logmon", str(exc))
            return
        self._new_source()

    def open_run(self, path: str):
        self.ctl.open_run(path)
        self._new_source()

    def _new_source(self):
        self.rep = None
        self.versions = {}
        self.engine_id = id(self.ctl.engine)
        self.processing_errors = 0
        self.capacity = {b: (self.cfg.reference_capacity_mah, "reference") for b in (1, 2)}
        for panel in (self.history, self.mini):
            panel.caches.clear()
            panel.state.reset_zoom()
        self.incidents.reset()
        self.health_tab.feed.reset()
        self.data_tab.set_source(self.ctl.run_dir, self.tz)
        self.last_analysis = 0.0
        self.banners.hide_banner("job")
        self.poll()

    # ---- polling -------------------------------------------------------------------------------
    def poll(self):
        try:
            self._poll()
        except Exception as exc:                          # the UI loop must never die
            self.banners.show_banner("ui", "bad", f"Display error: {type(exc).__name__}: {exc}")

    def _views(self):
        eng = self.ctl.engine
        mode = self.history.axis_choice
        return eng.series.view(mode), eng.health_store.view(mode)

    def _push_views(self, force=False):
        eng = self.ctl.engine
        if eng is None:
            self.history.set_data(None)
            self.mini.set_data(None)
            return None, None
        view, hview = self._views()
        key = (view.version, view.mode, len(self.ctl.annotations))
        if force or self.versions.get("view") != key:
            self.versions["view"] = key
            live = time.time() if self.ctl.mode == "live" else None
            anns = [a for a in self.ctl.annotations if a["axis"] == view.mode]
            self.history.set_data(view, live, anns)
            self.mini.set_data(view, live, anns)
        return view, hview

    def _poll(self):
        st = self.ctl.status()
        eng = self.ctl.engine
        recording_error = getattr(getattr(eng, "sink", None), "recording_error", None)
        if recording_error:
            self.banners.show_banner("storage", "bad",
                f"RECORDING STOPPED: {recording_error}. Live readings are not being saved.")
        else:
            self.banners.hide_banner("storage")
        if self.ctl.mode == "resuming" and self.ctl.job is not None and self.ctl.job.done:
            if self.ctl.job.error:
                self.banners.show_banner("resume", "bad", f"Could not resume session: {self.ctl.job.error}")
            else:
                self.ctl.start_pending_live()
                self._new_source()
                return
        self._status(st)
        if eng is None:
            self._push_views()
            return
        view, hview = self._push_views()
        snap = eng.snapshot()
        gap = effective_gap(view.x, self.cfg.max_gap_s) if len(view) else self.cfg.max_gap_s
        self._cards(snap, view, gap)
        self._quality(st, snap, view)
        # tables for the visible tab only (incidents always: notifications need them)
        new = self.incidents.feeds[0]
        before = new.seen
        self.incidents.pull(eng)
        if self.ctl.mode == "live" and new.seen > before:
            self.notifier.incidents(eng.tail("incidents", before)[0])
        cur = self.tabs.currentWidget()
        self.data_tab.set_source(self.ctl.run_dir, self.tz)
        if cur is self.data_tab:
            self.data_tab.poll()
        elif cur is self.health_tab:
            self.health_tab.feed.pull(eng)
            if self.versions.get("health") != hview.version:
                self.versions["health"] = hview.version
                self.health_tab.show_view(hview, self.tz, effective_gap(hview.x, 5.0) if len(hview) else 5.0)
        elif cur is self.threads_tab:
            self.threads_tab.show_threads(snap["threads"], snap["modules"])
        elif cur is self.crashes_tab:
            with eng.lock:
                crashes = list(eng.crashes.values())
            self.crashes_tab.set_crashes([eng.analyze_crash(c) for c in crashes])
        # periodic analysis
        busy = self.ctl.progress() is not None
        due = time.monotonic() - self.last_analysis >= (ANALYSIS_EVERY_S if self.ctl.mode == "live" else 1e9)
        if len(view) and not busy and (self.rep is None or due) and not self.runner.busy("analysis"):
            self.run_analysis()

    def _status(self, st):
        conn = st["conn"]
        level = ("ok" if conn == "CONNECTED" else "bad" if conn.startswith("DISCONNECTED") or "FAILED" in conn
                 else "info" if conn.startswith(("REPLAY", "LOAD")) else "")
        text = {"live": f"{st['source']} · {conn}"}.get(st["mode"], conn.title() if conn else "Idle")
        self.conn_badge.set_state(level, text)
        prog = st["progress"]
        self.progress.setVisible(prog is not None)
        self.cancel_btn.setVisible(prog is not None)
        if prog is not None:
            self.progress.setValue(int(prog * 1000))
        if st["job_error"]:
            self.banners.show_banner("job", "bad", f"Could not read the source: {st['job_error']}")
        project = Path(st["project_dir"]).name if st.get("project_dir") else ""
        session = st.get("session_name") or ""
        label = " · ".join(x for x in (project, session) if x)
        self.rec.setText((f"REC {label}" if st["mode"] == "live" and label else
                          (label or st["run_dir"] or st["source"] or "")))
        self._i2c_status(st)
        live = st["mode"] == "live"
        self.reset_btn.setEnabled(live and st["sources"] not in ("i2c", "bridge"))
        self.disconnect_btn.setEnabled(live)

    def _host_control_requested(self, battery: int, on: bool) -> None:
        self._battery_control_requested(battery, None, host=on)

    def _battery_control_requested(self, battery: int, allowed: bool | None,
                                   host: bool | None = None) -> None:
        if self._balance_pending or self._ship_pending or self.runner.busy("i2c_scan"):
            self._sync_charge_switches(self.ctl.status())
            return
        st = self.ctl.status()
        devs = (st.get("i2c") or {}).get("devices", [])
        if st["mode"] != "live" or battery > len(devs):
            return
        card = self.card1 if battery == 1 else self.card2
        self._balance_pending = True
        card.control_note.setText("Enabling host control and blocking charging…" if host is True
                                  else "Disabling host control…" if host is False
                                  else "Applying charge command…")
        self.balance_switch.setEnabled(False)
        self._sync_charge_switches(st)
        action = ((lambda: self.ctl.enable_host_control(battery)) if host is True else
                  (lambda: self.ctl.disable_host_control(battery)) if host is False else
                  (lambda: self.ctl.set_charge_allowed(battery, allowed)))
        self.charge_runner.submit("balance", action,
            lambda result, err: self._battery_control_done(battery, allowed, err, host, result))

    def _battery_control_done(self, battery: int, allowed: bool | None, err: str | None,
                              host: bool | None = None, result=None) -> None:
        self._balance_pending = False
        card = self.card1 if battery == 1 else self.card2
        if err:
            card.control_note.setText("Command failed: " + err.splitlines()[0])
            card.control_note.setToolTip(err)
        elif host is None and isinstance(result, dict) and result.get("effective") is False:
            # ParEn off (or not read yet): the heartbeat does not control charging.
            card.control_note.setText(("Heartbeat ON" if allowed else "Heartbeat OFF") + ", but "
                                      + ("ParEn is off" if result.get("parallel_enabled") is False
                                         else "ParEn is not known yet")
                                      + (": charging is NOT blocked by LogMon." if not allowed
                                         else ": the BMS alone controls charging."))
            card.control_note.setToolTip(result.get("warning") or "")
        else:
            card.control_note.setText("Host control enabled; CHGOff set, charging blocked." if host is True else
                                     "Host control disabled; the BMS controls the FETs." if host is False else
                                     "Heartbeat ON (parallel mode); BMS protection still applies." if allowed else
                                     "Heartbeat OFF; parallel BMS blocks charging within 1.4 s.")
            card.control_note.setToolTip("")
        self._sync_charge_switches(self.ctl.status())

    def _balance_toggled(self, on: bool) -> None:
        """Master charge switch: balanced charging on, or charging off for both."""
        if self._balance_pending or self._ship_pending or self.runner.busy("i2c_scan"):
            return
        self._balance_pending = True
        self.cross_test_btn.setEnabled(False)
        self.balance_switch.setEnabled(False)
        self.balance_note.setText("Applying…")
        self.charge_runner.submit(
            "balance", lambda: self.ctl.set_balanced_charging(on),
            lambda res, err: self._balance_done(on, err, res))

    def _balance_done(self, on: bool, err: str | None, result=None) -> None:
        self._balance_pending = False
        warnings = (result or {}).get("warnings") if isinstance(result, dict) else None
        if err:
            self.banners.show_banner("balance", "bad", f"Could not turn balanced charging "
                                                       f"{'on' if on else 'off'}: {err.splitlines()[0]}")
        elif warnings:
            self.banners.show_banner("balance", "warn",
                "Heartbeat stopped, but charging is NOT blocked on: " + "; ".join(warnings))
        else:
            self.banners.hide_banner("balance")
            if on:
                self.banners.hide_banner("cross_test")
        self._sync_charge_switches(self.ctl.status())

    def _cross_test_requested(self) -> None:
        """Manual cross-charge test using the verified volatile charge-off path."""
        if self._balance_pending or self._ship_pending or self.runner.busy("i2c_scan"):
            return
        st = self.ctl.status()
        devs = (st.get("i2c") or {}).get("devices", [])
        if st["mode"] != "live" or not devs or any(d.get("ship_requested") for d in devs):
            return
        self._balance_pending = True
        self.balance_switch.setEnabled(False)
        self.cross_test_btn.setEnabled(False)
        self.cross_test_btn.setText("Blocking charging…")
        self.balance_note.setText("Applying manual cross-charge test…")
        self.charge_runner.submit(
            "balance", lambda: self.ctl.set_balanced_charging(False),
            lambda res, err: self._cross_test_done(err, res))

    def _cross_test_done(self, err: str | None, result=None) -> None:
        self._balance_pending = False
        self.cross_test_btn.setText("Block cross-charge (test)")
        if err:
            self.banners.show_banner("cross_test", "bad",
                "Cross-charge test incomplete; some batteries may still allow charging: "
                + err.splitlines()[0])
        elif isinstance(result, dict) and result.get("warnings"):
            self.banners.hide_banner("balance")
            self.banners.show_banner("cross_test", "warn",
                "Manual test: charge heartbeat stopped, but it does NOT block charging on: "
                + "; ".join(result["warnings"]) + ". Check currents.")
        else:
            self.banners.hide_banner("balance")
            self.banners.show_banner("cross_test", "info",
                "Manual test: charge heartbeat stopped on all connected batteries (no register writes); "
                "in parallel mode the BMS blocks charging within 1.4 s. "
                "Check currents to confirm charging stopped. Use Allow charging to resume.")
        self._sync_charge_switches(self.ctl.status())

    def _ship_requested(self) -> None:
        """Confirm and ship every connected gauge from one global control."""
        if self._ship_pending or self._balance_pending or self.runner.busy("i2c_scan"):
            self.banners.show_banner("shipall", "warn", "Wait for the current scan or control command to finish.")
            return
        st = self.ctl.status()
        devs = (st.get("i2c") or {}).get("devices", [])
        if st.get("mode") != "live" or not devs or any(d.get("state") != "ok" for d in devs):
            self.banners.show_banner("shipall", "warn",
                                     "Ship mode needs every connected battery to be responding over live I²C.")
            return
        others = other_bus_users()
        if others:
            QtWidgets.QMessageBox.warning(
                self, "Ship mode blocked",
                "Another LogMon process is using I²C (PID "
                + ", ".join(str(o["pid"]) for o in others)
                + "). Stop it first; its polling can immediately wake the battery.")
            return
        modes = {((d.get("charge_control") or {}).get("ship_mode") or "configured ship mode") for d in devs}
        mode = next(iter(modes)) if len(modes) == 1 else "configured ship modes"
        label = {"ship": "Ship (~8 µA)", "deep_ship": "DeepShip (~0.5 µA)",
                 "deep_ship_2": "DeepShip2 (~0.5 µA)"}.get(mode, mode)
        target = "the connected battery" if len(devs) == 1 else f"all {len(devs)} connected batteries"
        text = (f"Send {target} to {label}?\n\n"
                + ("The commands are sent back-to-back, then every LogMon read and heartbeat stops. "
                   if len(devs) > 1 else "LogMon stops polling the battery immediately. ")
                + "The protection FETs open after the configured shutdown delay. Wake-up depends on the battery "
                  "configuration; a charge source is the reliable recovery method. Ensure no other controller "
                  "is communicating on SDA/SCL.\n\nThis is not an on/off toggle.")
        ok = QtWidgets.QMessageBox.warning(
            self, "Enter ship mode", text,
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
        if ok != QtWidgets.QMessageBox.Yes:
            return
        if self._balance_pending or self.runner.busy("i2c_scan"):
            return
        self._ship_pending.update(range(1, len(devs) + 1))
        self.ship_btn.setEnabled(False)
        self.ship_btn.setText("Sending ship command…" if len(devs) == 1 else "Sending ship commands…")
        self.i2c_scan_btn.setEnabled(False)
        self.charge_runner.submit("shipall", self.ctl.enter_ship_mode_all, self._ship_all_done)

    def _ship_done(self, battery: int, result, err: str | None) -> None:
        self._ship_pending.discard(battery)
        key = f"ship{battery}"
        if err:
            self.banners.show_banner(key, "bad",
                                     f"Battery {battery}: ship command failed: {err.splitlines()[0]}")
        else:
            mode = (result or {}).get("ship_mode", "ship mode")
            wakes = ", ".join((result or {}).get("wake_sources", [])) or "configured wake source"
            self.banners.show_banner(key, "info",
                                     f"Battery {battery}: {mode} requested; polling stopped. Wake: {wakes}.")
        self._sync_charge_switches(self.ctl.status())

    def _ship_all_done(self, result, err: str | None) -> None:
        self._ship_pending.clear()
        if err:
            self.banners.show_banner("shipall", "bad", f"Ship command failed: {err.splitlines()[0]}")
        else:
            errors = (result or {}).get("errors", {})
            sent = (result or {}).get("devices", {})
            if errors:
                detail = "; ".join(f"{dev}: {msg.splitlines()[0]}" for dev, msg in errors.items())
                self.banners.show_banner(
                    "shipall", "bad",
                    f"Ship accepted by {', '.join(sent) or 'no gauge'}; bus is silenced. Errors: {detail}")
            else:
                self.banners.show_banner(
                    "shipall", "info",
                    "Ship command bits verified; LogMon I²C is suspended. Physical shutdown is not measured.")
            if (result or {}).get("audit_errors"):
                self.banners.show_banner("ship_audit", "bad",
                    "I²C remains suspended, but the ship audit could not be saved: "
                    + str(result["audit_errors"]))
        self._sync_charge_switches(self.ctl.status())

    def _sync_charge_switches(self, st) -> None:
        """Show each gauge's real charge state; the switch works only while live."""
        i2c = st.get("i2c")
        devs = i2c["devices"] if i2c and st["mode"] == "live" else []
        if devs and time.monotonic() - self._others_at > 10.0:
            self._others, self._others_at = other_bus_users(), time.monotonic()
        others = [o for o in self._others if o["kind"] == "monitor"] if devs else []
        if others:
            self.banners.show_banner("i2c_others", "warn", (
                "Another LogMon monitor is using the I²C bus (PID "
                + ", ".join(str(o["pid"]) for o in others) + "). Its charge heartbeat keeps charging allowed, "
                "so Allow charging cannot stop it. Stop that process first."))
        else:
            self.banners.hide_banner("i2c_others")
        if self._ship_pending:
            self.ship_btn.setEnabled(False)
            self.ship_btn.setText("Sending ship command…" if len(devs) == 1 else "Sending ship commands…")
            self.ship_btn.setToolTip("Ship command is in progress")
        elif not devs:
            self.ship_btn.setEnabled(False)
            self.ship_btn.setText("Ship batteries…")
            self.ship_btn.setToolTip("Needs a responding live I²C connection")
        elif any(d.get("ship_requested") for d in devs):
            self.ship_btn.setEnabled(False)
            self.ship_btn.setText("Ship requested")
            self.ship_btn.setToolTip("Polling is suspended after the ship command")
        elif any(d.get("state") != "ok" for d in devs):
            self.ship_btn.setEnabled(False)
            self.ship_btn.setText("Ship battery…" if len(devs) == 1 else "Ship all batteries…")
            self.ship_btn.setToolTip("Every connected gauge must be responding")
        else:
            self.ship_btn.setEnabled(True)
            self.ship_btn.setText("Ship battery…" if len(devs) == 1 else "Ship all batteries…")
            self.ship_btn.setToolTip("Requires confirmation; all LogMon I²C communication stops afterward")
        bal = st.get("balance")
        shipped = any(d.get("ship_requested") for d in devs)
        self.cross_test_btn.setEnabled(bool(devs) and not shipped and not self._ship_pending
                                       and not self._balance_pending and not self.runner.busy("i2c_scan"))
        # Host control ON means CHGOff blocks charging on that battery; the
        # heartbeat-only balancer could not allow it, so it is unavailable.
        host_on = [d["device"] for d in devs
                   if gauge_fresh(d) and (d.get("charge_control") or {}).get("override_enabled") is True]
        no_par = [d["device"] for d in devs
                  if gauge_fresh(d) and (d.get("charge_control") or {}).get("parallel_enabled") is False]
        if not self._balance_pending:
            self.balance_switch.setChecked(bool(bal) or any(d.get("charge_enabled") is True for d in devs))
            self.balance_switch.setEnabled(bool(devs) and not shipped and not self._ship_pending
                                           and (bool(bal) or not host_on))
            self.balance_switch.setToolTip(
                (f"Unavailable while Host control is ON ({', '.join(host_on)}).\n" + HOST_CONTROL_BLOCKS_TIP)
                if host_on and not bal else
                "ON: charge the lower-capacity battery first, then both when level (heartbeat only).\n"
                "OFF: stop balanced charging and stop the heartbeat on every connected battery; "
                "this blocks charging only on batteries in parallel mode (ParEn=1).")
            if bal:
                err = f" · {bal['error']}" if bal.get("error") else ""
                warn = f" · {bal['warning']}" if bal.get("warning") else ""
                self.balance_note.setText(bal["note"] + err + warn)
            else:
                states = [d.get("charge_enabled") for d in devs]
                note = ("Charging permitted; switch off to block all" if any(v is True for v in states)
                        else "Heartbeat off" if states and all(v is False for v in states)
                        else "Waiting for charge-state readings")
                if host_on:
                    note += f" · Host control ON ({', '.join(host_on)}): CHGOff blocks charging"
                if no_par and not any(v is True for v in states):
                    note += f" · ParEn off ({', '.join(no_par)}): charging NOT blocked by LogMon"
                self.balance_note.setText(note if devs else "Needs a live I²C connection")
        for b, card in ((1, self.card1), (2, self.card2)):
            dev = devs[b - 1] if b <= len(devs) else None
            card.set_fets(dev)
            card.set_controls(dev, busy=bool(self._balance_pending or self._ship_pending
                                            or self.runner.busy("i2c_scan")))
            card.set_parallel(*parallel_status(dev, self.cfg.deadband_ma, others))
            if bal and dev is not None:
                card.set_charge_state(dev.get("charge_enabled"), "Controlled by balanced charging", enabled=False)
                continue
            if dev is None:
                card.set_charge_state(None, "Needs a live I²C connection to this battery")
                continue
            allowed = (dev.get("heartbeat") or {}).get("on")
            cc = dev.get("charge_control") or {}
            if allowed is None:
                card.set_charge_state(None, "Waiting for the first charge-state reading")
            elif dev["state"] != "ok":
                card.set_charge_state(None, f"Gauge not responding ({dev['state']})", enabled=False)
            elif cc.get("override_enabled") and cc.get("charge_allowed") is False:
                card.set_charge_state(False, HOST_CONTROL_BLOCKS_TIP)
            elif cc.get("parallel_enabled") is False:
                card.set_charge_state(None, "ParEn (parallel mode) is off: the heartbeat does not "
                                            "control charging; the BMS decides on its own.")
            else:
                card.set_charge_state(allowed)

    def _i2c_status(self, st):
        self._sync_charge_switches(st)
        i2c = st.get("i2c")
        if i2c is None:
            return
        if st["sources"] == "i2c":
            self.conn_badge.set_state({"ok": "ok", "down": "bad"}.get(i2c["state"], ""),
                                      f"I²C · {len(i2c['devices'])} BMS · {i2c['state']}")

    def _cards(self, snap, view, gap):
        row = snap["last_sample"]
        stale = self._stale(snap)
        end = float(view.x[-1]) if len(view) else 0.0
        for b, card in ((1, self.card1), (2, self.card2)):
            eta_txt = self._eta_text(view, b, gap)
            card.update_from(row, spark_arrays(view, b, end, gap), eta_txt, stale)
        self.compare_strip.update_from(None if stale else compare(row))
        hl = snap["last_health"]
        rx = snap.get("rx_rate", {})
        rx_lines = [f"UART RX {_byte_rate(rx.get('bytes_s'))} | {_rate(rx.get('lines_s'))} lines/s",
                    f"records/s: sample {_rate(rx.get('samples_s'))} | health {_rate(rx.get('health_s'))}",
                    f"flow {_rate(rx.get('flow_s'))} | parse errors {_rate(rx.get('errors_s'))}"]
        self.mcu_card.setToolTip(
            "Rolling 12-second PC receive-time average. Sample = complete grouped battery sample; "
            "health and flow = valid MCU records; parse errors = malformed record events.")
        if hl:
            idle = hl.get("idle_cpu_x100")
            self.mcu_card.set_lines([f"{_s(hl.get('activity'))} · up {uptime((hl.get('uptime_ms') or 0) / 1000)}",
                                     f"main age {num(hl.get('main_age_ms'))} ms · sample age {num(hl.get('sample_age_ms'))} ms",
                                     f"watchdog {num(hl.get('watchdog_remaining_ms'))} ms",
                                     f"[{_s(hl.get('watchdog_context'))}]",
                                     f"top {_s(hl.get('top_thread'))} · idle "
                                     f"{num(idle / 100, 1) if isinstance(idle, (int, float)) else NULL} %",
                                     *rx_lines])
            self.modem_card.set_lines([f"registered {_s(hl.get('modem_registered'))} (reg {_s(hl.get('registration'))})",
                                       f"rssi {_s(hl.get('rssi'))} · mqtt {_s(hl.get('mqtt_active'))}",
                                       f"ram {_s(hl.get('ram'))} · stack max {_s(hl.get('stack_max_pct'))} %",
                                       f"suspect {_s(hl.get('suspect'))}"])
        c = snap["counts"]
        self.quality_card.set_lines([f"committed {c.get('committed', 0)} · incomplete {c.get('incomplete', 0)}",
                                     f"missing {c.get('missing_samples', 0)} · dup {c.get('duplicates', 0)}",
                                     f"rejected {c.get('rejected', 0)} · lines {c.get('lines', 0)}",
                                     f"errors {c.get('processing_errors', 0)} · dropped {c.get('host_dropped', 0)}"])
        if hl is None:
            self.mcu_card.set_lines([f"No health record · boot {snap['boot'] or '—'}", *rx_lines])
            self.boot_badge.set_state("", f"boot {snap['boot'] or '—'}")
        else:
            self.boot_badge.set_state("", f"boot {snap['boot']} · up {dur((hl.get('uptime_ms') or 0) / 1000)}")

    def _eta_text(self, view, b, gap) -> str | None:
        if len(view) < 3:
            return None
        soc = view.col(f"b{b}_soc")
        fin = soc[np.isfinite(soc)]
        if not fin.size:
            return None
        sl = view.span(view.x[-1] - 3700, view.x[-1])
        cap, src = self.capacity[b]
        e = eta(view.x[sl], view.col(f"b{b}_i")[sl], float(fin[-1]), float(view.x[-1]), gap,
                self.cfg.deadband_ma, cap, src)
        return e.text() if e else None

    def _stale(self, snap) -> bool:
        if self.ctl.mode != "live" or snap["last_sample_now"] is None:
            return False
        return time.monotonic() - snap["last_sample_now"] > 10.0

    def _quality(self, st, snap, view):
        mode, now = self.ctl.mode, time.monotonic()
        if self.ctl.engine is None:
            self.qual_badge.hide()
        else:
            self.qual_badge.show()
        if st["progress"] is not None:
            self.qual_badge.set_state("info", f"{'Replaying' if mode == 'replay' else 'Loading'} "
                                              f"{st['progress'] * 100:.0f} %")
        elif mode in ("replay", "loaded", "stopped"):
            self.qual_badge.set_state("info", "Saved data")
        elif snap["last_sample_now"] is None:
            self.qual_badge.set_state("", "Waiting for data")
        elif snap["last_invalid_now"] is not None and now - snap["last_invalid_now"] < 15:
            self.qual_badge.set_state("bad", "Device reports invalid reading")
        elif self._stale(snap):
            self.qual_badge.set_state("warn", "Stale data")
        elif view.mode == "uptime":
            self.qual_badge.set_state("warn", "Device clock not trusted")
        else:
            interval = self.cfg.i2c_interval_s if st.get("sources") == "i2c" else 2.0
            self.qual_badge.set_state("ok", f"Live · {interval:g} s")
        row = snap["last_sample"]
        ch = row.get("charger_present") if row else None
        self.chg_badge.setVisible(row is not None)
        self.chg_badge.set_state("ok" if ch == 1 else "" if ch == 0 else "warn",
                                 "Charger connected" if ch == 1 else "No charger" if ch == 0 else "Charger unknown")
        eng = self.ctl.engine
        if mode == "live" and self._stale(snap):
            self.banners.show_banner("stale", "warn", f"No new sample for {dur(now - snap['last_sample_now'])}. "
                                                      "Values shown may be out of date.")
        else:
            self.banners.hide_banner("stale")
        if mode == "live" and eng.hb_open:
            self.banners.show_banner("hb", "bad", "The MCU stopped sending health records "
                                                  "(serial port still open). Auto reset follows the silence rule.")
        else:
            self.banners.hide_banner("hb")
        if mode == "live" and snap["conn"].startswith("DISCONNECTED"):
            self.banners.show_banner("serial", "bad", f"Serial port lost: {snap['conn'][13:]} — retrying every second.")
        else:
            self.banners.hide_banner("serial")
        errs = snap["counts"].get("processing_errors", 0)
        if errs:
            self.banners.show_banner("errors", "warn", f"{errs} line(s) could not be processed — see Events → "
                                                       "Incidents (PROCESSING_ERROR). Capture continues.")

    # ---- analysis (workers) -------------------------------------------------------------------------
    def run_analysis(self, force: bool = False):
        eng = self.ctl.engine
        if eng is None:
            return
        cfg, mode, tz = self.cfg, self.history.axis_choice, self.tz
        self.last_analysis = time.monotonic()

        def work():
            rep = build_report(eng, cfg, mode)
            view = eng.series.view(mode)
            gap = rep["gap_limit_s"]
            sci = science(view, cfg, gap) if len(view) else {}
            forecasts, hist = {}, {}
            if len(view):
                end = float(view.x[-1])
                for b in (1, 2):
                    a = rep["batteries"][b]
                    soc = view.col(f"b{b}_soc")
                    fin = soc[np.isfinite(soc)]
                    forecasts[b] = soc_forecast(view.x, view.col(f"b{b}_i"), float(fin[-1]) if fin.size else None,
                                                end, gap, a["capacity"]["used_mah"], deadband=cfg.deadband_ma)
                    sl = view.span(end - 2 * 3600, end)
                    hist[b] = (view.x[sl], soc[sl])
            return rep, sci, forecasts, hist, view.mode
        self.runner.submit("analysis", work, self._analysis_done)

    def _analysis_done(self, result, error):
        if error:
            self.banners.show_banner("analysis", "bad", f"Analysis failed: {error.splitlines()[0]}")
            return
        self.banners.hide_banner("analysis")
        rep, sci, forecasts, hist, mode = result
        self.rep = rep
        for b, a in rep["batteries"].items():
            self.capacity[b] = (a["capacity"]["used_mah"], a["capacity"]["source"])
        self.summary_tab.show_report(rep)
        self.pred_tab.show_report(rep, forecasts, hist, self.tz)
        self.sci_tab.show_science(sci, mode == "time", self.tz)
        self.find_tab.show_findings(rep["findings"], mode, self.tz)
        self.report_tab.show_text(render_text(rep))
        span = rep["span"]
        if span["first"] is not None:
            win = self.history.current_window()
            self.energy_tab.set_context(mode, self.tz, (span["first"], span["last"]),
                                        (win.start, win.end) if win else None)
        lines = []
        for b, a in rep["batteries"].items():
            lines.append(f"<span style='color:{battery_colour(b)}'>{'●' if b == 1 else '■'}</span> "
                         f"<b>Battery {b}</b>: {escape(a['eta_text'] or 'insufficient data')}")
            for label, tr in (("cut-off", a["voltage_eta"]), ("hot", a["thermal_eta"])):
                if tr is not None and tr.eta_s is not None:
                    lines.append(f"&nbsp;&nbsp;{label} in ≈ {dur(tr.eta_s)}")
        self.pred_text.setText("<br>".join(lines))
        self.find_list.clear()
        for f in rep["findings"][:8]:
            it = QtWidgets.QListWidgetItem(f"[{f.severity}] {f.message}")
            it.setData(QtCore.Qt.UserRole, (f.start, f.end))
            it.setForeground(QtGui.QColor(tok("bad") if f.severity == "high" else tok("warn")
                                          if f.severity == "warn" else tok("muted")))
            self.find_list.addItem(it)
        if not rep["findings"]:
            self.find_list.addItem("No findings.")
        cross = next((e for e in rep["events"] if e.kind == "cross_charge_suspected" and e.end is None), None)
        if cross:
            self.banners.show_banner("cross", "warn", f"Suspected cross-charging: Battery {cross.detail['donor']} "
                                     f"discharges while Battery {cross.detail['recipient']} charges with no charger. "
                                     "Board loads mean this is not a transfer measurement.")
        else:
            self.banners.hide_banner("cross")
        self._refresh_events()

    def _refresh_events(self):
        eng = self.ctl.engine
        if eng is None:
            return
        view = eng.series.view(self.history.axis_choice)
        if not len(view):
            return
        cfg, end = self.cfg, float(view.x[-1])
        now = time.time() if (self.ctl.mode == "live" and view.mode == "time") else end
        open_after = end - cfg.open_grace_s if self.ctl.mode == "live" else None
        win = self.history.current_window()

        def scope_range(idx):
            if idx == 0:
                return end - 86400, end + 1
            if idx == 1 and win is not None:
                return win.start, win.end
            return None, None

        panels = (("full", self.events_full), ("mini", self.events_mini), ("side", self.events_side))
        scopes = {name: scope_range(panel.scope.currentIndex()) for name, panel in panels}   # GUI thread only

        def work():
            cache, out = {}, {}
            for name, rng in scopes.items():
                if rng not in cache:
                    cache[rng] = all_events(view, cfg, rng[0], rng[1], open_after)
                out[name] = cache[rng]
            return out

        def done(res, err):
            if err:
                return
            for name, panel in panels:
                panel.show_events(res[name], view.mode, self.tz, now)
        self.runner.submit("events", work, done)

    def _range_table(self, a: float, b: float):
        eng = self.ctl.engine
        if eng is None:
            return
        view, cfg = eng.series.view(self.history.axis_choice), self.cfg
        shown = self.history.state.batteries()

        def work():
            if not len(view):
                return []
            gap = effective_gap(view.x, cfg.max_gap_s)
            start = max(a, float(view.x[0]))
            return [range_summary(view, k, start, b, cfg, gap) for k in shown]

        def done(rows, err):
            if err:
                return
            body = []
            for s in rows:
                if not s:
                    continue
                body.append([f"{'●' if s['battery'] == 1 else '■'} Battery {s['battery']}", num(s["charged_mah"], 1),
                             num(s["discharged_mah"], 1), signed(s["net_mah"], 1), num(s["wh_in"], 3),
                             num(s["wh_out"], 3), num(s["equiv_cycles"], 3),
                             f"{num((s['v'] or {}).get('min'))}–{num((s['v'] or {}).get('max'))}",
                             f"{num((s['t'] or {}).get('min'), 1)}–{num((s['t'] or {}).get('max'), 1)}",
                             f"{num((s['i'] or {}).get('min'))} … {num((s['i'] or {}).get('max'))}",
                             _period_current(s["avg_current_ma"]),
                             num(s["soc_avg_tw"], 1), f"{num(s['coverage_pct'], 0)} %", s["samples"]])
            fill(self.range_tbl, body)
            self.range_fine.setText(
                "Net = charged − discharged (positive = the battery gained charge). Coverage = share of the window "
                "that could be integrated; gaps are excluded, never bridged. Equivalent cycles = discharged mAh ÷ "
                f"{num(cfg.reference_capacity_mah)} mAh reference capacity (Settings → Analysis).")
            if self.rep is not None and self.rep["span"]["first"] is not None:
                self.energy_tab.set_context(view.mode, self.tz, (self.rep["span"]["first"], self.rep["span"]["last"]),
                                            (a, b))
        self.runner.submit("range", work, done)
        self._refresh_events()

    def _energy(self, a: float, b: float):
        eng = self.ctl.engine
        if eng is None:
            return
        view, cfg = eng.series.view(self.history.axis_choice), self.cfg
        data_end = time.time() if (self.ctl.mode == "live" and view.mode == "time") else None

        def work():
            gap = effective_gap(view.x, cfg.max_gap_s)
            return [range_summary(view, k, a, b, cfg, gap, data_end) for k in (1, 2)]
        self.runner.submit("energy", work, lambda rows, err: self.energy_tab.show_result(a, b, rows or []))

    def _compare(self, runs: list, metric: str):
        cfg = self.cfg

        def work():
            from ..analysis import battery as bat
            from ..engine import Engine
            from ..runs import LoadJob
            curves = []
            for path in runs:
                eng = Engine(Config(**{**cfg.__dict__, "write_files": False}))
                job = LoadJob(eng, path)
                job.run()
                v = eng.series.view("auto")
                if not len(v):
                    continue
                gap = effective_gap(v.x, cfg.max_gap_s)
                name = Path(path).name
                if metric == "vq":
                    ica = bat.ica(v.x, v.col("b1_v"), v.col("b1_i"), gap, cfg.deadband_ma, cfg.ica_dv_mv)
                    if ica:
                        longest = max(ica, key=lambda c: c.q_total_mah)
                        curves.append((name, longest.vq_q, longest.vq_v))
                else:
                    step = max(1, len(v) // 2000)
                    curves.append((name, (v.x[::step] - v.x[0]) / 3600.0, v.col("b1_soc")[::step]))
            return curves
        self.runner.submit("compare", work, lambda c, err: self.cmp_tab.show_curves(c or [], metric)
                           if not err else self.cmp_tab.msg.setText(err.splitlines()[0]))

    # ---- navigation, annotations ----------------------------------------------------------------------
    def jump_to(self, start: float, end: float):
        self.tabs.setCurrentIndex(1)
        self.history.show_window(start, end)

    def annotate(self, x):
        if x is None or self.ctl.engine is None:
            return
        text, ok = QtWidgets.QInputDialog.getText(self, "Annotation", "Note at this time:")
        if not ok or not text.strip():
            return
        try:
            self.ctl.annotate(self.history.mode, float(x), text.strip())
        except RuntimeError as exc:
            self.banners.show_banner("annotate", "warn", str(exc))
            return
        self._push_views(force=True)

    # ---- exports ---------------------------------------------------------------------------------------------
    def export_csv(self):
        eng = self.ctl.engine
        win = self.history.current_window()
        if eng is None or win is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export visible window", "logmon_window.csv",
                                                        "CSV (*.csv)")
        if not path:
            return
        view = eng.series.view(self.history.axis_choice)
        sl = view.span(win.start, win.end)
        cols = ["seq", "b1_v", "b1_soc", "b1_i", "b1_iavg", "b1_t", "b2_v", "b2_soc", "b2_i", "b2_iavg", "b2_t", "charger"]
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["time_local" if view.mode == "time" else "uptime_s", "boot_id"] + cols)
            xs, seg = view.x[sl], view.seg[sl]
            data = [view.cols[c][sl] for c in cols]
            for k in range(len(xs)):
                t = (datetime.fromtimestamp(xs[k], self.tz).isoformat(timespec="milliseconds")
                     if view.mode == "time" else f"{xs[k]:.3f}")
                vals = ["" if (isinstance(d[k], float) and np.isnan(d[k])) or (d.dtype.kind == "i" and d[k] == -1)
                        else (int(d[k]) if d.dtype.kind == "i" else float(d[k])) for d in data]
                w.writerow([t, view.boots[seg[k]]] + vals)
        self.banners.show_banner("export", "ok", f"Exported {len(xs)} samples to {path}")

    def export_report(self, kind: str):
        if self.rep is None:
            self.banners.show_banner("export", "warn", "Run the analysis first (Report → Refresh analysis).")
            return
        ext = {"html": "HTML (*.html)", "json": "JSON (*.json)", "pdf": "PDF (*.pdf)", "txt": "Text (*.txt)"}[kind]
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export report", f"logmon_report.{kind}", ext)
        if not path:
            return
        eng = self.ctl.engine
        if kind == "html":
            Path(path).write_text(render_html(self.rep, eng.series.view(self.history.axis_choice), self.cfg, self.tz),
                                  encoding="utf-8")
        elif kind == "json":
            Path(path).write_text(render_json(self.rep), encoding="utf-8")
        elif kind == "txt":
            Path(path).write_text(render_text(self.rep), encoding="utf-8")
        else:
            self.export_pdf(path)
        self.banners.show_banner("export", "ok", f"Report written to {path}")

    def export_pdf(self, path: str):
        doc = QtGui.QTextDocument()
        img = self.history.glw.grab().toImage()
        doc.addResource(QtGui.QTextDocument.ImageResource, QtCore.QUrl("history.png"), img)
        rep = self.rep
        html = (f"<h2>logmon analysis report</h2><p>{escape(rep['generated_at'])} · span "
                f"{escape(dur(rep['span']['duration_s']))} · {rep['span']['samples']} samples</p>"
                f"<img src='history.png' width='640'><pre style='font-size:7pt'>{escape(render_text(rep))}</pre>")
        doc.setHtml(html)
        writer = QtGui.QPdfWriter(path)
        writer.setPageSize(QtGui.QPageSize(QtGui.QPageSize.A4))
        writer.setResolution(96)
        doc.print_(writer)

    # ---- settings, theme, misc ------------------------------------------------------------------------------
    def open_settings(self):
        d = SettingsDialog(self.cfg, self)
        d.applied.connect(self._settings_applied)
        d.exec()

    def _settings_applied(self):
        self.tz = get_tz(self.cfg.tz)
        for panel in (self.history, self.mini):
            panel.set_timezone(self.cfg.tz)
        self.notifier.enabled = self.cfg.notify
        apply_theme(QtWidgets.QApplication.instance(), self.cfg.theme)
        self.run_analysis(force=True)

    def toggle_theme(self):
        self.cfg.theme = "dark" if self.cfg.theme == "light" else "light"
        apply_theme(QtWidgets.QApplication.instance(), self.cfg.theme)
        try:
            from ..config import save_config
            save_config(self.cfg)
        except OSError:
            pass
        self.banners.show_banner("theme", "info", "Theme changed. Charts pick up all new colours after a restart.")

    def about(self):
        QtWidgets.QMessageBox.about(self, "About logmon",
                                    f"<b>logmon {__version__}</b><br>Monitor and analysis workbench for the "
                                    "nRF54L15 battery-discharge rig.<br>Target UART is receive-only; the only "
                                    "command ever sent is @DKCTL,RESET to the DK.")

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        urls = e.mimeData().urls()
        if not urls:
            return
        p = Path(urls[0].toLocalFile())
        if p.is_dir():
            self.open_run(str(p))
        elif p.is_file():
            self.open_log(str(p))

    def closeEvent(self, e):
        if self._ship_pending or self._balance_pending:
            e.ignore()
            self.banners.show_banner("closing", "warn", "Wait for the hardware command to finish before closing.")
            return
        self.timer.stop()
        QtCore.QSettings("logmon", "logmon").setValue("geometry", self.saveGeometry())
        self.data_tab.shutdown()
        try:
            self.ctl.shutdown()
        except RuntimeError as exc:
            e.ignore()
            self.timer.start()
            self.banners.show_banner("closing", "warn", str(exc))
            return
        self.runner.wait(5000)
        super().closeEvent(e)


def run_gui(cfg: Config | None = None, replay: str = "", run: str = "") -> int:
    """Start the desktop application (blocks until the window closes)."""
    cfg = cfg or load_config()
    QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_ShareOpenGLContexts)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    app.setApplicationName("logmon")
    app.setDesktopFileName("logmon")
    app.setOrganizationName("logmon")
    apply_theme(app, cfg.theme)
    win = MainWindow(cfg)
    win.show()
    if not projects.list_projects(cfg.out_dir) and not run and not replay:
        win.first_run_setup()
    elif not run and not replay:
        win.startup_project_prompt()
    if run:
        win.open_run(run)
    elif replay:
        win.open_log(replay)
    return app.exec()
