"""Mask table: which mask belongs to which image, for two folders.

Pure Python, no Qt. The images of one folder are paired with the masks of
another by file name, and the pairs are written as a CSV table that the
workspace opens like any other list (list mode): the column `image` is the
path the list always had, the column `mask` names the mask shown over it.

Pairing rule: a mask belongs to an image when the image's file name (without
extension) appears in the mask's file name as a whole run of words —
`SEG0001.dcm` ↔ `Segmentation_SEG0001.seg.nrrd` — or the other way round.
Upper / lower case and the separators between the words do not matter;
`SEG001` is not found inside `SEG0010`.

When an image has masks in several formats, the table names the one that
says most about itself: .seg.nrrd (label names and colours) before NIfTI
before a picture. Nothing is dropped silently — an image without a mask, a
mask without an image and an image with more than one mask of the same
format each get a row that says so in the column `status`.
"""
from __future__ import annotations

import csv
import os
import tempfile
from dataclasses import dataclass, field

from .segmentation import is_mask_file, mask_candidate, mask_kind, name_tokens
from .workspace import scan_images

TABLE_NAME   = "vidi_masks.csv"
TABLE_FIELDS = ("image", "mask", "status", "note")

OK       = "ok"
SEVERAL  = "several masks"      # more than one mask file of one format for the image
NO_MASK  = "no mask"
NO_IMAGE = "no image"

_KIND_ORDER = ("nrrd", "nifti", "raster")   # which format the table names when there are several
_SKIP_DIRS  = ("__MACOSX",)                 # what unpacking a macOS archive leaves behind
_PROBE      = 3                             # files read per folder to see whether it holds masks


@dataclass
class PairRow:
    image:  str         # absolute path, '' for a mask without an image
    mask:   str         # absolute path, '' for an image without a mask
    status: str
    note:   str = ""


@dataclass
class Pairing:
    image_dir: str
    mask_dir:  str
    rows: list[PairRow] = field(default_factory=list)

    def count(self, *status: str) -> int:
        return sum(1 for r in self.rows if r.status in status)

    @property
    def n_pairs(self) -> int:
        return self.count(OK, SEVERAL)

    def summary(self) -> str:
        parts = [f"{self.n_pairs} image(s) with a mask"]
        for status, text in ((SEVERAL, "of them with several mask files"),
                             (NO_MASK, "image(s) without a mask"),
                             (NO_IMAGE, "mask file(s) without an image")):
            if self.count(status):
                parts.append(f"{self.count(status)} {text}")
        return ", ".join(parts)


# ── Which folder holds the masks ─────────────────────────────────────────────

def _files(root: str) -> list[str]:
    """Every file below *root*, sorted; hidden entries and archive leftovers skipped."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIP_DIRS)
        out.extend(os.path.join(dirpath, fn) for fn in sorted(filenames) if not fn.startswith("."))
    return out


def holds_masks(folder: str) -> bool:
    """Do the first few mask-like files of the folder really read as masks?"""
    probed = 0
    for p in _files(folder):
        if not mask_kind(p):
            continue
        if is_mask_file(p):
            return True
        probed += 1
        if probed >= _PROBE:
            break
    return False


def mask_folder_of(a: str, b: str) -> str | None:
    """Which of the two folders holds the masks — told from the files, not
    from the order they were picked in. None when both or neither do."""
    ma, mb = holds_masks(a), holds_masks(b)
    if ma != mb:
        return a if ma else b
    return None


# ── Pairing ──────────────────────────────────────────────────────────────────

def _grams(tokens: list[str]) -> set[str]:
    """Every run of consecutive tokens, joined — what an image name is looked up in."""
    return {"_".join(tokens[i:j]) for i in range(len(tokens))
            for j in range(i + 1, len(tokens) + 1)}


def _inside(path: str, folder: str) -> bool:
    rel = os.path.relpath(path, folder)
    return not (rel == ".." or rel.startswith(".." + os.sep))


def pair_folders(image_dir: str, mask_dir: str) -> Pairing:
    image_dir, mask_dir = os.path.abspath(image_dir), os.path.abspath(mask_dir)
    masks = [p for p in _files(mask_dir) if mask_candidate(p)]
    mask_set = set(masks)
    images = [p for p in scan_images(image_dir)
              if p not in mask_set and not (_inside(mask_dir, image_dir) and _inside(p, mask_dir))]

    by_gram: dict[str, list[int]] = {}       # run of mask-name tokens → masks
    by_name: dict[str, list[int]] = {}       # whole mask name → masks
    mask_tokens = [name_tokens(p) for p in masks]
    for i, toks in enumerate(mask_tokens):
        if not toks:
            continue
        by_name.setdefault("_".join(toks), []).append(i)
        for g in _grams(toks):
            by_gram.setdefault(g, []).append(i)

    used: set[int] = set()
    paired: list[PairRow] = []
    alone:  list[PairRow] = []
    for img in images:
        toks = name_tokens(img)
        found = set(by_gram.get("_".join(toks), ())) if toks else set()
        for g in _grams(toks):                # the mask's name inside the image's name
            found.update(by_name.get(g, ()))
        if not found:
            alone.append(PairRow(img, "", NO_MASK))
            continue
        used.update(found)
        by_kind: dict[str, list[int]] = {}
        for i in sorted(found, key=lambda i: (len(mask_tokens[i]), masks[i])):
            by_kind.setdefault(mask_kind(masks[i]), []).append(i)
        best = next(by_kind[k][0] for k in _KIND_ORDER if k in by_kind)
        extra = [os.path.basename(masks[i]) for k in _KIND_ORDER
                 for i in by_kind.get(k, [])[1:]]
        paired.append(PairRow(img, masks[best], SEVERAL if extra else OK,
                              ("also: " + "; ".join(extra)) if extra else ""))
    orphans = [PairRow("", masks[i], NO_IMAGE) for i in range(len(masks)) if i not in used]
    return Pairing(image_dir, mask_dir, paired + alone + orphans)


# ── The table ────────────────────────────────────────────────────────────────

def _rel(path: str, base: str) -> str:
    """*path* as the table records it: relative to the table's folder, so the
    table still works when the drive is mounted somewhere else (another
    computer); absolute only when the two share nothing but the root."""
    if not path:
        return ""
    try:
        if os.path.commonpath([os.path.abspath(path), base]) in (os.sep, ""):
            return os.path.abspath(path)
        return os.path.relpath(path, base)
    except ValueError:                        # different drives
        return os.path.abspath(path)


def write_table(path: str, pairing: Pairing) -> None:
    """Write the pairs as CSV (replaced in one step, never half-written)."""
    base = os.path.dirname(os.path.abspath(path))
    os.makedirs(base, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="vidi_masks.", suffix=".tmp", dir=base)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(TABLE_FIELDS)
            for r in pairing.rows:
                w.writerow([_rel(r.image, base), _rel(r.mask, base), r.status, r.note])
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
