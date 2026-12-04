"""Regenerate the self-test image ``nuclei.png`` (stdlib only, deterministic).

    python -m kerncount.update.selftest.make_image [out.png]

A 128 x 128 8-bit greyscale picture of NUCLEI bright, round-ish blobs on a dim, slightly uneven background with mild
noise, written as a plain PNG with zlib. ``random.Random(seed)`` and ``zlib`` level 9 are stable, so the bytes are
identical on every machine (a test checks the committed file against this generator).
"""
from __future__ import annotations

import math
import random
import struct
import sys
import zlib
from pathlib import Path

SIZE = 128
NUCLEI = 12  # blobs drawn; the self-test accepts a count near this (see finalize.COUNT_RANGE)
SEED = 20261202


def pixels() -> list[list[int]]:
    rng = random.Random(SEED)
    centres: list[tuple[float, float, float, float, float]] = []
    while len(centres) < NUCLEI:  # well separated: classical watershed and StarDist both see NUCLEI objects
        y, x = rng.uniform(14, SIZE - 14), rng.uniform(14, SIZE - 14)
        if all(math.hypot(y - c[0], x - c[1]) > 24 for c in centres):
            r = rng.uniform(6.5, 8.5)
            centres.append((y, x, r, rng.uniform(0.8, 1.0), rng.uniform(0, math.pi)))
    img = []
    for yy in range(SIZE):
        row = []
        for xx in range(SIZE):
            v = 18 + 8 * xx / SIZE  # uneven illumination
            for cy, cx, r, ecc, th in centres:
                dy, dx = yy - cy, xx - cx
                u = (dx * math.cos(th) + dy * math.sin(th)) / r
                w = (-dx * math.sin(th) + dy * math.cos(th)) / (r * ecc)
                d = math.hypot(u, w)
                v += 170 / (1 + math.exp(min((d - 1) * 8, 60)))  # soft edge
            v += rng.choice((-1, 0, 0, 1))  # low-entropy noise keeps the PNG a few KB
            row.append(max(0, min(255, int(round(v)))))
        img.append(row)
    return img


def png_bytes(img: list[list[int]]) -> bytes:
    h, w = len(img), len(img[0])
    raw = b"".join(b"\x00" + bytes(r) for r in img)  # filter type 0 per row

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    out = Path(argv[0]) if argv else Path(__file__).with_name("nuclei.png")
    out.write_bytes(png_bytes(pixels()))
    print(out, out.stat().st_size, "bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
