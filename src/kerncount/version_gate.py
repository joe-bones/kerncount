"""Run-time version gate (spec §6.3, D5 gate 2, D13): results built by another kerncount version than the one running.

Before a run, the kerncount version in the results' `provenance.json` is compared with the running version
(`provenance.version_string()`). The combined results impact of every release between the two (D13) comes from the
release history in `latest.json`, read from what the update check left on this computer (`<home>/update-check.json`
and `<home>/downloads/<version>/latest.json`; this module never goes online). Anything that can't be known counts as
**may change results**: results without provenance.json (built before kerncount recorded its version), a development
build on either side, a version missing from the history, results from a newer version, or no history at all
(offline / never checked) - the message then says so plainly.

What a change means depends on the experiment type: tumour projects (locked analysis plan, ADR 0003) block on
`may change results` exactly like a plan change and log a `version` row in lock_log.csv (`tumour.lock_log`);
cell-count / intensity projects only warn and note it in the generation's README (`pipeline.build_generations`).

Standard library only (the web interface imports it without the scientific stack).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import provenance
from .update import check as update_check
from .update import paths as update_paths
from .update import release
from .update._fs import read_json
from .update.version import compare, is_valid

NONE, MAY_CHANGE = release.NONE, release.MAY_CHANGE


@lru_cache(maxsize=1)
def running_version() -> str:
    """The version this process stamps into provenance.json (X.Y.Z, or X.Y.Z+dev.<git> for a source build)."""
    return provenance.version_string()


def release_history(running: str | None = None, home: Path | None = None
                    ) -> tuple[tuple[release.HistoryEntry, ...], str]:
    """(history, where it came from) from the files the update check keeps in <home>: the cached latest release
    (update-check.json) and the installed version's own latest.json (downloads/<version>/latest.json). Merged by
    version (the newer file wins). ((), "") when neither is present or valid: the impact is then unknown."""
    home = Path(home or update_paths.home_dir())
    found: dict[str, release.HistoryEntry] = {}
    sources = []
    cands = []
    if running and is_valid(running):
        cands.append((home / "downloads" / running / "latest.json", f"downloads/{running}/latest.json"))
    for path, label in cands:
        data = read_json(path)
        try:
            rel = release.parse_release(data) if data else None
        except release.ReleaseError:
            rel = None
        if rel and rel.history:
            found.update({e.version: e for e in rel.history})
            sources.append(label)
    cached = update_check.cached_release(update_check.read_cache(home))
    if cached is not None and cached.history:
        found.update({e.version: e for e in cached.history})
        sources.append(update_check.CACHE_NAME)
    return tuple(found.values()), " + ".join(sources)


@dataclass(frozen=True)
class VersionChange:
    """The results were built by `results` (None = unknown: no provenance.json), this is `running`."""
    results: str | None
    running: str
    impact: release.Impact
    history_source: str = ""
    defaults: tuple[dict, ...] = ()  # diff_provenance(results, this run)["defaults"]
    libraries: tuple[dict, ...] = ()

    @property
    def blocks(self) -> bool:
        """True when the change may change results (a tumour run is then blocked until a logged unlock)."""
        return self.impact.value != NONE

    @property
    def transition(self) -> str:
        return f"{self.results or 'unknown'} -> {self.running}"

    @property
    def impact_text(self) -> str:
        return "results impact none" if not self.blocks else "may change results"

    def summary(self) -> str:
        """One line for lock_log.csv / a generation's notes: `0.5.0 -> 0.5.1: results impact none`."""
        why = ""
        if self.blocks:
            why = (" (" + ", ".join(e.version for e in self.impact.releases) + ")" if self.impact.releases
                   else f" ({self.impact.reason})" if self.impact.reason else "")
        return f"kerncount {self.transition}: {self.impact_text}{why}"

    def lines(self) -> list[str]:
        """The details for the message: what built the results, the impacting releases with their details, the
        defaults that changed between the two versions."""
        built = (f"kerncount {self.results}" if self.results else
                 "an unknown kerncount version (no provenance.json: the results predate version recording)")
        out = [f"The results were built with {built}; this is kerncount {self.running}."]
        if not self.blocks:
            out.append("Every release in between declares results impact none.")
        elif self.impact.releases:
            out.append("Releases in between that may change results:")
            for e in self.impact.releases:
                out.append(f"  {e.version}" + (f" ({e.published})" if e.published else "") + ": may change results")
                out += [f"    - {d}" for d in e.results_impact_detail]
        else:
            out.append(f"Results impact unknown, so it counts as may change results: {self.impact.reason}.")
        if self.defaults:
            out.append(f"Defaults that differ between the two versions ({len(self.defaults)}; they apply to this run):")
            out += [f"  {d['key']}: {_j(d['a'])} -> {_j(d['b'])}" for d in self.defaults]
        if self.libraries:
            libs = [f"{d['name']} {d['a'] or '-'} -> {d['b'] or '-'}" for d in self.libraries]
            out.append(f"Libraries that differ ({len(libs)}): " + ", ".join(libs[:12])
                       + (", ..." if len(libs) > 12 else "") + " (every version: provenance.json)")
        return out


def _j(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def _impact(results: str | None, running: str, history) -> release.Impact:
    hist = {e.version for e in history}
    unknown = lambda why: release.Impact(MAY_CHANGE, (), why)  # noqa: E731
    if results is None:
        return unknown("the results have no provenance.json, so the kerncount version that built them is unknown")
    if not is_valid(results):
        return unknown(f"the results were built by a development build ({results})")
    if not is_valid(running):
        return unknown(f"this kerncount ({running}) is a development build")
    if compare(running, results) == -1:
        return unknown(f"the results were built by a newer kerncount ({results}) than this one ({running})")
    if not history:
        return unknown("no release history is available on this computer (the update check has not run yet, or "
                       "the computer is offline), so the results impact of the versions in between cannot be read")
    if results not in hist:
        return unknown(f"kerncount {results}, which built the results, is not in the release history")
    if running not in hist:
        return unknown(f"this kerncount ({running}) is not in the release history known on this computer (the "
                       "update check has not run since it was installed)")
    return release.combined_impact(history, results, running)


def check(folder: Path, settings: dict | None = None, project_dir: Path | None = None, running: str | None = None,
          home: Path | None = None, details: bool = True) -> VersionChange | None:
    """Compare the results in `folder` (their provenance.json) with the running version. None = same version.
    `details` adds the changed defaults / libraries (diff_provenance against what this run would record: needs
    `settings`, reads every installed distribution). The caller decides whether results exist at all."""
    old = provenance.read(Path(folder))
    sw = (old or {}).get("software") if isinstance(old, dict) else None
    results = str(sw.get("kerncount")) if isinstance(sw, dict) and sw.get("kerncount") else None
    running = running or running_version()
    if results == running:
        return None
    history, source = release_history(running, home)
    defaults: tuple = ()
    libs: tuple = ()
    if details and old and settings is not None:
        try:
            d = provenance.diff_provenance(old, provenance.collect(project_dir or folder, settings))
            defaults, libs = tuple(d["defaults"]), tuple(d["libraries"])
        except Exception:  # noqa: BLE001 - the details must never stop the gate itself
            pass
    return VersionChange(results, running, _impact(results, running, history), source, defaults, libs)
