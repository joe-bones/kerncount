# Releasing kerncount

Releases are built and published **only by CI** (`.github/workflows/release.yml`) from a pushed tag. Nobody
uploads assets by hand: the in-app updater trusts `latest.json`, and `latest.json` is only correct when CI wrote
it. Background: ADR 0005, `.scratch/auto-update/spec.md` (sections 7 and 8, decisions D7 and D13, "Contracts").

## What a release contains

| Asset | Made by |
|---|---|
| `kerncount-X.Y.Z-py3-none-any.whl`, `kerncount-X.Y.Z.tar.gz` | `uv build` |
| `lock-windows-x86_64.txt`, `lock-macos-arm64.txt`, `lock-macos-x86_64.txt` | committed `locks/` (`scripts/lock.sh`) |
| `latest.json` (schema `kerncount.release/1`), `SHA256SUMS` | `scripts/release_manifest.py build` |
| `kerncount.exe`, `kerncount-mac.zip` | `launcher/build.sh` (`build-exe.yml`, called by `release.yml`) |

`latest.json` carries the version, the results impact of this release and the impact **history** of every release
since 0.5.0 (newest first), the release notes, `min_launcher`, the exact Python version (`PYTHON_VERSION` in
`release.yml`) and the SHA-256 and `size` (bytes) of the wheel and the three locks. Its fields are fixed by the
spec's Contracts. Both updaters (launcher and GUI) refuse to read more than the declared `size` of a file and fail
on any other length; a `latest.json` without `size` (written before it existed) is still accepted, with a global
cap of 1 GiB per file. `latest.json` itself is read up to 1 MB, with `Cache-Control: no-cache`, and its `published`
date is shown in About, so a proxy that serves an old copy is visible.

## Checks on every push

`.github/workflows/ci.yml`, a few minutes: launcher tests on Linux and a compile for Windows and both Macs; the
quick test set (pytest's default, `-m "not slow"`) in the locked macOS arm64 environment. **Run workflow** with
"full" runs every test, slow ones included. Keep the quick set quick: mark a test `@pytest.mark.slow` when it takes
more than a couple of seconds.

## Steps for every release

1. **Dependencies.** If `pyproject.toml` dependencies changed (or you want newer libraries: `sh scripts/lock.sh
   --upgrade`), run `sh scripts/lock.sh` and commit `locks/`. CI (`locks.yml` on pull requests, and the release
   check) fails when the locks are stale. Any version change of numpy / scipy / statsmodels / scikit-image /
   TensorFlow / StarDist counts as **may change results**.
2. **Version.** Set the same `X.Y.Z` in `pyproject.toml` (`version`) and `src/kerncount/__init__.py`
   (`__version__`).
3. **Changelog.** In `CHANGELOG.md`, the section `## X.Y.Z - YYYY-MM-DD` (the release date; `unreleased` is
   accepted only for `-rc` tags) starting with `Results impact: none` or `Results impact: may change results` plus
   one bullet per affected experiment type / readout. Format rules are at the top of `CHANGELOG.md`. Check locally:
   `python scripts/release_manifest.py check --tag vX.Y.Z`.
4. **Release candidate (recommended).** `git tag vX.Y.Z-rc1 && git push origin vX.Y.Z-rc1`. CI publishes a
   **pre-release**, which `releases/latest` (and so the update check) ignores. `KERNCOUNT_UPDATE_URL` replaces
   `https://github.com/joe-bones/kerncount/releases` (same layout, in the GUI and the launcher), so to dry-run the
   updater against the RC, mirror it locally: its assets into `mirror/download/vX.Y.Z-rc1/`, its `latest.json`
   also into `mirror/latest/download/`, then `python -m http.server -d mirror -b 127.0.0.1 8000` and start
   kerncount with `KERNCOUNT_UPDATE_URL=http://127.0.0.1:8000` (plain http is accepted on loopback only).
5. **Release.** Merge to `main`, then `git tag vX.Y.Z && git push origin vX.Y.Z`.
6. **Regression reference.** Commit the release run's `regression-outputs` artifact to `kerncount-regression` as
   `references/X.Y.Z/` (`docs/regression.md`), so the next release is compared with this one.

What CI does for a tag `v*`:

1. **check**: tag == `pyproject.toml` version == `__version__`; the changelog section exists, is dated and has a
   valid `Results impact:` line; earlier sections since 0.5.0 are complete (they form the history); locks fresh.
2. **build**: `uv build` (wheel + sdist).
3. **smoke** on `windows-latest`, `macos-15` (Apple silicon) and `macos-15-intel` (Intel): `uv venv
   --managed-python` with the exact Python, `uv pip sync --require-hashes` the platform lock, the wheel with `--no-deps`, the import smoke test
   (including TensorFlow and StarDist) and the updater's self-test (classical and StarDist counts on the bundled
   image; the StarDist weights must download). The test suite itself runs on every push (`ci.yml`), not here, so a
   release takes about 10 minutes.
4. **regression** (`regression.yml`, on `macos-15` with the macOS arm64 lock): the private regression dataset
   through every pipeline, compared with the previous release's reference outputs (`scripts/regression.py gate`).
   Outputs differ and the changelog says `Results impact: none` → fail; differ and `may change results` → pass.
   The new outputs are uploaded as the `regression-outputs` artifact; commit them to the regression repository
   as `references/X.Y.Z/` after the release. While the `REGRESSION_TOKEN` secret is not set (or no older
   reference exists) it compares nothing and passes with a warning, except a final `vX.Y.Z` whose section says
   `Results impact: none`, which fails: that claim must be verified before automatic preparation delivers it. Details, dataset layout: `docs/regression.md`.
5. **manifest**: `latest.json` from the built wheel + committed locks (`release_manifest.py build`), uploaded with
   them as the `release-assets` artifact.
6. **launchers**: `build-exe.yml` with that artifact (`KERNCOUNT_RELEASE_DIR=release`), so the launchers embed the
   very wheel, locks and `latest.json` that are published (also runnable by hand from the Actions tab: development
   bundle).
7. **publish**: re-checks `latest.json` against the assets and writes `SHA256SUMS` over everything
   (`release_manifest.py sums`), then `gh release create` as a draft with every asset, then publish
   (`--prerelease` for `-rc` tags). Release notes = the changelog section.

A failed step publishes nothing. Fix the cause, delete the tag (`git push --delete origin vX.Y.Z`, `git tag -d
vX.Y.Z`) and tag again; never re-use a version number that was published.

## A bad release: roll forward, never delete

There is no "yank". When a published release is broken or gives wrong results, publish a fixed **next** version
(`X.Y.Z+1`) as soon as possible, and leave the bad release on GitHub with a warning at the top of its notes:

- Users get the fix the normal way. Its `Results impact` describes the change against the bad release, so a fix
  that restores the earlier results is `may change results` and says so ("restores the results of X.Y.Z-1").
- Do not delete the bad release or move the `latest` tag back: installs that already have it would then see an
  older "latest" (the About panel shows it as `latest_stale`) and stay on the bad version until the next release.
- A user who needs the previous version right away uses **About → Install another version**.

## End-to-end update test

`.github/workflows/e2e.yml` (by hand: Actions → End-to-end update test → Run workflow; do it before a release
that changes the launcher or `kerncount.update`) runs `tests/test_e2e_update.py` on
`windows-latest`, `macos-latest` and `macos-15-intel`: the real launcher binary, GUI, uv and managed Python install
a fake 0.0.1 and update to 0.0.2 from a local `http.server`, plus the failure paths (corrupted wheel, failed
finalize, crash at start -> rollback, both versions broken -> repair, "may change results", skipped-release
impact, offline, restart refused, damaged `state.json`). It uses a self-test-sized lock (numpy, scipy, pandas,
scikit-image, statsmodels, pillow at the committed locks' versions) from a local wheelhouse, not TensorFlow. Locally:
`uv run --extra test pytest -m slow tests/test_e2e_update.py` (Go needed; network once for the cache in
`.cache/e2e`, or `KERNCOUNT_E2E_CACHE`).

## One-off repository settings (manual, by the maintainer)

These are not done by CI and must be set once in the GitHub web interface:

1. **Immutable releases**: Settings → General → Releases → "Enable release immutability". After publishing, a
   release's tag and assets cannot change, and GitHub records a release attestation. (CI uploads assets to a draft
   first and publishes last, which immutability allows.)
2. **Tag protection**: Settings → Rules → Rulesets → New tag ruleset, target `v*`, restrict creation, update and
   deletion to the maintainer (bypass list), so only the maintainer can push release tags.
3. **2FA** on the maintainer account.
4. **Regression secret**: Settings → Secrets and variables → Actions → `REGRESSION_TOKEN`, a fine-grained token
   with read-only "Contents" access to `joe-bones/kerncount-regression` only (layout: `docs/regression.md`).
5. Settings → Actions → General → Workflow permissions can stay "read"; `release.yml` asks for `contents: write`
   only in its publish job.
