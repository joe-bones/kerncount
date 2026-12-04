"""Provenance per generation (spec D6, issue 01): source tagging, dev-version stamp, diff_provenance."""
import json
import sys
from pathlib import Path

import pytest

import kerncount
from kerncount import provenance, settings


def _prj(tmp_path, toml: str):
    (tmp_path / "settings.toml").write_text(toml, encoding="utf-8")
    return tmp_path


def test_effective_settings_tag_default_project_and_unknown_keys(tmp_path):
    prj = _prj(tmp_path, '[analysis]\nreference = "Ctrl"\n[project]\ncsv_delimiter = ","\n'
                         '[experiment]\nmystery_key = 3\n')
    eff = provenance.effective_settings(prj)
    # a value the project sets that differs from the default
    assert eff["analysis.reference"] == {"value": "Ctrl", "source": "project",
                                         "default": settings.DEFAULTS["analysis"]["reference"]}
    # set in settings.toml at its default value: still the project's value (it no longer follows the version)
    assert eff["project.csv_delimiter"] == {"value": ",", "source": "project", "default": ","}
    # a key the code does not know: project, no default
    assert eff["experiment.mystery_key"] == {"value": 3, "source": "project", "default": None}
    # not in settings.toml: follows the version
    assert eff["project.date_order"] == {"value": "DMY", "source": "default", "default": "DMY"}
    # every effective key is present (DEFAULTS flattened + the unknown key)
    assert set(provenance._flatten(settings.DEFAULTS)) | {"experiment.mystery_key"} == set(eff)


def test_effective_settings_without_settings_file_tag_changed_values_as_project(tmp_path):
    s = settings._merge(settings.DEFAULTS, {"analysis": {"reference": "Vehicle"}})
    eff = provenance.effective_settings(tmp_path, s)
    assert eff["analysis.reference"]["source"] == "project"
    assert eff["project.date_order"]["source"] == "default"


def test_tumour_projects_include_the_tumour_defaults(tmp_path):
    from kerncount.tumour.config import DEFAULTS as TD

    prj = _prj(tmp_path, '[experiment]\ntype = "tumour_volume"\n[tumour]\nslab_um = 55.0\n')
    eff = provenance.effective_settings(prj)
    assert eff["tumour.slab_um"] == {"value": 55.0, "source": "project", "default": TD["slab_um"]}
    assert eff["tumour.mid_section_um"] == {"value": TD["mid_section_um"], "source": "default",
                                            "default": TD["mid_section_um"]}


def test_dev_version_stamp(tmp_path, monkeypatch):
    v = kerncount.__version__
    installed = tmp_path / "site-packages" / "kerncount"
    installed.mkdir(parents=True)
    assert provenance.version_string(installed) == v  # a release (installed wheel)
    src = tmp_path / "repo" / "src" / "kerncount"
    src.mkdir(parents=True)
    assert provenance.version_string(src) == f"{v}+dev"  # source build without git
    (tmp_path / "repo" / ".git").mkdir()
    monkeypatch.setattr(provenance, "_git_hash", lambda root: "abc1234")
    assert provenance.version_string(src) == f"{v}+dev.abc1234"
    monkeypatch.setattr(provenance, "_git_hash", lambda root: None)
    assert provenance.version_string(src) == f"{v}+dev"  # git unavailable: still marked as a dev build


@pytest.mark.skipif(Path(kerncount.__file__).parent.parent.name != "src",
                    reason="kerncount is imported from an installed wheel (site-packages), not this checkout's src/")
def test_running_from_this_checkout_is_a_dev_build():
    assert provenance.version_string().startswith(kerncount.__version__ + "+dev")


def test_lock_hash_from_ready_json_only_under_the_launcher(tmp_path, monkeypatch):
    (tmp_path / "READY.json").write_text(json.dumps({"lock_sha256": "f" * 64}), encoding="utf-8")
    monkeypatch.delenv("KERNCOUNT_ENVS", raising=False)
    assert provenance.lock_sha256(tmp_path) is None
    monkeypatch.setenv("KERNCOUNT_ENVS", str(tmp_path / "envs"))
    assert provenance.lock_sha256(tmp_path) == "f" * 64
    assert provenance.lock_sha256(tmp_path / "nowhere") is None


def test_stardist_weights_hash(tmp_path):
    assert provenance.stardist_weights_sha256([tmp_path / "none"]) is None
    m = tmp_path / "2D_versatile_fluo"
    m.mkdir()
    (m / "config.json").write_text("{}", encoding="utf-8")
    (m / "weights_best.h5").write_bytes(b"w1")
    h1 = provenance.stardist_weights_sha256([tmp_path / "none", m])
    (m / "weights_best.h5").write_bytes(b"w2")
    assert len(h1) == 64 and provenance.stardist_weights_sha256([m]) != h1


def test_write_collects_software_libraries_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KERNCOUNT_LAUNCHER", "2")
    prj = _prj(tmp_path, '[analysis]\nreference = "Ctrl"\n')
    out = tmp_path / "g1"
    out.mkdir()
    prov = provenance.write(out, prj)
    assert json.loads((out / "provenance.json").read_text(encoding="utf-8")) == prov
    sw = prov["software"]
    assert sw["kerncount"].startswith(kerncount.__version__) and sw["launcher"] == "2"
    assert sw["python"] == ".".join(map(str, sys.version_info[:3]))
    assert {"platform", "lock_sha256", "stardist_weights_sha256"} <= set(sw)
    libs = prov["libraries"]
    assert "numpy" in libs and "pandas" in libs and list(libs) == sorted(libs, key=str.lower)
    lines = provenance.about_lines(prov)
    assert sw["kerncount"] in lines[0] and any("analysis.reference" in x for x in lines)


def _prov(libs, eff, version="0.5.0"):
    return {"software": {"kerncount": version}, "libraries": libs, "settings": eff}


def _e(value, source="default", default=None):
    return {"value": value, "source": source, "default": value if source == "default" else default}


def test_diff_provenance():
    a = _prov({"numpy": "2.0.0", "scipy": "1.13.0", "old": "1"},
              {"s.thr": _e(1.0), "s.same": _e(2), "s.user": _e(5, "project", 3), "s.pin": _e(3, "project", 3),
               "s.gone": _e(7)},
              "0.5.0")
    b = _prov({"numpy": "2.1.0", "scipy": "1.13.0", "new": "2"},
              {"s.thr": _e(1.5), "s.same": _e(2), "s.user": _e(6, "project", 3), "s.pin": _e(4),
               "s.added": _e(0)},
              "0.5.1")
    d = provenance.diff_provenance(a, b)
    assert d["software"] == {"kerncount": ["0.5.0", "0.5.1"]}
    assert d["libraries"] == [dict(name="new", a=None, b="2"), dict(name="numpy", a="2.0.0", b="2.1.0"),
                              dict(name="old", a="1", b=None)]
    assert [x["key"] for x in d["defaults"]] == ["s.added", "s.gone", "s.thr"]
    assert next(x for x in d["defaults"] if x["key"] == "s.thr") == dict(key="s.thr", a=1.0, b=1.5)
    proj = {x["key"]: x for x in d["project"]}
    assert set(proj) == {"s.user", "s.pin"}
    assert proj["s.user"]["a"] == 5 and proj["s.user"]["b"] == 6
    assert proj["s.pin"]["source_a"] == "project" and proj["s.pin"]["source_b"] == "default"
    assert provenance.diff_provenance(a, a) == dict(software={}, libraries=[], defaults=[], project=[])
