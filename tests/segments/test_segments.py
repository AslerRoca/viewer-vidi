"""Masks over images: reading (.seg.nrrd, NIfTI, pictures), drawing, the drop on a panel,
the mask table for two folders and the workspace list with a mask column (offscreen Qt).

Everything is built in a temp dir from made-up shapes — no film and no real mask is used."""
import os, sys, csv, gzip, time, shutil, tempfile, types, importlib.util
os.environ["QT_QPA_PLATFORM"] = "offscreen"
SP = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.dirname(os.path.dirname(SP))

pkg = types.ModuleType("viewer_vidi"); pkg.__path__ = [SRC]; pkg.__package__ = "viewer_vidi"
pkg.__file__ = os.path.join(SRC, "__init__.py"); sys.modules["viewer_vidi"] = pkg
spec = importlib.util.spec_from_file_location("viewer_vidi", pkg.__file__); spec.loader.exec_module(pkg)

import numpy as np
import nibabel as nib
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
from PIL import Image

from viewer_vidi import segmentation as S, mask_pairs as MP, workspace as W

results = []
def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info else ""))

# ── Fixtures: a made-up film (300 rows × 240 columns) and its labels ─────────
H, WID = 300, 240
yy, xx = np.mgrid[0:H, 0:WID]
def ellipse(cy, cx, ry, rx): return ((yy - cy) / ry) ** 2 + ((xx - cx) / rx) ** 2 <= 1.0
TRUTH = {                                   # (rows, columns), as the film's pixel array
    "Lung (right)": ellipse(140, 65, 80, 35),        # the patient's right is the image's left
    "Lung (left)":  ellipse(140, 175, 80, 35),
    "Heart":        ellipse(195, 135, 45, 40),       # overlaps the left lung
    "Finding":      ellipse(120, 65, 20, 15),        # lies inside the right lung
    "Tube":         (xx >= 118) & (xx <= 120) & (yy >= 10) & (yy <= 200),
    "Empty":        np.zeros((H, WID), bool),
}
NAMES = list(TRUTH)
COLORS = [(51, 191, 242), (38, 217, 128), (230, 51, 64), (217, 115, 38), (255, 128, 77), (191, 191, 191)]
# name → (layer, value): labels that overlap cannot share a layer
PLACE = {"Lung (right)": (0, 1), "Lung (left)": (0, 2), "Tube": (2, 3),
         "Heart": (1, 1), "Finding": (2, 2), "Empty": (0, 9)}

def write_film(path, photometric="MONOCHROME2", seed=0):
    rng = np.random.default_rng(seed)
    px = (1800 + 600 * np.sin(xx / 17.0) * np.cos(yy / 23.0) + rng.normal(0, 60, (H, WID))).clip(0, 4095).astype(np.uint16)
    meta = FileMetaDataset(); meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1"
    meta.MediaStorageSOPInstanceUID = generate_uid(); meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(path, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID, ds.SOPInstanceUID = meta.MediaStorageSOPClassUID, meta.MediaStorageSOPInstanceUID
    ds.Modality, ds.PatientName, ds.PatientID = "CR", "MADE^UP", "made-up"
    ds.Rows, ds.Columns, ds.SamplesPerPixel, ds.PhotometricInterpretation = H, WID, 1, photometric
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 12, 11, 0
    ds.WindowCenter, ds.WindowWidth = 1800, 2400
    ds.PixelData = px.tobytes()
    try: ds.save_as(path, enforce_file_format=True)
    except TypeError: ds.save_as(path, write_like_original=False)

def write_seg_nrrd(path, truth=TRUTH, place=PLACE, crop=None, empty=False, old_format=False):
    """A 3D Slicer .seg.nrrd: layers stored (layer, x, y, 1), Fortran order, gzip."""
    names = list(truth)
    n_layers = (len(names) if old_format else max(l for l, _ in place.values()) + 1)
    vol = np.zeros((n_layers, WID, H, 1), np.uint8)                 # (layer, x, y, z)
    for i, n in enumerate(names):
        layer, value = (i, 1) if old_format else place[n]
        vol[layer, :, :, 0][truth[n].T] = value
    ox = oy = 0
    if crop:                                    # stored cut down to x0:x1, y0:y1
        x0, x1, y0, y1 = crop; vol = vol[:, x0:x1, y0:y1, :]; ox, oy = x0, y0
    if empty: vol = np.zeros((1, 1, 1), np.uint8)
    hdr = ["NRRD0004", "# made-up segmentation", "type: unsigned char"]
    if empty:
        hdr += ["dimension: 3", "space: left-posterior-superior", "sizes: 1 1 1",
                "space directions: (-1,0,0) (0,-1,0) (0,0,1)", "kinds: domain domain domain"]
    else:
        hdr += ["dimension: 4", "space: left-posterior-superior", f"sizes: {' '.join(map(str, vol.shape))}",
                "space directions: none (0.2,0,0) (0,0.2,0) (0,0,1)", "kinds: list domain domain domain"]
    hdr += ["encoding: gzip", "space origin: (0,0,0)", f"Segmentation_ReferenceImageExtentOffset:={ox} {oy} 0"]
    for i, n in enumerate(names):
        r, g, b = COLORS[i]
        hdr += [f"Segment{i}_Color:={r / 255:.6f} {g / 255:.6f} {b / 255:.6f}", f"Segment{i}_ID:=Segment_{i + 1}", f"Segment{i}_Name:={n}"]
        if not old_format:
            hdr += [f"Segment{i}_LabelValue:={place[n][1]}", f"Segment{i}_Layer:={0 if empty else place[n][0]}"]
    with open(path, "wb") as f:
        f.write(("\n".join(hdr) + "\n\n").encode("utf-8")); f.write(gzip.compress(vol.tobytes(order="F")))

def write_label_nifti(path, truth=TRUTH):
    arr = np.zeros((WID, H, 1, len(truth)), np.uint8)               # (x, y, 1, label)
    for k, n in enumerate(truth): arr[:, :, 0, k] = truth[n].T
    nib.save(nib.Nifti1Image(arr, np.diag([-0.2, -0.2, 1.0, 1.0])), path)

tmp = tempfile.mkdtemp(prefix="vidi_seg_")
films, masks = os.path.join(tmp, "dicom"), os.path.join(tmp, "delivery", "dicom_seg")
os.makedirs(films); os.makedirs(masks)
for k in range(1, 7): write_film(os.path.join(films, f"SEG{k:04d}.dcm"), "MONOCHROME1" if k == 2 else "MONOCHROME2", seed=k)
for k in range(1, 5):
    write_seg_nrrd(os.path.join(masks, f"Segmentation_SEG{k:04d}.seg.nrrd"), empty=(k == 4))
    if k != 3: write_label_nifti(os.path.join(masks, f"Segmentation-label_SEG{k:04d}.nii.gz"))
shutil.copy(os.path.join(masks, "Segmentation-label_SEG0001.nii.gz"), os.path.join(masks, "Segmentation-label_SEG0001 2.nii.gz"))
write_seg_nrrd(os.path.join(masks, "Segmentation_SEG0099.seg.nrrd"))                     # no film for it
os.makedirs(os.path.join(tmp, "delivery", "__MACOSX")); open(os.path.join(tmp, "delivery", "__MACOSX", "._x.seg.nrrd"), "wb").write(b"junk")
F1, N1, L1 = (os.path.join(films, "SEG0001.dcm"), os.path.join(masks, "Segmentation_SEG0001.seg.nrrd"),
              os.path.join(masks, "Segmentation-label_SEG0001.nii.gz"))

# ── 1. segmentation.py: reading ──────────────────────────────────────────────
seg = S.read_segmentation(N1, (H, WID))
check(".seg.nrrd: names and colours come from the header, in its order", seg.names == NAMES and seg.colors == COLORS, f"{seg.names} {seg.colors}")
check(".seg.nrrd: every label lies where it was drawn (rows × columns, nothing flipped)",
      seg.layers.shape == (6, H, WID) and all(np.array_equal(seg.layers[k], TRUTH[n]) for k, n in enumerate(NAMES)))
check("overlapping labels are both kept", (seg.layers[NAMES.index("Heart")] & seg.layers[NAMES.index("Lung (left)")]).sum() > 100
      and (seg.layers[NAMES.index("Finding")] & seg.layers[NAMES.index("Lung (right)")]).sum() == TRUTH["Finding"].sum())
check("present(): the label that marks nothing is told apart", seg.present() == [True, True, True, True, True, False])
nii = S.read_segmentation(L1, (H, WID))
check("label NIfTI (x, y, 1, K): the same layers as the .seg.nrrd", np.array_equal(nii.layers, seg.layers))
check("label NIfTI: names and colours taken from the .seg.nrrd of the same name", nii.names == NAMES and nii.colors == COLORS, str(nii.names))
lone = os.path.join(tmp, "lone_labels.nii.gz"); write_label_nifti(lone)
check("label NIfTI with no .seg.nrrd beside it: 'Label n'", S.read_segmentation(lone).names == [f"Label {i}" for i in range(1, 7)])
crop = os.path.join(tmp, "cropped.seg.nrrd"); write_seg_nrrd(crop, crop=(20, 215, 8, 245))
check(".seg.nrrd stored cut down to its extent is put back at its offset", np.array_equal(S.read_segmentation(crop, (H, WID)).layers, seg.layers))
empty = S.read_segmentation(os.path.join(masks, "Segmentation_SEG0004.seg.nrrd"), (H, WID))
check("an empty 1×1×1 segmentation reads as labels that mark nothing", empty.names == NAMES and empty.layers.shape == (6, H, WID) and not empty.layers.any())
old = os.path.join(tmp, "old.seg.nrrd"); write_seg_nrrd(old, old_format=True)
check(".seg.nrrd without layer / value keys (one layer per segment)", np.array_equal(S.read_segmentation(old, (H, WID)).layers, seg.layers))
lab = np.zeros((H, WID), np.uint8); lab[TRUTH["Lung (right)"]] = 1; lab[TRUTH["Lung (left)"]] = 2; lab[TRUTH["Tube"]] = 7
lm = os.path.join(tmp, "labelmap.nii.gz"); nib.save(nib.Nifti1Image(lab.T.copy(), np.eye(4)), lm)
r = S.read_segmentation(lm, (H, WID))
check("NIfTI picture of label numbers: one layer per number", r.names == ["Label 1", "Label 2", "Label 7"] and np.array_equal(r.layers[2], TRUTH["Tube"]))
png = os.path.join(tmp, "SEG0001_mask.png"); Image.fromarray((TRUTH["Heart"] * 255).astype(np.uint8)).save(png)
r = S.read_segmentation(png, (H, WID))
check("the viewer's own mask PNG (0 / 255): one label 'Mask'", r.names == ["Mask"] and np.array_equal(r.layers[0], TRUTH["Heart"]))

def raises(kind, *a, **k):
    try: S.read_segmentation(*a, **k)
    except kind as e: return str(e) or "raised"
    except Exception as e: return ""
    return ""
check("a mask of another size is refused, with both sizes named", "240 × 300" in raises(S.MaskError, N1, (H, WID + 10)) and "250 × 300" in raises(S.MaskError, N1, (H, WID + 10)), raises(S.MaskError, N1, (H, WID + 10)))
check("a label NIfTI of another size is refused", raises(S.MaskError, L1, (H + 1, WID)) != "")
photo = os.path.join(tmp, "photo.nii.gz"); rng = np.random.default_rng(5)
nib.save(nib.Nifti1Image(rng.integers(0, 4000, (WID, H), dtype=np.int16), np.eye(4)), photo)
check("an image of whole numbers is not taken for a mask (NotAMask)", raises(S.NotAMask, photo, (H, WID)) != "")
grey = os.path.join(tmp, "grey.png"); Image.fromarray(rng.integers(0, 256, (H, WID), dtype=np.uint8)).save(grey)
check("a grey picture is not taken for a mask", raises(S.NotAMask, grey, (H, WID)) != "")
vol = os.path.join(tmp, "volume.nii.gz"); nib.save(nib.Nifti1Image(np.zeros((WID, H, 5), np.uint8), np.eye(4)), vol)
check("a mask with several slices is refused", "single 2-D image" in raises(S.MaskError, vol))
junk = os.path.join(tmp, "junk.seg.nrrd"); open(junk, "wb").write(b"NRRD0004\ntype: unsigned char\nsizes: 4 4 1\nencoding: gzip\n\nnot gzip at all")
check("a damaged file gives a MaskError, not a crash", raises(S.MaskError, junk) != "")

check("mask_candidate: .seg.nrrd, label NIfTI and mask PNG of the film's size", S.mask_candidate(N1, (H, WID)) and S.mask_candidate(L1, (H, WID)) and S.mask_candidate(png, (H, WID)))
check("mask_candidate: not a film, not a float image, not another size",
      not S.mask_candidate(F1, (H, WID)) and not S.mask_candidate(L1, (H, WID + 1)) and not S.mask_candidate(vol, None))
check("is_mask_file reads the file: a labels file yes, an image of whole numbers no", S.is_mask_file(L1) and not S.is_mask_file(photo) and not S.is_mask_file(F1))

# ── 2. segmentation.py: drawing ──────────────────────────────────────────────
rgba = seg.render()
only_lung = (200, 65)           # (row, column): right lung, outside the finding and off the outline
check("render(): RGBA of the film's size, nothing where no label is", rgba.shape == (H, WID, 4) and rgba.dtype == np.uint8 and rgba[5, 5].tolist() == [0, 0, 0, 0])
a = 0.4; want = [round(c * a) for c in COLORS[0]] + [round(255 * a)]
check("a filled pixel carries its label's colour times the opacity (premultiplied)", np.abs(rgba[only_lung].astype(int) - want).max() <= 1, f"{rgba[only_lung].tolist()} vs {want}")
both = (140, 65)                # lung and finding: two fills on top of each other
check("where two labels overlap the fill is stronger than one alone", rgba[both][3] > rgba[only_lung][3] + 20, f"{rgba[both][3]} vs {rgba[only_lung][3]}")
edge = (140, 30)                # leftmost column of the right lung
check("the outline is drawn in the full colour", rgba[edge].tolist() == list(COLORS[0]) + [255], str(rgba[edge].tolist()))
tube = (100, 119)
check("a thin label (3 px) is all outline, so it stays visible", rgba[tube].tolist() == list(COLORS[4]) + [255], str(rgba[tube].tolist()))
out = seg.render(outline_only=True)
check("outline only: the inside is clear, the outline is there", out[only_lung][3] == 0 and out[edge][3] == 255)
hid = seg.render(visible=[False, True, True, True, True, True])
check("a label that is not ticked is not drawn", hid[only_lung][3] == 0 and hid[edge][3] == 0 and hid[140, 175][3] > 0)
check("names_at(): the labels under a pixel; none outside the film", seg.names_at(65, 140) == ["Lung (right)", "Finding"] and seg.names_at(5, 5) == [] and seg.names_at(-3, 999) == []
      and seg.names_at(65, 140, [False] + [True] * 5) == ["Finding"], str(seg.names_at(65, 140)))
fl = seg.flipped(True, False)
check("flipped(): the mask follows an image the viewer shows upside down", np.array_equal(fl.layers[0], TRUTH["Lung (right)"][::-1]) and seg.flipped(False, False) is seg)

# ── 3. mask_pairs.py: which folder, pairing, the table ───────────────────────
check("the mask folder is told from the files, whichever is named first", MP.mask_folder_of(films, masks) == masks and MP.mask_folder_of(masks, films) == masks)
check("two folders without masks: no guess", MP.mask_folder_of(films, films) is None)
p = MP.pair_folders(films, masks)
by = {os.path.basename(r.image) if r.image else "": r for r in p.rows}
check("images and masks are paired by file name", p.n_pairs == 4 and all(by[f"SEG{k:04d}.dcm"].mask.endswith(f"Segmentation_SEG{k:04d}.seg.nrrd") for k in range(1, 5)), p.summary())
check("of two formats the .seg.nrrd is named; that is not 'several masks'", by["SEG0002.dcm"].status == MP.OK and by["SEG0002.dcm"].note == "")
check("a second file of the same format is reported", by["SEG0001.dcm"].status == MP.SEVERAL and "Segmentation-label_SEG0001 2.nii.gz" in by["SEG0001.dcm"].note, by["SEG0001.dcm"].note)
check("images without a mask and a mask without an image get their own rows",
      by["SEG0005.dcm"].status == MP.NO_MASK and by["SEG0006.dcm"].status == MP.NO_MASK and p.count(MP.NO_IMAGE) == 1
      and [r for r in p.rows if r.status == MP.NO_IMAGE][0].mask.endswith("SEG0099.seg.nrrd"), p.summary())
check("paired rows come first; archive leftovers (__MACOSX) are not read", [r.status for r in p.rows[:4]].count(MP.NO_MASK) == 0 and not any("__MACOSX" in r.mask for r in p.rows))
near = os.path.join(tmp, "near"); os.makedirs(near)
for n in ("SEG001.dcm", "SEG0010.dcm", "case_7_cxr.dcm"): write_film(os.path.join(near, n))
near_m = os.path.join(tmp, "near_m"); os.makedirs(near_m)
write_seg_nrrd(os.path.join(near_m, "Segmentation_SEG0010.seg.nrrd")); Image.fromarray((TRUTH["Heart"] * 255).astype(np.uint8)).save(os.path.join(near_m, "case_7.png"))
q = {os.path.basename(r.image): r for r in MP.pair_folders(near, near_m).rows if r.image}
check("SEG001 is not found inside SEG0010; a mask name inside the image name pairs too",
      q["SEG001.dcm"].status == MP.NO_MASK and q["SEG0010.dcm"].status == MP.OK and q["case_7_cxr.dcm"].mask.endswith("case_7.png"), str({k: v.status for k, v in q.items()}))
table = os.path.join(masks, MP.TABLE_NAME); MP.write_table(table, p)
rows = list(csv.DictReader(open(table, encoding="utf-8")))
check("the table: image, mask, status, note; paths relative to the table", list(rows[0]) == ["image", "mask", "status", "note"] and len(rows) == 7
      and rows[0]["mask"] == "Segmentation_SEG0001.seg.nrrd" and rows[0]["image"] == os.path.join("..", "..", "dicom", "SEG0001.dcm"), str(rows[0]))
back = W.parse_list_rows(table)
check("the workspace reads the table: 6 images, 4 of them with their mask", len(back) == 6 and back[0] == (F1, N1) and [bool(m) for _, m in back] == [True] * 4 + [False] * 2, str(back[0]))
check("parse_list_file still gives the image paths alone", W.parse_list_file(table) == [i for i, _ in back])
plain = os.path.join(tmp, "plain.txt"); open(plain, "w").write(F1 + "\n")
check("a list without a mask column has no masks", W.parse_list_rows(plain) == [(F1, "")])
ws = W.build_workspace(masks, "list", [i for i, _ in back], list_file=table, masks=dict(back))
check("workspace items carry their mask", [bool(it.mask) for it in ws.items] == [True] * 4 + [False] * 2 and ws.items[0].mask == N1 and ws.n_masks == 4)

# ── 4. the viewer: a mask on a panel, the Segments dock ──────────────────────
from PyQt5.QtCore import Qt, QMimeData, QPoint, QPointF
from PyQt5.QtGui import QDropEvent, QDragEnterEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog, QMessageBox
app = QApplication(sys.argv)
from viewer_vidi import drag_state
from viewer_vidi.main_window import MainWindow
from viewer_vidi.tree_panel import _make_series_meta
win = MainWindow(); win.resize(1400, 900); win.show(); app.processEvents()
cell = win._quad.active_cell(); canvas = cell.canvas(); sdock = win._seg_dock
messages = []; cell.message.connect(messages.append)

def wait_loaded(path, c=None, timeout=15.0):
    c = c or cell; t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents(); sd = c.series_data()
        if sd is not None and c.canvas().displayed_pixels() is not None and not c.is_loading() and os.path.realpath(sd.meta.series_dir) == os.path.realpath(path):
            app.processEvents(); return True
        time.sleep(0.02)
    return False
def load(path, c=None):
    (c or cell).load_meta(_make_series_meta(path)); return wait_loaded(path, c)
def pixel(c, x, y):
    """Colour on screen at image pixel (x, y) of panel *c*."""
    cv = c.canvas(); app.processEvents(); sx, sy = cv._screen_coords(x, y)
    col = cv.grab().toImage().pixelColor(sx + 1, sy + 1); return col.red(), col.green(), col.blue()
def is_grey(rgb): return max(rgb) - min(rgb) <= 2
def drop(c, path, shift=False):
    """A drag of one file from the study list, dropped on panel *c*."""
    mime = QMimeData(); mime.setData(drag_state.PATHS_MIME_TYPE, drag_state.encode_paths([path]))
    meta = _make_series_meta(path)
    if meta is not None: drag_state.set_payload(meta); mime.setData(drag_state.MIME_TYPE, b"1")
    mods = Qt.ShiftModifier if shift else Qt.NoModifier
    enter = QDragEnterEvent(QPoint(40, 40), Qt.CopyAction, mime, Qt.LeftButton, mods); c.dragEnterEvent(enter)
    if not enter.isAccepted(): drag_state.clear_payload(); return False
    c.dropEvent(QDropEvent(QPointF(40, 40), Qt.CopyAction, mime, Qt.LeftButton, mods)); app.processEvents(); return True

check("the film loads", load(F1) and cell.mask_target() == (H, WID))
bare = pixel(cell, 65, 200)
check("no mask yet: the dock is hidden and the film is grey", not sdock.isVisible() and is_grey(bare) and cell.segmentation() is None)
check("attach_mask shows the mask", cell.attach_mask(N1) == "" and cell.segmentation() is not None and canvas.has_seg_overlay())
tinted = pixel(cell, 65, 200)
check("the lung is tinted in its colour on screen", not is_grey(tinted) and tinted[2] > tinted[0], f"{bare} → {tinted}")
check("the Segments dock comes up with the labels, the empty one grey", sdock.isVisible() and win._seg_btn.isChecked() and sdock._list.count() == 6
      and [sdock._list.item(i).text() for i in range(6)] == NAMES and "Marks nothing" in sdock._list.item(5).toolTip() and "5 of 6" in sdock._file_lbl.text(), sdock._file_lbl.text())
QTest.keyClick(canvas, Qt.Key_M); app.processEvents()
check("M switches the masks off (the film is as before) and the dock follows", pixel(cell, 65, 200) == bare and not sdock._show_chk.isChecked() and not canvas.has_seg_overlay())
QTest.keyClick(canvas, Qt.Key_M); app.processEvents()
check("M again switches them on", pixel(cell, 65, 200) == tinted and sdock._show_chk.isChecked())
win._tree._search.setFocus(); QTest.keyClick(win._tree._search, Qt.Key_M); app.processEvents()
check("typing an m into a text field types it and leaves the masks on", win._tree._search.text() == "m" and cell.seg_display()[0])
win._tree._search.clear(); win._dock._next_btn.setFocus(); QTest.keyClick(win._dock._next_btn, Qt.Key_M); app.processEvents()
check("M works from anywhere else in the window (here: a button has the keyboard)", not cell.seg_display()[0])
QTest.keyClick(win._dock._next_btn, Qt.Key_M); app.processEvents()
sdock._list.item(0).setCheckState(Qt.Unchecked); app.processEvents()
check("unticking a label takes it off the image, the others stay", pixel(cell, 65, 200) == bare and not is_grey(pixel(cell, 175, 100)) and cell.seg_display()[1] == [False, True, True, True, True, True])
sdock._solo(sdock._list.item(2)); app.processEvents()
check("double-click: that label alone", cell.seg_display()[1] == [False, False, True, False, False, False] and is_grey(pixel(cell, 175, 80)) and not is_grey(pixel(cell, 135, 200)))
sdock._solo(sdock._list.item(2)); app.processEvents()
check("double-click on the lone label: all again", cell.seg_display()[1] == [True] * 6)
sdock._mode_combo.setCurrentIndex(1); app.processEvents()
check("Outline: the inside of the lung is the bare film", pixel(cell, 65, 200) == bare and cell.seg_display()[3] is True)
sdock._mode_combo.setCurrentIndex(0); sdock._opacity.setValue(90); QTest.qWait(120); app.processEvents()
strong = pixel(cell, 65, 200)
check("the opacity slider strengthens the fill", abs(cell.seg_display()[2] - 0.9) < 1e-6 and (strong[2] - strong[0]) > (tinted[2] - tinted[0]), f"{tinted} → {strong}")
sdock._opacity.setValue(40); QTest.qWait(120); app.processEvents()
canvas.pixel_hovered.emit(65, 140, 0.0); app.processEvents()
check("the dock names the labels under the cursor", sdock._hover_lbl.text() == "Under the cursor: Lung (right), Finding", sdock._hover_lbl.text())
canvas.set_wl(1500.0, 900.0); app.processEvents()
check("window / level leaves the mask on", canvas.has_seg_overlay() and not is_grey(pixel(cell, 65, 200)))
check("the mask is no annotation: nothing to save, no brush mask", canvas.mask_pixels() == 0 and canvas.crop_rect() is None)
sdock._remove_btn.click(); app.processEvents()
check("Remove mask takes it off and empties the dock", cell.segmentation() is None and sdock._list.count() == 0 and not sdock._list.isEnabled() and "No mask" in sdock._file_lbl.text())

# ── 5. dropping files on a panel ─────────────────────────────────────────────
check("dropping the .seg.nrrd on the shown film puts the mask over it", drop(cell, N1) and cell.segmentation() is not None and cell.series_data().meta.series_dir == F1
      and "5 of 6" in messages[-1], messages[-1] if messages else "no message")
cell.clear_segmentation()
check("dropping the label NIfTI on the film: a mask, not a new series", drop(cell, L1) and cell.segmentation() is not None and cell.segmentation().names == NAMES and cell.series_data().meta.series_dir == F1)
QTest.keyClick(canvas, Qt.Key_M); app.processEvents(); cell.clear_segmentation()
check("a dropped mask is shown even if the masks were switched off", drop(cell, png) and cell.seg_display()[0] and canvas.has_seg_overlay() and cell.segmentation().names == ["Mask"])
check("Shift + drop reverses the guess: the label NIfTI opens as a series", drop(cell, L1, shift=True) and wait_loaded(L1) and cell.segmentation() is None and cell.mask_target() is None)
n = len(messages)
check("a mask dropped on a panel that shows no 2-D image: a hint, nothing loaded", drop(cell, N1) and cell.segmentation() is None and len(messages) == n + 1 and "load its image" in messages[-1], messages[-1])
check("the film again", load(F1))
check("an image of whole numbers dropped on the film opens as an image", drop(cell, photo) and wait_loaded(photo) and cell.segmentation() is None)
load(F1); n = len(messages)
wrong = os.path.join(tmp, "wrong_size.seg.nrrd"); write_seg_nrrd(wrong, crop=(0, 240, 0, 300)); raw = open(wrong, "rb").read().replace(b"ExtentOffset:=0 0 0", b"ExtentOffset:=50 0 0"); open(wrong, "wb").write(raw)
check("a mask that does not fit is refused with the reason; the film stays", drop(cell, wrong) and cell.segmentation() is None and cell.series_data().meta.series_dir == F1
      and len(messages) == n + 1 and "does not fit" in messages[-1], messages[-1])
small = os.path.join(tmp, "small_mask.png"); Image.fromarray((TRUTH["Heart"][:100, :100] * 255).astype(np.uint8)).save(small)
check("Shift + drop says 'this is a mask': one of another size is refused, the film stays", drop(cell, small, shift=True) and cell.segmentation() is None
      and cell.series_data() is not None and cell.series_data().meta.series_dir == F1 and "not shown as a mask" in messages[-1] and "100 × 100" in messages[-1], messages[-1])
flt = os.path.join(tmp, "float_labels.nii.gz"); nib.save(nib.Nifti1Image(lab.T.astype(np.float32), np.eye(4)), flt)
check("Shift + drop: labels stored as a float image are taken as a mask", drop(cell, flt, shift=True) and cell.segmentation() is not None and cell.segmentation().names == ["Label 1", "Label 2", "Label 7"]
      and cell.series_data().meta.series_dir == F1)
cell.clear_segmentation()
check("without Shift the same file opens as an image, as before", drop(cell, flt) and wait_loaded(flt) and cell.segmentation() is None)
check("the film once more", load(F1))
check("a film dropped on a film replaces it, as before", drop(cell, os.path.join(films, "SEG0003.dcm")) and wait_loaded(os.path.join(films, "SEG0003.dcm")))
check("loading another image takes the old mask off", cell.attach_mask(os.path.join(masks, "Segmentation_SEG0003.seg.nrrd")) == "" and load(F1) and cell.segmentation() is None and not canvas.has_seg_overlay())
other = win._quad.cell_at(1)
check("each panel has its own mask; the dock shows the active panel's", load(F1, other) and other.attach_mask(png) == "" and cell.segmentation() is None
      and sdock._list.count() == 0 and (win._quad._set_active(other) or True) and sdock._list.count() == 1 and (win._quad._set_active(cell) or True) and sdock._list.count() == 0)

# ── 6. the workspace: a list with a mask column ──────────────────────────────
dock = win._dock; win._open_mask_table(table); app.processEvents()
check("opening the table shows the Workspace with 6 items, 4 with a mask", dock.isVisible() and dock._list.count() == 6 and "4 with a mask" in dock._ws_lbl.text(), dock._ws_lbl.text())
check("the first item loads with its mask over it", wait_loaded(F1) and cell.segmentation() is not None and os.path.realpath(cell.segmentation().path) == os.path.realpath(N1) and canvas.has_seg_overlay())
sdock.raise_(); app.processEvents(); lit = (win._ws_btn.isChecked(), win._seg_btn.isChecked()); dock.raise_(); app.processEvents()
check("both docks open: both toolbar buttons stay lit whichever dock is in front", lit == (True, True) and win._ws_btn.isChecked() and win._seg_btn.isChecked() and dock.isVisible())
sdock.refresh(); sdock._list.item(1).setCheckState(Qt.Unchecked); app.processEvents()
dock._step(+1)
F2 = os.path.join(films, "SEG0002.dcm")
win._seg_btn.setChecked(False); app.processEvents()
check("Next: the next film (a MONOCHROME1 one) with its own mask", wait_loaded(F2) and cell.segmentation() is not None and cell.segmentation().path.endswith("Segmentation_SEG0002.seg.nrrd"))
check("a Segments dock the user has closed stays closed on the next film", not win._seg_btn.isChecked() and sdock.isHidden())
win._seg_btn.setChecked(True); app.processEvents()
check("the ticks of the labels are kept from film to film", cell.seg_display()[1] == [True, False, True, True, True, True] and sdock._list.item(1).checkState() == Qt.Unchecked)
dock._load_index(3)
check("a film whose segmentation is empty: mask on, nothing marked", wait_loaded(os.path.join(films, "SEG0004.dcm")) and cell.segmentation() is not None and "0 of 6" in sdock._file_lbl.text(), sdock._file_lbl.text())
dock._load_index(4)
check("a film without a mask in the table shows none", wait_loaded(os.path.join(films, "SEG0005.dcm")) and cell.segmentation() is None and not canvas.has_seg_overlay())
bad = os.path.join(tmp, "bad_table.csv"); open(bad, "w").write(f"image,mask\n{F1},{wrong}\n")
n = len(messages); dock.open_list_file(bad); app.processEvents()
check("a mask that cannot be shown is named in the status bar; the film is shown", wait_loaded(F1) and cell.segmentation() is None and len(messages) == n + 1
      and "wrong_size.seg.nrrd is not shown as a mask" in messages[-1] and "does not fit" in messages[-1], messages[-1])
dock.open_list_file(plain); app.processEvents()
check("an ordinary list still opens, without masks", wait_loaded(F1) and dock._list.count() == 1 and "with a mask" not in dock._ws_lbl.text() and cell.segmentation() is None)

# ── 7. the study list: right-click on two selected folders ───────────────────
tree = win._tree; tree._fs.setRootPath(tmp); tree._set_root(tmp)
deliv = os.path.join(tmp, "delivery")
def index_of(path, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents(); idx = tree._proxy.mapFromSource(tree._fs.index(path))
        if idx.isValid(): return idx
        time.sleep(0.05)
    return None
from PyQt5.QtCore import QItemSelectionModel
tree._tree.expand(index_of(deliv)); app.processEvents()
def select(*paths):
    """Select rows of the study list. The proxy's indexes do not outlive an event
    (the folders are still being classified), so they are looked up at the moment of use."""
    for q in paths: index_of(q)
    sm = tree._tree.selectionModel(); sm.clearSelection()
    for q in paths: sm.select(tree._proxy.mapFromSource(tree._fs.index(q)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
select(films, masks)
check("two selected folders: the right-click offers the mask table", set(tree._mask_table_dirs(films) or ()) == {films, masks})
QTest.mouseClick(tree._tree.viewport(), Qt.RightButton, Qt.NoModifier, tree._tree.visualRect(tree._proxy.mapFromSource(tree._fs.index(masks))).center())
check("the right-click on one of them keeps both selected", set(tree._mask_table_dirs(masks) or ()) == {films, masks})
select(films)
check("one folder, or a click elsewhere: not offered", tree._mask_table_dirs(films) is None)
target = os.path.join(tmp, "out", "pairs.csv"); os.makedirs(os.path.dirname(target))
shown = []; opened = []
orig_save, orig_exec, orig_clicked = QFileDialog.getSaveFileName, QMessageBox.exec_, QMessageBox.clickedButton
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (shown.append(a[2]) or target[:-4], ""))      # typed without .csv
QMessageBox.exec_ = lambda self: shown.append(self.text()) or 0
QMessageBox.clickedButton = lambda self: next((b for b in self.buttons() if b.text() == "Open in Workspace"), None)
tree.mask_table_created.connect(opened.append)
try:
    tree._op_mask_table(films, masks); app.processEvents()
finally:
    QFileDialog.getSaveFileName, QMessageBox.exec_, QMessageBox.clickedButton = orig_save, orig_exec, orig_clicked
check("the save dialog proposes vidi_masks.csv in the mask folder", shown and shown[0] == os.path.join(masks, MP.TABLE_NAME), str(shown[:1]))
check("the table is written where the user says, the counts are reported", os.path.isfile(target) and "4 image(s) with a mask" in shown[-1] and "2 image(s) without a mask" in shown[-1], shown[-1] if shown else "")
check("'Open in Workspace' opens it: paths resolve from the table's folder", opened == [target] and wait_loaded(F1) and dock._list.count() == 6 and cell.segmentation() is not None)

# ── 8. rows of the Workspace list dragged onto panels: several cases at once ─
def drag_row(row, target):
    """Drag a row of the Workspace list and drop it on panel *target*."""
    mime = dock._list.mimeData([dock._list.item(row)])
    if mime is None: return False
    enter = QDragEnterEvent(QPoint(40, 40), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier); target.dragEnterEvent(enter)
    ok = enter.isAccepted()
    if ok: target.dropEvent(QDropEvent(QPointF(40, 40), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier))
    drag_state.clear_payload(); app.processEvents(); return ok
p2, p3 = win._quad.cell_at(1), win._quad.cell_at(2)
F3, F5 = os.path.join(films, "SEG0003.dcm"), os.path.join(films, "SEG0005.dcm")
check("before: the first panel shows item 1 with its mask", dock._index == 0 and cell.series_data().meta.series_dir == F1 and cell.segmentation() is not None)
check("a row dragged onto another panel shows that case there, with its mask", drag_row(1, p2) and wait_loaded(F2, p2) and p2.segmentation() is not None
      and p2.segmentation().path.endswith("Segmentation_SEG0002.seg.nrrd") and p2.canvas().has_seg_overlay())
check("the first panel keeps its case and its mask", cell.series_data().meta.series_dir == F1 and cell.segmentation() is not None and os.path.realpath(cell.segmentation().path) == os.path.realpath(N1))
check("the row stays in the list and the workspace's current item is the same", dock._list.count() == 6 and dock._index == 0 and drag_state.get_payload() is None)
check("a row without a mask shows the bare film", drag_row(4, p3) and wait_loaded(F5, p3) and p3.segmentation() is None and not p3.canvas().has_seg_overlay())
check("three cases are on screen at the same time", [c.series_data().meta.series_dir for c in (cell, p2, p3)] == [F1, F2, F5])
check("the Segments dock shows the labels of the panel that was dropped on last, then of the one clicked", win._quad.active_cell() is p3 and sdock._list.count() == 0
      and (win._quad._set_active(p2) or True) and sdock._list.count() == 6 and "SEG0002" in sdock._file_lbl.text())
check("dropping another row on a panel replaces its case and its mask", drag_row(2, p2) and wait_loaded(F3, p2) and p2.segmentation() is not None and p2.segmentation().path.endswith("Segmentation_SEG0003.seg.nrrd"))
n = len(messages); p2.message.connect(messages.append); dock.open_list_file(bad); app.processEvents(); wait_loaded(F1)
check("a dragged row whose mask cannot be shown: the film, and the reason in the status bar", drag_row(0, p2) and wait_loaded(F1, p2) and p2.segmentation() is None and "does not fit" in messages[-1], messages[-1])
win._quad._set_active(cell); app.processEvents()

# ── 9. the two docks side by side (a wide screen): closing one gives its width back
def settle(ms=200): QTest.qWait(ms); app.processEvents()
win.resize(1900, 1000); win.removeDockWidget(sdock); win.addDockWidget(Qt.RightDockWidgetArea, sdock)
win.splitDockWidget(sdock, dock, Qt.Horizontal); sdock.show(); dock.show(); settle()
check("(laid out as on a wide screen) the docks stand side by side", win._docks_side_by_side(), f"{dock.geometry()} {sdock.geometry()}")
w_ws, w_seg, w_img = dock.width(), sdock.width(), win._quad.width()
win._seg_btn.setChecked(False); settle()
check("closing Segments: Workspace keeps its width, the images get the rest", abs(dock.width() - w_ws) <= 2 and win._quad.width() >= w_img + w_seg - 12, f"workspace {w_ws} → {dock.width()}, images {w_img} → {win._quad.width()}")
win._seg_btn.setChecked(True); settle()
check("reopening Segments: both docks and the images as before", abs(dock.width() - w_ws) <= 2 and abs(sdock.width() - w_seg) <= 2 and abs(win._quad.width() - w_img) <= 4,
      f"workspace {dock.width()}, segments {w_seg} → {sdock.width()}, images {win._quad.width()}")
dock.close(); settle()                                # the dock's own close button
check("closing Workspace with its own button: Segments keeps its width", abs(sdock.width() - w_seg) <= 2 and not win._ws_btn.isChecked() and win._quad.width() >= w_img + w_ws - 12,
      f"segments {w_seg} → {sdock.width()}, images {w_img} → {win._quad.width()}")
win._ws_btn.setChecked(True); settle()
check("reopening Workspace: both docks and the images as before", abs(dock.width() - w_ws) <= 2 and abs(sdock.width() - w_seg) <= 2 and abs(win._quad.width() - w_img) <= 4,
      f"workspace {w_ws} → {dock.width()}, segments {sdock.width()}, images {win._quad.width()}")
win._seg_btn.setChecked(False); win._ws_btn.setChecked(False); settle(); win._ws_btn.setChecked(True); settle(); win._seg_btn.setChecked(True); settle()
check("both closed, then both opened again: the same widths", abs(dock.width() - w_ws) <= 2 and abs(sdock.width() - w_seg) <= 2, f"workspace {dock.width()}, segments {sdock.width()}")

win.close(); app.processEvents(); shutil.rmtree(tmp, ignore_errors=True)
n_fail = sum(1 for _, ok in results if not ok)
print(f"\n{len(results) - n_fail}/{len(results)} checks passed")
sys.exit(1 if n_fail else 0)
