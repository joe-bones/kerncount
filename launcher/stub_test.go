package main

// Test harness: the test binary doubles as a fake `uv` and a fake venv `python` (copied into place under those
// names, behaviour chosen by KC_STUB_CFG). Nothing here touches the real user folders: every test has its own
// temporary home.

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"testing"
	"testing/fstest"
	"time"
)

func TestMain(m *testing.M) {
	if os.Getenv("KC_STUB") == "1" {
		os.Exit(stubMain())
	}
	retryDelay = 10 * time.Millisecond
	os.Exit(m.Run())
}

type verCfg struct {
	GUI      []string `json:"gui"`      // one behaviour per start (the last one repeats)
	Finalize []string `json:"finalize"` // "ok" | "fail" | "noready" per install (the last one repeats)
	Stardist *bool    `json:"stardist"` // written into READY.json
	// "import tensorflow, stardist" fails in this version (the launcher's probe after a first install / repair)
	NoStardist bool `json:"no_stardist"`
}

type stubCfg struct {
	Platform string             `json:"platform"`
	UVFail   map[string]int     `json:"uv_fail"` // "python install", "venv", "pip sync", "pip install" -> exit code
	Versions map[string]*verCfg `json:"versions"`
	Counters string             `json:"counters"` // folder for per-version start counters (survives a repair)
}

type call struct {
	Tool       string   `json:"tool"`
	Version    string   `json:"version"`
	Args       []string `json:"args"`
	RolledBack string   `json:"rolled_back"`
	Launcher   string   `json:"launcher"`
	Home       string   `json:"home"`
	UV         string   `json:"uv"`
	Models     string   `json:"models"`
	Envs       string   `json:"envs"`
	UVCerts    string   `json:"uv_certs"`
	PyDir      string   `json:"py_dir"`
}

func stubMain() int {
	exe, _ := os.Executable()
	b, err := os.ReadFile(os.Getenv("KC_STUB_CFG"))
	if err != nil {
		fmt.Fprintln(os.Stderr, "stub: no config", err)
		return 99
	}
	var cfg stubCfg
	json.Unmarshal(b, &cfg)
	name := strings.TrimSuffix(strings.ToLower(filepath.Base(exe)), ".exe")
	args := os.Args[1:]
	c := call{Tool: name, Args: args, RolledBack: os.Getenv("KERNCOUNT_ROLLED_BACK"),
		Launcher: os.Getenv("KERNCOUNT_LAUNCHER"), Home: os.Getenv("KERNCOUNT_HOME"), UV: os.Getenv("KERNCOUNT_UV"),
		Models: os.Getenv("KERNCOUNT_MODELS"), Envs: os.Getenv("KERNCOUNT_ENVS"), UVCerts: os.Getenv("UV_SYSTEM_CERTS")}
	if name == "uv" {
		return stubUV(cfg, c, args)
	}
	venv := filepath.Dir(filepath.Dir(exe))
	c.Version = filepath.Base(venv)
	c.PyDir = venv
	return stubPython(cfg, c, venv, args)
}

func stubLog(c call) {
	f, err := os.OpenFile(os.Getenv("KC_STUB_LOG"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	b, _ := json.Marshal(c)
	f.Write(append(b, '\n'))
	f.Close()
}

func stubUV(cfg stubCfg, c call, args []string) int {
	if len(args) == 1 && args[0] == "--version" {
		fmt.Println("uv " + uvVersion + " (stub)")
		return 0
	}
	stubLog(c)
	if len(args) >= 2 {
		if code := cfg.UVFail[args[0]+" "+args[1]]; code != 0 {
			fmt.Fprintln(os.Stderr, "stub uv: failing", args[0], args[1])
			return code
		}
	}
	if len(args) >= 4 && args[0] == "venv" {
		dir := args[len(args)-1]
		self, _ := os.Executable()
		if err := copyFile(self, pythonIn(dir)); err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 1
		}
		os.Chmod(pythonIn(dir), 0o755)
	}
	return 0
}

// counter: n-th call (0-based) of kind for version v.
func counter(cfg stubCfg, kind, v string) int {
	p := filepath.Join(cfg.Counters, kind+"-"+v)
	b, _ := os.ReadFile(p)
	n, _ := strconv.Atoi(string(b))
	os.WriteFile(p, []byte(strconv.Itoa(n+1)), 0o644)
	return n
}

func pick(list []string, n int, def string) string {
	if len(list) == 0 {
		return def
	}
	if n >= len(list) {
		n = len(list) - 1
	}
	return list[n]
}

func stubPython(cfg stubCfg, c call, venv string, args []string) int {
	v := c.Version
	vc := cfg.Versions[v]
	if vc == nil {
		vc = &verCfg{}
	}
	if len(args) >= 3 && args[0] == "-P" && args[1] == "-c" {
		if strings.Contains(args[2], "stardist") {
			if vc.NoStardist {
				fmt.Fprintln(os.Stderr, "ImportError: DLL load failed while importing _pywrap_tensorflow_internal")
				return 1
			}
			return 0
		}
		fmt.Println(cfg.Platform)
		return 0
	}
	stubLog(c)
	if len(args) < 3 || args[0] != "-P" || args[1] != "-m" {
		fmt.Fprintln(os.Stderr, "stub python: unexpected", args)
		return 98
	}
	switch args[2] {
	case "kerncount.update.finalize":
		switch pick(vc.Finalize, counter(cfg, "finalize", v), "ok") {
		case "fail":
			fmt.Fprintln(os.Stderr, "The self-test found 0 nuclei (expected 5 to 50).")
			fmt.Fprintln(os.Stderr, "Traceback: details")
			return 3
		case "noready":
			return 0
		}
		r := map[string]any{"schema": readySchema, "version": v, "python": "3.12.8", "platform": cfg.Platform,
			"lock_sha256": "x", "wheel_sha256": "y", "files_checked": 1,
			"selftest": map[string]any{"classical_count": 12, "stardist": vc.Stardist}, "created": "now"}
		b, _ := json.Marshal(r)
		os.WriteFile(filepath.Join(venv, "READY.json"), b, 0o644)
		return 0
	case "kerncount.cli":
		return stubGUI(cfg, vc, v, args)
	}
	return 97
}

func stubGUI(cfg stubCfg, vc *verCfg, v string, args []string) int {
	behaviour := pick(vc.GUI, counter(cfg, "gui", v), "ok:0")
	kind, arg, _ := strings.Cut(behaviour, ":")
	home := os.Getenv("KERNCOUNT_HOME")
	switch kind {
	case "crash":
		code, _ := strconv.Atoi(arg)
		return code
	case "hang":
		time.Sleep(time.Minute)
		return 0
	}
	port := 0
	for i, a := range args {
		if a == "--port" && i+1 < len(args) {
			port, _ = strconv.Atoi(args[i+1])
		}
	}
	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		ln, err = net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return 96
		}
	}
	port = ln.Addr().(*net.TCPAddr).Port
	served := make(chan struct{}, 1)
	healthVersion := v
	if kind == "wrongversion" {
		healthVersion = "9.9.9"
	}
	go http.Serve(ln, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/health" {
			http.NotFound(w, r)
			return
		}
		if kind == "unhealthy" {
			http.Error(w, "nope", 500)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"ok": true, "version": %q}`, healthVersion)
		select {
		case served <- struct{}{}:
		default:
		}
	}))
	b, _ := json.Marshal(map[string]any{"version": v, "port": port, "pid": os.Getpid()})
	atomicWrite(filepath.Join(home, "started.json"), filepath.Join(home, "started.json.tmp"), b)
	if kind == "unhealthy" || kind == "wrongversion" {
		time.Sleep(time.Minute)
	}
	select { // normally the launcher's health check; another window's launcher may have read our started.json
	case <-served:
	case <-time.After(3 * time.Second):
	}
	time.Sleep(50 * time.Millisecond) // let the health response reach the launcher
	switch kind {
	case "pending": // "pending:0.5.1:75" -> act like the GUI after preparing an update, then exit
		ver, code, _ := strings.Cut(arg, ":")
		p := Paths{Home: home, Envs: os.Getenv("KERNCOUNT_ENVS")}
		self, _ := os.Executable()
		if !exists(p.VersionDir(ver)) { // "prepare" it, as the GUI would: venv + READY.json
			copyFile(self, pythonIn(p.VersionDir(ver)))
			os.Chmod(pythonIn(p.VersionDir(ver)), 0o755)
			b, _ := json.Marshal(map[string]any{"schema": readySchema, "version": ver, "files_checked": 1,
				"selftest": map[string]any{"classical_count": 12, "stardist": nil}})
			os.WriteFile(filepath.Join(p.VersionDir(ver), "READY.json"), b, 0o644)
		}
		if _, err := p.updateState(func(s *State) { s.Pending = ver }); err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 95
		}
		n, _ := strconv.Atoi(code)
		return n
	case "wait": // "wait:0" -> stay up until <home>/release-<v> exists
		for !exists(filepath.Join(home, "release-"+v)) {
			time.Sleep(20 * time.Millisecond)
		}
		n, _ := strconv.Atoi(arg)
		return n
	}
	n, _ := strconv.Atoi(arg)
	return n
}

// ---- harness ----

type syncBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.String()
}

type harness struct {
	t       *testing.T
	dir     string
	P       Paths
	cfg     stubCfg
	cfgPath string
	logPath string
	bundle  fstest.MapFS
	out     *syncBuffer
}

const embeddedVersion = "0.5.0"

func fakeRelease(v string) (fstest.MapFS, *Release) {
	files := map[string][]byte{
		"kerncount-" + v + "-py3-none-any.whl": []byte("fake wheel " + v),
		"lock-windows-x86_64.txt":              []byte("numpy==2 --hash=sha256:aa (windows) " + v),
		"lock-macos-arm64.txt":                 []byte("numpy==2 --hash=sha256:bb (arm64) " + v),
		"lock-macos-x86_64.txt":                []byte("numpy==2 --hash=sha256:cc (x86_64) " + v),
	}
	rel := &Release{Schema: releaseSchema, Version: v, Tag: "v" + v, Python: "3.12.8", Files: map[string]Asset{}}
	fsys := fstest.MapFS{}
	for name, data := range files {
		sum := sha256.Sum256(data)
		key := strings.TrimSuffix(name, ".txt")
		if strings.HasSuffix(name, ".whl") {
			key = "wheel"
		}
		size := int64(len(data))
		rel.Files[key] = Asset{Name: name, Sha256: hex.EncodeToString(sum[:]), Size: &size}
		fsys[name] = &fstest.MapFile{Data: data}
	}
	b, _ := json.Marshal(map[string]any{"schema": rel.Schema, "version": v, "tag": rel.Tag, "python": rel.Python,
		"files": rel.Files, "min_launcher": 2, "history": []any{}, "unknown_field": 1})
	fsys["latest.json"] = &fstest.MapFile{Data: b}
	return fsys, rel
}

func newHarness(t *testing.T) *harness {
	t.Helper()
	dir := t.TempDir()
	home := filepath.Join(dir, "home")
	h := &harness{t: t, dir: dir, P: Paths{Home: home, Envs: filepath.Join(home, "versions"),
		LegacyEnv: filepath.Join(home, "env")}, out: &syncBuffer{}}
	h.cfg = stubCfg{Platform: "macosx-11.0-arm64", UVFail: map[string]int{}, Versions: map[string]*verCfg{},
		Counters: filepath.Join(dir, "counters")}
	os.MkdirAll(h.cfg.Counters, 0o755)
	os.MkdirAll(home, 0o755)
	h.cfgPath = filepath.Join(dir, "stub.json")
	h.logPath = filepath.Join(dir, "calls.jsonl")
	t.Setenv("KC_STUB", "1")
	t.Setenv("KC_STUB_CFG", h.cfgPath)
	t.Setenv("KC_STUB_LOG", h.logPath)
	t.Setenv("KERNCOUNT_ROLLED_BACK", "")
	t.Setenv("KERNCOUNT_UPDATE_URL", "")
	self, _ := os.Executable()
	if err := copyFile(self, h.P.UV()); err != nil {
		t.Fatal(err)
	}
	os.Chmod(h.P.UV(), 0o755)
	h.bundle, _ = fakeRelease(embeddedVersion)
	h.save()
	t.Cleanup(func() {
		if t.Failed() {
			t.Logf("launcher output:\n%s\nupdate.log:\n%s", h.out.String(), h.logText())
		}
	})
	old := legacyInUse
	legacyInUse = func(string) bool { return false }
	t.Cleanup(func() { legacyInUse = old })
	return h
}

func (h *harness) ver(v string) *verCfg {
	if h.cfg.Versions[v] == nil {
		h.cfg.Versions[v] = &verCfg{}
	}
	return h.cfg.Versions[v]
}

func (h *harness) gui(v string, behaviours ...string) { h.ver(v).GUI = behaviours; h.save() }

func (h *harness) save() {
	b, _ := json.Marshal(h.cfg)
	if err := os.WriteFile(h.cfgPath, b, 0o644); err != nil {
		h.t.Fatal(err)
	}
}

func (h *harness) launcher() *Launcher {
	return &Launcher{P: h.P, ExeDir: h.dir, Out: h.out, Bundle: h.bundle,
		// generous: a healthy fake GUI is this test binary re-executed, which can take seconds on a loaded machine
		// or a Windows CI runner (antivirus scans each new process); 3 s flaked under load
		HealthTimeout: 10 * time.Second, HealthPoll: 20 * time.Millisecond}
}

// installFake: a READY version folder, as a previous install or the GUI would leave it.
func (h *harness) installFake(v string, ready bool) {
	h.t.Helper()
	dir := h.P.VersionDir(v)
	self, _ := os.Executable()
	if err := copyFile(self, pythonIn(dir)); err != nil {
		h.t.Fatal(err)
	}
	os.Chmod(pythonIn(dir), 0o755)
	if ready {
		b, _ := json.Marshal(map[string]any{"schema": readySchema, "version": v, "files_checked": 1,
			"selftest": map[string]any{"classical_count": 12, "stardist": true}})
		os.WriteFile(filepath.Join(dir, "READY.json"), b, 0o644)
	}
}

func (h *harness) setState(s State) {
	h.t.Helper()
	if err := h.P.writeState(s); err != nil {
		h.t.Fatal(err)
	}
}

func (h *harness) state() State {
	h.t.Helper()
	b, err := os.ReadFile(h.P.StateFile())
	if err != nil {
		h.t.Fatalf("state.json: %v", err)
	}
	s, err := parseState(b)
	if err != nil {
		h.t.Fatalf("state.json invalid after run: %v\n%s", err, b)
	}
	return s
}

func (h *harness) calls() []call {
	b, _ := os.ReadFile(h.logPath)
	var out []call
	for _, line := range strings.Split(strings.TrimSpace(string(b)), "\n") {
		if line == "" {
			continue
		}
		var c call
		if err := json.Unmarshal([]byte(line), &c); err != nil {
			h.t.Fatalf("bad stub log line %q", line)
		}
		out = append(out, c)
	}
	return out
}

// guiStarts: the GUI starts in order, as "version" strings.
func (h *harness) guiStarts() []call {
	var out []call
	for _, c := range h.calls() {
		if c.Tool == "python" && len(c.Args) > 2 && c.Args[2] == "kerncount.cli" {
			out = append(out, c)
		}
	}
	return out
}

func (h *harness) uvCalls(prefix ...string) []call {
	var out []call
	for _, c := range h.calls() {
		if c.Tool != "uv" || len(c.Args) < len(prefix) {
			continue
		}
		ok := true
		for i, p := range prefix {
			if c.Args[i] != p {
				ok = false
			}
		}
		if ok {
			out = append(out, c)
		}
	}
	return out
}

func versionsOf(cs []call) []string {
	var out []string
	for _, c := range cs {
		out = append(out, c.Version)
	}
	return out
}

func has(args []string, want ...string) bool {
	for i := range args {
		if i+len(want) > len(args) {
			return false
		}
		match := true
		for j, w := range want {
			if args[i+j] != w {
				match = false
				break
			}
		}
		if match {
			return true
		}
	}
	return false
}

func (h *harness) logText() string { b, _ := os.ReadFile(h.P.LogFile()); return string(b) }

func (h *harness) run(reinstall bool) int {
	h.t.Helper()
	return h.launcher().Run(reinstall)
}

func eq[T comparable](t *testing.T, what string, got, want T) {
	t.Helper()
	if got != want {
		t.Fatalf("%s: got %v, want %v", what, got, want)
	}
}

func eqList(t *testing.T, what string, got, want []string) {
	t.Helper()
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("%s: got %v, want %v", what, got, want)
	}
}

var _ = runtime.GOOS
