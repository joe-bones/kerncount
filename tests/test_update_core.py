"""Updater core (kerncount.update): versions, latest.json, results impact, update.log, network policy, the daily
check, state.json / prepare.json / READY.json. Network tests use a local http.server only."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from kerncount.update import _fs, check, log, net, release, state, version
from update_fakes import ReleaseServer, make_release, sha, write_ready

LATEST = "/rel/latest/download/latest.json"

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("KERNCOUNT_HOME", str(h))
    monkeypatch.setenv("KERNCOUNT_ENVS", str(h / "versions"))
    monkeypatch.delenv("KERNCOUNT_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("KERNCOUNT_UPDATE_URL", raising=False)
    return h


@pytest.fixture
def server(tmp_path, monkeypatch):
    s = ReleaseServer(tmp_path / "srv")
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", s.base + "/rel")
    yield s
    s.close()


# ---------------------------------------------------------------- import path

def test_gui_import_path_is_stdlib_only():
    code = ("import sys; import kerncount.update.check, kerncount.update.prepare, kerncount.update.state, "
            "kerncount.update.release, kerncount.update.net, kerncount.update.log, kerncount.update.version; "
            "bad = [m for m in ('numpy', 'pandas', 'scipy', 'skimage', 'PIL', 'tensorflow') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)")
    env = dict(os.environ, PYTHONPATH=str(SRC))
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- version

@pytest.mark.parametrize("s,expected", [
    ("0.5.0", (0, 5, 0)), ("v0.5.0", (0, 5, 0)), ("10.20.30", (10, 20, 30)),
    ("0.5.0rc1", None), ("0.5.0-rc1", None), ("0.5.0+dev.abc", None), ("0.5", None), ("0.5.0.1", None),
    ("01.2.3", None), ("", None), (None, None), (5, None), (" 0.5.0", None), ("0.5.0\n", None), ("V0.5.0", None),
])
def test_version_parse(s, expected):
    assert version.parse(s) == expected


def test_version_compare():
    assert version.is_newer("0.10.0", "0.9.9")
    assert not version.is_newer("0.9.9", "0.10.0")
    assert not version.is_newer("0.5.0", "0.5.0")
    assert version.compare("1.0.0", "0.99.99") == 1
    assert version.compare("0.5.0rc1", "0.4.0") is None  # pre-release: not comparable
    assert not version.is_newer("0.6.0-rc1", "0.5.0")
    assert not version.is_newer("0.6.0", "0.5.0+dev.abc")  # dev build: not comparable as a release
    assert sorted(["0.10.0", "junk", "0.9.0", "0.9.10"], key=version.sort_key) == ["junk", "0.9.0", "0.9.10",
                                                                                   "0.10.0"]
    assert version.is_valid("0.5.0") and not version.is_valid("v0.5.0")


def test_dev_build_detection():
    assert version.is_dev_build("0.5.0+dev.abc")
    assert version.is_dev_build("0.5.0rc1")
    assert not version.is_dev_build("0.5.0")


@pytest.mark.skipif(not (Path(version.__file__).resolve().parents[3] / ".git").exists(),
                    reason="kerncount is imported from an installed wheel (site-packages), not a git checkout")
def test_running_from_a_git_checkout_is_a_dev_build():
    assert version.is_dev_build()


# ---------------------------------------------------------------- latest.json

def _doc(tmp_path, **kw):
    return make_release(tmp_path / "r", "0.5.0", **kw)


def test_release_valid_and_extra_fields_ignored(tmp_path):
    d = _doc(tmp_path, future_field={"x": 1})
    d["files"]["sbom"] = {"name": "whatever", "url": "https://evil/"}  # unknown asset kinds are ignored
    r = release.parse_release(json.dumps(d).encode())
    assert r.version == "0.5.0" and r.tag == "v0.5.0" and r.python == "3.12.8" and r.min_launcher == 2
    assert set(r.files) == {"wheel", "lock-windows-x86_64", "lock-macos-arm64", "lock-macos-x86_64"}
    assert r.lock_for("macos-arm64").name == "lock-macos-arm64.txt"
    assert r.history[0].version == "0.5.0"


@pytest.mark.parametrize("mutate,msg", [
    (lambda d: d.update(schema="kerncount.release/2"), "schema"),
    (lambda d: d.update(version="0.5.0-rc1"), "version"),
    (lambda d: d.update(tag="v0.4.0"), "tag"),
    (lambda d: d.update(results_impact="maybe"), "results_impact"),
    (lambda d: d.update(min_launcher="2"), "min_launcher"),
    (lambda d: d.update(python="3.12; rm -rf /"), "python"),
    (lambda d: d.pop("files"), "files"),
    (lambda d: d["files"].pop("wheel"), "wheel"),
    (lambda d: d["files"]["wheel"].update(sha256="abc"), "sha256"),
    (lambda d: d["files"]["wheel"].update(name="kerncount-0.4.0-py3-none-any.whl"), "wheel name"),
    (lambda d: d["files"]["lock-macos-arm64"].update(name="lock-windows-x86_64.txt"), "distinct"),
    (lambda d: d["files"]["lock-macos-arm64"].update(name="latest.json"), "distinct"),
    (lambda d: d.update(history=[{"version": "x"}]), "history"),
    (lambda d: d.update(history=[{"version": "0.5.0", "results_impact": "big"}]), "results_impact"),
    (lambda d: d.update(results_impact_detail="text"), "results_impact_detail"),
])
def test_release_invalid(tmp_path, mutate, msg):
    d = _doc(tmp_path)
    mutate(d)
    with pytest.raises(release.ReleaseError, match=msg):
        release.parse_release(d)


@pytest.mark.parametrize("name", [
    "../evil.txt", "..", "a/b.txt", "a\\b.txt", "/etc/passwd", "C:evil.txt", "C:\\x.txt", ".hidden", "x..txt",
    "lock\x00.txt", "", "con.txt", "NUL", "x " * 3, "lock.txt.", "é.txt", "a" * 300, None, 5,
])
def test_release_rejects_path_traversal_names(tmp_path, name):
    d = _doc(tmp_path)
    d["files"]["lock-macos-arm64"]["name"] = name
    with pytest.raises(release.ReleaseError):
        release.parse_release(d)
    assert not release.is_plain_name(name)


@pytest.mark.parametrize("blob", [b"", b"{", b"\xff\xfe", b"[]", b"null", b"{\"schema\": 1}", b"[" * 100000,
                                  json.dumps({"schema": "kerncount.release/1"}).encode()])
def test_release_garbage(blob):
    with pytest.raises(release.ReleaseError):
        release.parse_release(blob)


def test_release_missing_platform_lock(tmp_path):
    d = _doc(tmp_path)
    del d["files"]["lock-macos-arm64"]
    r = release.parse_release(d)  # valid as a release...
    assert r.lock_for("macos-arm64") is None  # ...but not installable on Apple silicon
    assert "no packages" in release.check_release_usable(r, 2, "macos-arm64")
    assert release.check_release_usable(r, 2, "windows-x86_64") is None
    assert "launcher" in release.check_release_usable(r, 1, "windows-x86_64")


def test_platform_key():
    assert release.platform_key("win-amd64", "AMD64") == "windows-x86_64"
    assert release.platform_key("macosx-11.0-arm64", "arm64") == "macos-arm64"
    assert release.platform_key("macosx-10.9-x86_64", "x86_64") == "macos-x86_64"
    assert release.platform_key("macosx-10.9-universal2", "arm64") == "macos-arm64"
    assert release.platform_key("macosx-10.9-universal2", "x86_64") == "macos-x86_64"
    assert release.platform_key("linux-x86_64", "x86_64") == "linux-x86_64"


def test_asset_urls_are_pinned(monkeypatch, tmp_path):
    monkeypatch.delenv("KERNCOUNT_UPDATE_URL", raising=False)
    r = release.parse_release(_doc(tmp_path))
    assert release.latest_url() == "https://github.com/joe-bones/kerncount/releases/latest/download/latest.json"
    assert release.asset_url(r, r.wheel.name) == (
        "https://github.com/joe-bones/kerncount/releases/download/v0.5.0/kerncount-0.5.0-py3-none-any.whl")
    with pytest.raises(release.ReleaseError):
        release.asset_url(r, "../x")
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", "http://127.0.0.1:9/rel/")  # replaces .../releases (like GitHub)
    assert release.asset_url(r, "a.txt") == "http://127.0.0.1:9/rel/download/v0.5.0/a.txt"
    assert release.latest_url() == "http://127.0.0.1:9/rel/latest/download/latest.json"


# ---------------------------------------------------------------- results impact (D13)

def _hist(*pairs):
    return [release.HistoryEntry(v, i) for v, i in pairs]


def test_combined_impact_across_skipped_releases():
    h = _hist(("0.8.0", "none"), ("0.7.0", "may-change-results"), ("0.6.0", "none"), ("0.5.0", "none"))
    imp = release.combined_impact(h, "0.5.0", "0.8.0")  # 0.7.0 was skipped but changes results
    assert imp.value == "may-change-results" and [e.version for e in imp.releases] == ["0.7.0"]
    assert release.combined_impact(h, "0.7.0", "0.8.0").value == "none"  # (installed, target]: 0.7.0 excluded
    assert release.combined_impact(h, "0.6.0", "0.7.0").value == "may-change-results"  # target included
    assert release.combined_impact(h, "0.5.0", "0.6.0").value == "none"


def test_combined_impact_unknowns_are_may_change():
    h = _hist(("0.6.0", "none"), ("0.5.0", "none"))
    assert release.combined_impact(h, "0.4.1", "0.6.0").value == "may-change-results"  # installed not in history
    assert release.combined_impact(h, "0.5.0+dev", "0.6.0").value == "may-change-results"  # dev build
    assert release.combined_impact(h, "dev", "0.6.0").reason
    assert release.combined_impact(h, "0.5.0", "0.7.0").value == "may-change-results"  # target not in history
    assert release.combined_impact(h, "0.6.0", "0.5.0").value == "may-change-results"  # downgrade
    assert release.combined_impact([], "0.5.0", "0.6.0").value == "may-change-results"
    assert release.combined_impact(h, "0.6.0", "0.6.0").value == "none"


# ---------------------------------------------------------------- update.log

def test_log_lines(home):
    log.log_event("check", "latest 0.5.0\tinjected\nsecond line", home)
    log.log_event("ready", "x", home, actor="launcher")
    with open(home / "update.log", "ab") as fh:
        fh.write(b"torn line without tabs\n")
    lines = (home / "update.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    t, actor, event, detail = lines[0].split("\t")
    assert len(t) == 20 and t.endswith("Z") and t[10] == "T"
    assert (actor, event, detail) == ("gui", "check", "latest 0.5.0 injected second line")
    assert [e["event"] for e in log.tail(home=home)] == ["check", "ready"]
    with pytest.raises(ValueError):
        log.format_line("x", actor="someone")


def test_log_never_raises(tmp_path):
    f = tmp_path / "file"
    f.write_text("", encoding="utf-8")
    log.log_event("x", "y", home=f / "sub")  # home is not a folder: silently ignored


# ---------------------------------------------------------------- network policy

@pytest.mark.parametrize("url,ok", [
    ("https://github.com/joe-bones/kerncount/releases/latest/download/latest.json", True),
    ("https://objects.githubusercontent.com/x", True),
    ("https://release-assets.githubusercontent.com/x", True),
    ("https://api.github.com/repos/x", True),
    ("http://github.com/x", False),
    ("https://evil.com/x", False),
    ("https://github.com.evil.com/x", False),
    ("https://evilgithubusercontent.com/x", False),
    ("ftp://github.com/x", False),
    ("file:///etc/passwd", False),
    ("http://127.0.0.1:8000/x", False),  # loopback only with the override
])
def test_url_policy(url, ok):
    assert net.url_allowed(url) is ok


def test_url_policy_override():
    base = "http://127.0.0.1:8123/rel"
    assert net.url_allowed("http://127.0.0.1:8123/rel/latest.json", base)
    assert not net.url_allowed("http://127.0.0.1:8124/x", base)  # other port
    assert not net.url_allowed("http://10.0.0.1:8123/x", "http://10.0.0.1:8123/rel")  # http only on loopback
    assert net.url_allowed("https://example.org/rc/x", "https://example.org/rc")


def test_http_refused_without_override(monkeypatch):
    monkeypatch.delenv("KERNCOUNT_UPDATE_URL", raising=False)
    with pytest.raises(net.NetError, match="non-HTTPS"):
        net.fetch("http://127.0.0.1:9/latest.json")


def test_redirect_policy(server):
    server.routes["/rel/to-http"] = (302, {"Location": "http://github.com/x"}, b"")
    server.routes["/rel/to-evil"] = (301, {"Location": "https://evil.example/x"}, b"")
    server.routes["/rel/to-same"] = (302, {"Location": "/rel/target"}, b"")
    server.routes["/rel/target"] = (200, {}, b"hello")
    for p in ("to-http", "to-evil"):
        with pytest.raises(net.NetError, match="redirected"):
            net.fetch(f"{server.base}/rel/{p}")
    assert net.fetch(f"{server.base}/rel/to-same")[0] == b"hello"


def test_user_agent_only(server):
    seen = {}

    def h(handler):
        seen.update({k.lower(): v for k, v in handler.headers.items()})
        handler.send_response(200)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"ok")

    server.routes["/rel/ua"] = h
    net.fetch(f"{server.base}/rel/ua")
    assert seen["user-agent"].startswith("kerncount/")
    assert not {"cookie", "authorization"} & set(seen)


def test_offline_is_a_neterror(monkeypatch):
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", f"http://127.0.0.1:{port}")
    with pytest.raises(net.NetError, match="Could not reach GitHub"):
        net.fetch(f"http://127.0.0.1:{port}/latest.json")


def test_read_timeout(server, monkeypatch):
    def slow(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "10")
        handler.end_headers()
        handler.wfile.write(b"12")
        handler.wfile.flush()
        time.sleep(1.5)

    server.routes["/rel/slow"] = slow
    with pytest.raises(net.NetError):
        net.fetch(f"{server.base}/rel/slow", read_timeout=0.3)


# ---------------------------------------------------------------- downloads (.part + SHA-256)

def test_download_ok_and_corrupt_and_truncated(server, tmp_path):
    body = os.urandom(300_000)
    server.routes["/rel/good.whl"] = (200, {}, body)
    dest = tmp_path / "dl" / "good.whl"
    dest.parent.mkdir()
    seen = []
    net.download(f"{server.base}/rel/good.whl", dest, sha(body), on_progress=lambda d, t: seen.append((d, t)))
    assert dest.read_bytes() == body and not dest.with_name("good.whl.part").exists()
    assert seen[-1] == (len(body), len(body))

    bad = tmp_path / "dl" / "bad.whl"
    server.routes["/rel/bad.whl"] = (200, {}, body[:-1] + bytes([body[-1] ^ 1]))  # one bit flipped
    with pytest.raises(net.NetError, match="checksum mismatch"):
        net.download(f"{server.base}/rel/bad.whl", bad, sha(body))
    assert not bad.exists() and not bad.with_name("bad.whl.part").exists()

    short = tmp_path / "dl" / "short.whl"
    server.routes["/rel/short.whl"] = (200, {"Content-Length": str(len(body))}, body[:1000])  # connection cut
    with pytest.raises(net.NetError, match="(incomplete|reach)"):
        net.download(f"{server.base}/rel/short.whl", short, sha(body))
    assert not short.exists() and not short.with_name("short.whl.part").exists()


def test_download_replaces_stale_part_and_cancels(server, tmp_path):
    body = b"x" * 500_000
    server.routes["/rel/f.bin"] = (200, {}, body)
    dest = tmp_path / "f.bin"
    dest.with_name("f.bin.part").write_bytes(b"garbage from an interrupted run")  # never resumed (D12)
    net.download(f"{server.base}/rel/f.bin", dest, sha(body))
    assert dest.read_bytes() == body
    ev = threading.Event()
    ev.set()
    with pytest.raises(net.Cancelled):
        net.download(f"{server.base}/rel/f.bin", tmp_path / "g.bin", sha(body), cancel=ev)
    assert not (tmp_path / "g.bin.part").exists() and not (tmp_path / "g.bin").exists()


def _stream(body: bytes, announce: int | None = None):
    """A route that streams `body` without Content-Length (or announcing `announce` bytes), recording how much of it
    the client actually took."""
    sent = {"n": 0}

    def h(handler):
        handler.send_response(200)
        if announce is not None:
            handler.send_header("Content-Length", str(announce))
        handler.send_header("Connection", "close")
        handler.end_headers()
        try:
            for i in range(0, len(body), 4096):
                handler.wfile.write(body[i:i + 4096])
                handler.wfile.flush()
                sent["n"] = i + 4096
        except OSError:
            pass  # the client hung up (it refused to read more)
        handler.close_connection = True

    return h, sent


def test_download_never_reads_beyond_declared_size(server, tmp_path):
    body = b"y" * 10_000
    server.routes["/rel/exact.whl"] = (200, {}, body)
    net.download(f"{server.base}/rel/exact.whl", tmp_path / "exact.whl", sha(body), size=len(body))
    assert (tmp_path / "exact.whl").read_bytes() == body

    # more than declared, not announced: stops one byte past the size, nothing kept
    route, _ = _stream(b"z" * 5_000_000)
    server.routes["/rel/endless.whl"] = route
    dest = tmp_path / "endless.whl"
    with pytest.raises(net.NetError, match="unexpectedly large"):
        net.download(f"{server.base}/rel/endless.whl", dest, sha(body), size=len(body))
    assert not dest.exists() and not dest.with_name("endless.whl.part").exists()

    # announced as larger than declared: refused before reading
    server.routes["/rel/big.whl"] = (200, {"Content-Length": "20000"}, b"q" * 20_000)
    with pytest.raises(net.NetError, match="unexpectedly large"):
        net.download(f"{server.base}/rel/big.whl", tmp_path / "big.whl", sha(body), size=len(body))

    # shorter than declared (but complete per Content-Length): wrong size
    server.routes["/rel/short.whl"] = (200, {}, body[:-1])
    with pytest.raises(net.NetError, match="wrong size"):
        net.download(f"{server.base}/rel/short.whl", tmp_path / "short.whl", sha(body[:-1]), size=len(body))
    assert not (tmp_path / "short.whl").exists()


def test_download_without_size_uses_the_global_cap(server, tmp_path):
    route, _ = _stream(b"z" * 300_000)
    server.routes["/rel/nosize.whl"] = route
    with pytest.raises(net.NetError, match="unexpectedly large"):
        net.download(f"{server.base}/rel/nosize.whl", tmp_path / "n.whl", "0" * 64, max_bytes=100_000)
    assert net.MAX_ASSET_BYTES == 1 << 30 and net.MAX_LATEST_BYTES == 1 << 20


def test_latest_json_is_capped_and_not_cached(server):
    seen = {}

    def h(handler):
        seen.update({k.lower(): v for k, v in handler.headers.items()})
        handler.send_response(200)
        handler.send_header("Content-Length", str(net.MAX_LATEST_BYTES + 1))
        handler.end_headers()
        handler.wfile.write(b" " * (net.MAX_LATEST_BYTES + 1))

    server.routes[LATEST] = h
    with pytest.raises(net.NetError, match="unexpectedly large"):
        release.fetch_latest()
    assert seen["cache-control"] == "no-cache"


def test_release_sizes_parsed(server):
    doc = make_release(server.root / "rel", "0.5.0")
    rel, _ = release.fetch_latest()
    assert rel.wheel.size == doc["files"]["wheel"]["size"] > 0
    raw = dict(doc, files={k: {"name": v["name"], "sha256": v["sha256"]} for k, v in doc["files"].items()})
    assert release.parse_release(json.dumps(raw)).wheel.size is None  # older manifests: tolerated


# ---------------------------------------------------------------- daily check + cache

def test_check_daily_cache_and_force(home, server):
    make_release(server.root / "rel", "0.5.0", history=[
        {"version": "0.5.0", "results_impact": "may-change-results", "results_impact_detail": ["x"]},
        {"version": "0.4.9", "results_impact": "none"}])
    now = 1_800_000_000.0
    r = check.check(home=home, now=now, installed="0.4.9")
    assert r.error is None and r.release.version == "0.5.0" and r.newer and not r.from_cache
    assert r.impact.value == "may-change-results" and [e.version for e in r.impact.releases] == ["0.5.0"]
    assert server.hits[LATEST] == 1
    r2 = check.check(home=home, now=now + 3600, installed="0.4.9")
    assert r2.from_cache and r2.release.version == "0.5.0" and server.hits[LATEST] == 1
    check.check(home=home, now=now + 3600, installed="0.4.9", force=True)
    assert server.hits[LATEST] == 2
    check.check(home=home, now=now + 3600 + 25 * 3600, installed="0.4.9")
    assert server.hits[LATEST] == 3
    assert any(e["event"] == "check" for e in log.tail(home=home))


def test_check_opt_out(home, server, monkeypatch):
    make_release(server.root / "rel", "0.5.0")
    r = check.check(home=home, enabled=False, installed="0.4.9")
    assert r.disabled == "setting" and r.release is None and not server.hits
    assert check.check(home=home, enabled=False, force=True, installed="0.4.9").release is not None  # Check now
    monkeypatch.setenv("KERNCOUNT_NO_UPDATE_CHECK", "1")
    n = server.hits[LATEST]
    r = check.check(home=home, force=True, installed="0.4.9", now=time.time() + 10 * 86400)
    assert r.disabled == "env" and server.hits[LATEST] == n
    assert r.release is not None  # the cached result is still shown


def test_check_offline_is_silent_and_not_retried(home, monkeypatch, tmp_path):
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", "http://127.0.0.1:9")  # discard port: nothing listens
    now = 1_800_000_000.0
    r = check.check(home=home, now=now, installed="0.4.9")
    assert r.error and "Could not reach GitHub" in r.error and r.release is None and r.checked_at
    assert r.last_success is None
    assert check.check(home=home, now=now + 60, installed="0.4.9").from_cache  # no loop of retries
    assert any(e["event"] == "check-failed" for e in log.tail(home=home))


def test_check_keeps_last_good_release_on_garbage(home, server):
    make_release(server.root / "rel", "0.5.0")
    now = 1_800_000_000.0
    check.check(home=home, now=now, installed="0.4.9")
    (server.root / "rel" / "latest" / "download" / "latest.json").write_bytes(b'{"schema": "kerncount.release/1", "vers')  # truncated
    r = check.check(home=home, now=now + 2 * 86400, installed="0.4.9")
    assert r.error == "The update information from GitHub is damaged."
    assert r.release.version == "0.5.0"


@pytest.mark.parametrize("garbage", [b"", b"\x00" * 50, b"{not json", b"[1,2]", json.dumps(
    {"schema": "kerncount.update-check/1", "checked_ts": "yesterday", "release": {"schema": "evil"}}).encode()])
def test_check_garbage_cache_means_never_checked(home, server, garbage):
    make_release(server.root / "rel", "0.5.0")
    (home / "update-check.json").write_bytes(garbage)
    r = check.check(home=home, installed="0.4.9")
    assert not r.from_cache and r.release.version == "0.5.0"


def test_check_future_timestamp_is_stale(home, server):
    make_release(server.root / "rel", "0.5.0")
    (home / "update-check.json").write_text(json.dumps({"schema": "kerncount.update-check/1",
                                                        "checked_ts": time.time() + 30 * 86400}), encoding="utf-8")
    assert not check.check(home=home, installed="0.4.9").from_cache


def test_check_etag_not_modified(home, server):
    doc = make_release(server.root / "rel", "0.5.0")
    calls = []

    def h(handler):
        calls.append(handler.headers.get("If-None-Match"))
        if handler.headers.get("If-None-Match") == '"v1"':
            handler.send_response(304)
            handler.end_headers()
            return
        body = json.dumps(doc).encode()
        handler.send_response(200)
        handler.send_header("ETag", '"v1"')
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    server.routes[LATEST] = h
    check.check(home=home, now=1e9, installed="0.4.9")
    r = check.check(home=home, now=1e9 + 2 * 86400, installed="0.4.9")
    assert calls == [None, '"v1"'] and r.error is None and r.release.version == "0.5.0"


def test_check_not_newer_and_dev(home, server):
    make_release(server.root / "rel", "0.5.0")
    assert not check.check(home=home, installed="0.5.0").newer
    r = check.check(home=home, installed="0.5.0+dev.abc", force=True)
    assert r.dev and not r.newer  # dev builds aren't compared as releases


def test_rest_api_fallback_is_notify_only(home, monkeypatch):
    def fake_fetch(url, headers=None, **kw):
        if url.endswith("latest.json"):
            raise net.NetError("The update server answered HTTP 404.", status=404)
        assert url == net.API_LATEST and headers["Accept"] == "application/vnd.github+json"
        return json.dumps({"tag_name": "v0.6.0", "draft": False, "prerelease": False, "body": "notes",
                           "published_at": "2026-12-20T10:00:00Z"}).encode(), {}

    monkeypatch.setattr(net, "fetch", fake_fetch)
    r = check.check(home=home, installed="0.5.0")
    assert r.release.version == "0.6.0" and not r.release.installable and r.newer
    assert r.impact.value == "may-change-results"
    assert check.check(home=home, installed="0.5.0").release.version == "0.6.0"  # from the cache
    assert "no update information" in release.check_release_usable(r.release, 2, "macos-arm64")
    with pytest.raises(release.ReleaseError):
        release.release_from_api({"tag_name": "v0.7.0-rc1"})
    with pytest.raises(release.ReleaseError):
        release.release_from_api({"tag_name": "v0.7.0", "prerelease": True})


def test_check_in_background(home, server):
    make_release(server.root / "rel", "0.5.0")
    got = []
    check.check_in_background(got.append, home=home, installed="0.4.9").join(10)
    assert got and got[0].release.version == "0.5.0"


# ---------------------------------------------------------------- state.json

def _write(p: Path, obj):
    p.write_text(json.dumps(obj) if not isinstance(obj, (bytes, str)) else obj if isinstance(obj, str) else "", encoding="utf-8")


def test_state_read_valid_bak_and_reconstruct(home):
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    write_ready(envs / "0.6.0")
    (envs / "0.7.0").mkdir()  # interrupted attempt: no READY.json
    (envs / "0.8.0").mkdir()
    (envs / "0.8.0" / "READY.json").write_text('{"schema": "kerncount.ready/1", "vers', encoding="utf-8")  # torn READY
    write_ready(envs / "0.9.0", version="0.9.1")  # READY of another version: not valid here
    (envs / "junk").mkdir()

    st = state.read_state(home, envs)
    assert (st.source, st.current) == ("reconstructed", "0.6.0")

    (home / "state.json").write_bytes(b"\x00\x00garbage")
    (home / "state.json.bak").write_text(json.dumps({"schema": "kerncount.state/1", "current": "0.5.0",
                                                     "pending": None, "old": None, "legacy": None}), encoding="utf-8")
    st = state.read_state(home, envs)
    assert (st.source, st.current) == ("bak", "0.5.0")

    (home / "state.json.bak").write_text("{}", encoding="utf-8")
    assert state.read_state(home, envs).source == "reconstructed"

    (home / "state.json").write_text(json.dumps({"schema": "kerncount.state/1", "current": "0.6.0",
                                                 "pending": None, "old": "0.5.0", "legacy": "/x/kce"}), encoding="utf-8")
    st = state.read_state(home, envs)
    assert (st.source, st.current, st.old, st.legacy) == ("state", "0.6.0", "0.5.0", "/x/kce")
    assert state.read_state(home / "empty", home / "noenvs").source == "empty"


@pytest.mark.parametrize("bak_current", [None, "0.4.0"])
def test_stale_bak_takes_current_from_the_version_folders(home, bak_current):
    """Regression (issue 09): .bak is one write behind; a .bak whose current is null or not installed must not hide
    the installed version (the launcher would delete it as unused). Same rule as the Go launcher's readState."""
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    (home / "state.json").write_bytes(b"\x00{not json")
    (home / "state.json.bak").write_text(json.dumps({"schema": "kerncount.state/1", "current": bak_current,
                                                     "pending": None, "old": None, "legacy": None}), encoding="utf-8")
    st = state.read_state(home, envs)
    assert (st.source, st.current) == ("bak", "0.5.0")


@pytest.mark.parametrize("bad", [
    {"schema": "kerncount.state/2", "current": "0.5.0"},
    {"schema": "kerncount.state/1", "current": "../../etc"},
    {"schema": "kerncount.state/1", "current": "0.5.0", "pending": 5},
    {"schema": "kerncount.state/1", "current": "0.5.0", "legacy": ["x"]},
    [1, 2, 3],
])
def test_state_invalid_content_falls_back(home, bad):
    write_ready(home / "versions" / "0.5.0")
    (home / "state.json").write_text(json.dumps(bad), encoding="utf-8")
    assert state.read_state(home).source == "reconstructed"


def test_set_pending_changes_only_pending(home):
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    write_ready(envs / "0.6.0")
    orig = {"schema": "kerncount.state/1", "current": "0.5.0", "pending": None, "old": "0.4.0",
            "legacy": "C:\\kce", "launcher_note": {"keep": True}}
    (home / "state.json").write_text(json.dumps(orig), encoding="utf-8")
    state.set_pending("0.6.0", home, envs)
    new = json.loads((home / "state.json").read_text(encoding="utf-8"))
    assert new == {**orig, "pending": "0.6.0"}
    assert json.loads((home / "state.json.bak").read_text(encoding="utf-8")) == orig  # last good copy
    assert not (home / "state.json.tmp").exists()
    state.set_pending(None, home, envs)
    assert json.loads((home / "state.json").read_text(encoding="utf-8"))["pending"] is None
    assert json.loads((home / "state.json.bak").read_text(encoding="utf-8"))["pending"] == "0.6.0"
    assert any(e["event"] == "pending" for e in log.tail(home=home))


def test_set_pending_refuses_unready_or_current(home):
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    (envs / "0.6.0").mkdir()
    (home / "state.json").write_text(json.dumps({"schema": "kerncount.state/1", "current": "0.5.0"}), encoding="utf-8")
    with pytest.raises(state.StateError, match="not ready"):
        state.set_pending("0.6.0", home, envs)
    with pytest.raises(state.StateError, match="already"):
        state.set_pending("0.5.0", home, envs)
    with pytest.raises(state.StateError):
        state.set_pending("../x", home, envs)


def test_garbage_state_never_overwrites_good_backup(home):
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    write_ready(envs / "0.6.0")
    good = {"schema": "kerncount.state/1", "current": "0.5.0", "pending": None, "old": None, "legacy": None}
    (home / "state.json.bak").write_text(json.dumps(good), encoding="utf-8")
    (home / "state.json").write_text('{"schema": "kerncount.st', encoding="utf-8")  # torn by a power cut
    state.set_pending("0.6.0", home, envs)
    assert json.loads((home / "state.json.bak").read_text(encoding="utf-8")) == good
    assert json.loads((home / "state.json").read_text(encoding="utf-8"))["current"] == "0.5.0"  # from .bak, not invented


def test_set_pending_from_reconstruction(home):
    envs = home / "versions"
    write_ready(envs / "0.5.0")
    write_ready(envs / "0.6.0")
    # no state.json at all: current is rebuilt (highest READY), so 0.6.0 is current and 0.5.0 can't be "pending"
    with pytest.raises(state.StateError):
        state.set_pending("0.6.0", home, envs)
    st = state.set_pending("0.5.0", home, envs)
    assert (st.current, st.pending) == ("0.6.0", "0.5.0")


def test_state_lock_blocks_other_process(home):
    code = ("import sys, time; sys.path.insert(0, %r); from kerncount.update import state; "
            "l = state.lock(sys.argv[1]); l.acquire(); print('locked', flush=True); time.sleep(30)") % str(SRC)
    p = subprocess.Popen([sys.executable, "-c", code, str(home)], stdout=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        assert p.stdout.readline().strip() == "locked"
        with pytest.raises(_fs.LockTimeout):
            with state.lock(home, timeout=0.3):
                pass
    finally:
        p.kill()
        p.wait()
    with state.lock(home, timeout=5):  # released by the OS when the holder died
        with state.lock(home, timeout=0.1):  # re-entrant in one thread
            pass


def test_state_lock_serialises_threads(home):
    order = []

    def worker(i):
        with state.lock(home):
            order.append(("in", i))
            time.sleep(0.05)
            order.append(("out", i))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert all(order[k][0] == "in" and order[k + 1] == ("out", order[k][1]) for k in range(0, 8, 2))


def test_read_ready_validation(tmp_path):
    f = tmp_path / "0.5.0"
    write_ready(f)
    assert state.read_ready(f)["version"] == "0.5.0"
    for bad in ('{"schema": "kerncount.ready/1", "version": "0.5.0"}', "", "[]",
                json.dumps({"schema": "kerncount.ready/1", "version": "0.5.0", "files_checked": 1,
                            "selftest": {"classical_count": "12", "stardist": None}})):
        (f / "READY.json").write_text(bad, encoding="utf-8")
        assert state.read_ready(f) is None


# ---------------------------------------------------------------- prepare.json

def test_prepare_json_budget_refresh_declined(home):
    assert state.read_prepare(home).attempts_left("0.5.1") == 3
    for i in (1, 2, 3):
        assert state.record_attempt("0.5.1", home) == i
    assert state.read_prepare(home).attempts_left("0.5.1") == 0
    state.undo_attempt("0.5.1", home)
    assert state.read_prepare(home).attempts_left("0.5.1") == 1
    state.set_refresh("0.5.1", True, home)
    state.set_declined("0.6.0", True, home)
    state.reset_budget("0.5.1", home)
    p = state.read_prepare(home)
    assert p.attempts_left("0.5.1") == 3 and p.refresh == {"0.5.1": True} and p.declined == ["0.6.0"]
    d = json.loads((home / "prepare.json").read_text(encoding="utf-8"))
    assert d["schema"] == "kerncount.prepare/1" and set(d) >= {"attempts", "refresh", "declined"}
    state.set_declined("0.6.0", False, home)
    assert state.read_prepare(home).declined == []


def test_prepare_json_garbage(home):
    (home / "prepare.json").write_bytes(b"\xff\xff")
    assert state.read_prepare(home).attempts == {}
    (home / "prepare.json").write_text(json.dumps({
        "schema": "kerncount.prepare/1", "attempts": {"0.5.1": 2, "../x": 1, "0.5.2": "many", "0.5.3": True},
        "refresh": {"0.5.1": "yes", "0.5.2": True}, "declined": ["0.6.0", 7, "rm -rf"]}), encoding="utf-8")
    p = state.read_prepare(home)
    assert p.attempts == {"0.5.1": 2} and p.refresh == {"0.5.2": True} and p.declined == ["0.6.0"]
    (home / "prepare.json").write_text("{", encoding="utf-8")
    (home / "prepare.json.bak").write_text(json.dumps({"schema": "kerncount.prepare/1", "attempts": {"0.5.1": 3}}), encoding="utf-8")
    assert state.read_prepare(home).attempts_left("0.5.1") == 0  # a torn file can't reset the budget


# ---------------------------------------------------------------- fs helpers

def test_read_json_tolerates_everything(tmp_path):
    p = tmp_path / "x.json"
    assert _fs.read_json(p) is None
    for blob in (b"", b"\x00", b"{", b'"str"', b"[]", b"\xef\xbb\xbf{}", b"{" * 50000):
        p.write_bytes(blob)
        assert _fs.read_json(p) is None
    p.write_bytes(b" " * (_fs.MAX_JSON + 10) + b"{}")
    assert _fs.read_json(p) is None


def test_atomic_write_failure_keeps_old(tmp_path, monkeypatch):
    p = tmp_path / "s.json"
    _fs.write_json_atomic(p, {"a": 1})

    def boom(*a):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        _fs.write_json_atomic(p, {"a": 2})
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1} and not p.with_name("s.json.tmp").exists()


def test_retry_on_windows_permission_error(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(_fs, "RETRY_DELAY", 0)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("AV scanner holds the file")
        return "ok"

    assert _fs.retry(flaky, delay=0) == "ok" and len(calls) == 3
    calls.clear()

    def always():
        calls.append(1)
        raise PermissionError("locked")

    with pytest.raises(PermissionError):
        _fs.retry(always, delay=0)
    assert len(calls) == 5
