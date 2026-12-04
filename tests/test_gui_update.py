"""The web interface's side of the updater (issue 07): launcher protocol (started.json, /api/health, /api/version,
exit 75), the D1 automatic preparation, the D5 gate-1 banner, the D12 failure banner, About settings and "Install
another version". No network: releases come from the local server in update_fakes, uv is the fake uv."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from kerncount import gui, gui_update  # noqa: E402
from kerncount.update import release, state  # noqa: E402
from test_gui import Server  # noqa: E402
from update_fakes import ReleaseServer, install_fake_uv, make_release, uv_calls, write_ready  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "update-contract"
SRC = Path(__file__).resolve().parents[1] / "src"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake uv/python are POSIX scripts")


# ================================================================ contract: started.json + /api/health

HEALTH = json.loads((FIX / "health.json").read_text("utf-8"))


def launcher_accepts(started: str | None, status: int, health: str, version: str) -> bool:
    """The launcher's rule (launcher/supervise.go healthySince), restated: started.json names `version` and a port
    in 1..65535, and /api/health answers 200 with {"ok": true, "version": version}."""
    if started is None:
        return False
    try:
        s = json.loads(started)
    except ValueError:
        return False
    port = s.get("port") if isinstance(s, dict) else None
    if not isinstance(s, dict) or s.get("version") != version or not isinstance(port, int) or isinstance(port, bool) \
            or not 0 < port <= 65535:
        return False
    if status != 200:
        return False
    try:
        h = json.loads(health)
    except ValueError:
        return False
    return isinstance(h, dict) and h.get("ok") is True and h.get("version") == version


@pytest.mark.parametrize("case", HEALTH["cases"], ids=[c["what"] for c in HEALTH["cases"]])
def test_health_contract_cases(case):
    started = case["started"].replace("PORT", "8765") if case["started"] is not None else None
    assert launcher_accepts(started, case["status"], case["health"], case["version"]) is case["healthy"]


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "ws" / "data").mkdir(parents=True)
    return tmp_path / "ws"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """The per-user GUI config in a temporary file (never the real ~/.kerncount_gui.json)."""
    monkeypatch.setattr(gui, "CONFIG", tmp_path / "gui.json")
    return tmp_path / "gui.json"


def _get(port, path, token=False):
    url = f"http://127.0.0.1:{port}{path}" + (f"?t={gui.TOKEN}" if token else "")
    try:
        r = urllib.request.urlopen(url, timeout=10)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_real_gui_output_satisfies_the_launcher(ws, cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("KERNCOUNT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KERNCOUNT_LAUNCHER", "2")
    s = Server(ws)
    try:
        p = gui_update.write_started(s.port)
        started = p.read_text("utf-8")
        assert sorted(json.loads(started)) == HEALTH["gui_writes"]["started_keys"]
        assert json.loads(started)["pid"] == os.getpid()
        code, body = _get(s.port, "/api/health")  # no token: the launcher has none
        assert sorted(json.loads(body)) == HEALTH["gui_writes"]["health_keys"]
        assert launcher_accepts(started, code, body, gui_update.running_version())
        code, body = _get(s.port, "/api/version")
        assert code == 200 and json.loads(body) == {"version": gui_update.running_version()}
        assert s.call("/api/update/status", token=False)[0] == 403  # everything else still needs the token
    finally:
        s.close()


def test_no_started_json_without_the_launcher(tmp_path, monkeypatch):
    monkeypatch.setenv("KERNCOUNT_HOME", str(tmp_path))
    monkeypatch.delenv("KERNCOUNT_LAUNCHER", raising=False)
    assert gui_update.write_started(1234) is None and not (tmp_path / "started.json").exists()


def _cli_gui(ws, home, port_arg="0", **env):
    e = {k: v for k, v in os.environ.items() if not k.startswith("KERNCOUNT_")}
    e.update(KERNCOUNT_HOME=str(home), KERNCOUNT_LAUNCHER="2", KERNCOUNT_NO_UPDATE_CHECK="1", HOME=str(home),
             PYTHONPATH=str(SRC), PYTHONIOENCODING="utf-8", **env)  # as the launcher sets it
    return subprocess.Popen([sys.executable, "-m", "kerncount.cli", "gui", str(ws), "--no-browser", "--port", port_arg],
                            env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace")


def _wait_started(home, proc, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            return json.loads((home / "started.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        assert proc.poll() is None, proc.stdout.read()
        time.sleep(0.1)
    raise AssertionError("no started.json")


def _post(port, path, body, token):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Token": token})
    try:
        r = urllib.request.urlopen(req, timeout=10)
        return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_restart_now_exits_75_through_the_real_cli(ws, tmp_path):
    """`kerncount gui --no-browser --port <n>` (what the launcher passes on a restart): started.json after listen,
    health, then "Restart now" shuts down like Quit and the process exits with 75."""
    home = tmp_path / "home"
    proc = _cli_gui(ws, home)
    try:
        st = _wait_started(home, proc)
        assert st["version"] == gui_update.running_version()
        if os.name == "nt" and sys.prefix != sys.base_prefix:
            # a Windows venv's python.exe is a redirector that runs the base interpreter as its child: started.json
            # names that child (nothing reads the pid; the launcher matches version + health), not proc.pid
            assert isinstance(st["pid"], int) and st["pid"] > 0
        else:
            assert st["pid"] == proc.pid
        code, body = _get(st["port"], "/api/health")
        assert launcher_accepts((home / "started.json").read_text(encoding="utf-8"), code, body, st["version"])
        page = _get(st["port"], "/")[1]
        token = re.search(r'name="kerncount-token" content="([^"]+)"', page)[1]
        code, res = _post(st["port"], "/api/update/restart", {}, token)
        assert code == 200, res
        assert proc.wait(30) == 75
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_restart_reuses_the_port_it_is_given(ws, tmp_path):
    home = tmp_path / "home"
    p1 = _cli_gui(ws, home)
    try:
        port = _wait_started(home, p1)["port"]
    finally:
        p1.kill()
        p1.wait()
    (home / "started.json").unlink()
    p2 = _cli_gui(ws, home, port_arg=str(port))
    try:
        assert _wait_started(home, p2)["port"] == port
    finally:
        p2.kill()
        p2.wait()


class _FakeJob:
    label, returncode, log = "run E", None, []
    running = True

    class proc:
        @staticmethod
        def terminate():
            pass


def test_restart_refused_while_a_job_runs_and_without_launcher(ws, cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("KERNCOUNT_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KERNCOUNT_LAUNCHER", "2")
    s = Server(ws)
    try:
        s.state.job = _FakeJob()
        code, res = s.call("/api/update/restart", body={})
        assert code == 400 and "job is running" in res["error"] and s.state.exit_code is None
        s.state.job = None
        s.state.updater.launcher = 0  # a source install: exit 75 would just quit
        code, res = s.call("/api/update/restart", body={})
        assert code == 400 and "launcher" in res["error"]
        s.state.updater.launcher = 2
        code, res = s.call("/api/update/restart", body={})
        assert code == 200 and s.state.exit_code == 75
    finally:
        s.httpd.server_close()


# ================================================================ update flow (fake release server + fake uv)

@pytest.fixture
def env(tmp_path, monkeypatch, cfg):
    home = tmp_path / "home"
    envs = home / "versions"
    envs.mkdir(parents=True)
    srv = ReleaseServer(tmp_path / "srv")
    uv = install_fake_uv(tmp_path / "fakeuv")
    for k in list(os.environ):
        if k.startswith(("KERNCOUNT_", "FAKE_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("KERNCOUNT_HOME", str(home))
    monkeypatch.setenv("KERNCOUNT_ENVS", str(envs))
    monkeypatch.setenv("KERNCOUNT_UV", str(uv))
    monkeypatch.setenv("KERNCOUNT_LAUNCHER", "2")
    monkeypatch.setenv("KERNCOUNT_UPDATE_URL", srv.base + "/rel")
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv.log"))
    monkeypatch.setattr(gui_update, "RELEASES_API", srv.base + "/api/releases")
    write_ready(envs / "0.5.1")
    (home / "state.json").write_text(json.dumps({"schema": "kerncount.state/1", "current": "0.5.1",
                                                 "pending": None, "old": None, "legacy": None}), encoding="utf-8")
    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True)

    class E:
        pass

    e = E()
    e.home, e.envs, e.srv, e.uv, e.log, e.ws = home, envs, srv, uv, tmp_path / "uv.log", ws

    def hist(*pairs):
        return [{"version": v, "published": "2026-12-10", "results_impact": i,
                 "results_impact_detail": [f"tumour_volume: change in {v}"] if i != "none" else []}
                for v, i in pairs]
    e.hist = hist
    e.publish = lambda v, impact="none", history=None, **kw: make_release(
        srv.root / "rel", v, impact=impact, history=history or hist((v, impact), ("0.5.1", "none")), **kw)
    e.updater = lambda **kw: gui_update.Updater(lambda: ws, gui.read_config, gui.update_config, **{
        "installed": "0.5.1", "dev": False, **kw})
    yield e
    srv.close()


def _wait(u, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        with u.lock:
            if u.job is None and not u.checking:
                return u.last
        time.sleep(0.05)
    raise AssertionError("preparation did not finish")


@posix_only
@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_none_release_is_prepared_without_a_click(env):
    env.publish("0.5.2")
    u = env.updater()
    u.check_now(force=True)
    last = _wait(u)
    assert last["ok"] and not last["user"], last
    assert state.read_state(env.home, env.envs).pending == "0.5.2"
    s = u.status()
    assert s["banner"] == {"kind": "ready", "version": "0.5.2", "restart": True}
    assert s["impact"]["value"] == "none" and s["latest"]["version"] == "0.5.2"
    assert any(x[:2] == ["pip", "sync"] for x in uv_calls(env.log))
    assert s["output"]["lines"] and s["output"]["lines"][0].startswith("$ ")  # streamed uv output
    assert u.output(len(s["output"]["lines"]), s["output"]["run"])["lines"] == []


@posix_only
@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_may_change_results_waits_for_the_click_and_lists_locked_projects(env):
    env.publish("0.5.2", "may-change-results")
    prj = env.ws / "analysis" / "T"
    prj.mkdir(parents=True)
    (prj / "settings.toml").write_text('[experiment]\ntype = "tumour_volume"\n', encoding="utf-8")
    (prj / "stats_long.csv").write_text("family,note\nvolume,lock 0123456789ab\n", encoding="utf-8")
    (prj / "lock_log.csv").write_text("at,action,results_lock,settings_lock,reason\n", encoding="utf-8")
    (prj / "provenance.json").write_text(json.dumps({"software": {"kerncount": "0.5.1"}}), encoding="utf-8")
    same = env.ws / "analysis" / "Same"  # built with the target version: not listed
    same.mkdir()
    (same / "settings.toml").write_text('[experiment]\ntype = "tumour_volume"\n', encoding="utf-8")
    (same / "stats_long.csv").write_text("family,note\nvolume,lock 0123456789ab\n", encoding="utf-8")
    (same / "provenance.json").write_text(json.dumps({"software": {"kerncount": "0.5.2"}}), encoding="utf-8")
    cells = env.ws / "analysis" / "Cells"  # cell counts: no locked plan
    cells.mkdir()
    (cells / "settings.toml").write_text("[experiment]\n", encoding="utf-8")
    (cells / "stats_long.csv").write_text("family,note\nx,lock 0123456789ab\n", encoding="utf-8")

    u = env.updater()
    u.check_now(force=True)
    _wait(u)
    assert u.last is None and not uv_calls(env.log)  # nothing prepared
    s = u.status()
    assert s["banner"]["kind"] == "may-change" and s["impact"]["value"] == "may-change-results"
    assert [r["version"] for r in s["impact"]["releases"]] == ["0.5.2"]
    assert s["impact"]["releases"][0]["detail"] == ["tumour_volume: change in 0.5.2"]
    assert s["locked_projects"] == [dict(name="T", built_with="0.5.1", plan_lock="0123456789ab", lock_log=True)]

    assert "will not be installed" in u.decline("0.5.2")  # "Not now"
    assert state.read_prepare(env.home).declined == ["0.5.2"]
    assert u.status()["banner"] is None
    u.check_now()  # a later check does not bring it back, nor prepare it
    assert u.status()["banner"] is None and u.job is None

    u.update("0.5.2")  # "Update anyway" (About still offers it)
    assert _wait(u)["ok"]
    assert state.read_prepare(env.home).declined == []
    assert u.status()["banner"]["kind"] == "ready"


@posix_only
def test_cumulative_impact_over_skipped_releases(env):
    env.publish("0.5.3", history=env.hist(("0.5.3", "none"), ("0.5.2", "may-change-results"), ("0.5.1", "none")))
    u = env.updater()
    u.check_now(force=True)
    _wait(u)
    s = u.status()
    assert s["banner"]["kind"] == "may-change" and [r["version"] for r in s["impact"]["releases"]] == ["0.5.2"]
    assert u.job is None and u.last is None


@posix_only
@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_failure_budget_then_try_again(env, monkeypatch):
    env.publish("0.5.2")
    monkeypatch.setenv("FAKE_UV_FAIL", "sync")
    for attempt in range(1, 4):  # one automatic attempt per start (a new GUI session each time)
        u = env.updater()
        u.check_now()
        last = _wait(u)
        assert last and not last["ok"] and not last["user"], last
        s = u.status()
        if attempt < 3:
            assert s["banner"] is None, s["banner"]  # silent while attempts are left
            u.check_now()  # the same session never loops
            assert u.job is None
    assert s["banner"]["kind"] == "failed" and s["banner"]["budget"] and s["attempts_left"] == 0
    assert "Installing the dependencies failed" in s["banner"]["message"]
    u = env.updater()  # next start: still the banner, with the reason from the config, no new attempt
    u.check_now()
    assert u.job is None
    b = u.status()["banner"]
    assert b["kind"] == "failed" and "Installing the dependencies failed" in b["message"]
    monkeypatch.delenv("FAKE_UV_FAIL")
    u.update("0.5.2")  # Try again: a fresh budget
    assert _wait(u)["ok"]
    s = u.status()
    assert s["banner"]["kind"] == "ready" and s["error"] is None


@posix_only
def test_cancel_deletes_the_partial_folder_and_keeps_the_budget(env, monkeypatch):
    env.publish("0.5.2")
    monkeypatch.setenv("FAKE_UV_SLEEP", "20")
    gui.update_config(update_prepare=False)
    u = env.updater()
    u.check_now(force=True)
    u.update("0.5.2")
    end = time.time() + 30
    while u.status()["preparing"]["step"] != "dependencies" and time.time() < end:
        time.sleep(0.05)
    assert u.status()["banner"]["kind"] == "preparing"
    assert u.restart_refusal() and "being prepared" in u.restart_refusal()
    u.cancel()
    last = _wait(u)
    assert last["cancelled"] and not (env.envs / "0.5.2").exists()
    s = u.status()
    assert s["attempts_left"] == 3 and s["banner"]["kind"] == "available" and s["pending"] is None


def test_launcher_too_old_source_install_and_dev_builds(env):
    env.publish("0.5.2", min_launcher=3)
    u = env.updater()
    u.check_now(force=True)
    _wait(u)
    assert u.status()["banner"]["kind"] == "launcher-too-old" and u.job is None
    with pytest.raises(ValueError, match="new kerncount launcher"):
        u.update("0.5.2")

    env.publish("0.5.2")
    src = env.updater(launcher=0)  # git clone / setup script: notify only
    src.check_now(force=True)
    assert src.status()["banner"]["kind"] == "source" and src.job is None
    with pytest.raises(ValueError, match="launcher"):
        src.update("0.5.2")
    assert src.restart_refusal()

    dev = env.updater(launcher=0, dev=True)  # a development build: no nagging about patch releases
    dev.check_now()
    assert dev.status()["banner"] is None
    env.publish("0.6.0", history=env.hist(("0.6.0", "none"), ("0.5.1", "none")))
    dev.check_now(force=True)
    b = dev.status()
    assert b["banner"]["kind"] == "source" and b["impact"]["value"] == "may-change-results"  # dev = unknown


def test_settings_toggles_and_env_opt_out(env, monkeypatch):
    env.publish("0.5.2")
    u = env.updater()
    assert u.set_settings({"prepare": False}) == dict(check=True, prepare=False, env_disabled=False)
    assert json.loads(gui.CONFIG.read_text(encoding="utf-8"))["update_prepare"] is False
    u.check_now(force=True)
    _wait(u)
    s = u.status()
    assert s["banner"]["kind"] == "available" and u.last is None and s["auto"] == "automatic preparation is off"
    with pytest.raises(ValueError):
        u.set_settings({"check": "yes"})

    gui.update_config(workspace="/somewhere")  # the workspace setting survives update settings and vice versa
    u.set_settings({"check": False})
    c = json.loads(gui.CONFIG.read_text(encoding="utf-8"))
    assert c["workspace"] == "/somewhere" and c["update_check"] is False and c["update_prepare"] is False

    hits = dict(env.srv.hits)
    u.check_now()  # turned off: answered from the cache, no request
    assert env.srv.hits == hits and u.result.disabled == "setting"
    u.set_settings({"check": True})
    _wait(u)
    monkeypatch.setenv("KERNCOUNT_NO_UPDATE_CHECK", "1")  # IT-managed: no request even when forced
    u.check_now(force=True)
    assert env.srv.hits == hits and u.result.disabled == "env" and u.settings()["env_disabled"]


@posix_only
def test_rolled_back_notice_and_no_automatic_retry(env, monkeypatch):
    env.publish("0.5.2")
    monkeypatch.setenv("KERNCOUNT_ROLLED_BACK", "0.5.2")
    u = env.updater()
    u.start()
    _wait(u)
    s = u.status()
    assert [n["kind"] for n in s["notices"]][:1] == ["rolled-back"]
    assert "Update 0.5.2 failed to start; you are back on 0.5.1" in s["notices"][0]["text"]
    assert u.last is None and s["auto"] == "it failed to start before" and s["banner"]["kind"] == "available"
    assert any(n["kind"] == "test-source" for n in s["notices"])  # KERNCOUNT_UPDATE_URL is visible


@posix_only
@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_install_another_version(env):
    env.publish("0.5.0", history=env.hist(("0.5.0", "none")))
    env.publish("0.5.2", impact="may-change-results")
    env.srv.routes["/api/releases"] = (200, {"Content-Type": "application/json"}, json.dumps([
        {"tag_name": "v0.5.2", "published_at": "2026-12-10T00:00:00Z"},
        {"tag_name": "v0.5.1", "published_at": "2026-12-05T00:00:00Z"},
        {"tag_name": "v0.6.0-rc1", "prerelease": True}, {"tag_name": "v0.7.0", "draft": True},
        {"tag_name": "v0.5.0", "published_at": "2026-12-01T00:00:00Z"},
        {"tag_name": "v0.4.2", "published_at": "2026-11-01T00:00:00Z"}]).encode())
    u = env.updater()
    rels = u.releases()
    assert [r["version"] for r in rels] == ["0.5.2", "0.5.1", "0.5.0", "0.4.2"]
    assert [r["installed"] for r in rels] == [False, True, False, False] and rels[0]["newer"]
    with pytest.raises(ValueError, match="Confirm"):
        u.install_other("0.5.0", False)
    with pytest.raises(ValueError, match="no update information"):
        u.install_other("0.4.2", True)
    with pytest.raises(ValueError, match="installed version"):
        u.install_other("0.5.1", True)
    msg = u.install_other("0.5.0", True)
    assert "replaces kerncount 0.5.1 the next time" in msg
    assert _wait(u)["ok"] and state.read_state(env.home, env.envs).pending == "0.5.0"
    assert json.loads(gui.CONFIG.read_text(encoding="utf-8"))["update_hold"] == "0.5.0"


def test_install_list_offline_is_one_sentence(env):
    env.srv.close()
    u = env.updater()
    with pytest.raises(ValueError, match="Could not reach GitHub"):
        u.releases()


def test_hold_blocks_auto_update_after_a_downgrade(env):
    env.publish("0.5.2")
    gui.update_config(update_hold="0.5.1")  # the user installed 0.5.1 on purpose
    u = env.updater()
    u.check_now(force=True)
    _wait(u)
    s = u.status()
    assert u.last is None and s["banner"]["kind"] == "available" and "on purpose" in s["auto"]


@posix_only
@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_about_shows_published_and_flags_an_older_latest(env):
    """A caching proxy serving an old latest.json is visible: About shows `published`, and a latest older than the
    installed version is flagged (prior-art gap 5)."""
    env.publish("0.5.0", history=env.hist(("0.5.0", "none")))
    u = env.updater()  # installed 0.5.1
    u.check_now(force=True)
    _wait(u)
    s = u.status()
    assert s["latest"]["published"] == "2026-12-10" and s["latest_stale"] and not s["newer"]
    env.publish("0.5.2")
    u.check_now(force=True)
    _wait(u)
    assert not u.status()["latest_stale"]
    d = env.updater(dev=True)  # a development build is never flagged
    env.publish("0.5.0", history=env.hist(("0.5.0", "none")))
    d.check_now(force=True)
    _wait(d)
    assert not d.status()["latest_stale"]


def test_locked_projects_without_analysis_folder(tmp_path):
    assert gui_update.locked_projects(None, "0.5.2") == []
    assert gui_update.locked_projects(tmp_path / "nope", "0.5.2") == []
    prj = tmp_path / "analysis" / "Old"
    prj.mkdir(parents=True)
    (prj / "settings.toml").write_text('[experiment]\ntype = "tumour_volume"\n', encoding="utf-8")
    (prj / "stats_long.csv").write_text("family,note\nvolume,lock 0123456789ab\n", encoding="utf-8")
    got = gui_update.locked_projects(tmp_path / "analysis", "0.5.2")
    assert got == [dict(name="Old", built_with="unknown", plan_lock="0123456789ab", lock_log=False)]
    (prj / "stats_long.csv").write_text("family,note\nvolume,\n", encoding="utf-8")  # no results lock: not locked
    assert gui_update.locked_projects(tmp_path / "analysis", "0.5.2") == []


def test_release_list_parser():
    assert gui_update.parse_release_list([{"tag_name": "v0.10.0"}, {"tag_name": "v0.9.9"}, {"tag_name": "x"},
                                          "junk", {"tag_name": "v0.10.0"}])[0]["version"] == "0.10.0"
    with pytest.raises(ValueError):
        gui_update.parse_release_list({"message": "rate limited"})


def test_update_endpoints_over_http(env):
    env.publish("0.5.2", "may-change-results")
    s = Server(env.ws)
    try:
        s.state.updater = env.updater()
        code, st = s.call("/api/update/status")
        assert code == 200 and st["installed"] == "0.5.1" and st["mode"] == "launcher"
        assert [k for k, _ in st["steps"]][-1] == "ready"
        code, res = s.call("/api/update/check", body={})
        assert code == 200
        _wait(s.state.updater)
        code, st = s.call("/api/update/status")
        assert st["banner"]["kind"] == "may-change" and st["latest"]["notes_md"].startswith("## 0.5.2")
        code, res = s.call("/api/update/settings", body={"prepare": False})
        assert code == 200 and res["settings"]["prepare"] is False
        code, res = s.call("/api/update/decline", body={"version": "0.5.2"})
        assert code == 200 and s.call("/api/update/status")[1]["banner"] is None
        code, res = s.call("/api/update/install", body={"version": "0.5.0"})
        assert code == 400 and "Confirm" in res["error"]
        code, res = s.call("/api/update/log")
        assert code == 200 and "check" in res["text"] and res["path"].endswith("update.log")
        assert s.call("/api/update/nonsense", body={})[0] == 400
    finally:
        s.close()


NODE_MD = r"""
const vm = require("vm"), fs = require("fs");
const ctx = { esc: s => String(s ?? "").replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";"), S: {}, console };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + "\n;this.mdToHtml = mdToHtml;", ctx);
process.stdout.write(JSON.stringify(JSON.parse(process.argv[3]).map(x => ctx.mdToHtml(x))));
"""


def test_release_notes_markdown_has_no_html_passthrough(tmp_path):
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = tmp_path / "md.js"
    script.write_text(NODE_MD, encoding="utf-8")
    notes = ["## What's new\n- **faster** `run`\n- see [docs](https://example.org/a)\n\nPlain text.",
             "<script>x()</script>\n<img src=x onerror=y>",
             "[bad](javascript:alert(1)) [ok](https://x.org/\"onmouseover=\"y)",
             "```\n<b>code</b>\n```"]
    r = subprocess.run([node, str(script), str(Path(gui.__file__).with_name("web") / "update.js"), json.dumps(notes)],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    md, evil, links, code = json.loads(r.stdout)
    assert "<h5>What&#39;s new</h5>" in md and "<li><b>faster</b> <code>run</code></li>" in md and "<p>Plain text.</p>" in md
    assert 'href="https://example.org/a"' in md and 'rel="noopener noreferrer"' in md
    assert "<script" not in evil and "<img" not in evil and "&#60;script&#62;" in evil
    assert "href=\"javascript" not in links and "<a " in links and '"onmouseover' not in links
    assert "<pre" in code and "&#60;b&#62;code" in code
