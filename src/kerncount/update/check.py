"""Daily update check with a cache in ``<home>/update-check.json`` (§3).

- At most one network check per 24 h unless forced ("Check now"); a failed check also counts, so an offline PC
  doesn't retry in a loop.
- Opt-out: the GUI passes ``enabled`` (its "Check for updates automatically" setting); ``KERNCOUNT_NO_UPDATE_CHECK=1``
  (IT-managed machines) blocks every check, forced ones included.
- Offline or proxy trouble is silent: the result carries ``error`` (one sentence) for the About panel; nothing raises.
- The cached release is re-validated on every read, so a damaged cache file just means "never checked".
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import log, net, paths, release
from ._fs import read_json, write_json_atomic
from .version import is_dev_build, is_newer, running_version

CACHE_NAME = "update-check.json"
CACHE_SCHEMA = "kerncount.update-check/1"
INTERVAL = 24 * 3600
OPT_OUT_ENV = "KERNCOUNT_NO_UPDATE_CHECK"


@dataclass
class CheckResult:
    installed: str
    release: release.Release | None = None
    newer: bool = False  # release.version > installed (both strict releases)
    impact: release.Impact | None = None  # combined (installed, release] when newer
    checked_at: str | None = None  # last check attempt (UTC ISO), None = never
    last_success: str | None = None
    error: str | None = None  # one sentence when the last attempt failed
    from_cache: bool = False
    disabled: str | None = None  # "env" / "setting" when no network check was allowed
    dev: bool = False


def opted_out_by_env() -> bool:
    return os.environ.get(OPT_OUT_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


def cache_path(home: Path | None = None) -> Path:
    return Path(home or paths.home_dir()) / CACHE_NAME


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_cache(home: Path | None = None) -> dict:
    """The cache, or {} when missing/garbage. Bad individual fields are dropped, not trusted."""
    c = read_json(cache_path(home))
    if not c or c.get("schema") != CACHE_SCHEMA:
        return {}
    out: dict = {"schema": CACHE_SCHEMA}
    for k in ("checked_ts", "success_ts"):
        if isinstance(c.get(k), (int, float)) and not isinstance(c.get(k), bool):
            out[k] = float(c[k])
    for k in ("error", "etag", "last_modified"):
        if isinstance(c.get(k), str):
            out[k] = c[k]
    if isinstance(c.get("release"), dict):
        out["release"] = c["release"]
    if isinstance(c.get("release_api"), dict):
        out["release_api"] = c["release_api"]
    return out


def cached_release(c: dict) -> release.Release | None:
    try:
        if "release" in c:
            return release.parse_release(c["release"])
        if "release_api" in c:
            return release.release_from_api(c["release_api"])
    except release.ReleaseError:
        return None
    return None


def _result(c: dict, installed: str, dev: bool, **kw) -> CheckResult:
    rel = cached_release(c)
    r = CheckResult(installed=installed, release=rel, dev=dev,
                    checked_at=_iso(c["checked_ts"]) if "checked_ts" in c else None,
                    last_success=_iso(c["success_ts"]) if "success_ts" in c else None,
                    error=c.get("error"), **kw)
    if rel is not None and is_newer(rel.version, installed):
        r.newer = True
        r.impact = release.combined_impact(rel.history, "dev" if dev else installed, rel.version)
    return r


def due(c: dict, now: float) -> bool:
    ts = c.get("checked_ts")
    return ts is None or ts > now + 300 or now - ts >= INTERVAL  # a timestamp in the future = clock/garbage: stale


def check(force: bool = False, enabled: bool = True, home: Path | None = None, now: float | None = None,
          installed: str | None = None) -> CheckResult:
    """Run the update check if allowed and due; otherwise answer from the cache. Never raises."""
    home = Path(home or paths.home_dir())
    now = time.time() if now is None else now
    installed = installed or running_version()
    dev = is_dev_build() if installed == running_version() else is_dev_build(installed)
    c = read_cache(home)
    if opted_out_by_env():
        return _result(c, installed, dev, from_cache=True, disabled="env")
    if not force and not enabled:
        return _result(c, installed, dev, from_cache=True, disabled="setting")
    if not force and not due(c, now):
        return _result(c, installed, dev, from_cache=True)

    new = dict(c, schema=CACHE_SCHEMA, checked_ts=now)
    try:
        rel, hdrs = release.fetch_latest(c.get("etag") if "release" in c else None,
                                         c.get("last_modified") if "release" in c else None)
        if rel is None:  # 304: the cached release is still the latest
            pass
        elif rel.installable:
            new["release"] = rel.raw
            new.pop("release_api", None)
            new.pop("etag", None)
            new.pop("last_modified", None)
            if hdrs.get("etag"):
                new["etag"] = hdrs["etag"]
            if hdrs.get("last-modified"):
                new["last_modified"] = hdrs["last-modified"]
        else:
            new.pop("release", None)
            new["release_api"] = {"tag_name": rel.tag, "body": rel.notes_md, "published_at": rel.published}
        new["success_ts"] = now
        new.pop("error", None)
        log.log_event("check", f"latest {rel.version if rel else '(not modified)'}; installed {installed}", home)
    except (net.NetError, release.ReleaseError) as e:
        msg = str(e) if isinstance(e, net.NetError) else "The update information from GitHub is damaged."
        new["error"] = msg
        log.log_event("check-failed", getattr(e, "detail", str(e)), home)
    except Exception as e:  # never let a check crash the GUI thread
        new["error"] = "The update check failed."
        log.log_event("check-failed", f"{type(e).__name__}: {e}", home)
    try:
        home.mkdir(parents=True, exist_ok=True)
        write_json_atomic(cache_path(home), new)
    except OSError as e:
        log.log_event("check-cache-unwritable", str(e), home)
    return _result(new, installed, dev, from_cache=False)


def check_in_background(callback=None, **kwargs) -> threading.Thread:
    """Run check() in a daemon thread; callback(result) afterwards. Start-up never waits for it."""

    def run():
        r = check(**kwargs)
        if callback:
            try:
                callback(r)
            except Exception:
                pass

    t = threading.Thread(target=run, name="kerncount-update-check", daemon=True)
    t.start()
    return t


_cached_release = cached_release  # backwards-compatible alias
