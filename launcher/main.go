// kerncount launcher v2: kerncount.exe (Windows) and kerncount.app (Mac, Apple silicon + Intel). No admin rights.
//
// A thin supervisor (ADR 0005, spec .scratch/auto-update/spec.md "Contracts"):
//   - First start (needs internet, a few minutes, ~1 GB): gets a pinned uv into the user folder, then installs the
//     kerncount release embedded in this launcher (wheel + hashed dependency lock) into its own version folder:
//     Windows %LOCALAPPDATA%\kcv\<X.Y.Z>, Mac ~/Library/Application Support/kerncount/versions/<X.Y.Z>.
//   - Every start: reads state.json, switches to an update the GUI prepared (pending), starts the current version's
//     `python -P -m kerncount.cli gui`, and checks it comes up (started.json + /api/health within 90 s).
//     Exit code 75 from the GUI = restart. A new version that does not come up is rolled back; a version that
//     no longer starts is repaired once (reinstalled with uv's cache bypassed).
//   - Removes the v0.4.x installation (%LOCALAPPDATA%\kce, .../kerncount/env) after the first healthy start.
//
// Closing the console/Terminal window stops kerncount. On the Mac, a double-click from Finder has no window, so the
// launcher re-opens itself in Terminal.
//
// Flags: --reinstall (repair: reinstall the current version from scratch), any other arguments go to
// `kerncount gui` (e.g. a workspace folder). If the folder containing the launcher has a data folder, it is the
// workspace.
package main

import (
	"bufio"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

func main() {
	code := run()
	if code == -1 { // handed over to a Terminal window
		os.Exit(0)
	}
	if code != 0 && code != 130 {
		fmt.Println("\nPress Enter to close this window.")
		bufio.NewReader(os.Stdin).ReadString('\n')
	}
	os.Exit(code)
}

func run() int {
	exe, _ := os.Executable()
	exe, _ = filepath.EvalSymlinks(exe)
	if reopenInTerminal(runtime.GOOS, isTerminal(), os.Getenv) {
		// started from Finder: show progress and keep a window to close, as on Windows
		if err := exec.Command("/usr/bin/open", "-a", "Terminal", exe).Run(); err == nil {
			return -1
		}
	}
	fmt.Println("kerncount")
	fmt.Println("=========")
	exeDir := filepath.Dir(exe)
	// inside kerncount.app/Contents/MacOS: the folder that holds the .app counts
	if app := filepath.Dir(filepath.Dir(exeDir)); strings.HasSuffix(app, ".app") {
		exeDir = filepath.Dir(app)
	}

	var guiArgs []string
	reinstall := false
	for _, a := range os.Args[1:] {
		if a == "--reinstall" {
			reinstall = true
		} else {
			guiArgs = append(guiArgs, a)
		}
	}
	p, err := defaultPaths()
	if err != nil {
		fmt.Println(err)
		return 1
	}
	return newLauncher(p, exeDir, guiArgs, os.Stdout).Run(reinstall)
}

// reopenInTerminal: on the Mac, a launcher without a terminal (double-click in Finder) re-opens itself in
// Terminal. Not when a folder or release override is set (KERNCOUNT_HOME, KERNCOUNT_ENVS, KERNCOUNT_UPDATE_URL):
// `open -a Terminal` does not pass the environment on, so the re-opened launcher would silently work on the real
// kerncount folder instead of the overridden one (tests, the end-to-end test, a developer's throw-away folder).
func reopenInTerminal(goos string, terminal bool, getenv func(string) string) bool {
	if goos != "darwin" || terminal {
		return false
	}
	for _, k := range []string{"KERNCOUNT_HOME", "KERNCOUNT_ENVS", updateURLEnv} {
		if strings.TrimSpace(getenv(k)) != "" {
			return false
		}
	}
	return true
}

// isTerminal: started from a terminal window? Finder gives /dev/null as stdin, which is also a character
// device, and no TERM variable.
func isTerminal() bool {
	if os.Getenv("TERM") == "" {
		return false
	}
	fi, err := os.Stdin.Stat()
	if err != nil || fi.Mode()&os.ModeCharDevice == 0 {
		return false
	}
	if null, err := os.Stat(os.DevNull); err == nil && os.SameFile(fi, null) {
		return false
	}
	return true
}
