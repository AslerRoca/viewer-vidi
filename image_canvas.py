"""Core image rendering widget with W/L drag and ROI W/L modes."""
from __future__ import annotations

from typing import Optional

import numpy as np
from PyQt5.QtCore import Qt, QPoint, QPointF, QRect, pyqtSignal
from PyQt5.QtGui import QImage, QPainter, QColor, QFont, QPen, QPolygon
from PyQt5.QtWidgets import QWidget, QSizePolicy

from .windowing import render_to_rgb, wl_from_percentiles
from .colormaps import COLORMAPS, COLORMAPS_INV
from .gpu import GPU

# Palette for TC point markers (visible on dark background)
TC_COLORS = [
    "#f5c842", "#ff6b8a", "#7dd3fc", "#86efac",
    "#c4b5fd", "#fb923c", "#a3e635", "#67e8f9",
]
_MARKER_R = 6   # marker radius in screen pixels

# Annotation overlay: segmentation mask + crop rectangle (image coordinates)
_MASK_RGB   = (239, 83, 80)     # red reads well over greyscale anatomy
_MASK_ALPHA = 110
_CROP_RGB   = (245, 200, 66)    # yellow, same family as the ROI W/L band
_UNDO_DEPTH = 10                # mask snapshots kept for undo
_GRAB_PX    = 6                 # an edge of the crop rectangle is grabbed within this (screen px)
_CROSS_MODES = ("roi", "roi_tc", "tc", "paint", "poly", "rect")

_DISKS: dict[int, np.ndarray] = {}


def _disk(r: int) -> np.ndarray:
    """Boolean (2r+1)² brush footprint, cached per radius."""
    d = _DISKS.get(r)
    if d is None:
        yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
        d = _DISKS[r] = (xx * xx + yy * yy) <= r * r
    return d


class ImageCanvas(QWidget):
    """Displays a single 2-D float32 image slice via QPainter.

    Interaction modes (set via set_wl_mode):
      "drag"  — left-drag adjusts window/level (default)
      "roi"   — drag a rectangle; release sets W/L from region stats
      "paint" — brush paints (or erases) the segmentation mask
      "poly"  — click vertices, double-click/Enter fills the polygon into the mask
      "rect"  — drag the crop rectangle (ROI export); drag one of its edges or
                corners to adjust it
    """

    wl_changed          = pyqtSignal(float, float)
    pixel_hovered       = pyqtSignal(int, int, float)
    tc_points_changed   = pyqtSignal(list)    # list of (ix, iy) image coords
    roi_tc_polys_changed = pyqtSignal(object) # list of np.ndarray each (N,2) image (x,y)
    annotation_changed  = pyqtSignal()        # mask stroke / polygon / crop rect edited
    context_requested   = pyqtSignal(QPoint)  # right-click without a drag (global position)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("canvas")
        self.setMinimumSize(200, 200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

        self._pixels:   Optional[np.ndarray] = None   # float32 (H, W)
        self._qimage:   Optional[QImage]     = None
        self._rgb_buf:  Optional[np.ndarray] = None   # kept alive for QImage

        self._wc: float = 2048.0
        self._ww: float = 4096.0
        self._cmap_name: str = "Gray"
        self._invert: bool = False
        self._aspect: float = 1.0

        self._wl_mode: str = "drag"   # "drag" | "roi" | "roi_tc" | "tc"

        # drag-mode state
        self._drag_start: Optional[QPoint] = None
        self._drag_wc:    float = 0.0
        self._drag_ww:    float = 0.0

        # roi mode state (rectangular W/L selection)
        self._roi_start: Optional[QPoint] = None
        self._roi_end:   Optional[QPoint] = None

        # roi_tc mode state (freehand lasso, multiple polygons)
        self._roi_tc_polys: list[np.ndarray] = []   # stored, (N,2) image (x,y) each
        self._lasso_screen: list[tuple[int,int]] = []  # current drag path, screen coords

        # tc-mode state (persists across mode switches so markers stay visible)
        self._tc_points: list[tuple[int, int]] = []

        # GPU-resident copy of the current slice (None on CPU-only systems)
        self._pixels_gpu = None

        # pan/zoom state
        self._pan_x:         int   = 0
        self._pan_y:         int   = 0
        self._zoom:          float = 1.0
        self._right_press:   Optional[QPoint] = None
        self._pan_at_press:  tuple[int, int]  = (0, 0)
        self._right_dragged: bool  = False

        self._label: str = ""

        # DICOM info overlay: (tl, tr, bl, br) text blocks, or None when off.
        # The live W/L line is appended to bl at paint time so it never lags.
        self._overlay: Optional[tuple[str, str, str, str]] = None
        # Collapsible detail groups under br: [(title, [lines])]. Expanded
        # titles persist across slices/series so the view keeps its shape.
        self._ov_groups:       list[tuple[str, list[str]]] = []
        self._ov_expanded:     set[str] = set()
        self._ov_header_rects: list[tuple[QRect, str]] = []   # hit areas

        # Annotation state, all in image coordinates. The mask is uint8 0/1
        # with the same shape as the displayed slice; _mask_rgba is the BGRA
        # overlay buffer behind _mask_qimage (alpha follows the mask).
        self._mask:          Optional[np.ndarray] = None
        self._mask_rgba:     Optional[np.ndarray] = None
        self._mask_qimage:   Optional[QImage]     = None
        self._mask_nonempty: bool = False
        self._brush_r:       int  = 20
        self._erase:         bool = False
        self._stroke_last:   Optional[tuple[int, int]] = None
        self._undo:          list[tuple[np.ndarray, Optional[tuple]]] = []  # (mask, rect)
        self._poly_pts:      list[tuple[int, int]] = []
        self._crop_rect:     Optional[tuple[int, int, int, int]] = None  # x0,y0,x1,y1 excl.
        self._rect_start:    Optional[QPoint] = None
        self._rect_end:      Optional[QPoint] = None
        # While an edge / corner of the crop rectangle is dragged:
        # (x edge, y edge, press position, rectangle at the press) — see _rect_hit.
        self._rect_grab:     Optional[tuple] = None
        self._rect_edited:   bool = False              # that drag has moved an edge
        self._cursor_pos:    Optional[QPoint] = None   # brush/polygon cursor feedback
        self._image_key = None                          # slice/time/view the mask belongs to

        # Read-only segmentation picture (segmentation.py) drawn over the image
        # and under the annotation tools: premultiplied RGBA of the image's size.
        self._seg_rgba:   Optional[np.ndarray] = None
        self._seg_qimage: Optional[QImage]     = None

    # ── Public API ─────────────────────────────────────────────────────────────

    def set_image(self, pixels: Optional[np.ndarray], aspect: float = 1.0,
                  reset_view: bool = True, key=None) -> None:
        """Show a slice. *key* identifies which slice/time/view it is: the
        annotations belong to that key and are reset when it changes, so a
        mask drawn on one slice never silently rides along to another."""
        self._pixels = pixels
        self._aspect = aspect
        if pixels is None:
            self._reset_annotations(None)
        elif (self._mask is None or self._mask.shape != pixels.shape
              or key != self._image_key):
            self._reset_annotations(pixels.shape)
        self._image_key = key
        if self._seg_rgba is not None and (pixels is None
                                           or self._seg_rgba.shape[:2] != pixels.shape[:2]):
            self._seg_rgba = self._seg_qimage = None    # it belonged to another image
        if reset_view:
            self._pan_x = 0
            self._pan_y = 0
            self._zoom  = 1.0
        # Upload to GPU once; every subsequent _rebuild reuses it without
        # re-transferring, so W/L drag and slice navigation stay fast.
        self._pixels_gpu = GPU.to_device(pixels) if pixels is not None else None
        self._rebuild()

    def set_wl(self, wc: float, ww: float) -> None:
        self._wc = wc
        self._ww = max(1.0, ww)
        self._rebuild()

    def set_colormap(self, name: str) -> None:
        if name in COLORMAPS:
            self._cmap_name = name
            self._rebuild()

    def set_invert(self, on: bool) -> None:
        if on != self._invert:
            self._invert = on
            self._rebuild()

    def set_seg_overlay(self, rgba: Optional[np.ndarray]) -> None:
        """Show a read-only segmentation picture over the image — (H, W, 4)
        uint8 RGBA with the colour already multiplied by alpha, the size of
        the image on screen. None (or a picture of another size) removes it.
        Window / level, zoom and pan leave it alone; it is in no export."""
        if (rgba is None or self._pixels is None
                or rgba.shape[:2] != self._pixels.shape[:2]):
            self._seg_rgba = self._seg_qimage = None
        else:
            self._seg_rgba = np.ascontiguousarray(rgba, dtype=np.uint8)
            h, w = self._seg_rgba.shape[:2]
            self._seg_qimage = QImage(self._seg_rgba.data, w, h, w * 4,
                                      QImage.Format_RGBA8888_Premultiplied)
        self.update()

    def has_seg_overlay(self) -> bool:
        return self._seg_qimage is not None

    def set_label(self, text: str) -> None:
        self._label = text
        self.update()

    def set_overlay(self, texts: Optional[tuple[str, str, str, str]],
                    groups: Optional[list[tuple[str, list[str]]]] = None) -> None:
        """Show (tl, tr, bl, br) corner text blocks, or None to hide.

        groups: optional collapsible (title, lines) sections appended below
        the br block; clicking a title toggles it open/closed.
        """
        self._overlay = texts
        self._ov_groups = groups or []
        if texts is None:
            self._ov_header_rects = []
        self.update()

    def set_wl_mode(self, mode: str) -> None:
        """Switch between "drag", "roi", "roi_tc", "tc" and the annotation
        tools "paint", "poly", "rect" (see class docstring)."""
        self._wl_mode      = mode
        self._roi_start    = None
        self._roi_end      = None
        self._lasso_screen = []
        self._poly_pts     = []
        self._rect_start   = None
        self._rect_end     = None
        self._rect_grab    = None
        self._stroke_last  = None
        self.setCursor(Qt.CrossCursor if mode in _CROSS_MODES else Qt.ArrowCursor)
        self.update()

    def wl_mode(self) -> str:
        return self._wl_mode

    def clear_roi_tc_polys(self) -> None:
        self._roi_tc_polys = []
        self._lasso_screen = []
        self.roi_tc_polys_changed.emit([])
        self.update()

    def clear_tc_points(self) -> None:
        self._tc_points.clear()
        self.tc_points_changed.emit([])
        self.update()

    def tc_points(self) -> list[tuple[int, int]]:
        return list(self._tc_points)

    def wl(self) -> tuple[float, float]:
        return self._wc, self._ww

    def invert(self) -> bool:
        return self._invert

    # ── Annotation API (segmentation mask + crop rectangle) ────────────────────

    def set_brush(self, radius: int, erase: bool) -> None:
        self._brush_r = max(1, int(radius))
        self._erase   = bool(erase)
        self.update()

    def displayed_pixels(self) -> Optional[np.ndarray]:
        """The float32 (H, W) slice on screen (orientation flips applied)."""
        return self._pixels

    def mask(self) -> Optional[np.ndarray]:
        """Live uint8 (H, W) 0/1 mask in displayed-slice coordinates."""
        return self._mask

    def mask_pixels(self) -> int:
        return int(np.count_nonzero(self._mask)) if self._mask is not None else 0

    def crop_rect(self) -> Optional[tuple[int, int, int, int]]:
        """Crop rectangle (x0, y0, x1, y1) in image coords, x1/y1 exclusive."""
        return self._crop_rect

    def clear_annotations(self) -> None:
        """Wipe the mask and drop the crop rectangle (one undo step)."""
        if self._mask is not None:
            self._push_undo()
            self._mask[:] = 0
            self._mask_refresh()
            self._mask_nonempty = False
        self._crop_rect = None
        self._poly_pts  = []
        self.annotation_changed.emit()
        self.update()

    def set_annotations(self, mask: Optional[np.ndarray],
                        rect: Optional[tuple[int, int, int, int]]) -> None:
        """Put a saved mask and crop rectangle back on the displayed image
        (reopening an item). No undo step. A mask of another shape and a
        rectangle that does not lie inside the image are left out."""
        if self._mask is None:
            return
        h, w = self._mask.shape
        if mask is not None and mask.shape == (h, w):
            self._mask[:] = mask > 0
            self._mask_refresh()
            self._mask_nonempty = bool(self._mask.any())
        if rect is not None:
            x0, y0, x1, y1 = (int(v) for v in rect)
            if 0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h:
                self._crop_rect = (x0, y0, x1, y1)
        self.annotation_changed.emit()
        self.update()

    def undo_annotation(self) -> bool:
        """Restore mask and rectangle from before the last stroke / polygon /
        rectangle / clear."""
        if not self._undo:
            return False
        self._mask, self._crop_rect = self._undo.pop()
        self._mask_refresh()
        self._mask_nonempty = bool(self._mask.any())
        self.annotation_changed.emit()
        self.update()
        return True

    def _reset_annotations(self, shape) -> None:
        self._undo        = []
        self._poly_pts    = []
        self._crop_rect   = None
        self._rect_grab   = None
        self._stroke_last = None
        self._mask_nonempty = False
        if shape is None:
            self._mask = self._mask_rgba = self._mask_qimage = None
            return
        h, w = shape
        self._mask = np.zeros((h, w), dtype=np.uint8)
        rgba = np.zeros((h, w, 4), dtype=np.uint8)   # ARGB32 is B,G,R,A in memory
        rgba[..., 0] = _MASK_RGB[2]
        rgba[..., 1] = _MASK_RGB[1]
        rgba[..., 2] = _MASK_RGB[0]
        self._mask_rgba   = rgba
        self._mask_qimage = QImage(rgba.data, w, h, w * 4, QImage.Format_ARGB32)

    def _mask_refresh(self, bbox: Optional[tuple[int, int, int, int]] = None) -> None:
        """Sync overlay alpha with the mask — whole array or a (y0, y1, x0, x1) box."""
        if self._mask is None or self._mask_rgba is None:
            return
        if bbox is None:
            self._mask_rgba[..., 3] = self._mask * _MASK_ALPHA
        else:
            y0, y1, x0, x1 = bbox
            self._mask_rgba[y0:y1, x0:x1, 3] = self._mask[y0:y1, x0:x1] * _MASK_ALPHA

    def _push_undo(self) -> None:
        if self._mask is None:
            return
        self._undo.append((self._mask.copy(), self._crop_rect))
        if len(self._undo) > _UNDO_DEPTH:
            self._undo.pop(0)

    def _paint_at(self, ix: int, iy: int) -> None:
        """Stamp one brush disk (paint or erase) centred on image pixel (ix, iy)."""
        r = self._brush_r
        h, w = self._mask.shape
        y0, y1 = max(0, iy - r), min(h, iy + r + 1)
        x0, x1 = max(0, ix - r), min(w, ix + r + 1)
        if y0 >= y1 or x0 >= x1:
            return
        sub = _disk(r)[y0 - (iy - r):y1 - (iy - r), x0 - (ix - r):x1 - (ix - r)]
        self._mask[y0:y1, x0:x1][sub] = 0 if self._erase else 1
        self._mask_refresh((y0, y1, x0, x1))

    def _paint_segment(self, p0: tuple[int, int], p1: tuple[int, int]) -> None:
        """Stamp disks along p0→p1 densely enough to leave no gaps."""
        (x0, y0), (x1, y1) = p0, p1
        n = int(max(abs(x1 - x0), abs(y1 - y0)) / max(1.0, self._brush_r * 0.5)) + 1
        for i in range(1, n + 1):
            t = i / n
            self._paint_at(int(round(x0 + (x1 - x0) * t)), int(round(y0 + (y1 - y0) * t)))

    def _finish_polygon(self) -> None:
        pts = self._poly_pts
        self._poly_pts = []
        if self._mask is not None and len(pts) >= 3:
            self._push_undo()
            self._fill_polygon(pts)
            if not self._erase:
                self._mask_nonempty = True
            self.annotation_changed.emit()
        self.update()

    def _fill_polygon(self, pts: list[tuple[int, int]]) -> None:
        """Rasterise the polygon with QPainter into the mask's bounding box."""
        h, w = self._mask.shape
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1 = max(0, min(xs)), min(w, max(xs) + 1)
        y0, y1 = max(0, min(ys)), min(h, max(ys) + 1)
        bw, bh = x1 - x0, y1 - y0
        if bw <= 0 or bh <= 0:
            return
        img = QImage(bw, bh, QImage.Format_Grayscale8)
        img.fill(0)
        p = QPainter(img)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255))
        p.drawPolygon(QPolygon([QPoint(x - x0, y - y0) for x, y in pts]), Qt.WindingFill)
        p.end()
        ptr = img.constBits()
        ptr.setsize(img.sizeInBytes())
        buf = np.frombuffer(ptr, dtype=np.uint8).reshape(bh, img.bytesPerLine())[:, :bw]
        self._mask[y0:y1, x0:x1][buf > 127] = 0 if self._erase else 1
        self._mask_refresh((y0, y1, x0, x1))

    def _finish_rect(self) -> None:
        start, end = self._rect_start, self._rect_end
        self._rect_start = self._rect_end = None
        if self._pixels is None or start is None or end is None:
            return
        h, w = self._pixels.shape
        if abs(end.x() - start.x()) < 3 or abs(end.y() - start.y()) < 3:
            self.update()
            return   # a click or a sliver (in widget px): keep the previous rectangle
        ax, ay = self._image_coords(start.x(), start.y())
        bx, by = self._image_coords(end.x(), end.y())
        x0, x1 = max(0, min(ax, bx)), min(w, max(ax, bx) + 1)
        y0, y1 = max(0, min(ay, by)), min(h, max(ay, by) + 1)
        if x1 - x0 < 1 or y1 - y0 < 1:
            self.update()
            return   # entirely outside the image
        self._push_undo()
        self._crop_rect = (x0, y0, x1, y1)
        self.annotation_changed.emit()
        self.update()

    def _rect_hit(self, pos: QPoint) -> Optional[tuple[int, int]]:
        """Edges of the crop rectangle under *pos* in rect mode: (x, y) with
        -1 = left / top edge, +1 = right / bottom edge, 0 = neither — both set
        on a corner. None away from the edges."""
        if self._wl_mode != "rect" or self._crop_rect is None:
            return None
        x0, y0, x1, y1 = self._crop_rect
        sx0, sy0 = self._screen_coords(x0, y0)
        sx1, sy1 = self._screen_coords(x1, y1)
        px, py = pos.x(), pos.y()
        if not (sx0 - _GRAB_PX <= px <= sx1 + _GRAB_PX and sy0 - _GRAB_PX <= py <= sy1 + _GRAB_PX):
            return None
        near = lambda p, lo, hi: (-1 if abs(p - lo) <= min(_GRAB_PX, abs(p - hi))
                                  else 1 if abs(p - hi) <= _GRAB_PX else 0)
        grab = near(px, sx0, sx1), near(py, sy0, sy1)
        return grab if any(grab) else None

    def _rect_cursor(self, grab: Optional[tuple[int, int]]) -> None:
        """Resize cursor over an edge / corner of the crop rectangle, else the cross."""
        gx, gy = grab or (0, 0)
        shape = (Qt.CrossCursor if not (gx or gy) else Qt.SizeHorCursor if not gy
                 else Qt.SizeVerCursor if not gx
                 else Qt.SizeFDiagCursor if gx == gy else Qt.SizeBDiagCursor)
        if self.cursor().shape() != shape:
            self.setCursor(shape)

    def _drag_rect_edges(self, pos: QPoint) -> None:
        """Move the grabbed edge(s) by the distance dragged since the press.
        They stay inside the image and the rectangle keeps at least one pixel.
        One undo step per adjustment."""
        if self._crop_rect is None or self._pixels is None:
            return      # cleared or undone under the drag
        gx, gy, press, (x0, y0, x1, y1) = self._rect_grab
        h, w = self._pixels.shape
        r = self._dest_rect()
        dx = round((pos.x() - press.x()) * w / max(1, r.width()))
        dy = round((pos.y() - press.y()) * h / max(1, r.height()))
        if gx < 0:
            x0 = max(0, min(x0 + dx, x1 - 1))
        elif gx > 0:
            x1 = min(w, max(x1 + dx, x0 + 1))
        if gy < 0:
            y0 = max(0, min(y0 + dy, y1 - 1))
        elif gy > 0:
            y1 = min(h, max(y1 + dy, y0 + 1))
        if (x0, y0, x1, y1) == self._crop_rect:
            return
        if not self._rect_edited:
            self._rect_edited = True
            self._push_undo()
        self._crop_rect = (x0, y0, x1, y1)
        self.annotation_changed.emit()
        self.update()

    def _draw_annotations(self, painter: QPainter, r: QRect) -> None:
        """Mask overlay, crop rectangle (with dimmed outside), polygon in
        progress, rectangle rubber band and the brush cursor."""
        if self._mask_qimage is not None and self._mask_nonempty:
            painter.drawImage(r, self._mask_qimage)

        if self._crop_rect is not None:
            x0, y0, x1, y1 = self._crop_rect
            sx0, sy0 = self._screen_coords(x0, y0)
            sx1, sy1 = self._screen_coords(x1, y1)
            rr   = QRect(QPoint(sx0, sy0), QPoint(sx1 - 1, sy1 - 1))
            full = self.rect()
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(0, 0, 0, 120))
            painter.drawRect(QRect(full.left(), full.top(), full.width(),
                                   max(0, rr.top() - full.top())))
            painter.drawRect(QRect(full.left(), rr.bottom() + 1, full.width(),
                                   max(0, full.bottom() - rr.bottom())))
            painter.drawRect(QRect(full.left(), rr.top(),
                                   max(0, rr.left() - full.left()), rr.height()))
            painter.drawRect(QRect(rr.right() + 1, rr.top(),
                                   max(0, full.right() - rr.right()), rr.height()))
            painter.setPen(QPen(QColor(*_CROP_RGB), 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(rr)
            if self._wl_mode == "rect":     # handles: the corners and edges can be dragged
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(*_CROP_RGB))
                c = rr.center()
                for hx in (rr.left(), c.x(), rr.right()):
                    for hy in (rr.top(), c.y(), rr.bottom()):
                        if (hx, hy) != (c.x(), c.y()):
                            painter.drawRect(hx - 3, hy - 3, 7, 7)

        if self._rect_start is not None and self._rect_end is not None:
            painter.setPen(QPen(QColor(*_CROP_RGB, 220), 1, Qt.DashLine))
            painter.setBrush(QColor(*_CROP_RGB, 25))
            painter.drawRect(QRect(self._rect_start, self._rect_end).normalized())

        if self._poly_pts:
            pts = [QPoint(*self._screen_coords(x, y)) for x, y in self._poly_pts]
            painter.setBrush(Qt.NoBrush)
            if len(pts) >= 2:
                painter.setPen(QPen(QColor(*_MASK_RGB), 2))
                painter.drawPolyline(QPolygon(pts))
            if self._cursor_pos is not None:
                painter.setPen(QPen(QColor(255, 255, 255, 160), 1, Qt.DashLine))
                painter.drawLine(pts[-1], self._cursor_pos)
                if len(pts) >= 2:
                    painter.drawLine(self._cursor_pos, pts[0])
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(*_MASK_RGB))
            for p in pts:
                painter.drawRect(p.x() - 2, p.y() - 2, 5, 5)

        if self._wl_mode == "paint" and self._cursor_pos is not None:
            rx = self._brush_r * r.width()  / max(1, self._qimage.width())
            ry = self._brush_r * r.height() / max(1, self._qimage.height())
            c  = QColor(*_MASK_RGB) if self._erase else QColor(255, 255, 255, 200)
            painter.setPen(QPen(c, 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawEllipse(QPointF(self._cursor_pos), rx, ry)

    # ── Rendering ──────────────────────────────────────────────────────────────

    def _rebuild(self) -> None:
        if self._pixels is None:
            self._qimage = None
            self.update()
            return
        cmap = (COLORMAPS_INV if self._invert else COLORMAPS)[self._cmap_name]
        src  = self._pixels_gpu if self._pixels_gpu is not None else self._pixels
        self._rgb_buf = render_to_rgb(src, self._wc, self._ww, cmap)
        h, w = self._rgb_buf.shape[:2]
        self._qimage = QImage(self._rgb_buf.data, w, h, w * 3, QImage.Format_RGB888)
        self.update()

    def _dest_rect(self) -> QRect:
        """Compute where the image is drawn inside the widget (accounts for zoom/pan)."""
        if self._qimage is None:
            return QRect(0, 0, self.width(), self.height())
        img_w = self._qimage.width()
        img_h = self._qimage.height()
        phys_w = float(img_w)
        phys_h = float(img_h) * self._aspect
        scale  = min(self.width() / phys_w, self.height() / phys_h) * self._zoom
        dw = int(phys_w * scale)
        dh = int(phys_h * scale)
        x0 = (self.width()  - dw) // 2 + self._pan_x
        y0 = (self.height() - dh) // 2 + self._pan_y
        return QRect(x0, y0, dw, dh)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 0, 0))

        if self._qimage is None:
            painter.setPen(QColor(69, 71, 90))
            painter.setFont(QFont("Segoe UI", 14))
            painter.drawText(self.rect(), Qt.AlignCenter, "No image")
            painter.end()
            return

        r = self._dest_rect()
        painter.drawImage(r, self._qimage)
        if self._seg_qimage is not None:
            painter.drawImage(r, self._seg_qimage)
        self._draw_annotations(painter, r)

        # ROI rubber-band (rectangular W/L mode)
        if self._roi_start is not None and self._roi_end is not None:
            rx = min(self._roi_start.x(), self._roi_end.x())
            ry = min(self._roi_start.y(), self._roi_end.y())
            rw = abs(self._roi_end.x() - self._roi_start.x())
            rh = abs(self._roi_end.y() - self._roi_start.y())
            painter.setPen(QPen(QColor(255, 220, 0, 220), 1, Qt.DashLine))
            painter.setBrush(QColor(255, 220, 0, 25))
            painter.drawRect(rx, ry, rw, rh)

        # Stored ROI-TC polygons (freehand, multiple)
        for i, poly_img in enumerate(self._roi_tc_polys):
            c = QColor(TC_COLORS[i % len(TC_COLORS)])
            pts_screen = [QPoint(*self._screen_coords(int(px), int(py))) for px, py in poly_img]
            if len(pts_screen) >= 2:
                painter.setPen(QPen(c, 2, Qt.SolidLine))
                painter.setBrush(QColor(c.red(), c.green(), c.blue(), 35))
                from PyQt5.QtGui import QPolygon
                painter.drawPolygon(QPolygon(pts_screen))

        # Current lasso path being drawn
        if self._lasso_screen and len(self._lasso_screen) >= 2:
            painter.setPen(QPen(QColor(255, 255, 255, 200), 1, Qt.DashLine))
            painter.setBrush(Qt.NoBrush)
            from PyQt5.QtGui import QPolygon
            pts = [QPoint(x, y) for x, y in self._lasso_screen]
            painter.drawPolyline(QPolygon(pts))

        # TC point markers (always drawn when points exist)
        if self._tc_points:
            painter.setFont(QFont("Segoe UI", 7, QFont.Bold))
            for i, (ix, iy) in enumerate(self._tc_points):
                sx, sy = self._screen_coords(ix, iy)
                c = QColor(TC_COLORS[i % len(TC_COLORS)])
                painter.setPen(QPen(c, 2))
                painter.setBrush(QColor(c.red(), c.green(), c.blue(), 60))
                painter.drawEllipse(sx - _MARKER_R, sy - _MARKER_R,
                                    _MARKER_R * 2, _MARKER_R * 2)
                painter.setPen(c)
                painter.drawText(sx + _MARKER_R + 2, sy - _MARKER_R,
                                 str(i + 1))

        if self._label:
            painter.setPen(QColor(108, 112, 134))
            painter.setFont(QFont("Segoe UI", 9, QFont.Bold))
            painter.drawText(self.rect().adjusted(6, 4, -6, -4),
                             Qt.AlignTop | Qt.AlignLeft, self._label)

        if self._overlay is not None:
            self._draw_overlay(painter)

        painter.end()

    _OV_TEXT   = QColor(205, 214, 244, 230)   # TEXT from constants
    _OV_ACCENT = QColor(124, 143, 189, 255)   # ACCENT — marks clickable headers
    _OV_SHADOW = QColor(0, 0, 0, 190)

    def _draw_overlay(self, painter: QPainter) -> None:
        tl, tr, bl, br = self._overlay
        bl = (bl + "\n" if bl else "") + f"W {self._ww:.0f} L {self._wc:.0f}"
        rect = self.rect().adjusted(8, 6, -8, -6)
        if self._label:
            rect.setTop(rect.top() + 16)   # keep clear of the loading counter
        painter.setFont(QFont("Segoe UI", 8))
        for text, align in (
            (tl, Qt.AlignTop    | Qt.AlignLeft),
            (tr, Qt.AlignTop    | Qt.AlignRight),
            (bl, Qt.AlignBottom | Qt.AlignLeft),
        ):
            if not text:
                continue
            painter.setPen(self._OV_SHADOW)               # shadow for contrast
            painter.drawText(rect.translated(1, 1), align, text)
            painter.setPen(self._OV_TEXT)
            painter.drawText(rect, align, text)
        self._draw_overlay_br(painter, rect, br)

    def _draw_overlay_br(self, painter: QPainter, rect: QRect, br: str) -> None:
        """Bottom-right column: static br lines, then collapsible groups.

        Drawn line by line (unlike the other corners) so each group header
        gets a recorded hit rect for click toggling.
        """
        lines: list[tuple[str, QColor, Optional[str]]] = []  # (text, color, toggle_title)
        for ln in br.split("\n"):
            if ln:
                lines.append((ln, self._OV_TEXT, None))
        for title, details in self._ov_groups:
            expanded = title in self._ov_expanded
            lines.append((("▾ " if expanded else "▸ ") + title,
                          self._OV_ACCENT, title))
            if expanded:
                lines.extend((d, self._OV_TEXT, None) for d in details)

        self._ov_header_rects = []
        if not lines:
            return
        fm = painter.fontMetrics()
        lh = fm.height()
        y = rect.bottom() - len(lines) * lh
        for text, color, toggle_title in lines:
            w = fm.horizontalAdvance(text)
            r = QRect(rect.right() - w, y, w, lh)
            painter.setPen(self._OV_SHADOW)
            painter.drawText(r.translated(1, 1), Qt.AlignRight | Qt.AlignVCenter, text)
            painter.setPen(color)
            painter.drawText(r, Qt.AlignRight | Qt.AlignVCenter, text)
            if toggle_title is not None:
                self._ov_header_rects.append((r.adjusted(-6, -2, 6, 2), toggle_title))
            y += lh

    # ── Mouse interaction ──────────────────────────────────────────────────────

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            if self._overlay is not None:
                for r, title in self._ov_header_rects:
                    if r.contains(event.pos()):
                        if title in self._ov_expanded:
                            self._ov_expanded.discard(title)
                        else:
                            self._ov_expanded.add(title)
                        self.update()
                        return   # consume: don't start W/L drag / ROI / TC
            if self._wl_mode == "drag":
                self._drag_start = event.pos()
                self._drag_wc    = self._wc
                self._drag_ww    = self._ww
            elif self._wl_mode == "roi":
                self._roi_start = event.pos()
                self._roi_end   = event.pos()
            elif self._wl_mode == "roi_tc":
                self._lasso_screen = [(event.x(), event.y())]
            elif self._wl_mode == "tc":
                self._tc_handle_click(event.pos())
            elif self._wl_mode == "paint":
                if self._mask is not None:
                    ix, iy = self._image_coords(event.x(), event.y())
                    self._push_undo()
                    self._paint_at(ix, iy)
                    if not self._erase:
                        self._mask_nonempty = True
                    self._stroke_last = (ix, iy)
                    self.update()
            elif self._wl_mode == "poly":
                if self._pixels is not None:
                    ix, iy = self._image_coords(event.x(), event.y())
                    if not self._poly_pts or self._poly_pts[-1] != (ix, iy):
                        self._poly_pts.append((ix, iy))
                    self.update()
            elif self._wl_mode == "rect":
                grab = self._rect_hit(event.pos())
                if grab is not None:        # adjust the rectangle instead of drawing a new one
                    self._rect_grab   = (*grab, event.pos(), self._crop_rect)
                    self._rect_edited = False
                else:
                    self._rect_start = event.pos()
                    self._rect_end   = event.pos()
        elif event.button() == Qt.RightButton:
            self._right_press   = event.pos()
            self._pan_at_press  = (self._pan_x, self._pan_y)
            self._right_dragged = False

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            if self._wl_mode == "drag" and self._drag_start is not None:
                dx = event.x() - self._drag_start.x()
                dy = event.y() - self._drag_start.y()
                sensitivity = max(self._drag_ww / max(self.width(), 1), 1.0)
                self._ww = max(1.0, self._drag_ww + dx * sensitivity * 2.0)
                self._wc = self._drag_wc - dy * sensitivity
                self._rebuild()
                self.wl_changed.emit(self._wc, self._ww)
            elif self._wl_mode == "roi" and self._roi_start is not None:
                self._roi_end = event.pos()
                self.update()
            elif self._wl_mode == "roi_tc" and self._lasso_screen:
                # Throttle: only add point if moved > 3px from last
                lx, ly = self._lasso_screen[-1]
                if abs(event.x() - lx) > 3 or abs(event.y() - ly) > 3:
                    self._lasso_screen.append((event.x(), event.y()))
                    self.update()
            elif self._wl_mode == "paint" and self._stroke_last is not None:
                ix, iy = self._image_coords(event.x(), event.y())
                self._paint_segment(self._stroke_last, (ix, iy))
                self._stroke_last = (ix, iy)
                self.update()
            elif self._wl_mode == "rect" and self._rect_grab is not None:
                self._drag_rect_edges(event.pos())
            elif self._wl_mode == "rect" and self._rect_start is not None:
                self._rect_end = event.pos()
                self.update()
            # TC mode: no drag action (clicks only)
        elif self._wl_mode == "rect":
            self._rect_cursor(self._rect_hit(event.pos()))

        if self._wl_mode in ("paint", "poly"):
            self._cursor_pos = event.pos()   # brush circle / polygon rubber line
            self.update()

        if event.buttons() & Qt.RightButton and self._right_press is not None:
            dx = event.x() - self._right_press.x()
            dy = event.y() - self._right_press.y()
            if not self._right_dragged and (abs(dx) > 4 or abs(dy) > 4):
                self._right_dragged = True
            if self._right_dragged:
                self._pan_x = self._pan_at_press[0] + dx
                self._pan_y = self._pan_at_press[1] + dy
                self.update()

        # Pixel value under cursor
        if self._pixels is not None:
            ix, iy = self._image_coords(event.x(), event.y())
            h, w = self._pixels.shape
            if 0 <= iy < h and 0 <= ix < w:
                self.pixel_hovered.emit(ix, iy, float(self._pixels[iy, ix]))

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            if self._wl_mode == "drag":
                self._drag_start = None
            elif self._wl_mode == "roi":
                if self._roi_start is not None and self._roi_end is not None:
                    self._apply_roi_wl()
                self._roi_start = None
                self._roi_end   = None
                self.update()
            elif self._wl_mode == "roi_tc":
                self._finish_lasso()
            elif self._wl_mode == "paint":
                if self._stroke_last is not None:
                    self._stroke_last = None
                    self.annotation_changed.emit()
            elif self._wl_mode == "rect":
                if self._rect_grab is not None:
                    self._rect_grab = None
                else:
                    self._finish_rect()
        elif event.button() == Qt.RightButton:
            click = None if self._right_dragged else self._right_press
            self._right_press   = None
            self._right_dragged = False
            if click is not None:
                if self._wl_mode == "tc":
                    self._tc_handle_right(click)
                elif self._wl_mode == "roi_tc":
                    self._roi_tc_remove_nearest(click)
                elif self._wl_mode == "poly" and self._poly_pts:
                    self._poly_pts.pop()       # right-click: drop last vertex
                    self.update()
                else:                          # a right-click the canvas has no use for
                    self.context_requested.emit(event.globalPos())

    def mouseDoubleClickEvent(self, event) -> None:
        if self._wl_mode == "poly" and event.button() == Qt.LeftButton:
            self._finish_polygon()
            return
        if self._wl_mode in ("paint", "rect"):
            return   # Qt would replay it as a press: no stray dot / rectangle
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:
        if self._wl_mode == "poly":
            if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                self._finish_polygon()
                return
            if event.key() == Qt.Key_Escape:
                self._poly_pts = []
                self.update()
                return
        super().keyPressEvent(event)

    def leaveEvent(self, event) -> None:
        self._cursor_pos = None
        self.update()
        super().leaveEvent(event)

    def wheelEvent(self, event) -> None:
        event.ignore()

    def zoom_wheel(self, delta: int) -> None:
        """Zoom in/out (called from parent eventFilter on Ctrl+scroll)."""
        factor = 1.15 if delta > 0 else 1.0 / 1.15
        self._zoom = max(0.1, min(20.0, self._zoom * factor))
        self.update()

    # ── Coordinate helpers ─────────────────────────────────────────────────────

    def _image_coords(self, wx: int, wy: int) -> tuple[int, int]:
        """Convert widget pixel coords to image array (col, row) indices."""
        if self._qimage is None:
            return 0, 0
        r = self._dest_rect()
        if r.width() == 0 or r.height() == 0:
            return 0, 0
        img_w = self._qimage.width()
        img_h = self._qimage.height()
        ix = int((wx - r.x()) * img_w / r.width())
        iy = int((wy - r.y()) * img_h / r.height())
        return ix, iy

    def _screen_coords(self, ix: int, iy: int) -> tuple[int, int]:
        """Convert image (col, row) to widget pixel coords."""
        if self._qimage is None:
            return 0, 0
        r = self._dest_rect()
        img_w = self._qimage.width()
        img_h = self._qimage.height()
        if img_w == 0 or img_h == 0:
            return 0, 0
        sx = r.x() + int(ix * r.width()  / img_w)
        sy = r.y() + int(iy * r.height() / img_h)
        return sx, sy

    def _tc_handle_click(self, pos: QPoint) -> None:
        """Add a point, or remove it if clicking within marker radius."""
        if self._pixels is None:
            return
        # Check if clicking near an existing marker (in screen space)
        for i, (px, py) in enumerate(self._tc_points):
            sx, sy = self._screen_coords(px, py)
            if abs(pos.x() - sx) <= _MARKER_R + 4 and abs(pos.y() - sy) <= _MARKER_R + 4:
                self._tc_points.pop(i)
                self.tc_points_changed.emit(list(self._tc_points))
                self.update()
                return
        # Add new point if inside image
        ix, iy = self._image_coords(pos.x(), pos.y())
        h, w = self._pixels.shape
        if 0 <= iy < h and 0 <= ix < w:
            self._tc_points.append((ix, iy))
            self.tc_points_changed.emit(list(self._tc_points))
            self.update()

    def _tc_handle_right(self, pos: QPoint) -> None:
        """Right-click removes the nearest point."""
        if not self._tc_points:
            return
        nearest = min(range(len(self._tc_points)),
                      key=lambda i: (self._screen_coords(*self._tc_points[i])[0] - pos.x()) ** 2
                                  + (self._screen_coords(*self._tc_points[i])[1] - pos.y()) ** 2)
        self._tc_points.pop(nearest)
        self.tc_points_changed.emit(list(self._tc_points))
        self.update()

    def _finish_lasso(self) -> None:
        """Close the freehand lasso path, convert to image coords, add to polygon list."""
        pts = self._lasso_screen
        self._lasso_screen = []
        if self._pixels is None or len(pts) < 3:
            self.update()
            return
        # Convert screen → image coords, removing duplicates
        img_pts = []
        for sx, sy in pts:
            ix, iy = self._image_coords(sx, sy)
            if not img_pts or (ix, iy) != img_pts[-1]:
                img_pts.append((ix, iy))
        if len(img_pts) < 3:
            self.update()
            return
        poly = np.array(img_pts, dtype=np.float32)   # (N, 2) as (x, y)
        self._roi_tc_polys.append(poly)
        self.roi_tc_polys_changed.emit(list(self._roi_tc_polys))
        self.update()

    def _roi_tc_remove_nearest(self, pos: QPoint) -> None:
        """Right-click: remove the polygon whose centroid is nearest to click."""
        if not self._roi_tc_polys:
            return
        try:
            from matplotlib.path import Path as MplPath
            # Prefer the polygon that contains the click
            ix, iy = self._image_coords(pos.x(), pos.y())
            click_pt = np.array([[ix, iy]], dtype=np.float32)
            for i, poly in enumerate(self._roi_tc_polys):
                if MplPath(poly).contains_point((ix, iy)):
                    self._roi_tc_polys.pop(i)
                    self.roi_tc_polys_changed.emit(list(self._roi_tc_polys))
                    self.update()
                    return
        except ImportError:
            pass
        # Fallback: remove by nearest centroid in screen space
        sx, sy = pos.x(), pos.y()
        def centroid_dist(poly):
            cx = np.mean([self._screen_coords(int(p[0]), int(p[1]))[0] for p in poly])
            cy = np.mean([self._screen_coords(int(p[0]), int(p[1]))[1] for p in poly])
            return (cx - sx) ** 2 + (cy - sy) ** 2
        idx = min(range(len(self._roi_tc_polys)), key=lambda i: centroid_dist(self._roi_tc_polys[i]))
        self._roi_tc_polys.pop(idx)
        self.roi_tc_polys_changed.emit(list(self._roi_tc_polys))
        self.update()

    def _apply_roi_wl(self) -> None:
        """Compute W/L from pixel intensities inside the drawn rectangle."""
        if self._pixels is None or self._roi_start is None or self._roi_end is None:
            return

        x1, y1 = self._image_coords(self._roi_start.x(), self._roi_start.y())
        x2, y2 = self._image_coords(self._roi_end.x(),   self._roi_end.y())

        h, w = self._pixels.shape
        r0, r1 = sorted([max(0, min(h - 1, y1)), max(0, min(h - 1, y2))])
        c0, c1 = sorted([max(0, min(w - 1, x1)), max(0, min(w - 1, x2))])

        if r1 <= r0 or c1 <= c0:
            return   # degenerate rect

        roi = self._pixels[r0:r1 + 1, c0:c1 + 1]
        wc, ww = wl_from_percentiles(roi)
        self._wc = wc
        self._ww = max(1.0, ww)
        self._rebuild()
        self.wl_changed.emit(self._wc, self._ww)
