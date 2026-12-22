"""Segments dock: the labels of the mask shown over the active panel.

The mask itself belongs to the panel (ViewCell.attach_mask) — it gets there
by a drop on the image or from a workspace list with a `mask` column. This
dock only shows what the mask holds and sets how it is drawn: which labels,
filled or outlined, how strongly. Masks are read-only here.
"""
from __future__ import annotations

import os

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPixmap
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDockWidget, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QSlider, QVBoxLayout, QWidget,
)

_NO_MASK = ("No mask on this panel.\nDrop a mask file on a shown image, or open a list "
            "with a mask column in the Workspace.")


class SegmentsDock(QDockWidget):
    """Label list and display settings for the mask of the active panel."""

    mask_shown = pyqtSignal()       # a panel got a mask (MainWindow brings the dock up)

    def __init__(self, quad, parent=None):
        super().__init__("Segments", parent)
        self.setObjectName("segmentsDock")
        self.setAllowedAreas(Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self._quad = quad
        self._filling = False           # the list is being rebuilt: its signals mean nothing
        self._build_ui()

        # Dragging the slider redraws the mask once it rests for a moment.
        self._opacity_timer = QTimer(self)
        self._opacity_timer.setSingleShot(True)
        self._opacity_timer.setInterval(40)
        self._opacity_timer.timeout.connect(self._apply_opacity)

        quad.active_cell_changed.connect(lambda _c: self.refresh())
        for cell in quad.cells():
            cell.segmentation_changed.connect(lambda c=cell: self._on_seg_changed(c))
            cell.seg_display_changed.connect(lambda c=cell: self._on_display_changed(c))
            cell.canvas().pixel_hovered.connect(
                lambda x, y, _v, c=cell: self._on_hover(c, x, y))
        self.refresh()

    # ── UI ─────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        self._file_lbl = QLabel(_NO_MASK)
        self._file_lbl.setObjectName("dockDim")
        self._file_lbl.setWordWrap(True)
        lay.addWidget(self._file_lbl)

        row = QHBoxLayout()
        self._show_chk = QCheckBox("Show (M)")
        self._show_chk.setToolTip("Masks on / off. With the mouse on the image: M")
        self._show_chk.toggled.connect(lambda on: self._send(on=on))
        self._mode_combo = QComboBox()
        self._mode_combo.addItems(["Fill", "Outline"])
        self._mode_combo.setToolTip("Fill: every label filled with its colour and outlined.\n"
                                    "Outline: the outlines only — clearest where labels overlap.")
        self._mode_combo.currentIndexChanged.connect(lambda i: self._send(outline=(i == 1)))
        self._opacity = QSlider(Qt.Horizontal)
        self._opacity.setRange(5, 100)
        self._opacity.setToolTip("How strongly the fill covers the image")
        self._opacity.valueChanged.connect(lambda _v: self._opacity_timer.start())
        row.addWidget(self._show_chk)
        row.addWidget(self._mode_combo)
        row.addWidget(self._opacity, 1)
        lay.addLayout(row)

        self._list = QListWidget()
        self._list.setToolTip("Tick the labels to draw. Double-click a label to see it alone;\n"
                              "double-click it again for all. Grey: the label marks nothing "
                              "in this image.")
        self._list.itemChanged.connect(self._on_item_changed)
        self._list.itemDoubleClicked.connect(self._solo)
        lay.addWidget(self._list, 1)

        row = QHBoxLayout()
        self._all_btn = QPushButton("All")
        self._all_btn.clicked.connect(lambda: self._tick_all(True))
        self._none_btn = QPushButton("None")
        self._none_btn.clicked.connect(lambda: self._tick_all(False))
        self._remove_btn = QPushButton("Remove mask")
        self._remove_btn.setToolTip("Take the mask off this panel (the file is not touched)")
        self._remove_btn.clicked.connect(lambda: self._cell().clear_segmentation())
        row.addWidget(self._all_btn)
        row.addWidget(self._none_btn)
        row.addStretch(1)
        row.addWidget(self._remove_btn)
        lay.addLayout(row)

        self._hover_lbl = QLabel("")
        self._hover_lbl.setObjectName("dockDim")
        self._hover_lbl.setWordWrap(True)
        self._hover_lbl.setMinimumHeight(self._hover_lbl.fontMetrics().lineSpacing() * 2)
        self._hover_lbl.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        lay.addWidget(self._hover_lbl)

        self.setWidget(body)
        self.setMinimumWidth(220)

    # ── State of the active panel → dock ───────────────────────────────────

    def _cell(self):
        return self._quad.active_cell()

    def refresh(self) -> None:
        """Rebuild the dock for the active panel."""
        cell = self._cell()
        seg = cell.segmentation()
        on, visible, opacity, outline = cell.seg_display()
        self._filling = True
        try:
            self._list.clear()
            if seg is None:
                self._file_lbl.setText(_NO_MASK)
                self._file_lbl.setToolTip("")
            else:
                present = seg.present()
                self._file_lbl.setText(f"{os.path.basename(seg.path)}\n"
                                       f"{sum(present)} of {len(seg)} label(s) marked")
                self._file_lbl.setToolTip(seg.path)
                for k, name in enumerate(seg.names):
                    it = QListWidgetItem(self._swatch(seg.colors[k]), name)
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                    it.setCheckState(Qt.Checked if visible[k] else Qt.Unchecked)
                    if not present[k]:
                        it.setForeground(QColor(108, 112, 134))
                        it.setToolTip("Marks nothing in this image")
                    self._list.addItem(it)
            self._show_chk.setChecked(on)
            self._mode_combo.setCurrentIndex(1 if outline else 0)
            self._opacity.setValue(int(round(opacity * 100)))
        finally:
            self._filling = False
        self._opacity_timer.stop()      # set from the panel, nothing to send back
        for w in (self._show_chk, self._mode_combo, self._opacity, self._list,
                  self._all_btn, self._none_btn, self._remove_btn):
            w.setEnabled(seg is not None)
        self._hover_lbl.setText("")

    @staticmethod
    def _swatch(rgb) -> QIcon:
        pm = QPixmap(12, 12)
        pm.fill(QColor(*rgb))
        return QIcon(pm)

    def _on_seg_changed(self, cell) -> None:
        if cell is self._cell():
            self.refresh()
        if cell.segmentation() is not None:
            self.mask_shown.emit()

    def _on_display_changed(self, cell) -> None:
        if cell is self._cell():
            self._filling = True
            self._show_chk.setChecked(cell.seg_display()[0])
            self._filling = False

    def _on_hover(self, cell, x: int, y: int) -> None:
        seg = cell.segmentation()
        if cell is not self._cell() or seg is None or not self.isVisible():
            return
        names = seg.names_at(x, y, cell.seg_display()[1])
        self._hover_lbl.setText(("Under the cursor: " + ", ".join(names)) if names else "")

    # ── Dock → panel ───────────────────────────────────────────────────────

    def _send(self, **change) -> None:
        """A control was moved by the user (not by refresh): tell the panel."""
        if not self._filling:
            self._cell().set_seg_display(**change)

    def _ticks(self) -> list[bool]:
        return [self._list.item(i).checkState() == Qt.Checked
                for i in range(self._list.count())]

    def _on_item_changed(self, _item) -> None:
        self._send(visible=self._ticks())

    def _set_ticks(self, ticks: list[bool]) -> None:
        self._filling = True
        for i, on in enumerate(ticks):
            self._list.item(i).setCheckState(Qt.Checked if on else Qt.Unchecked)
        self._filling = False
        self._cell().set_seg_display(visible=ticks)

    def _tick_all(self, on: bool) -> None:
        self._set_ticks([on] * self._list.count())

    def _solo(self, item) -> None:
        """Double-click: this label alone; on the label that is already alone: all."""
        i, ticks = self._list.row(item), self._ticks()
        alone = [k == i for k in range(len(ticks))]
        self._set_ticks([True] * len(ticks) if ticks == alone else alone)

    def _apply_opacity(self) -> None:
        self._send(opacity=self._opacity.value() / 100.0)
