"""scripts/regression.py: the CI regression gate (spec D7/D8, docs/regression.md), on synthetic data only."""
import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

from regression_synth import make_dataset

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("regression", REPO / "scripts" / "regression.py")
reg = importlib.util.module_from_spec(_spec)
sys.modules["regression"] = reg                  # dataclasses look the module up
_spec.loader.exec_module(reg)

CHANGELOG = """# Changelog

## 0.6.1 - unreleased

Results impact: none

## 0.6.0 - 2027-01-10

Results impact: may change results
- tumour_volume: smoothing changed

## 0.5.1 - 2026-12-20

Results impact: none

## 0.5.0 - 2026-12-10

Results impact: may change results
- all experiment types: dependencies pinned
"""


def _write(root: Path, tables: dict[str, str]) -> Path:
    for rel, text in tables.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


QC = "n,treatment,image,auto_count,mean_area\nn1,Control,1,40,81.25\nn1,Control,2,38,80.5\nn1,LyoVec,1,35,79.0\n"


# ---------------------------------------------------------------- normalisation

def test_normalisation_removes_paths_timestamps_and_volatile_columns(tmp_path):
    raw, prj = tmp_path / "ds" / "case" / "raw", tmp_path / "work" / "case"
    text = ("image;source_file;locked_at;note;value\n"
            f"2;{raw}/n1/cntrl/2.tif;2026-12-03T10:11:12Z;built 2026-12-03 10:11:12 in {prj}/x;0.1234567891\n"
            f"1;{raw.as_posix()}/n1/cntrl/1.tif;2026-12-03T10:11:13Z;ok;-0.0000000\n")
    out = reg.normalise_table(text, {"<raw>": raw, "<project>": prj})
    assert out == ("image,source_file,note,value\n"
                   "1,<raw>/n1/cntrl/1.tif,ok,0\n"
                   "2,<raw>/n1/cntrl/2.tif,built <timestamp> in <project>/x,0.123457\n")
    assert str(tmp_path) not in out and "locked_at" not in out


def test_normalisation_rounds_floats_keeps_ints_and_sorts_rows_stably():
    a = "n,image,v\nn1,10,1.00000001\nn1,2,2.5\nn0,3,nan\n"
    b = "n,image,v\nn0,3,NaN\nn1,2,2.50000000004\nn1,10,1.0\n"   # other order, float noise
    assert reg.normalise_table(a) == reg.normalise_table(b) == "n,image,v\nn0,3,nan\nn1,2,2.5\nn1,10,1\n"


def test_output_tables_skip_caches_and_blinding_files(tmp_path):
    _write(tmp_path, {"qc_details.csv": "a\n", "_work/cells.csv": "a\n", "review_key.csv": "a\n",
                      "review/corrections.csv": "a\n", "generations/g1/stats_long.csv": "a\n"})
    assert [p.as_posix() for p in reg.output_tables(tmp_path)] == ["generations/g1/stats_long.csv", "qc_details.csv"]


# ---------------------------------------------------------------- compare

def test_identical_outputs_compare_equal(tmp_path, capsys):
    a = _write(tmp_path / "a", {"cell_count/qc_details.csv": QC})
    b = _write(tmp_path / "b", {"cell_count/qc_details.csv": QC.replace("81.25", "81.2500004")})
    assert reg.compare(a, b).equal
    assert reg.main(["compare", str(a), str(b)]) == 0
    assert "No differences: 1 tables match" in capsys.readouterr().out


def test_a_changed_value_gives_a_readable_diff(tmp_path, capsys):
    a = _write(tmp_path / "a", {"cell_count/qc_details.csv": QC, "tumour/tumours.csv": "tumour_id,v\nA,1\n"})
    b = _write(tmp_path / "b", {"cell_count/qc_details.csv": QC.replace("n1,Control,2,38", "n1,Control,2,41")
                                .replace("n1,LyoVec,1,35,79.0\n", ""),
                                "cell_count/counts.csv": "x\n1\n"})
    assert reg.main(["compare", str(a), str(b)]) == 1
    out = capsys.readouterr().out
    assert "3 of 3 tables differ" in out
    assert "tumour/tumours.csv: missing in the new outputs" in out
    assert "cell_count/counts.csv: new table" in out
    assert "- cell_count/qc_details.csv:" in out and "rows: 3 in the reference, 2 new" in out
    assert "row only in the reference: n=n1, treatment=LyoVec, image=1" in out
    assert "[n=n1, treatment=Control, image=2] auto_count: 38 -> 41" in out


def test_column_changes_are_reported(tmp_path, capsys):
    a = _write(tmp_path / "a", {"t.csv": "id,old,v\nA,1,2\n"})
    b = _write(tmp_path / "b", {"t.csv": "id,v,new\nA,2,3\n"})
    lines = reg.compare(a, b).tables[0].lines
    assert lines == ["columns removed: old", "columns added: new"]


# ---------------------------------------------------------------- the release decision

def test_previous_reference_is_the_newest_older_release(tmp_path):
    for v in ("0.5.0", "0.5.1", "0.6.0", "0.10.0", "notes"):
        (tmp_path / v).mkdir()
    assert reg.previous_reference(tmp_path, "0.6.1").name == "0.6.0"
    assert reg.previous_reference(tmp_path, "0.6.0").name == "0.5.1"    # never itself (an rc of 0.6.0 left it)
    assert reg.previous_reference(tmp_path, "0.11.0").name == "0.10.0"  # numeric, not text order
    assert reg.previous_reference(tmp_path, "0.5.0") is None
    assert reg.previous_reference(tmp_path / "absent", "0.5.0") is None


def test_declared_impact_combines_every_release_since_the_reference(tmp_path):
    log = tmp_path / "CHANGELOG.md"
    log.write_text(CHANGELOG, encoding="utf-8")
    assert reg.declared_impact(log, "0.6.1", "0.6.0") == ("none", [])
    assert reg.declared_impact(log, "0.6.1", "0.5.1") == ("may-change-results", ["0.6.0"])
    assert reg.declared_impact(log, "0.5.1", None) == ("may-change-results", ["0.5.0"])
    with pytest.raises(SystemExit, match="no section for 0.7.0"):
        reg.declared_impact(log, "0.7.0", "0.6.1")


@pytest.fixture
def gate_setup(tmp_path, monkeypatch):
    """A references folder with 0.6.0 and a `run` that writes the given tables instead of running kerncount."""
    log = tmp_path / "CHANGELOG.md"
    log.write_text(CHANGELOG, encoding="utf-8")
    refs = tmp_path / "references"
    _write(refs / "0.6.0", {"cell_count/qc_details.csv": QC})
    produced = {"cell_count/qc_details.csv": QC}

    def fake_run(dataset, out, only=None, work=None):
        _write(out, produced)
        return ["cell_count"]

    monkeypatch.setattr(reg, "run", fake_run)

    def gate(version, report=None):
        argv = ["gate", "--dataset", str(tmp_path / "ds"), "--references", str(refs), "--version", version,
                "--out", str(tmp_path / f"out-{version}"), "--changelog", str(log)]
        return reg.main(argv + (["--report", str(report)] if report else []))

    return gate, produced, log, refs


def test_gate_passes_when_outputs_reproduce_the_reference(gate_setup, capsys):
    gate, *_ = gate_setup
    assert gate("v0.6.1") == 0
    assert "reproduces the reference of 0.6.0" in capsys.readouterr().out


def test_gate_fails_on_a_difference_declared_as_no_results_impact(gate_setup, capsys, tmp_path):
    gate, produced, *_ = gate_setup
    produced["cell_count/qc_details.csv"] = QC.replace("81.25", "90.0")
    report = tmp_path / "report.md"
    assert gate("v0.6.1-rc1", report) == 1
    out = capsys.readouterr().out
    assert "::error title=Regression gate::" in out and "'Results impact: none'" in out
    assert "mean_area: 81.25 -> 90" in out
    md = report.read_text(encoding="utf-8")
    assert md.startswith("## Regression gate: FAILED") and "mean_area: 81.25 -> 90" in md and "::error" not in md


def test_gate_passes_a_declared_results_change_and_says_to_commit_the_new_reference(gate_setup, capsys):
    gate, produced, log, refs = gate_setup
    produced["cell_count/qc_details.csv"] = QC.replace("81.25", "90.0")
    shutil.rmtree(refs / "0.6.0")
    _write(refs / "0.5.1", {"cell_count/qc_details.csv": QC})
    assert gate("v0.6.1") == 0                                # 0.6.0 (since 0.5.1) may change results
    out = capsys.readouterr().out
    assert "::notice" in out and "'may change results' in 0.6.0" in out and "references/0.6.1/" in out


def test_gate_without_any_older_reference_passes_with_a_warning(gate_setup, capsys):
    gate, produced, log, refs = gate_setup
    shutil.rmtree(refs)
    assert gate("0.6.1") == 0
    assert "::warning title=Regression gate::no reference outputs older than 0.6.1" in capsys.readouterr().out


def test_a_final_release_claiming_no_impact_fails_without_a_reference(gate_setup, capsys):
    """Final releases reach users through automatic preparation: 'none' must be verified, not assumed."""
    gate, produced, log, refs = gate_setup
    shutil.rmtree(refs)
    assert gate("v0.6.1") == 1
    assert "::error title=Regression gate::0.6.1 is a final release" in capsys.readouterr().out
    assert gate("v0.6.1-rc1") == 0                            # a pre-release only warns
    assert gate("v0.6.0") == 0                                # declares may change results: only warns


@pytest.mark.parametrize("tag, ok", [("v0.6.1", False), ("v0.6.1-rc1", True), ("0.6.1", True), ("v0.6.0", True)])
def test_without_the_regression_data_only_an_unverified_final_none_fails(gate_setup, capsys, tag, ok):
    _, _, log, _ = gate_setup
    assert (reg.main(["without-data", "--version", tag, "--changelog", str(log)]) == 0) is ok
    out = capsys.readouterr().out
    assert ("::error" in out) is (not ok) and ("::warning title=Regression gate skipped::" in out) is ok


def test_gate_refuses_a_version_without_a_changelog_section(gate_setup):
    gate, *_ = gate_setup
    with pytest.raises(SystemExit, match="no section for 0.9.0"):
        gate("v0.9.0")


# ---------------------------------------------------------------- end to end on the synthetic dataset

def test_dataset_layout_errors_are_clear(tmp_path):
    (tmp_path / "case").mkdir()
    with pytest.raises(SystemExit, match="no cases"):
        reg.cases(tmp_path)


@pytest.fixture(scope="module")
def tumour_runs(tmp_path_factory):
    """The synthetic tumour case run twice (determinism) and once with a perturbed setting."""
    root = tmp_path_factory.mktemp("regression")
    ds = make_dataset(root / "dataset")
    for case in ("cell_count", "ki67"):  # the cell-count cases take minutes: covered by the slow test below
        shutil.rmtree(ds / case)
    reg.run(ds, root / "a")
    reg.run(ds, root / "b")
    perturbed = root / "perturbed"
    shutil.copytree(ds, perturbed)
    s = perturbed / "tumour" / "settings.toml"
    s.write_text(s.read_text(encoding="utf-8") + "smooth_sigma_um = 4.0\n", encoding="utf-8")   # appended to the [tumour] table
    reg.run(perturbed, root / "c")
    return root


@pytest.mark.slow  # > 3 s: runs in the full set (ci.yml 'full'), not on every push
def test_two_runs_of_the_same_data_are_identical(tumour_runs):
    a, b = tumour_runs / "a", tumour_runs / "b"
    res = reg.compare(a, b)
    assert res.equal and res.n_tables >= 10, res.report()
    assert (a / "tumour" / "tumours.csv").read_bytes() == (b / "tumour" / "tumours.csv").read_bytes()
    text = "".join(p.read_text(encoding="utf-8") for p in a.rglob("*.csv"))
    assert str(tumour_runs) not in text and "/private/" not in text   # no absolute paths left
    assert not (a / "tumour" / "review_key.csv").exists()


@pytest.mark.slow  # uses the tumour_runs fixture (a whole pipeline run, about a minute)
def test_a_perturbed_setting_produces_a_readable_diff(tumour_runs):
    res = reg.compare(tumour_runs / "a", tumour_runs / "c")
    assert not res.equal
    report = res.report()
    assert "- tumour/tumours.csv:" in report
    assert "main_mass_volume_um3" in report and "tumour_id=TLR7 KO / HERV / -clodro / n1A" in report
    assert "->" in report


@pytest.mark.slow
def test_every_pipeline_is_deterministic_on_the_full_synthetic_dataset(tmp_path):
    """All three cases (cell count, Ki-67 intensity, tumour) twice; includes the Dunnett p-values (seeded by kerncount itself)."""
    ds = make_dataset(tmp_path / "dataset")
    names = reg.run(ds, tmp_path / "a")
    reg.run(ds, tmp_path / "b")
    assert names == ["cell_count", "ki67", "tumour"]
    res = reg.compare(tmp_path / "a", tmp_path / "b")
    assert res.equal, res.report()
    for rel in ("cell_count/qc_details.csv", "ki67/intensity/cutoffs.csv", "ki67/generations/g1/stats_long.csv",
                "tumour/tumours.csv"):
        assert (tmp_path / "a" / rel).is_file(), rel
