"""Regression gate for kerncount releases (spec D7/D8; layout and rules: docs/regression.md).

    python scripts/regression.py run DATASET OUT [--case NAME ...] [--work DIR]
        runs every case of the dataset (one kerncount project per case, fixed settings from the case's
        settings.toml) and writes the normalised CSV outputs to OUT/<case>/...

    python scripts/regression.py compare REFERENCE NEW
        exit 0 when NEW matches REFERENCE within the float tolerance, else exit 1 with a readable diff
        (which table, which rows / columns, old vs new).

    python scripts/regression.py gate --dataset DIR --references DIR --version vX.Y.Z --out DIR [--report FILE]
        the release decision (.github/workflows/regression.yml): `run` into OUT, `compare` with the reference of
        the previous release (newest REFERENCES/<X.Y.Z>/ older than the version being released), then
          identical                                      -> pass
          different + every release since the reference
            says `Results impact: none` (CHANGELOG.md)   -> FAIL (exit 1)
          different + any of them `may change results`   -> pass; OUT is the new reference to commit
          no older reference yet                         -> pass with a warning (OUT is the first reference)

Needs kerncount importable (the release wheel in CI); the CHANGELOG parsing is shared with release_manifest.py.

Normalisation (format "kerncount.regression/1"): every *.csv a project writes outside _work/ (the user-facing
tables: layout, qc_details, counts, generations/, intensity/, tumours, stats_long, prism/ ...) except the tumour
blinding files (review_key.csv, review/: random codes by design); images, PDFs, JSON and workbooks are not compared.
Per cell: absolute paths of the case's raw / project folders -> <raw> / <project>,
ISO date-times -> <timestamp>, floats -> SIGNIFICANT significant digits, integers and text unchanged. Columns
named like a time stamp / run time (VOLATILE_COLUMNS) are dropped. Rows are sorted (text columns first, numbers
numerically) so file-system order never matters. Two values are equal when the text matches or both are numbers
with |a - b| <= RTOL * max(|a|, |b|) + ATOL.
"""
from __future__ import annotations

import argparse
import csv
import io
import math
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

FORMAT = "kerncount.regression/1"
SIGNIFICANT = 6            # significant digits kept for floats in the normalised tables
RTOL = 1e-5                # compare: relative tolerance (> rounding error of SIGNIFICANT digits)
ATOL = 1e-9                # compare: absolute tolerance (numerical noise around zero)
MAX_CELLS_SHOWN = 20       # compare: cell differences printed per table
MAX_ROWS_SHOWN = 10        # compare: missing / extra rows printed per table

VOLATILE_COLUMNS = re.compile(
    r"(^|_)(timestamp|created_at|modified_at|mtime|locked_at|run_at|elapsed|runtime|kerncount_version)(_|$)", re.I)
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?")
_INT = re.compile(r"^[+-]?\d+$")
_FLOAT = re.compile(r"^[+-]?(\d+\.?\d*([eE][+-]?\d+)?|\.\d+([eE][+-]?\d+)?|nan|inf|infinity)$", re.I)
# not compared: caches / backups (_work/) and the tumour blinding material, whose codes are random by design
EXCLUDED = ("_work/", "review/", "review_key.csv")

sys.path.insert(0, str(Path(__file__).resolve().parent))


# ---------------------------------------------------------------- run: dataset -> projects -> normalised outputs

def cases(dataset: Path) -> list[Path]:
    """Case folders: every sub-folder with a settings.toml and a raw/ folder (sorted; '.'/'_' prefixes skipped)."""
    found = [d for d in sorted(Path(dataset).iterdir())
             if d.is_dir() and not d.name.startswith((".", "_"))
             and (d / "settings.toml").is_file() and (d / "raw").is_dir()]
    if not found:
        raise SystemExit(f"{dataset}: no cases (expected <case>/settings.toml + <case>/raw/, see docs/regression.md)")
    return found


def run_case(case: Path, project: Path) -> None:
    """One kerncount project for `case`, as `kerncount init` + `kerncount run --no-review` would make it, except
    that settings.toml is the case's (raw_dir pointed at <case>/raw) and a committed <case>/layout.csv is used as is."""
    from kerncount import discover, experiment_types, settings, settings_form

    raw = (case / "raw").absolute()
    project.mkdir(parents=True)
    text = (case / "settings.toml").read_text(encoding="utf-8")
    (project / "settings.toml").write_text(
        settings_form.update_text(text, {"project": {"raw_dir": raw.as_posix()}}), encoding="utf-8")
    s = settings.load(project)
    etype = experiment_types.of(s)
    if (case / "layout.csv").is_file():
        shutil.copyfile(case / "layout.csv", project / "layout.csv")
    else:
        discover.write_layout(etype.scan_layout(raw, s), project / "layout.csv", s["project"]["csv_delimiter"])
    etype.run(project, experiment_types.RunOptions(no_review=True))


def run(dataset: Path, out: Path, only: list[str] | None = None, work: Path | None = None) -> list[str]:
    """Run every case and write OUT/<case>/<table>.csv (normalised). Returns the case names."""
    os.environ.setdefault("MPLBACKEND", "Agg")
    selected = [c for c in cases(dataset) if not only or c.name in only]
    missing = set(only or []) - {c.name for c in selected}
    if missing:
        raise SystemExit(f"unknown case(s): {', '.join(sorted(missing))}")
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    tmp = None
    if work is None:
        tmp = tempfile.TemporaryDirectory(prefix="kerncount-regression-")
        work = Path(tmp.name)
    try:
        for case in selected:
            print(f"\n=== regression case {case.name}", flush=True)
            project = Path(work) / case.name
            run_case(case, project)
            write_normalised(project, out / case.name, roots={"<raw>": case / "raw", "<project>": project})
    finally:
        if tmp is not None:
            tmp.cleanup()
    return [c.name for c in selected]


def output_tables(project: Path) -> list[Path]:
    """The project's CSV outputs that are compared (relative paths, sorted)."""
    rels = (p.relative_to(project) for p in project.rglob("*.csv") if p.is_file())
    return sorted(r for r in rels if not any(r.as_posix() == x or r.as_posix().startswith(x) for x in EXCLUDED))


def write_normalised(project: Path, dest: Path, roots: dict[str, Path]) -> None:
    for rel in output_tables(project):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        text = (project / rel).read_text(encoding="utf-8-sig")
        target.write_text(normalise_table(text, roots), encoding="utf-8", newline="")


# ---------------------------------------------------------------- normalisation

def _path_forms(p: Path) -> list[str]:
    forms = set()
    for q in (Path(os.path.abspath(p)), Path(p).resolve()):
        forms |= {str(q), q.as_posix()}
    return sorted(forms, key=len, reverse=True)  # longest first: /private/tmp/x before /tmp/x


def normalise_cell(value: str, replacements: list[tuple[str, str]] = ()) -> str:
    v = value.strip()
    for old, new in replacements:
        if old in v:
            v = v.replace(old, new)
    v = _TIMESTAMP.sub("<timestamp>", v)
    if _INT.match(v):
        return str(int(v))
    if _FLOAT.match(v):
        return format_float(float(v))
    return v


def format_float(x: float) -> str:
    if math.isnan(x):
        return "nan"
    if math.isinf(x):
        return "inf" if x > 0 else "-inf"
    s = f"{x:.{SIGNIFICANT}g}"
    return "0" if s in ("-0", "0") else s


def _sniff(text: str) -> str:
    first = text.split("\n", 1)[0]
    return max(",;\t", key=first.count) if first else ","


def _number(v: str) -> float | None:
    if _INT.match(v) or _FLOAT.match(v):
        return float(v)
    return None


def _sort_key(text_cols: list[int], num_cols: list[int]):
    def key(row: list[str]):
        out: list = [row[i] if i < len(row) else "" for i in text_cols]
        for i in num_cols:
            v = row[i] if i < len(row) else ""
            n = _number(v)
            out.append((0, 0.0, "") if v == "" else (1, n, "") if n is not None and not math.isnan(n) else (2, 0.0, v))
        return out
    return key


def _column_kinds(rows: list[list[str]], width: int) -> tuple[list[int], list[int]]:
    """(text columns, numeric columns): a column is numeric when every non-empty cell is a number."""
    text, num = [], []
    for i in range(width):
        vals = [r[i] for r in rows if i < len(r) and r[i] != ""]
        (num if vals and all(_number(v) is not None for v in vals) else text).append(i)
    return text, num


def normalise_table(text: str, roots: dict[str, Path] | None = None) -> str:
    """CSV text -> normalised CSV text (comma-separated, \\n line ends, header first, rows sorted)."""
    replacements = [(form, tag) for tag, p in (roots or {}).items() for form in _path_forms(p)]
    replacements.sort(key=lambda t: len(t[0]), reverse=True)
    rows = list(csv.reader(io.StringIO(text), delimiter=_sniff(text)))
    if not rows:
        return ""
    header, body = [c.strip() for c in rows[0]], rows[1:]
    keep = [i for i, h in enumerate(header) if not VOLATILE_COLUMNS.search(h)]
    body = [[normalise_cell(r[i] if i < len(r) else "", replacements) for i in keep] for r in body
            if any(c.strip() for c in r)]
    header = [header[i] for i in keep]
    text_cols, num_cols = _column_kinds(body, len(header))
    body.sort(key=_sort_key(text_cols, num_cols))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(body)
    return buf.getvalue()


# ---------------------------------------------------------------- compare

def same(a: str, b: str) -> bool:
    if a == b:
        return True
    x, y = _number(a), _number(b)
    if x is None or y is None:
        return False
    if math.isnan(x) or math.isnan(y):
        return math.isnan(x) and math.isnan(y)
    if math.isinf(x) or math.isinf(y):
        return x == y
    return abs(x - y) <= RTOL * max(abs(x), abs(y)) + ATOL


@dataclass
class TableDiff:
    path: str
    lines: list[str] = field(default_factory=list)


@dataclass
class Comparison:
    only_reference: list[str] = field(default_factory=list)
    only_new: list[str] = field(default_factory=list)
    tables: list[TableDiff] = field(default_factory=list)
    n_tables: int = 0

    @property
    def equal(self) -> bool:
        return not (self.only_reference or self.only_new or self.tables)

    def report(self) -> str:
        if self.equal:
            return f"No differences: {self.n_tables} tables match (floats within rtol {RTOL:g}, atol {ATOL:g})."
        n = len(self.tables) + len(self.only_reference) + len(self.only_new)
        out = [f"{n} of {self.n_tables} tables differ (floats compared within rtol {RTOL:g}, atol {ATOL:g})."]
        for p in self.only_reference:
            out.append(f"\n- {p}: missing in the new outputs (only in the reference)")
        for p in self.only_new:
            out.append(f"\n- {p}: new table (not in the reference)")
        for t in self.tables:
            out.append(f"\n- {t.path}:")
            out += [f"    {ln}" for ln in t.lines]
        return "\n".join(out)


def _read(path: Path) -> tuple[list[str], list[list[str]]]:
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    return (rows[0], rows[1:]) if rows else ([], [])


def _tables(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*.csv") if p.is_file()}


def _label(header: list[str], row: dict[str, str], key_cols: list[str], skip: str = "") -> str:
    """How a row is named in the diff: its text columns (up to 4) plus the first whole-number column (an image /
    field / layer number, typically) unless that is the column being reported."""
    cols = key_cols[:4]
    ints = [c for c in header if c not in key_cols and c != skip and _is_int(row.get(c, ""))]
    cols += ints[:1] if ints and header.index(ints[0]) < 4 else []
    cols = cols or header[:3]
    return ", ".join(f"{c}={row.get(c, '')}" for c in sorted(cols, key=header.index))


def _is_int(v: str) -> bool:
    return bool(_INT.match(v))


def compare_table(rel: str, ref: Path, new: Path) -> TableDiff | None:
    h_old, rows_old = _read(ref)
    h_new, rows_new = _read(new)
    diff = TableDiff(rel)
    gone = [c for c in h_old if c not in h_new]
    added = [c for c in h_new if c not in h_old]
    if gone:
        diff.lines.append(f"columns removed: {', '.join(gone)}")
    if added:
        diff.lines.append(f"columns added: {', '.join(added)}")
    common = [c for c in h_old if c in h_new]
    old = [dict(zip(h_old, r)) for r in rows_old]
    nw = [dict(zip(h_new, r)) for r in rows_new]
    # identifying columns: text in both tables (numbers can be what changed)
    key_cols = [c for c in common
                if any(_number(r.get(c, "")) is None and r.get(c, "") != "" for r in old + nw)]

    def grouped(rows):
        groups: dict[tuple, list[dict]] = {}
        for r in rows:
            groups.setdefault(tuple(r.get(c, "") for c in key_cols), []).append(r)
        return groups

    g_old, g_new = grouped(old), grouped(nw)
    missing, extra, cells = [], [], []
    for k in list(g_old) + [k for k in g_new if k not in g_old]:
        a, b = g_old.get(k, []), g_new.get(k, [])
        for i in range(max(len(a), len(b))):
            if i >= len(b):
                missing.append(a[i])
            elif i >= len(a):
                extra.append(b[i])
            else:
                for c in common:
                    if c not in key_cols and not same(a[i].get(c, ""), b[i].get(c, "")):
                        cells.append((a[i], c, a[i].get(c, ""), b[i].get(c, "")))
    if len(rows_old) != len(rows_new):
        diff.lines.append(f"rows: {len(rows_old)} in the reference, {len(rows_new)} new")
    for what, rows in (("row only in the reference", missing), ("row only in the new outputs", extra)):
        for r in rows[:MAX_ROWS_SHOWN]:
            diff.lines.append(f"{what}: {_label(h_old or h_new, r, key_cols)}")
        if len(rows) > MAX_ROWS_SHOWN:
            diff.lines.append(f"... and {len(rows) - MAX_ROWS_SHOWN} more {what}s")
    if cells:
        cols = sorted({c for _, c, _, _ in cells}, key=common.index)
        diff.lines.append(f"{len(cells)} value(s) differ in column(s): {', '.join(cols)}")
        for r, c, a, b in cells[:MAX_CELLS_SHOWN]:
            diff.lines.append(f"[{_label(h_old, r, key_cols, c)}] {c}: {a or '(empty)'} -> {b or '(empty)'}")
        if len(cells) > MAX_CELLS_SHOWN:
            diff.lines.append(f"... and {len(cells) - MAX_CELLS_SHOWN} more values")
    return diff if diff.lines else None


def compare(reference: Path, new: Path) -> Comparison:
    a, b = _tables(reference), _tables(new)
    res = Comparison(only_reference=sorted(a - b), only_new=sorted(b - a), n_tables=len(a | b))
    for rel in sorted(a & b):
        d = compare_table(rel, reference / rel, new / rel)
        if d is not None:
            res.tables.append(d)
    return res


# ---------------------------------------------------------------- gate: the release decision

def _version(v: str) -> str:
    """'v0.5.1-rc2' / '0.5.1' -> '0.5.1'."""
    m = re.match(r"^v?(\d+\.\d+\.\d+)(-rc\d+)?$", v.strip())
    if not m:
        raise SystemExit(f"not a version or release tag: {v!r}")
    return m.group(1)


def previous_reference(references: Path, version: str) -> Path | None:
    """REFERENCES/<X.Y.Z>/ of the newest version older than `version` (None when there is none)."""
    import release_manifest as rm

    target = rm.version_tuple(version)
    found = []
    if Path(references).is_dir():
        for d in Path(references).iterdir():
            if d.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+", d.name) and rm.version_tuple(d.name) < target:
                found.append(d)
    return max(found, key=lambda d: rm.version_tuple(d.name), default=None)


def declared_impact(changelog: Path, version: str, since: str | None) -> tuple[str, list[str]]:
    """Combined results impact of every CHANGELOG section in (since, version] (spec D13): ('none' |
    'may-change-results', the versions that may change results)."""
    import release_manifest as rm

    sections = rm.parse_changelog(Path(changelog).read_text(encoding="utf-8"))
    if version not in sections:
        raise SystemExit(f"CHANGELOG.md has no section for {version}")
    lo = rm.version_tuple(since) if since else (0, 0, 0)
    hi = rm.version_tuple(version)
    impacting, unknown = [], []
    for v, s in sections.items():
        if lo < rm.version_tuple(v) <= hi:
            if s.impact is None:
                unknown.append(v)
            elif s.impact == "may-change-results":
                impacting.append(v)
    if version in unknown:
        raise SystemExit(f"CHANGELOG.md section {version} has no valid 'Results impact:' line")
    impacting += unknown  # an older section without an impact line counts as may change results (D13)
    return ("may-change-results" if impacting else "none"), sorted(impacting, key=rm.version_tuple)


@dataclass
class Decision:
    ok: bool
    summary: str
    details: str = ""


def is_final_tag(v: str) -> bool:
    """A final release tag ('v0.5.1'), not a pre-release ('v0.5.1-rc2') or a bare pyproject version (a run by
    hand). Final releases reach users through automatic preparation."""
    return re.fullmatch(r"v\d+\.\d+\.\d+", v.strip()) is not None


UNVERIFIED_NONE = ("{version} is a final release that declares 'Results impact: none', and it reaches users through "
                   "automatic preparation, but {why}. Set up the regression data (docs/regression.md), or "
                   "declare 'Results impact: may change results' with a bullet saying why.")


def decide(comparison: Comparison | None, impact: str, impacting: list[str], version: str,
           reference: str | None, final: bool = False) -> Decision:
    if comparison is None:
        if final and impact == "none":
            return Decision(False, "::error title=Regression gate::" + UNVERIFIED_NONE.format(
                version=version, why="there are no reference outputs older than it to verify that claim"))
        return Decision(True, f"::warning title=Regression gate::no reference outputs older than {version}; "
                              "nothing to compare with. Commit the uploaded outputs as the first reference.")
    if comparison.equal:
        return Decision(True, f"Regression gate passed: {version} reproduces the reference of {reference} "
                              f"({comparison.n_tables} tables).", comparison.report())
    if impact == "none":
        return Decision(False, f"::error title=Regression gate::outputs of {version} differ from the reference of "
                               f"{reference}, but CHANGELOG.md declares 'Results impact: none' for every release "
                               "since. Fix the cause, or declare 'Results impact: may change results' with a "
                               "bullet saying what changes.", comparison.report())
    return Decision(True, f"::notice title=Regression gate::outputs of {version} differ from the reference of "
                          f"{reference}, as declared ('may change results' in {', '.join(impacting)}). Commit "
                          f"the uploaded outputs as references/{version}/ in the regression repository.",
                    comparison.report())


def gate(dataset: Path, references: Path, version: str, out: Path, changelog: Path,
         work: Path | None = None) -> Decision:
    final = is_final_tag(version)
    version = _version(version)
    ref = previous_reference(references, version)
    impact, impacting = declared_impact(changelog, version, ref.name if ref else None)
    if ref is None:  # nothing to compare with: judge the release by its own claim, not the whole history
        impact = _own_impact(changelog, version)
    run(dataset, out, work=work)
    comparison = compare(ref, out) if ref is not None else None
    return decide(comparison, impact, impacting, version, ref.name if ref else None, final)


def _own_impact(changelog: Path, version: str) -> str | None:
    import release_manifest as rm

    section = rm.parse_changelog(Path(changelog).read_text(encoding="utf-8")).get(version)
    if section is None:
        raise SystemExit(f"CHANGELOG.md has no section for {version}")
    return section.impact


def without_data(version: str, changelog: Path) -> Decision:
    """The gate when the regression data is not available (no REGRESSION_TOKEN): a warning, except for a final
    release whose own CHANGELOG section declares 'Results impact: none', which fails: that claim is unverified."""
    final, v = is_final_tag(version), _version(version)
    if final and _own_impact(changelog, v) == "none":
        return Decision(False, "::error title=Regression gate::" + UNVERIFIED_NONE.format(
            version=v, why="the secret REGRESSION_TOKEN is not set, so it was not compared with the previous "
                           "release's reference outputs"))
    return Decision(True, f"::warning title=Regression gate skipped::secret REGRESSION_TOKEN is not set, so {v} was "
                          "not compared with the previous release's reference outputs (docs/regression.md)")


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run every case of a dataset and write normalised outputs")
    r.add_argument("dataset", type=Path)
    r.add_argument("out", type=Path)
    r.add_argument("--case", action="append", help="only this case (repeatable)")
    r.add_argument("--work", type=Path, help="keep the projects here (default: a temporary folder)")
    c = sub.add_parser("compare", help="compare normalised outputs; exit 1 with a diff when they differ")
    c.add_argument("reference", type=Path)
    c.add_argument("new", type=Path)
    g = sub.add_parser("gate", help="run + compare with the previous release's reference + CHANGELOG impact")
    g.add_argument("--dataset", type=Path, required=True)
    g.add_argument("--references", type=Path, required=True)
    g.add_argument("--version", required=True, help="X.Y.Z or the release tag vX.Y.Z[-rcN]")
    g.add_argument("--out", type=Path, required=True)
    g.add_argument("--changelog", type=Path, default=Path(__file__).resolve().parent.parent / "CHANGELOG.md")
    g.add_argument("--report", type=Path, help="also write the decision + diff here (markdown)")
    g.add_argument("--work", type=Path)
    w = sub.add_parser("without-data", help="the gate's decision when the regression data is not available")
    w.add_argument("--version", required=True, help="X.Y.Z or the release tag vX.Y.Z[-rcN]")
    w.add_argument("--changelog", type=Path, default=Path(__file__).resolve().parent.parent / "CHANGELOG.md")
    a = ap.parse_args(argv)

    if a.cmd == "run":
        names = run(a.dataset, a.out, a.case, a.work)
        print(f"\nwrote normalised outputs of {len(names)} case(s) to {a.out} ({FORMAT})")
        return 0
    if a.cmd == "compare":
        res = compare(a.reference, a.new)
        print(res.report())
        return 0 if res.equal else 1
    if a.cmd == "without-data":
        d = without_data(a.version, a.changelog)
        print(d.summary)
        return 0 if d.ok else 1
    d = gate(a.dataset, a.references, a.version, a.out, a.changelog, a.work)
    print("\n" + d.summary)
    if d.details:
        print(d.details)
    if a.report:
        title = re.sub(r"^::\w+ title=[^:]*::", "", d.summary)
        a.report.write_text(f"## Regression gate: {'passed' if d.ok else 'FAILED'}\n\n{title}\n\n"
                            + (f"```\n{d.details}\n```\n" if d.details else ""), encoding="utf-8")
    return 0 if d.ok else 1


if __name__ == "__main__":
    sys.exit(main())
