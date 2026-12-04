"""``latest.json`` (schema ``kerncount.release/1``): fetch, validate, combine results impact across releases.

Everything from the network is untrusted: the schema is checked field by field, file names must be plain names
(they become local paths and URL segments), hashes must be 64 hex digits. Unknown fields are ignored. The only
URLs used are built from the pinned repository + tag + name (never a URL taken from the JSON).
"""
from __future__ import annotations

import json
import re
import sysconfig
from dataclasses import dataclass, field

from . import net
from .version import compare, is_valid, parse

SCHEMA = "kerncount.release/1"
IMPACTS = ("none", "may-change-results")
NONE, MAY_CHANGE = IMPACTS
LAUNCHER_PROTOCOL = 2  # what this code understands; min_launcher above the running launcher = download banner
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}")
_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_PY = re.compile(r"3\.[0-9]{1,3}(\.[0-9]{1,3})?")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(10)), *(f"LPT{i}" for i in range(10))}
PLATFORM_KEYS = ("windows-x86_64", "macos-arm64", "macos-x86_64")


class ReleaseError(ValueError):
    """latest.json is unusable. str() is the reason (for update.log)."""


MAX_SIZE = 2 ** 53 - 1  # largest `size` accepted (a JSON-safe integer; the Go launcher uses the same bound)


@dataclass(frozen=True)
class Asset:
    name: str
    sha256: str
    size: int | None = None  # bytes; None = latest.json predates `size` (downloads then use net.MAX_ASSET_BYTES)


@dataclass(frozen=True)
class HistoryEntry:
    version: str
    results_impact: str
    results_impact_detail: tuple[str, ...] = ()
    published: str = ""


@dataclass(frozen=True)
class Release:
    version: str
    tag: str
    published: str
    results_impact: str
    results_impact_detail: tuple[str, ...]
    notes_md: str
    min_launcher: int
    python: str
    files: dict  # key ("wheel", "lock-<platform>") -> Asset
    history: tuple[HistoryEntry, ...]
    raw: dict = field(repr=False, compare=False, default_factory=dict)
    installable: bool = True  # False for the REST-API fallback (no hashes: notify only)

    @property
    def wheel(self) -> Asset:
        return self.files["wheel"]

    def lock_for(self, platform_key: str | None) -> Asset | None:
        return self.files.get(f"lock-{platform_key}") if platform_key else None


def is_plain_name(name) -> bool:
    """A file name that is safe as a local path component and a URL segment on every OS."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name or name.endswith("."):
        return False
    return name.split(".")[0].upper() not in _RESERVED


def _str(d: dict, key: str, default=None, max_len: int = 200_000) -> str:
    v = d.get(key, default)
    if not isinstance(v, str) or len(v) > max_len:
        raise ReleaseError(f"{key}: expected a string")
    return v


def _detail(v) -> tuple[str, ...]:
    if v is None:
        return ()
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v) or len(v) > 1000:
        raise ReleaseError("results_impact_detail: expected a list of strings")
    return tuple(v)


def _impact(v, where: str) -> str:
    if v not in IMPACTS:
        raise ReleaseError(f"{where}results_impact: {v!r} is not one of {IMPACTS}")
    return v


def parse_release(data) -> Release:
    """Validate latest.json (bytes, str or an already parsed dict). Raises ReleaseError."""
    if isinstance(data, (bytes, bytearray)):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError:
            raise ReleaseError("not UTF-8") from None
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError) as e:
            raise ReleaseError(f"not JSON: {e}") from None
    if not isinstance(data, dict):
        raise ReleaseError("not a JSON object")
    if data.get("schema") != SCHEMA:
        raise ReleaseError(f"schema {data.get('schema')!r} is not {SCHEMA!r}")
    v = data.get("version")
    if not is_valid(v):
        raise ReleaseError(f"version {v!r} is not X.Y.Z")
    tag = data.get("tag")  # the git tag: v<version>, or v<version>-rcN for a release candidate (assets live there)
    if not isinstance(tag, str) or not re.fullmatch(rf"v{re.escape(v)}(-rc[0-9]{{1,4}})?", tag):
        raise ReleaseError(f"tag {tag!r} does not match version {v}")
    ml = data.get("min_launcher")
    if not isinstance(ml, int) or isinstance(ml, bool) or ml < 0:
        raise ReleaseError("min_launcher: expected a non-negative integer")
    py = data.get("python")
    if not isinstance(py, str) or not _PY.fullmatch(py):
        raise ReleaseError(f"python {py!r} is not a version like 3.12.8")
    files = data.get("files")
    if not isinstance(files, dict):
        raise ReleaseError("files: expected an object")
    out: dict[str, Asset] = {}
    for key, f in files.items():
        if not isinstance(key, str) or not (key == "wheel" or key.startswith("lock-")):
            continue  # unknown kinds of assets are ignored
        if not isinstance(f, dict):
            raise ReleaseError(f"files.{key}: expected an object")
        name, sha = f.get("name"), f.get("sha256")
        if not is_plain_name(name):
            raise ReleaseError(f"files.{key}.name {name!r} is not a plain file name")
        if not isinstance(sha, str) or not _HEX64.fullmatch(sha):
            raise ReleaseError(f"files.{key}.sha256 is not a SHA-256 hex digest")
        size = f.get("size")  # optional (older manifests); null = absent
        if size is not None and (not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= MAX_SIZE):
            raise ReleaseError(f"files.{key}.size is not a byte count")
        out[key] = Asset(name, sha.lower(), size)
    if "wheel" not in out:
        raise ReleaseError("files.wheel missing")
    names = [a.name for a in out.values()]
    if len(set(n.lower() for n in names)) != len(names) or "latest.json" in (n.lower() for n in names):
        raise ReleaseError("files: names must be distinct and not latest.json")
    for key, a in out.items():
        if key.startswith("lock-") and not a.name.endswith(".txt"):
            raise ReleaseError(f"files.{key}.name {a.name!r} is not a .txt lock file")
    if not (out["wheel"].name.startswith(f"kerncount-{v}-") and out["wheel"].name.endswith(".whl")):
        raise ReleaseError(f"wheel name {out['wheel'].name!r} does not belong to kerncount {v}")
    hist = data.get("history", [])
    if not isinstance(hist, list):
        raise ReleaseError("history: expected a list")
    entries = []
    for i, e in enumerate(hist):
        if not isinstance(e, dict) or not is_valid(e.get("version")):
            raise ReleaseError(f"history[{i}]: expected an object with an X.Y.Z version")
        entries.append(HistoryEntry(e["version"], _impact(e.get("results_impact"), f"history[{i}]."),
                                    _detail(e.get("results_impact_detail")),
                                    e.get("published") if isinstance(e.get("published"), str) else ""))
    return Release(
        version=v, tag=tag, published=_str(data, "published", ""),
        results_impact=_impact(data.get("results_impact"), ""),
        results_impact_detail=_detail(data.get("results_impact_detail")),
        notes_md=_str(data, "notes_md", ""), min_launcher=ml, python=py, files=out, history=tuple(entries),
        raw=data)


def release_from_api(data) -> Release:
    """Notify-only Release from the GitHub REST API ``releases/latest`` (fallback when latest.json is missing):
    no hashes, so it can't be installed, and its impact is unknown (= may change results)."""
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        raise ReleaseError("API: not a published release")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v") or not is_valid(tag[1:]):
        raise ReleaseError(f"API: tag {tag!r} is not vX.Y.Z")
    body = data.get("body") if isinstance(data.get("body"), str) else ""
    pub = data.get("published_at") if isinstance(data.get("published_at"), str) else ""
    return Release(version=tag[1:], tag=tag, published=pub[:10], results_impact=MAY_CHANGE,
                   results_impact_detail=("unknown: this release has no latest.json",), notes_md=body[:200_000],
                   min_launcher=0, python="", files={}, history=(), raw={}, installable=False)


# ---------------------------------------------------------------- URLs (pinned repository)

def releases_base() -> str:
    """``https://github.com/joe-bones/kerncount/releases``, or ``KERNCOUNT_UPDATE_URL`` which replaces it (contract
    amendment: same layout as GitHub, shared with the Go launcher)."""
    return net.override_url() or net.RELEASES


def latest_url() -> str:
    return f"{releases_base()}/latest/download/latest.json"


def asset_url(release: Release, name: str) -> str:
    if not is_plain_name(name):
        raise ReleaseError(f"{name!r} is not a plain file name")
    return f"{releases_base()}/download/{release.tag}/{name}"


def fetch_manifest(url: str, headers: dict | None = None) -> tuple[bytes, dict]:
    """GET a latest.json: at most net.MAX_LATEST_BYTES, and ``Cache-Control: no-cache`` so a caching proxy
    revalidates instead of serving an old copy (prior-art gap 5; the launcher does the same)."""
    return net.fetch(url, max_bytes=net.MAX_LATEST_BYTES, headers={"Cache-Control": "no-cache", **(headers or {})})


def fetch_latest(etag: str | None = None, last_modified: str | None = None):
    """(Release | None, headers). None = 304 Not Modified (use the cached release). Falls back to the REST API when
    the latest.json asset doesn't exist (404). Raises NetError / ReleaseError."""
    hdrs = {}
    if etag:
        hdrs["If-None-Match"] = etag
    if last_modified:
        hdrs["If-Modified-Since"] = last_modified
    try:
        body, rh = fetch_manifest(latest_url(), hdrs)
    except net.NetError as e:
        if e.status == 304:
            return None, {}
        if e.status == 404 and not net.override_url():
            body, rh = net.fetch(net.API_LATEST, headers={"Accept": "application/vnd.github+json"})
            try:
                return release_from_api(json.loads(body.decode("utf-8"))), {}
            except (ValueError, UnicodeDecodeError) as err:
                raise ReleaseError(f"API: {err}") from None
        raise
    return parse_release(body), rh


# ---------------------------------------------------------------- platform

def platform_key(plat: str | None = None, machine: str | None = None) -> str | None:
    """Lock key for an interpreter's ``sysconfig.get_platform()`` (+ ``platform.machine()`` for universal2 builds):
    windows-x86_64, macos-arm64, macos-x86_64 (others, e.g. linux-x86_64, have no lock and can't be updated)."""
    if plat is None:
        import platform as _pf

        plat, machine = sysconfig.get_platform(), _pf.machine()
    p = plat.lower()
    if p == "win-amd64":
        return "windows-x86_64"
    if p == "win-arm64":
        return "windows-arm64"
    if p.startswith("macosx-"):
        arch = p.rsplit("-", 1)[-1]
        if arch in ("universal2", "universal", "intel", "fat"):
            arch = (machine or "").lower()
        if arch in ("arm64", "aarch64"):
            return "macos-arm64"
        if arch in ("x86_64", "amd64"):
            return "macos-x86_64"
        return None
    if p.startswith("linux-"):
        return "linux-" + p.split("-", 1)[1]
    return None


# ---------------------------------------------------------------- results impact (D13)

@dataclass(frozen=True)
class Impact:
    value: str  # "none" | "may-change-results"
    releases: tuple[HistoryEntry, ...]  # the releases in (installed, target] that may change results
    reason: str = ""  # why it is may-change-results without a listed release (dev build, unknown history)


def combined_impact(history, installed: str, target: str) -> Impact:
    """Combined results impact of moving from `installed` to `target` (D13): ``may-change-results`` if any release in
    (installed, target] says so, or when it can't be known: installed is a dev build or missing from the history,
    the target is missing, a release in between lacks an entry, or target isn't newer than installed."""
    hist = {e.version: e for e in history}
    if not is_valid(installed):
        return Impact(MAY_CHANGE, (), f"installed version {installed} is a development build")
    if not is_valid(target) or target not in hist:
        return Impact(MAY_CHANGE, (), f"{target} is not in the release history")
    c = compare(target, installed)
    if c == 0:
        return Impact(NONE, ())
    if c != 1:
        return Impact(MAY_CHANGE, (), f"{target} is older than {installed}")
    if installed not in hist:
        return Impact(MAY_CHANGE, (), f"installed version {installed} is not in the release history")
    span = sorted((e for e in hist.values() if parse(installed) < parse(e.version) <= parse(target)),
                  key=lambda e: parse(e.version))
    hits = tuple(e for e in span if e.results_impact != NONE)
    return Impact(MAY_CHANGE if hits else NONE, hits)


def check_release_usable(release: Release, launcher: int, platform: str | None) -> str | None:
    """None when this release can be prepared here; otherwise one sentence why not."""
    if not release.installable:
        return "This release has no update information (latest.json); download it from GitHub."
    if launcher < release.min_launcher:
        return "This update needs the new kerncount launcher."
    if release.lock_for(platform) is None:
        return f"This release has no packages for this computer ({platform or 'unknown platform'})."
    return None
