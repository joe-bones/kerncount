"""Prepare an update in the background: download, verify, build ``<envs>/<X.Y.Z>`` with uv, finalize, set pending.

The running version is never touched. Every failure before ``READY.json`` leaves only a folder that is deleted
(here, and at the next start). Install sequence = Contracts steps 1-5 (identical in the Go launcher):

1. ``uv python install --managed-python --no-bin --no-registry <python>`` (nothing outside <home>: no python3.X on
   the user's PATH, no Windows registry entry)
2. ``uv venv --managed-python --python <python> <envs>/<X.Y.Z>``
3. ``uv pip sync --python <py> --require-hashes [--no-cache] <lock>``
4. ``uv pip install --python <py> --no-deps [--reinstall --no-cache] <wheel>``
5. ``<py> -P -m kerncount.update.finalize --lock <lock> --wheel <wheel> [--require-stardist]``

Retry budget (D12): 3 attempts per release, counted when an attempt starts (a crash counts); "Try again" in the GUI
calls ``state.reset_budget``. After a failed finalize (hash check or self-test) the next attempt bypasses uv's cache (``--no-cache``).
"""
from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import log, net, paths, release, state
from ._fs import FileLock, rmtree, write_json_atomic
from .version import is_valid

STEPS = ("download", "verify", "python", "venv", "dependencies", "kerncount", "selftest", "ready")
STEP_LABELS = {"download": "Downloading", "verify": "Verifying", "python": "Installing Python",
               "venv": "Creating the environment", "dependencies": "Installing dependencies (uv)",
               "kerncount": "Installing kerncount", "selftest": "Checking the installation (self-test)",
               "ready": "Ready"}
MIN_FREE_BYTES = 3 << 30
STEP_TIMEOUT = {"python": 1800, "venv": 600, "dependencies": 7200, "kerncount": 1800, "selftest": 3600,
                "probe": 900, "platform": 120}
FINALIZE_HASH_FAILED, FINALIZE_SELFTEST_FAILED = 2, 3  # exit codes of finalize (any non-zero = not ready)


@dataclass
class Progress:
    step: str
    label: str
    done: int | None = None
    total: int | None = None
    detail: str = ""


@dataclass
class PrepareResult:
    ok: bool
    version: str
    message: str = ""  # one sentence for the user
    detail: str = ""  # for update.log / "Show log"
    cancelled: bool = False
    step: str = ""  # where it stopped
    ready: dict | None = None
    output_tail: list = field(default_factory=list)


class _Fail(Exception):
    def __init__(self, message: str, detail: str = "", step: str = "", refresh: bool = False):
        super().__init__(message)
        self.detail, self.step, self.refresh = detail or message, step, refresh


# ---------------------------------------------------------------- housekeeping

def downloads_dir(home: Path, version: str) -> Path:
    return Path(home) / "downloads" / version


def _prepare_lock(home: Path, version: str, blocking: bool = False) -> FileLock:
    return FileLock(downloads_dir(home, version) / ".lock", timeout=0, blocking=blocking)


def _being_prepared(home: Path, version: str) -> bool:
    """Another process/thread holds downloads/<v>/.lock (don't touch that version's folders)."""
    if not (downloads_dir(home, version) / ".lock").exists():
        return False
    lk = _prepare_lock(home, version)
    if lk.acquire():
        lk.release()
        return False
    return True


def _install_lock(home: Path) -> FileLock:
    """``<home>/install.lock``: held by the Go launcher while it installs (first install, repair)."""
    return FileLock(Path(home) / "install.lock", timeout=0, blocking=False)


def _remove_leftover(home: Path, envs: Path, v: str) -> None:
    """An interrupted earlier attempt left ``<envs>/<v>`` without READY.json. Other non-READY folders are the
    launcher's to delete (contract amendment); this one may go because the caller holds v's prepare lock, v is not
    in state.json, and no launcher is installing (install.lock free)."""
    target = envs / v
    if v in state.protected_versions(state.read_state(home, envs)):
        raise _Fail("An earlier, unfinished update folder is still in use; restart kerncount and try again.",
                    f"{target} is referenced by state.json", "check")
    ilock = _install_lock(home)
    if not ilock.acquire():
        raise _Fail("kerncount is being installed or repaired in another window; try again in a few minutes.",
                    "install.lock is held", "check")
    try:
        if rmtree(target):
            log.log_event("removed-incomplete", str(target), home)
    finally:
        ilock.release()


def prune_downloads(home: Path, keep: set[str]) -> None:
    """downloads/<v> is kept for current (repair) and pending only."""
    d = Path(home) / "downloads"
    try:
        entries = list(d.iterdir())
    except OSError:
        return
    for p in entries:
        if p.is_dir() and is_valid(p.name) and p.name not in keep and not _being_prepared(home, p.name):
            rmtree(p)


def _free_bytes(path: Path) -> int | None:
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


# ---------------------------------------------------------------- subprocesses

def uv_env(home: Path) -> dict:
    env = dict(os.environ)
    env.update(UV_SYSTEM_CERTS="1", UV_NATIVE_TLS="1", UV_PYTHON_INSTALL_DIR=str(Path(home) / "python"),
               PYTHONIOENCODING="utf-8")
    env.pop("PYTHONPATH", None)  # the new environment must run its own code, never the running one's
    env.pop("PYTHONHOME", None)
    env.pop("VIRTUAL_ENV", None)
    return env


def _popen(cmd: list, env: dict, cwd: Path):
    kw: dict = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, env=env,
                    cwd=str(cwd), text=True, encoding="utf-8", errors="replace", bufsize=1)
    if sys.platform == "win32":  # pragma: no cover
        kw["creationflags"] = 0x00004000 | 0x08000000  # BELOW_NORMAL_PRIORITY_CLASS | CREATE_NO_WINDOW
    p = subprocess.Popen([str(c) for c in cmd], **kw)
    if hasattr(os, "setpriority"):
        try:
            os.setpriority(os.PRIO_PROCESS, p.pid, 10)  # low priority: the user keeps working
        except OSError:
            pass
    return p


def _stop(p) -> None:
    try:
        p.terminate()
        p.wait(5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            p.kill()
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def run_streaming(cmd: list, *, env: dict, cwd: Path, timeout: float, on_output=None,
                  cancel: threading.Event | None = None) -> tuple[int, list[str], list[str]]:
    """Run cmd, streaming stdout+stderr lines to on_output(line). Returns (exit code, stdout lines, stderr lines).
    Raises net.Cancelled when `cancel` is set (the process is stopped). A timeout counts as exit code -9."""
    p = _popen(cmd, env, cwd)
    q: queue.Queue = queue.Queue()
    out: list[str] = []
    err: list[str] = []

    def pump(stream, sink):
        try:
            for line in stream:
                q.put((sink, line.rstrip("\r\n")))
        except (OSError, ValueError):
            pass
        finally:
            q.put((sink, None))

    for s, sink in ((p.stdout, out), (p.stderr, err)):
        threading.Thread(target=pump, args=(s, sink), daemon=True).start()
    open_streams, deadline = 2, time.monotonic() + timeout
    try:
        while open_streams:
            if cancel is not None and cancel.is_set():
                _stop(p)
                raise net.Cancelled()
            if time.monotonic() > deadline:
                _stop(p)
                err.append(f"timed out after {timeout:.0f} s")
                return -9, out, err
            try:
                sink, line = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                open_streams -= 1
                continue
            sink.append(line)
            del sink[:-2000]
            if on_output:
                try:
                    on_output(line)
                except Exception:
                    pass
        while True:
            try:
                return p.wait(0.2), out, err
            except subprocess.TimeoutExpired:
                if cancel is not None and cancel.is_set():
                    _stop(p)
                    raise net.Cancelled() from None
                if time.monotonic() > deadline:
                    _stop(p)
                    return -9, out, err
    finally:
        for s in (p.stdout, p.stderr):
            try:
                s.close()
            except OSError:
                pass


def stardist_required(home: Path, envs: Path, current_python: str | None = None) -> bool:
    """D11/§4: StarDist must work in the new version if it worked in the current one. From the current version's
    READY.json; without one (source install, legacy env) by trying the import in the running interpreter."""
    st = state.read_state(home, envs)
    if st.current:
        r = state.read_ready(Path(envs) / st.current)
        if r is not None and isinstance(r["selftest"].get("stardist"), bool):
            return r["selftest"]["stardist"]
    try:
        p = subprocess.run([current_python or sys.executable, "-I", "-c", "import tensorflow, stardist"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=STEP_TIMEOUT["probe"])
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---------------------------------------------------------------- the preparation

def prepare(rel: release.Release, *, home: Path | None = None, envs: Path | None = None, uv: Path | None = None,
            on_progress=None, on_output=None, cancel: threading.Event | None = None,
            require_stardist: bool | None = None, launcher: int | None = None) -> PrepareResult:
    """Download, verify and build `rel` into ``<envs>/<version>``; on success set it as pending. Never raises for
    expected failures (network, checksum, uv, self-test, cancel): the result says what happened."""
    home = Path(home or paths.home_dir())
    envs = Path(envs or paths.envs_dir(home))
    uv = Path(uv or paths.uv_path(home))
    v = rel.version
    launcher = paths.launcher_protocol() if launcher is None else launcher
    tail: list[str] = []

    def progress(step, done=None, total=None, detail=""):
        if on_progress:
            try:
                on_progress(Progress(step, STEP_LABELS[step], done, total, detail))
            except Exception:
                pass

    def output(line):
        tail.append(line)
        del tail[:-200]
        if on_output:
            on_output(line)

    plat0 = release.platform_key()
    why = release.check_release_usable(rel, launcher, plat0)
    if why:
        return PrepareResult(False, v, why, step="check")
    st = state.read_state(home, envs)
    if v == st.current:
        return PrepareResult(False, v, f"kerncount {v} is already installed.", step="check")
    if state.read_ready(envs / v) is not None:  # built earlier (e.g. pending was cleared): just point at it
        try:
            state.set_pending(v, home, envs)
        except Exception as e:  # StateError, OSError, LockTimeout
            return PrepareResult(False, v, "Could not record the prepared update.", str(e), step="ready")
        return PrepareResult(True, v, f"kerncount {v} is ready.", ready=state.read_ready(envs / v), step="ready")

    try:
        dl = downloads_dir(home, v)
        dl.mkdir(parents=True, exist_ok=True)
        plock = _prepare_lock(home, v)
        if not plock.acquire():
            return PrepareResult(False, v, "This update is already being prepared in another kerncount window.",
                                 step="check")
    except OSError as e:
        return PrepareResult(False, v, "Could not write to the kerncount folder.", str(e), step="check")

    ours = {"created": False}  # set once this attempt starts building <envs>/<v>: only then is it ours to delete
    try:
        pstate = state.read_prepare(home)
        if pstate.attempts_left(v) <= 0:
            return PrepareResult(False, v, f"kerncount {v} couldn't be installed automatically.",
                                 f"retry budget of {state.MAX_ATTEMPTS} used up", step="check")
        refresh = pstate.refresh.get(v, False)
        n = state.record_attempt(v, home)
        log.log_event("prepare-start", f"{v} attempt {n}/{state.MAX_ATTEMPTS}" + (" --no-cache" if refresh else ""),
                      home)
        try:
            ready = _build(rel, home, envs, uv, dl, plat0, refresh, require_stardist, progress, output, cancel, ours)
        except net.Cancelled:
            if ours["created"]:
                rmtree(envs / v)
            state.undo_attempt(v, home)
            log.log_event("prepare-cancelled", v, home)
            return PrepareResult(False, v, "Update cancelled.", cancelled=True, output_tail=tail)
        except _Fail as f:
            removed = rmtree(envs / v) if ours["created"] else True
            if f.refresh:
                state.set_refresh(v, True, home)
            log.log_event("prepare-failed", f"{v} [{f.step}] {f.detail}" + ("" if removed else
                                                                              " (folder not removed)"), home)
            return PrepareResult(False, v, str(f), f.detail, step=f.step, output_tail=tail)
        except Exception as e:  # unexpected: still never leave a half-built folder behind
            if ours["created"]:
                rmtree(envs / v)
            log.log_event("prepare-failed", f"{v} unexpected {type(e).__name__}: {e}", home)
            return PrepareResult(False, v, "The update failed unexpectedly; see update.log.", f"{type(e).__name__}: {e}",
                                 step="unknown", output_tail=tail)

        # READY: point pending at it and tidy up
        try:
            _switch_pending(v, home, envs)
        except Exception as e:
            log.log_event("prepare-failed", f"{v} could not set pending: {e}", home)
            return PrepareResult(False, v, "Could not record the prepared update.", str(e), step="ready",
                                 output_tail=tail)

        def clear(p):
            p.attempts.pop(v, None)
            p.refresh.pop(v, None)
        state.update_prepare(clear, home)
        st = state.read_state(home, envs)
        prune_downloads(home, state.protected_versions(st) | {v})
        log.log_event("ready", f"{v} files_checked={ready.get('files_checked')} selftest={ready.get('selftest')}",
                      home)
        progress("ready")
        return PrepareResult(True, v, f"kerncount {v} is ready. It starts with the next restart.", ready=ready,
                             step="ready", output_tail=tail)
    except Exception as e:  # bookkeeping failed (disk full, lock timeout): report, never crash the GUI thread
        if ours["created"] and state.read_state(home, envs).pending != v:
            rmtree(envs / v)
        log.log_event("prepare-failed", f"{v} bookkeeping {type(e).__name__}: {e}", home)
        return PrepareResult(False, v, "Could not write to the kerncount folder.", f"{type(e).__name__}: {e}",
                             step="unknown", output_tail=tail)
    finally:
        plock.release()


def _switch_pending(v: str, home: Path, envs: Path) -> None:
    """pending := v; a different, older pending version folder that is no longer referenced is deleted (under the
    state lock, so a starting launcher can't switch to it meanwhile)."""
    with state.lock(home):
        before = state.read_state(home, envs)
        state.set_pending(v, home, envs)
        stale = before.pending
        if stale and stale != v and stale not in (before.current, before.old):
            if rmtree(envs / stale):
                log.log_event("removed-superseded", stale, home)


def _fetch_asset(rel, asset: release.Asset, dl: Path, progress, cancel) -> Path:
    """downloads/<v>/<name>: reused when its hash still matches, else (re)downloaded via .part + SHA-256."""
    dest = dl / asset.name
    if dest.is_file():
        progress("verify", detail=asset.name)
        try:
            if (asset.size is None or dest.stat().st_size == asset.size) and \
                    net.sha256_file(dest, cancel) == asset.sha256:
                return dest
        except OSError:
            pass
        dest.unlink(missing_ok=True)
    progress("download", 0, None, asset.name)
    try:
        net.download(release.asset_url(rel, asset.name), dest, asset.sha256, size=asset.size, cancel=cancel,
                     on_progress=lambda d, t: progress("download", d, t, asset.name))
    except net.NetError as e:
        raise _Fail(str(e), e.detail, "download") from None
    except OSError as e:
        raise _Fail("Could not save the download (disk full or folder not writable).", str(e), "download") from None
    return dest


def _build(rel, home, envs, uv, dl, plat0, refresh, require_stardist, progress, output, cancel, ours) -> dict:
    v = rel.version
    target = envs / v
    free = _free_bytes(envs)
    if free is not None and free < MIN_FREE_BYTES:
        raise _Fail("Not enough free disk space for the update (about 3 GB needed).", f"free={free}", "check")
    if not uv.is_file():
        raise _Fail("The kerncount launcher's uv tool is missing; start kerncount from the launcher.",
                    f"uv not found at {uv}", "check")

    if target.exists():
        _remove_leftover(home, envs, v)
    if target.exists():
        raise _Fail("An earlier, unfinished update folder could not be removed; restart the computer and try again.",
                    f"{target} still exists", "check")

    # downloads (verified before use), and the release's latest.json for a later repair
    wheel = _fetch_asset(rel, rel.wheel, dl, progress, cancel)
    lock_asset = rel.lock_for(plat0)
    lock = _fetch_asset(rel, lock_asset, dl, progress, cancel)
    write_json_atomic(dl / "latest.json", rel.raw)
    progress("verify")

    env = uv_env(home)
    py = paths.venv_python(target)

    def step(name, cmd, failure, timeout_key=None):
        progress(name)
        output(f"$ {' '.join(str(c) for c in cmd)}")
        rc, out, err = run_streaming(cmd, env=env, cwd=home, timeout=STEP_TIMEOUT[timeout_key or name],
                                     on_output=output, cancel=cancel)
        if rc != 0:
            detail = " | ".join((err or out)[-8:]) or f"exit {rc}"
            raise _Fail(failure, f"exit {rc}: {detail}", name)
        return out, err

    envs.mkdir(parents=True, exist_ok=True)
    ours["created"] = True  # from here on <envs>/<v> is this attempt's (prepare lock held, not in state.json)
    step("python", [uv, "python", "install", "--managed-python", "--no-bin", "--no-registry", rel.python],
         f"Python {rel.python} could not be installed. Check the internet connection; behind a proxy, ask IT.")
    step("venv", [uv, "venv", "--managed-python", "--python", rel.python, target], "The new environment could not be created.")

    # the lock follows the *new* interpreter's platform, never a guess
    out, _ = step("venv", [py, "-I", "-c", "import sysconfig, platform; print(sysconfig.get_platform()); "
                                           "print(platform.machine())"],
                  "The new environment's Python does not start.", timeout_key="platform")
    lines = [x.strip() for x in out if x.strip()]
    plat = release.platform_key(lines[0], lines[1] if len(lines) > 1 else "") if lines else None
    if plat != plat0:
        asset = rel.lock_for(plat)
        if asset is None:
            raise _Fail(f"This release has no packages for this computer ({plat}).", f"platform {plat}", "venv")
        lock = _fetch_asset(rel, asset, dl, progress, cancel)

    # --no-cache, not --refresh: --refresh keeps an unpacked local wheel uv already has, and on Windows installed
    # files are hard links into that cache, so a damaged file stayed damaged after a --refresh rebuild.
    r = ["--no-cache"] if refresh else []
    step("dependencies", [uv, "pip", "sync", "--python", py, "--require-hashes", *r, lock],
         "Installing the dependencies failed. Check the internet connection; behind a proxy, ask IT.")
    step("kerncount", [uv, "pip", "install", "--python", py, "--no-deps",
                       *(["--reinstall", "--no-cache"] if refresh else []), wheel],
         "Installing kerncount failed.")

    if require_stardist is None:
        require_stardist = stardist_required(home, envs)
    progress("selftest")
    cmd = [py, "-P", "-m", "kerncount.update.finalize", "--lock", lock, "--wheel", wheel]
    if require_stardist:
        cmd.append("--require-stardist")
    output(f"$ {' '.join(str(c) for c in cmd)}")
    rc, out, err = run_streaming(cmd, env=env, cwd=home, timeout=STEP_TIMEOUT["selftest"], on_output=output,
                                 cancel=cancel)
    if rc != 0:
        first = next((x.strip() for x in err if x.strip()), "") or f"The self-test of kerncount {v} failed."
        raise _Fail(first, f"finalize exit {rc}: " + " | ".join(err[-8:]), "selftest", refresh=True)
    ready = state.read_ready(target)
    if ready is None:
        raise _Fail(f"The self-test of kerncount {v} did not complete.", "finalize exited 0 without a valid READY.json",
                    "selftest", refresh=True)
    if ready.get("wheel_sha256") != rel.wheel.sha256:
        raise _Fail(f"The self-test of kerncount {v} did not complete.", "READY.json wheel_sha256 mismatch",
                    "selftest", refresh=True)
    return ready
