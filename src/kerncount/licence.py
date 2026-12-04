"""Licence, citations and third-party licences, shown inside kerncount (Settings › About, `kerncount licence`).

The full text is the repository's LICENCE file: shipped in the wheel's .dist-info/licenses/ (pyproject
license-files), read from the checkout when running from source. The library list is read from the installed
environment, so it always matches what this installation actually runs.
"""
from __future__ import annotations

import importlib.metadata as md
from pathlib import Path

REPO_URL = "https://github.com/joe-bones/kerncount"
FILE = "LICENCE"

STARDIST_REFERENCES = [
    "Schmidt U, Weigert M, Broaddus C, Myers G. Cell Detection with Star-Convex Polygons. MICCAI 2018, "
    "Part II: 265-273. doi:10.1007/978-3-030-00934-2_30",
    "Weigert M, Schmidt U, Haase R, Sugawara K, Myers G. Star-convex Polyhedra for 3D Object Detection and "
    "Segmentation in Microscopy. WACV 2020. doi:10.1109/WACV45572.2020.9093435",
    "Weigert M, Schmidt U. Nuclei Instance Segmentation and Classification in Histopathology Images with Stardist. "
    "ISBIC 2022. doi:10.1109/ISBIC56247.2022.9854534",
]
STARDIST_MODEL_NOTE = ("kerncount uses StarDist's pretrained '2D_versatile_fluo' model (trained on a subset of the 2018 "
                       "Data Science Bowl nuclei data: Caicedo JC et al. Nat Methods 2019;16:1247-1253, "
                       "doi:10.1038/s41592-019-0612-7). Name the model in your methods.")


def _version() -> str:
    from . import __version__

    return __version__


def citation(version: str | None = None) -> str:
    v = version or _version()
    return (f"Bones J. kerncount: automated nucleus counting and fluorescence readouts for microscopy "
            f"(version {v}) [software]. GitHub; 2026. {REPO_URL} (release: {REPO_URL}/releases/tag/v{v})")


def text() -> str | None:
    """The full LICENCE (licence, how to cite, third-party licences); None when it cannot be found."""
    src = Path(__file__).resolve().parents[2] / FILE  # running from a checkout (src/kerncount/..)
    if src.is_file():
        return src.read_text(encoding="utf-8")
    try:
        dist = md.distribution("kerncount")
    except md.PackageNotFoundError:
        return None
    for f in dist.files or []:
        if f.name == FILE and "licenses" in f.parts:
            try:
                return f.read_text(encoding="utf-8")
            except OSError:
                return None
    return None


def _licence_of(meta) -> str:
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    lic = (meta.get("License") or "").strip()
    first = lic.splitlines()[0].strip() if lic else ""
    if first and len(first) <= 40 and len(lic.splitlines()) == 1:
        return first
    cls = [c.split("::")[-1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    if cls:
        return "; ".join(cls)
    return first[:40] + ("…" if len(first) > 40 else "") if first else "see the package"


def packages() -> list[dict]:
    """Every distribution installed in this environment: name, version, licence (from its own metadata)."""
    seen, out = set(), []
    for d in md.distributions():
        name = (d.metadata.get("Name") or "").strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(dict(name=name, version=d.version, licence=_licence_of(d.metadata)))
    return sorted(out, key=lambda p: p["name"].lower())


def info() -> dict:
    """Everything the About panel shows."""
    return dict(licence="MIT", repo=REPO_URL, citation=citation(), stardist=STARDIST_REFERENCES,
                stardist_model=STARDIST_MODEL_NOTE, text=text(), packages=packages())


def report(with_packages: bool = True) -> str:
    """`kerncount licence`: the full LICENCE, then the libraries installed here."""
    parts = [text() or f"kerncount is MIT-licensed. Licence and citations: {REPO_URL}/blob/main/{FILE}"]
    parts.append("=" * 79 + "\nHow to cite this installation\n" + "=" * 79 + "\n\n  " + citation())
    if with_packages:
        rows = packages()
        w = max((len(p["name"]) for p in rows), default=10)
        parts.append("=" * 79 + "\nLibraries installed in this kerncount environment (from their own metadata)\n"
                     + "=" * 79 + "\n\n" + "\n".join(f"  {p['name']:<{w}}  {p['version']:<14} {p['licence']}"
                                                     for p in rows))
    return "\n\n".join(parts) + "\n"
