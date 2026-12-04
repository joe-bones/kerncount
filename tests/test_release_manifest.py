"""scripts/release_manifest.py: CHANGELOG parsing, release checks, latest.json (spec Contracts) and SHA256SUMS."""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("release_manifest", REPO / "scripts" / "release_manifest.py")
rm = importlib.util.module_from_spec(_spec)
sys.modules["release_manifest"] = rm             # dataclasses look the module up
_spec.loader.exec_module(rm)

CHANGELOG = """# Changelog

Format:
```
## 9.9.9 - YYYY-MM-DD

Results impact: none
```

## 0.6.0 - unreleased

Results impact: may change results
- tumour_volume: perimeter smoothing scale changed
- cell_count: StarDist threshold default 0.5 -> 0.55,
  counts may rise slightly

### What's new
- a thing

## 0.5.1 - 2026-12-20

Results impact: none

- fixed a typo in the GUI

## 0.5.0 - 2026-12-10

Results impact: may change results
- all: dependencies pinned

## 0.4.1 - 2026-11-26

- The Mac app is universal.
"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def assets(tmp_path):
    d = tmp_path / "release"
    d.mkdir()
    (d / "kerncount-0.6.0-py3-none-any.whl").write_bytes(b"wheel")
    (d / "kerncount-0.6.0.tar.gz").write_bytes(b"sdist")
    for plat in rm.PLATFORMS:
        (d / f"lock-{plat}.txt").write_bytes(f"lock {plat}\n".encode())
    return d


def _repo(tmp_path, version="0.6.0", init_version=None, changelog=CHANGELOG):
    root = tmp_path / "repo"
    (root / "src" / "kerncount").mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "kerncount"\nversion = "{version}"\n', encoding="utf-8")
    (root / "src" / "kerncount" / "__init__.py").write_text(
        f'"""doc"""\n__version__ = "{init_version or version}"\n', encoding="utf-8")
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return root


# ---- CHANGELOG parsing ----

def test_parse_sections_and_impact():
    s = rm.parse_changelog(CHANGELOG)
    assert list(s) == ["0.6.0", "0.5.1", "0.5.0", "0.4.1"]          # the fenced example is not a section
    assert s["0.6.0"].date == "unreleased"
    assert s["0.6.0"].impact == "may-change-results"
    assert s["0.6.0"].detail == ["tumour_volume: perimeter smoothing scale changed",
                                 "cell_count: StarDist threshold default 0.5 -> 0.55, counts may rise slightly"]
    assert s["0.5.1"].impact == "none" and s["0.5.1"].detail == [] and not s["0.5.1"].problems
    assert s["0.5.1"].date == "2026-12-20"
    assert s["0.6.0"].body.startswith("Results impact: may change results")
    assert "### What's new" in s["0.6.0"].body
    assert s["0.4.1"].impact is None and s["0.4.1"].problems         # pre-history notes, no impact line


@pytest.mark.parametrize("body, problem", [
    ("Results impact: maybe\n", "unknown results impact"),
    ("Results impact: may change results\n\n- detached bullet\n", "at least one bullet"),
    ("Results impact: none\n- but a bullet\n", "must not have detail"),
    ("### What's new\n- x\n", "first line after the heading"),
    ("", "first line after the heading"),
])
def test_section_problems(body, problem):
    s = rm.parse_changelog(f"## 1.0.0 - 2027-01-01\n\n{body}")
    assert any(problem in p for p in s["1.0.0"].problems)


def test_impact_line_case_insensitive():
    s = rm.parse_changelog("## 1.0.0 - 2027-01-01\nResults impact: May Change Results\n- x\n")
    assert s["1.0.0"].impact == "may-change-results" and not s["1.0.0"].problems


def test_duplicate_section_rejected():
    with pytest.raises(rm.ReleaseError, match="twice"):
        rm.parse_changelog("## 1.0.0 - 2027-01-01\nResults impact: none\n## 1.0.0 - 2027-01-02\nResults impact: none\n")


def test_other_level2_heading_ends_section():
    s = rm.parse_changelog("## 1.0.0 - 2027-01-01\nResults impact: none\n\n## Notes\nnot part of it\n")
    assert "not part of it" not in s["1.0.0"].body


# ---- tags and versions ----

@pytest.mark.parametrize("tag, expected", [("v0.5.0", ("0.5.0", False)), ("v0.5.0-rc1", ("0.5.0", True)),
                                           ("v10.20.30", ("10.20.30", False))])
def test_parse_tag(tag, expected):
    assert rm.parse_tag(tag) == expected


@pytest.mark.parametrize("tag", ["0.5.0", "v0.5", "v0.5.0-beta", "v0.5.0rc1", "v0.5.0-rc", "release-0.5.0"])
def test_parse_tag_rejects(tag):
    with pytest.raises(rm.ReleaseError):
        rm.parse_tag(tag)


def test_version_tuple_is_numeric():
    assert rm.version_tuple("0.10.0") > rm.version_tuple("0.9.9")


# ---- check ----

def test_check_ok_for_dated_release(tmp_path):
    root = _repo(tmp_path, "0.5.1")
    assert rm.check("v0.5.1", root) == []


def test_check_unreleased_only_for_rc(tmp_path):
    root = _repo(tmp_path, "0.6.0")
    assert rm.check("v0.6.0-rc1", root) == []
    problems = rm.check("v0.6.0", root)
    assert len(problems) == 1 and "release date" in problems[0]


def test_check_version_mismatches(tmp_path):
    root = _repo(tmp_path, "0.5.1", init_version="0.5.0")
    problems = rm.check("v0.5.0", root)
    assert any("pyproject.toml version 0.5.1" in p for p in problems)
    assert not any("__init__" in p for p in problems)
    problems = rm.check("v0.5.1", root)
    assert len(problems) == 1 and "__version__ 0.5.0" in problems[0]


def test_check_missing_section(tmp_path):
    root = _repo(tmp_path, "0.7.0")
    problems = rm.check("v0.7.0", root)
    assert len(problems) == 1 and "no '## 0.7.0" in problems[0]


def test_check_bad_impact_and_bad_tag(tmp_path):
    root = _repo(tmp_path, "1.0.0", changelog="## 1.0.0 - 2027-01-01\n\nResults impact: maybe\n")
    assert any("unknown results impact" in p for p in rm.check("v1.0.0", root))
    assert any("not vX.Y.Z" in p for p in rm.check("1.0.0", root))


def test_check_requires_dated_history(tmp_path):
    log = ("## 0.6.0 - 2027-01-01\nResults impact: none\n\n## 0.5.0 - unreleased\nResults impact: none\n\n"
           "## 0.4.0\n- old, never checked\n")
    root = _repo(tmp_path, "0.6.0", changelog=log)
    problems = rm.check("v0.6.0", root)
    assert len(problems) == 1 and "section 0.5.0" in problems[0]


def test_check_against_this_repo():
    """The real CHANGELOG.md has a section for the current version (rc check: the date may still be open)."""
    version = rm.project_version()
    assert version == rm.package_version()
    assert rm.check(f"v{version}-rc1") == []


# ---- latest.json ----

def test_manifest_matches_contract(assets):
    m = rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, "3.12.16", published="2027-01-05")
    assert list(m) == ["schema", "version", "tag", "published", "results_impact", "results_impact_detail",
                       "notes_md", "min_launcher", "python", "files", "history"]
    assert m["schema"] == "kerncount.release/1"
    assert (m["version"], m["tag"], m["published"]) == ("0.6.0", "v0.6.0", "2027-01-05")
    assert m["results_impact"] == "may-change-results"
    assert m["results_impact_detail"][0] == "tumour_volume: perimeter smoothing scale changed"
    assert m["notes_md"].startswith("Results impact:") and "a thing" in m["notes_md"]
    assert m["min_launcher"] == 2 and m["python"] == "3.12.16"
    assert m["files"] == {
        "wheel": {"name": "kerncount-0.6.0-py3-none-any.whl", "sha256": _sha(b"wheel"), "size": 5},
        "lock-windows-x86_64": {"name": "lock-windows-x86_64.txt", "sha256": _sha(b"lock windows-x86_64\n"),
                                "size": len(b"lock windows-x86_64\n")},
        "lock-macos-arm64": {"name": "lock-macos-arm64.txt", "sha256": _sha(b"lock macos-arm64\n"),
                             "size": len(b"lock macos-arm64\n")},
        "lock-macos-x86_64": {"name": "lock-macos-x86_64.txt", "sha256": _sha(b"lock macos-x86_64\n"),
                              "size": len(b"lock macos-x86_64\n")},
    }
    json.dumps(m)                                                      # serialisable as is


def test_manifest_is_accepted_by_both_updaters(assets):
    """What CI writes parses with the GUI's validator, sizes included (the launcher runs the same fixture cases)."""
    from kerncount.update import release

    m = rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, "3.12.16", published="2027-01-05")
    rel = release.parse_release(json.dumps(m))
    assert rel.wheel.size == 5 and rel.published == "2027-01-05"


def test_sums_rejects_a_size_mismatch(assets):
    m = rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, "3.12.16", published="2027-01-05")
    m["files"]["wheel"]["size"] = 6
    (assets / "latest.json").write_text(json.dumps(m), encoding="utf-8")
    assert any("bytes latest.json says" in p for p in rm.verify_assets(assets))


def test_history_newest_first_from_0_5_0(assets):
    m = rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, "3.12.16", published="2027-01-05")
    assert m["history"] == [
        {"version": "0.6.0", "published": "2027-01-05", "results_impact": "may-change-results",
         "results_impact_detail": m["results_impact_detail"]},
        {"version": "0.5.1", "published": "2026-12-20", "results_impact": "none", "results_impact_detail": []},
        {"version": "0.5.0", "published": "2026-12-10", "results_impact": "may-change-results",
         "results_impact_detail": ["all: dependencies pinned"]},
    ]


def test_history_excludes_newer_sections(tmp_path):
    d = tmp_path / "r"
    d.mkdir()
    (d / "kerncount-0.5.1-py3-none-any.whl").write_bytes(b"w")
    for plat in rm.PLATFORMS:
        (d / f"lock-{plat}.txt").write_bytes(b"l")
    m = rm.build_manifest("v0.5.1", rm.parse_changelog(CHANGELOG), d, "3.12.16")
    assert [h["version"] for h in m["history"]] == ["0.5.1", "0.5.0"]
    assert m["published"] == "2026-12-20"                              # default: the CHANGELOG date
    assert m["results_impact"] == "none" and m["results_impact_detail"] == []


def test_rc_tag_unreleased_defaults_to_today(assets):
    m = rm.build_manifest("v0.6.0-rc2", rm.parse_changelog(CHANGELOG), assets, "3.12.16")
    assert m["tag"] == "v0.6.0-rc2" and m["version"] == "0.6.0"
    assert rm._DATE.match(m["published"]) and m["history"][0]["published"] == m["published"]


def test_manifest_missing_asset(assets):
    (assets / "lock-macos-x86_64.txt").unlink()
    with pytest.raises(rm.ReleaseError, match="lock-macos-x86_64.txt"):
        rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, "3.12.16")


@pytest.mark.parametrize("python", ["3.12", "py3.12.1", ""])
def test_manifest_rejects_partial_python(assets, python):
    with pytest.raises(rm.ReleaseError, match="python"):
        rm.build_manifest("v0.6.0", rm.parse_changelog(CHANGELOG), assets, python)


def test_manifest_refuses_broken_history(assets):
    log = CHANGELOG.replace("## 0.5.0 - 2026-12-10\n\nResults impact: may change results\n- all: dependencies pinned",
                            "## 0.5.0 - 2026-12-10\n\nResults impact: may change results")
    with pytest.raises(rm.ReleaseError, match="0.5.0"):
        rm.build_manifest("v0.6.0", rm.parse_changelog(log), assets, "3.12.16")


@pytest.mark.parametrize("name", ["../x", "a/b", "a\\b", "..", ""])
def test_plain_name(name):
    with pytest.raises(rm.ReleaseError):
        rm._plain_name(name)


# ---- CLI: latest.json, SHA256SUMS, notes ----

def test_cli_build_writes_assets(assets, tmp_path, monkeypatch):
    log = tmp_path / "CHANGELOG.md"
    log.write_text(CHANGELOG, encoding="utf-8")
    notes = tmp_path / "notes.md"
    rc = rm.main(["build", "--tag", "v0.6.0", "--python", "3.12.16", "--assets", str(assets),
                  "--notes", str(notes), "--published", "2027-01-05", "--changelog", str(log)])
    assert rc == 0
    m = json.loads((assets / "latest.json").read_text(encoding="utf-8"))
    assert m["version"] == "0.6.0" and len(m["history"]) == 3
    assert notes.read_text(encoding="utf-8").startswith("Results impact: may change results")
    sums = (assets / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    names = [ln.split("  ", 1)[1] for ln in sums]
    assert names == sorted(p.name for p in assets.iterdir() if p.name != "SHA256SUMS")
    assert "latest.json" in names and "kerncount-0.6.0.tar.gz" in names
    for ln in sums:
        digest, name = ln.split("  ", 1)
        assert digest == _sha((assets / name).read_bytes())


def test_cli_build_failure_exit_code(assets, tmp_path, capsys):
    log = tmp_path / "CHANGELOG.md"
    log.write_text(CHANGELOG, encoding="utf-8")
    rc = rm.main(["build", "--tag", "v0.9.0", "--python", "3.12.16", "--assets", str(assets),
                  "--changelog", str(log)])
    assert rc == 1 and "::error::" in capsys.readouterr().out
    assert not (assets / "latest.json").exists()


def test_cli_check(monkeypatch, tmp_path, capsys):
    root = _repo(tmp_path, "0.6.0")
    monkeypatch.setattr(rm, "ROOT", root)
    assert rm.main(["check", "--tag", "v0.6.0-rc1"]) == 0
    assert rm.main(["check", "--tag", "v0.6.0"]) == 1
    assert "::error::" in capsys.readouterr().out


def test_cli_sums_after_launchers_added(assets, tmp_path, capsys):
    """release.yml: latest.json first, launchers built from it, then SHA256SUMS again over everything."""
    log = tmp_path / "CHANGELOG.md"
    log.write_text(CHANGELOG, encoding="utf-8")
    assert rm.main(["build", "--tag", "v0.6.0", "--python", "3.12.16", "--assets", str(assets),
                    "--changelog", str(log)]) == 0
    (assets / "kerncount.exe").write_bytes(b"exe")
    (assets / "kerncount-mac.zip").write_bytes(b"zip")
    assert rm.main(["sums", "--assets", str(assets)]) == 0
    names = [ln.split("  ", 1)[1] for ln in (assets / "SHA256SUMS").read_text(encoding="utf-8").splitlines()]
    assert "kerncount.exe" in names and "kerncount-mac.zip" in names and "latest.json" in names
    (assets / "kerncount-0.6.0-py3-none-any.whl").write_bytes(b"swapped")
    assert rm.main(["sums", "--assets", str(assets)]) == 1
    assert "does not match latest.json" in capsys.readouterr().out


@pytest.mark.parametrize("tag", ["v0.6.0", "v0.6.0-rc2"])
def test_manifest_is_accepted_by_the_updater(assets, tag):
    """What CI writes is what the GUI (and, via tests/fixtures/update-contract, the Go launcher) accepts."""
    sys.path.insert(0, str(REPO / "src"))
    from kerncount.update import release

    m = rm.build_manifest(tag, rm.parse_changelog(CHANGELOG), assets, "3.12.16", published="2027-01-05")
    r = release.parse_release(json.dumps(m))
    assert r.tag == tag and r.version == "0.6.0"
    assert release.asset_url(r, r.wheel.name).endswith(f"/download/{tag}/kerncount-0.6.0-py3-none-any.whl")
