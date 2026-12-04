# One-click kerncount: `kerncount.exe` (Windows) and `kerncount.app` (Mac: Apple silicon and Intel)

No admin rights, no Python, no terminal commands. Put the launcher anywhere (ideally in your workspace folder,
next to `data`) and double-click it.

- **First start** (needs internet, a few minutes, ~1 GB): downloads uv, Python 3.12 and kerncount's
  dependencies (exact, checksum-verified versions) into your user folder. Nothing system-wide.
  - Windows: `%LOCALAPPDATA%\kerncount` and `%LOCALAPPDATA%\kcv\<version>`
  - Mac: `~/Library/Application Support/kerncount` (versions in `versions/<version>`)
- **Every start**: the kerncount page opens in your browser. A console window (Windows) or Terminal window (Mac)
  shows progress; keep it open while you work and close it (or press **Quit** on the page) to stop.
- **Workspace**: if the launcher sits next to a `data` folder, that's the workspace. Otherwise choose or create one
  on the page.
- **Updates** arrive inside kerncount (the page tells you; they install in the background and switch over at the
  next start). You don't need a new launcher for them. If an update does not start, the launcher goes back to the
  version you had and the page says so.
- **Repair**: if kerncount no longer starts, the launcher reinstalls it once by itself ("Repairing kerncount...").
  To force it, start it with `--reinstall` from a terminal
  (`kerncount.exe --reinstall`, or `kerncount.app/Contents/MacOS/kerncount --reinstall`).
- **Blocked by Windows application control** (Smart App Control, WDAC, AppLocker, Software Restriction Policies):
  when Windows refuses to start kerncount's `python.exe` or `uv.exe` (errors 4551 / 1260), the launcher does
  **not** repair or roll back (that would not help). It stops with one message for IT naming what to allow:
  `%LOCALAPPDATA%\kcv\` (each version's `Scripts\python.exe`), `%LOCALAPPDATA%\kerncount\python\` and
  `%LOCALAPPDATA%\kerncount\uv.exe`, and logs `blocked-by-policy` once in `update.log`.
- **Coming from v0.4.x**: the old installation (`%LOCALAPPDATA%\kce`, `.../kerncount/env`) is removed
  automatically after the new version has started successfully once (later, if an old kerncount window is still
  open).
- **What happened?** `update.log` in the kerncount folder above records installs, updates, rollbacks and repairs.

## First-time security prompts (the launchers are not signed with a paid developer certificate)

- **Windows**: "Windows protected your PC" → **More info → Run anyway**.
- **Mac**: unzip `kerncount-mac.zip`, **move `kerncount.app` to Applications** (or your workspace folder), then
  double-click it. macOS says it can't verify the developer: click **Done**, open **System Settings → Privacy &
  Security**, scroll down and click **Open Anyway** next to "kerncount", then confirm. Only needed once.
  (Alternative, in Terminal: `xattr -dr com.apple.quarantine kerncount.app`.)
  Allowing it to control Terminal, if asked, is needed for the progress window.
  Don't run it straight from Downloads: macOS may then start it from a hidden read-only copy (App Translocation),
  and the "workspace next to the launcher" rule stops working.

If TensorFlow will not load (Windows: missing Visual C++ runtime), kerncount still opens and the `classical`
detector works.

## Building them

Needs Go ≥ 1.22 on any OS (cross-compiles) and Python 3: `sh launcher/build.sh` →
`dist/kerncount.exe`, `dist/kerncount.app` and `dist/kerncount-mac.zip` (share the zip, not the bare .app).
Or on GitHub: Actions → *Build kerncount launchers* → Run workflow, then download the artifacts.

The launchers embed a release bundle (`launcher/bundle/`, not in git): `latest.json`, the kerncount wheel and the
three hashed locks.
- **Release build**: `KERNCOUNT_RELEASE_DIR=release/ sh launcher/build.sh` embeds the published files from that
  folder (SHA-256s checked against its `latest.json`).
- **Development build** (default): builds the wheel from this checkout and takes `locks/lock-*.txt`. If those are
  missing it generates them with `uv pip compile` and prints a loud warning (needs uv; never for a release).
  `latest.json` comes from `scripts/release_manifest.py` when it works, else a minimal one marked
  `may-change-results`. `PYTHON_VERSION` (default 3.12.16) sets the exact Python.

## How it works (for maintainers)

The launcher is a thin supervisor; see ADR 0005 and `.scratch/auto-update/spec.md` ("Contracts").

| File | Role |
|---|---|
| `main.go` | entry point, Mac Terminal re-open, flags |
| `supervise.go` | start loop: switch to `pending`, health check (`started.json` + `/api/health`, 90 s), exit 75 = restart, rollback, repair once, deleting the old version and v0.4.x |
| `install.go` | the install sequence (uv python install → venv → pip sync → pip install → finalize) |
| `state.go` | `state.json`: strict parsing, `.bak`, reconstruction from `READY.json`, atomic writes under `state.lock` |
| `bundle.go` | embedded release, `latest.json`, `downloads/<version>/` (re-downloaded from GitHub if missing) |
| `policy.go` | Windows application-control errors (4551, 1260) = "blocked by policy": no repair/rollback, one message for IT |
| `uv.go` | pinned uv (version + SHA-256), downloads |
| `lock*.go`, `instances.go` | cross-process locks (flock / LockFileEx), "is another launcher running?" |
| `legacy.go`, `fsutil.go` | v0.4.x clean-up; rename-then-delete with retries (Windows file locks) |

Tests: `cd launcher && go test ./...` (a fake `uv` and fake `python` stand in; nothing touches your real
kerncount folder). `contract_test.go` runs the cases in `tests/fixtures/update-contract/`, which pytest runs against
the GUI side too (`tests/test_update_contract.py`): URLs, versions, file names, `latest.json`, `READY.json`,
`state.json`, `update.log` lines, lock paths, platform keys. `KERNCOUNT_HOME=/some/dir` points a real launcher at a throw-away folder (versions in
`<dir>/versions`, v0.4.x looked for in `<dir>/env`); `KERNCOUNT_UPDATE_URL` replaces
`https://github.com/joe-bones/kerncount/releases` for repairs (test builds only; a banner says so).
End to end (the real launcher, GUI, uv and Python against a fake release on a local `http.server`; issue 09):
`uv run --extra test pytest -m slow tests/test_e2e_update.py` (needs Go; the network only once, to fill
`.cache/e2e`), run by hand with `.github/workflows/e2e.yml` on Windows, Apple-silicon and Intel Macs. With `KERNCOUNT_HOME`,
`KERNCOUNT_ENVS` or `KERNCOUNT_UPDATE_URL` set, the Mac launcher does not re-open itself in Terminal (that would lose
them).
