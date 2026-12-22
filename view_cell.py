"""Single panel cell for the 4-panel quad view."""
from __future__ import annotations

import os

import numpy as np
from PyQt5.QtCore import Qt, QTimer, QEvent, pyqtSignal
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QSlider, QLabel, QDoubleSpinBox,
    QSizePolicy, QStackedWidget,
)

from .dicom_info import corner_texts, detail_groups
from .image_canvas import ImageCanvas
from .loader import LoaderWorker
from .data_model import SeriesData, SeriesType
from .constants import DEFAULT_FPS, MAX_FPS
from .segmentation import (
    MAX_GUESS_VALUES, MAX_LABELS, MaskError, mask_candidate, mask_kind, read_segmentation,
)
from . import drag_state


# (acq_plane, view_mode) → which array axis to cut through
# 'z' = vol[z,:,:]  (acquisition plane)
# 'y' = vol[:,y,:]  (reformat — uses flip_reformat + r1 aspect)
# 'x' = vol[:,:,x]  (reformat — uses flip_reformat + r2 aspect)
_AXIS = {
    ("AXIAL",    "AXIAL"):    "z",
    ("AXIAL",    "CORONAL"):  "y",
    ("AXIAL",    "SAGITTAL"): "x",
    ("CORONAL",  "CORONAL"):  "z",
    ("CORONAL",  "AXIAL"):    "y",
    ("CORONAL",  "SAGITTAL"): "x",
    ("SAGITTAL", "SAGITTAL"): "z",
    ("SAGITTAL", "AXIAL"):    "y",
    ("SAGITTAL", "CORONAL"):  "x",
    ("OBLIQUE",  "AXIAL"):    "z",
    ("OBLIQUE",  "CORONAL"):  "y",
    ("OBLIQUE",  "SAGITTAL"): "x",
}

_VIEWS = ("AXIAL", "CORONAL", "SAGITTAL")


class ViewCell(QWidget):
    """One panel in the 2×2 quad viewer.

    Owns its own LoaderWorker — fully independent from other cells.
    """
    activated      = pyqtSignal()          # user interacted → make this the active cell
    wl_changed     = pyqtSignal(float, float)
    pixel_hovered  = pyqtSignal(int, int, float)
    double_clicked = pyqtSignal()          # request fullscreen toggle
    load_failed    = pyqtSignal(str)       # loader reported an error for the last request
    load_finished  = pyqtSignal()          # every pixel of a load has arrived and is shown
    segmentation_changed = pyqtSignal()    # a mask was put over the image or taken off
    seg_display_changed  = pyqtSignal()    # the masks were switched off / on from the keyboard
    message        = pyqtSignal(str)       # one line for the status bar

    # True when TiltWheelReader delivers tilt from the kernel device instead
    # (Qt's X11 backend loses isolated horizontal detents — see tilt_evdev.py).
    qt_tilt_suppressed: bool = False

    def __init__(self, cell_index: int, parent=None):
        super().__init__(parent)
        self.setObjectName("viewCell")
        self._idx  = cell_index
        self._active = False

        # Data state
        self._sd:           SeriesData | None = None
        self._vol:          np.ndarray | None = None
        self._loaded_mask:  np.ndarray | None = None
        self._view_mode:    str  = "AXIAL"
        self._cur_z:        int  = 0
        self._cur_y:        int  = 0
        self._cur_x:        int  = 0
        self._cur_t:        int  = 0
        self._playing:      bool = False

        self._tc_window    = None   # TimeCourseWindow (floating) or embedded panel
        self._tc_panel_ref = None   # injected shared embedded panel (set by MainWindow)
        self._requested_meta = None # meta of the last load_meta() — stale signals are dropped
        self._load_error: str = ""

        # Read-only segmentation over the image (segmentation.py). How it is
        # shown outlives the mask, so the next image of a list keeps the choice.
        self._seg = None
        self._seg_names:   list[str]  = []
        self._seg_visible: list[bool] = []
        self._seg_on:      bool  = True
        self._seg_opacity: float = 0.4
        self._seg_outline: bool  = False
        self._pending_mask: str  = ""   # mask to put over the image that is still loading

        self._loader = LoaderWorker()
        self._loader.headers_ready.connect(self._on_headers_ready)
        self._loader.pixels_ready.connect(self._on_pixels_ready)
        self._loader.load_complete.connect(self._on_load_complete)
        self._loader.load_error.connect(self._on_load_error)
        self._loader.progress.connect(self._on_progress)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._advance_time)

        self._build_ui()
        self._set_state_empty()
        self.setAcceptDrops(True)
        self._canvas.installEventFilter(self)

    # ── UI construction ───────────────────────────────────────────────────

    def _build_ui(self) -> None:
        # ── Header bar ─────────────────────────────────────────────────────
        self._header = QWidget()
        self._header.setObjectName("cellHeader")
        self._header.setFixedHeight(26)

        self._ax_btn  = self._make_view_btn("AX")
        self._cor_btn = self._make_view_btn("COR")
        self._sag_btn = self._make_view_btn("SAG")
        self._ax_btn.setChecked(True)

        self._ax_btn.clicked.connect(lambda: self._set_view("AXIAL"))
        self._cor_btn.clicked.connect(lambda: self._set_view("CORONAL"))
        self._sag_btn.clicked.connect(lambda: self._set_view("SAGITTAL"))

        # W/L mode toggle: "W/L" (drag) vs "ROI" (region select)
        self._roi_btn = QPushButton("ROI")
        self._roi_btn.setObjectName("roiModeBtn")
        self._roi_btn.setCheckable(True)
        self._roi_btn.setToolTip("ROI W/L: drag a rectangle to set W/L from region")
        self._roi_btn.toggled.connect(self._on_roi_mode_toggled)

        self._tc_btn = QPushButton("TC")
        self._tc_btn.setObjectName("roiModeBtn")
        self._tc_btn.setCheckable(True)
        self._tc_btn.setToolTip("Time course: click to place points, plot intensity vs time")
        self._tc_btn.setVisible(False)
        self._tc_btn.toggled.connect(self._on_tc_mode_toggled)

        self._roi_tc_btn = QPushButton("ROI-TC")
        self._roi_tc_btn.setObjectName("roiModeBtn")
        self._roi_tc_btn.setCheckable(True)
        self._roi_tc_btn.setToolTip("ROI time course: draw a rectangle, plot mean intensity vs time")
        self._roi_tc_btn.setVisible(False)
        self._roi_tc_btn.toggled.connect(self._on_roi_tc_mode_toggled)

        self._info_btn = QPushButton("i")
        self._info_btn.setObjectName("roiModeBtn")
        self._info_btn.setCheckable(True)
        self._info_btn.setToolTip("DICOM info overlay: show header details for the displayed image (I)")
        self._info_btn.toggled.connect(self._on_info_toggled)

        self._series_lbl = QLabel("")
        self._series_lbl.setObjectName("cellSeriesLabel")
        self._series_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._max_btn = QPushButton("⤢")
        self._max_btn.setObjectName("cellMaxBtn")
        self._max_btn.setCheckable(True)        # checked while this panel is enlarged
        self._max_btn.setFocusPolicy(Qt.NoFocus)    # the canvas keeps the keyboard
        self._max_btn.setToolTip(
            "Enlarge this panel over the others; press again to bring them back.\n"
            "Works with every tool. A double-click on the image does the same,\n"
            "except while Brush, Polygon or Rect of the Workspace is selected.")
        self._max_btn.clicked.connect(lambda: self.double_clicked.emit())

        h_lay = QHBoxLayout(self._header)
        h_lay.setContentsMargins(4, 2, 4, 2)
        h_lay.setSpacing(3)
        h_lay.addWidget(self._ax_btn)
        h_lay.addWidget(self._cor_btn)
        h_lay.addWidget(self._sag_btn)
        h_lay.addWidget(self._roi_btn)
        h_lay.addWidget(self._tc_btn)
        h_lay.addWidget(self._roi_tc_btn)
        h_lay.addWidget(self._info_btn)
        h_lay.addStretch(1)
        h_lay.addWidget(self._series_lbl)
        h_lay.addWidget(self._max_btn)

        # ── Canvas + vertical slice slider ─────────────────────────────────
        self._canvas = ImageCanvas(self)
        self._canvas.setFocusPolicy(Qt.ClickFocus)
        self._canvas.wl_changed.connect(self._on_canvas_wl)
        self._canvas.pixel_hovered.connect(self.pixel_hovered)
        self._canvas.tc_points_changed.connect(self._on_tc_points_changed)
        self._canvas.roi_tc_polys_changed.connect(self._on_roi_tc_changed)

        self._slice_slider = QSlider(Qt.Vertical)
        self._slice_slider.setMinimum(0)
        self._slice_slider.setMaximum(0)
        self._slice_slider.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self._slice_slider.setFixedWidth(18)
        self._slice_slider.valueChanged.connect(self._on_slice_changed)

        self._drop_lbl = QLabel("Drop series here")
        self._drop_lbl.setObjectName("dropLabel")
        self._drop_lbl.setAlignment(Qt.AlignCenter)

        canvas_row = QHBoxLayout()
        canvas_row.setContentsMargins(0, 0, 0, 0)
        canvas_row.setSpacing(2)
        canvas_row.addWidget(self._canvas, 1)
        canvas_row.addWidget(self._slice_slider)

        canvas_wrap = QStackedWidget()
        self._canvas_widget = QWidget()
        self._canvas_widget.setLayout(canvas_row)
        canvas_wrap.addWidget(self._drop_lbl)     # page 0: empty
        canvas_wrap.addWidget(self._canvas_widget) # page 1: loaded
        self._canvas_stack = canvas_wrap

        # ── Bottom time bar ─────────────────────────────────────────────────
        self._bottom_bar = QWidget()
        self._bottom_bar.setObjectName("cellHeader")
        self._bottom_bar.setFixedHeight(30)

        self._play_btn = QPushButton("▶")
        self._play_btn.setObjectName("playBtn")
        self._play_btn.setCheckable(True)
        self._play_btn.setFixedSize(24, 24)
        self._play_btn.toggled.connect(self._on_play_toggled)

        self._time_slider = QSlider(Qt.Horizontal)
        self._time_slider.setMinimum(0)
        self._time_slider.valueChanged.connect(self._on_time_changed)

        self._time_lbl = QLabel("t=0/0")
        self._time_lbl.setObjectName("cellSeriesLabel")
        self._time_lbl.setMinimumWidth(48)

        self._fps_spin = QDoubleSpinBox()
        self._fps_spin.setRange(0.5, MAX_FPS)
        self._fps_spin.setValue(DEFAULT_FPS)
        self._fps_spin.setSuffix("fps")
        self._fps_spin.setDecimals(0)
        self._fps_spin.setFixedWidth(64)
        self._fps_spin.valueChanged.connect(self._update_timer_interval)

        t_lay = QHBoxLayout(self._bottom_bar)
        t_lay.setContentsMargins(4, 3, 4, 3)
        t_lay.setSpacing(4)
        t_lay.addWidget(self._play_btn)
        t_lay.addWidget(self._time_slider, 1)
        t_lay.addWidget(self._time_lbl)
        t_lay.addWidget(self._fps_spin)

        # ── Root layout ─────────────────────────────────────────────────────
        root = QVBoxLayout(self)
        root.setContentsMargins(2, 2, 2, 2)
        root.setSpacing(0)
        root.addWidget(self._header)
        root.addWidget(self._canvas_stack, 1)
        root.addWidget(self._bottom_bar)

    def _make_view_btn(self, text: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("viewModeBtn")
        btn.setCheckable(True)
        btn.setAutoExclusive(True)
        return btn

    # ── Public API ─────────────────────────────────────────────────────────

    def load_meta(self, meta, mask: str = "") -> None:
        """Load a series into the panel. *mask*: a mask file that belongs to
        the image — it is put over it as soon as the image has arrived."""
        self._pending_mask = mask or ""
        self._stop_playback()
        self._loader.cancel()
        self._sd   = None
        self._vol  = None
        self._loaded_mask = None
        self._cur_z = self._cur_y = self._cur_x = self._cur_t = 0
        self._set_segmentation(None)    # the mask belonged to the image that is leaving

        # Reset interaction modes
        self._roi_btn.blockSignals(True)
        self._roi_btn.setChecked(False)
        self._roi_btn.blockSignals(False)
        self._tc_btn.blockSignals(True)
        self._tc_btn.setChecked(False)
        self._tc_btn.setVisible(False)
        self._tc_btn.blockSignals(False)
        self._roi_tc_btn.blockSignals(True)
        self._roi_tc_btn.setChecked(False)
        self._roi_tc_btn.setVisible(False)
        self._roi_tc_btn.blockSignals(False)
        self._canvas.set_wl_mode("drag")
        self._canvas.clear_tc_points()
        self._canvas.clear_roi_tc_polys()
        if self._tc_window is not None:
            self._tc_window.clear_roi_data()
            self._tc_window.hide()

        name = getattr(meta, "series_name", None) or getattr(meta, "group_name", "")
        self._series_lbl.setText(self._truncate(name, 28))
        self._canvas_stack.setCurrentIndex(1)
        self._canvas.set_image(None)
        self._canvas.set_overlay(None)
        self._set_controls_visible(False, False)
        self._requested_meta = meta
        self._load_error = ""
        self._loader.request_load(meta)

    def set_wl(self, wc: float, ww: float) -> None:
        self._canvas.set_wl(wc, ww)

    def set_colormap(self, name: str) -> None:
        self._canvas.set_colormap(name)

    def set_invert(self, on: bool) -> None:
        self._canvas.set_invert(on)

    def invert(self) -> bool:
        return self._canvas.invert()

    def current_wl(self) -> tuple[float, float]:
        return self._canvas.wl()

    def series_data(self) -> SeriesData | None:
        return self._sd

    def canvas(self) -> ImageCanvas:
        """The panel's ImageCanvas (annotation tools live there)."""
        return self._canvas

    def is_loading(self) -> bool:
        return self._loader.isRunning()

    # ── Segmentation overlay (read-only) ───────────────────────────────────

    def segmentation(self):
        """The Segmentation shown over the image, or None."""
        return self._seg

    def seg_display(self) -> tuple[bool, list[bool], float, bool]:
        """(masks shown, tick per label, fill opacity, outline only)."""
        return self._seg_on, list(self._seg_visible), self._seg_opacity, self._seg_outline

    def mask_target(self) -> tuple[int, int] | None:
        """(rows, columns) of the image a mask can be put over, or None —
        masks are shown over a single 2-D image only."""
        px = self._canvas.displayed_pixels()
        if self._sd is None or px is None or self._sd.series_type != SeriesType.S2D:
            return None
        return int(px.shape[0]), int(px.shape[1])

    def attach_mask(self, path: str, force: bool = False) -> str:
        """Show a mask file over the image. Returns '' or the reason it is
        not shown. *force*: the user says it is a mask, so a file with many
        different values is not turned away as an image."""
        shape = self.mask_target()
        if shape is None:
            return "a mask is shown over a single 2-D image — load the image first"
        try:
            seg = read_segmentation(path, shape, MAX_LABELS if force else MAX_GUESS_VALUES)
        except MaskError as exc:
            return str(exc)
        self._set_segmentation(seg.flipped(self._sd.flip_acq_rows, self._sd.flip_acq_cols))
        return ""

    def clear_segmentation(self) -> None:
        self._set_segmentation(None)

    def set_seg_display(self, on: bool | None = None, visible: list[bool] | None = None,
                        opacity: float | None = None, outline: bool | None = None) -> None:
        """Change how the mask is shown (the Segments dock); None = keep."""
        if on is not None:
            self._seg_on = bool(on)
        if visible is not None and len(visible) == len(self._seg_visible):
            self._seg_visible = [bool(v) for v in visible]
        if opacity is not None:
            self._seg_opacity = float(opacity)
        if outline is not None:
            self._seg_outline = bool(outline)
        self._refresh_seg()

    def toggle_segmentation(self) -> None:
        """Masks off / on (M, a window-wide key of MainWindow) — the quick
        look at what lies under them."""
        if self._seg is not None:
            self._seg_on = not self._seg_on
            self._refresh_seg()
            self.seg_display_changed.emit()

    def _set_segmentation(self, seg) -> None:
        if seg is None and self._seg is None:
            return
        self._seg = seg
        if seg is not None:
            if seg.names != self._seg_names or len(self._seg_visible) != len(seg):
                self._seg_visible = [True] * len(seg)     # other labels: all ticked again
            self._seg_names = list(seg.names)
        self._refresh_seg()
        self.segmentation_changed.emit()

    def _refresh_seg(self) -> None:
        seg = self._seg
        if seg is None or not self._seg_on:
            self._canvas.set_seg_overlay(None)
        else:
            self._canvas.set_seg_overlay(
                seg.render(self._seg_visible, self._seg_opacity, self._seg_outline))

    def load_error_text(self) -> str:
        """Why the last load failed ('' when it did not)."""
        return self._load_error

    def reset_mode_buttons(self) -> None:
        """Uncheck the panel's own ROI / TC / ROI-TC toggles without side
        effects (used when an external tool takes over the canvas mode)."""
        for btn in (self._roi_btn, self._tc_btn, self._roi_tc_btn):
            btn.blockSignals(True)
            btn.setChecked(False)
            btn.blockSignals(False)

    def display_spacing(self) -> tuple[float, float]:
        """(row_mm, col_mm) of the slice on screen — reformatted planes have
        the slice spacing along their rows."""
        sd = self._sd
        if sd is None:
            return (1.0, 1.0)
        pr, pc = (float(sd.pixel_spacing[0] or 1.0), float(sd.pixel_spacing[1] or 1.0))
        axis = self._current_axis() if sd.series_type in (SeriesType.S3D, SeriesType.S3DT) else "z"
        if axis == "z":
            return (pr, pc)
        sl = float(sd.slice_spacing or 1.0)
        return (sl, pc) if axis == "y" else (sl, pr)

    def display_view(self) -> str:
        """Which slice/time/plane is on screen, for the export manifest
        ('' for a plain 2-D image)."""
        sd = self._sd
        if sd is None:
            return ""
        parts = []
        st = sd.series_type
        if st in (SeriesType.S3D, SeriesType.S3DT):
            axis = self._current_axis()
            idx = {"z": self._cur_z, "y": self._cur_y, "x": self._cur_x}[axis]
            parts.append(f"{self._view_mode} {axis}={idx}")
        elif st == SeriesType.MULTI:
            parts.append(f"group={self._cur_z}")
        if st in (SeriesType.S2DT, SeriesType.S3DT):
            parts.append(f"t={self._cur_t}")
        return " ".join(parts)

    def _slice_key(self):
        return (self._view_mode, self._cur_z, self._cur_y, self._cur_x, self._cur_t)

    @staticmethod
    def _same_request(sd_meta, requested) -> bool:
        """Does a SeriesData belong to the last requested load? Single series
        reuse the meta object; grouped loads build a stand-in meta, so fall
        back to comparing the paths."""
        if requested is None or sd_meta is requested:
            return True
        a = getattr(sd_meta, "series_dir", None)
        b = getattr(requested, "series_dir", None)
        if a is not None and b is not None:
            return a == b
        return getattr(sd_meta, "study_dir", None) == getattr(requested, "study_dir", None)

    def reset_wl(self) -> None:
        if self._sd:
            self._canvas.set_wl(self._sd.window_center, self._sd.window_width)

    def set_enlarged(self, on: bool) -> None:
        """QuadView reports that this panel fills the image area, or no longer does."""
        self._max_btn.setChecked(on)

    def set_active(self, active: bool) -> None:
        self._active = active
        # Dynamic QSS property for border colour
        self.setProperty("active", active)
        self.style().unpolish(self)
        self.style().polish(self)

    # ── Loader slots ───────────────────────────────────────────────────────

    def _on_headers_ready(self, sd: SeriesData) -> None:
        if not self._same_request(sd.meta, self._requested_meta):
            return   # queued signal from a load that was cancelled by load_meta()
        self._sd = sd
        st = sd.series_type
        is_3d  = st in (SeriesType.S3D, SeriesType.S3DT)
        is_time = st in (SeriesType.S2DT, SeriesType.S3DT)
        self._tc_btn.setVisible(is_time)
        self._roi_tc_btn.setVisible(is_time)
        self._set_controls_visible(is_3d, is_time)

        if is_3d:
            # Default view = acquisition plane
            self._view_mode = sd.acq_plane if sd.acq_plane in _VIEWS else "AXIAL"
            self._update_view_buttons()
        else:
            self._view_mode = "AXIAL"  # unused for 2D

        self._canvas.set_wl(sd.window_center, sd.window_width)

    def _on_pixels_ready(self, t: int, array: np.ndarray) -> None:
        if self._sd is None:
            return
        st = self._sd.series_type

        if st == SeriesType.S3DT:
            self._vol = array
            if self._loaded_mask is None:
                self._loaded_mask = np.zeros(array.shape[0], bool)
            self._loaded_mask[t] = True
            if t == 0:
                # Set slider ranges now that we know the volume shape
                n_t, n_z, n_h, n_w = array.shape
                self._setup_3d_sliders(n_z, n_h, n_w)
                self._time_slider.setMaximum(max(0, n_t - 1))
                self._time_lbl.setText(f"t=1/{n_t}")
                self._canvas.set_wl(self._sd.window_center, self._sd.window_width)
            if t == self._cur_t:
                self._render()

        elif st == SeriesType.S3D:
            self._vol = array
            n_z, n_h, n_w = array.shape
            self._setup_3d_sliders(n_z, n_h, n_w)
            self._canvas.set_wl(self._sd.window_center, self._sd.window_width)
            self._render()

        elif st == SeriesType.S2DT:
            self._vol = array
            n_t = array.shape[0]
            self._time_slider.setMaximum(max(0, n_t - 1))
            self._time_lbl.setText(f"t=1/{n_t}")
            self._canvas.set_wl(self._sd.window_center, self._sd.window_width)
            self._render()

        elif st in (SeriesType.S2D, SeriesType.MULTI):
            self._vol = array
            self._canvas.set_wl(self._sd.window_center, self._sd.window_width)
            self._render()

    def _on_load_complete(self) -> None:
        self._attach_pending_mask()
        self.load_finished.emit()

    def _attach_pending_mask(self) -> None:
        """The image a mask was announced for (load_meta) has arrived."""
        path = self._pending_mask
        if (not path or self._sd is None or self._canvas.displayed_pixels() is None
                or not self._same_request(self._sd.meta, self._requested_meta)):
            return      # none announced, or the signal of a load that another one has overtaken
        self._pending_mask = ""
        err = self.attach_mask(path)
        if err:
            self.message.emit(f"{os.path.basename(path)} is not shown as a mask — {err}.")

    def _on_load_error(self, msg: str) -> None:
        self._load_error = msg or "unknown error"
        self._canvas.set_label(f"Load failed: {self._truncate(self._load_error, 60)}")
        self.load_failed.emit(self._load_error)

    def _on_progress(self, loaded: int, total: int) -> None:
        self._canvas.set_label(f"{loaded}/{total}")

    # ── Rendering ──────────────────────────────────────────────────────────

    def _render(self) -> None:
        if self._vol is None or self._sd is None:
            return
        sl, asp = self._extract_slice()
        self._canvas.set_image(sl, asp, reset_view=False, key=self._slice_key())
        self._canvas.set_label("")
        self._update_info_overlay()

    def _extract_slice(self) -> tuple[np.ndarray, float]:
        sd  = self._sd
        vol = self._vol
        st  = sd.series_type

        if st == SeriesType.S2D:
            return self._apply_flip(vol, acq=True), 1.0

        if st == SeriesType.MULTI:
            idx = min(self._cur_z, vol.shape[0] - 1)
            return self._apply_flip(vol[idx], acq=True), 1.0

        if st == SeriesType.S2DT:
            t = min(self._cur_t, vol.shape[0] - 1)
            return self._apply_flip(vol[t], acq=True), 1.0

        # 3D or 3D-T
        vol3 = vol if st == SeriesType.S3D else vol[min(self._cur_t, vol.shape[0]-1)]

        acq  = sd.acq_plane if sd.acq_plane in _VIEWS else "AXIAL"
        axis = _AXIS.get((acq, self._view_mode), "z")

        n_z, n_h, n_w = vol3.shape
        if axis == "z":
            z = min(self._cur_z, n_z - 1)
            sl = self._apply_flip(vol3[z], acq=True)
            asp = 1.0
        elif axis == "y":
            y = min(self._cur_y, n_h - 1)
            sl = vol3[:, y, :]
            if sd.flip_reformat:
                sl = np.flipud(sl)
            dz = sd.slice_spacing or 1.0
            dx = sd.pixel_spacing[1] or 1.0
            asp = dz / dx
        else:  # "x"
            x = min(self._cur_x, n_w - 1)
            sl = vol3[:, :, x]
            if sd.flip_reformat:
                sl = np.flipud(sl)
            dz = sd.slice_spacing or 1.0
            dy = sd.pixel_spacing[0] or 1.0
            asp = dz / dy

        return sl, asp

    def _apply_flip(self, sl: np.ndarray, acq: bool = False) -> np.ndarray:
        if acq and self._sd:
            if self._sd.flip_acq_rows:
                sl = np.flipud(sl)
            if self._sd.flip_acq_cols:
                sl = np.fliplr(sl)
        return sl

    # ── Slice / time navigation ────────────────────────────────────────────

    def _on_slice_changed(self, value: int) -> None:
        acq  = (self._sd.acq_plane if self._sd and self._sd.acq_plane in _VIEWS else "AXIAL")
        axis = _AXIS.get((acq, self._view_mode), "z")
        if axis == "z":
            self._cur_z = value
        elif axis == "y":
            self._cur_y = value
        else:
            self._cur_x = value
        self._render()
        if self._tc_window is not None and self._tc_window.isVisible():
            self._tc_window.update_slice(self._cur_z, self._cur_y, self._cur_x)

    def _on_time_changed(self, value: int) -> None:
        self._cur_t = value
        if self._sd:
            n_t = self._sd.n_timepoints
            self._time_lbl.setText(f"t={value+1}/{n_t}")
        # Check if this timepoint is loaded (for streaming 3DT)
        if self._loaded_mask is not None and not self._loaded_mask[value]:
            return
        self._render()

    # ── W/L / ROI / TC mode toggles ───────────────────────────────────────

    def _on_roi_mode_toggled(self, checked: bool) -> None:
        if checked:
            self._tc_btn.blockSignals(True)
            self._tc_btn.setChecked(False)
            self._tc_btn.blockSignals(False)
            self._roi_tc_btn.blockSignals(True)
            self._roi_tc_btn.setChecked(False)
            self._roi_tc_btn.blockSignals(False)
            if self._tc_window is not None:
                self._tc_window.hide()
            self._canvas.set_wl_mode("roi")
        else:
            self._canvas.set_wl_mode("drag")

    def _on_tc_mode_toggled(self, checked: bool) -> None:
        if checked:
            self._roi_btn.blockSignals(True)
            self._roi_btn.setChecked(False)
            self._roi_btn.blockSignals(False)
            self._roi_tc_btn.blockSignals(True)
            self._roi_tc_btn.setChecked(False)
            self._roi_tc_btn.blockSignals(False)
            self._canvas.set_wl_mode("tc")
            self._ensure_tc_window()
        else:
            self._canvas.set_wl_mode("drag")
            if self._tc_window is not None:
                self._tc_window.hide()

    def _on_roi_tc_mode_toggled(self, checked: bool) -> None:
        if checked:
            self._roi_btn.blockSignals(True)
            self._roi_btn.setChecked(False)
            self._roi_btn.blockSignals(False)
            self._tc_btn.blockSignals(True)
            self._tc_btn.setChecked(False)
            self._tc_btn.blockSignals(False)
            self._canvas.set_wl_mode("roi_tc")
            self._ensure_tc_window()
        else:
            self._canvas.set_wl_mode("drag")
            self._canvas.clear_roi_tc_polys()
            if self._tc_window is not None:
                self._tc_window.clear_roi_data()
                self._tc_window.hide()

    def _on_roi_tc_changed(self, polys: list) -> None:
        """Canvas emits this when a freehand polygon is added or removed."""
        if self._tc_window is None or not self._tc_window.isVisible():
            return
        if self._vol is None or self._sd is None:
            return
        acq = self._sd.acq_plane if self._sd.acq_plane in _VIEWS else "AXIAL"
        self._tc_window.set_geometry_info(
            self._view_mode, acq,
            self._cur_z, self._cur_y, self._cur_x,
            self._sd.flip_acq_rows, self._sd.flip_reformat,
        )
        self._tc_window.update_roi_polys(self._vol, self._sd.series_type, polys)

    def set_tc_panel(self, panel) -> None:
        """Inject the shared embedded TC panel from MainWindow."""
        self._tc_panel_ref = panel

    def is_tc_active(self) -> bool:
        return self._tc_btn.isChecked()

    def refresh_tc_panel(self) -> None:
        """Called when this cell becomes the active cell — sync panel visibility."""
        panel = self._tc_panel_ref
        if panel is None:
            return
        if self.is_tc_active():
            panel.setVisible(True)
            self._on_tc_points_changed(self._canvas.tc_points())
        elif self._roi_tc_btn.isChecked():
            panel.setVisible(True)
            self._on_roi_tc_changed(list(self._canvas._roi_tc_polys))
        else:
            panel.setVisible(False)

    def _clear_all_tc(self) -> None:
        self._canvas.clear_tc_points()
        self._canvas.clear_roi_tc_polys()

    def _ensure_tc_window(self) -> None:
        if self._tc_panel_ref is not None:
            w = self._tc_panel_ref
            if self._tc_window is not w:
                # Re-wire clear_requested to this cell's canvas
                try:
                    w.clear_requested.disconnect()
                except TypeError:
                    pass
                w.clear_requested.connect(self._clear_all_tc)
                self._tc_window = w
            w.set_series_name(self._series_lbl.text())
            w.setVisible(True)
        else:
            # Fallback: floating window
            if self._tc_window is None:
                from .time_course_window import TimeCourseWindow
                self._tc_window = TimeCourseWindow()
                self._tc_window.clear_requested.connect(self._clear_all_tc)
                self._tc_window.window_closed.connect(self._on_tc_window_closed)
            self._tc_window.set_series_name(self._series_lbl.text())
            mw = self.window()
            if mw is not None:
                geo = mw.geometry()
                self._tc_window.move(geo.right() + 20, geo.top())
            self._tc_window.show()
            self._tc_window.raise_()

    def _on_tc_window_closed(self) -> None:
        self._tc_btn.blockSignals(True)
        self._tc_btn.setChecked(False)
        self._tc_btn.blockSignals(False)
        self._canvas.set_wl_mode("drag")

    def _on_tc_points_changed(self, points: list) -> None:
        if self._tc_window is None or not self._tc_window.isVisible():
            return
        if self._vol is None or self._sd is None:
            return
        acq = self._sd.acq_plane if self._sd.acq_plane in _VIEWS else "AXIAL"
        self._tc_window.set_geometry_info(
            self._view_mode, acq,
            self._cur_z, self._cur_y, self._cur_x,
            self._sd.flip_acq_rows, self._sd.flip_reformat,
        )
        self._tc_window.update_data(self._vol, self._sd.series_type, points)

    # ── DICOM info overlay ─────────────────────────────────────────────────

    def _on_info_toggled(self, checked: bool) -> None:
        if checked:
            self._update_info_overlay()
        else:
            self._canvas.set_overlay(None)

    def _update_info_overlay(self) -> None:
        if not self._info_btn.isChecked() or self._sd is None:
            self._canvas.set_overlay(None)
            return
        sd = self._sd

        # Bottom-left: geometry from the series header (W/L appended by canvas)
        dims = f"{sd.cols}×{sd.rows}"
        if sd.n_slices > 1:
            dims += f"×{sd.n_slices}"
        bl_lines = [dims]
        if sd.n_timepoints > 1:
            bl_lines.append(f"t {self._cur_t + 1}/{sd.n_timepoints}")
        if sd.pixel_spacing[0]:
            bl_lines.append(f"px {sd.pixel_spacing[0]:.3g}/{sd.pixel_spacing[1]:.3g} mm")
        if sd.slice_spacing:
            bl_lines.append(f"gap {sd.slice_spacing:.3g} mm")
        bl = "\n".join(bl_lines)

        if sd.meta.file_format != "dicom":
            self._canvas.set_overlay((sd.meta.series_name,
                                      sd.meta.file_format.upper(), bl, ""))
            return

        fe = self._current_file_entry()
        if fe is None:
            self._canvas.set_overlay(("", "", bl, ""))
            return

        slice_line = ""
        if sd.series_type in (SeriesType.S3D, SeriesType.S3DT):
            if self._current_axis() == "z":
                slice_line = f"z {self._cur_z + 1}/{sd.n_slices}"
            else:
                slice_line = f"{self._view_mode} MPR"
        tl, tr, br = corner_texts(fe.path, slice_line)
        self._canvas.set_overlay((tl, tr, bl, br), detail_groups(fe.path))

    def _current_axis(self) -> str:
        acq = self._sd.acq_plane if self._sd and self._sd.acq_plane in _VIEWS else "AXIAL"
        return _AXIS.get((acq, self._view_mode), "z")

    def _current_file_entry(self):
        """FileEntry backing the picture on screen (best effort for MPR/4D)."""
        sd = self._sd
        entries = sd.file_index
        if not entries:
            return None
        st = sd.series_type

        if st == SeriesType.S2D:
            return entries[0]

        if st == SeriesType.MULTI:
            groups = sorted({fe.orient_group for fe in entries})
            gi = groups[min(self._cur_z, len(groups) - 1)]
            return next(fe for fe in entries if fe.orient_group == gi)

        if st == SeriesType.S2DT:
            for fe in entries:
                if fe.timepoint == self._cur_t:
                    return fe
            return entries[0]

        # 3D / 3D-T: entries of the current timepoint, position-sorted like the
        # volume's z axis. Grouped 4D series only index t=0 — fall back there.
        t = self._cur_t if st == SeriesType.S3DT else 0
        cand = [fe for fe in entries if fe.timepoint == t] \
            or [fe for fe in entries if fe.timepoint == 0] or entries
        cand = sorted(cand, key=lambda fe: fe.position)
        if self._current_axis() == "z":
            return cand[min(self._cur_z, len(cand) - 1)]
        return cand[len(cand) // 2]   # reformat: representative mid slice

    # ── View mode ──────────────────────────────────────────────────────────

    def _set_view(self, mode: str) -> None:
        if mode == self._view_mode:
            return
        self._view_mode = mode
        # Reset the slice slider to midpoint of the new axis range
        if self._vol is not None and self._sd is not None:
            st = self._sd.series_type
            if st in (SeriesType.S3D, SeriesType.S3DT):
                vol3 = self._vol if st == SeriesType.S3D else self._vol[0]
                n_z, n_h, n_w = vol3.shape
                acq  = self._sd.acq_plane if self._sd.acq_plane in _VIEWS else "AXIAL"
                axis = _AXIS.get((acq, mode), "z")
                if axis == "z":
                    depth = n_z
                elif axis == "y":
                    depth = n_h
                else:
                    depth = n_w
                self._slice_slider.blockSignals(True)
                self._slice_slider.setMaximum(max(0, depth - 1))
                self._slice_slider.setValue(depth // 2)
                self._slice_slider.blockSignals(False)
                if axis == "z":
                    self._cur_z = depth // 2
                elif axis == "y":
                    self._cur_y = depth // 2
                else:
                    self._cur_x = depth // 2
        self._render()
        if self._tc_window is not None and self._tc_window.isVisible():
            self._on_tc_points_changed(self._canvas.tc_points())

    def _update_view_buttons(self) -> None:
        v = self._view_mode
        self._ax_btn.blockSignals(True)
        self._cor_btn.blockSignals(True)
        self._sag_btn.blockSignals(True)
        self._ax_btn.setChecked(v == "AXIAL")
        self._cor_btn.setChecked(v == "CORONAL")
        self._sag_btn.setChecked(v == "SAGITTAL")
        self._ax_btn.blockSignals(False)
        self._cor_btn.blockSignals(False)
        self._sag_btn.blockSignals(False)

    # ── Playback ───────────────────────────────────────────────────────────

    def _on_play_toggled(self, playing: bool) -> None:
        self._play_btn.setText("⏸" if playing else "▶")
        if playing:
            self._update_timer_interval()
            self._timer.start()
        else:
            self._timer.stop()

    def _advance_time(self) -> None:
        if self._sd is None:
            return
        n_t = self._sd.n_timepoints
        if n_t <= 1:
            return
        nxt = (self._cur_t + 1) % n_t
        if self._loaded_mask is not None and not self._loaded_mask[nxt]:
            return
        self._time_slider.setValue(nxt)

    def _update_timer_interval(self) -> None:
        fps = max(0.5, self._fps_spin.value())
        self._timer.setInterval(int(1000 / fps))

    def _stop_playback(self) -> None:
        self._timer.stop()
        self._play_btn.blockSignals(True)
        self._play_btn.setChecked(False)
        self._play_btn.setText("▶")
        self._play_btn.blockSignals(False)

    # ── Helper: set up slice slider ranges ─────────────────────────────────

    def _setup_3d_sliders(self, n_z: int, n_h: int, n_w: int) -> None:
        acq  = self._sd.acq_plane if self._sd and self._sd.acq_plane in _VIEWS else "AXIAL"
        axis = _AXIS.get((acq, self._view_mode), "z")
        if axis == "z":
            depth = n_z
        elif axis == "y":
            depth = n_h
        else:
            depth = n_w
        self._slice_slider.blockSignals(True)
        self._slice_slider.setMaximum(max(0, depth - 1))
        mid = depth // 2
        self._slice_slider.setValue(mid)
        self._slice_slider.blockSignals(False)
        # Set mid as current index
        if axis == "z":
            self._cur_z = mid
        elif axis == "y":
            self._cur_y = mid
        else:
            self._cur_x = mid

    # ── Wheel scroll on canvas → slice ─────────────────────────────────────

    def _scroll_slice(self, delta: int) -> None:
        step = -1 if delta > 0 else 1
        v = self._slice_slider.value() + step
        v = max(self._slice_slider.minimum(), min(self._slice_slider.maximum(), v))
        self._slice_slider.setValue(v)

    def _scroll_time(self, delta: int, wrap: bool = False) -> None:
        self.step_time(-1 if delta > 0 else 1, wrap)

    def step_time(self, steps: int, wrap: bool = False) -> None:
        """Step the time axis by `steps` frames (+ forward / − backward)."""
        if self._sd is None:
            return
        lo = self._time_slider.minimum()
        hi = self._time_slider.maximum()
        v = self._time_slider.value() + steps
        if wrap and hi > lo:
            v = lo + (v - lo) % (hi - lo + 1)
        else:
            v = max(lo, min(hi, v))
        self._time_slider.setValue(v)

    # ── Visibility helpers ─────────────────────────────────────────────────

    def _set_controls_visible(self, show_slice: bool, show_time: bool) -> None:
        self._ax_btn.setVisible(show_slice)
        self._cor_btn.setVisible(show_slice)
        self._sag_btn.setVisible(show_slice)
        self._slice_slider.setVisible(show_slice)
        self._bottom_bar.setVisible(show_time)

    def _set_state_empty(self) -> None:
        self._canvas_stack.setCurrentIndex(0)
        self._series_lbl.setText("")
        self._set_controls_visible(False, False)

    # ── Canvas W/L relay ───────────────────────────────────────────────────

    def _on_canvas_wl(self, wc: float, ww: float) -> None:
        self.activated.emit()
        self.wl_changed.emit(wc, ww)

    # ── Drag and drop ──────────────────────────────────────────────────────

    def dragEnterEvent(self, event) -> None:
        mime = event.mimeData()
        if mime.hasFormat(drag_state.MIME_TYPE) or self._dragged_mask_file(mime):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:
        event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        meta = drag_state.get_payload()
        drag_state.clear_payload()
        event.acceptProposedAction()
        mime = event.mimeData()
        if meta is not None and mime.hasFormat(drag_state.ITEM_MIME_TYPE):
            # A row of the Workspace list: its image, with the mask the list names for it.
            mask = bytes(mime.data(drag_state.ITEM_MIME_TYPE)).decode("utf-8", "replace")
            self.load_meta(meta, mask=mask)
            self.activated.emit()
            return
        path = self._dragged_mask_file(mime)
        shift = bool(event.keyboardModifiers() & Qt.ShiftModifier)
        if path and self._drop_mask(path, shift, loadable=meta is not None):
            self.activated.emit()
        elif meta is not None:
            self.load_meta(meta)
            self.activated.emit()

    @staticmethod
    def _dragged_mask_file(mime) -> str:
        """The file of a drag from the study list when it is one file in a
        format a mask can have (.nrrd, NIfTI, PNG / BMP / TIFF), else ''."""
        paths = drag_state.decode_paths(mime)
        if len(paths) == 1 and mask_kind(paths[0]) and os.path.isfile(paths[0]):
            return paths[0]
        return ""

    def _drop_mask(self, path: str, shift: bool, loadable: bool) -> bool:
        """A file that may be a mask was dropped on the panel. True: it was
        dealt with here; False: open it as an image, as any other drop.

        The file is taken for a mask when the panel shows a 2-D image and
        the file's header fits a mask of that image (mask_candidate). Shift
        reverses that guess. *loadable*: the viewer could open the file as
        an image (a .nrrd it cannot)."""
        name = os.path.basename(path)
        shape = self.mask_target()
        if shape is None:
            if loadable:
                return False
            self.message.emit(f"{name} is a mask — load its image into the panel first, "
                              "then drop the mask on it.")
            return True
        candidate = mask_candidate(path, shape)
        as_mask = (candidate != shift) or not loadable
        if not as_mask:
            return False
        was_on, self._seg_on = self._seg_on, True       # a dropped mask is meant to be seen
        err = self.attach_mask(path, force=shift)
        if not err:
            seg = self._seg
            self.message.emit(f"Mask {name}: {sum(seg.present())} of {len(seg)} label(s) marked. "
                              "M switches the masks off and on.")
            return True
        self._seg_on = was_on
        if loadable and not shift:
            return False        # it had the look of a mask but holds an image: open it as one
        self.message.emit(f"{name} is not shown as a mask — {err}.")
        return True

    # ── Mouse events ───────────────────────────────────────────────────────

    def mousePressEvent(self, event) -> None:
        self.activated.emit()
        super().mousePressEvent(event)

    def eventFilter(self, obj, event) -> bool:
        if obj is self._canvas:
            t = event.type()
            if t == QEvent.MouseButtonPress:
                self.activated.emit()
            elif t == QEvent.KeyPress:
                if event.key() == Qt.Key_Space and self._bottom_bar.isVisible():
                    self._play_btn.toggle()
                    return True
                if event.key() == Qt.Key_I:
                    self._info_btn.toggle()
                    return True
            elif t == QEvent.MouseButtonDblClick:
                if self._canvas.wl_mode() in ("paint", "poly", "rect"):
                    return False  # annotation tools own the double-click (poly closes)
                self.double_clicked.emit()
                return True   # consume: prevent W/L drag start on dbl-click
            elif t == QEvent.Wheel:
                modifiers = event.modifiers()
                delta = event.angleDelta().y()
                tilt = event.angleDelta().x()
                if tilt != 0 and abs(tilt) >= abs(delta):
                    # Horizontal wheel tilt (e.g. Logitech G502): scrub time,
                    # wrapping at the ends like a cine loop. When the evdev
                    # reader owns tilt input (Linux/X11, where Qt drops
                    # isolated detents), consume but don't double-step.
                    if not ViewCell.qt_tilt_suppressed:
                        self._scroll_time(tilt, wrap=True)
                elif modifiers & Qt.ControlModifier:
                    self._canvas.zoom_wheel(delta)
                elif modifiers & Qt.ShiftModifier:
                    self._scroll_time(delta)
                else:
                    self._scroll_slice(delta)
                return True
        return super().eventFilter(obj, event)

    # ── Utilities ──────────────────────────────────────────────────────────

    @staticmethod
    def _truncate(text: str, n: int) -> str:
        return text if len(text) <= n else text[:n-1] + "…"
