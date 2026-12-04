# Regression gate

Every release runs a fixed dataset through every pipeline and compares the outputs with the reference outputs of
the previous release (spec D7/D8). A release whose `CHANGELOG.md` section says `Results impact: none` cannot be
published when its numbers differ. The images are unpublished lab data, so the dataset and the reference outputs
live in the **private** repository `joe-bones/kerncount-regression`; this public repository only holds the code
(`scripts/regression.py`, `.github/workflows/regression.yml`) and a synthetic stand-in for the tests
(`tests/regression_synth.py`, generated on the fly, no images committed).

## Layout of `kerncount-regression`

```
kerncount-regression/
  dataset/
    cell_count/                  one folder per case (any name; sorted by name; names starting with . or _ are skipped)
      settings.toml              REQUIRED: the case's settings (a normal kerncount settings.toml, any subset)
      layout.csv                 optional: a fixed layout.csv (else scanned as `kerncount init` does)
      raw/                       REQUIRED: the raw images, laid out exactly as kerncount expects them
        05.06.26 n1/             <one folder per n>/<one folder per condition>/<number>.tif
          cntrl/1.tif ...
          lyovec/1.tif ...
    ki67/
      settings.toml              e.g. [channels] files = "interleaved", file_order = ["Ki67", "DAPI"], segment = "DAPI"
      raw/<n>/<condition>/1.tif, 2.tif, ...   (marker, DAPI, marker, DAPI, ... in file order)
    tumour/
      settings.toml              [experiment] type = "tumour_volume" plus the [tumour] factors of the real project
      raw/<session folder>/<tumour>.ome.tiff
  references/
    0.5.0/                       the normalised outputs of release 0.5.0 (the `regression-outputs` artifact)
      cell_count/qc_details.csv, cell_count/generations/g1/..., ki67/intensity/cutoffs.csv, tumour/tumours.csv, ...
    0.5.1/
      ...
```

The slice agreed in issue 03: about 6 DAPI fields (1 n, 1–2 conditions) for `cell_count`, 2 Ki-67 channel pairs
(Ki-67 + DAPI) for `ki67`, one cropped tumour stack for `tumour` (~50–150 MB in total; keep every file below
GitHub's 100 MB limit, no Git LFS needed). Copy the `settings.toml` of the real project each slice comes from (its
`raw_dir` is ignored: the gate points it at `raw/`). Keep the settings fixed: changing a case's `settings.toml`,
`layout.csv` or images changes its outputs, so do it in the same commit as a new reference (see below).

A case is any folder under `dataset/` with a `settings.toml` and a `raw/` folder. Its experiment type comes from
its `settings.toml` (`[experiment] type`; omitted = `cell_count`). Each case becomes one kerncount project in a
temporary folder, built as `kerncount init` + `kerncount run --no-review` would (except that a committed
`layout.csv` is used as is). Missing settings take the code defaults, so a changed default shows up as a
difference. That includes StarDist when `[segmentation] backend` is not set (the weights are downloaded on the CI
runner).

## What is compared

`scripts/regression.py run` writes, per case, every `*.csv` the project produces outside `_work/` (layout,
`qc_details.csv`, `counts.csv`, `generations/g*/…`, `intensity/…`, `tumours.csv`, `stats_long.csv`, `prism/…`),
normalised (format `kerncount.regression/1`):

- absolute paths of the case's raw / project folder become `<raw>` / `<project>`; ISO date-times `<timestamp>`;
  columns named like a time stamp or run time (`locked_at`, `created_at`, `elapsed`, `kerncount_version`, ...)
  are dropped;
- floats are written with 6 significant digits, integers and text as they are;
- rows are sorted (text columns first, numbers numerically), so file-system order never matters.

Not compared: images, PDFs, JSON, workbooks, `_work/` caches, and the tumour blinding files `review_key.csv` and
`review/` (their codes are random by design). The Dunnett p-values come from randomised integration in
`scipy.stats.dunnett`; kerncount seeds every call (`analysis.DUNNETT_SEED`), so they are identical between runs.

`scripts/regression.py compare REFERENCE NEW` treats two values as equal when the text matches or both are
numbers with `|a - b| <= 1e-5 · max(|a|, |b|) + 1e-9` (`RTOL`, `ATOL`). Otherwise it exits 1 and lists each
table that differs: tables missing or new, columns removed or added, rows only on one side, and changed values as
`[n=…, treatment=…, image=…] column: old -> new`.

## How the gate decides

`regression.yml` (called by `release.yml` for every `v*` tag, and runnable by hand from the Actions tab) installs
the release wheel the way the updater does (`uv pip sync --require-hashes locks/lock-macos-arm64.txt` on
`macos-15`), checks out `kerncount-regression` with the `REGRESSION_TOKEN` secret, then runs
`scripts/regression.py gate`:

1. The reference is `references/<X.Y.Z>/` of the **newest version older than the one being released** (for
   `v0.6.0-rc1` and `v0.6.0`: the newest reference below 0.6.0).
2. The declared impact is combined over every `CHANGELOG.md` section after that reference up to this version
   (as in D13: any `may change results` makes the whole range `may change results`).
3. Outputs identical → pass. Different and `none` → **the job fails and nothing is published**. Different and
   `may change results` → pass, with a notice to commit the new outputs. No reference older than this version
   yet → pass with a warning (the first run makes the first reference), **except** a final release (`vX.Y.Z`,
   not `-rcN`) whose own section says `none`: it fails, because users get final releases through automatic
   preparation and the claim was not verified.
4. The normalised outputs and the report are always uploaded as the artifact `regression-outputs` (also when the
   gate fails, to look at them); the report is also in the job summary.

Without the `REGRESSION_TOKEN` secret nothing is compared (`scripts/regression.py without-data`): the job passes
with a `::warning::`, so release candidates and `may change results` releases keep working before the private
repository exists, but a **final release whose section says `Results impact: none` fails**. Make the first
reference with a release candidate (see below) before the first final `none` release. `publish` in `release.yml` needs the gate's job to succeed.

## After every release

Download the `regression-outputs` artifact of the release run and commit its `regression-outputs/` folder as
`references/<X.Y.Z>/` in `kerncount-regression`. Commit a reference for every release (also when nothing changed):
otherwise the next release is compared with an older reference, and every release since then has to say `none`
for a difference to fail.

The first reference: after setting up the repository and the secret (issue 03), tag the next release candidate
(or run **Actions → Regression → Run workflow** on the commit of the latest release). With no reference yet the
gate passes with a warning; commit the artifact as `references/<that version>/`. References must come from CI
(`macos-15`, the locked environment), not from a laptop: other library builds can differ in the last digits.

When a case's `settings.toml`, `layout.csv` or images change, run the workflow by hand on the change and commit
the new outputs over the current reference in the same commit.

## Running it locally

```
uv run python scripts/regression.py run ../kerncount-regression/dataset /tmp/new
uv run python scripts/regression.py compare ../kerncount-regression/references/0.5.0 /tmp/new
uv run python scripts/regression.py gate --dataset ../kerncount-regression/dataset \
    --references ../kerncount-regression/references --version v0.5.1 --out /tmp/new2 --report /tmp/report.md
```

`run --case NAME` runs one case and `--work DIR` keeps the projects (to open them in kerncount). Locally the numbers
may differ from the CI references in the last digits when your libraries are not the locked ones. Tests:
`tests/test_regression.py` (fast) and `pytest -m slow tests/test_regression.py` (all three synthetic cases twice,
~5 minutes).
