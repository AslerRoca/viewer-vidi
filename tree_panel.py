"""Filesystem browser — VS Code-style hybrid tree (QFileSystemModel + smart proxy)."""
from __future__ import annotations

import os
import queue as _queue
import shutil
import threading as _threading
import concurrent.futures as _cf

from PyQt5.QtCore import (
    Qt, QTimer, pyqtSignal, QMimeData,
    QSortFilterProxyModel, QDir, QModelIndex,
)
from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QTreeView, QSplitter,
    QPushButton, QLineEdit, QFileDialog, QMenu, QMessageBox,
    QFileSystemModel, QAbstractItemView,
)

from .data_model import SeriesMeta, GroupedSeriesMeta, SeriesType
from .constants import DATA_ROOT, BADGE_COLORS
from .dicom_sniff import has_dicm_magic, is_dicom_file, list_dicom_files, maybe_dicom_name
from .mask_pairs import TABLE_NAME, mask_folder_of, pair_folders, write_table
from . import drag_state

_NIFTI_EXTS = (".nii.gz", ".nii")
_IMAGE_EXTS  = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif", ".webp"})


# ── Series-meta helpers ────────────────────────────────────────────────────────

def _make_series_meta(path: str) -> "SeriesMeta | GroupedSeriesMeta | None":
    if os.path.isfile(path):
        nl = path.lower()
        if is_dicom_file(path):
            return SeriesMeta(
                study_dir=os.path.dirname(path), series_dir=path,
                series_name=os.path.basename(path),
                study_name=os.path.basename(os.path.dirname(path)),
                n_files=1, file_format="dicom",
            )
        if any(nl.endswith(e) for e in _NIFTI_EXTS):
            return SeriesMeta(
                study_dir=os.path.dirname(path), series_dir=path,
                series_name=os.path.basename(path),
                study_name=os.path.basename(os.path.dirname(path)),
                n_files=1, file_format="nifti",
            )
        if os.path.splitext(nl)[1] in _IMAGE_EXTS:
            return SeriesMeta(
                study_dir=os.path.dirname(path), series_dir=path,
                series_name=os.path.basename(path),
                study_name=os.path.basename(os.path.dirname(path)),
                n_files=1, file_format="image",
            )
        return None

    if not os.path.isdir(path):
        return None

    try:
        files = os.listdir(path)
    except OSError:
        return None

    dcm = list_dicom_files(path, files)
    if dcm:
        return SeriesMeta(
            study_dir=os.path.dirname(path), series_dir=path,
            series_name=os.path.basename(path),
            study_name=os.path.basename(os.path.dirname(path)),
            n_files=len(dcm), file_format="dicom",
        )

    nii = sorted(f for f in files if any(f.lower().endswith(e) for e in _NIFTI_EXTS))
    if nii:
        fp = os.path.join(path, nii[0])
        return SeriesMeta(
            study_dir=path, series_dir=fp, series_name=nii[0],
            study_name=os.path.basename(path), n_files=1, file_format="nifti",
        )

    imgs = [f for f in files if os.path.splitext(f.lower())[1] in _IMAGE_EXTS]
    if imgs and not any(os.path.isdir(os.path.join(path, f)) for f in files):
        return SeriesMeta(
            study_dir=os.path.dirname(path), series_dir=path,
            series_name=os.path.basename(path),
            study_name=os.path.basename(os.path.dirname(path)),
            n_files=len(imgs), file_format="image",
        )

    return _make_grouped_meta(path, files)


def _make_grouped_meta(study_dir: str, names: "list[str] | None" = None) -> "GroupedSeriesMeta | None":
    """*names*: the listing of *study_dir* if the caller has read it already —
    reading a folder of thousands of files twice is felt when a drag starts."""
    try:
        if names is None:
            names = os.listdir(study_dir)
        subdirs = sorted(
            d for d in names
            if os.path.isdir(os.path.join(study_dir, d))
        )
    except OSError:
        return None

    series_list = []
    study_name = os.path.basename(study_dir)
    for name in subdirs:
        sp = os.path.join(study_dir, name)
        n = len(list_dicom_files(sp))
        if n:
            series_list.append(SeriesMeta(
                study_dir=study_dir,
                series_dir=sp,
                series_name=name,
                study_name=study_name,
                n_files=n,
                file_format="dicom",
            ))

    if not series_list:
        return None

    return GroupedSeriesMeta(
        study_dir=study_dir,
        study_name=study_name,
        group_name=study_name,
        series_dirs=series_list,
        n_timepoints=len(series_list),
    )


def _make_grouped_from_paths(paths: list) -> "GroupedSeriesMeta | None":
    # Individual image files dragged → one file per timepoint
    img_files = [p for p in sorted(paths)
                 if os.path.isfile(p) and os.path.splitext(p.lower())[1] in _IMAGE_EXTS]
    if img_files:
        study_dir = os.path.dirname(img_files[0])
        series_list = [
            SeriesMeta(
                study_dir=study_dir, series_dir=f,
                series_name=os.path.basename(f),
                study_name=os.path.basename(study_dir),
                n_files=1, file_format="image",
            )
            for f in img_files
        ]
        return GroupedSeriesMeta(
            study_dir=study_dir,
            study_name=os.path.basename(study_dir),
            group_name=f"{len(img_files)} images",
            series_dirs=series_list,
            n_timepoints=len(series_list),
        )

    # Individual DICOM files dragged → build a GroupedSeriesMeta, one file per timepoint
    dcm_files = [p for p in sorted(paths) if os.path.isfile(p) and is_dicom_file(p)]
    if dcm_files:
        study_dir = os.path.dirname(dcm_files[0])
        series_list = [
            SeriesMeta(
                study_dir=study_dir, series_dir=f,
                series_name=os.path.basename(f),
                study_name=os.path.basename(study_dir),
                n_files=1, file_format="dicom",
            )
            for f in dcm_files
        ]
        return GroupedSeriesMeta(
            study_dir=study_dir,
            study_name=os.path.basename(study_dir),
            group_name=f"{len(dcm_files)} files",
            series_dirs=series_list,
            n_timepoints=len(series_list),
        )

    series_list, study_dir = [], None
    for path in sorted(paths):
        if not os.path.isdir(path):
            continue
        n = len(list_dicom_files(path))
        if n == 0:
            continue
        if study_dir is None:
            study_dir = os.path.dirname(path)
        series_list.append(SeriesMeta(
            study_dir=study_dir,
            series_dir=path,
            series_name=os.path.basename(path),
            study_name=os.path.basename(study_dir),
            n_files=n,
            file_format="dicom",
        ))

    if not series_list or study_dir is None:
        return None

    label = (f"{series_list[0].series_name} … {series_list[-1].series_name}"
             if len(series_list) > 1 else series_list[0].series_name)
    return GroupedSeriesMeta(
        study_dir=study_dir,
        study_name=os.path.basename(study_dir),
        group_name=label,
        series_dirs=series_list,
        n_timepoints=len(series_list),
    )


# ── Background directory classifier ───────────────────────────────────────────
#
# hasChildren / canFetchMore must never block the UI thread.
# We classify dirs in a small thread pool and push results into a thread-safe
# queue.  StudyTreeWidget drains that queue every 80 ms and calls
# invalidateFilter() so the proxy re-evaluates newly classified dirs.
# directoryLoaded pre-submits children of any dir QFileSystemModel just fetched.

_dir_type_cache : dict[str, str] = {}       # path → "dicom" | "image" | "dir"
_classify_lock   = _threading.Lock()
_classifying     : set[str] = set()
_result_queue    : "_queue.Queue[str]" = _queue.Queue()
_executor        = _cf.ThreadPoolExecutor(max_workers=3,
                                          thread_name_prefix="vidi-classify")


def _classify_dir_io(path: str) -> str:
    """Classify *path* by scanning its contents. Safe to call from any thread."""
    try:
        has_img = has_subdir = False
        sniffed = 0
        with os.scandir(path) as it:
            for entry in it:
                nl = entry.name.lower()
                if nl.endswith(".dcm"):
                    return "dicom"
                if entry.is_dir(follow_symlinks=False):
                    has_subdir = True
                    continue
                # Extensionless file → probe for the DICM magic (CD/DVD-style
                # exports); a few probes decide, series dirs are homogeneous.
                if maybe_dicom_name(entry.name) and sniffed < 8:
                    sniffed += 1
                    if has_dicm_magic(entry.path):
                        return "dicom"
                    continue
                if os.path.splitext(nl)[1] in _IMAGE_EXTS:
                    has_img = True
        return "image" if (has_img and not has_subdir) else "dir"
    except OSError:
        return "dir"


def _submit_classify(path: str) -> None:
    """Enqueue *path* for background classification if not already pending."""
    if not path or not os.path.isdir(path):
        return
    with _classify_lock:
        if path in _classifying or path in _dir_type_cache:
            return
        _classifying.add(path)

    def _worker():
        result = _classify_dir_io(path)
        with _classify_lock:
            _dir_type_cache[path] = result
            _classifying.discard(path)
        _result_queue.put(path)

    _executor.submit(_worker)


# ── Smart proxy ────────────────────────────────────────────────────────────────

class _SmartProxy(QSortFilterProxyModel):
    """Hides individual .dcm / image files; makes series leaf-dirs non-expandable.

    hasChildren and canFetchMore are cache-only — they never do I/O.
    Classification runs in the background pool; the tree self-corrects when
    invalidateFilter() is called after results arrive.
    """

    def filterAcceptsRow(self, src_row: int, src_parent) -> bool:
        idx  = self.sourceModel().index(src_row, 0, src_parent)
        path = self.sourceModel().filePath(idx)

        if path.lower().endswith(".dcm"):
            parent_path = os.path.dirname(path)
            return _dir_type_cache.get(parent_path) == "dicom"
        if os.path.isfile(path) and os.path.splitext(path.lower())[1] in _IMAGE_EXTS:
            parent_path = os.path.dirname(path)
            return _dir_type_cache.get(parent_path) == "image"

        rx = self.filterRegExp()
        if rx.isEmpty():
            return True
        name = self.sourceModel().data(idx) or ""
        if rx.indexIn(name) >= 0:
            return True
        return os.path.isdir(path)

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        f = super().flags(index)
        if index.isValid():
            src  = self.mapToSource(index)
            path = self.sourceModel().filePath(src)
            if os.path.isdir(path):
                f |= Qt.ItemIsDragEnabled
        return f

    # ── Drag MIME ─────────────────────────────────────────────────────────
    # Qt calls mimeData() inside its own startDrag() → exec() chain.
    # We build the payload here so there is no second QDrag.exec_() call
    # (which would collide with Qt's active drag and cause the
    # "QDragManager::drag in possibly invalid state" warning).

    def mimeTypes(self):
        return [drag_state.MIME_TYPE]

    def supportedDragActions(self):
        return Qt.CopyAction

    def mimeData(self, indexes):
        paths, seen = [], set()
        for idx in indexes:
            if idx.column() != 0:
                continue
            src  = self.mapToSource(idx)
            path = self.sourceModel().filePath(src)
            if path and path not in seen:
                seen.add(path)
                paths.append(path)
        if not paths:
            return None
        meta = (_make_grouped_from_paths(paths) if len(paths) > 1 else None) \
               or _make_series_meta(paths[0])
        mime = QMimeData()      # the paths: Reports panel; the series: an image panel
        mime.setData(drag_state.PATHS_MIME_TYPE, drag_state.encode_paths(paths))
        if meta is not None:
            drag_state.set_payload(meta)
            mime.setData(drag_state.MIME_TYPE, b"1")
        return mime

    def _is_leaf_dir(self, path: str) -> bool:
        return _dir_type_cache.get(path) in ("dicom", "image")

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        if not parent.isValid():
            return super().hasChildren(parent)
        src  = self.mapToSource(parent)
        path = self.sourceModel().filePath(src)
        return super().hasChildren(parent)

    def canFetchMore(self, parent: QModelIndex) -> bool:
        return super().canFetchMore(parent)


# ── Tree view ─────────────────────────────────────────────────────────────────

class _FileTree(QTreeView):
    """QTreeView that delegates drag entirely to Qt.

    · setDragEnabled(True) activates Qt's built-in delayed-selection logic:
      clicking an already-selected item inside a multi-selection does NOT clear
      the selection until mouse-release (pressedAlreadySelected mechanism).
    · _SmartProxy.mimeData() builds our payload and returns our MIME type so
      ViewCell.dragEnterEvent accepts the drop; the dragged paths ride along
      for the Reports panel.
    · startDrag() override only clears the drag_state payload after exec()
      in case the drag was cancelled without a drop.
    """

    def __init__(self, fs_model: QFileSystemModel, proxy: _SmartProxy, parent=None):
        super().__init__(parent)
        self._fs    = fs_model
        self._proxy = proxy
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setDefaultDropAction(Qt.CopyAction)

    def startDrag(self, supported_actions: Qt.DropActions) -> None:
        super().startDrag(supported_actions)   # builds MIME via mimeData(), runs exec()
        drag_state.clear_payload()             # no-op if drop succeeded; cleans up if cancelled


# ── Main widget ───────────────────────────────────────────────────────────────

class StudyTreeWidget(QWidget):
    """Left-panel VS Code-style filesystem browser with background classification."""

    series_selected = pyqtSignal(object)   # SeriesMeta | GroupedSeriesMeta
    root_changed    = pyqtSignal(str)
    mask_table_created = pyqtSignal(str)   # a mask table the user wants opened as a workspace

    def __init__(self, parent=None):
        super().__init__(parent)
        self._data_root = DATA_ROOT

        # ── Filesystem model ───────────────────────────────────────────────
        self._fs = QFileSystemModel()
        self._fs.setRootPath(self._data_root)
        self._fs.setFilter(QDir.AllDirs | QDir.Files | QDir.NoDotAndDotDot)

        self._proxy = _SmartProxy(self)
        self._proxy.setSourceModel(self._fs)
        self._proxy.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self._proxy.setFilterKeyColumn(0)

        # ── Tree view ──────────────────────────────────────────────────────
        self._tree = _FileTree(self._fs, self._proxy, self)
        self._tree.setModel(self._proxy)
        self._set_root(self._data_root)
        for col in range(1, self._fs.columnCount()):
            self._tree.hideColumn(col)
        self._tree.setHeaderHidden(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setAnimated(False)
        self._tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self._tree.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._tree.doubleClicked.connect(self._on_double_clicked)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._show_context_menu)

        # ── Background classification refresh ──────────────────────────────
        # QFileSystemModel emits directoryLoaded when it fetches a dir's
        # children.  We submit background classification for those children so
        # expand-triangles disappear without blocking the UI thread.
        self._fs.directoryLoaded.connect(self._on_dir_loaded)

        self._classify_timer = QTimer(self)
        self._classify_timer.setInterval(80)
        self._classify_timer.timeout.connect(self._drain_classify_results)
        self._classify_timer.start()

        # ── Controls ───────────────────────────────────────────────────────
        self._dir_btn = QPushButton("📁  Change directory")
        self._dir_btn.setStyleSheet(
            "color:#6c7086; font-size:11px; text-align:left;"
            "background:transparent; border:none; padding:2px 4px;"
        )
        self._dir_btn.setToolTip(self._data_root)
        self._dir_btn.clicked.connect(self._pick_directory)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Filter…")
        self._search.textChanged.connect(
            lambda t: self._proxy.setFilterFixedString(t.strip())
        )

        # ── Embedded TC panel ──────────────────────────────────────────────
        from .time_course_window import TimeCourseWindow
        self._tc_panel = TimeCourseWindow(parent=self, embedded=True)
        self._tc_panel.setVisible(False)
        self._tc_panel.setMinimumHeight(300)

        self._splitter = QSplitter(Qt.Vertical)
        self._splitter.addWidget(self._tree)
        self._splitter.addWidget(self._tc_panel)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setChildrenCollapsible(True)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self._dir_btn)
        lay.addWidget(self._search)
        lay.addWidget(self._splitter, 1)

    @property
    def tc_panel(self):
        return self._tc_panel

    # ── Background classifier callbacks ────────────────────────────────────

    def _on_dir_loaded(self, path: str) -> None:
        """QFileSystemModel just fetched *path*'s children — pre-classify them."""
        src_idx = self._fs.index(path)
        n = self._fs.rowCount(src_idx)
        for row in range(n):
            child = self._fs.index(row, 0, src_idx)
            if self._fs.isDir(child):
                _submit_classify(self._fs.filePath(child))

    def _drain_classify_results(self) -> None:
        """Drain result queue; call invalidateFilter if anything changed."""
        changed = False
        while not _result_queue.empty():
            try:
                _result_queue.get_nowait()
                changed = True
            except _queue.Empty:
                break
        if changed:
            self._proxy.invalidateFilter()

    # ── Internal helpers ───────────────────────────────────────────────────

    def _set_root(self, path: str) -> None:
        src_idx = self._fs.index(path)
        self._tree.setRootIndex(self._proxy.mapFromSource(src_idx))

    def _path_from_proxy(self, proxy_idx) -> str:
        return self._fs.filePath(self._proxy.mapToSource(proxy_idx))

    # ── Compatibility (called by MainWindow after load) ────────────────────

    def update_series_type(self, series_path: str, stype: SeriesType) -> None:
        pass   # QFileSystemModel manages its own display

    # ── Directory picker ───────────────────────────────────────────────────

    def _pick_directory(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, "Select root directory", self._data_root
        )
        if not path:
            return

        # If the selected dir is itself a DICOM/image series, navigate to the
        # parent so the tree isn't empty, and auto-load the series.
        meta = _make_series_meta(path)
        if meta is not None:
            parent = os.path.dirname(path)
            self._data_root = parent
            self._dir_btn.setToolTip(parent)
            self._fs.setRootPath(parent)
            self._set_root(parent)
            self.root_changed.emit(parent)
            self.series_selected.emit(meta)
            return

        if path != self._data_root:
            self._data_root = path
            self._dir_btn.setToolTip(path)
            self._fs.setRootPath(path)
            self._set_root(path)
            self.root_changed.emit(path)

    # ── Double-click to load ───────────────────────────────────────────────

    def _on_double_clicked(self, proxy_idx) -> None:
        path = self._path_from_proxy(proxy_idx)
        meta = _make_series_meta(path)
        if meta is not None:
            self.series_selected.emit(meta)

    # ── Context menu ───────────────────────────────────────────────────────

    def _show_context_menu(self, pos: QPoint) -> None:
        proxy_idx = self._tree.indexAt(pos)
        if not proxy_idx.isValid():
            return
        path = self._path_from_proxy(proxy_idx)

        menu     = QMenu(self)
        act_load = menu.addAction("Load")
        pair     = self._mask_table_dirs(path)
        act_table = menu.addAction("Create mask table…") if pair else None
        menu.addSeparator()
        act_copy = menu.addAction("Copy to…")
        act_move = menu.addAction("Move to…")
        menu.addSeparator()
        act_del  = menu.addAction("Delete")

        action = menu.exec_(self._tree.viewport().mapToGlobal(pos))
        if action is None:
            return
        if action == act_load:
            meta = _make_series_meta(path)
            if meta:
                self.series_selected.emit(meta)
        elif action == act_table:
            self._op_mask_table(*pair)
        elif action == act_del:
            self._op_delete(path)
        elif action == act_move:
            self._op_move(path)
        elif action == act_copy:
            self._op_copy(path)

    # ── Mask table for two folders ─────────────────────────────────────────

    def _mask_table_dirs(self, clicked: str) -> "tuple[str, str] | None":
        """The two selected folders, when exactly two folders are selected
        and the right-click was on one of them — else None."""
        sel = [self._path_from_proxy(i) for i in self._tree.selectionModel().selectedRows(0)]
        if len(sel) == 2 and clicked in sel and all(os.path.isdir(p) for p in sel):
            return sel[0], sel[1]
        return None

    def _op_mask_table(self, a: str, b: str) -> None:
        """Pair the images of one folder with the masks of the other by file
        name and write the pairs as a table (mask_pairs.py) the Workspace
        opens as a list."""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            mask_dir = mask_folder_of(a, b)
        finally:
            QApplication.restoreOverrideCursor()
        if mask_dir is None:                    # both hold masks, or neither: ask
            box = QMessageBox(self)
            box.setWindowTitle("Create mask table")
            box.setText("Which of the two folders holds the masks?\n"
                        "(The other one is taken for the images.)")
            btn_a = box.addButton(os.path.basename(a), QMessageBox.AcceptRole)
            btn_b = box.addButton(os.path.basename(b), QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec_()
            if box.clickedButton() not in (btn_a, btn_b):
                return
            mask_dir = a if box.clickedButton() is btn_a else b
        image_dir = b if mask_dir == a else a

        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            pairing = pair_folders(image_dir, mask_dir)
        finally:
            QApplication.restoreOverrideCursor()
        if not pairing.n_pairs:
            QMessageBox.information(
                self, "Create mask table",
                f"No image in\n{image_dir}\nhas a mask in\n{mask_dir}\nby its file name — "
                f"no table written.\n\nFound: {pairing.summary()}.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save mask table", os.path.join(mask_dir, TABLE_NAME), "CSV table (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"
        try:
            write_table(path, pairing)
        except OSError as exc:
            QMessageBox.critical(self, "Mask table not written", str(exc))
            return
        box = QMessageBox(self)
        box.setWindowTitle("Mask table written")
        box.setText(f"{path}\n\n{pairing.summary()}.\n\n"
                    "Open it in the Workspace (Open list…, or drag the table onto that button) "
                    "to step through the images with their masks.")
        open_btn = box.addButton("Open in Workspace", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec_()
        if box.clickedButton() is open_btn:
            self.mask_table_created.emit(path)

    def _op_delete(self, path: str) -> None:
        reply = QMessageBox.question(
            self, "Confirm Delete",
            f"Permanently delete:\n{path}\n\nThis cannot be undone.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        except Exception as exc:
            QMessageBox.critical(self, "Delete Failed", str(exc))

    def _op_move(self, path: str) -> None:
        dest = QFileDialog.getExistingDirectory(
            self, "Move to…", os.path.dirname(path)
        )
        if not dest:
            return
        try:
            shutil.move(path, dest)
        except Exception as exc:
            QMessageBox.critical(self, "Move Failed", str(exc))

    def _op_copy(self, path: str) -> None:
        dest = QFileDialog.getExistingDirectory(
            self, "Copy to…", os.path.dirname(path)
        )
        if not dest:
            return
        try:
            name   = os.path.basename(path)
            target = os.path.join(dest, name)
            shutil.copytree(path, target) if os.path.isdir(path) else shutil.copy2(path, target)
        except Exception as exc:
            QMessageBox.critical(self, "Copy Failed", str(exc))
