"""End-to-end update test (issue 09; spec §9 "End to end", Contracts): the real Go launcher, the real kerncount GUI and
updater, real uv, a real managed Python, a fake release on a local http.server (``KERNCOUNT_UPDATE_URL``).

    uv run --extra test pytest -m slow tests/test_e2e_update.py

What is real: the launcher binary (``go build`` of launcher/ with a release bundle of 0.0.1 embedded, as build.sh
does), the install sequence (uv python install, uv venv, uv pip sync --require-hashes, uv pip install --no-deps,
``kerncount.update.finalize`` with its RECORD check and segmentation self-test), the GUI (``kerncount.cli gui``:
started.json, /api/health, the daily check, D1 auto-prepare, "Restart now" = exit 75), the switch / health check /
rollback / repair / clean-up of the launcher, latest.json from ``scripts/release_manifest.py``.

What is stand-in:
- versions 0.0.1 / 0.0.2 / 0.0.3 are wheels of *this* kerncount source with ``__version__`` patched (built here as
  plain zip files with a correct RECORD, no build backend needed). Variants patch one file (a GUI that crashes at
  start).
- the dependency lock is not the full kerncount lock (TensorFlow is ~600 MB): it is the self-test closure (numpy,
  scipy, pandas, scikit-image, statsmodels, pillow + their dependencies) at the versions pinned in
  ``locks/lock-<platform>.txt``, hashed (``uv pip compile --generate-hashes``) against a local wheelhouse. The locks
  of the two other platforms in latest.json are placeholders (never installed here).
- ``release_manifest.HISTORY_START`` is lowered to 0.0.0 so 0.0.x releases get an impact history.

Network: needed only to fill the cache, once (then every run is offline: uv gets a ``UV_CONFIG_FILE`` with
``no-index`` + ``find-links = [<wheelhouse>]`` and a non-existent Python mirror): the pinned uv from github.com/astral-sh/uv (SHA-256 from launcher/uv.go), the managed
Python archive (``UV_PYTHON_CACHE_DIR``), and ~70 MB of wheels from PyPI (``pip download``). Cache:
``KERNCOUNT_E2E_CACHE`` (default ``.cache/e2e`` in the checkout). Needs Go (``go build``) and uv on PATH.

Isolation: every launcher runs with ``KERNCOUNT_HOME`` (and HOME / USERPROFILE) inside pytest's tmp_path, so the real
kerncount folder and GUI config are never touched; the GUI never opens a browser (``--no-browser``).
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from kerncount.update import release as krelease  # noqa: E402
from update_fakes import ReleaseServer  # noqa: E402

pytestmark = pytest.mark.slow

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "kerncount"
WIN = sys.platform == "win32"
EXE = ".exe" if WIN else ""
PLATFORMS = ("windows-x86_64", "macos-arm64", "macos-x86_64")
SELFTEST_PKGS = ("numpy", "scipy", "pandas", "scikit-image", "statsmodels", "pillow")  # finalize.selftest imports
INSTALL_TIMEOUT = float(os.environ.get("KERNCOUNT_E2E_INSTALL_TIMEOUT", "900"))  # first install / repair
STEP_TIMEOUT = float(os.environ.get("KERNCOUNT_E2E_STEP_TIMEOUT", "300"))  # anything else


# ---------------------------------------------------------------- tools and the offline cache (session)

def _python_version() -> str:
    """The exact Python every release uses (release.yml PYTHON_VERSION)."""
    m = re.search(r'PYTHON_VERSION:\s*"(3\.\d+\.\d+)"', (ROOT / ".github/workflows/release.yml").read_text("utf-8"))
    assert m, "PYTHON_VERSION not found in release.yml"
    return m[1]


def _pinned_uv() -> tuple[str, dict[str, tuple[str, str]]]:
    """uvVersion and uvAssets from launcher/uv.go (the launcher downloads exactly that)."""
    src = (ROOT / "launcher" / "uv.go").read_text("utf-8")
    version = re.search(r'const uvVersion = "([^"]+)"', src)[1]
    assets = {k: (n, s) for k, n, s in re.findall(
        r'"([a-z]+/[a-z0-9]+)":\s*\{(?:Name:\s*)?"([^"]+)",\s*(?:Sha256:\s*)?"([0-9a-f]{64})"', src)}
    # a parse failure must fail loudly: skipping here would turn every scenario into a silent green skip on CI
    assert {"darwin/arm64", "darwin/amd64", "windows/amd64"} <= assets.keys(), f"cannot read uvAssets: {assets}"
    return version, assets


def _goarch() -> str:
    import platform

    m = platform.machine().lower()
    return {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m)


def _run(cmd, *, env=None, timeout=1800, cwd=None) -> subprocess.CompletedProcess:
    p = subprocess.run([str(c) for c in cmd], env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if p.returncode != 0:
        raise AssertionError(f"{' '.join(map(str, cmd))} failed ({p.returncode}):\n{p.stdout[-4000:]}\n"
                             f"{p.stderr[-4000:]}")
    return p


def _clean_env() -> dict:
    """This process's environment without anything that could leak into the launcher, the GUI or uv."""
    drop = ("KERNCOUNT_", "UV_", "PYTHON", "VIRTUAL_ENV", "CONDA", "PIP_")
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}


@pytest.fixture(scope="session")
def tools(tmp_path_factory):
    """Pinned uv, managed Python, wheelhouse, hashed locks: everything installs offline afterwards."""
    if shutil.which("go") is None:
        pytest.skip("Go is needed to build the launcher")
    cache = Path(os.environ.get("KERNCOUNT_E2E_CACHE") or ROOT / ".cache" / "e2e").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    work = tmp_path_factory.mktemp("e2e-tools")
    t = Tools(cache, work)
    t.prepare()
    return t


class Tools:
    def __init__(self, cache: Path, work: Path):
        self.cache, self.work = cache, work
        self.python_version = _python_version()
        self.uv_version, self.uv_assets = _pinned_uv()

    # -- uv
    def _get_uv(self) -> Path:
        goos = "windows" if WIN else "darwin" if sys.platform == "darwin" else "linux"
        key = f"{goos}/{_goarch()}"
        if key not in self.uv_assets:
            pytest.skip(f"the launcher has no pinned uv for {key}")
        name, sha = self.uv_assets[key]
        d = self.cache / f"uv-{self.uv_version}-{goos}-{_goarch()}"
        uv = d / f"uv{EXE}"
        if not uv.is_file():
            url = f"https://github.com/astral-sh/uv/releases/download/{self.uv_version}/{name}"
            try:
                with urllib.request.urlopen(url, timeout=120) as r:
                    data = r.read()
            except OSError as e:  # first run only (then cached)
                pytest.fail(f"downloading the pinned uv needs the network once ({url}): {e}")
            assert hashlib.sha256(data).hexdigest() == sha, f"{name}: SHA-256 differs from launcher/uv.go"
            if name.endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(data)) as z:
                    member = next(m for m in z.namelist() if Path(m).name == uv.name)
                    blob = z.read(member)
            else:
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                    member = next(m for m in tf.getmembers() if Path(m.name).name == uv.name and m.isfile())
                    blob = tf.extractfile(member).read()
            d.mkdir(parents=True, exist_ok=True)
            tmp = uv.with_name(uv.name + ".tmp")
            tmp.write_bytes(blob)
            tmp.chmod(0o755)
            os.replace(tmp, uv)
        return uv

    def uv_env(self, offline: bool = True) -> dict:
        env = _clean_env()
        env.update(UV_NO_CONFIG="1", UV_CACHE_DIR=str(self.cache / "uv-cache"),
                   UV_PYTHON_CACHE_DIR=str(self.cache / "python-archives"),
                   UV_PYTHON_INSTALL_DIR=str(self.cache / "python"),
                   UV_PYTHON_BIN_DIR=str(self.work / "python-bin"))  # never the user's ~/.local/bin
        if offline:
            env.update(UV_OFFLINE="1")
        return env

    def run_env(self) -> dict:
        """uv as the launcher and the GUI run it, but hermetic: packages only from the wheelhouse (uv.toml
        no-index + find-links; there is no environment variable for --no-index, and UV_OFFLINE would forbid the
        --refresh of a repair), Python only from the archive cache (a mirror that does not exist: any download
        attempt fails loudly)."""
        env = self.uv_env(offline=False)
        env.pop("UV_PYTHON_INSTALL_DIR")  # the launcher sets <home>/python itself
        env.update(UV_CONFIG_FILE=str(self.uv_toml), UV_PYTHON_INSTALL_MIRROR="file:///kerncount-e2e-no-mirror")
        return env

    def prepare(self) -> None:
        self.uv = self._get_uv()
        # the managed Python: its archive lands in UV_PYTHON_CACHE_DIR, from where every <home>/python is filled
        _run([self.uv, "python", "install", "--managed-python", "--no-bin", "--no-registry", self.python_version],
             env=self.uv_env(offline=False))
        self.python = Path(_run([self.uv, "python", "find", "--managed-python", self.python_version],
                                env=self.uv_env()).stdout.strip())
        out = _run([self.python, "-I", "-c", "import sysconfig, platform; print(sysconfig.get_platform()); "
                                             "print(platform.machine())"]).stdout.split()
        self.platform = krelease.platform_key(out[0], out[1] if len(out) > 1 else "")
        if self.platform not in PLATFORMS:
            pytest.skip(f"kerncount ships no lock for {self.platform}")
        self.wheelhouse = self._wheelhouse()
        self.locks = {"full": self._lock("full", SELFTEST_PKGS),
                      # finalize's self-test imports statsmodels: missing = exit 3 (self-test failed)
                      "no-statsmodels": self._lock("no-statsmodels", [p for p in SELFTEST_PKGS
                                                                       if p != "statsmodels"])}
        self.launcher_src = self._launcher_src()
        self.uv_toml = self.work / "uv.toml"
        self.uv_toml.write_text(f"no-index = true\nfind-links = [{json.dumps(str(self.wheelhouse))}]\n", encoding="utf-8")

    def _wheelhouse(self) -> Path:
        committed = (ROOT / "locks" / f"lock-{self.platform}.txt").read_text("utf-8")
        pins = sorted(set(re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*==[^\s;\\]+)", committed, re.M)))
        key = hashlib.sha256(("\n".join(pins) + "|" + ",".join(SELFTEST_PKGS) + "|" + self.python_version)
                             .encode()).hexdigest()[:12]
        wh = self.cache / f"wheelhouse-{self.platform}-{key}"
        if (wh / "COMPLETE").is_file():
            return wh
        shutil.rmtree(wh, ignore_errors=True)
        wh.mkdir(parents=True)
        (wh / "constraints.txt").write_text("\n".join(pins) + "\n", encoding="utf-8")
        (wh / "requirements.in").write_text("\n".join(SELFTEST_PKGS) + "\n", encoding="utf-8")
        try:
            # the self-test closure at the committed lock's versions (PyPI), then its wheels
            _run([self.uv, "pip", "compile", wh / "requirements.in", "-c", wh / "constraints.txt", "--python",
                  self.python, "--no-header", "--no-annotate", "-q", "-o", wh / "resolved.txt"],
                 env=self.uv_env(offline=False))
            _run([self.uv, "tool", "run", "--python", self.python, "--from", "pip", "pip", "download", "--no-deps",
                  "--only-binary=:all:", "-q", "-r", wh / "resolved.txt", "-d", wh],
                 env=self.uv_env(offline=False))
        except AssertionError as e:
            pytest.fail(f"filling the wheelhouse needs PyPI once: {e}")
        (wh / "COMPLETE").write_text("ok\n", encoding="utf-8")
        return wh

    def _lock(self, name: str, pkgs) -> Path:
        d = self.work / "locks"
        d.mkdir(exist_ok=True)
        req = d / f"{name}.in"
        req.write_text("\n".join(pkgs) + "\n", encoding="utf-8")
        out = d / f"{name}.txt"
        _run([self.uv, "pip", "compile", req, "--offline", "--no-index", "--find-links", self.wheelhouse,
              "--generate-hashes", "--python", self.python, "-q", "-o", out], env=self.uv_env())
        assert "--hash=sha256:" in out.read_text(encoding="utf-8")
        return out

    def _launcher_src(self) -> Path:
        """A copy of launcher/ (no tests, no bundle): the bundle is filled per build, the checkout stays untouched."""
        d = self.work / "launcher-src"
        d.mkdir()
        for f in (ROOT / "launcher").iterdir():
            if f.suffix == ".go" and not f.name.endswith("_test.go") or f.name == "go.mod":
                shutil.copy2(f, d / f.name)
        (d / "bundle").mkdir()
        return d

    def build_launcher(self, release_dir: Path, out: Path) -> Path:
        """launcher/build.sh's job for one platform: embed latest.json + wheel + locks, then go build."""
        b = self.launcher_src / "bundle"
        for f in b.iterdir():
            f.unlink()
        rel = json.loads((release_dir / "latest.json").read_text(encoding="utf-8"))
        shutil.copy2(release_dir / "latest.json", b / "latest.json")
        for key in ["wheel", *(f"lock-{p}" for p in PLATFORMS)]:
            shutil.copy2(release_dir / rel["files"][key]["name"], b / rel["files"][key]["name"])
        out.parent.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, CGO_ENABLED="0")
        _run(["go", "build", "-trimpath", "-o", out, "."], env=env, cwd=self.launcher_src, timeout=600)
        return out


# ---------------------------------------------------------------- stand-in releases

def _b64(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def build_wheel(out_dir: Path, version: str, patches: dict | None = None) -> Path:
    """kerncount-<version>-py3-none-any.whl from src/kerncount with __version__ patched (+ `patches`: arcname ->
    function(text) -> text). Deterministic (fixed timestamps), with a correct RECORD (finalize re-hashes it)."""
    patches = dict(patches or {})
    files: dict[str, bytes] = {}
    for p in sorted(SRC.rglob("*")):
        if p.is_dir() or "__pycache__" in p.parts or p.suffix == ".pyc" or p.name == ".DS_Store":
            continue
        files["kerncount/" + p.relative_to(SRC).as_posix()] = p.read_bytes()
    init = files["kerncount/__init__.py"].decode()
    files["kerncount/__init__.py"] = re.sub(r'__version__ = "[^"]*"', f'__version__ = "{version}"', init).encode()
    for arc, fn in patches.items():
        files[arc] = fn(files[arc].decode("utf-8")).encode("utf-8")
    di = f"kerncount-{version}.dist-info"
    files[f"{di}/METADATA"] = (f"Metadata-Version: 2.1\nName: kerncount\nVersion: {version}\n"
                               "Summary: kerncount (end-to-end test stand-in)\nRequires-Python: >=3.11\n\n").encode()
    files[f"{di}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: kerncount-e2e\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    files[f"{di}/entry_points.txt"] = b"[console_scripts]\nkerncount = kerncount.cli:main\n"
    record = "".join(f"{a},sha256={_b64(hashlib.sha256(b).digest())},{len(b)}\n" for a, b in files.items())
    files[f"{di}/RECORD"] = (record + f"{di}/RECORD,,\n").encode()
    out = out_dir / f"kerncount-{version}-py3-none-any.whl"
    out_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for a, b in files.items():
            zi = zipfile.ZipInfo(a, date_time=(2026, 1, 1, 0, 0, 0))
            zi.external_attr = 0o644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, b)
    return out


def _release_manifest():
    spec = importlib.util.spec_from_file_location("release_manifest_e2e", ROOT / "scripts" / "release_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up there
    spec.loader.exec_module(mod)
    mod.HISTORY_START = (0, 0, 0)  # the real history starts at 0.5.0; the stand-in versions are 0.0.x
    return mod


def changelog(impacts: dict[str, str]) -> str:
    """CHANGELOG.md with one dated section per version (newest first): impact 'none' or 'may change results'."""
    out = ["# Changelog", ""]
    for v in sorted(impacts, key=lambda s: tuple(map(int, s.split("."))), reverse=True):
        out += [f"## {v} - 2026-12-0{min(9, int(v.split('.')[-1]) + 1)}", "", f"Results impact: {impacts[v]}"]
        if impacts[v] == "may change results":
            out.append(f"- cell_count: nucleus counts may change ({v}, end-to-end test)")
        out += ["", "### What's new", f"- end-to-end test release {v}", ""]
    return "\n".join(out)


def make_release(tools: Tools, folder: Path, version: str, impacts: dict[str, str], *, lock: str = "full",
                 patches: dict | None = None) -> Path:
    """Release assets of `version` in `folder` (wheel, 3 locks, latest.json + SHA256SUMS) as release.yml makes them:
    latest.json by scripts/release_manifest.py from a CHANGELOG with `impacts` (version -> impact, <= version)."""
    folder.mkdir(parents=True, exist_ok=True)
    build_wheel(folder, version, patches)
    for p in PLATFORMS:
        if p == tools.platform:
            shutil.copy2(tools.locks[lock], folder / f"lock-{p}.txt")
        else:
            (folder / f"lock-{p}.txt").write_text(f"# end-to-end test: no packages for {p}\n", encoding="utf-8")
    rm = _release_manifest()
    sections = rm.parse_changelog(changelog(impacts))
    manifest = rm.build_manifest(f"v{version}", sections, folder, tools.python_version)
    (folder / "latest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    (folder / "SHA256SUMS").write_text(rm.sha256sums(folder), encoding="utf-8")
    assert rm.verify_assets(folder) == []
    krelease.parse_release((folder / "latest.json").read_bytes())  # what the GUI accepts
    return folder


def publish(server_root: Path, release_dir: Path, latest: bool = True) -> dict:
    """GitHub's layout under KERNCOUNT_UPDATE_URL: download/<tag>/<asset>, latest/download/latest.json."""
    rel = json.loads((release_dir / "latest.json").read_text(encoding="utf-8"))
    tagdir = server_root / "download" / rel["tag"]
    tagdir.mkdir(parents=True, exist_ok=True)
    for f in release_dir.iterdir():
        shutil.copy2(f, tagdir / f.name)
    if latest:
        (server_root / "latest" / "download").mkdir(parents=True, exist_ok=True)
        shutil.copy2(release_dir / "latest.json", server_root / "latest" / "download" / "latest.json")
    return rel


@pytest.fixture(scope="session")
def base(tools, tmp_path_factory):
    """Release 0.0.1 and a launcher that embeds it (every scenario starts with a first install of 0.0.1)."""
    d = tmp_path_factory.mktemp("e2e-base")
    r1 = make_release(tools, d / "v0.0.1", "0.0.1", {"0.0.1": "none"})
    exe = tools.build_launcher(r1, d / "app" / f"kerncount{EXE}")
    return dict(r1=r1, exe=exe)


# ---------------------------------------------------------------- one isolated kerncount installation

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(url: str, body: dict | None = None, token: str | None = None, timeout: float = 10) -> tuple[int, dict | str]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="GET" if body is None else "POST")
    if token:
        req.add_header("X-Token", token)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _NO_PROXY.open(req, timeout=timeout) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    text = raw.decode("utf-8", "replace")
    try:
        return code, json.loads(text)
    except ValueError:
        return code, text


class Kerncount:
    """One user's machine: <home> + a workspace + the launcher binary, all in tmp_path, plus a release server."""

    def __init__(self, tools: Tools, base: dict, tmp: Path):
        self.tools, self.tmp = tools, tmp
        self.home = tmp / "h"  # short names: Windows paths stay < 260 characters
        self.envs = self.home / "versions"
        self.user = tmp / "u"  # HOME / USERPROFILE: the GUI config (~/.kerncount_gui.json) lands here
        self.ws = tmp / "w"
        (self.ws / "data" / "exp1").mkdir(parents=True)
        self.user.mkdir()
        self.app = tmp / "a"
        self.app.mkdir()
        self.exe = self.app / base["exe"].name
        shutil.copy2(base["exe"], self.exe)
        self.home.mkdir()
        # the pinned uv the launcher would download from GitHub on a first start (same version and file)
        shutil.copy2(tools.uv, self.home / f"uv{EXE}")
        (self.home / f"uv{EXE}").chmod(0o755)
        self.server_root = tmp / "s"
        self.server_root.mkdir()
        self.server = ReleaseServer(self.server_root)
        publish(self.server_root, base["r1"])
        self.update_url = self.server.base
        self.gui_port = _free_port()
        self.proc: subprocess.Popen | None = None
        self.log = tmp / "launcher-output.txt"
        self.token_cache: dict[int, str] = {}
        self.gui_pid: int | None = None  # the GUI process that answered last; a new start must be another one
        self.extra_env: dict[str, str] = {}

    # -- environment and process
    def env(self) -> dict:
        env = self.tools.run_env()
        env.update(KERNCOUNT_HOME=str(self.home), KERNCOUNT_UPDATE_URL=self.update_url,
                   HOME=str(self.user), USERPROFILE=str(self.user))
        if not WIN:
            env["BROWSER"] = "true"  # belt and braces: --no-browser is passed anyway
        env.update(self.extra_env)
        return env

    def start(self) -> None:
        assert self.proc is None or self.proc.poll() is not None, "launcher already running"
        kw: dict = {}
        if WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True  # one process group: launcher, GUI, jobs, uv (killed together)
        out = open(self.log, "ab")
        out.write(f"\n===== launcher start {time.strftime('%H:%M:%S')} =====\n".encode())
        out.flush()
        self.proc = subprocess.Popen([str(self.exe), str(self.ws), "--no-browser", "--port", str(self.gui_port)],
                                     cwd=self.app, env=self.env(), stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, **kw)
        out.close()
        self.token_cache.clear()

    def kill(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        if WIN:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)], capture_output=True)
        else:
            with contextlib.suppress(OSError):
                os.killpg(self.proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(30)

    def close(self) -> None:
        self.kill()
        self.server.close()

    def wait_exit(self, timeout: float = STEP_TIMEOUT) -> int:
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"the launcher did not exit within {timeout:.0f} s\n{self.diagnostics()}") from None

    # -- what happened
    def diagnostics(self) -> str:
        out = self.log.read_text("utf-8", "replace")[-6000:] if self.log.exists() else ""
        ulog = (self.home / "update.log").read_text("utf-8", "replace")[-6000:] if (self.home / "update.log").exists() else ""
        st = (self.home / "state.json").read_text("utf-8", "replace") if (self.home / "state.json").exists() else ""
        return f"--- launcher output ---\n{out}\n--- update.log ---\n{ulog}\n--- state.json ---\n{st}"

    def wait_for(self, what: str, fn, timeout: float = STEP_TIMEOUT, interval: float = 0.25):
        end = time.monotonic() + timeout
        while True:
            try:
                v = fn()
            except (OSError, ValueError, KeyError):
                v = None
            if v:
                return v
            if self.proc is not None and self.proc.poll() is not None and not what.startswith("exit"):
                raise AssertionError(f"launcher exited ({self.proc.returncode}) while waiting for: {what}\n"
                                     f"{self.diagnostics()}")
            if time.monotonic() > end:
                raise AssertionError(f"timed out after {timeout:.0f} s waiting for: {what}\n{self.diagnostics()}")
            time.sleep(interval)

    def state(self) -> dict:
        return json.loads((self.home / "state.json").read_text("utf-8"))

    def prepare_json(self) -> dict:
        p = self.home / "prepare.json"
        return json.loads(p.read_text("utf-8")) if p.exists() else {}

    def log_lines(self) -> list[list[str]]:
        p = self.home / "update.log"
        return [x.split("\t") for x in p.read_text("utf-8").splitlines()] if p.exists() else []

    def logged(self, actor: str, event: str, detail_part: str = "") -> bool:
        return any(len(x) == 4 and x[1] == actor and x[2] == event and detail_part in x[3] for x in self.log_lines())

    def version_folders(self) -> list[str]:
        return sorted(p.name for p in self.envs.iterdir() if krelease.is_valid(p.name)) if self.envs.exists() else []

    # -- the GUI
    def healthy(self, version: str, new: bool = False) -> int | None:
        """started.json names `version` and /api/health answers for it: the port. new: only a GUI process other than
        the last one seen (right after "Restart now" or Quit the old server still answers for a moment)."""
        s = json.loads((self.home / "started.json").read_text("utf-8"))
        if s.get("version") != version or (new and s.get("pid") == self.gui_pid):
            return None
        code, h = http(f"http://127.0.0.1:{s['port']}/api/health", timeout=3)
        if code == 200 and isinstance(h, dict) and h.get("version") == version:
            if s.get("pid") != self.gui_pid:
                self.gui_pid = s.get("pid")
                self.token_cache.clear()  # a new server has a new token
            return s["port"]
        return None

    def wait_healthy(self, version: str, timeout: float = STEP_TIMEOUT) -> int:
        """A newly started GUI of `version` is up (after start(), restart() or a rollback / repair)."""
        return self.wait_for(f"kerncount {version} healthy", lambda: self.healthy(version, new=True), timeout)

    def token(self, port: int) -> str:
        if port not in self.token_cache:
            code, html = http(f"http://127.0.0.1:{port}/")
            assert code == 200, html
            self.token_cache[port] = re.search(r'name="kerncount-token" content="([^"]+)"', html)[1]
        return self.token_cache[port]

    def api(self, port: int, path: str, body: dict | None = None):
        return http(f"http://127.0.0.1:{port}{path}", body, self.token(port), timeout=30)

    def status(self, port: int) -> dict:
        code, s = self.api(port, "/api/update/status")
        assert code == 200, s
        return s

    def check_done(self, port: int) -> dict | None:
        """The GUI's first update check finished (and with it the D1 decision): its status, else None."""
        s = self.status(port)
        return s if s["check"]["checked_at"] and not s["check"]["running"] else None

    def restart(self, port: int) -> None:
        code, res = self.api(port, "/api/update/restart", {})
        assert code == 200, res
        self.token_cache.clear()  # the next server has a new token

    def quit(self, port: int) -> int:
        code, res = self.api(port, "/api/quit", {})
        assert code == 200, res
        return self.wait_exit()

    def first_start(self) -> int:
        """Start the launcher on an empty <home>: it installs the embedded 0.0.1 and starts it."""
        self.start()
        port = self.wait_healthy("0.0.1", INSTALL_TIMEOUT)
        assert self.logged("launcher", "installed", "0.0.1")
        assert self.state()["current"] == "0.0.1"
        return port

    def site_file(self, version: str, rel: str) -> Path:
        hits = list((self.envs / version).glob(f"**/site-packages/kerncount/{rel}"))
        assert len(hits) == 1, hits
        return hits[0]


@pytest.fixture
def kc(tools, base, tmp_path):
    k = Kerncount(tools, base, tmp_path)
    try:
        yield k
    finally:
        k.close()


def assert_isolated(kc: Kerncount) -> None:
    """Nothing escaped <home>: no python3.X put on the (fake) user's PATH by uv python install (--no-bin)."""
    bins = kc.tools.work / "python-bin"
    assert not bins.exists() or not any(bins.iterdir()), list(bins.iterdir())
    assert not (kc.user / ".local" / "bin").exists()


def _crash_at_start(text: str) -> str:
    """cli.py of a version whose GUI dies at start (after finalize passed: the self-test does not start the GUI)."""
    new = re.sub(r"def cmd_gui\(a\):\r?\n", "def cmd_gui(a):\n    sys.exit('end-to-end test: this version crashes at start')\n",
                 text, count=1)  # \r?: a Windows checkout may have CRLF line ends
    assert new != text
    return new


# ---------------------------------------------------------------- the scenarios

def test_update_end_to_end(kc, tools, tmp_path):
    """install 0.0.1 -> the GUI prepares 0.0.2 by itself (impact none, D1) -> Restart now (exit 75) -> the launcher
    switches, 0.0.2 passes its health check, 0.0.1 and downloads/0.0.1 are deleted."""
    publish(kc.server_root, make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"}))
    port = kc.first_start()
    r1 = json.loads((kc.envs / "0.0.1" / "READY.json").read_text(encoding="utf-8"))
    assert r1["platform"] == tools.platform and r1["selftest"]["classical_count"] >= 9 and r1["files_checked"] > 1000

    # D1: prepared in the background without a click
    kc.wait_for("0.0.2 pending", lambda: kc.state()["pending"] == "0.0.2")
    assert kc.version_folders() == ["0.0.1", "0.0.2"]
    r2 = json.loads((kc.envs / "0.0.2" / "READY.json").read_text(encoding="utf-8"))
    assert r2["wheel_sha256"] == json.loads((tmp_path / "r2" / "latest.json").read_text(encoding="utf-8"))["files"]["wheel"]["sha256"]
    assert kc.server.hits.get("/download/v0.0.2/kerncount-0.0.2-py3-none-any.whl") == 1
    assert kc.server.hits.get(f"/download/v0.0.2/lock-{tools.platform}.txt") == 1
    assert (kc.home / "downloads" / "0.0.2" / "latest.json").is_file()
    s = kc.status(port)
    assert s["banner"] == {"kind": "ready", "version": "0.0.2", "restart": True}
    assert any(n["kind"] == "test-source" for n in s["notices"])  # KERNCOUNT_UPDATE_URL is visible

    kc.restart(port)
    port2 = kc.wait_healthy("0.0.2")
    assert port2 == port  # restarted with --no-browser --port <same>: the open tab reloads itself
    kc.wait_for("0.0.1 deleted after the health check",
                lambda: kc.version_folders() == ["0.0.2"] and kc.state()["old"] is None)
    st = kc.state()
    assert (st["current"], st["pending"], st["old"]) == ("0.0.2", None, None)
    kc.wait_for("downloads/0.0.1 deleted", lambda: not (kc.home / "downloads" / "0.0.1").exists())
    assert (kc.home / "downloads" / "0.0.2" / "latest.json").is_file()  # kept for repair
    for ev, detail in [("restart", "0.0.1"), ("switch", "0.0.1 -> 0.0.2"), ("healthy", "0.0.2"),
                       ("old-deleted", "0.0.1")]:
        assert kc.logged("launcher", ev, detail), (ev, kc.diagnostics())
    assert kc.logged("gui", "ready", "0.0.2") and kc.logged("gui", "pending", "-> 0.0.2")
    assert kc.status(port2)["installed"] == "0.0.2" and kc.status(port2)["banner"] is None
    assert kc.quit(port2) == 0
    assert_isolated(kc)


def test_corrupted_wheel_is_rejected(kc, tools, tmp_path):
    """The served wheel does not match latest.json: download refused, nothing built, nothing pending."""
    r2 = make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"})
    whl = r2 / "kerncount-0.0.2-py3-none-any.whl"
    publish(kc.server_root, r2)
    served = kc.server_root / "download" / "v0.0.2" / whl.name
    data = bytearray(served.read_bytes())
    data[len(data) // 2] ^= 0xFF
    served.write_bytes(bytes(data))
    port = kc.first_start()
    kc.wait_for("prepare failed", lambda: kc.logged("gui", "prepare-failed", "0.0.2 [download]"))
    assert kc.logged("gui", "prepare-failed", "!= expected")
    assert kc.state()["pending"] is None
    assert kc.version_folders() == ["0.0.1"]
    dl = kc.home / "downloads" / "0.0.2"
    assert not (dl / whl.name).exists() and not (dl / (whl.name + ".part")).exists()
    assert kc.prepare_json()["attempts"] == {"0.0.2": 1}
    s = kc.status(port)
    assert s["last"]["ok"] is False and "checksum" in s["last"]["message"]
    assert kc.healthy("0.0.1")  # the running version is untouched
    assert kc.quit(port) == 0


def test_finalize_failure_is_not_switched(kc, tools, tmp_path):
    """0.0.2's lock lacks statsmodels: finalize's self-test fails (exit 3), so no READY.json, the folder is deleted,
    a restart stays on 0.0.1, and the attempt at that start bypasses the uv cache (--no-cache)."""
    publish(kc.server_root, make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"},
                                         lock="no-statsmodels"))
    port = kc.first_start()
    kc.wait_for("prepare failed", lambda: kc.logged("gui", "prepare-failed", "0.0.2 [selftest]"))
    assert kc.logged("gui", "prepare-failed", "finalize exit 3")
    assert kc.state()["pending"] is None
    kc.wait_for("failed folder removed", lambda: kc.version_folders() == ["0.0.1"])
    assert kc.prepare_json()["refresh"] == {"0.0.2": True}
    assert "self-test" in kc.status(port)["last"]["message"].lower() or \
        "library" in kc.status(port)["last"]["message"].lower()
    kc.restart(port)
    port = kc.wait_healthy("0.0.1")
    assert kc.state()["current"] == "0.0.1" and not kc.logged("launcher", "switch")
    # D12: one automatic attempt per start, and after a failed finalize the next one bypasses uv's cache
    kc.wait_for("attempt 2 with --no-cache", lambda: kc.logged("gui", "prepare-start", "0.0.2 attempt 2/3 --no-cache"))
    assert kc.quit(port) == 0  # Quit cancels the running attempt (its folder is deleted, the budget kept)
    assert kc.version_folders() == ["0.0.1"] and kc.state()["pending"] is None


def test_new_version_crashing_at_start_is_rolled_back(kc, tools, tmp_path):
    """0.0.2 passes finalize but its GUI dies at start: the launcher goes back to 0.0.1 (KERNCOUNT_ROLLED_BACK), deletes
    0.0.2, and the GUI shows the notice and does not prepare 0.0.2 again by itself."""
    publish(kc.server_root, make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"},
                                         patches={"kerncount/cli.py": _crash_at_start}))
    port = kc.first_start()
    kc.wait_for("0.0.2 pending", lambda: kc.state()["pending"] == "0.0.2")
    kc.restart(port)
    port = kc.wait_healthy("0.0.1")
    assert kc.logged("launcher", "switch", "0.0.1 -> 0.0.2")
    assert kc.logged("launcher", "start-failed", "0.0.2")
    assert kc.logged("launcher", "rollback", "0.0.2 failed to start; back on 0.0.1")
    st = kc.state()
    assert (st["current"], st["pending"], st["old"]) == ("0.0.1", None, None)
    kc.wait_for("0.0.2 folder deleted", lambda: kc.version_folders() == ["0.0.1"])
    s = kc.wait_for("first check after the rollback", lambda: kc.check_done(port))
    assert any(n["kind"] == "rolled-back" and n["version"] == "0.0.2" for n in s["notices"])
    assert s["rolled_back"] == "0.0.2" and s["auto"] == "it failed to start before"
    cfg = json.loads((kc.user / ".kerncount_gui.json").read_text(encoding="utf-8"))
    assert cfg["update_failed_start"] == ["0.0.2"]
    time.sleep(2)
    assert kc.version_folders() == ["0.0.1"] and kc.state()["pending"] is None  # not prepared again
    assert kc.quit(port) == 0


def test_both_broken_are_repaired(kc, tools, tmp_path):
    """0.0.2 crashes at start and 0.0.1 got damaged meanwhile: rollback to 0.0.1, which fails too, so the launcher
    repairs 0.0.1 once (fresh folder from downloads/0.0.1, uv --no-cache, finalize) and starts it (D3).

    Hard links on every platform: uv's default on Windows, where installed files share their bytes with uv's cache,
    so the damage below is also damage to the cache. A repair that reused the cache (--refresh) reinstalled it."""
    kc.extra_env["UV_LINK_MODE"] = "hardlink"
    publish(kc.server_root, make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"},
                                         patches={"kerncount/cli.py": _crash_at_start}))
    port = kc.first_start()
    kc.wait_for("0.0.2 pending", lambda: kc.state()["pending"] == "0.0.2")
    gui_py = kc.site_file("0.0.1", "gui.py")
    good = gui_py.read_bytes()
    gui_py.write_bytes(b"this is not Python (damaged on disk)\n")  # the running GUI has it loaded already
    kc.restart(port)
    port = kc.wait_healthy("0.0.1", INSTALL_TIMEOUT)
    for ev, detail in [("rollback", "0.0.2 failed to start"), ("start-failed", "0.0.1"), ("repair-start", "0.0.1"),
                       ("repaired", "0.0.1")]:
        assert kc.logged("launcher", ev, detail), (ev, kc.diagnostics())
    assert kc.site_file("0.0.1", "gui.py").read_bytes() == good
    st = kc.state()
    assert (st["current"], st["pending"], st["old"]) == ("0.0.1", None, None)
    kc.wait_for("0.0.2 folder deleted", lambda: kc.version_folders() == ["0.0.1"])
    assert kc.quit(port) == 0


def test_may_change_results_waits_for_the_click(kc, tools, tmp_path):
    """A 'may change results' release is never prepared without a click; after "Update anyway" it is."""
    publish(kc.server_root, make_release(tools, tmp_path / "r2", "0.0.2",
                                         {"0.0.2": "may change results", "0.0.1": "none"}))
    port = kc.first_start()
    s = kc.wait_for("first check", lambda: kc.check_done(port))
    assert s["newer"] and s["latest"]["version"] == "0.0.2"
    assert s["auto"] == "may change results" and s["banner"]["kind"] == "may-change"
    assert [r["version"] for r in s["impact"]["releases"]] == ["0.0.2"]
    time.sleep(3)
    assert not (kc.home / "downloads" / "0.0.2").exists() and kc.version_folders() == ["0.0.1"]
    assert not any("/v0.0.2/kerncount-" in p for p in kc.server.hits)

    code, res = kc.api(port, "/api/update/prepare", {"version": "0.0.2"})
    assert code == 200, res
    kc.wait_for("0.0.2 pending", lambda: kc.state()["pending"] == "0.0.2")
    kc.restart(port)
    port = kc.wait_healthy("0.0.2")
    kc.wait_for("0.0.1 deleted", lambda: kc.version_folders() == ["0.0.2"])
    assert kc.quit(port) == 0


def test_skipped_release_impact_is_combined(kc, tools, tmp_path):
    """0.0.1 -> 0.0.3 (impact none) over a skipped 0.0.2 that may change results: the jump as a whole may change
    results (D13), so nothing is prepared without a click."""
    impacts = {"0.0.3": "none", "0.0.2": "may change results", "0.0.1": "none"}
    r3 = make_release(tools, tmp_path / "r3", "0.0.3", impacts)
    assert json.loads((r3 / "latest.json").read_text(encoding="utf-8"))["results_impact"] == "none"
    publish(kc.server_root, r3)
    port = kc.first_start()
    s = kc.wait_for("first check", lambda: kc.check_done(port))
    assert s["latest"]["version"] == "0.0.3" and s["latest"]["results_impact"] == "none"
    assert s["impact"]["value"] == "may-change-results"
    assert [r["version"] for r in s["impact"]["releases"]] == ["0.0.2"]
    assert s["auto"] == "may change results" and s["banner"]["kind"] == "may-change"
    time.sleep(3)
    assert kc.version_folders() == ["0.0.1"] and not (kc.home / "downloads" / "0.0.3").exists()
    assert kc.quit(port) == 0


def test_offline_is_silent(kc, tools):
    """No release server at all: the first install still works (everything it needs is embedded), the check fails
    quietly (update-check.json + update.log), no banner, nothing prepared."""
    kc.server.close()
    kc.update_url = f"http://127.0.0.1:{_free_port()}"  # nothing listens there
    port = kc.first_start()
    s = kc.wait_for("first check", lambda: kc.check_done(port))
    assert s["check"]["error"] and "github" in s["check"]["error"].lower()
    assert s["banner"] is None and not s["newer"]
    assert kc.logged("gui", "check-failed")
    cache = json.loads((kc.home / "update-check.json").read_text(encoding="utf-8"))
    assert cache["error"] and "release" not in cache
    assert kc.version_folders() == ["0.0.1"] and kc.state()["pending"] is None
    assert kc.quit(port) == 0


def test_restart_refused_while_a_job_or_a_preparation_runs(kc, tools, tmp_path):
    """"Restart now" is refused while the update is still being prepared and while an analysis job runs; afterwards
    it works."""
    r2 = make_release(tools, tmp_path / "r2", "0.0.2", {"0.0.2": "none", "0.0.1": "none"})
    publish(kc.server_root, r2)
    whl = "/download/v0.0.2/kerncount-0.0.2-py3-none-any.whl"
    gate = threading.Event()
    blob = (r2 / Path(whl).name).read_bytes()

    def slow_wheel(h):  # the download of the wheel hangs until the test lets it go
        gate.wait(STEP_TIMEOUT)
        h.send_response(200)
        h.send_header("Content-Length", str(len(blob)))
        h.end_headers()
        h.wfile.write(blob)
    kc.server.routes[whl] = slow_wheel
    port = kc.first_start()
    kc.wait_for("preparing 0.0.2", lambda: (kc.status(port)["preparing"] or {}).get("version") == "0.0.2")
    code, res = kc.api(port, "/api/update/restart", {})
    assert code == 400 and "being prepared" in res["error"], res
    assert kc.healthy("0.0.1")
    gate.set()
    kc.wait_for("0.0.2 pending", lambda: kc.state()["pending"] == "0.0.2")
    kc.wait_for("preparation finished", lambda: kc.status(port)["preparing"] is None)

    code, res = kc.api(port, "/api/start", {"experiment": "exp1", "action": "init", "options": {}})
    assert code == 200, res
    code, res = kc.api(port, "/api/update/restart", {})  # the job's Python is still starting up
    assert code == 400 and "job is running" in res["error"], res
    assert kc.healthy("0.0.1") and kc.state()["current"] == "0.0.1"

    def restarted():
        code, res = kc.api(port, "/api/update/restart", {})
        return code == 200
    kc.wait_for("restart accepted once the job ended", restarted)
    kc.token_cache.clear()
    port = kc.wait_healthy("0.0.2")
    assert kc.quit(port) == 0


def test_garbage_state_json_is_recovered(kc, tools):
    """state.json damaged: the launcher uses state.json.bak; both damaged: it rebuilds the state from the READY
    version folders (D3). Never a reinstall."""
    port = kc.first_start()
    assert kc.quit(port) == 0
    assert (kc.home / "state.json.bak").is_file()

    (kc.home / "state.json").write_bytes(b"\x00{not json at all")
    kc.start()
    port = kc.wait_healthy("0.0.1")
    assert kc.logged("launcher", "state-recovered", "state.json.bak")
    assert kc.state()["current"] == "0.0.1"  # rewritten valid
    assert kc.quit(port) == 0

    (kc.home / "state.json").write_text('{"schema": "kerncount.state/1", "current": "../../etc"}', encoding="utf-8")
    (kc.home / "state.json.bak").write_text("garbage", encoding="utf-8")
    kc.start()
    port = kc.wait_healthy("0.0.1")
    assert kc.logged("launcher", "state-recovered", "reconstructed")
    assert kc.state()["current"] == "0.0.1"
    assert sum(1 for x in kc.log_lines() if x[2] == "install-start") == 1  # only the first install
    assert kc.quit(port) == 0
