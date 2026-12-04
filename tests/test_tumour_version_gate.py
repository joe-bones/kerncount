"""Issue 08 (spec §6.3, D5 gate 2, D13): before a run, results built by another kerncount version are compared with
the running one. Tumour projects (locked plan) block on `may change results` like a plan change and are released by
the same logged unlock (CLI --unlock, web interface Unlock); `none` runs and logs a `version` row. Cell-count /
intensity projects only warn."""
import json
from pathlib import Path

import pytest

from kerncount import gui_tumour, version_gate
from kerncount.tumour import lock_log
from kerncount.update import check as update_check

RUNNING = "0.5.2"


def _hist(*entries):
    """History entries newest first: ("0.5.1", "none", ["detail"]) ..."""
    return [{"version": v, "published": "2026-12-10", "results_impact": imp, "results_impact_detail": list(det)}
            for v, imp, det in entries]


def _release(version: str, history) -> dict:
    wname = f"kerncount-{version}-py3-none-any.whl"
    return {"schema": "kerncount.release/1", "version": version, "tag": f"v{version}", "published": "2026-12-10",
            "results_impact": history[0]["results_impact"], "results_impact_detail": [], "notes_md": "",
            "min_launcher": 2, "python": "3.12.8", "files": {"wheel": {"name": wname, "sha256": "a" * 64}},
            "history": history}


def _cache(home: Path, version: str, history) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / update_check.CACHE_NAME).write_text(json.dumps(
        {"schema": update_check.CACHE_SCHEMA, "checked_ts": 1.0, "release": _release(version, history)}), encoding="utf-8")


def _prov(folder: Path, version: str | None, settings: dict | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    doc = {"software": {"kerncount": version}} if version else {}
    if settings is not None:
        doc["settings"] = settings
    (folder / "provenance.json").write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    monkeypatch.setenv("KERNCOUNT_HOME", str(h))
    monkeypatch.setattr(version_gate, "running_version", lambda: RUNNING)
    return h


NONE_HIST = _hist(("0.5.2", "none", []), ("0.5.1", "none", []), ("0.5.0", "none", []))
MAY_HIST = _hist(("0.5.2", "none", []), ("0.5.1", "may-change-results", ["tumour: main-mass pick uses 3D contacts"]),
                 ("0.5.0", "none", []))


# ---------------------------------------------------------------- the comparison (version_gate.check)

def test_same_version_is_nothing(tmp_path, home):
    _prov(tmp_path, RUNNING)
    assert version_gate.check(tmp_path) is None


def test_combined_impact_none_and_may_change_with_release_details(tmp_path, home):
    _prov(tmp_path, "0.5.0")
    _cache(home, "0.5.2", NONE_HIST)
    v = version_gate.check(tmp_path)
    assert not v.blocks and v.transition == "0.5.0 -> 0.5.2"
    assert v.summary() == "kerncount 0.5.0 -> 0.5.2: results impact none"
    assert v.history_source == update_check.CACHE_NAME
    _cache(home, "0.5.2", MAY_HIST)
    v = version_gate.check(tmp_path)
    assert v.blocks and [e.version for e in v.impact.releases] == ["0.5.1"]
    text = "\n".join(v.lines())
    assert "0.5.1" in text and "main-mass pick uses 3D contacts" in text and "0.5.0" in text


def test_history_from_the_installed_versions_latest_json_when_the_check_cache_is_missing(tmp_path, home):
    _prov(tmp_path, "0.5.0")
    d = home / "downloads" / RUNNING
    d.mkdir(parents=True)
    (d / "latest.json").write_text(json.dumps(_release(RUNNING, NONE_HIST)), encoding="utf-8")
    v = version_gate.check(tmp_path)
    assert not v.blocks and v.history_source == f"downloads/{RUNNING}/latest.json"


@pytest.mark.parametrize("results, cache, why", [
    (None, NONE_HIST, "no provenance.json"),  # results predate provenance -> unknown version
    ("0.5.0", None, "no release history is available on this computer"),  # offline / never checked: said plainly
    ("0.5.0+dev.abc1234", NONE_HIST, "development build"),
    ("0.4.2", NONE_HIST, "not in the release history"),
    ("0.6.0", NONE_HIST, "newer kerncount"),
])
def test_unknown_counts_as_may_change_results_and_says_why(tmp_path, home, results, cache, why):
    _prov(tmp_path, results)
    if cache:
        _cache(home, "0.5.2", cache)
    v = version_gate.check(tmp_path)
    assert v.blocks and not v.impact.releases and why in v.impact.reason and why in " ".join(v.lines())


def test_a_dev_build_running_counts_as_may_change_results(tmp_path, home, monkeypatch):
    monkeypatch.setattr(version_gate, "running_version", lambda: "0.5.2+dev.abc1234")
    _prov(tmp_path, "0.5.0")
    _cache(home, "0.5.2", NONE_HIST)
    v = version_gate.check(tmp_path)
    assert v.blocks and "development build" in v.impact.reason


def test_the_message_lists_defaults_that_changed_between_the_versions(tmp_path, home):
    from kerncount import provenance, settings

    s = settings._merge(settings.DEFAULTS, {})
    eff = provenance.effective_settings(tmp_path, s)
    key = "project.date_order"
    old = dict(eff, **{key: {"value": "MDY", "source": "default", "default": "MDY"}})
    _prov(tmp_path, "0.5.0", old)
    _cache(home, "0.5.2", MAY_HIST)
    v = version_gate.check(tmp_path, s)
    assert [d["key"] for d in v.defaults] == [key]
    assert f'{key}: "MDY" -> "DMY"' in "\n".join(v.lines())


# ---------------------------------------------------------------- tumour: blocked like a plan change (CLI)

def _cli_project(tmp_path, monkeypatch):
    from test_tumour_gui import _tumour_project

    from kerncount.tumour import layout as layout_mod

    prj = _tumour_project(tmp_path, results=True)
    monkeypatch.chdir(tmp_path)

    class Reached(Exception):
        pass

    def reached(*a, **k):
        raise Reached()

    monkeypatch.setattr(layout_mod, "check", reached)  # stands for the rest of the run
    return prj, Reached


def test_cli_run_with_impact_none_runs_without_unlock(tmp_path, home, monkeypatch, capsys):
    from kerncount import cli

    prj, Reached = _cli_project(tmp_path, monkeypatch)
    _prov(prj, "0.5.0")
    _cache(home, "0.5.2", NONE_HIST)
    with pytest.raises(Reached):
        cli.main(["run", "T"])
    assert "0.5.0 -> 0.5.2: results impact none" in capsys.readouterr().out
    assert not (prj / lock_log.LOG).exists()  # the row is written by the run itself (results.analyse)


def test_cli_run_that_may_change_results_is_blocked_until_unlocked_with_a_reason(tmp_path, home, monkeypatch):
    from kerncount import cli

    prj, Reached = _cli_project(tmp_path, monkeypatch)
    _prov(prj, "0.5.0")
    _cache(home, "0.5.2", MAY_HIST)
    with pytest.raises(SystemExit) as e:
        cli.main(["run", "T"])
    msg = str(e.value)
    assert "0.5.0 -> 0.5.2" in msg and "may change results" in msg and "main-mass pick uses 3D contacts" in msg
    assert "--unlock" in msg and "Reinstall kerncount 0.5.0" in msg and "Unlock" in msg
    assert not (prj / lock_log.LOG).exists()
    with pytest.raises(SystemExit, match="reason"):
        cli.main(["run", "T", "--unlock", " "])
    with pytest.raises(Reached):
        cli.main(["run", "T", "--unlock", "the new pick was validated on the pilot data"])
    e = lock_log.entries(prj)
    assert [x["action"] for x in e] == ["unlock"] and e[0]["reason"] == "the new pick was validated on the pilot data"
    with pytest.raises(Reached):  # the unlock is in force until the run rebuilds the results
        cli.main(["run", "T"])


def test_results_without_provenance_are_blocked_and_the_offline_message_is_plain(tmp_path, home, monkeypatch):
    from kerncount import cli

    prj, _ = _cli_project(tmp_path, monkeypatch)
    (prj / "provenance.json").unlink()
    with pytest.raises(SystemExit) as e:
        cli.main(["run", "T"])
    assert "no provenance.json" in str(e.value) and "unknown -> 0.5.2" in str(e.value)
    _prov(prj, "0.5.0")  # known version, but no release history on this computer
    with pytest.raises(SystemExit, match="no release history is available on this computer"):
        cli.main(["run", "T"])


def test_a_plan_change_and_a_version_change_are_reported_together(tmp_path, home, monkeypatch):
    from kerncount import cli

    prj, Reached = _cli_project(tmp_path, monkeypatch)
    _prov(prj, "0.5.0")
    _cache(home, "0.5.2", MAY_HIST)
    p = prj / "settings.toml"
    p.write_text(p.read_text(encoding="utf-8").replace("mid_section_um = 20.0", "mid_section_um = 30.0"), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cli.main(["run", "T"])
    assert "settings.toml now has plan" in str(e.value) and "0.5.0 -> 0.5.2" in str(e.value)
    with pytest.raises(Reached):  # one unlock releases both
        cli.main(["run", "T", "--unlock", "thicker mid-section and new version, both decided before unblinding"])


# ---------------------------------------------------------------- tumour: the run logs a `version` row + report

@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_the_run_logs_a_version_row_printed_in_the_report(tmp_path, home):
    import numpy as np

    from kerncount.tumour import results
    from kerncount.tumour.results import lock as plan_lock
    from test_tumour_stats import _settings, _vol_table

    t = _vol_table(np.random.default_rng(10))
    vol = [{"name": "main_mass_volume", "column": "main_mass_volume_mm3", "role": "confirmatory"}]
    s = _settings(readouts=vol, sensitivity_permutations=99)
    results.analyse(tmp_path, t, s)
    h = plan_lock(s)[0]
    assert not (tmp_path / lock_log.LOG).exists()  # first run: nothing to compare
    _prov(tmp_path, "0.5.0")  # pretend the results came from 0.5.0
    _cache(home, "0.5.2", NONE_HIST)
    results.analyse(tmp_path, t, s)
    e = lock_log.entries(tmp_path)
    assert [x["action"] for x in e] == ["version"]
    assert e[0]["reason"] == "0.5.0 -> 0.5.2: results impact none" and e[0]["results_lock"] == h
    report = (tmp_path / "stats_report.md").read_text(encoding="utf-8")
    assert "version" in report and "0.5.0 -> 0.5.2: results impact none" in report
    # may change results after an unlock: the row names the unlock; the run ends the unlock
    _prov(tmp_path, "0.5.0")
    _cache(home, "0.5.2", MAY_HIST)
    lock_log.unlock(tmp_path, "new pick validated", h)
    results.analyse(tmp_path, t, s)
    acts = [(x["action"], x["reason"]) for x in lock_log.entries(tmp_path)]
    assert acts[-3][0] == "unlock" and acts[-2][0] == "version" and acts[-1][0] == "run"
    assert "may change results (0.5.1)" in acts[-2][1] and "after the unlock" in acts[-2][1]
    assert lock_log.status(tmp_path, h)["locked"]


@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_a_run_that_crashes_mid_way_keeps_the_old_provenance(tmp_path, home, monkeypatch):
    """provenance.json is written last: a crash must not stamp the running version on the old results."""
    import numpy as np

    from kerncount import provenance
    from kerncount.tumour import results
    from test_tumour_stats import _settings, _vol_table

    t = _vol_table(np.random.default_rng(10))
    s = _settings(readouts=[{"name": "main_mass_volume", "column": "main_mass_volume_mm3",
                             "role": "confirmatory"}], sensitivity_permutations=99)
    results.analyse(tmp_path, t, s)
    _prov(tmp_path, "0.5.0")

    def boom(*a, **k):
        raise RuntimeError("crash mid-run")

    monkeypatch.setattr(results, "_excel", boom)
    with pytest.raises(RuntimeError):
        results.analyse(tmp_path, t, s)
    assert provenance.read(tmp_path)["software"]["kerncount"] == "0.5.0"


def test_record_version_without_an_unlock_says_so(tmp_path, home):
    from test_tumour_gui import _stats_long

    _stats_long(tmp_path, "aaaaaaaaaaaa")
    _prov(tmp_path, "0.5.0")
    _cache(home, "0.5.2", MAY_HIST)
    v = version_gate.check(tmp_path, details=False)
    row = lock_log.record_version(tmp_path, v, "aaaaaaaaaaaa")
    assert row["action"] == "version" and "without a logged unlock" in row["reason"]
    assert lock_log.record_version(tmp_path, None, "aaaaaaaaaaaa") is None


# ---------------------------------------------------------------- tumour: web interface (status, attention, unlock)

def test_web_interface_shows_the_block_and_its_unlock_releases_the_run(tmp_path, home):
    from test_tumour_gui import _tumour_project

    prj = _tumour_project(tmp_path, results=True)
    st = gui_tumour.lock_status(prj)
    assert st["version"] is None  # same version
    _prov(prj, "0.5.0")
    _cache(home, "0.5.2", MAY_HIST)
    st = gui_tumour.lock_status(prj)
    assert st["version"]["blocks"] and st["version"]["releases"] == ["0.5.1"] and st["locked"]
    att = {a["key"]: a for a in gui_tumour.overview(prj)["attention"]}
    assert att["version"]["level"] == "error" and "0.5.1" in att["version"]["text"]
    r = gui_tumour.unlock(prj, "new version accepted by the lab")
    assert "0.5.2" in r["message"] and not r["lock"]["locked"]
    note = lock_log.enforce(prj, st["settings_lock"], None, version_gate.check(prj, details=False))
    assert "unlocked" in note and "0.5.0 -> 0.5.2" in note
    _cache(home, "0.5.2", NONE_HIST)
    att = {a["key"]: a for a in gui_tumour.overview(prj)["attention"]}
    assert att["version"]["level"] == "info"


# ---------------------------------------------------------------- cell count / intensity: warning only

@pytest.mark.slow  # a full cell-count run + two generation builds (~3 min)
def test_cell_count_projects_only_warn_and_note_it_in_the_generation(tmp_path, home, monkeypatch, capsys):
    from kerncount import discover, pipeline, settings, settings_form
    from test_intensity import _synthetic_interleaved

    monkeypatch.setattr(version_gate, "running_version", lambda: version_gate.provenance.version_string())
    raw = tmp_path / "raw"
    _synthetic_interleaved(raw)
    prj = tmp_path / "prj"
    prj.mkdir()
    settings.write_template(prj, raw)
    sp = prj / "settings.toml"
    sp.write_text(settings_form.update_text(sp.read_text(encoding="utf-8"), settings_form.coerce({
        "channels": {"files": "interleaved", "file_order": "Ki67, DAPI", "segment": "DAPI"},
        "segmentation": {"backend": "classical"}})), encoding="utf-8")
    discover.write_layout(discover.scan(raw, files="interleaved", n_channels=2), prj / "layout.csv")
    pipeline.run(prj, no_review=True)
    g1 = prj / "generations" / "g1"
    prov = json.loads((g1 / "provenance.json").read_text(encoding="utf-8"))
    prov["software"]["kerncount"] = "0.4.2"
    (g1 / "provenance.json").write_text(json.dumps(prov), encoding="utf-8")
    capsys.readouterr()
    pipeline.regenerate(prj)  # not rebuilt: a warning naming the rebuild command
    out = capsys.readouterr().out
    assert "WARNING: g1: kerncount 0.4.2 ->" in out and "may change results" in out and "--rebuild g1" in out
    pipeline.regenerate(prj, rebuild=["g1"])  # rebuilt: never blocked; the README notes the earlier version
    assert "previously built with another version: kerncount 0.4.2 ->" in (g1 / "README.txt").read_text(encoding="utf-8")
    assert not (prj / lock_log.LOG).exists()
