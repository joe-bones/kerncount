"""Install step 5: check a freshly built version folder and mark it READY (Contracts; D2, D11).

    <envs>/<X.Y.Z>/<py> -P -m kerncount.update.finalize --lock <lock> --wheel <wheel> [--require-stardist]

1. D2: every file listed with a hash in any installed ``*.dist-info/RECORD`` is re-hashed (catches damaged files,
   e.g. a corrupted entry in uv's hardlinked cache); the installed distributions must match the lock's pins exactly,
   and kerncount must be the wheel's version.
2. D11: imports (§4 smoke test), then a tiny end-to-end run on the bundled synthetic image: classical segmentation
   + measurement always, StarDist with ``--require-stardist``; the nucleus count must be in COUNT_RANGE.
3. ``READY.json`` is written last (atomic).

Exit 0 = ready. Non-zero = not ready; the first stderr line is one sentence for the user, details follow.
Exit codes: 1 usage/environment, 2 installed files or packages don't match, 3 self-test failed.
``--prefix`` (default: this interpreter's environment) exists for tests and diagnosis.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import os
import platform
import re
import sys
import sysconfig
import time
from datetime import datetime, timezone
from email.parser import HeaderParser
from pathlib import Path

READY_SCHEMA = "kerncount.ready/1"
COUNT_RANGE = (9, 15)  # the self-test image has 12 well separated nuclei (selftest/make_image.py)
EXIT_USAGE, EXIT_FILES, EXIT_SELFTEST = 1, 2, 3
_WHEEL = re.compile(r"kerncount-([0-9]+\.[0-9]+\.[0-9]+)-[^/\\]+\.whl")


class Failure(Exception):
    def __init__(self, code: int, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.code, self.details = code, details or []


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for buf in iter(lambda: fh.read(1 << 20), b""):
            h.update(buf)
    return h.hexdigest()


def site_dirs(prefix: Path) -> list[Path]:
    v = {"base": str(prefix), "platbase": str(prefix), "installed_base": str(prefix),
         "installed_platbase": str(prefix)}
    out = []
    for key in ("purelib", "platlib"):
        p = Path(sysconfig.get_path(key, vars=v))
        if p.is_dir() and p not in out:
            out.append(p)
    return out


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(path), os.path.normcase(root)]) == os.path.normcase(root)
    except ValueError:  # different drives
        return False


# ---------------------------------------------------------------- D2: installed files

def check_record(dist_info: Path, prefix: Path) -> tuple[int, list[str]]:
    """(files checked, problems) for one distribution's RECORD."""
    site = dist_info.parent
    rec = dist_info / "RECORD"
    try:
        text = rec.read_text("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return 0, [f"{dist_info.name}: RECORD unreadable ({e})"]
    checked, problems = 0, []
    root = os.path.normpath(os.path.abspath(prefix))
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0]:
            continue
        if len(row) < 2 or not row[1]:
            continue  # RECORD itself, .pyc files: no hash by design
        rel, spec = row[0], row[1]
        size = row[2] if len(row) > 2 else ""
        full = os.path.normpath(os.path.join(site, rel))
        if not _inside(full, root):
            problems.append(f"{dist_info.name}: {rel} points outside the environment")
            continue
        algo, _, want = spec.partition("=")
        if algo not in ("sha256", "sha384", "sha512") or not want:
            problems.append(f"{dist_info.name}: {rel} has an unsupported hash {algo!r}")
            continue
        h = hashlib.new(algo)
        try:
            n = 0
            with open(full, "rb") as fh:
                for buf in iter(lambda: fh.read(1 << 20), b""):
                    h.update(buf)
                    n += len(buf)
        except FileNotFoundError:
            problems.append(f"{dist_info.name}: {rel} is missing")
            continue
        except OSError as e:
            problems.append(f"{dist_info.name}: {rel} unreadable ({e})")
            continue
        got = base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode("ascii")
        if got != want.rstrip("="):
            problems.append(f"{dist_info.name}: {rel} is damaged (hash mismatch)")
        elif size.isdigit() and int(size) != n:
            problems.append(f"{dist_info.name}: {rel} has the wrong size")
        checked += 1
    return checked, problems


def installed_dists(prefix: Path) -> dict[str, tuple[str, Path]]:
    """normalised name -> (version, dist-info folder) for every distribution in the environment."""
    out: dict[str, tuple[str, Path]] = {}
    for site in site_dirs(prefix):
        for d in sorted(site.glob("*.dist-info")):
            name = version = None
            try:
                meta = HeaderParser().parsestr((d / "METADATA").read_text("utf-8", "replace"), headersonly=True)
                name, version = meta.get("Name"), meta.get("Version")
            except OSError:
                pass
            if not name or not version:  # fall back to the folder name (name-version.dist-info)
                stem = d.name[: -len(".dist-info")]
                name, _, version = stem.rpartition("-")
            out[_norm(name)] = (str(version).strip(), d)
    return out


def parse_lock(text: str) -> dict[str, str]:
    """name -> version from ``uv pip compile --generate-hashes`` output. Pins with an environment marker that does
    not apply here are skipped (markers are evaluated with ``packaging`` when present, else skipped)."""
    joined = re.sub(r"\\\r?\n", " ", text)
    pins: dict[str, str] = {}
    for line in joined.splitlines():
        line = line.split(" #", 1)[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        req, _, marker = line.partition(";")
        req = req.split(" --hash", 1)[0].strip()
        m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?\s*==\s*([^\s]+)", req)
        if not m:
            continue
        marker = marker.split(" --hash", 1)[0].strip()
        if marker and not _marker_applies(marker):
            continue
        pins[_norm(m[1])] = m[3]
    return pins


def _marker_applies(marker: str) -> bool:
    try:
        from packaging.markers import Marker

        return Marker(marker).evaluate()
    except Exception:
        return False


def verify_environment(prefix: Path, lock: Path, version: str) -> tuple[int, list[str]]:
    """D2 for the whole environment. (files checked, problems)."""
    dists = installed_dists(prefix)
    if not dists:
        return 0, ["no installed packages found"]
    total, problems = 0, []
    for _, (_, d) in sorted(dists.items()):
        if not (d / "RECORD").exists():
            problems.append(f"{d.name}: RECORD missing")
            continue
        n, p = check_record(d, prefix)
        total += n
        problems += p
    kc = dists.get("kerncount")
    if kc is None:
        problems.append("kerncount is not installed")
    elif kc[0] != version:
        problems.append(f"kerncount {kc[0]} is installed, expected {version}")
    try:
        pins = parse_lock(lock.read_text("utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        return total, problems + [f"lock unreadable: {e}"]
    for name, want in sorted(pins.items()):
        have = dists.get(name)
        if have is None:
            problems.append(f"{name}=={want} from the lock is not installed")
        elif have[0] != want:
            problems.append(f"{name} {have[0]} is installed, the lock says {want}")
    for name in sorted(set(dists) - set(pins) - {"kerncount"}):
        problems.append(f"{name} {dists[name][0]} is installed but not in the lock")
    return total, problems


# ---------------------------------------------------------------- D11: self-test

def _stardist_runtime_check(img) -> None:
    """A StarDist prediction with an untrained network (no weights, no network access): TensorFlow and StarDist
    load and run in this environment. Raises whatever they raise."""
    import numpy as np
    from stardist.models import Config2D, StarDist2D

    x = (img - img.min()) / (float(np.ptp(img)) or 1.0)
    model = StarDist2D(Config2D(n_rays=32, grid=(2, 2), n_channel_in=1), name=None, basedir=None)
    labels, _ = model.predict_instances(x)
    if labels.shape != img.shape:
        raise RuntimeError(f"StarDist returned labels of shape {labels.shape} for an image of {img.shape}")


def selftest(require_stardist: bool, say=print) -> dict:
    """Imports + segmentation of the bundled image. Raises Failure(EXIT_SELFTEST, ...)."""
    try:
        import numpy as np
        import pandas  # noqa: F401
        import scipy  # noqa: F401
        import skimage  # noqa: F401
        import statsmodels  # noqa: F401
        from PIL import Image

        import kerncount  # noqa: F401
        from kerncount import segment
        from kerncount.update.selftest import IMAGE
    except Exception as e:
        raise Failure(EXIT_SELFTEST, "A required library does not load in the new version.",
                      [f"import: {type(e).__name__}: {e}"]) from None
    try:
        with Image.open(IMAGE) as im:
            img = np.asarray(im, dtype=np.float32)
        d = segment.estimate_diameter(img) or 15.0
        t = time.monotonic()
        labels = segment.segment_classical(img, d)
        n = int(labels.max())
        objects, _ = segment.measure_objects(img[None], labels, 0, 0.25 * d, 255.0, None, d)
        say(f"self-test: classical segmentation found {n} nuclei ({time.monotonic() - t:.1f} s)")
    except Exception as e:
        raise Failure(EXIT_SELFTEST, "The segmentation self-test failed in the new version.",
                      [f"classical: {type(e).__name__}: {e}"]) from None
    lo, hi = COUNT_RANGE
    if not lo <= n <= hi or len(objects) != n:
        raise Failure(EXIT_SELFTEST, "The segmentation self-test gave a wrong nucleus count in the new version.",
                      [f"classical count {n} (measured {len(objects)}) outside {COUNT_RANGE}"])
    result = {"classical_count": n, "stardist": None}
    if require_stardist:
        try:
            t = time.monotonic()
            import stardist  # noqa: F401
            import tensorflow  # noqa: F401

            try:
                sl, _ = segment.segment_stardist(img, d, 30.0, None)
                ns = int(sl.max())
                say(f"self-test: StarDist found {ns} nuclei ({time.monotonic() - t:.1f} s)")
            except segment.ModelDownloadError as e:
                # The weights are not saved yet and the download failed: that is the network, not this version.
                # Prove TensorFlow + StarDist run with an untrained network instead (no count check); the
                # weights are downloaded at the first StarDist analysis, as after a first install.
                say(f"self-test: StarDist weights not downloaded ({e}); checking TensorFlow/StarDist "
                    f"with an untrained network instead")
                _stardist_runtime_check(img)
                say(f"self-test: TensorFlow/StarDist run ({time.monotonic() - t:.1f} s)")
                ns = None
        except Exception as e:
            raise Failure(EXIT_SELFTEST, "TensorFlow/StarDist does not work in the new version.",
                          [f"stardist: {type(e).__name__}: {e}"]) from None
        if ns is not None and not lo <= ns <= hi:
            raise Failure(EXIT_SELFTEST, "The StarDist self-test gave a wrong nucleus count in the new version.",
                          [f"stardist count {ns} outside {COUNT_RANGE}"])
        result["stardist"] = True
    return result


# ---------------------------------------------------------------- main

def _platform_key() -> str | None:
    from kerncount.update.release import platform_key

    return platform_key(sysconfig.get_platform(), platform.machine())


def finalize(prefix: Path, lock: Path, wheel: Path, require_stardist: bool, say=print) -> dict:
    prefix = Path(prefix)
    version = prefix.name
    m = _WHEEL.fullmatch(wheel.name)
    if not m:
        raise Failure(EXIT_USAGE, "The kerncount package file has an unexpected name.", [str(wheel)])
    if m[1] != version:
        raise Failure(EXIT_USAGE, "The kerncount package does not match the version folder.",
                      [f"wheel {m[1]} vs folder {version}"])
    for f in (lock, wheel):
        if not f.is_file():
            raise Failure(EXIT_USAGE, "An update file is missing.", [str(f)])
    ready = prefix / "READY.json"
    try:
        ready.unlink()  # a stale READY must never survive a failed re-check
    except FileNotFoundError:
        pass
    say("checking installed files against their RECORD hashes ...")
    t = time.monotonic()
    checked, problems = verify_environment(prefix, lock, version)
    say(f"checked {checked} files in {time.monotonic() - t:.1f} s")
    if problems:
        raise Failure(EXIT_FILES, "The new version's files are damaged or incomplete; it will be reinstalled with "
                                  "fresh downloads.", problems)
    st = selftest(require_stardist, say)
    doc = {"schema": READY_SCHEMA, "version": version, "python": platform.python_version(),
           "platform": _platform_key(), "lock_sha256": _sha256(lock), "wheel_sha256": _sha256(wheel),
           "files_checked": checked, "selftest": st,
           "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    from kerncount.update._fs import write_json_atomic

    write_json_atomic(ready, doc)
    say(f"READY: {version}")
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m kerncount.update.finalize")
    ap.add_argument("--lock", required=True, type=Path)
    ap.add_argument("--wheel", required=True, type=Path)
    ap.add_argument("--require-stardist", action="store_true")
    ap.add_argument("--prefix", type=Path, default=None, help="environment to check (default: this one)")
    a = ap.parse_args(argv)
    prefix = a.prefix or Path(sys.prefix)
    try:
        finalize(prefix, a.lock, a.wheel, a.require_stardist, say=lambda s: print(s, flush=True))
    except Failure as f:
        print(str(f), file=sys.stderr)
        for d in f.details[:200]:
            print(f"  {d}", file=sys.stderr)
        if len(f.details) > 200:
            print(f"  ... and {len(f.details) - 200} more", file=sys.stderr)
        return f.code
    except Exception as e:
        print("The final check of the new version failed unexpectedly.", file=sys.stderr)
        print(f"  {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_USAGE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
