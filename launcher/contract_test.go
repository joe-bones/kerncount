package main

// The Go half of the updater contract shared with the Python GUI: every case in tests/fixtures/update-contract/*.json
// is also run by tests/test_update_contract.py, so the launcher and kerncount.update can't drift apart.

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"
)

var contractDir = filepath.Join("..", "tests", "fixtures", "update-contract")

func loadContract(t *testing.T, name string, v any) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(contractDir, name))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, v); err != nil {
		t.Fatalf("%s: %v", name, err)
	}
}

func TestContractURLs(t *testing.T) {
	var c struct {
		DefaultBase string `json:"default_base"`
		Build       []struct {
			Override, Tag, Name, Latest, Asset string
		} `json:"build"`
		Allowed []struct {
			Override, URL string
			OK            bool `json:"ok"`
		} `json:"allowed"`
	}
	loadContract(t, "urls.json", &c)
	eq(t, "default base", defaultReleaseBase, c.DefaultBase)
	for _, b := range c.Build {
		t.Setenv(updateURLEnv, b.Override)
		eq(t, "latest "+b.Override, latestURL(), b.Latest)
		eq(t, "asset "+b.Override, assetURL(b.Tag, b.Name), b.Asset)
	}
	for _, a := range c.Allowed {
		if got := urlAllowed(a.URL, strings.TrimRight(a.Override, "/")); got != a.OK {
			t.Errorf("urlAllowed(%q, override %q) = %v, want %v", a.URL, a.Override, got, a.OK)
		}
	}
}

func TestContractVersions(t *testing.T) {
	var c struct {
		Valid, Invalid []string
		Compare        [][3]any
	}
	loadContract(t, "versions.json", &c)
	for _, v := range c.Valid {
		if !validVersion(v) {
			t.Errorf("%q rejected", v)
		}
	}
	for _, v := range c.Invalid {
		if validVersion(v) {
			t.Errorf("%q accepted", v)
		}
	}
	for _, cmp := range c.Compare {
		if got := compareVersions(cmp[0].(string), cmp[1].(string)); float64(got) != cmp[2].(float64) {
			t.Errorf("compare(%v, %v) = %d, want %v", cmp[0], cmp[1], got, cmp[2])
		}
	}
}

func TestContractNames(t *testing.T) {
	var c struct{ Valid, Invalid []string }
	loadContract(t, "names.json", &c)
	for _, n := range c.Valid {
		if !plainName(n) {
			t.Errorf("%q rejected", n)
		}
	}
	for _, n := range c.Invalid {
		if plainName(n) {
			t.Errorf("%q accepted", n)
		}
	}
}

func TestContractLatestJSON(t *testing.T) {
	var c struct {
		Cases []struct {
			What string
			OK   bool `json:"ok"`
			Doc  json.RawMessage
		}
	}
	loadContract(t, "release.json", &c)
	for _, tc := range c.Cases {
		_, err := parseRelease(tc.Doc)
		if (err == nil) != tc.OK {
			t.Errorf("%s: ok=%v, err=%v", tc.What, tc.OK, err)
		}
	}
}

func TestContractReady(t *testing.T) {
	var c struct {
		Folder string
		Cases  []struct {
			What          string
			Python, Ready bool
			Raw           *string
			Doc           json.RawMessage
		}
	}
	loadContract(t, "ready.json", &c)
	for _, tc := range c.Cases {
		envs := t.TempDir()
		p := Paths{Home: t.TempDir(), Envs: envs}
		dir := p.VersionDir(c.Folder)
		os.MkdirAll(dir, 0o755)
		data := []byte(tc.Doc)
		if tc.Raw != nil {
			data = []byte(*tc.Raw)
		}
		os.WriteFile(filepath.Join(dir, "READY.json"), data, 0o644)
		if tc.Python {
			os.MkdirAll(filepath.Dir(pythonIn(dir)), 0o755)
			os.WriteFile(pythonIn(dir), nil, 0o755)
		}
		if got := p.isReady(c.Folder); got != tc.Ready {
			_, err := readReady(dir)
			t.Errorf("%s: ready=%v, want %v (%v)", tc.What, got, tc.Ready, err)
		}
	}
}

func TestContractState(t *testing.T) {
	var c struct {
		Cases []struct {
			What, Raw                     string
			Valid                         bool
			Current, Pending, Old, Legacy string
		}
	}
	loadContract(t, "state.json", &c)
	for _, tc := range c.Cases {
		s, err := parseState([]byte(tc.Raw))
		if (err == nil) != tc.Valid {
			t.Errorf("%s: valid=%v, err=%v", tc.What, tc.Valid, err)
			continue
		}
		if tc.Valid {
			got := []string{s.Current, s.Pending, s.Old, s.Legacy}
			want := []string{tc.Current, tc.Pending, tc.Old, tc.Legacy}
			eqList(t, tc.What, got, want)
		}
	}
}

func TestContractLogLines(t *testing.T) {
	var c struct {
		Cases []struct{ When, Actor, Event, Detail, Line string }
	}
	loadContract(t, "log.json", &c)
	for _, tc := range c.Cases {
		when, err := time.Parse(time.RFC3339, tc.When)
		if err != nil {
			t.Fatal(err)
		}
		// a local time zone must not leak into the log: always UTC with Z
		when = when.In(time.FixedZone("AEDT", 11*3600))
		if got := formatLogLine(when, tc.Actor, tc.Event, tc.Detail); got != tc.Line {
			t.Errorf("event %q:\n got %q\nwant %q", tc.Event, got, tc.Line)
		}
	}
}

func TestLogEventWritesUTC(t *testing.T) {
	h := newHarness(t)
	l := h.launcher()
	l.logEvent("x", "a\tb")
	if !regexp.MustCompile(`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\tlauncher\tx\ta b\n$`).MatchString(h.logText()) {
		t.Fatalf("log line %q", h.logText())
	}
}

func TestContractLockPaths(t *testing.T) {
	var c struct {
		State, Install, Prepare string
		WindowsRange            struct{ Offset, Length int } `json:"windows_range"`
	}
	loadContract(t, "locks.json", &c)
	p := Paths{Home: t.TempDir()}
	eq(t, "state.lock", p.StateLock(), filepath.Join(p.Home, filepath.FromSlash(c.State)))
	eq(t, "install.lock", p.InstallLock(), filepath.Join(p.Home, filepath.FromSlash(c.Install)))
	eq(t, "prepare lock", p.PrepareLock("0.5.1"),
		filepath.Join(p.Home, filepath.FromSlash(strings.ReplaceAll(c.Prepare, "{version}", "0.5.1"))))
	// lock_windows.go: LockFileEx with a zeroed OVERLAPPED (offset 0) and nNumberOfBytesToLockLow = 1
	eq(t, "windows range", c.WindowsRange, struct{ Offset, Length int }{0, 1})
}

// ---- the prepare lock: the GUI's <home>/downloads/<v>/.lock protects a version being prepared ----

// pythonFileLock runs kerncount.update._fs.FileLock (the GUI's real lock code) in a python3 child that holds path
// until the returned function is called.
func pythonFileLock(t *testing.T, path string) func() {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip("msvcrt.locking interop is checked on Windows CI only")
	}
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not available")
	}
	fs, _ := filepath.Abs(filepath.Join("..", "src", "kerncount", "update", "_fs.py"))
	code := `import importlib.util, sys
spec = importlib.util.spec_from_file_location("kc_fs", sys.argv[1])
fs = importlib.util.module_from_spec(spec); spec.loader.exec_module(fs)
lk = fs.FileLock(sys.argv[2], timeout=0, blocking=False)
assert lk.acquire()
print("locked", flush=True)
sys.stdin.read()`
	cmd := exec.Command(py, "-c", code, fs, path)
	cmd.Env = withEnv(os.Environ(), map[string]string{"KC_STUB": ""})
	stdin, _ := cmd.StdinPipe()
	stdout, _ := cmd.StdoutPipe()
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, 7)
	if _, err := stdout.Read(buf); err != nil || string(buf[:6]) != "locked" {
		cmd.Process.Kill()
		t.Fatalf("python did not take the lock: %q %v", buf, err)
	}
	done := false
	release := func() {
		if !done {
			done = true
			stdin.Close()
			cmd.Wait()
		}
	}
	t.Cleanup(release)
	return release
}

// Python FileLock vs Go tryLock on the prepare lock, both ways.
func TestPrepareLockInteropWithPython(t *testing.T) {
	h := newHarness(t)
	path := h.P.PrepareLock("0.5.1")
	os.MkdirAll(filepath.Dir(path), 0o755)
	release := pythonFileLock(t, path)
	if !h.P.prepareLockHeld("0.5.1") {
		t.Fatal("Go does not see the lock Python's FileLock holds")
	}
	release()
	if h.P.prepareLockHeld("0.5.1") {
		t.Fatal("lock still held after Python released it")
	}
	// and the other way round: Go holds it, Python's FileLock can't take it
	lk, ok, _ := tryLock(path)
	if !ok {
		t.Fatal("Go could not lock")
	}
	defer lk.release()
	py, _ := exec.LookPath("python3")
	fs, _ := filepath.Abs(filepath.Join("..", "src", "kerncount", "update", "_fs.py"))
	code := `import importlib.util, sys
spec = importlib.util.spec_from_file_location("kc_fs", sys.argv[1])
fs = importlib.util.module_from_spec(spec); spec.loader.exec_module(fs)
sys.exit(7 if not fs.FileLock(sys.argv[2], timeout=0, blocking=False).acquire() else 0)`
	err := exec.Command(py, "-c", code, fs, path).Run()
	if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 7 {
		t.Fatalf("python got the prepare lock Go holds (err=%v)", err)
	}
}

// A GUI (here: Python's own FileLock) preparing 0.5.1 keeps its half-built folder safe from the launcher's start-up
// clean-up; once the lock is free, the folder is removed as before (D12).
func TestStartupCleanupSkipsVersionBeingPrepared(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", false) // half-built, no READY.json yet
	h.setState(State{Current: "0.5.0"})
	path := h.P.PrepareLock("0.5.1")
	os.MkdirAll(filepath.Dir(path), 0o755)
	release := pythonFileLock(t, path)
	eq(t, "exit", h.run(false), 0)
	if !exists(h.P.VersionDir("0.5.1")) {
		t.Fatal("the launcher deleted a version folder a GUI is preparing")
	}
	if !strings.Contains(h.logText(), "cleanup-skipped") {
		t.Fatal("skip not logged")
	}
	release()
	eq(t, "exit", h.run(false), 0)
	if exists(h.P.VersionDir("0.5.1")) {
		t.Fatal("unfinished folder not removed once nobody prepares it")
	}
}

// pending without READY.json that is still being prepared: neither switched to nor deleted.
func TestPendingBeingPreparedIsLeftAlone(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", false)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	path := h.P.PrepareLock("0.5.1")
	os.MkdirAll(filepath.Dir(path), 0o755)
	lk, ok, _ := tryLock(path)
	if !ok {
		t.Fatal("lock")
	}
	defer lk.release()
	eq(t, "exit", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0"})
	if !exists(h.P.VersionDir("0.5.1")) {
		t.Fatal("folder being prepared deleted")
	}
}

// Contract amendment: the GUI deletes an older pending READY folder it created when a newer one becomes pending
// (under the state lock). The launcher must cope with the folder vanishing at any point, e.g. a crash between the
// GUI's state write and its delete leaves pending pointing at the new folder only; a pending whose folder is gone
// altogether is simply dropped.
func TestSupersededPendingFolderGone(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"}) // 0.5.1's folder was deleted
	eq(t, "exit", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0"})
	eq(t, "pending dropped", h.state().Pending, "")
	// and the GUI's normal sequence: 0.5.1 pending, then 0.5.2 pending and 0.5.1 deleted, before the next start
	h.installFake("0.5.2", true)
	h.setState(State{Current: "0.5.0", Pending: "0.5.2"})
	h.gui("0.5.2", "ok:0")
	eq(t, "exit", h.run(false), 0)
	eq(t, "switched to the newest pending", h.state().Current, "0.5.2")
}

// READY.json stardist is true|null (never false). After a first install (StarDist not required, so not tested) the
// launcher tries the import itself and shows the VC++/TensorFlow message when it fails.
func TestFirstInstallWarnsWhenStardistDoesNotImport(t *testing.T) {
	h := newHarness(t)
	h.ver("0.5.0").NoStardist = true
	h.gui("0.5.0", "ok:0")
	eq(t, "exit", h.run(false), 0)
	if !strings.Contains(h.out.String(), "TensorFlow does not load") {
		t.Fatalf("no warning:\n%s", h.out.String())
	}
	if runtime.GOOS == "windows" && !strings.Contains(h.out.String(), "vc_redist") {
		t.Fatal("no VC++ hint on Windows")
	}
	if !strings.Contains(h.logText(), "\tstardist-unavailable\t0.5.0: ImportError") {
		t.Fatalf("not logged:\n%s", h.logText())
	}
}

func TestFirstInstallNoWarningWhenStardistImports(t *testing.T) {
	h := newHarness(t)
	h.gui("0.5.0", "ok:0")
	eq(t, "exit", h.run(false), 0)
	if strings.Contains(h.out.String(), "TensorFlow does not load") {
		t.Fatal("warning although StarDist imports")
	}
	if !strings.Contains(h.logText(), "\tstardist-ok\t0.5.0") {
		t.Fatalf("probe not logged:\n%s", h.logText())
	}
}

func TestContractPlatformKey(t *testing.T) {
	var c struct{ Cases [][3]*string }
	loadContract(t, "platforms.json", &c)
	for _, tc := range c.Cases {
		want := ""
		if tc[2] != nil {
			want = *tc[2]
		}
		eq(t, *tc[0]+"/"+*tc[1], platformKey(*tc[0], *tc[1]), want)
	}
}

// A version's Python never sees the user's PYTHONPATH / PYTHONHOME / VIRTUAL_ENV (as in the GUI's prepare).
func TestPythonEnvIsClean(t *testing.T) {
	t.Setenv("PYTHONPATH", "/somewhere/else")
	t.Setenv("PYTHONHOME", "/x")
	t.Setenv("VIRTUAL_ENV", "/v")
	env := strings.Join(pyEnv(map[string]string{"A": "1"}), "\n")
	for _, k := range []string{"PYTHONPATH=", "PYTHONHOME=", "VIRTUAL_ENV="} {
		if strings.Contains(env, k) {
			t.Fatalf("%s leaked", k)
		}
	}
	if !strings.Contains(env, "PYTHONIOENCODING=utf-8") || !strings.Contains(env, "A=1") {
		t.Fatal("missing keys")
	}
}
