package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

// The v0.4.x installation (D9): one environment (Windows %LOCALAPPDATA%\kce, Mac <home>/env, with
// kerncount-app.version) and unpacked sources <home>/app-<hash>. Recorded in state.legacy, deleted after the first
// healthy start of a new version, deferred while a v0.4.x kerncount still runs from it.

func (p Paths) legacyAppDirs() []string {
	m, _ := filepath.Glob(filepath.Join(p.Home, "app-*"))
	var out []string
	for _, d := range m {
		if isDir(d) {
			out = append(out, d)
		}
	}
	return out
}

// detectLegacy: the path to record in state.legacy ("" if there is no v0.4.x installation).
func (p Paths) detectLegacy() string {
	if isDir(p.LegacyEnv) {
		return p.LegacyEnv
	}
	if apps := p.legacyAppDirs(); len(apps) > 0 {
		return apps[0]
	}
	return ""
}

// legacyInUse: is a v0.4.x kerncount running from the legacy environment? On Windows the rename in trashDir fails
// for a folder with loaded DLLs, which is the reliable check there; on the Mac a running folder can be renamed, so
// look for its Python in the process list.
var legacyInUse = func(env string) bool {
	if runtime.GOOS == "windows" {
		return false
	}
	out, err := exec.Command("ps", "-axww", "-o", "command=").Output()
	if err != nil {
		return true // cannot tell: keep it for now
	}
	needle := filepath.Join(env, "bin") + string(os.PathSeparator)
	for _, line := range strings.Split(string(out), "\n") {
		if strings.Contains(line, needle) {
			return true
		}
	}
	return false
}

// deleteLegacy removes the v0.4.x installation. Only the known legacy locations are ever deleted, never a path
// read from state.json. Returns false if anything had to be deferred.
func (l *Launcher) deleteLegacy() bool {
	done := true
	if isDir(l.P.LegacyEnv) {
		if legacyInUse(l.P.LegacyEnv) {
			l.logEvent("legacy-deferred", l.P.LegacyEnv+" (a v0.4.x kerncount is running)")
			return false
		}
		if err := trashDir(l.P.LegacyEnv); err != nil {
			l.logEvent("legacy-deferred", err.Error())
			done = false
		} else {
			l.logEvent("legacy-deleted", l.P.LegacyEnv)
		}
	}
	for _, d := range l.P.legacyAppDirs() {
		if err := trashDir(d); err != nil {
			l.logEvent("legacy-deferred", err.Error())
			done = false
		} else {
			l.logEvent("legacy-deleted", d)
		}
	}
	return done
}
