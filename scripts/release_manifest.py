"""Release manifest for kerncount (stdlib only; used by .github/workflows/release.yml).

    python scripts/release_manifest.py check --tag v0.5.0
        tag == pyproject version == kerncount.__version__, CHANGELOG.md has a dated section with a valid
        `Results impact:` line. Exit 1 with one line per problem.

    python scripts/release_manifest.py build --tag v0.5.0 --python 3.12.16 --assets release/ --notes notes.md
        writes release/latest.json (schema kerncount.release/1, spec "Contracts") from CHANGELOG.md and the wheel +
        locks found in release/, then release/SHA256SUMS over every file in release/ (latest.json included), and the
        release notes (the CHANGELOG section body) to notes.md.

    python scripts/release_manifest.py sums --assets release/
        after the launchers (built from that latest.json) were added: re-checks every file listed in
        release/latest.json against its SHA-256, then rewrites release/SHA256SUMS over every file in release/.

`latest.json` is consumed by the GUI's update check; its shape is fixed by the spec's Contracts section. Every entry
of `files` carries `name`, `sha256` and `size` (bytes; clients refuse to read more than that). `published`
(YYYY-MM-DD) is shown in the GUI's About page, so a proxy serving an old copy is visible.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = "kerncount.release/1"
MIN_LAUNCHER = 2
HISTORY_START = (0, 5, 0)          # results-impact history starts here (D13); older sections are notes only
PLATFORMS = ("windows-x86_64", "macos-arm64", "macos-x86_64")
IMPACT = {"none": "none", "may change results": "may-change-results"}

ROOT = Path(__file__).resolve().parent.parent
_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_TAG = re.compile(r"^v(\d+\.\d+\.\d+)(-rc\d+)?$")
_HEADING = re.compile(r"^## +(\d+\.\d+\.\d+)(?: +- +(\S+))? *$")
_IMPACT_LINE = re.compile(r"^Results impact: *(.*?) *$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReleaseError(Exception):
    """A problem that must stop the release (message is shown in the CI log)."""


def version_tuple(v: str) -> tuple[int, int, int]:
    m = _VERSION.match(v)
    if not m:
        raise ReleaseError(f"not a strict X.Y.Z version: {v!r}")
    return tuple(int(x) for x in m.groups())  # type: ignore[return-value]


def parse_tag(tag: str) -> tuple[str, bool]:
    """'v0.5.0' -> ('0.5.0', False); 'v0.5.0-rc1' -> ('0.5.0', True)."""
    m = _TAG.match(tag)
    if not m:
        raise ReleaseError(f"tag {tag!r} is not vX.Y.Z or vX.Y.Z-rcN")
    return m.group(1), m.group(2) is not None


@dataclass
class Section:
    version: str
    date: str | None                  # YYYY-MM-DD, 'unreleased', or None (heading without a date)
    body: str                         # everything after the heading, stripped (= release notes)
    impact: str | None = None         # 'none' | 'may-change-results' | None (no line)
    detail: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def parse_changelog(text: str) -> dict[str, Section]:
    """Sections keyed by version. Lines inside ``` fences are never headings."""
    sections: dict[str, Section] = {}
    current: tuple[str, str | None] | None = None
    lines: list[str] = []
    fenced = False

    def close() -> None:
        if current is not None:
            version, date = current
            if version in sections:
                raise ReleaseError(f"CHANGELOG.md: section {version} appears twice")
            sections[version] = _section(version, date, lines)

    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
        m = None if fenced else _HEADING.match(line)
        if m:
            close()
            current, lines = (m.group(1), m.group(2)), []
        elif not fenced and line.startswith("## ") and current is not None:
            close()                   # some other level-2 heading ends the section
            current, lines = None, []
        elif current is not None:
            lines.append(line)
    close()
    return sections


def _section(version: str, date: str | None, lines: list[str]) -> Section:
    sec = Section(version=version, date=date, body="\n".join(lines).strip())
    content = list(lines)
    while content and not content[0].strip():
        content.pop(0)
    if not content or not _IMPACT_LINE.match(content[0]):
        sec.problems.append("first line after the heading must be 'Results impact: none' or "
                            "'Results impact: may change results'")
        return sec
    value = _IMPACT_LINE.match(content[0]).group(1).lower()
    if value not in IMPACT:
        sec.problems.append(f"unknown results impact {value!r} (use 'none' or 'may change results')")
        return sec
    sec.impact = IMPACT[value]
    for ln in content[1:]:
        if not ln.strip():
            break
        if not ln.startswith(("- ", "* ")):
            if ln.startswith(("  ", "\t")) and sec.detail:      # continuation of a wrapped bullet
                sec.detail[-1] += " " + ln.strip()
                continue
            break
        sec.detail.append(ln[2:].strip())
    if sec.impact == "may-change-results" and not sec.detail:
        sec.problems.append("'may change results' needs at least one bullet saying what may change")
    if sec.impact == "none" and sec.detail:
        sec.problems.append("'Results impact: none' must not have detail bullets")
    return sec


def project_version(root: Path | None = None) -> str:
    root = root or ROOT
    with open(root / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]["version"]


def package_version(root: Path | None = None) -> str:
    root = root or ROOT
    text = (root / "src" / "kerncount" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r"""^__version__ *= *["']([^"']+)["']""", text, re.M)
    if not m:
        raise ReleaseError("src/kerncount/__init__.py has no __version__")
    return m.group(1)


def check(tag: str, root: Path | None = None) -> list[str]:
    """Every reason the tag can't be released (empty list = OK)."""
    root = root or ROOT
    try:
        version, rc = parse_tag(tag)
    except ReleaseError as e:
        return [str(e)]
    problems = []
    pv, iv = project_version(root), package_version(root)
    if pv != version:
        problems.append(f"pyproject.toml version {pv} != tag {tag}")
    if iv != version:
        problems.append(f"src/kerncount/__init__.py __version__ {iv} != tag {tag}")
    try:
        sections = parse_changelog((root / "CHANGELOG.md").read_text(encoding="utf-8"))
    except (OSError, ReleaseError) as e:
        return problems + [f"CHANGELOG.md: {e}"]
    sec = sections.get(version)
    if sec is None:
        return problems + [f"CHANGELOG.md has no '## {version} - YYYY-MM-DD' section"]
    if sec.date is None or not (_DATE.match(sec.date) or (rc and sec.date == "unreleased")):
        problems.append(f"CHANGELOG.md section {version}: heading needs the release date "
                        f"('## {version} - YYYY-MM-DD'; 'unreleased' only for -rc tags), got {sec.date!r}")
    problems += [f"CHANGELOG.md section {version}: {p}" for p in sec.problems]
    for v, s in sections.items():           # the history in latest.json must be complete and dated
        if v != version and HISTORY_START <= version_tuple(v) < version_tuple(version):
            if s.problems:
                problems += [f"CHANGELOG.md section {v}: {p}" for p in s.problems]
            if s.date is None or not _DATE.match(s.date):
                problems.append(f"CHANGELOG.md section {v}: released version needs a date, got {s.date!r}")
    return problems


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _plain_name(name: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name or name in (".",):
        raise ReleaseError(f"asset name {name!r} is not a plain file name")
    return name


def build_manifest(tag: str, sections: dict[str, Section], assets: Path, python: str,
                   published: str | None = None, min_launcher: int = MIN_LAUNCHER) -> dict:
    """latest.json content for `tag` from parsed CHANGELOG sections and the files in `assets`."""
    version, _rc = parse_tag(tag)
    sec = sections.get(version)
    if sec is None:
        raise ReleaseError(f"CHANGELOG.md has no section for {version}")
    if sec.problems:
        raise ReleaseError(f"CHANGELOG.md section {version}: " + "; ".join(sec.problems))
    if published is None:
        published = sec.date if sec.date and _DATE.match(sec.date) else _dt.datetime.now(_dt.UTC).date().isoformat()
    if not _DATE.match(published):
        raise ReleaseError(f"published date {published!r} is not YYYY-MM-DD")
    if not re.match(r"^3\.\d+\.\d+$", python):
        raise ReleaseError(f"python {python!r} must be a full 3.X.Y version")

    wheel = assets / f"kerncount-{version}-py3-none-any.whl"
    entries = {"wheel": wheel}
    for plat in PLATFORMS:
        entries[f"lock-{plat}"] = assets / f"lock-{plat}.txt"
    files = {}
    for key, path in entries.items():
        if not path.is_file():
            raise ReleaseError(f"missing release asset {path.name} in {assets}")
        files[key] = {"name": _plain_name(path.name), "sha256": sha256_file(path), "size": path.stat().st_size}

    history = []
    for v, s in sections.items():
        if HISTORY_START <= version_tuple(v) <= version_tuple(version):
            if s.problems:
                raise ReleaseError(f"CHANGELOG.md section {v}: " + "; ".join(s.problems))
            date = published if v == version else s.date
            if not date or not _DATE.match(date):
                raise ReleaseError(f"CHANGELOG.md section {v}: released version needs a date, got {s.date!r}")
            history.append({"version": v, "published": date, "results_impact": s.impact,
                            "results_impact_detail": list(s.detail)})
    history.sort(key=lambda h: version_tuple(h["version"]), reverse=True)

    return {"schema": SCHEMA, "version": version, "tag": tag, "published": published,
            "results_impact": sec.impact, "results_impact_detail": list(sec.detail), "notes_md": sec.body,
            "min_launcher": min_launcher, "python": python, "files": files, "history": history}


def sha256sums(assets: Path) -> str:
    """`sha256sum`-compatible listing of every file in `assets` except SHA256SUMS itself."""
    lines = [f"{sha256_file(p)}  {_plain_name(p.name)}" for p in sorted(assets.iterdir())
             if p.is_file() and p.name != "SHA256SUMS"]
    return "\n".join(lines) + "\n"


def verify_assets(assets: Path) -> list[str]:
    """Problems with assets/latest.json: every file it lists must be present with that SHA-256 (and size)."""
    try:
        manifest = json.loads((assets / "latest.json").read_text(encoding="utf-8"))
        files = manifest["files"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [f"latest.json unreadable: {e}"]
    problems = []
    for key, f in files.items():
        path = assets / _plain_name(f["name"])
        if not path.is_file():
            problems.append(f"{key}: {f['name']} missing")
        elif sha256_file(path) != f["sha256"]:
            problems.append(f"{key}: {f['name']} does not match latest.json")
        elif "size" in f and path.stat().st_size != f["size"]:
            problems.append(f"{key}: {f['name']} is not the {f['size']} bytes latest.json says")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="tag, versions and CHANGELOG.md are consistent")
    c.add_argument("--tag", required=True)
    b = sub.add_parser("build", help="write latest.json + SHA256SUMS into the assets folder")
    b.add_argument("--tag", required=True)
    b.add_argument("--python", required=True, help="exact Python version the release is installed with (3.12.x)")
    b.add_argument("--assets", required=True, type=Path, help="folder holding every release asset")
    b.add_argument("--notes", type=Path, help="also write the release notes (CHANGELOG section) here")
    b.add_argument("--published", help="YYYY-MM-DD (default: the CHANGELOG date, else today UTC)")
    b.add_argument("--min-launcher", type=int, default=MIN_LAUNCHER)
    b.add_argument("--changelog", type=Path, default=ROOT / "CHANGELOG.md")
    s = sub.add_parser("sums", help="re-check latest.json against the assets, rewrite SHA256SUMS over every file")
    s.add_argument("--assets", required=True, type=Path)
    args = ap.parse_args(argv)

    try:
        if args.cmd == "check":
            problems = check(args.tag)
            for p in problems:
                print(f"::error::{p}")
            if not problems:
                print(f"{args.tag}: versions and CHANGELOG.md OK")
            return 1 if problems else 0
        if args.cmd == "sums":
            problems = verify_assets(args.assets)
            for p in problems:
                print(f"::error::{p}")
            if problems:
                return 1
            (args.assets / "SHA256SUMS").write_text(sha256sums(args.assets), encoding="utf-8")
            print(f"latest.json matches its assets; wrote {args.assets / 'SHA256SUMS'}")
            return 0
        sections = parse_changelog(args.changelog.read_text(encoding="utf-8"))
        manifest = build_manifest(args.tag, sections, args.assets, args.python, args.published, args.min_launcher)
        (args.assets / "latest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n",
                                                 encoding="utf-8")
        (args.assets / "SHA256SUMS").write_text(sha256sums(args.assets), encoding="utf-8")
        if args.notes:
            args.notes.write_text(manifest["notes_md"] + "\n", encoding="utf-8")
        print(f"wrote {args.assets / 'latest.json'} and {args.assets / 'SHA256SUMS'}")
        return 0
    except ReleaseError as e:
        print(f"::error::{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
