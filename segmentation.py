"""Segmentation masks shown over an image: recognising, reading and drawing them.

Pure Python + numpy, no Qt (same convention as data_model.py / workspace.py).

A mask is a stack of named yes/no layers, one per label. The layers may
overlap — in a 3D Slicer segmentation of a chest film the lungs, the
findings inside them and the tubes across them all cover the same pixels —
so a mask is never squeezed into one picture of label numbers.

Three kinds of file are read:

  .seg.nrrd  3D Slicer segmentation. Self-describing: the header names every
             segment and gives its colour, the layer it is stored in and its
             value there. Read here directly (header text + gzip / raw data).
  NIfTI      whole numbers, one slice: either one channel per label
             (x, y, 1, K) or one picture of label numbers (x, y[, 1]). NIfTI
             carries no names; they are taken from a .seg.nrrd of the same
             name next to it when there is one, else 'Label n'.
  PNG / BMP / TIFF   one picture of label numbers (the viewer's own
             <stem>_mask.png is one of these).

Geometry: a file stores (x, y); a layer here is (row, column) like the pixel
array of the image, i.e. the stored array transposed, nothing flipped. That
is how 3D Slicer writes a segmentation of a film that has no patient
orientation; the 'space directions' of the file are not interpreted.
Only single 2-D images are covered — a mask with more than one slice is
refused.
"""
from __future__ import annotations

import gzip
import os
import re
from dataclasses import dataclass, field

import numpy as np

NRRD_EXT    = ".nrrd"
NIFTI_EXTS  = (".nii.gz", ".nii")
RASTER_EXTS = frozenset({".png", ".bmp", ".tif", ".tiff"})   # never JPEG: lossy

MAX_GUESS_VALUES = 64     # a picture with more different values is not taken for a mask
MAX_LABELS       = 255    # … and not even when the user says it is one

# Colours for masks that bring none (distinct on grey anatomy, dark background).
PALETTE = (
    (239, 83, 80), (66, 165, 245), (102, 187, 106), (255, 202, 40),
    (171, 71, 188), (38, 198, 218), (255, 112, 67), (156, 204, 101),
    (236, 64, 122), (92, 107, 192), (255, 167, 38), (38, 166, 154),
)

_NRRD_TYPES = {
    "signed char": "i1", "int8": "i1", "int8_t": "i1",
    "uchar": "u1", "unsigned char": "u1", "uint8": "u1", "uint8_t": "u1",
    "short": "i2", "short int": "i2", "signed short": "i2", "int16": "i2", "int16_t": "i2",
    "ushort": "u2", "unsigned short": "u2", "uint16": "u2", "uint16_t": "u2",
    "int": "i4", "signed int": "i4", "int32": "i4", "int32_t": "i4",
    "uint": "u4", "unsigned int": "u4", "uint32": "u4", "uint32_t": "u4",
}
_HEADER_MAX = 4 * 1024 * 1024        # a header that long is not a header


class MaskError(ValueError):
    """The file cannot be shown as a mask of this image; the text says why."""


class NotAMask(MaskError):
    """The file was read but does not hold labels (too many different values)."""


# ── The mask ─────────────────────────────────────────────────────────────────

@dataclass
class Segmentation:
    path:   str
    names:  list[str]
    colors: list[tuple[int, int, int]]
    layers: np.ndarray                      # (K, H, W) bool, rows and columns of the image
    _boxes: dict = field(default_factory=dict, repr=False)
    _edges: dict = field(default_factory=dict, repr=False)

    @property
    def shape(self) -> tuple[int, int]:
        return self.layers.shape[1], self.layers.shape[2]

    def __len__(self) -> int:
        return self.layers.shape[0]

    def box(self, k: int):
        """(y0, y1, x0, x1) around layer *k*, or None when the layer is empty."""
        if k not in self._boxes:
            m = self.layers[k]
            rows = np.flatnonzero(m.any(axis=1))
            if rows.size == 0:
                self._boxes[k] = None
            else:
                cols = np.flatnonzero(m.any(axis=0))
                self._boxes[k] = (int(rows[0]), int(rows[-1]) + 1,
                                  int(cols[0]), int(cols[-1]) + 1)
        return self._boxes[k]

    def present(self) -> list[bool]:
        """Per label: does it mark any pixel?"""
        return [self.box(k) is not None for k in range(len(self))]

    def flipped(self, rows: bool, cols: bool) -> "Segmentation":
        """The same mask for an image the viewer shows flipped."""
        if not rows and not cols:
            return self
        lay = self.layers
        if rows:
            lay = lay[:, ::-1, :]
        if cols:
            lay = lay[:, :, ::-1]
        return Segmentation(self.path, self.names, self.colors, np.ascontiguousarray(lay))

    def names_at(self, x: int, y: int, visible=None) -> list[str]:
        """Names of the labels that cover image pixel (x, y)."""
        h, w = self.shape
        if not (0 <= x < w and 0 <= y < h):
            return []
        return [self.names[k] for k in range(len(self))
                if (visible is None or visible[k]) and self.layers[k, y, x]]

    def edge_width(self) -> int:
        """Outline thickness in image pixels: thin, but still there when a
        large film is shown scaled down."""
        return max(2, round(max(self.shape) / 500))

    def _edge(self, k: int) -> np.ndarray:
        """Outline of layer *k* inside its box: the pixels within edge_width()
        of the layer's border."""
        if k not in self._edges:
            y0, y1, x0, x1 = self.box(k)
            m = self.layers[k, y0:y1, x0:x1]
            core = m
            for _ in range(self.edge_width()):
                p = np.pad(core, 1)
                core = (p[1:-1, 1:-1] & p[:-2, 1:-1] & p[2:, 1:-1]
                        & p[1:-1, :-2] & p[1:-1, 2:])
            self._edges[k] = m & ~core
        return self._edges[k]

    def render(self, visible=None, opacity: float = 0.4,
               outline_only: bool = False) -> np.ndarray:
        """The mask as a picture: (H, W, 4) uint8, RGBA with the colour
        already multiplied by alpha. Where nothing is marked alpha is 0.

        Every visible label is filled with its colour at *opacity* (later
        labels over earlier ones, so overlaps mix) and then outlined in the
        full colour; *outline_only* leaves the fill away."""
        h, w = self.shape
        rgb = np.zeros((h, w, 3), dtype=np.float32)
        alpha = np.zeros((h, w), dtype=np.float32)
        opacity = float(min(1.0, max(0.0, opacity)))
        shown = [k for k in range(len(self))
                 if (visible is None or visible[k]) and self.box(k) is not None]
        if not outline_only and opacity > 0:
            for k in shown:
                y0, y1, x0, x1 = self.box(k)
                m = self.layers[k, y0:y1, x0:x1]
                c = np.asarray(self.colors[k], dtype=np.float32) * opacity
                vr, va = rgb[y0:y1, x0:x1], alpha[y0:y1, x0:x1]
                vr[m] = vr[m] * (1.0 - opacity) + c
                va[m] = va[m] * (1.0 - opacity) + opacity
        for k in shown:
            y0, y1, x0, x1 = self.box(k)
            e = self._edge(k)
            rgb[y0:y1, x0:x1][e] = self.colors[k]
            alpha[y0:y1, x0:x1][e] = 1.0
        out = np.empty((h, w, 4), dtype=np.uint8)
        out[..., :3] = rgb + 0.5
        out[..., 3] = alpha * 255.0 + 0.5
        return out


# ── Recognising a mask file ──────────────────────────────────────────────────

def mask_kind(path: str) -> str:
    """'nrrd', 'nifti' or 'raster' by the file name; '' for anything else."""
    low = path.lower()
    if low.endswith(NRRD_EXT):
        return "nrrd"
    if low.endswith(NIFTI_EXTS):
        return "nifti"
    if os.path.splitext(low)[1] in RASTER_EXTS:
        return "raster"
    return ""


def mask_candidate(path: str, shape: tuple[int, int] | None = None) -> bool:
    """Could this file be a mask (of an image of *shape* = rows, columns)?

    Decided from the header alone, so it is cheap: a .nrrd that describes
    segments; a NIfTI or picture of whole numbers with one slice and, when
    *shape* is given, the size of the image. Whether it really holds labels
    is only known once it is read — read_segmentation raises NotAMask then."""
    kind = mask_kind(path)
    try:
        if kind == "nrrd":
            if path.lower().endswith(".seg.nrrd"):
                return True
            fields, _keys, _off = _nrrd_header(path)
            return any(_SEG_KEY.match(k) for k in _keys)
        if kind == "nifti":
            import nibabel as nib
            hdr = nib.load(path).header
            if hdr.get_data_dtype().kind not in "biu":
                return False
            dims = tuple(int(d) for d in hdr.get_data_shape())
            xy = _nifti_plane(dims)
            return xy is not None and (shape is None or (xy[1], xy[0]) == tuple(shape))
        if kind == "raster":
            from PIL import Image
            with Image.open(path) as im:
                if im.mode not in _RASTER_MODES:
                    return False
                return shape is None or (im.height, im.width) == tuple(shape)
    except Exception:
        return False
    return False


def is_mask_file(path: str) -> bool:
    """Read the file to find out (used on a few files to tell which of two
    folders holds the masks)."""
    if not mask_candidate(path):
        return False
    try:
        read_segmentation(path)
        return True
    except Exception:
        return False


# ── Reading ──────────────────────────────────────────────────────────────────

def read_segmentation(path: str, shape: tuple[int, int] | None = None,
                      max_values: int = MAX_GUESS_VALUES) -> Segmentation:
    """Read a mask file. *shape* (rows, columns) is the image it belongs to;
    a mask of another size raises MaskError. Raises NotAMask when the file
    holds more than *max_values* different values."""
    kind = mask_kind(path)
    try:
        if kind == "nrrd":
            return _read_nrrd(path, shape, max_values)
        if kind == "nifti":
            return _read_nifti(path, shape, max_values)
        if kind == "raster":
            return _read_raster(path, shape, max_values)
    except MaskError:
        raise
    except Exception as exc:               # a damaged file: say so, never crash the viewer
        raise MaskError(f"cannot read {os.path.basename(path)}: {exc}") from exc
    raise MaskError(f"{os.path.basename(path)} is not a mask format "
                    "(.seg.nrrd, NIfTI, PNG / BMP / TIFF)")


def _size_text(shape) -> str:
    return f"{shape[1]} × {shape[0]}"


def _check_shape(got: tuple[int, int], shape) -> None:
    if shape is not None and tuple(got) != tuple(shape):
        raise MaskError(f"the mask is {_size_text(got)} pixels, the image {_size_text(shape)}")


def _from_labelmap(path: str, lab: np.ndarray, max_values: int,
                   names: dict | None = None) -> Segmentation:
    """One layer per value other than 0 in a (rows, columns) label picture."""
    values = np.unique(lab[::7, ::7])              # a quick look first: a photograph fails here
    if values.size > max_values + 1:
        raise NotAMask(f"{os.path.basename(path)} holds more than {max_values} "
                       "different values — an image, not a mask")
    values = np.unique(lab)
    if values.size > max_values + 1:
        raise NotAMask(f"{os.path.basename(path)} holds more than {max_values} "
                       "different values — an image, not a mask")
    if values.dtype.kind == "f" and not np.all(values == np.round(values)):
        raise NotAMask(f"{os.path.basename(path)} holds fractions — an image, not a mask")
    values = [v for v in values.tolist() if v != 0]
    layers = (np.stack([lab == v for v in values]) if values
              else np.zeros((0,) + lab.shape, dtype=bool))
    names = names or {}
    single = len(values) == 1
    return Segmentation(
        path,
        [names.get(int(v), "Mask" if single else f"Label {int(v)}") for v in values],
        [PALETTE[i % len(PALETTE)] for i in range(len(values))],
        layers)


# ── .seg.nrrd ────────────────────────────────────────────────────────────────

_SEG_KEY = re.compile(r"^Segment(\d+)_(\w+)$")


def _nrrd_header(path: str) -> tuple[dict, dict, int]:
    """(fields, key/value pairs, offset of the data) of a NRRD file."""
    with open(path, "rb") as f:
        head = f.read(65536)
        while True:
            cuts = [(head.find(sep), len(sep)) for sep in (b"\n\n", b"\r\n\r\n")]
            cuts = [c for c in cuts if c[0] >= 0]
            if cuts:
                break
            more = f.read(65536)
            if not more or len(head) > _HEADER_MAX:
                raise MaskError("no NRRD header found")
            head += more
    pos, sep_len = min(cuts)
    if not head.startswith(b"NRRD"):
        raise MaskError("not a NRRD file")
    fields: dict[str, str] = {}
    keys: dict[str, str] = {}
    for line in head[:pos].decode("utf-8", "replace").splitlines()[1:]:
        if not line.strip() or line.startswith("#"):
            continue
        name, colon, rest = line.partition(":")
        if not colon:
            continue
        if rest.startswith("="):
            keys[name.strip()] = rest[1:].strip()
        else:
            fields[name.strip().lower()] = rest.strip()
    return fields, keys, pos + sep_len


def nrrd_segments(path: str) -> list[dict]:
    """The segments a .seg.nrrd header describes, in their order there:
    dicts with name, color (r, g, b 0–255), layer and value."""
    fields, keys, _ = _nrrd_header(path)
    return _segments(fields, keys)


def _segments(fields: dict, keys: dict) -> list[dict]:
    found: dict[int, dict] = {}
    for k, v in keys.items():
        m = _SEG_KEY.match(k)
        if m:
            found.setdefault(int(m.group(1)), {})[m.group(2)] = v
    many_layers = len(fields.get("sizes", "").split()) == 4
    out = []
    for i, n in enumerate(sorted(found)):
        s = found[n]
        try:
            rgb = tuple(int(round(min(1.0, max(0.0, float(c))) * 255))
                        for c in s.get("Color", "").split()[:3])
        except ValueError:
            rgb = ()
        if len(rgb) != 3:
            rgb = PALETTE[i % len(PALETTE)]
        try:
            # Older files have no layer / value: one layer per segment, value 1.
            layer = int(s["Layer"]) if "Layer" in s else (n if many_layers else 0)
            value = int(s["LabelValue"]) if "LabelValue" in s else 1
        except ValueError:
            layer, value = 0, 1
        out.append(dict(name=s.get("Name") or f"Segment {n}", color=rgb, layer=layer, value=value))
    return out


def _read_nrrd(path: str, shape, max_values: int) -> Segmentation:
    fields, keys, offset = _nrrd_header(path)
    dtype = _NRRD_TYPES.get(fields.get("type", "").lower())
    if dtype is None:
        raise MaskError(f"NRRD type '{fields.get('type', '')}' is not a label type")
    sizes = [int(v) for v in fields.get("sizes", "").split()]
    if len(sizes) not in (2, 3, 4):
        raise MaskError(f"NRRD with {len(sizes)} dimensions is not supported")
    with open(path, "rb") as f:
        f.seek(offset)
        raw = f.read()
    enc = fields.get("encoding", "raw").lower()
    if enc in ("gzip", "gz"):
        raw = gzip.decompress(raw)
    elif enc != "raw":
        raise MaskError(f"NRRD encoding '{enc}' is not supported (gzip or raw)")
    dt = np.dtype(dtype)
    if dt.itemsize > 1:
        dt = dt.newbyteorder(">" if fields.get("endian", "little").lower() == "big" else "<")
    n = int(np.prod(sizes))
    if len(raw) < n * dt.itemsize:
        raise MaskError("the NRRD data is shorter than its header says")
    data = np.frombuffer(raw, dtype=dt, count=n).reshape(sizes, order="F")

    if len(sizes) == 4:                        # the axis that is not space counts the layers
        kinds = fields.get("kinds", "").split()
        axis = next((i for i, k in enumerate(kinds) if k not in ("domain", "space")), 0) \
            if len(kinds) == 4 else 0
        data = np.moveaxis(data, axis, 0)
    elif len(sizes) == 3:
        data = data[None]
    else:
        data = data[None, :, :, None]
    if data.shape[3] != 1:
        raise MaskError(f"the mask has {data.shape[3]} slices — only masks of a single "
                        "2-D image are shown")
    stored = np.transpose(data[:, :, :, 0], (0, 2, 1))          # (layer, row, column)

    try:
        off = [int(float(v)) for v in keys.get("Segmentation_ReferenceImageExtentOffset", "").split()]
    except ValueError:
        off = []
    ox, oy = (off + [0, 0])[:2]
    sh, sw = stored.shape[1:]
    # A segmentation may be stored cut down to the part that is marked; the
    # offset then says where that part sits in the image. Without an offset
    # the stored size has to be the image's — a smaller mask belongs to
    # another image — unless nothing is marked at all (3D Slicer stores an
    # empty segmentation as a single pixel).
    full = tuple(shape) if shape is not None else (oy + sh, ox + sw)
    if ox < 0 or oy < 0 or oy + sh > full[0] or ox + sw > full[1]:
        raise MaskError(f"the mask ({_size_text((sh, sw))} pixels at {ox}, {oy}) does not fit "
                        f"the image ({_size_text(full)})")
    if (ox, oy) == (0, 0) and (sh, sw) != full and stored.any():
        _check_shape((sh, sw), full)

    segs = _segments(fields, keys)
    if not segs:                               # a plain label picture stored as NRRD
        lab = np.zeros(full, dtype=stored.dtype)
        lab[oy:oy + sh, ox:ox + sw] = stored[0]
        return _from_labelmap(path, lab, max_values)
    layers = np.zeros((len(segs),) + full, dtype=bool)
    for k, s in enumerate(segs):
        if 0 <= s["layer"] < stored.shape[0]:
            layers[k, oy:oy + sh, ox:ox + sw] = stored[s["layer"]] == s["value"]
    return Segmentation(path, [s["name"] for s in segs], [s["color"] for s in segs], layers)


# ── NIfTI ────────────────────────────────────────────────────────────────────

def _nifti_plane(dims: tuple) -> tuple[int, int] | None:
    """(x, y) of a NIfTI that holds one slice — (x, y), (x, y, 1),
    (x, y, 1, K) or (x, y, 1, 1, K) — else None."""
    if len(dims) < 2 or len(dims) > 5:
        return None
    if len(dims) >= 3 and dims[2] != 1:
        return None
    if len(dims) == 5 and dims[3] != 1:
        return None
    return dims[0], dims[1]


def _sibling_segments(path: str, n: int) -> list[dict]:
    """Names and colours for the *n* channels of a label NIfTI, from the
    .seg.nrrd with the same name tokens in the same folder ([] if none)."""
    folder = os.path.dirname(os.path.abspath(path))
    mine = set(name_tokens(path)) - _AFFIXES
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    for fn in names:
        if not fn.lower().endswith(NRRD_EXT) or fn.startswith("."):
            continue
        if set(name_tokens(fn)) - _AFFIXES != mine or not mine:
            continue
        try:
            segs = nrrd_segments(os.path.join(folder, fn))
        except Exception:
            continue
        if len(segs) == n:
            return segs
    return []


def _read_nifti(path: str, shape, max_values: int) -> Segmentation:
    import nibabel as nib
    img = nib.load(path)
    dims = tuple(int(d) for d in img.header.get_data_shape())
    if _nifti_plane(dims) is None:
        raise MaskError(f"the mask has the shape {' × '.join(map(str, dims))} — only masks "
                        "of a single 2-D image are shown")
    _check_shape((dims[1], dims[0]), shape)
    arr = np.asanyarray(img.dataobj)
    if arr.ndim >= 4 and arr.shape[-1] > 1:                 # one channel per label
        ch = arr.reshape(dims[0], dims[1], arr.shape[-1])
        if arr.dtype.kind == "f" or np.unique(ch[::7, ::7]).size > max_values + 1:
            raise NotAMask(f"{os.path.basename(path)} does not hold labels — an image series, "
                           "not a mask")
        layers = np.ascontiguousarray(np.transpose(ch != 0, (2, 1, 0)))
        segs = _sibling_segments(path, layers.shape[0])
        if segs:
            return Segmentation(path, [s["name"] for s in segs], [s["color"] for s in segs], layers)
        k = layers.shape[0]
        return Segmentation(path, [f"Label {i + 1}" for i in range(k)],
                            [PALETTE[i % len(PALETTE)] for i in range(k)], layers)
    lab = np.ascontiguousarray(arr.reshape(dims[0], dims[1]).T)
    return _from_labelmap(path, lab, max_values)


# ── Pictures ─────────────────────────────────────────────────────────────────

_RASTER_MODES = ("1", "L", "P", "I", "I;16", "I;16L", "I;16B")


def _read_raster(path: str, shape, max_values: int) -> Segmentation:
    from PIL import Image
    with Image.open(path) as im:
        if im.mode not in _RASTER_MODES:
            raise NotAMask(f"{os.path.basename(path)} is a colour picture, not a mask")
        lab = np.array(im)
    if lab.ndim != 2:
        raise NotAMask(f"{os.path.basename(path)} is not a single-channel picture")
    _check_shape(lab.shape, shape)
    return _from_labelmap(path, lab.astype(np.int32), max_values)


# ── File-name tokens (shared with mask_pairs.py) ─────────────────────────────

# Words a mask file adds to the name of its image; ignored when two mask files
# of the same image are compared.
_AFFIXES = frozenset({"segmentation", "seg", "label", "labels", "labelmap", "mask", "masks"})


def name_tokens(path: str) -> list[str]:
    """Lower-case runs of letters and digits of the file name without its
    extension ('Segmentation-label_SEG0001.nii.gz' → segmentation, label, seg0001)."""
    name = os.path.basename(path)
    low = name.lower()
    for ext in NIFTI_EXTS:
        if low.endswith(ext):
            name = name[:-len(ext)]
            break
    else:
        name = os.path.splitext(name)[0]
    return [t for t in re.split(r"[^0-9a-z]+", name.lower()) if t]
