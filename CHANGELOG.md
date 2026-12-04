# Changelog

One section per release, newest first. The release pipeline (`.github/workflows/release.yml`) reads this file and
refuses to publish a version without its section. Format of a section:

```
## X.Y.Z - YYYY-MM-DD

Results impact: none
```
or
```
## X.Y.Z - YYYY-MM-DD

Results impact: may change results
- <experiment type / readout>: <what changes>

### What's new
- ...
```

- The heading date is the release date. Write `unreleased` instead while the version is in progress; a final
  `vX.Y.Z` tag is refused until it is a real date (`-rc` tags accept `unreleased`).
- The `Results impact:` line comes first. With `may change results`, the bullets directly under it (at least one)
  say what may change; they become `results_impact_detail` in `latest.json`. With `none` there are no bullets.
- Rule of thumb: anything under segmentation, measurement, statistics, a default setting, or a version change of
  numpy / scipy / statsmodels / scikit-image / TensorFlow / StarDist **may change results**, unless the regression
  run shows identical outputs.
- Everything in the section (after the heading) is the release note shown in the app and on GitHub.
- Results-impact history (`history` in `latest.json`) starts at 0.5.0. Older sections are notes only.

## 0.5.2 - 2026-12-04

Results impact: may change results
- all experiment types: no change to results is expected, but the regression gate could not check this release
  (its private test data is not set up yet), so it is declared as may change results (docs/regression.md)

### What's new
- The licence and how to cite kerncount, StarDist and the other software it uses are in Settings › About and in
  `kerncount licence` (also `kerncount cite`), with every installed library and its licence. The LICENCE file
  ships with kerncount.
- An update no longer fails when the StarDist model download is interrupted: the download is retried, and
  without a network the self-test checks TensorFlow/StarDist without the model.
- New tumour projects write every setting into `settings.toml` (`planner_power`, `planner_alpha`, `normalise_by`
  were missing), so later releases never change an existing project's settings.
- 0.5.0 was not published; this is the first release with the built-in updater.

## 0.5.0 - 2026-12-04

Results impact: may change results
- all experiment types: dependencies are now pinned per platform (`locks/`); an existing 0.4.x installation may
  have had other numpy / scipy / statsmodels / scikit-image / TensorFlow / StarDist versions
- all experiment types on Intel Macs: TensorFlow 2.16.2 with numpy 1.26 (the last TensorFlow with Intel Mac
  builds), so StarDist detections can differ from Apple silicon and Windows
- all experiment types: Dunnett p-values (within one n) are now computed with a fixed seed, so they are identical
  between runs (they could differ by about 0.001 before)

### What's new
- Releases are built by CI: a wheel, hashed per-platform dependency locks (Windows x86_64, macOS arm64, macOS
  x86_64), `latest.json` and `SHA256SUMS` on every GitHub release.
- Every release runs a fixed regression dataset through all pipelines; CI refuses to publish a release whose
  results differ from the previous release unless this changelog says it may change results.
- A generation no longer crashes when, in a project with one n, a readout has values for only one condition
  (e.g. a Ki-67 slice with few positive nuclei); the readout is reported as not testable.

## 0.4.1 - 2026-11-26

- The Mac app is universal (Apple silicon and Intel).

## 0.4.0 - 2026-11-26

- Tumour experiments (`tumour_volume`): fluorescent tumours in brain-section z-stacks, structure-agnostic ingestion,
  blinded review and corrections, QC flags, a locked analysis plan, pre-registered factorial statistics with
  sensitivity models, Fiji legacy readout and method concordance, threshold sweep, power planner.
- Experiment types (`[experiment] type`, `kerncount init --type`); `cell_count` is the default.
- MIT license and package metadata; README (English and German) brought up to date.

## 0.3.0 - 2026-11-20

- Analysis suite: hierarchical (mixed-model) statistics with the well as the unit, comparison families,
  equivalence and robustness checks; Ki-67 intensity analysis per nucleus with flat-field correction and
  positivity; layer comparison; per-image readouts (out-of-focus fraction, micronuclei, size, shape, crowding);
  experiment planner and randomised plate maps; unusual-design checks.

## 0.2.0 - 2026-11-17

- Browser app (`kerncount gui`) and one-click launchers for Windows and Mac.
