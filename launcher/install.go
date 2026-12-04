package main

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"time"
)

var installLockTimeout = 2 * time.Hour

// uvEnv: the environment for every uv call (contract).
func (l *Launcher) uvEnv() []string {
	return pyEnv(map[string]string{
		"UV_SYSTEM_CERTS":       "1", // OS trust store: university TLS-inspecting proxies
		"UV_NATIVE_TLS":         "1", // the same for uv < 0.11 (deprecated name)
		"UV_PYTHON_INSTALL_DIR": l.P.PythonInstallDir(),
	})
}

// pyEnv: this process's environment for a version folder's Python (or uv working on one), plus set. A version must
// run its own code: PYTHONPATH / PYTHONHOME / VIRTUAL_ENV from the user's shell are removed (as the GUI's
// kerncount.update.prepare.uv_env does), and output is UTF-8.
func pyEnv(set map[string]string) []string {
	all := map[string]string{"PYTHONPATH": "", "PYTHONHOME": "", "VIRTUAL_ENV": "", "PYTHONIOENCODING": "utf-8"}
	for k, v := range set {
		all[k] = v
	}
	return withEnv(os.Environ(), all)
}

// withEnv: env with the given keys replaced (case-insensitively on Windows); "" removes a key.
func withEnv(env []string, set map[string]string) []string {
	out := make([]string, 0, len(env)+len(set))
	for _, kv := range env {
		k := kv
		if i := strings.Index(kv, "="); i > 0 {
			k = kv[:i]
		}
		drop := false
		for s := range set {
			if k == s || (runtime.GOOS == "windows" && strings.EqualFold(k, s)) {
				drop = true
				break
			}
		}
		if !drop {
			out = append(out, kv)
		}
	}
	for k, v := range set {
		if v != "" {
			out = append(out, k+"="+v)
		}
	}
	return out
}

func (l *Launcher) runUV(args ...string) error {
	cmd := exec.Command(l.uv, args...)
	cmd.Stdout, cmd.Stderr = l.Out, l.Out
	cmd.Env = l.uvEnv()
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("uv %s failed: %w", strings.Join(args[:min(2, len(args))], " "), err)
	}
	return nil
}

// lockKey: which lock a version folder needs, from its own interpreter (spec section 7: never guessed).
func lockKey(py string) (string, error) {
	cmd := exec.Command(py, "-P", "-c", "import sysconfig, platform; print(sysconfig.get_platform()); print(platform.machine())")
	cmd.Env = pyEnv(nil)
	out, err := cmd.Output()
	if err != nil {
		return "", fmt.Errorf("the new Python does not run: %w", err)
	}
	lines := strings.Split(strings.TrimSpace(string(out)), "\n")
	plat, machine := strings.TrimSpace(lines[0]), ""
	if len(lines) > 1 {
		machine = strings.TrimSpace(lines[1])
	}
	switch key := platformKey(plat, machine); key {
	case "windows-x86_64", "macos-arm64", "macos-x86_64":
		return "lock-" + key, nil
	}
	return "", fmt.Errorf("kerncount has no dependency lock for platform %q", plat)
}

// platformKey: the lock key for sysconfig.get_platform() (+ platform.machine() for universal2 builds), the same
// mapping as kerncount.update.release.platform_key and READY.json's "platform"
// (tests/fixtures/update-contract/platforms.json). "" = unknown.
func platformKey(plat, machine string) string {
	p := strings.ToLower(plat)
	switch {
	case p == "win-amd64":
		return "windows-x86_64"
	case p == "win-arm64":
		return "windows-arm64"
	case strings.HasPrefix(p, "macosx-"):
		arch := p[strings.LastIndex(p, "-")+1:]
		switch arch {
		case "universal2", "universal", "intel", "fat":
			arch = strings.ToLower(machine)
		}
		switch arch {
		case "arm64", "aarch64":
			return "macos-arm64"
		case "x86_64", "amd64":
			return "macos-x86_64"
		}
		return ""
	case strings.HasPrefix(p, "linux-"):
		return "linux-" + strings.SplitN(p, "-", 2)[1]
	}
	return ""
}

// installVersion: the contract's install sequence into <envs>/<v> (first install and repair). Any leftover folder
// for v is removed first. refresh = repair mode (cache bypassed, everything re-downloaded and re-checked).
func (l *Launcher) installVersion(v string, refresh, requireStardist bool) error {
	if l.uv == "" {
		return l.uvErr
	}
	dir := l.P.VersionDir(v)
	if l.P.prepareLockHeld(v) {
		return fmt.Errorf("kerncount %s is being prepared in another kerncount window; close it, then try again", v)
	}
	if err := trashDir(dir); err != nil {
		return fmt.Errorf("cannot replace the old installation: %w (close other kerncount windows, then try again)", err)
	}
	rel, err := l.ensureRelease(v)
	if err != nil {
		return err
	}
	wheel, err := l.ensureAsset(rel, "wheel")
	if err != nil {
		return err
	}
	l.logEvent("install-start", fmt.Sprintf("%s refresh=%v", v, refresh))
	// --managed-python (contract amendment): never a system Python that happens to have the same version.
	// --no-bin --no-registry: uv would otherwise also put python3.X into ~/.local/bin (the user's PATH) and, on
	// Windows, register it in the registry (HKCU, PEP 514); kerncount's Python stays inside <home>/python.
	l.printf("\n[1/5] uv python install %s\n", rel.Python)
	if err := l.runUV(pythonInstallArgs(rel.Python)...); err != nil {
		return err
	}
	l.printf("\n[2/5] uv venv\n")
	if err := l.runUV("venv", "--managed-python", "--python", rel.Python, dir); err != nil {
		return err
	}
	py := pythonIn(dir)
	key, err := lockKey(py)
	if err != nil {
		return err
	}
	lock, err := l.ensureAsset(rel, key)
	if err != nil {
		return err
	}
	l.printf("\n[3/5] uv pip sync (dependencies)\n")
	sync := []string{"pip", "sync", "--python", py, "--require-hashes"}
	if refresh {
		// --no-cache, not --refresh: --refresh only revalidates, and uv keeps an unpacked local wheel it already
		// has. On Windows uv hard-links installed files to that cache, so a damaged installed file is a damaged
		// cache entry and a --refresh repair reinstalled the same damage (e2e test on windows-latest).
		sync = append(sync, "--no-cache")
	}
	if err := l.runUV(append(sync, lock)...); err != nil {
		return err
	}
	l.printf("\n[4/5] uv pip install (kerncount %s)\n", v)
	inst := []string{"pip", "install", "--python", py, "--no-deps"}
	if refresh {
		inst = append(inst, "--reinstall", "--no-cache")
	}
	if err := l.runUV(append(inst, wheel)...); err != nil {
		return err
	}
	l.printf("\n[5/5] checking the installation (every file + a short test run)...\n")
	fin := []string{"-P", "-m", "kerncount.update.finalize", "--lock", lock, "--wheel", wheel}
	if requireStardist {
		fin = append(fin, "--require-stardist")
	}
	cmd := exec.Command(py, fin...)
	var stderr bytes.Buffer
	cmd.Stdout = l.Out
	cmd.Stderr = io.MultiWriter(l.Out, &stderr)
	cmd.Env = pyEnv(map[string]string{"KERNCOUNT_HOME": l.P.Home, "KERNCOUNT_ENVS": l.P.Envs,
		"KERNCOUNT_MODELS": l.P.ModelsDir(), "KERNCOUNT_UV": l.uv})
	if err := cmd.Run(); err != nil {
		if blockedByPolicy(err) {
			return fmt.Errorf("the new Python could not start: %w", err)
		}
		msg := firstLine(stderr.String())
		if msg == "" {
			msg = err.Error()
		}
		return fmt.Errorf("the installation check failed: %s", msg)
	}
	if _, err := readReady(dir); err != nil {
		return fmt.Errorf("the installation check did not mark kerncount %s ready: %w", v, err)
	}
	l.logEvent("install-ready", v)
	return nil
}

// pythonInstallArgs: install step 1 (identical in kerncount.update.prepare).
func pythonInstallArgs(python string) []string {
	return []string{"python", "install", "--managed-python", "--no-bin", "--no-registry", python}
}

func lastLine(s string) string {
	lines := strings.Split(strings.TrimSpace(s), "\n")
	return strings.TrimSpace(lines[len(lines)-1])
}

func firstLine(s string) string {
	sc := bufio.NewScanner(strings.NewReader(s))
	for sc.Scan() {
		if t := strings.TrimSpace(sc.Text()); t != "" {
			return t
		}
	}
	return ""
}

var stardistProbeTimeout = 5 * time.Minute

// warnIfNoStardist (after a first install or a repair): today's message when TensorFlow does not load (VC++ runtime
// on Windows). READY.json's selftest.stardist is true (required and passed) or null (not tested; finalize never
// writes false), so unless it is true the launcher tries the import itself; nothing is recorded, the message is
// shown at every install/repair where the import fails.
func (l *Launcher) warnIfNoStardist(v string) {
	dir := l.P.VersionDir(v)
	r, err := readReady(dir)
	if err != nil || r.stardistPassed() {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), stardistProbeTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, pythonIn(dir), "-P", "-c", "import tensorflow, stardist")
	cmd.Env = pyEnv(nil)
	out, err := cmd.CombinedOutput()
	if err == nil {
		l.logEvent("stardist-ok", v)
		return
	}
	l.logEvent("stardist-unavailable", v+": "+lastLine(string(out)))
	l.printf("\nWARNING: TensorFlow does not load. kerncount still opens, and the 'classical' detector works\n")
	l.printf("(Settings -> Finding nuclei -> Detector).\n")
	if runtime.GOOS == "windows" {
		l.printf("For the recommended StarDist detector, this PC needs the Microsoft Visual C++ Redistributable\n")
		l.printf("(ask IT): https://aka.ms/vs/17/release/vc_redist.x64.exe\n")
	}
	time.Sleep(l.warnPause)
}
