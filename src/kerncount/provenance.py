"""Provenance of a generation (spec D6): provenance.json, written at the start of every run of every experiment type.

It records how the results were made: the software (kerncount version, Python, platform, launcher, lock and StarDist
weights hashes), every installed library with its exact version, and the full **effective settings** (the version's
defaults with the project's own settings applied over them), each key tagged `default` (follows the version) or
`project` (set by the user; the code default is kept alongside). `diff_provenance` compares two generations:
libraries, defaults and project values that changed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import platform as platform_mod
import subprocess
import sys
import sysconfig
import tomllib
from datetime import datetime
from importlib import metadata
from pathlib import Path

from . import __version__
from . import settings as settings_mod

FILE = "provenance.json"
SCHEMA = "kerncount.provenance/1"
PACKAGE_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------- software

def _git_hash(root: Path) -> str | None:
    """Short commit hash of the checkout at `root` (None when git is missing or fails)."""
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    h = r.stdout.strip()
    return h if r.returncode == 0 and h else None


def version_string(package_dir: Path | None = None) -> str:
    """The kerncount version that runs. An installed release: `X.Y.Z`. A source / development build (the package
    sits in a `src/` folder): `X.Y.Z+dev.<short git hash>` when a `.git` is found next to `src/`, else `X.Y.Z+dev`,
    so a development build can never pass for a release."""
    pkg = Path(package_dir) if package_dir is not None else PACKAGE_DIR
    if pkg.parent.name != "src":
        return __version__
    root = pkg.parent.parent
    h = _git_hash(root) if (root / ".git").exists() else None
    return f"{__version__}+dev.{h}" if h else f"{__version__}+dev"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def lock_sha256(prefix: Path | None = None) -> str | None:
    """`lock_sha256` from READY.json of the running version folder (a venv under KERNCOUNT_ENVS, set by the
    launcher); None when not started by the launcher or the file is missing / unreadable."""
    envs = os.environ.get("KERNCOUNT_ENVS")
    if not envs:
        return None
    for folder in (Path(prefix or sys.prefix), Path(envs) / __version__):
        try:
            v = json.loads((folder / "READY.json").read_text(encoding="utf-8")).get("lock_sha256")
        except (OSError, ValueError, AttributeError):
            continue
        if v:
            return str(v)
    return None


def stardist_weights_sha256(dirs: list[Path] | None = None) -> str | None:
    """SHA-256 over every file (relative path + content, sorted) of the saved StarDist model folder that a run would
    load (segment._stardist_model order); None when no saved weights are present."""
    if dirs is None:
        from .segment import STARDIST_MODEL, model_dirs

        dirs = [d / STARDIST_MODEL for d in model_dirs()]
    for d in dirs:
        d = Path(d)
        if not (d / "config.json").is_file():
            continue
        h = hashlib.sha256()
        for f in sorted(p for p in d.rglob("*") if p.is_file()):
            h.update(f.relative_to(d).as_posix().encode() + b"\0" + _sha256_file(f).encode() + b"\n")
        return h.hexdigest()
    return None


def software() -> dict:
    return dict(kerncount=version_string(), python=platform_mod.python_version(), platform=sysconfig.get_platform(),
                launcher=os.environ.get("KERNCOUNT_LAUNCHER") or None, lock_sha256=lock_sha256(),
                stardist_weights_sha256=stardist_weights_sha256())


def libraries() -> dict:
    """Every installed distribution {name: version}, sorted by name (case-insensitive)."""
    out: dict[str, str] = {}
    for d in metadata.distributions():
        name = d.metadata["Name"] if d.metadata else None
        if name and name not in out:
            out[name] = d.version
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


# ---------------------------------------------------------------- effective settings

def _flatten(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and v:
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


def defaults_for(settings: dict) -> dict:
    """The code defaults of this version for a project: settings.DEFAULTS, plus the [tumour] defaults (kept in
    tumour.config) for tumour projects."""
    d = copy.deepcopy(settings_mod.DEFAULTS)
    if str((settings.get("experiment") or {}).get("type") or "").strip() == "tumour_volume":
        from .tumour.config import DEFAULTS as TUMOUR_DEFAULTS

        d["tumour"] = settings_mod._merge(copy.deepcopy(TUMOUR_DEFAULTS), d.get("tumour") or {})
    return d


def _project_values(project_dir: Path | None) -> dict:
    p = Path(project_dir) / "settings.toml" if project_dir is not None else None
    if p is None or not p.is_file():
        return {}
    try:
        return tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _jsonable(v):
    return json.loads(json.dumps(v, default=str))


def effective_settings(project_dir: Path | None, settings: dict | None = None) -> dict:
    """{dotted key: {"value", "source", "default"}} of the effective settings (settings.load() when not given).
    A key is `project` when settings.toml sets it, when the code has no default for it (`default` null), or when its
    value differs from the default; otherwise `default`. `default` is the code default (also kept for project keys)."""
    if settings is None:
        settings = settings_mod.load(Path(project_dir))
    defaults = defaults_for(settings)
    eff = _flatten(settings_mod._merge(defaults, settings))
    flat_def = _flatten(defaults)
    user = _flatten(_project_values(project_dir))
    out = {}
    for k in sorted(eff):
        v = _jsonable(eff[k])
        has_default = k in flat_def
        d = _jsonable(flat_def[k]) if has_default else None
        project = k in user or not has_default or v != d
        out[k] = {"value": v, "source": "project" if project else "default", "default": d}
    return out


# ---------------------------------------------------------------- provenance.json

def collect(project_dir: Path | None, settings: dict | None = None) -> dict:
    return dict(schema=SCHEMA, created=datetime.now().isoformat(timespec="seconds"), software=software(),
                libraries=libraries(), settings=effective_settings(project_dir, settings))


def write(out: Path, project_dir: Path | None, settings: dict | None = None) -> dict:
    """Write <out>/provenance.json and return it."""
    return write_collected(out, collect(project_dir, settings))


def write_collected(out: Path, prov: dict) -> dict:
    """Write an already collected provenance to <out>/provenance.json (atomic) and return it."""
    from .fileio import atomic_write

    Path(out).mkdir(parents=True, exist_ok=True)
    atomic_write(Path(out) / FILE, json.dumps(prov, indent=2, ensure_ascii=False))
    return prov


def read(folder: Path) -> dict | None:
    try:
        return json.loads((Path(folder) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def non_default(prov: dict) -> dict:
    """{key: (value, default)} of the settings whose value differs from this version's default."""
    return {k: (e["value"], e["default"]) for k, e in prov.get("settings", {}).items()
            if e["source"] == "project" and e["value"] != e["default"]}


def about_lines(prov: dict) -> list[str]:
    """Lines for the report and the About sheet of results.xlsx: versions and the non-default settings."""
    sw = prov.get("software", {})
    lines = [f"kerncount {sw.get('kerncount')}; Python {sw.get('python')}; platform {sw.get('platform')}"
             + (f"; launcher {sw['launcher']}" if sw.get("launcher") else "")
             + " (every library version and the full settings: provenance.json)"]
    nd = non_default(prov)
    pinned = sum(1 for e in prov.get("settings", {}).values()
                 if e["source"] == "project" and e["value"] == e["default"])
    if nd:
        lines.append(f"Settings that differ from this version's defaults ({len(nd)}):")
        lines += [f"  {k} = {json.dumps(v, ensure_ascii=False)} (default {json.dumps(d, ensure_ascii=False)})"
                  for k, (v, d) in nd.items()]
    else:
        lines.append("Settings: all values are this version's defaults.")
    if pinned:
        lines.append(f"  ({pinned} further setting(s) are written in settings.toml at their default value and will "
                     "not follow a changed default.)")
    return lines


# ---------------------------------------------------------------- comparing two generations

_MISSING = object()


def diff_provenance(a: dict, b: dict) -> dict:
    """What changed from provenance `a` to `b`:
    - software: {field: [a, b]} for changed software fields (kerncount version, Python, ...);
    - libraries: [{name, a, b}] for added (a null), removed (b null) or re-versioned distributions;
    - defaults: [{key, a, b}] for keys that follow the code default on both sides (or exist on one side only as a
      default) with a different value: defaults that changed between the two versions;
    - project: [{key, a, b, source_a, source_b}] for keys set by the project on either side whose value or source
      changed."""
    sa, sb = a.get("software", {}) or {}, b.get("software", {}) or {}
    software_ = {k: [sa.get(k), sb.get(k)] for k in sorted(set(sa) | set(sb)) if sa.get(k) != sb.get(k)}
    la, lb = a.get("libraries", {}) or {}, b.get("libraries", {}) or {}
    libs = [dict(name=n, a=la.get(n), b=lb.get(n)) for n in sorted(set(la) | set(lb), key=str.lower)
            if la.get(n) != lb.get(n)]
    ea, eb = a.get("settings", {}) or {}, b.get("settings", {}) or {}
    defaults, project = [], []
    for k in sorted(set(ea) | set(eb)):
        xa, xb = ea.get(k), eb.get(k)
        va = xa["value"] if xa else _MISSING
        vb = xb["value"] if xb else _MISSING
        src_a, src_b = (xa or {}).get("source"), (xb or {}).get("source")
        if "project" in (src_a, src_b):
            if va != vb or src_a != src_b:
                project.append(dict(key=k, a=None if va is _MISSING else va, b=None if vb is _MISSING else vb,
                                    source_a=src_a, source_b=src_b))
        elif va != vb:
            defaults.append(dict(key=k, a=None if va is _MISSING else va, b=None if vb is _MISSING else vb))
    return dict(software=software_, libraries=libs, defaults=defaults, project=project)
