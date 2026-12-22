"""Main application window."""
from __future__ import annotations

from PyQt5.QtCore import Qt, QEvent, QTimer
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QSplitter, QWidget, QHBoxLayout, QVBoxLayout,
    QLabel, QPushButton, QComboBox, QDoubleSpinBox, QStatusBar, QShortcut,
)

from .annotation_dock import AnnotationDock
from .constants import TREE_WIDTH, STYLE_PATH, BADGE_COLORS
from .colormaps import COLORMAP_NAMES
from .data_model import SeriesMeta, GroupedSeriesMeta
from .tilt_evdev import TiltWheelReader
from .tree_panel import StudyTreeWidget
from .quad_view import QuadView
from .report_panel import ReportPanel
from .segments_dock import SegmentsDock
from .view_cell import ViewCell

# Reports open over the right two image panels and this much of the left two.
_REPORT_EXTRA = 220
# From this screen width on the Segments dock stands beside the Workspace dock;
# on a narrower screen the two share one place as tabs.
_SIDE_BY_SIDE_MIN = 1800


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Vidi")
        self.resize(1400, 900)

        self._build_ui()
        self._connect_signals()
        self._load_stylesheet()
        self._inject_tc_panel()

    # ── UI construction ───────────────────────────────────────────────────

    def _build_ui(self) -> None:
        # ── Toolbar ────────────────────────────────────────────────────────
        toolbar = QWidget()
        toolbar.setObjectName("toolbar")
        toolbar.setFixedHeight(44)

        self._sidebar_btn = QPushButton("☰")
        self._sidebar_btn.setObjectName("sidebarBtn")
        self._sidebar_btn.setCheckable(True)
        self._sidebar_btn.setChecked(True)
        self._sidebar_btn.setFixedWidth(32)
        self._sidebar_btn.setToolTip("Show/hide the study list (Ctrl+B)")
        self._sidebar_btn.toggled.connect(self._on_sidebar_btn)

        self._cmap_combo = QComboBox()
        self._cmap_combo.addItems(COLORMAP_NAMES)
        self._cmap_combo.setCurrentText("Gray")

        cmap_lbl = QLabel("Colormap")
        cmap_lbl.setStyleSheet("color: #6c7086;")

        self._invert_btn = QPushButton("Invert")
        self._invert_btn.setCheckable(True)
        self._invert_btn.setToolTip("Invert the colormap (Ctrl+I)")

        self._wc_spin = QDoubleSpinBox()
        self._wc_spin.setRange(-100000, 100000)
        self._wc_spin.setValue(2048)
        self._wc_spin.setPrefix("C: ")
        self._wc_spin.setDecimals(1)
        self._wc_spin.setSingleStep(10)
        self._wc_spin.setFixedWidth(110)

        self._ww_spin = QDoubleSpinBox()
        self._ww_spin.setRange(1, 200000)
        self._ww_spin.setValue(4096)
        self._ww_spin.setPrefix("W: ")
        self._ww_spin.setDecimals(1)
        self._ww_spin.setSingleStep(10)
        self._ww_spin.setFixedWidth(110)

        reset_btn = QPushButton("Reset W/L")
        reset_btn.clicked.connect(self._reset_wl)

        self._ws_btn = QPushButton("Workspace")
        self._ws_btn.setObjectName("wsBtn")
        self._ws_btn.setCheckable(True)
        self._ws_btn.setToolTip("Annotation workspace: segment masks / crop ROIs over a "
                                "directory or list of images and export them (Ctrl+Shift+W)")

        self._seg_btn = QPushButton("Segments")
        self._seg_btn.setObjectName("segBtn")
        self._seg_btn.setCheckable(True)
        self._seg_btn.setToolTip("Labels of the mask shown over the active panel: which to draw, "
                                 "filled or outlined (Ctrl+Shift+M).\nA mask gets onto a panel by "
                                 "dropping its file on the image, or from a Workspace list "
                                 "with a mask column.")

        self._report_btn = QPushButton("Reports")
        self._report_btn.setObjectName("reportBtn")
        self._report_btn.setCheckable(True)
        self._report_btn.setToolTip("Read text reports — a folder of .txt / .rtf files or CSV tables\n"
                                    "with one report per row — in place of the right two image "
                                    "panels (Ctrl+Shift+R)")

        self._type_badge = QLabel("")
        self._type_badge.setObjectName("typeLabel")
        self._type_badge.setMinimumWidth(50)

        tb_lay = QHBoxLayout(toolbar)
        tb_lay.setContentsMargins(12, 6, 12, 6)
        tb_lay.setSpacing(10)
        tb_lay.addWidget(self._sidebar_btn)
        tb_lay.addWidget(cmap_lbl)
        tb_lay.addWidget(self._cmap_combo)
        tb_lay.addWidget(self._invert_btn)
        tb_lay.addWidget(self._wc_spin)
        tb_lay.addWidget(self._ww_spin)
        tb_lay.addWidget(reset_btn)
        tb_lay.addWidget(self._ws_btn)
        tb_lay.addWidget(self._seg_btn)
        tb_lay.addWidget(self._report_btn)
        tb_lay.addStretch(1)
        tb_lay.addWidget(self._type_badge)

        # ── Tree + quad viewer + reports splitter ──────────────────────────
        self._tree = StudyTreeWidget()
        self._quad = QuadView()
        self._report_panel = ReportPanel()      # hidden until requested
        self._report_panel.hide()
        self._report_width = 0                  # as left by the user; 0 = not shown yet

        self._tree.setMinimumWidth(200)
        self._tree.setMaximumWidth(450)

        self._splitter = QSplitter(Qt.Horizontal)
        self._splitter.addWidget(self._tree)
        self._splitter.addWidget(self._quad)
        self._splitter.addWidget(self._report_panel)
        self._splitter.setSizes([TREE_WIDTH, 1100, 0])
        self._splitter.setStretchFactor(1, 1)
        # Don't let a splitter drag collapse a pane to an invisible sliver —
        # hiding the tree or the reports goes through their toolbar buttons /
        # shortcuts, which can bring them back.
        self._splitter.setChildrenCollapsible(False)
        self._tree_width = TREE_WIDTH

        # ── Status bar ─────────────────────────────────────────────────────
        sb = QStatusBar()
        self.setStatusBar(sb)
        self._status_series   = QLabel("No series selected")
        self._status_pixel    = QLabel("")
        self._status_progress = QLabel("")
        for lbl in (self._status_series, self._status_pixel):
            sb.addWidget(lbl)
            lbl.setObjectName("statusLabel")
        sb.addPermanentWidget(self._status_progress)
        self._status_progress.setObjectName("statusLabel")

        from .gpu import GPU
        if GPU.available:
            try:
                import cupy as cp
                dev_name = cp.cuda.runtime.getDeviceProperties(0)["name"].decode()
            except Exception:
                dev_name = "GPU"
            gpu_lbl = QLabel(f"⚡ {dev_name}")
            gpu_lbl.setStyleSheet("color:#a6e3a1; font-size:10px; padding:0 6px;")
            sb.addPermanentWidget(gpu_lbl)

        # ── Root layout ────────────────────────────────────────────────────
        central = QWidget()
        root_lay = QVBoxLayout(central)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)
        root_lay.addWidget(toolbar)
        root_lay.addWidget(self._splitter, 1)
        self.setCentralWidget(central)

        # ── Annotation workspace dock (hidden until requested) ─────────────
        self._dock = AnnotationDock(self._quad, self)
        self.addDockWidget(Qt.RightDockWidgetArea, self._dock)
        self._dock.hide()

        # ── Segments dock: labels of the mask on the active panel ──────────
        # Not under the Workspace dock: the label list is the legend of the
        # colours and needs its full height, as the item list does. Beside it
        # where the screen has the width, else as a tab of the same place.
        self._seg_dock = SegmentsDock(self._quad, self)
        self.addDockWidget(Qt.RightDockWidgetArea, self._seg_dock)
        screen = QApplication.primaryScreen()
        if screen is not None and screen.availableGeometry().width() >= _SIDE_BY_SIDE_MIN:
            self.splitDockWidget(self._seg_dock, self._dock, Qt.Horizontal)
        else:
            self.tabifyDockWidget(self._dock, self._seg_dock)
        self._seg_dock.hide()
        # Widths of the two docks while they stand side by side: closing one
        # gives its width back to the images (see _on_dock_toggled).
        self._dock_widths: dict = {}
        for dock in (self._dock, self._seg_dock):
            dock.installEventFilter(self)       # its own close button

    def _connect_signals(self) -> None:
        QShortcut(QKeySequence("Ctrl+B"), self).activated.connect(self._toggle_sidebar)
        QShortcut(QKeySequence("Ctrl+I"), self).activated.connect(self._invert_btn.toggle)
        # Dock shortcuts are application-wide so they keep working when the
        # dock floats; each handler no-ops while the dock is hidden.
        for keys, slot in (("Ctrl+Shift+W", self._ws_btn.toggle),
                           ("Ctrl+Shift+M", self._seg_btn.toggle),
                           ("Ctrl+Shift+R", self._report_btn.toggle),
                           ("Ctrl+S", self._dock.save_and_next),
                           ("Ctrl+Z", self._dock.undo),
                           (Qt.Key_M, lambda: self._quad.active_cell().toggle_segmentation()),
                           (Qt.Key_Delete, self._dock.toggle_delete),
                           (Qt.Key_Backspace, self._dock.toggle_delete)):   # Mac "delete"
            sc = QShortcut(QKeySequence(keys), self)
            sc.setContext(Qt.ApplicationShortcut)
            sc.activated.connect(slot)

        # Workspace dock ↔ toolbar button, tools follow the active panel. The
        # button follows the dock's own show / close switch, not visibilityChanged:
        # that one also reports a dock that is merely the tab behind another.
        self._ws_btn.toggled.connect(lambda on: self._show_dock(self._dock, on))
        self._dock.toggleViewAction().toggled.connect(self._on_dock_visibility)
        self._dock.toggleViewAction().toggled.connect(
            lambda on: self._on_dock_toggled(self._dock, on))
        self._tree.root_changed.connect(self._dock.set_start_dir)
        self._quad.active_cell_changed.connect(self._dock.on_active_cell_changed)
        # A saved item leaves the panel not inverted, also for the item that follows.
        self._dock.item_saved.connect(lambda: self._invert_btn.setChecked(False))

        # Segments dock ↔ toolbar button; it comes up by itself with the first mask
        self._seg_btn.toggled.connect(lambda on: self._show_dock(self._seg_dock, on))
        self._seg_dock.toggleViewAction().toggled.connect(self._on_seg_dock_visibility)
        self._seg_dock.toggleViewAction().toggled.connect(
            lambda on: self._on_dock_toggled(self._seg_dock, on))
        self._seg_dock.mask_shown.connect(self._on_first_mask)
        for cell in self._quad.cells():
            cell.message.connect(lambda text: self.statusBar().showMessage(text, 10000))
        # A mask table made in the study list can be opened as a workspace at once
        self._tree.mask_table_created.connect(self._open_mask_table)

        # Reports panel ↔ toolbar button
        self._report_btn.toggled.connect(self._on_report_btn)
        self._tree.root_changed.connect(self._report_panel.set_start_dir)

        # Tree → active cell load
        self._tree.series_selected.connect(self._on_series_selected)

        # Quad → toolbar sync
        self._quad.active_cell_changed.connect(self._on_active_cell_changed)
        self._quad.wl_changed.connect(self._on_viewer_wl)
        self._quad.pixel_hovered.connect(self._on_pixel_hovered)

        # Toolbar → quad
        self._cmap_combo.currentTextChanged.connect(self._quad.set_colormap)
        self._invert_btn.toggled.connect(self._quad.set_invert)
        self._wc_spin.valueChanged.connect(self._on_toolbar_wl)
        self._ww_spin.valueChanged.connect(self._on_toolbar_wl)

        # Tilt wheel → time scrub via kernel evdev (Linux; Qt drops isolated
        # horizontal detents on X11 — see tilt_evdev.py). Falls back to the
        # Qt wheel path in ViewCell when the devices aren't readable.
        self._tilt_reader = TiltWheelReader(self)
        if self._tilt_reader.start():
            ViewCell.qt_tilt_suppressed = True
            self._tilt_reader.tilt_stepped.connect(self._on_tilt_stepped)

    def _load_stylesheet(self) -> None:
        try:
            import os as _os
            with open(STYLE_PATH) as f:
                css = f.read()
            style_dir = _os.path.dirname(_os.path.abspath(STYLE_PATH))
            css = css.replace("{STYLE_DIR}", style_dir)
            self.setStyleSheet(css)
        except Exception:
            pass

    def _inject_tc_panel(self) -> None:
        panel = self._tree.tc_panel
        for cell in self._quad._cells:
            cell.set_tc_panel(panel)

    # ── Slots ─────────────────────────────────────────────────────────────

    def _on_series_selected(self, meta) -> None:
        """Load into the currently active cell."""
        cell = self._quad.active_cell()
        cell.load_meta(meta)
        self._dock.on_active_cell_changed(cell)   # keep the dock's tool on the panel

        if isinstance(meta, GroupedSeriesMeta):
            self._status_series.setText(
                f"{meta.study_name}  /  {meta.group_name}  "
                f"(×{meta.n_timepoints} timepoints)"
            )
        else:
            self._status_series.setText(
                f"{meta.study_name}  /  {meta.series_name}  ({meta.n_files} files)"
            )

    def _on_active_cell_changed(self, cell: ViewCell) -> None:
        """Sync toolbar W/L spinboxes to the newly activated cell."""
        wc, ww = cell.current_wl()
        self._sync_wl_spins(wc, ww)
        self._invert_btn.blockSignals(True)
        self._invert_btn.setChecked(cell.invert())
        self._invert_btn.blockSignals(False)
        sd = cell.series_data()
        if sd:
            self._show_type_badge(sd.series_type.value)
        else:
            self._type_badge.setText("")
        cell.refresh_tc_panel()

    def _on_viewer_wl(self, wc: float, ww: float) -> None:
        self._sync_wl_spins(wc, ww)

    def _on_tilt_stepped(self, steps: int) -> None:
        # evdev events are global — only scrub while the viewer is focused.
        if QApplication.activeWindow() is None:
            return
        self._quad.active_cell().step_time(steps, wrap=True)

    def _sync_wl_spins(self, wc: float, ww: float) -> None:
        self._wc_spin.blockSignals(True)
        self._ww_spin.blockSignals(True)
        self._wc_spin.setValue(wc)
        self._ww_spin.setValue(ww)
        self._wc_spin.blockSignals(False)
        self._ww_spin.blockSignals(False)

    def _on_toolbar_wl(self) -> None:
        self._quad.set_wl(self._wc_spin.value(), self._ww_spin.value())

    def _on_pixel_hovered(self, x: int, y: int, val: float) -> None:
        self._status_pixel.setText(f"x={x}  y={y}  val={val:.0f}")

    def _reset_wl(self) -> None:
        self._quad.reset_wl()

    def _show_type_badge(self, type_str: str) -> None:
        color = BADGE_COLORS.get(type_str, "#cdd6f4")
        self._type_badge.setText(type_str)
        self._type_badge.setStyleSheet(
            f"color: {color}; font-weight: bold; font-size: 11px;"
            f"padding: 2px 8px; border-radius: 4px;"
            f"background: {color}22;"
        )

    def _toggle_sidebar(self) -> None:
        if self._tree.isVisible():
            self._tree_width = self._splitter.sizes()[0] or self._tree_width
            self._tree.hide()
        else:
            self._tree.show()
            _, quad_w, report_w = self._splitter.sizes()
            self._splitter.setSizes([self._tree_width, quad_w - self._tree_width, report_w])
        self._sidebar_btn.blockSignals(True)
        self._sidebar_btn.setChecked(self._tree.isVisible())
        self._sidebar_btn.blockSignals(False)

    def _on_sidebar_btn(self, checked: bool) -> None:
        if checked != self._tree.isVisible():
            self._toggle_sidebar()

    def _on_dock_visibility(self, visible: bool) -> None:
        self._ws_btn.blockSignals(True)
        self._ws_btn.setChecked(visible)
        self._ws_btn.blockSignals(False)

    def _on_first_mask(self) -> None:
        """The first mask of the session opens the Segments dock. Later ones
        do not: a dock the user has closed stays closed while they step
        through a list (the toolbar button brings it back)."""
        self._seg_dock.mask_shown.disconnect(self._on_first_mask)
        self._seg_dock.show()

    def _show_dock(self, dock, on: bool) -> None:
        """Toolbar button → dock. Where the docks share one place as tabs, a
        dock that is switched on also comes to the front."""
        if not on:
            self._note_dock_widths()
        dock.setVisible(on)
        if on:
            dock.raise_()

    # Two docks side by side: Qt keeps the width of their side of the window
    # when one of them is closed, so the one that is left would spread over
    # both places. Instead it keeps its own width and the images get the rest;
    # reopening the other one takes its width back from the images.

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Close and obj in (self._dock, self._seg_dock):
            self._note_dock_widths()            # closed with the dock's own button
        return super().eventFilter(obj, event)

    def _docks_side_by_side(self) -> bool:
        a, b = self._dock, self._seg_dock
        return (not a.isHidden() and not b.isHidden()
                and not a.isFloating() and not b.isFloating()
                and b not in self.tabifiedDockWidgets(a)
                and self.dockWidgetArea(a) == self.dockWidgetArea(b)
                and a.geometry().left() != b.geometry().left()
                and abs(a.geometry().top() - b.geometry().top()) < 10)

    def _note_dock_widths(self) -> None:
        """One of the two docks is about to be closed: keep both widths."""
        a, b = self._dock, self._seg_dock
        if a.isHidden() or b.isHidden():
            return                  # the other one is closed already: what was kept then holds
        self._dock_widths = ({a: a.width(), b: b.width()} if self._docks_side_by_side() else {})

    def _on_dock_toggled(self, dock, shown: bool) -> None:
        other = self._seg_dock if dock is self._dock else self._dock
        mine, theirs = self._dock_widths.get(dock), self._dock_widths.get(other)
        if not mine or not theirs or other.isHidden() or other.isFloating():
            return                              # they were not side by side
        if shown:       # both back to the widths they had side by side
            QTimer.singleShot(0, lambda: self.resizeDocks([dock, other], [mine, theirs],
                                                          Qt.Horizontal))
        else:
            QTimer.singleShot(0, lambda: self.resizeDocks([other], [theirs], Qt.Horizontal))

    def _on_seg_dock_visibility(self, visible: bool) -> None:
        self._seg_btn.blockSignals(True)
        self._seg_btn.setChecked(visible)
        self._seg_btn.blockSignals(False)

    def _open_mask_table(self, path: str) -> None:
        self._ws_btn.setChecked(True)
        self._dock.open_list_file(path)

    def _on_report_btn(self, checked: bool) -> None:
        """Reports take the place of the right two image panels, which come
        back (with whatever is loaded in them) when Reports are closed. The
        width left by dragging the divider is kept for the next time."""
        tree_w, quad_w, report_w = self._splitter.sizes()
        if checked:
            room = quad_w - self._quad.cell_at(0).minimumSizeHint().width()
            report_w = min(self._report_width or quad_w // 2 + _REPORT_EXTRA, room)
            self._quad.set_right_column_hidden(True)
            self._report_panel.show()
            self._splitter.setSizes([tree_w, quad_w - report_w, report_w])
        else:
            self._report_width = report_w
            self._report_panel.hide()
            self._quad.set_right_column_hidden(False)
            self._splitter.setSizes([tree_w, quad_w + report_w, 0])

    def closeEvent(self, event) -> None:
        self._quad.cancel_all()
        self._report_panel.shutdown()
        super().closeEvent(event)
