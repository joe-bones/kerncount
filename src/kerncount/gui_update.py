"""In-app updates for the web interface (spec .scratch/auto-update/spec.md §5, D1, D5 gate 1, D12, D13).

- Launcher protocol (Contracts "Launcher ⇄ GUI"): ``<home>/started.json`` {version, port, pid} once the server listens
  (only when started by the launcher, ``KERNCOUNT_LAUNCHER``); ``/api/health`` and ``/api/version`` are answered by
  gui.py; "Restart now" ends the server like Quit and exits with code 75.
- Daily check at start (cached, ``kerncount.update.check``), re-evaluated every hour while the GUI runs.
- D1: a newer release whose combined results impact (D13) is ``none`` is prepared in the background without a click
  (setting "Prepare updates automatically", default on) and becomes ``pending``; the launcher switches to it at the
  next start. ``may-change-results`` waits for "Update anyway" after the user saw the tag, the per-release details and
  the workspace projects with locked results (D5 gate 1); "Not now" records the release in ``prepare.json`` declined.
- D12: at most 3 automatic attempts per release (counted by ``prepare``), then a banner "couldn't be installed
  automatically (reason) · Try again · Show log"; Try again resets the budget.
- Source installs (no launcher) are notify-only; development builds are not told about patch releases.

Everything here is standard library (plus ``kerncount.update``), so the GUI still starts instantly.
"""
from __future__ import annotations

import json
import os
import re
import threading
import tomllib
from pathlib import Path

from .tumour import lock_log
from .update import check as check_mod
from .update import log as ulog
from .update import net, paths, release
from .update import prepare as prep
from .update import state as ustate
from .update._fs import read_json, write_json_atomic
from .update.version import compare, is_dev_build, is_newer, is_valid, running_version

STARTED = "started.json"
EXIT_RESTART = 75  # EX_TEMPFAIL: the launcher starts the (new) installed version again
RELEASES_API = f"https://api.github.com/repos/{net.REPO}/releases?per_page=100"  # "Install another version" only
RELEASE_PAGE = f"https://github.com/{net.REPO}/releases/latest"
REEVALUATE = 3600.0  # the hourly loop only reaches the network when the cached check is older than 24 h
MAX_LINES = 2000
TUMOUR = "tumour_volume"  # = gui_tumour.TYPE (experiment type with a locked analysis plan)

# config keys (per-user GUI config, next to the workspace)
CFG_CHECK, CFG_PREPARE = "update_check", "update_prepare"
CFG_ERROR, CFG_FAILED_START, CFG_HOLD = "update_error", "update_failed_start", "update_hold"


# ---------------------------------------------------------------- launcher protocol

def write_started(port: int, home: Path | None = None, version: str | None = None) -> Path | None:
    """``<home>/started.json`` once the HTTP server listens; only when the launcher started us. Atomic (the launcher
    polls it while it is being written)."""
    if paths.launcher_protocol() <= 0:
        return None
    home = Path(home or paths.home_dir())
    try:
        home.mkdir(parents=True, exist_ok=True)
        p = home / STARTED
        write_json_atomic(p, {"version": version or running_version(), "port": int(port), "pid": os.getpid()})
        return p
    except OSError as e:
        ulog.log_event("started-unwritable", str(e), home)
        return None


def health() -> dict:
    return {"ok": True, "version": running_version()}


def rolled_back_env() -> str | None:
    v = (os.environ.get("KERNCOUNT_ROLLED_BACK") or "").strip()
    return v if is_valid(v) else None


# ---------------------------------------------------------------- D5 gate 1: projects with locked results

def _results_lock(prj: Path) -> str:
    """The plan lock the tumour results were built with ("" = no results, or unreadable)."""
    try:
        return lock_log.results_lock(prj)
    except (OSError, ValueError, UnicodeDecodeError):
        return ""


def _etype(prj: Path) -> str:
    try:
        return str((tomllib.loads((prj / "settings.toml").read_text(encoding="utf-8")).get("experiment") or {})
                   .get("type") or "")
    except (OSError, ValueError):
        return ""


def locked_projects(analysis: Path | None, target: str) -> list[dict]:
    """Workspace projects whose locked results were built with another kerncount version than `target`: tumour
    projects with results (stats_long.csv carrying a plan lock). The version that built them comes from their
    provenance.json ("unknown" before 0.5.0)."""
    if not analysis or not Path(analysis).is_dir():
        return []
    out = []
    for prj in sorted(p for p in Path(analysis).iterdir() if p.is_dir() and not p.name.startswith(".")):
        if _etype(prj) != TUMOUR:
            continue
        lock = _results_lock(prj)
        if not lock:
            continue
        prov = read_json(prj / "provenance.json") or {}
        built = str((prov.get("software") or {}).get("kerncount") or "") if isinstance(prov, dict) else ""
        if built == target:
            continue
        out.append(dict(name=prj.name, built_with=built or "unknown", plan_lock=lock,
                        lock_log=(prj / lock_log.LOG).is_file()))
    return out


# ---------------------------------------------------------------- helpers

def _major_minor(v: str) -> tuple[int, int] | None:
    m = re.match(r"v?(\d+)\.(\d+)\.", v or "")
    return (int(m[1]), int(m[2])) if m else None


def _impact_json(imp: release.Impact | None) -> dict | None:
    if imp is None:
        return None
    return dict(value=imp.value, reason=imp.reason,
                releases=[dict(version=e.version, published=e.published, detail=list(e.results_impact_detail))
                          for e in imp.releases])


def _release_json(rel: release.Release | None) -> dict | None:
    if rel is None:
        return None
    return dict(version=rel.version, tag=rel.tag, published=rel.published, notes_md=rel.notes_md,
                results_impact=rel.results_impact, results_impact_detail=list(rel.results_impact_detail),
                min_launcher=rel.min_launcher, installable=rel.installable)


def parse_release_list(data) -> list[dict]:
    """GitHub REST ``/releases``: published, non-pre-release ``vX.Y.Z`` releases, newest first."""
    if not isinstance(data, list):
        raise ValueError("The release list from GitHub is damaged.")
    out = {}
    for r in data:
        if not isinstance(r, dict) or r.get("draft") or r.get("prerelease"):
            continue
        tag = r.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v") or not is_valid(tag[1:]):
            continue
        pub = r.get("published_at") if isinstance(r.get("published_at"), str) else ""
        out[tag[1:]] = dict(version=tag[1:], tag=tag, published=pub[:10])
    return sorted(out.values(), key=lambda d: tuple(int(x) for x in d["version"].split(".")), reverse=True)


# ---------------------------------------------------------------- the updater

class Updater:
    """Update state of one GUI process. `workspace` returns the workspace folder (for gate 1); `read_cfg` /
    `write_cfg(**changes)` access the per-user GUI config."""

    def __init__(self, workspace, read_cfg, write_cfg, *, home: Path | None = None, envs: Path | None = None,
                 uv: Path | None = None, launcher: int | None = None, installed: str | None = None,
                 dev: bool | None = None, platform: str | None = None):
        self.workspace, self.read_cfg, self.write_cfg = workspace, read_cfg, write_cfg
        self.home = Path(home or paths.home_dir())
        self.envs = Path(envs or paths.envs_dir(self.home))
        self.uv = Path(uv or paths.uv_path(self.home))
        self.launcher = paths.launcher_protocol() if launcher is None else launcher
        self.installed = installed or running_version()
        if dev is None:
            dev = is_dev_build() if installed is None else is_dev_build(installed)
        self.dev = dev
        self.platform = platform if platform is not None else release.platform_key()
        self.rolled_back = rolled_back_env()
        self.lock = threading.RLock()
        self.result: check_mod.CheckResult | None = None
        self.checking = False
        self.job: dict | None = None  # the running preparation
        self.last: dict | None = None  # the last finished preparation (this session)
        self.lines: list[str] = []
        self.run_id = 0
        self.auto_tried: set[str] = set()
        self._started = False

    # ------------------------------------------------------------ settings

    @property
    def mode(self) -> str:
        """"launcher" (versioned environments, can install) or "source" (git clone / setup script: notify only)."""
        return "launcher" if self.launcher > 0 else "source"

    def settings(self) -> dict:
        c = self.read_cfg() or {}
        return dict(check=c.get(CFG_CHECK, True) is not False, prepare=c.get(CFG_PREPARE, True) is not False,
                    env_disabled=check_mod.opted_out_by_env())

    def set_settings(self, body: dict) -> dict:
        ch = {}
        for key, cfg in (("check", CFG_CHECK), ("prepare", CFG_PREPARE)):
            if key in body:
                if not isinstance(body[key], bool):
                    raise ValueError(f"{key}: expected true or false")
                ch[cfg] = body[key]
        if ch:
            self.write_cfg(**ch)
        if ch.get(CFG_CHECK) or ch.get(CFG_PREPARE):
            self.check_async()
        return self.settings()

    def _cfg_list(self, key: str) -> list[str]:
        v = (self.read_cfg() or {}).get(key)
        return [x for x in v if is_valid(x)] if isinstance(v, list) else []

    def _cfg_set_member(self, key: str, version: str, member: bool) -> None:
        cur = self._cfg_list(key)
        new = sorted(set(cur) | {version}) if member else [x for x in cur if x != version]
        if new != cur:
            self.write_cfg(**{key: new})

    def _error(self) -> dict | None:
        e = (self.read_cfg() or {}).get(CFG_ERROR)
        return e if isinstance(e, dict) and is_valid(e.get("version")) and isinstance(e.get("message"), str) else None

    def _hold(self) -> str | None:
        h = (self.read_cfg() or {}).get(CFG_HOLD)
        return h if is_valid(h) else None

    # ------------------------------------------------------------ start-up, checks

    def start(self) -> None:
        """At GUI start: note a rollback, check (daily, cached) in the background, re-evaluate every hour."""
        if self._started:
            return
        self._started = True
        if self.rolled_back:
            self._cfg_set_member(CFG_FAILED_START, self.rolled_back, True)  # never auto-prepared again
            ulog.log_event("gui-rolled-back-notice", f"{self.rolled_back} failed to start; on {self.installed}",
                           self.home)
        self.check_async()

        def loop():
            ev = threading.Event()
            while not ev.wait(REEVALUATE):
                self.check_async()
        threading.Thread(target=loop, name="kerncount-update-daily", daemon=True).start()

    def check_async(self, force: bool = False) -> bool:
        with self.lock:
            if self.checking:
                return False
            self.checking = True
        threading.Thread(target=self.check_now, args=(force,), name="kerncount-update-check", daemon=True).start()
        return True

    def check_now(self, force: bool = False) -> check_mod.CheckResult:
        """One (cached unless forced) check, then the automatic preparation if D1 allows it. Never raises."""
        try:
            r = check_mod.check(force=force, enabled=self.settings()["check"], home=self.home,
                                installed=self.installed)
            with self.lock:
                self.result = r
                if not r.from_cache:  # a new daily check: one more automatic attempt (D12)
                    self.auto_tried.clear()
        finally:
            with self.lock:
                self.checking = False
        self.maybe_auto_prepare()
        return r

    def load_cached(self) -> None:
        """The cached result without any network (the page asks before the first check finished)."""
        if self.result is None:
            r = check_mod.check(enabled=False, home=self.home, installed=self.installed)
            with self.lock:
                if self.result is None:
                    self.result = r

    def _impact(self, rel: release.Release) -> release.Impact:
        return release.combined_impact(rel.history, "dev" if self.dev else self.installed, rel.version)

    def _latest(self) -> release.Release | None:
        r = self.result
        return r.release if r else None

    def auto_reason(self, rel: release.Release | None) -> str | None:
        """None when D1 allows preparing `rel` without a click now; otherwise why not."""
        if rel is None or not is_newer(rel.version, self.installed):
            return "no newer release"
        s = self.settings()
        if s["env_disabled"]:
            return "update checks are turned off on this computer (KERNCOUNT_NO_UPDATE_CHECK)"
        if not s["prepare"]:
            return "automatic preparation is off"
        if self.dev:
            return "development build"
        if self.mode != "launcher":
            return "not started by the kerncount launcher"
        why = release.check_release_usable(rel, self.launcher, self.platform)
        if why:
            return why
        if self._impact(rel).value != release.NONE:
            return "may change results"
        if rel.version in self._cfg_list(CFG_FAILED_START):
            return "it failed to start before"
        if self._hold() == self.installed:
            return "an older version was installed on purpose"
        st = ustate.read_state(self.home, self.envs)
        if st.pending == rel.version or st.current == rel.version:
            return "already prepared"
        if ustate.read_prepare(self.home).attempts_left(rel.version) <= 0:
            return "no automatic attempts left"
        if rel.version in self.auto_tried:
            return "already tried in this session"
        return None

    def maybe_auto_prepare(self) -> bool:
        with self.lock:
            rel = self._latest()
            if self.job is not None or self.auto_reason(rel) is not None:
                return False
            self.auto_tried.add(rel.version)
            self._start(rel, user=False)
            return True

    # ------------------------------------------------------------ preparing

    def _start(self, rel: release.Release, user: bool) -> None:
        """Prepare `rel` in a background thread (uv runs at low priority: the user keeps working)."""
        cancel = threading.Event()
        self.run_id += 1
        self.lines = []
        job = dict(version=rel.version, user=user, step="download", label=prep.STEP_LABELS["download"], done=None,
                   total=None, detail="", cancel=cancel, run=self.run_id)
        self.job = job
        self.last = None

        def on_progress(p):
            with self.lock:
                job.update(step=p.step, label=p.label, done=p.done, total=p.total, detail=p.detail)

        def on_output(line):
            with self.lock:
                if job["run"] == self.run_id:
                    self.lines.append(line)

        def run():
            try:
                res = prep.prepare(rel, home=self.home, envs=self.envs, uv=self.uv, on_progress=on_progress,
                                   on_output=on_output, cancel=cancel, launcher=self.launcher)
                last = dict(ok=res.ok, version=res.version, message=res.message, step=res.step,
                            cancelled=res.cancelled, user=user)
            except Exception as e:  # prepare never raises for expected failures; never kill the GUI either
                last = dict(ok=False, version=rel.version, message="The update failed unexpectedly; see update.log.",
                            step="unknown", cancelled=False, user=user)
                ulog.log_event("prepare-failed", f"{rel.version} GUI: {type(e).__name__}: {e}", self.home)
            try:
                if last["ok"]:
                    if (self._error() or {}).get("version") == rel.version:
                        self.write_cfg(**{CFG_ERROR: None})
                elif not last["cancelled"]:
                    self.write_cfg(**{CFG_ERROR: {"version": rel.version, "message": last["message"]}})
            except Exception:
                pass
            with self.lock:
                self.last = last
                self.job = None

        job["thread"] = threading.Thread(target=run, name="kerncount-update-prepare", daemon=True)
        job["thread"].start()

    def _usable(self, rel: release.Release) -> None:
        if self.mode != "launcher":
            raise ValueError("This kerncount was not started by the kerncount launcher, so it can't install updates "
                             "itself; see About for how to update it.")
        why = release.check_release_usable(rel, self.launcher, self.platform)
        if why:
            raise ValueError(why)
        if rel.version == self.installed:
            raise ValueError(f"kerncount {rel.version} is the installed version.")

    def update(self, version: str) -> str:
        """The user's click on the latest release: Update / Update anyway / Try again (resets the D12 budget)."""
        self.load_cached()
        with self.lock:
            rel = self._latest()
            if rel is None or rel.version != version:
                raise ValueError("That release is no longer the latest; check for updates again.")
            if self.job is not None:
                raise ValueError(f"kerncount {self.job['version']} is already being prepared.")
            self._usable(rel)
            self._explicit(rel.version)
            self._start(rel, user=True)
        return f"Preparing kerncount {version} in the background; you can keep working."

    def _explicit(self, v: str) -> None:
        ustate.reset_budget(v, self.home)
        if v in ustate.read_prepare(self.home).declined:
            ustate.set_declined(v, False, self.home)
        self._cfg_set_member(CFG_FAILED_START, v, False)
        self.write_cfg(**{CFG_HOLD: v if compare(v, self.installed) == -1 else None})

    def decline(self, version: str) -> str:
        if not is_valid(version):
            raise ValueError("not a version")
        ustate.set_declined(version, True, self.home)
        ulog.log_event("declined", version, self.home)
        return f"kerncount {version} will not be installed. You can still install it from About."

    def cancel(self) -> str:
        with self.lock:
            if self.job is None:
                return "No update is being prepared."
            self.job["cancel"].set()
        return "Cancelling the update…"

    def stop(self, wait: float = 10.0) -> None:
        """Quit: cancel a running preparation (its partial folder is deleted) and wait a little for it."""
        with self.lock:
            job = self.job
            if job is None:
                return
            job["cancel"].set()
        job["thread"].join(wait)

    def restart_refusal(self) -> str | None:
        if self.mode != "launcher":
            return "Restart works only when kerncount was started from the kerncount launcher; quit and start it again."
        with self.lock:
            if self.job is not None:
                return (f"kerncount {self.job['version']} is still being prepared; wait for it to finish or cancel it "
                        "in About.")
        return None

    # ------------------------------------------------------------ install another version (on demand only)

    def releases(self) -> list[dict]:
        """Every published release from the GitHub REST API (one request, only when the user asks)."""
        try:
            body, _ = net.fetch(RELEASES_API, headers={"Accept": "application/vnd.github+json"}, max_bytes=8 << 20)
            data = json.loads(body.decode("utf-8"))
        except net.NetError as e:
            ulog.log_event("releases-failed", e.detail, self.home)
            raise ValueError(str(e)) from None
        except (ValueError, UnicodeDecodeError):
            raise ValueError("The release list from GitHub is damaged; try again later.") from None
        st = ustate.read_state(self.home, self.envs)
        out = parse_release_list(data)
        for r in out:
            r["installed"] = r["version"] == self.installed
            r["pending"] = r["version"] == st.pending
            r["newer"] = is_newer(r["version"], self.installed)
        return out

    def fetch_release(self, version: str) -> release.Release:
        """latest.json of one release (``<base>/download/v<version>/latest.json``), validated."""
        if not is_valid(version):
            raise ValueError("not a version")
        url = f"{release.releases_base()}/download/v{version}/latest.json"
        try:
            body, _ = release.fetch_manifest(url)
            rel = release.parse_release(body)
        except net.NetError as e:
            ulog.log_event("release-fetch-failed", e.detail, self.home)
            if e.status == 404:
                raise ValueError(f"kerncount {version} has no update information (latest.json), so it can't be "
                                 "installed from here; versions before 0.5.0 need their own launcher.") from None
            raise ValueError(str(e)) from None
        except release.ReleaseError as e:
            ulog.log_event("release-fetch-failed", f"{version}: {e}", self.home)
            raise ValueError(f"The update information of kerncount {version} is damaged; try again later.") from None
        if rel.version != version:
            raise ValueError(f"The update information of kerncount {version} names another version.")
        return rel

    def install_other(self, version: str, confirm: bool) -> str:
        """Prepare any release; it replaces the installed version at the next start. Needs confirm=True (the page
        asked "this replaces the installed version ...")."""
        if not confirm:
            raise ValueError("Confirm that this version replaces the installed version at the next start.")
        if version == self.installed:
            raise ValueError(f"kerncount {version} is the installed version.")
        rel = self.fetch_release(version)
        with self.lock:
            if self.job is not None:
                raise ValueError(f"kerncount {self.job['version']} is already being prepared.")
            self._usable(rel)
            self._explicit(version)
            ulog.log_event("install-other", f"{self.installed} -> {version} (user)", self.home)
            self._start(rel, user=True)
        return (f"Preparing kerncount {version}. It replaces kerncount {self.installed} the next time kerncount "
                "starts (or Restart now).")

    # ------------------------------------------------------------ what the page shows

    def output(self, since: int, run: int | None) -> dict:
        with self.lock:
            if run != self.run_id or since > len(self.lines) or since < 0:
                since = 0
            lines = self.lines[since:since + 1000]
            return dict(run=self.run_id, lines=lines, next=since + len(lines))

    def status(self, since: int = 0, run: int | None = None) -> dict:
        self.load_cached()
        with self.lock:
            r = self.result
            job = {k: v for k, v in self.job.items() if k not in ("cancel", "thread")} if self.job else None
            last = dict(self.last) if self.last else None
            checking = self.checking
        rel = r.release if r else None
        newer = bool(rel and is_newer(rel.version, self.installed))
        impact = self._impact(rel) if newer else None
        st = ustate.read_state(self.home, self.envs)
        pst = ustate.read_prepare(self.home)
        cfg = self.settings()
        ws = self.workspace()
        analysis = Path(ws) / "analysis" if ws else None
        locked = locked_projects(analysis, rel.version) if newer and impact.value != release.NONE else []
        pending = st.pending if st.pending and st.pending != self.installed else None
        err = self._error()
        notices = []
        if self.rolled_back:
            notices.append(dict(kind="rolled-back", level="err", version=self.rolled_back,
                                text=f"Update {self.rolled_back} failed to start; you are back on {self.installed}. "
                                     "Nothing was changed in your projects. update.log has the details.", log=True))
        if net.override_url():
            notices.append(dict(kind="test-source", level="warn", version=net.override_url(),
                                text=f"TEST UPDATE SOURCE: updates come from {net.override_url()}, not GitHub."))
        out = dict(
            installed=self.installed, dev=self.dev, mode=self.mode, launcher=self.launcher, platform=self.platform,
            settings=cfg,
            check=dict(checked_at=r.checked_at if r else None, last_success=r.last_success if r else None,
                       error=r.error if r else None, disabled=r.disabled if r else None, running=checking),
            latest=_release_json(rel), newer=newer, impact=_impact_json(impact),
            # the newest release reported is older than this one: a caching proxy may be serving an old latest.json
            # (prior-art gap 5); About shows it next to the release's `published` date
            latest_stale=bool(rel and not self.dev and is_newer(self.installed, rel.version)),
            declined=bool(rel and rel.version in pst.declined),
            attempts_left=pst.attempts_left(rel.version) if rel else None, max_attempts=ustate.MAX_ATTEMPTS,
            usable=(release.check_release_usable(rel, self.launcher, self.platform) if rel and self.mode == "launcher"
                    else None),
            auto=self.auto_reason(rel) if newer else None,
            pending=pending, current=st.current, preparing=job, last=last, error=err,
            locked_projects=locked, notices=notices, rolled_back=self.rolled_back,
            steps=[[k, prep.STEP_LABELS[k]] for k in prep.STEPS], log_path=str(ulog.log_path(self.home)),
            release_page=RELEASE_PAGE, output=self.output(since, run))
        out["banner"] = self.banner(out, rel, impact, pst)
        return out

    def banner(self, s: dict, rel, impact, pst) -> dict | None:
        """The one banner at the top of every page (or None)."""
        v_inst = self.installed
        if s["preparing"]:
            j = s["preparing"]
            return dict(kind="preparing", version=j["version"], label=j["label"], user=j["user"])
        if s["pending"]:
            return dict(kind="ready", version=s["pending"], restart=self.mode == "launcher")
        last = s["last"]
        if last and not last["ok"] and not last["cancelled"] and (last["user"] or not s["attempts_left"]):
            return dict(kind="failed", version=last["version"], message=last["message"],
                        budget=not last["user"])
        if not s["newer"]:
            return None
        v = rel.version
        if s["attempts_left"] == 0 and self.mode == "launcher" and not s["usable"]:
            msg = s["error"]["message"] if s["error"] and s["error"]["version"] == v else ""
            return dict(kind="failed", version=v, message=msg, budget=True)
        if self.dev and _major_minor(v) == _major_minor(v_inst):
            return None  # development builds are not nagged about patch releases
        base = dict(version=v, installed=v_inst, impact=impact.value)
        if self.mode != "launcher":
            return dict(base, kind="source")
        if not rel.installable:
            return dict(base, kind="notify-only", reason=s["usable"])
        if self.launcher < rel.min_launcher:
            return dict(base, kind="launcher-too-old")
        if s["usable"]:
            return dict(base, kind="notify-only", reason=s["usable"])
        if v in pst.declined:
            return None
        if impact.value != release.NONE:
            return dict(base, kind="may-change")
        if s["auto"] is None or s["auto"] == "already tried in this session":
            return None  # D1: prepared in the background without a click
        return dict(base, kind="available")

    def log_text(self, n: int = 400) -> dict:
        lines = ["\t".join((e["time"], e["actor"], e["event"], e["detail"])) for e in ulog.tail(n, self.home)]
        return dict(path=str(ulog.log_path(self.home)), text="\n".join(lines))
