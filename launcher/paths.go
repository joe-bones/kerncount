package main

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
)

// Paths: every folder and file the launcher touches (spec "Contracts").
//
//	Home      Windows %LOCALAPPDATA%\kerncount   Mac ~/Library/Application Support/kerncount
//	Envs      Windows %LOCALAPPDATA%\kcv         Mac <Home>/versions   (one venv per X.Y.Z)
//	LegacyEnv the v0.4.x environment: Windows %LOCALAPPDATA%\kce, Mac <Home>/env
//
// KERNCOUNT_HOME (and optionally KERNCOUNT_ENVS) move everything somewhere else, for tests and the end-to-end
// test. With KERNCOUNT_HOME set, Envs defaults to <Home>/versions and LegacyEnv to <Home>/env on every OS.
type Paths struct {
	Home      string
	Envs      string
	LegacyEnv string
}

func defaultPaths() (Paths, error) {
	if h := os.Getenv("KERNCOUNT_HOME"); h != "" {
		h, err := filepath.Abs(h)
		if err != nil {
			return Paths{}, err
		}
		envs := os.Getenv("KERNCOUNT_ENVS")
		if envs == "" {
			envs = filepath.Join(h, "versions")
		}
		envs, err = filepath.Abs(envs)
		return Paths{Home: h, Envs: envs, LegacyEnv: filepath.Join(h, "env")}, err
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return Paths{}, fmt.Errorf("cannot find your user folder: %w", err)
	}
	switch runtime.GOOS {
	case "windows":
		local := os.Getenv("LOCALAPPDATA")
		if local == "" {
			local = filepath.Join(home, "AppData", "Local")
		}
		// kcv, not kce: short (TensorFlow's paths vs the 260-character limit) and separate from v0.4.x's kce
		return Paths{filepath.Join(local, "kerncount"), filepath.Join(local, "kcv"), filepath.Join(local, "kce")}, nil
	case "darwin":
		base := filepath.Join(home, "Library", "Application Support", "kerncount")
		return Paths{base, filepath.Join(base, "versions"), filepath.Join(base, "env")}, nil
	default: // development only; the launcher ships for Windows and Mac
		base := filepath.Join(home, ".local", "share", "kerncount")
		return Paths{base, filepath.Join(base, "versions"), filepath.Join(base, "env")}, nil
	}
}

func (p Paths) VersionDir(v string) string   { return filepath.Join(p.Envs, v) }
func (p Paths) DownloadsDir(v string) string { return filepath.Join(p.Home, "downloads", v) }
func (p Paths) StateFile() string            { return filepath.Join(p.Home, "state.json") }
func (p Paths) StateLock() string            { return filepath.Join(p.Home, "state.lock") }
func (p Paths) InstallLock() string          { return filepath.Join(p.Home, "install.lock") }
func (p Paths) StartedFile() string          { return filepath.Join(p.Home, "started.json") }
func (p Paths) LogFile() string              { return filepath.Join(p.Home, "update.log") }
func (p Paths) ModelsDir() string            { return filepath.Join(p.Home, "models") }
func (p Paths) PythonInstallDir() string     { return filepath.Join(p.Home, "python") }
func (p Paths) RunningDir() string           { return filepath.Join(p.Home, "running") }

// PrepareLock: held by the GUI (Python) while it prepares version v; that version's folders are not to be touched.
func (p Paths) PrepareLock(v string) string { return filepath.Join(p.DownloadsDir(v), ".lock") }

func (p Paths) UV() string {
	if runtime.GOOS == "windows" {
		return filepath.Join(p.Home, "uv.exe")
	}
	return filepath.Join(p.Home, "uv")
}

// pythonIn: the interpreter of a venv.
func pythonIn(venv string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(venv, "Scripts", "python.exe")
	}
	return filepath.Join(venv, "bin", "python")
}

// parseVersion: strict X.Y.Z (no prefix, suffix, leading '+' or leading zeros; at most 9 digits each), the same
// rule as kerncount.update.version.is_valid. Version strings become folder names, so nothing else is ever
// accepted from state.json or latest.json.
func parseVersion(s string) ([3]int, bool) {
	var v [3]int
	parts := strings.Split(s, ".")
	if len(parts) != 3 {
		return v, false
	}
	for i, p := range parts {
		if p == "" || len(p) > 9 || (len(p) > 1 && p[0] == '0') {
			return v, false
		}
		for _, c := range p {
			if c < '0' || c > '9' {
				return v, false
			}
		}
		n, err := strconv.Atoi(p)
		if err != nil {
			return v, false
		}
		v[i] = n
	}
	return v, true
}

func validVersion(s string) bool { _, ok := parseVersion(s); return ok }

// compareVersions: -1, 0, 1 (both must be valid).
func compareVersions(a, b string) int {
	va, _ := parseVersion(a)
	vb, _ := parseVersion(b)
	for i := 0; i < 3; i++ {
		if va[i] != vb[i] {
			if va[i] < vb[i] {
				return -1
			}
			return 1
		}
	}
	return 0
}

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

func isDir(p string) bool { fi, err := os.Stat(p); return err == nil && fi.IsDir() }
