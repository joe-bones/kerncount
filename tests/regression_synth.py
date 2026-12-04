"""A small synthetic regression dataset in the layout `scripts/regression.py` expects (tests only).

Same layout as the private `kerncount-regression` repo (docs/regression.md), generated on the fly so no images
are committed: one case per pipeline, each `<case>/settings.toml` + `<case>/raw/`.

    cell_count/  single-channel DAPI fields: 1 n, 2 conditions x 3 fields (classical segmentation, fast)
    ki67/        Ki-67 + DAPI as separate (interleaved) files: 1 n, 2 conditions x 3 fields
    tumour/      3 small mCherry tumour z-stacks in two session folders

Deterministic: fixed seeds, so two calls write byte-identical images.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import tifffile

from tumour_synth import SynthTumour, write_ome

SHAPE = (192, 192)
N_FOLDER = "05.06.26 regression"
CONDITIONS = {"cntrl": 0.8, "lyovec": 0.4}  # condition folder -> fraction of Ki-67 positive nuclei
FIELDS = 3

CELL_COUNT_SETTINGS = """\
[segmentation]
backend = "classical"
"""

KI67_SETTINGS = """\
[channels]
files = "interleaved"
file_order = ["Ki67", "DAPI"]
segment = "DAPI"

[segmentation]
backend = "classical"
"""

TUMOUR_SETTINGS = """\
[experiment]
type = "tumour_volume"

[tumour]
threshold_sweep = false
"""

TUMOUR_VOX = (2.36, 1.25, 1.25)
TUMOUR_SMALL = dict(voxel_um=TUMOUR_VOX, shape=(24, 128, 128), plateau=90)
TUMOURS = {
    "ready 5d KO7 030826/030826 HERV -clodro n1 A.ome.tiff": dict(semi_axes_um=(15, 40, 35), seed=1),
    "ready 5d KO7 030826/030826 cntrl +clodro n1 A.ome.tiff": dict(semi_axes_um=(18, 50, 40), seed=3),
    "ready 5d WT 120926/120926 N4 -clodro n2 B.ome.tiff": dict(semi_axes_um=(14, 38, 38), seed=4),
}


def _fields(rng: np.random.Generator, frac_positive: float):
    """(DAPI, Ki-67) images of one field: a jittered grid of nuclei, a fraction of them Ki-67 positive."""
    yy, xx = np.mgrid[0:SHAPE[0], 0:SHAPE[1]]
    dapi = np.full(SHAPE, 300.0)
    ki = np.full(SHAPE, 200.0) * (1 - 0.15 * (xx / SHAPE[1]))
    for y in range(18, SHAPE[0] - 12, 30):
        for x in range(18, SHAPE[1] - 12, 30):
            cy, cx = y + rng.integers(-4, 5), x + rng.integers(-4, 5)
            m = (yy - cy) ** 2 + (xx - cx) ** 2 <= 81
            dapi[m] += 3000
            if rng.uniform() < frac_positive:
                ki[m] += 400
    noisy = [(img + rng.normal(0, 15, SHAPE)).clip(0).astype(np.uint16) for img in (dapi, ki)]
    return noisy[0], noisy[1]


def _write_cell_images(raw: Path, interleaved: bool, seed: int) -> None:
    rng = np.random.default_rng(seed)
    for cond, frac in CONDITIONS.items():
        folder = raw / N_FOLDER / cond
        folder.mkdir(parents=True)
        k = 1
        for _ in range(FIELDS):
            dapi, ki = _fields(rng, frac)
            for img in ((ki, dapi) if interleaved else (dapi,)):
                tifffile.imwrite(folder / f"{k}.tif", img)
                k += 1


def make_dataset(root: Path) -> Path:
    """Write the synthetic regression dataset into `root` (created) and return it."""
    root = Path(root)
    cases = {"cell_count": CELL_COUNT_SETTINGS, "ki67": KI67_SETTINGS, "tumour": TUMOUR_SETTINGS}
    for case, text in cases.items():
        (root / case / "raw").mkdir(parents=True)
        (root / case / "settings.toml").write_text(text, encoding="utf-8")
    _write_cell_images(root / "cell_count" / "raw", interleaved=False, seed=11)
    _write_cell_images(root / "ki67" / "raw", interleaved=True, seed=12)
    for rel, kw in TUMOURS.items():
        t = SynthTumour(**kw, **TUMOUR_SMALL)
        write_ome(root / "tumour" / "raw" / rel, t.stack(), t.voxel_um)
    return root
