"""The Python half of the updater contract shared with the Go launcher: every case in
tests/fixtures/update-contract/*.json is also run by launcher/contract_test.go, so the two sides can't drift apart."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from kerncount.update import log, net, paths, prepare, release, state, version  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "update-contract"


def load(name: str):
    return json.loads((FIX / name).read_text("utf-8"))


def _ids(cases, key="what"):
    return [c.get(key) or str(i) for i, c in enumerate(cases)]


# ---------------------------------------------------------------- KERNCOUNT_UPDATE_URL and the URL policy

URLS = load("urls.json")


def test_default_base_is_the_pinned_repository():
    assert net.RELEASES == URLS["default_base"]


@pytest.mark.parametrize("case", URLS["build"], ids=_ids(URLS["build"], "override"))
def test_release_urls(case, monkeypatch, tmp_path):
    if case["override"]:
        monkeypatch.setenv("KERNCOUNT_UPDATE_URL", case["override"])
    else:
        monkeypatch.delenv("KERNCOUNT_UPDATE_URL", raising=False)
    rel = release.Release(version=case["tag"][1:], tag=case["tag"], published="", results_impact="none",
                          results_impact_detail=(), notes_md="", min_launcher=2, python="3.12.16", files={},
                          history=())
    assert release.latest_url() == case["latest"]
    assert release.asset_url(rel, case["name"]) == case["asset"]


@pytest.mark.parametrize("case", URLS["allowed"], ids=_ids(URLS["allowed"], "url"))
def test_url_policy_shared(case):
    assert net.url_allowed(case["url"], case["override"] or None) is case["ok"]


# ---------------------------------------------------------------- versions, file names

VERSIONS = load("versions.json")


@pytest.mark.parametrize("v", VERSIONS["valid"])
def test_valid_versions(v):
    assert version.is_valid(v)


@pytest.mark.parametrize("v", VERSIONS["invalid"])
def test_invalid_versions(v):
    assert not version.is_valid(v)


@pytest.mark.parametrize("a,b,want", VERSIONS["compare"])
def test_version_order(a, b, want):
    assert version.compare(a, b) == want


NAMES = load("names.json")


@pytest.mark.parametrize("name", NAMES["valid"])
def test_plain_names(name):
    assert release.is_plain_name(name)


@pytest.mark.parametrize("name", NAMES["invalid"])
def test_not_plain_names(name):
    assert not release.is_plain_name(name)


# ---------------------------------------------------------------- latest.json

REL = load("release.json")


@pytest.mark.parametrize("case", REL["cases"], ids=_ids(REL["cases"]))
def test_latest_json_validation(case):
    if case["ok"]:
        release.parse_release(json.dumps(case["doc"]))
    else:
        with pytest.raises(release.ReleaseError):
            release.parse_release(json.dumps(case["doc"]))


# ---------------------------------------------------------------- READY.json

READY = load("ready.json")


@pytest.mark.parametrize("case", READY["cases"], ids=_ids(READY["cases"]))
def test_ready_counts(case, tmp_path):
    folder = tmp_path / READY["folder"]
    folder.mkdir()
    (folder / "READY.json").write_text(case["raw"] if "raw" in case else json.dumps(case["doc"]), "utf-8")
    if case["python"]:
        py = paths.venv_python(folder)
        py.parent.mkdir(parents=True)
        py.write_bytes(b"")
    assert (state.read_ready(folder) is not None) is case["ready"]


# ---------------------------------------------------------------- state.json

STATE = load("state.json")


@pytest.mark.parametrize("case", STATE["cases"], ids=_ids(STATE["cases"]))
def test_state_parsing(case, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "state.json").write_text(case["raw"], "utf-8")
    st = state.read_state(home, tmp_path / "no-envs")
    if case["valid"]:
        assert st.source == "state"
        assert (st.current or "", st.pending or "", st.old or "", st.legacy or "") == (
            case["current"], case["pending"], case["old"], case["legacy"])
    else:
        assert st.source != "state"


# ---------------------------------------------------------------- update.log

LOG = load("log.json")


@pytest.mark.parametrize("case", LOG["cases"], ids=_ids(LOG["cases"], "event"))
def test_log_line(case):
    line = log.format_line(case["event"], case["detail"], case["actor"], when=case["when"])
    assert line == case["line"]
    assert log.parse_line(line)["detail"] == case["line"].rstrip("\n").split("\t", 3)[3]


def test_log_time_is_utc_seconds_z():
    import re

    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", log.now_iso())


# ---------------------------------------------------------------- lock files

LOCKS = load("locks.json")


def test_lock_paths(tmp_path):
    home = tmp_path
    assert state.lock(home).path == home / LOCKS["state"]
    assert prepare._prepare_lock(home, "0.5.1").path == home / LOCKS["prepare"].format(version="0.5.1")
    assert prepare._install_lock(home).path == home / LOCKS["install"]
    assert LOCKS["windows_range"] == {"offset": 0, "length": 1}  # _fs._try_lock: seek(0) + msvcrt.locking(.., 1)


# ---------------------------------------------------------------- platform -> lock key (READY.json "platform")

PLATFORMS = load("platforms.json")


@pytest.mark.parametrize("plat,machine,key", PLATFORMS["cases"])
def test_platform_key(plat, machine, key):
    assert release.platform_key(plat, machine) == key
