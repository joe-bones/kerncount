"""prepare (download, verify, install sequence via a fake uv, pending) and finalize (D2 RECORD check on real
installed files, D11 self-test, READY.json). No network beyond a local http.server."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import types
import threading
import time
from pathlib import Path

import pytest

from kerncount.update import finalize, log, paths, prepare, release, state
from kerncount.update.selftest import IMAGE, make_image
from update_fakes import ReleaseServer, install_fake_uv, make_release, release_dir, sha, uv_calls, write_ready

SRC = Path(__file__).resolve().parents[1] / "src"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake uv/python are POSIX scripts")


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    envs = home / "versions"
    envs.mkdir(parents=True)
    srv = ReleaseServer(tmp_path / "srv")
    uv = install_fake_uv(tmp_path / "fakeuv")
    monkeypatch.setenv("KERNCOUNT_HOME", str(home))
    monkeypatch.setenv("KERNCOUNT_ENVS", str(envs))
    monkeypatch.setenv("KERNCOUNT_UV", str(uv))
    monkeypatch.setenv("KERNCOUNT_LAUNCHER", "2")
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", srv.base + "/rel")
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.log"))
    for k in ("FAKE_UV_FAIL", "FAKE_UV_SLEEP", "FAKE_FINALIZE"):
        monkeypatch.delenv(k, raising=False)
    # current version 0.5.0 is installed and READY (StarDist not tested there)
    write_ready(envs / "0.5.0")
    (home / "state.json").write_text(json.dumps({"schema": "kerncount.state/1", "current": "0.5.0",
                                                 "pending": None, "old": None, "legacy": None}), encoding="utf-8")

    class E:
        pass

    e = E()
    e.home, e.envs, e.srv, e.uv, e.log = home, envs, srv, uv, tmp_path / "uv.log"
    e.release = lambda v="0.5.1", **kw: release.parse_release(make_release(srv.root / "rel", v, **kw))
    yield e
    srv.close()


def _prep(e, rel, **kw):
    kw.setdefault("require_stardist", False)
    return prepare.prepare(rel, home=e.home, envs=e.envs, uv=e.uv, **kw)


# ---------------------------------------------------------------- happy path

@posix_only
def test_prepare_happy_path(env):
    rel = env.release()
    steps, lines = [], []
    r = _prep(env, rel, on_progress=steps.append, on_output=lines.append)
    assert r.ok, (r.message, r.detail)
    assert state.read_ready(env.envs / "0.5.1")["wheel_sha256"] == rel.wheel.sha256
    st = state.read_state(env.home, env.envs)
    assert (st.current, st.pending) == ("0.5.0", "0.5.1")
    dl = env.home / "downloads" / "0.5.1"
    assert (dl / rel.wheel.name).is_file()
    assert (dl / rel.lock_for(release.platform_key()).name).is_file()
    assert json.loads((dl / "latest.json").read_text(encoding="utf-8"))["version"] == "0.5.1"
    assert not list(dl.glob("*.part"))
    calls = uv_calls(env.log)
    # never a system Python (amendment); nothing outside <home>: no python3.12 on PATH, no Windows registry entry
    assert calls[0] == ["python", "install", "--managed-python", "--no-bin", "--no-registry", "3.12.8"]
    assert calls[1][:4] == ["venv", "--managed-python", "--python", "3.12.8"] and calls[1][4] == str(env.envs / "0.5.1")
    py = str(env.envs / "0.5.1" / "bin" / "python")
    assert calls[2][:5] == ["pip", "sync", "--python", py, "--require-hashes"] and "--no-cache" not in calls[2]
    assert calls[3][:5] == ["pip", "install", "--python", py, "--no-deps"] and "--reinstall" not in calls[3]
    assert calls[4][0] == "finalize" and "--require-stardist" not in calls[4]
    seen = [p.step for p in steps]
    for s in ("download", "verify", "python", "venv", "dependencies", "kerncount", "selftest", "ready"):
        assert s in seen
    assert any("Resolved 3 packages" in x for x in lines)  # uv output is streamed
    assert state.read_prepare(env.home).attempts == {}
    assert [e["event"] for e in log.tail(home=env.home)][-1] == "ready"


@posix_only
def test_prepare_requires_stardist_when_current_had_it(env):
    write_ready(env.envs / "0.5.0", stardist=True)
    r = prepare.prepare(env.release(), home=env.home, envs=env.envs, uv=env.uv)
    assert r.ok and "--require-stardist" in uv_calls(env.log)[-1]
    assert r.ready["selftest"]["stardist"] is True


@posix_only
def test_prepare_already_ready_folder_just_sets_pending(env):
    rel = env.release()
    write_ready(env.envs / "0.5.1")
    r = _prep(env, rel)
    assert r.ok and not uv_calls(env.log)
    assert state.read_state(env.home, env.envs).pending == "0.5.1"


# ---------------------------------------------------------------- downloads

@posix_only
def test_prepare_corrupted_wheel_rejected(env):
    rel = env.release()
    w = release_dir(env.srv.root / "rel", rel.version) / rel.wheel.name
    w.write_bytes(w.read_bytes()[:-1] + b"X")  # damaged on the server / in transit
    r = _prep(env, rel)
    assert not r.ok and r.step == "download" and "checksum mismatch" in r.message
    dl = env.home / "downloads" / "0.5.1"
    assert not (dl / rel.wheel.name).exists() and not list(dl.glob("*.part"))
    assert not (env.envs / "0.5.1").exists() and not uv_calls(env.log)
    assert state.read_state(env.home, env.envs).pending is None
    assert state.read_prepare(env.home).attempts == {"0.5.1": 1}
    assert any(e["event"] == "prepare-failed" for e in log.tail(home=env.home))


@posix_only
def test_prepare_truncated_download(env):
    rel = env.release()
    body = (release_dir(env.srv.root / "rel", rel.version) / rel.wheel.name).read_bytes()
    env.srv.routes[f"/rel/download/{rel.tag}/{rel.wheel.name}"] = (200, {"Content-Length": str(len(body))}, body[: len(body) // 2])
    r = _prep(env, rel)
    assert not r.ok and r.step == "download"
    assert not list((env.home / "downloads" / "0.5.1").glob("*.part"))


@posix_only
def test_prepare_reuses_verified_download_and_replaces_damaged_one(env):
    rel = env.release()
    dl = env.home / "downloads" / "0.5.1"
    dl.mkdir(parents=True)
    shutil.copy(release_dir(env.srv.root / "rel", rel.version) / rel.wheel.name, dl / rel.wheel.name)  # verified earlier
    (dl / "lock-macos-arm64.txt").write_bytes(b"damaged")  # e.g. a disk error since
    (dl / "lock-windows-x86_64.txt").write_bytes(b"damaged")
    (dl / "lock-macos-x86_64.txt").write_bytes(b"damaged")
    (dl / f"{rel.wheel.name}.part").write_bytes(b"half")  # interrupted earlier download
    r = _prep(env, rel)
    assert r.ok, r.detail
    assert env.srv.hits.get(f"/rel/download/{rel.tag}/{rel.wheel.name}") is None  # reused, not downloaded again
    assert sum(v for k, v in env.srv.hits.items() if "lock-" in k) == 1  # the damaged lock was re-fetched


@posix_only
def test_prepare_offline(env, monkeypatch):
    rel = env.release()
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", "http://127.0.0.1:9/rel")
    r = _prep(env, rel)
    assert not r.ok and "Could not reach GitHub" in r.message


# ---------------------------------------------------------------- half-built folders

@posix_only
def test_prepare_replaces_only_its_own_interrupted_folder(env):
    """Contract amendment: non-READY folders are the launcher's to delete; prepare removes only <envs>/<v> of the
    version it is preparing (it holds v's prepare lock; v is not in state.json; no launcher is installing)."""
    rel = env.release()
    half = env.envs / "0.5.1"
    (half / "lib" / "site-packages").mkdir(parents=True)  # an interrupted earlier attempt at this version
    (env.envs / "0.4.0").mkdir()  # an interrupted attempt at something else
    torn = env.envs / "0.4.5"
    torn.mkdir()
    (torn / "READY.json").write_text('{"schema": "kerncount.ready/1", "ver', encoding="utf-8")  # torn READY = not ready
    r = _prep(env, rel)
    assert r.ok, r.detail
    assert (env.envs / "0.4.0").exists() and torn.exists()  # not ours: the launcher deletes them at its start
    assert state.read_ready(half) is not None  # rebuilt from scratch


@posix_only
def test_leftover_not_removed_while_a_launcher_installs(env):
    (env.envs / "0.5.1" / "lib").mkdir(parents=True)
    code = ("import sys, time; sys.path.insert(0, %r); from kerncount.update import prepare; "
            "l = prepare._install_lock(__import__('pathlib').Path(sys.argv[1])); assert l.acquire(); "
            "print('locked', flush=True); time.sleep(30)") % str(SRC)
    p = subprocess.Popen([sys.executable, "-c", code, str(env.home)], stdout=subprocess.PIPE, text=True,
                         encoding="utf-8")
    try:
        assert p.stdout.readline().strip() == "locked"
        r = _prep(env, env.release())
        assert not r.ok and "installed or repaired in another window" in r.message
        assert (env.envs / "0.5.1" / "lib").exists()
    finally:
        p.kill()
        p.wait()
    assert _prep(env, env.release()).ok


@posix_only
def test_leftover_in_state_is_never_removed(env):
    (env.envs / "0.7.0").mkdir()  # old in state.json without READY (a launcher bug): not ours to delete
    st = state.read_state(env.home, env.envs)
    st.old = "0.7.0"
    with state.lock(env.home):
        state.write_state(st, env.home)
    r = _prep(env, env.release("0.7.0"))
    assert not r.ok and (env.envs / "0.7.0").exists()


# ---------------------------------------------------------------- failures, refresh, retry budget

@posix_only
@pytest.mark.parametrize("mode,code_msg", [("hash", "damaged"), ("selftest", "StarDist")])
def test_finalize_failure_then_refresh(env, monkeypatch, mode, code_msg):
    rel = env.release()
    monkeypatch.setenv("FAKE_FINALIZE", mode)
    r = _prep(env, rel)
    assert not r.ok and r.step == "selftest" and code_msg in r.message  # first stderr line = user message
    assert not (env.envs / "0.5.1").exists()
    assert state.read_prepare(env.home).refresh == {"0.5.1": True}
    monkeypatch.setenv("FAKE_FINALIZE", "ok")
    open(env.log, "w", encoding="utf-8").close()
    r = _prep(env, rel)
    assert r.ok
    calls = uv_calls(env.log)
    sync = next(c for c in calls if c[:2] == ["pip", "sync"])
    inst = next(c for c in calls if c[:2] == ["pip", "install"])
    assert "--no-cache" in sync and "--reinstall" in inst and "--no-cache" in inst and "--refresh" not in sync + inst  # D12 / Contracts step 3-4
    p = state.read_prepare(env.home)
    assert p.refresh == {} and p.attempts == {}


@posix_only
def test_finalize_exit0_without_ready_is_a_failure(env, monkeypatch):
    monkeypatch.setenv("FAKE_FINALIZE", "noready")
    r = _prep(env, env.release())
    assert not r.ok and not (env.envs / "0.5.1").exists()


@posix_only
@pytest.mark.parametrize("step", ["python", "venv", "sync", "install"])
def test_uv_step_failures_clean_up(env, monkeypatch, step):
    monkeypatch.setenv("FAKE_UV_FAIL", step)
    r = _prep(env, env.release())
    assert not r.ok and r.message and r.detail
    assert not (env.envs / "0.5.1").exists()
    assert state.read_state(env.home, env.envs).pending is None
    if step == "sync":
        assert "hash mismatch" in r.detail


@posix_only
def test_retry_budget(env, monkeypatch):
    rel = env.release()
    monkeypatch.setenv("FAKE_UV_FAIL", "sync")
    for i in range(3):
        assert not _prep(env, rel).ok
    open(env.log, "w", encoding="utf-8").close()
    r = _prep(env, rel)
    assert not r.ok and "couldn't be installed automatically" in r.message and not uv_calls(env.log)
    state.reset_budget("0.5.1", env.home)  # "Try again"
    monkeypatch.delenv("FAKE_UV_FAIL")
    assert _prep(env, rel).ok


@posix_only
def test_cancel_during_sync(env, monkeypatch):
    rel = env.release()
    monkeypatch.setenv("FAKE_UV_SLEEP", "30")
    cancel = threading.Event()

    def on_progress(p):
        if p.step == "dependencies":
            threading.Timer(0.5, cancel.set).start()

    t = time.monotonic()
    r = _prep(env, rel, cancel=cancel, on_progress=on_progress)
    assert r.cancelled and not r.ok and time.monotonic() - t < 15
    assert not (env.envs / "0.5.1").exists()
    assert state.read_prepare(env.home).attempts == {}  # a cancel doesn't use up the budget
    assert state.read_state(env.home, env.envs).pending is None


@posix_only
def test_second_window_cannot_prepare_same_version(env):
    rel = env.release()
    lk = prepare._prepare_lock(env.home, "0.5.1")
    (env.home / "downloads" / "0.5.1").mkdir(parents=True)
    code = ("import sys, time; sys.path.insert(0, %r); from kerncount.update import prepare; "
            "from pathlib import Path; l = prepare._prepare_lock(Path(sys.argv[1]), '0.5.1'); assert l.acquire(); "
            "print('locked', flush=True); time.sleep(30)") % str(SRC)
    p = subprocess.Popen([sys.executable, "-c", code, str(env.home)], stdout=subprocess.PIPE, text=True,
                         encoding="utf-8")
    try:
        assert p.stdout.readline().strip() == "locked"
        r = _prep(env, rel)
        assert not r.ok and "another kerncount window" in r.message
    finally:
        p.kill()
        p.wait()
    del lk


@posix_only
def test_superseded_pending_is_removed(env):
    assert _prep(env, env.release("0.5.1")).ok
    r = _prep(env, env.release("0.5.2"))
    assert r.ok
    st = state.read_state(env.home, env.envs)
    assert (st.current, st.pending) == ("0.5.0", "0.5.2")
    assert not (env.envs / "0.5.1").exists() and (env.envs / "0.5.0").exists()
    assert sorted(p.name for p in (env.home / "downloads").iterdir()) == ["0.5.2"]


@posix_only
def test_refusals(env):
    rel = env.release(min_launcher=3)
    r = _prep(env, rel)
    assert not r.ok and "launcher" in r.message
    r = _prep(env, env.release("0.5.0"))
    assert not r.ok and "already installed" in r.message
    api = release.release_from_api({"tag_name": "v0.6.0", "body": "x"})
    assert not _prep(env, api).ok
    assert not uv_calls(env.log)


@posix_only
def test_bookkeeping_failure_never_raises(env, monkeypatch):
    def disk_full(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(state, "record_attempt", disk_full)
    r = _prep(env, env.release())
    assert not r.ok and "Could not write" in r.message and not (env.envs / "0.5.1").exists()


@posix_only
def test_missing_uv(env, tmp_path):
    r = prepare.prepare(env.release(), home=env.home, envs=env.envs, uv=tmp_path / "nope", require_stardist=False)
    assert not r.ok and "uv" in r.message


def test_run_streaming_timeout_and_output(tmp_path):
    lines = []
    rc, out, err = prepare.run_streaming([sys.executable, "-c", "import sys; print('a'); print('b', file=sys.stderr)"],
                                         env=dict(os.environ), cwd=tmp_path, timeout=30, on_output=lines.append)
    assert rc == 0 and out == ["a"] and err == ["b"] and sorted(lines) == ["a", "b"]
    rc, _, err = prepare.run_streaming([sys.executable, "-c", "import time; time.sleep(30)"], env=dict(os.environ),
                                       cwd=tmp_path, timeout=0.5)
    assert rc == -9 and "timed out" in err[-1]


def test_uv_env():
    e = prepare.uv_env(Path("/h"))
    assert e["UV_SYSTEM_CERTS"] == "1" and e["UV_NATIVE_TLS"] == "1" and e["UV_PYTHON_INSTALL_DIR"].endswith("python")
    assert "PYTHONPATH" not in e


# ---------------------------------------------------------------- self-test image

def test_selftest_image_is_deterministic_and_small():
    assert IMAGE.read_bytes() == make_image.png_bytes(make_image.pixels())
    assert IMAGE.stat().st_size < 12_000


def test_selftest_classical():
    st = finalize.selftest(require_stardist=False, say=lambda s: None)
    assert st["stardist"] is None and finalize.COUNT_RANGE[0] <= st["classical_count"] <= finalize.COUNT_RANGE[1]


# ---------------------------------------------------------------- finalize: D2 on real installed files

def _record_hash(b: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(b).digest()).rstrip(b"=").decode()


def _site(prefix: Path) -> Path:
    import sysconfig

    v = {"base": str(prefix), "platbase": str(prefix)}
    return Path(sysconfig.get_path("purelib", vars=v))


def _dev_site() -> Path:
    return Path(next(p for p in sys.path if p.endswith("site-packages") and Path(p).is_dir()))


def _copy_dist(name: str, prefix: Path, link: bool = False) -> tuple[str, str]:
    """Copy (or hardlink, like uv's cache) an installed distribution from the dev venv into prefix."""
    site = _dev_site()
    di = next(d for d in site.glob("*.dist-info")
              if finalize._norm(d.name[: -len(".dist-info")].rpartition("-")[0]) == name)
    dest_site = _site(prefix)
    for row in csv.reader(io.StringIO((di / "RECORD").read_text(encoding="utf-8"))):
        if not row or not row[0]:
            continue
        src = Path(os.path.normpath(site / row[0]))
        dst = Path(os.path.normpath(dest_site / row[0]))
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            (os.link if link else shutil.copy2)(src, dst)
    ver = di.name[: -len(".dist-info")].rpartition("-")[2]
    return di.name, ver


def _fake_kerncount(prefix: Path, version: str):
    site = _site(prefix)
    di = site / f"kerncount-{version}.dist-info"
    di.mkdir(parents=True)
    files = {f"kerncount-{version}.dist-info/METADATA": f"Metadata-Version: 2.1\nName: kerncount\nVersion: {version}\n",
             f"kerncount-{version}.dist-info/INSTALLER": "uv\n"}
    rows = []
    for rel, text in files.items():
        (site / rel).write_bytes(text.encode())  # bytes, as an installer writes them (write_text makes CRLF on Windows)
        rows.append([rel, _record_hash(text.encode()), str(len(text.encode()))])
    rows.append([f"kerncount-{version}.dist-info/RECORD", "", ""])
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    (di / "RECORD").write_text(buf.getvalue(), encoding="utf-8")


def _prefix(tmp_path, link_cache: Path | None = None):
    prefix = tmp_path / "envs" / "0.0.1"
    _site(prefix).mkdir(parents=True)
    _, tver = _copy_dist("tifffile", prefix)
    _fake_kerncount(prefix, "0.0.1")
    paths.venv_python(prefix).parent.mkdir(parents=True, exist_ok=True)
    paths.venv_python(prefix).touch()  # a READY.json counts only next to the venv's interpreter
    lock = tmp_path / "lock.txt"
    lock.write_text(f"# uv pip compile\ntifffile=={tver} \\\n    --hash=sha256:{'a' * 64}\n    # via kerncount\n", encoding="utf-8")
    wheel = tmp_path / "kerncount-0.0.1-py3-none-any.whl"
    wheel.write_bytes(b"wheel bytes")
    return prefix, lock, wheel


def _run_finalize(prefix, lock, wheel, *extra):
    return subprocess.run([sys.executable, "-P", "-m", "kerncount.update.finalize", "--prefix", str(prefix),
                           "--lock", str(lock), "--wheel", str(wheel), *extra],
                          env=dict(os.environ, PYTHONPATH=str(SRC), PYTHONIOENCODING="utf-8"), capture_output=True,
                          text=True, encoding="utf-8", timeout=600)


def test_finalize_cli_ok_on_dev_venv_files(tmp_path):
    prefix, lock, wheel = _prefix(tmp_path)
    r = _run_finalize(prefix, lock, wheel)
    assert r.returncode == 0, r.stderr
    ready = state.read_ready(prefix)
    assert ready and ready["version"] == "0.0.1" and ready["files_checked"] > 10
    assert ready["wheel_sha256"] == sha(b"wheel bytes") and ready["lock_sha256"] == sha(lock.read_bytes())
    assert ready["selftest"]["classical_count"] == 12 and ready["selftest"]["stardist"] is None
    assert ready["platform"] == release.platform_key()


def test_finalize_cli_detects_corrupted_file(tmp_path):
    prefix, lock, wheel = _prefix(tmp_path)
    victim = next(p for p in (_site(prefix) / "tifffile").glob("*.py") if p.stat().st_size > 1000)
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 0x01  # one flipped bit
    victim.write_bytes(bytes(data))
    write_ready(prefix)  # a stale READY from an earlier run must not survive
    r = _run_finalize(prefix, lock, wheel)
    assert r.returncode == finalize.EXIT_FILES
    first = r.stderr.splitlines()[0]
    assert first == ("The new version's files are damaged or incomplete; it will be reinstalled with fresh "
                     "downloads.")
    assert victim.name in r.stderr and "hash mismatch" in r.stderr
    assert not (prefix / "READY.json").exists()


def test_finalize_detects_damage_in_hardlinked_cache(tmp_path):
    # uv hardlinks from its cache (Windows/NTFS): damage in the cache *is* damage in the version folder
    prefix = tmp_path / "envs" / "0.0.1"
    _site(prefix).mkdir(parents=True)
    cache = tmp_path / "uv-cache"
    cache.mkdir()
    site = _site(prefix)
    (site / "demo").mkdir()
    good = b"print('hello')\n" * 100
    (cache / "mod.py").write_bytes(good)
    os.link(cache / "mod.py", site / "demo" / "mod.py")
    di = site / "demo-1.0.dist-info"
    di.mkdir()
    (di / "METADATA").write_text("Name: demo\nVersion: 1.0\n", encoding="utf-8")
    (di / "RECORD").write_text(f"demo/mod.py,{_record_hash(good)},{len(good)}\n"
                               f"demo-1.0.dist-info/METADATA,{_record_hash((di / 'METADATA').read_bytes())},\n"
                               "demo-1.0.dist-info/RECORD,,\n", encoding="utf-8")
    assert finalize.check_record(di, prefix) == (2, [])
    with open(cache / "mod.py", "r+b") as fh:  # damage the cache entry in place
        fh.seek(10)
        fh.write(b"X")
    n, problems = finalize.check_record(di, prefix)
    assert problems == ["demo-1.0.dist-info: demo/mod.py is damaged (hash mismatch)"]


def test_finalize_record_problems(tmp_path):
    prefix = tmp_path / "0.0.1"
    site = _site(prefix)
    di = site / "demo-1.0.dist-info"
    di.mkdir(parents=True)
    (site / "short.py").write_bytes(b"abc")
    (di / "RECORD").write_text(
        f"missing.py,{_record_hash(b'x')},1\n"
        f"short.py,{_record_hash(b'abc')},99\n"
        f"../../../../../outside.txt,{_record_hash(b'x')},1\n"
        f"short.py,md5=abc,3\n"
        "nohash.pyc,,\n", encoding="utf-8")
    n, problems = finalize.check_record(di, prefix)
    text = "\n".join(problems)
    assert "missing.py is missing" in text and "wrong size" in text and "outside the environment" in text
    assert "unsupported hash" in text and len(problems) == 4
    (di / "RECORD").write_bytes(b"\xff\xfe\x00garbage")
    assert "RECORD unreadable" in finalize.check_record(di, prefix)[1][0]


def test_finalize_lock_vs_installed(tmp_path):
    prefix, lock, wheel = _prefix(tmp_path)
    lock.write_text(lock.read_text(encoding="utf-8") + "numpy==1.0.0 \\\n    --hash=sha256:" + "b" * 64 + "\n"
                    "tifffile==0.0.0 ; python_version < '3'\n", encoding="utf-8")  # marker that doesn't apply: ignored
    checked, problems = finalize.verify_environment(prefix, lock, "0.0.1")
    assert problems == ["numpy==1.0.0 from the lock is not installed"]
    checked, problems = finalize.verify_environment(prefix, lock, "0.0.2")
    assert "kerncount 0.0.1 is installed, expected 0.0.2" in problems
    lock.write_text("", encoding="utf-8")
    assert any("not in the lock" in p for p in finalize.verify_environment(prefix, lock, "0.0.1")[1])


def test_parse_lock():
    text = ("# This file was autogenerated by uv\nnumpy==2.1.3 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n"
            "    # via kerncount\nScikit_Image[data]==0.24.0 \\\n    --hash=sha256:cc\n"
            "tensorflow==2.16.2 ; sys_platform == 'never' \\\n    --hash=sha256:dd\n--index-url https://x\n")
    assert finalize.parse_lock(text) == {"numpy": "2.1.3", "scikit-image": "0.24.0"}


def test_finalize_usage_errors(tmp_path):
    prefix, lock, wheel = _prefix(tmp_path)
    other = tmp_path / "kerncount-0.0.2-py3-none-any.whl"
    other.write_bytes(b"x")
    r = _run_finalize(prefix, lock, other)
    assert r.returncode == finalize.EXIT_USAGE and "does not match" in r.stderr.splitlines()[0]
    r = _run_finalize(prefix, tmp_path / "missing.txt", wheel)
    assert r.returncode == finalize.EXIT_USAGE and "missing" in r.stderr.splitlines()[0]


@pytest.mark.slow
def test_finalize_record_check_on_whole_dev_venv():
    """Every RECORD hash of the real dev environment (~25k files, TensorFlow included) checks out."""
    prefix = Path(sys.prefix)
    total, problems = 0, []
    for _, (_, di) in finalize.installed_dists(prefix).items():
        if (di / "RECORD").exists():
            n, p = finalize.check_record(di, prefix)
            total, problems = total + n, problems + p
    assert total > 1000 and problems == []


@pytest.mark.slow
def test_selftest_stardist():
    st = finalize.selftest(require_stardist=True, say=lambda s: None)
    assert st["stardist"] is True


def test_selftest_stardist_offline_weights_checks_the_runtime(monkeypatch):
    """No saved weights and no network: the update is not rejected for it. TensorFlow/StarDist are checked with an
    untrained network instead, and stardist is recorded as working."""
    from kerncount import segment

    def offline(*a, **k):
        raise segment.ModelDownloadError("StarDist weights could not be downloaded (3 attempts): URL fetch failure")

    ran = []
    monkeypatch.setattr(segment, "segment_stardist", offline)
    monkeypatch.setattr(finalize, "_stardist_runtime_check", lambda img: ran.append(img.shape))
    monkeypatch.setitem(sys.modules, "stardist", types.ModuleType("stardist"))
    monkeypatch.setitem(sys.modules, "tensorflow", types.ModuleType("tensorflow"))
    said = []
    st = finalize.selftest(require_stardist=True, say=said.append)
    assert st["stardist"] is True and len(ran) == 1
    assert any("weights not downloaded" in s for s in said)


def test_selftest_stardist_broken_runtime_still_fails(monkeypatch):
    """Weights download failed AND the untrained network does not run: TensorFlow/StarDist is broken; reject."""
    from kerncount import segment

    def offline(*a, **k):
        raise segment.ModelDownloadError("offline")

    def broken(img):
        raise ImportError("DLL load failed while importing _pywrap_tensorflow_internal")

    monkeypatch.setattr(segment, "segment_stardist", offline)
    monkeypatch.setattr(finalize, "_stardist_runtime_check", broken)
    monkeypatch.setitem(sys.modules, "stardist", types.ModuleType("stardist"))
    monkeypatch.setitem(sys.modules, "tensorflow", types.ModuleType("tensorflow"))
    with pytest.raises(finalize.Failure) as e:
        finalize.selftest(require_stardist=True, say=lambda s: None)
    assert e.value.code == finalize.EXIT_SELFTEST and "DLL load failed" in " ".join(e.value.details)


@pytest.mark.slow
def test_stardist_runtime_check_runs_untrained():
    """The offline fallback really runs TensorFlow + StarDist (no weights, no network)."""
    import numpy as np
    from PIL import Image

    from kerncount.update.selftest import IMAGE

    with Image.open(IMAGE) as im:
        finalize._stardist_runtime_check(np.asarray(im, dtype=np.float32))
