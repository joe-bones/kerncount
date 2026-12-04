"""Fakes for the updater tests: a local release server (http.server on 127.0.0.1), a release builder, and a fake
uv whose venvs contain a fake python (so prepare() runs its real install sequence without the network)."""
from __future__ import annotations

import hashlib
import json
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLATFORMS = ("windows-x86_64", "macos-arm64", "macos-x86_64")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class ReleaseServer:
    """Serves `root/<path>`; `routes[path]` overrides with a function(handler) or (status, headers, body)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.routes: dict = {}
        self.hits: dict[str, int] = {}
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                server.hits[path] = server.hits.get(path, 0) + 1
                r = server.routes.get(path)
                if callable(r):
                    return r(self)
                if r is not None:
                    status, headers, body = r
                else:
                    f = server.root / path.lstrip("/")
                    if not f.is_file():
                        status, headers, body = 404, {}, b"not found"
                    else:
                        status, headers, body = 200, {}, f.read_bytes()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                if "Content-Length" not in headers:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def make_release(folder: Path, version: str, *, impact: str = "none", history=None, wheel: bytes | None = None,
                 lock: bytes = b"# empty lock\n", min_launcher: int = 2, **extra) -> dict:
    """Publish wheel + locks + latest.json of `version` under `folder` in GitHub's releases layout, which is what
    KERNCOUNT_UPDATE_URL replaces: ``download/v<version>/<name>`` and ``latest/download/latest.json`` (the newest
    call wins, like GitHub's "latest")."""
    tagdir = release_dir(folder, version)
    tagdir.mkdir(parents=True, exist_ok=True)
    wheel = wheel if wheel is not None else f"fake wheel {version}".encode() * 50
    wname = f"kerncount-{version}-py3-none-any.whl"
    (tagdir / wname).write_bytes(wheel)
    files = {"wheel": {"name": wname, "sha256": sha(wheel), "size": len(wheel)}}
    for p in PLATFORMS:
        (tagdir / f"lock-{p}.txt").write_bytes(lock)
        files[f"lock-{p}"] = {"name": f"lock-{p}.txt", "sha256": sha(lock), "size": len(lock)}
    if history is None:
        history = [{"version": version, "published": "2026-12-10", "results_impact": impact,
                    "results_impact_detail": []}]
    doc = {"schema": "kerncount.release/1", "version": version, "tag": f"v{version}", "published": "2026-12-10",
           "results_impact": impact, "results_impact_detail": [], "notes_md": f"## {version}\n- things",
           "min_launcher": min_launcher, "python": "3.12.8", "files": files, "history": history, **extra}
    (tagdir / "latest.json").write_text(json.dumps(doc), encoding="utf-8")
    latest = Path(folder) / "latest" / "download"
    latest.mkdir(parents=True, exist_ok=True)
    (latest / "latest.json").write_text(json.dumps(doc), encoding="utf-8")
    return doc


def release_dir(folder: Path, version: str) -> Path:
    """Where make_release puts the assets of `version` (GitHub: <base>/download/v<version>/)."""
    return Path(folder) / "download" / f"v{version}"


FAKE_UV = r'''#!{python}
# fake uv: logs argv to $FAKE_UV_LOG; behaviour switches via env FAKE_UV_FAIL (step name), FAKE_UV_SLEEP (seconds
# in "pip sync"), FAKE_FINALIZE (ok|hash|selftest|noready).
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
fail = os.environ.get("FAKE_UV_FAIL", "")
if args[:2] == ["python", "install"]:
    sys.exit(1 if fail == "python" else 0)
if args[0] == "venv":
    if fail == "venv":
        sys.exit(1)
    target = Path(args[-1])
    (target / "bin").mkdir(parents=True)
    (target / "pyvenv.cfg").write_text("home = fake\n")
    py = target / "bin" / "python"
    py.write_text("#!/bin/sh\nif [ \"$1\" = \"-I\" ]; then exec {python} \"$@\"; fi\n"
                  "exec {python} {finalize} \"$0\" \"$@\"\n")
    py.chmod(0o755)
    sys.exit(0)
if args[:2] == ["pip", "sync"]:
    print("Resolved 3 packages", flush=True)
    t = float(os.environ.get("FAKE_UV_SLEEP", "0"))
    end = time.time() + t
    while time.time() < end:
        time.sleep(0.05)
    if fail == "sync":
        print("error: hash mismatch for numpy", file=sys.stderr)
        sys.exit(2)
    sys.exit(0)
if args[:2] == ["pip", "install"]:
    sys.exit(1 if fail == "install" else 0)
sys.exit(3)
'''

FAKE_FINALIZE = r'''
# fake "python -P -m kerncount.update.finalize ..." inside a fake venv: argv = [script, <venv python>, -P, -m, ...]
import hashlib, json, os, sys
from pathlib import Path
prefix = Path(sys.argv[1]).parent.parent
args = sys.argv[2:]
assert args[:3] == ["-P", "-m", "kerncount.update.finalize"], args
with open(os.environ["FAKE_UV_LOG"], "a") as fh:
    fh.write(json.dumps(["finalize"] + args[3:]) + "\n")
mode = os.environ.get("FAKE_FINALIZE", "ok")
if mode == "hash":
    print("The new version's files are damaged or incomplete; it will be reinstalled with fresh downloads.",
          file=sys.stderr)
    print("  numpy-2.0.dist-info: numpy/core.py is damaged (hash mismatch)", file=sys.stderr)
    sys.exit(2)
if mode == "selftest":
    print("TensorFlow/StarDist does not work in the new version.", file=sys.stderr)
    sys.exit(3)
if mode == "noready":
    sys.exit(0)
wheel = Path(args[args.index("--wheel") + 1])
lock = Path(args[args.index("--lock") + 1])
doc = {"schema": "kerncount.ready/1", "version": prefix.name, "python": "3.12.8", "platform": "macos-arm64",
       "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
       "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(), "files_checked": 7,
       "selftest": {"classical_count": 12, "stardist": ("--require-stardist" in args) or None},
       "created": "2026-12-02T00:00:00Z"}
(prefix / "READY.json").write_text(json.dumps(doc))
'''


def install_fake_uv(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    fin = folder / "fake_finalize.py"
    fin.write_text(FAKE_FINALIZE, encoding="utf-8")
    uv = folder / "uv"
    uv.write_text(FAKE_UV.replace("{python}", sys.executable).replace("{finalize}", str(fin)), encoding="utf-8")
    uv.chmod(uv.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return uv


def uv_calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]


def write_ready(folder: Path, version: str | None = None, stardist=None) -> None:
    """A READY version folder: READY.json + the venv interpreter (a READY.json alone doesn't count)."""
    folder.mkdir(parents=True, exist_ok=True)
    py = folder / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py.parent.mkdir(parents=True, exist_ok=True)
    py.touch()
    (folder / "READY.json").write_text(json.dumps({
        "schema": "kerncount.ready/1", "version": version or folder.name, "python": "3.12.8",
        "platform": "macos-arm64", "lock_sha256": "0" * 64, "wheel_sha256": "0" * 64, "files_checked": 1,
        "selftest": {"classical_count": 12, "stardist": stardist}, "created": "2026-12-01T00:00:00Z"}), encoding="utf-8")


