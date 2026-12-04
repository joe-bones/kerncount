package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

// ---- first install, start, exit-75 loop ----

func TestFirstInstallThenStart(t *testing.T) {
	h := newHarness(t)
	h.gui("0.5.0", "ok:0")
	eq(t, "exit code", h.run(false), 0)

	st := h.state()
	eq(t, "current", st.Current, "0.5.0")
	eq(t, "pending", st.Pending, "")
	if !h.P.isReady("0.5.0") {
		t.Fatal("0.5.0 not READY")
	}
	for _, f := range []string{"latest.json", "kerncount-0.5.0-py3-none-any.whl", "lock-macos-arm64.txt"} {
		if !exists(filepath.Join(h.P.DownloadsDir("0.5.0"), f)) {
			t.Fatalf("downloads/0.5.0/%s missing", f)
		}
	}
	if exists(filepath.Join(h.P.DownloadsDir("0.5.0"), "lock-windows-x86_64.txt")) {
		t.Fatal("only the platform's own lock is kept")
	}
	// the contract's install sequence, in order
	var seq []string
	for _, c := range h.calls() {
		if c.Tool == "uv" {
			seq = append(seq, strings.TrimSuffix(c.Args[0]+" "+c.Args[1], " --managed-python"))
		} else {
			seq = append(seq, c.Args[2])
		}
	}
	eqList(t, "sequence", seq, []string{"python install", "venv", "pip sync", "pip install",
		"kerncount.update.finalize", "kerncount.cli"})
	cs := h.calls()
	// --managed-python on both steps (contract amendment; the GUI's prepare does the same)
	// --no-bin --no-registry: nothing outside <home> (no python3.12 on the user's PATH, no Windows registry entry)
	eqList(t, "python install", cs[0].Args,
		[]string{"python", "install", "--managed-python", "--no-bin", "--no-registry", "3.12.8"})
	eqList(t, "venv", cs[1].Args, []string{"venv", "--managed-python", "--python", "3.12.8", h.P.VersionDir("0.5.0")})
	if !has(cs[2].Args, "--require-hashes") || has(cs[2].Args, "--no-cache") ||
		!strings.HasSuffix(cs[2].Args[len(cs[2].Args)-1], "lock-macos-arm64.txt") {
		t.Fatalf("pip sync args %v", cs[2].Args)
	}
	if !has(cs[3].Args, "--no-deps") || has(cs[3].Args, "--reinstall") {
		t.Fatalf("pip install args %v", cs[3].Args)
	}
	eq(t, "uv gets UV_SYSTEM_CERTS", cs[0].UVCerts, "1")
	if !has(cs[4].Args, "--lock") || !has(cs[4].Args, "--wheel") || cs[4].Args[0] != "-P" {
		t.Fatalf("finalize args %v", cs[4].Args)
	}
	g := cs[5]
	eqList(t, "gui args", g.Args, []string{"-P", "-m", "kerncount.cli", "gui"})
	eq(t, "KERNCOUNT_LAUNCHER", g.Launcher, "2")
	eq(t, "KERNCOUNT_HOME", g.Home, h.P.Home)
	eq(t, "KERNCOUNT_ENVS", g.Envs, h.P.Envs)
	eq(t, "KERNCOUNT_UV", g.UV, h.P.UV())
	eq(t, "KERNCOUNT_MODELS", g.Models, h.P.ModelsDir())
	eq(t, "KERNCOUNT_ROLLED_BACK", g.RolledBack, "")
	if !strings.Contains(h.logText(), "\tlauncher\tinstalled\t0.5.0") {
		t.Fatalf("update.log lacks the install line:\n%s", h.logText())
	}
}

func TestSecondStartDoesNotReinstall(t *testing.T) {
	h := newHarness(t)
	eq(t, "first", h.run(false), 0)
	n := len(h.uvCalls("venv"))
	eq(t, "second", h.run(false), 0)
	eq(t, "venv calls", len(h.uvCalls("venv")), n)
	eq(t, "gui starts", len(h.guiStarts()), 2)
}

func TestExit75RestartsOnSamePort(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "ok:75", "ok:75", "ok:0")
	eq(t, "exit code", h.run(false), 0)
	starts := h.guiStarts()
	eq(t, "starts", len(starts), 3)
	if has(starts[0].Args, "--no-browser") {
		t.Fatalf("first start must open the browser: %v", starts[0].Args)
	}
	for _, s := range starts[1:] {
		if !has(s.Args, "--no-browser") || !has(s.Args, "--port") {
			t.Fatalf("restart args %v", s.Args)
		}
	}
	eq(t, "same port", starts[1].Args[len(starts[1].Args)-1], starts[2].Args[len(starts[2].Args)-1])
}

func TestRestartStormStops(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "ok:75")
	eq(t, "exit code", h.run(false), 1)
	eq(t, "starts", len(h.guiStarts()), maxQuickRestarts+1)
	if !strings.Contains(h.out.String(), "keeps restarting") {
		t.Fatalf("output:\n%s", h.out.String())
	}
}

func TestOtherExitCodeEndsLauncher(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "ok:3")
	eq(t, "exit code", h.run(false), 3)
	eq(t, "starts", len(h.guiStarts()), 1)
	eq(t, "no repair after a healthy run", len(h.uvCalls("pip", "sync")), 0)
}

// ---- switching to a prepared update ----

func TestPendingSwitchHealthyDeletesOld(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	os.MkdirAll(h.P.DownloadsDir("0.5.0"), 0o755)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "pending:0.5.1:75") // the GUI prepared 0.5.1, user clicked "Restart now"
	h.gui("0.5.1", "ok:0")
	eq(t, "exit code", h.run(false), 0)

	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0", "0.5.1"})
	st := h.state()
	eq(t, "current", st.Current, "0.5.1")
	eq(t, "old", st.Old, "")
	eq(t, "pending", st.Pending, "")
	if exists(h.P.VersionDir("0.5.0")) || exists(h.P.DownloadsDir("0.5.0")) {
		t.Fatal("old version not deleted after a healthy start")
	}
	eq(t, "cache prune", len(h.uvCalls("cache", "prune")), 1)
	if !strings.Contains(h.logText(), "switch\t0.5.0 -> 0.5.1") {
		t.Fatalf("no switch line in update.log:\n%s", h.logText())
	}
}

func TestPendingWithoutReadyIsIgnored(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", false) // interrupted preparation
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	eq(t, "exit code", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0"})
	st := h.state()
	eq(t, "current", st.Current, "0.5.0")
	eq(t, "pending cleared", st.Pending, "")
	if exists(h.P.VersionDir("0.5.1")) {
		t.Fatal("folder without READY.json not removed")
	}
}

func TestDamagedReadyJSONDoesNotCount(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", true)
	os.WriteFile(filepath.Join(h.P.VersionDir("0.5.1"), "READY.json"), []byte(`{"schema": "kerncount.ready/1", "vers`), 0o644)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	eq(t, "exit code", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0"})
	// READY.json for another version (copied folder) does not count either
	h.installFake("0.5.2", true)
	os.WriteFile(filepath.Join(h.P.VersionDir("0.5.2"), "READY.json"), []byte(`{"schema": "kerncount.ready/1", "version": "0.5.0"}`), 0o644)
	if h.P.isReady("0.5.2") {
		t.Fatal("READY.json naming another version accepted")
	}
}

// ---- health check, rollback ----

func TestHealthTimeoutRollsBack(t *testing.T) {
	for _, behaviour := range []string{"hang", "unhealthy", "wrongversion"} {
		t.Run(behaviour, func(t *testing.T) {
			h := newHarness(t)
			h.installFake("0.5.0", true)
			h.installFake("0.5.1", true)
			h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
			h.gui("0.5.1", behaviour)
			h.gui("0.5.0", "ok:0")
			start := time.Now()
			eq(t, "exit code", h.run(false), 0)
			if time.Since(start) < 3*time.Second {
				t.Fatal("did not wait for the health timeout")
			}
			starts := h.guiStarts()
			eqList(t, "starts", versionsOf(starts), []string{"0.5.1", "0.5.0"})
			eq(t, "KERNCOUNT_ROLLED_BACK", starts[1].RolledBack, "0.5.1")
			st := h.state()
			eq(t, "current", st.Current, "0.5.0")
			eq(t, "old", st.Old, "")
			if h.P.isReady("0.5.1") {
				t.Fatal("failed version still READY")
			}
			if !strings.Contains(h.logText(), "rollback\t0.5.1 failed to start; back on 0.5.0") {
				t.Fatalf("no rollback line:\n%s", h.logText())
			}
		})
	}
}

func TestEarlyCrashRollsBack(t *testing.T) {
	for _, behaviour := range []string{"crash:1", "crash:75"} { // 75 before it is up is a failure, not a restart
		t.Run(behaviour, func(t *testing.T) {
			h := newHarness(t)
			h.installFake("0.5.0", true)
			h.installFake("0.5.1", true)
			h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
			h.gui("0.5.1", behaviour)
			eq(t, "exit code", h.run(false), 0)
			eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.1", "0.5.0"})
			eq(t, "current", h.state().Current, "0.5.0")
			eq(t, "rolled back env", h.guiStarts()[1].RolledBack, "0.5.1")
		})
	}
}

func TestRolledBackEnvOnlyUntilHealthy(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", true)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	h.gui("0.5.1", "crash:1")
	h.gui("0.5.0", "ok:75", "ok:0")
	eq(t, "exit code", h.run(false), 0)
	starts := h.guiStarts()
	eqList(t, "starts", versionsOf(starts), []string{"0.5.1", "0.5.0", "0.5.0"})
	eq(t, "first after rollback", starts[1].RolledBack, "0.5.1")
	eq(t, "after a restart", starts[2].RolledBack, "")
}

// A launcher killed after writing the switch but before the health check: the next start is still a trial.
func TestCrashDuringSwitchIsStillATrial(t *testing.T) {
	t.Run("new version broken", func(t *testing.T) {
		h := newHarness(t)
		h.installFake("0.5.0", true)
		h.installFake("0.5.1", true)
		h.setState(State{Current: "0.5.1", Old: "0.5.0"})
		h.gui("0.5.1", "crash:1")
		eq(t, "exit code", h.run(false), 0)
		eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.1", "0.5.0"})
		eq(t, "current", h.state().Current, "0.5.0")
	})
	t.Run("new version fine", func(t *testing.T) {
		h := newHarness(t)
		h.installFake("0.5.0", true)
		h.installFake("0.5.1", true)
		h.setState(State{Current: "0.5.1", Old: "0.5.0"})
		eq(t, "exit code", h.run(false), 0)
		st := h.state()
		eq(t, "current", st.Current, "0.5.1")
		eq(t, "old", st.Old, "")
		if exists(h.P.VersionDir("0.5.0")) {
			t.Fatal("old not deleted")
		}
	})
	t.Run("leftover tmp file", func(t *testing.T) {
		h := newHarness(t)
		h.installFake("0.5.0", true)
		h.setState(State{Current: "0.5.0"})
		os.WriteFile(h.P.StateFile()+".tmp", []byte(`{"schema": "kerncount.st`), 0o644)
		eq(t, "exit code", h.run(false), 0)
		eq(t, "current", h.state().Current, "0.5.0")
	})
	t.Run("clean exit before healthy keeps the trial", func(t *testing.T) {
		h := newHarness(t)
		h.installFake("0.5.0", true)
		h.installFake("0.5.1", true)
		h.setState(State{Current: "0.5.1", Old: "0.5.0"})
		h.gui("0.5.1", "crash:0")
		eq(t, "exit code", h.run(false), 0)
		st := h.state()
		eq(t, "current", st.Current, "0.5.1")
		eq(t, "old kept for the next trial", st.Old, "0.5.0")
	})
}

// ---- repair (D3) ----

func TestBothVersionsBrokenRepairsOnce(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", true)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	h.gui("0.5.1", "crash:1")
	h.gui("0.5.0", "crash:1", "ok:0") // broken until repaired
	eq(t, "exit code", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.1", "0.5.0", "0.5.0"})
	syncs := h.uvCalls("pip", "sync")
	eq(t, "one repair", len(syncs), 1)
	if !has(syncs[0].Args, "--no-cache") || has(syncs[0].Args, "--refresh") {
		t.Fatalf("repair sync must bypass the cache with --no-cache: %v", syncs[0].Args)
	}
	inst := h.uvCalls("pip", "install")
	if !has(inst[0].Args, "--reinstall", "--no-cache") {
		t.Fatalf("repair install args: %v", inst[0].Args)
	}
	var fin []string
	for _, c := range h.calls() {
		if c.Tool == "python" && c.Args[2] == "kerncount.update.finalize" {
			fin = c.Args
		}
	}
	if !has(fin, "--require-stardist") {
		t.Fatalf("StarDist worked before the repair, so it is required after: %v", fin)
	}
	eq(t, "current", h.state().Current, "0.5.0")
	eq(t, "rolled back env survives the repair", h.guiStarts()[2].RolledBack, "0.5.1")
	if !strings.Contains(h.out.String(), "Repairing kerncount") {
		t.Fatal("no repair message")
	}
}

func TestRepairNeverLoops(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "crash:1")
	eq(t, "exit code", h.run(false), 1)
	eq(t, "starts", len(h.guiStarts()), 2)
	eq(t, "repairs", len(h.uvCalls("pip", "sync")), 1)
	if !strings.Contains(h.out.String(), h.P.LogFile()) {
		t.Fatalf("final message lacks the update.log path:\n%s", h.out.String())
	}
}

func TestRepairFailureStopsWithOneMessage(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "crash:1")
	h.ver("0.5.0").Finalize = []string{"fail"}
	h.save()
	eq(t, "exit code", h.run(false), 1)
	eq(t, "starts", len(h.guiStarts()), 1)
	out := h.out.String()
	if !strings.Contains(out, "could not be repaired") || !strings.Contains(out, "The self-test found 0 nuclei") {
		t.Fatalf("message:\n%s", out)
	}
	if !strings.Contains(out, h.P.LogFile()) {
		t.Fatal("no log path")
	}
}

func TestRepairWhenFolderVanished(t *testing.T) {
	h := newHarness(t)
	h.setState(State{Current: "0.5.0"}) // folder deleted by hand / antivirus
	eq(t, "exit code", h.run(false), 0)
	eq(t, "repairs", len(h.uvCalls("pip", "sync")), 1)
	eq(t, "starts", len(h.guiStarts()), 1)
}

func releaseServer(t *testing.T, v string) (*httptest.Server, *int) {
	fsys, _ := fakeRelease(v)
	hits := 0
	var mu sync.Mutex
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		hits++
		mu.Unlock()
		name := strings.TrimPrefix(r.URL.Path, "/download/v"+v+"/")
		f, ok := fsys[name]
		if !ok || name == r.URL.Path {
			http.NotFound(w, r)
			return
		}
		w.Write(f.Data)
	}))
	t.Cleanup(srv.Close)
	return srv, &hits
}

func TestRepairDownloadsMissingFilesFromRelease(t *testing.T) {
	h := newHarness(t)
	srv, hits := releaseServer(t, "0.5.2")
	t.Setenv("KERNCOUNT_UPDATE_URL", srv.URL)
	h.installFake("0.5.2", true) // installed by the GUI; its downloads folder is gone
	h.setState(State{Current: "0.5.2"})
	h.gui("0.5.2", "crash:1", "ok:0")
	eq(t, "exit code", h.run(false), 0)
	if *hits != 3 {
		t.Fatalf("expected latest.json + wheel + lock from the release, got %d requests", *hits)
	}
	if !strings.Contains(h.out.String(), "TEST UPDATE SOURCE") {
		t.Fatal("KERNCOUNT_UPDATE_URL used without the visible notice")
	}
	pi := h.uvCalls("python", "install")[0].Args
	eq(t, "python from the release", pi[len(pi)-1], "3.12.8")
}

func TestRepairRejectsTamperedDownload(t *testing.T) {
	h := newHarness(t)
	srv, _ := releaseServer(t, "0.5.2")
	t.Setenv("KERNCOUNT_UPDATE_URL", srv.URL)
	h.installFake("0.5.2", true)
	h.setState(State{Current: "0.5.2"})
	h.gui("0.5.2", "crash:1")
	// local latest.json says the wheel has another hash than what the server sends
	_, rel := fakeRelease("0.5.2")
	a := rel.Files["wheel"]
	a.Sha256 = strings.Repeat("0", 64)
	rel.Files["wheel"] = a
	b := fmt.Sprintf(`{"schema": %q, "version": "0.5.2", "tag": "v0.5.2", "python": "3.12.8", "files": {"wheel": {"name": %q, "sha256": %q}}}`,
		releaseSchema, a.Name, a.Sha256)
	os.MkdirAll(h.P.DownloadsDir("0.5.2"), 0o755)
	os.WriteFile(filepath.Join(h.P.DownloadsDir("0.5.2"), "latest.json"), []byte(b), 0o644)
	eq(t, "exit code", h.run(false), 1)
	if !strings.Contains(h.out.String(), "checksum mismatch") {
		t.Fatalf("output:\n%s", h.out.String())
	}
	if exists(filepath.Join(h.P.DownloadsDir("0.5.2"), a.Name)) {
		t.Fatal("damaged download kept")
	}
	eq(t, "no install steps after a bad download", len(h.uvCalls("pip", "sync")), 0)
}

func TestReinstallFlagRepairs(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "crash:1") // even if it then fails, no second repair
	eq(t, "exit code", h.run(true), 1)
	eq(t, "repairs", len(h.uvCalls("pip", "sync")), 1)
	if !has(h.uvCalls("pip", "sync")[0].Args, "--no-cache") {
		t.Fatal("--reinstall must bypass the cache")
	}
}

// ---- first install failures ----

func TestFirstInstallFailureThenRetry(t *testing.T) {
	h := newHarness(t)
	h.ver("0.5.0").Finalize = []string{"fail", "ok"}
	h.save()
	eq(t, "first attempt", h.run(false), 1)
	if h.P.isReady("0.5.0") {
		t.Fatal("READY after a failed check")
	}
	if !strings.Contains(h.out.String(), "Install failed") || !strings.Contains(h.out.String(), "The self-test found 0 nuclei") {
		t.Fatalf("output:\n%s", h.out.String())
	}
	eq(t, "no start", len(h.guiStarts()), 0)
	eq(t, "second attempt", h.run(false), 0)
	eq(t, "current", h.state().Current, "0.5.0")
}

func TestFirstInstallUVFailure(t *testing.T) {
	h := newHarness(t)
	h.cfg.UVFail["pip sync"] = 2
	h.save()
	eq(t, "exit code", h.run(false), 1)
	if !strings.Contains(h.out.String(), "uv pip sync failed") || !strings.Contains(h.out.String(), "proxy") {
		t.Fatalf("output:\n%s", h.out.String())
	}
	st, _, _ := h.P.readState()
	eq(t, "no current", st.Current, "")
}

func TestFinalizeWithoutReadyIsAFailure(t *testing.T) {
	h := newHarness(t)
	h.ver("0.5.0").Finalize = []string{"noready"}
	h.save()
	eq(t, "exit code", h.run(false), 1)
	eq(t, "no start", len(h.guiStarts()), 0)
}

func TestNoBundle(t *testing.T) {
	h := newHarness(t)
	h.bundle = nil
	l := h.launcher()
	l.Bundle = os.DirFS(t.TempDir())
	eq(t, "exit code", l.Run(false), 1)
	if !strings.Contains(h.out.String(), "built without a kerncount release bundle") {
		t.Fatalf("output:\n%s", h.out.String())
	}
}

func TestUnsupportedPlatform(t *testing.T) {
	h := newHarness(t)
	h.cfg.Platform = "linux-x86_64"
	h.save()
	eq(t, "exit code", h.run(false), 1)
	if !strings.Contains(h.out.String(), `no dependency lock for platform "linux-x86_64"`) {
		t.Fatalf("output:\n%s", h.out.String())
	}
}

func TestIntelMacPicksIntelLock(t *testing.T) {
	h := newHarness(t)
	h.cfg.Platform = "macosx-10.13-x86_64"
	h.save()
	eq(t, "exit code", h.run(false), 0)
	sync := h.uvCalls("pip", "sync")[0].Args
	if !strings.HasSuffix(sync[len(sync)-1], "lock-macos-x86_64.txt") {
		t.Fatalf("sync %v", sync)
	}
}

// ---- legacy v0.4.x (D9) ----

func makeLegacy(h *harness) {
	os.MkdirAll(filepath.Join(h.P.LegacyEnv, "bin"), 0o755)
	os.WriteFile(filepath.Join(h.P.LegacyEnv, "kerncount-app.version"), []byte("abcdef123456"), 0o644)
	os.MkdirAll(filepath.Join(h.P.Home, "app-abcdef123456", "src"), 0o755)
}

func TestLegacyDeletedAfterFirstHealthyStart(t *testing.T) {
	h := newHarness(t)
	makeLegacy(h)
	h.gui("0.5.0", "crash:1", "ok:0") // not deleted while the new version has not proven itself
	eq(t, "exit code", h.run(false), 0)
	if exists(h.P.LegacyEnv) || exists(filepath.Join(h.P.Home, "app-abcdef123456")) {
		t.Fatal("legacy installation not deleted")
	}
	eq(t, "legacy", h.state().Legacy, "")
	if !strings.Contains(h.logText(), "legacy-deleted") {
		t.Fatal("deletion not logged")
	}
}

func TestLegacyKeptWhileNewVersionUnhealthy(t *testing.T) {
	h := newHarness(t)
	makeLegacy(h)
	h.gui("0.5.0", "crash:1")
	eq(t, "exit code", h.run(false), 1)
	if !exists(h.P.LegacyEnv) {
		t.Fatal("legacy deleted although 0.5.0 never became healthy")
	}
	eq(t, "legacy recorded", h.state().Legacy, h.P.LegacyEnv)
}

func TestLegacyDeferredWhileInUse(t *testing.T) {
	h := newHarness(t)
	makeLegacy(h)
	legacyInUse = func(string) bool { return true }
	eq(t, "exit code", h.run(false), 0)
	if !exists(h.P.LegacyEnv) {
		t.Fatal("legacy deleted while in use")
	}
	eq(t, "legacy still recorded", h.state().Legacy, h.P.LegacyEnv)
	if !strings.Contains(h.logText(), "legacy-deferred") {
		t.Fatal("deferral not logged")
	}
	legacyInUse = func(string) bool { return false }
	eq(t, "next start", h.run(false), 0)
	if exists(h.P.LegacyEnv) {
		t.Fatal("deferred deletion not done at the next start")
	}
	eq(t, "legacy cleared", h.state().Legacy, "")
}

func TestLegacyFieldNeverDeletesArbitraryPaths(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	precious := filepath.Join(h.dir, "precious")
	os.MkdirAll(precious, 0o755)
	makeLegacy(h)
	h.setState(State{Current: "0.5.0", Legacy: precious})
	eq(t, "exit code", h.run(false), 0)
	if !exists(precious) {
		t.Fatal("deleted a path taken from state.json")
	}
}

// ---- state.json robustness ----

func TestGarbageStateFallsBackToBak(t *testing.T) {
	garbage := map[string]string{
		"binary":         "\x00\xff\xfe garbage",
		"truncated":      `{"schema": "kerncount.state/1", "current": "0.5`,
		"empty":          "",
		"array":          `[1, 2]`,
		"null":           `null`,
		"wrong schema":   `{"schema": "kerncount.state/9", "current": "0.5.1"}`,
		"no schema":      `{"current": "0.5.1"}`,
		"path traversal": `{"schema": "kerncount.state/1", "current": "../../evil"}`,
		"wrong type":     `{"schema": "kerncount.state/1", "current": 5}`,
		"prerelease":     `{"schema": "kerncount.state/1", "current": "0.5.1-rc1"}`,
	}
	for name, content := range garbage {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.installFake("0.5.0", true)
			h.installFake("0.5.1", true)
			good := State{Current: "0.5.0", Pending: "0.5.1"}
			os.WriteFile(h.P.StateFile()+".bak", good.marshal(), 0o644)
			os.WriteFile(h.P.StateFile(), []byte(content), 0o644)
			st, source, problems := h.P.readState()
			eq(t, "source", source, "state.json.bak")
			eq(t, "current", st.Current, "0.5.0")
			if len(problems) == 0 {
				t.Fatal("problem not reported")
			}
			eq(t, "exit code", h.run(false), 0)
			eq(t, "switched from the backup's pending", h.state().Current, "0.5.1")
			if !strings.Contains(h.logText(), "state-recovered") {
				t.Fatal("recovery not logged")
			}
		})
	}
}

// Regression (issue 09, found by the end-to-end test): .bak is one write behind, so right after a first install it
// says current: null. A damaged state.json then made the launcher fall back to it, delete the installed (READY)
// version as "unused" and reinstall it from scratch.
func TestStaleBakDoesNotDeleteTheInstalledVersion(t *testing.T) {
	for name, bak := range map[string]State{"current null": {}, "current gone": {Current: "0.4.0"}} {
		t.Run(name, func(t *testing.T) {
			h := newHarness(t)
			h.installFake("0.5.0", true)
			os.WriteFile(h.P.StateFile()+".bak", bak.marshal(), 0o644)
			os.WriteFile(h.P.StateFile(), []byte("\x00{not json"), 0o644)
			st, source, _ := h.P.readState()
			eq(t, "source", source, "state.json.bak")
			eq(t, "current", st.Current, "0.5.0")
			eq(t, "exit code", h.run(false), 0)
			if n := len(h.uvCalls("venv")); n != 0 {
				t.Fatalf("reinstalled (%d uv venv calls)", n)
			}
			eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0"})
			eq(t, "state rewritten", h.state().Current, "0.5.0")
		})
	}
}

func TestGarbageStateAndBakReconstructs(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.10.0", true) // numeric, not string, order
	h.installFake("0.9.0", true)
	h.installFake("0.11.0", false) // not READY: ignored
	os.MkdirAll(filepath.Join(h.P.Envs, "junk"), 0o755)
	os.WriteFile(h.P.StateFile(), []byte("{{{"), 0o644)
	os.WriteFile(h.P.StateFile()+".bak", []byte("}}}"), 0o644)
	st, source, _ := h.P.readState()
	eq(t, "source", source, "reconstructed")
	eq(t, "current", st.Current, "0.10.0")
	eq(t, "exit code", h.run(false), 0)
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.10.0"})
	eq(t, "state rewritten", h.state().Current, "0.10.0")
	// one version at rest (D4): the others are gone, the foreign folder is left alone
	for _, v := range []string{"0.5.0", "0.9.0", "0.11.0"} {
		if exists(h.P.VersionDir(v)) {
			t.Fatalf("%s not cleaned up", v)
		}
	}
	if !exists(filepath.Join(h.P.Envs, "junk")) {
		t.Fatal("deleted a folder that is not a version")
	}
}

func TestGarbageStateNothingInstalledDoesFirstInstall(t *testing.T) {
	h := newHarness(t)
	os.WriteFile(h.P.StateFile(), []byte("garbage"), 0o644)
	eq(t, "exit code", h.run(false), 0)
	eq(t, "current", h.state().Current, "0.5.0")
}

func TestWriteStateKeepsGoodBackup(t *testing.T) {
	h := newHarness(t)
	h.setState(State{Current: "0.5.0"})
	h.setState(State{Current: "0.5.1"})
	b, _ := os.ReadFile(h.P.StateFile() + ".bak")
	bak, err := parseState(b)
	if err != nil || bak.Current != "0.5.0" {
		t.Fatalf(".bak = %s (%v)", b, err)
	}
	os.WriteFile(h.P.StateFile(), []byte("garbage"), 0o644)
	h.setState(State{Current: "0.5.2"})
	b, _ = os.ReadFile(h.P.StateFile() + ".bak")
	if bak, err := parseState(b); err != nil || bak.Current != "0.5.0" {
		t.Fatalf("garbage overwrote the good backup: %s", b)
	}
	if exists(h.P.StateFile() + ".tmp") {
		t.Fatal("tmp file left behind")
	}
}

func TestStateKeepsUnknownFieldsAndPending(t *testing.T) {
	h := newHarness(t)
	os.WriteFile(h.P.StateFile(), []byte(`{"schema": "kerncount.state/1", "current": "0.5.0", "pending": "0.5.1",
		"old": null, "legacy": null, "future_field": {"a": [1, 2]}}`), 0o644)
	st, err := h.P.updateState(func(s *State) { s.Old = "0.4.9" })
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "pending kept", st.Pending, "0.5.1")
	b, _ := os.ReadFile(h.P.StateFile())
	if !strings.Contains(string(b), `"future_field"`) {
		t.Fatalf("unknown field dropped: %s", b)
	}
}

// ---- concurrency ----

func TestStateLockSerialisesWriters(t *testing.T) {
	h := newHarness(t)
	h.setState(State{Current: "0.5.0"})
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := h.P.updateState(func(s *State) {
				n := 0
				if raw, ok := s.extra["n"]; ok {
					fmt.Sscan(string(raw), &n)
				}
				if s.extra == nil {
					s.extra = map[string]json.RawMessage{}
				}
				s.extra["n"] = json.RawMessage(fmt.Sprint(n + 1))
			})
			if err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	st, _, _ := h.P.readState()
	eq(t, "increments", string(st.extra["n"]), "20")
}

func TestLockIsExclusiveAndTimesOut(t *testing.T) {
	h := newHarness(t)
	lk, err := acquireLock(h.P.StateLock(), time.Second, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok, _ := tryLock(h.P.StateLock()); ok {
		t.Fatal("second holder got the lock")
	}
	waited := false
	if _, err := acquireLock(h.P.StateLock(), 200*time.Millisecond, func() { waited = true }); err == nil || !waited {
		t.Fatal("expected a timeout after waiting")
	}
	lk.release()
	lk2, ok, _ := tryLock(h.P.StateLock())
	if !ok {
		t.Fatal("lock not released")
	}
	lk2.release()
}

// The Python side locks state.lock with fcntl.flock; check the two really exclude each other.
func TestLockInteropWithPythonFlock(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("msvcrt.locking interop is not exercised here")
	}
	py, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not available")
	}
	h := newHarness(t)
	t.Setenv("KC_STUB", "")
	lk, _ := acquireLock(h.P.StateLock(), time.Second, nil)
	code := `import fcntl, sys
f = open(sys.argv[1], "a")
try:
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(7)
sys.exit(0)`
	err = exec.Command(py, "-c", code, h.P.StateLock()).Run()
	if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 7 {
		t.Fatalf("python got the lock Go holds (err=%v)", err)
	}
	lk.release()
	if err := exec.Command(py, "-c", code, h.P.StateLock()).Run(); err != nil {
		t.Fatalf("python could not lock after Go released: %v", err)
	}
}

func TestConcurrentLaunchers(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "wait:0", "ok:0", "ok:0")
	h.gui("0.5.1", "ok:0")

	a := h.launcher()
	aDone := make(chan int, 1)
	go func() { aDone <- a.Run(false) }()
	waitFor(t, func() bool { _, ok := a.healthy("0.5.0"); return ok })
	// meanwhile, the GUI of window A prepared 0.5.1
	h.installFake("0.5.1", true)
	h.P.updateState(func(s *State) { s.Pending = "0.5.1" })
	defer os.WriteFile(filepath.Join(h.P.Home, "release-0.5.0"), nil, 0o644) // never leave A hanging

	// window B: must not switch (A runs 0.5.0) and must not delete anything
	b := h.launcher()
	eq(t, "B exit", b.Run(false), 0)
	st, _, _ := h.P.readState()
	eq(t, "current while A runs", st.Current, "0.5.0")
	eq(t, "pending kept", st.Pending, "0.5.1")
	if !h.P.isReady("0.5.0") || !h.P.isReady("0.5.1") {
		t.Fatal("B deleted a version")
	}

	os.WriteFile(filepath.Join(h.P.Home, "release-0.5.0"), nil, 0o644)
	eq(t, "A exit", <-aDone, 0)
	// alone now: the next start switches
	eq(t, "C exit", h.run(false), 0)
	eq(t, "current", h.state().Current, "0.5.1")
	eqList(t, "starts", versionsOf(h.guiStarts()), []string{"0.5.0", "0.5.0", "0.5.1"})
}

func TestConcurrentFirstInstallsInstallOnce(t *testing.T) {
	h := newHarness(t)
	var wg sync.WaitGroup
	codes := make([]int, 2)
	for i := range codes {
		wg.Add(1)
		go func(i int) { defer wg.Done(); codes[i] = h.launcher().Run(false) }(i)
	}
	wg.Wait()
	eq(t, "A", codes[0], 0)
	eq(t, "B", codes[1], 0)
	eq(t, "installed once", len(h.uvCalls("venv")), 1)
	eq(t, "current", h.state().Current, "0.5.0")
}

func TestStaleInstanceLockIgnored(t *testing.T) {
	h := newHarness(t)
	os.MkdirAll(h.P.RunningDir(), 0o755)
	stale := filepath.Join(h.P.RunningDir(), "12345-1.lock")
	os.WriteFile(stale, nil, 0o644)
	old := time.Now().Add(-time.Hour)
	os.Chtimes(stale, old, old)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", true)
	h.setState(State{Current: "0.5.0", Pending: "0.5.1"})
	eq(t, "exit code", h.run(false), 0)
	eq(t, "switched (a dead launcher does not count)", h.state().Current, "0.5.1")
	if exists(stale) {
		t.Fatal("stale lock file not removed")
	}
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("timed out")
		}
		time.Sleep(20 * time.Millisecond)
	}
}

// ---- Windows-style file locks: retry, defer ----

func TestRetryWithBackoff(t *testing.T) {
	n := 0
	err := retry(func() error {
		n++
		if n < 4 {
			return fmt.Errorf("sharing violation")
		}
		return nil
	})
	if err != nil || n != 4 {
		t.Fatalf("err=%v after %d attempts", err, n)
	}
	n = 0
	if err := retry(func() error { n++; return fmt.Errorf("locked") }); err == nil || n != retryAttempts {
		t.Fatalf("err=%v after %d attempts", err, n)
	}
}

// A folder that cannot be renamed (on Windows: a file inside is open) is left complete, and deleting the old
// version is deferred to the next start.
func TestLockedOldVersionIsDeferred(t *testing.T) {
	if runtime.GOOS == "windows" || os.Getuid() == 0 {
		t.Skip("simulated with directory permissions")
	}
	h := newHarness(t)
	h.installFake("0.5.1", true)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.1", Old: "0.5.0"})
	os.Chmod(h.P.Envs, 0o555)
	t.Cleanup(func() { os.Chmod(h.P.Envs, 0o755) })
	if err := trashDir(h.P.VersionDir("0.5.0")); err == nil {
		t.Fatal("trashDir succeeded on a locked folder")
	}
	if !h.P.isReady("0.5.0") {
		t.Fatal("a failed delete damaged the folder")
	}
	eq(t, "exit with locked old", h.run(false), 0)
	st := h.state()
	eq(t, "old still recorded", st.Old, "0.5.0")
	if !strings.Contains(h.logText(), "cleanup-deferred") {
		t.Fatal("deferral not logged")
	}
	os.Chmod(h.P.Envs, 0o755)
	eq(t, "next start", h.run(false), 0)
	eq(t, "old deleted later", h.state().Old, "")
	if exists(h.P.VersionDir("0.5.0")) {
		t.Fatal("old not deleted at the next start")
	}
}

func TestCleanTrashFinishesInterruptedDeletes(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	leftover := filepath.Join(h.P.Envs, trashPrefix+"0.4.9-123")
	os.MkdirAll(filepath.Join(leftover, "lib"), 0o755)
	eq(t, "exit", h.run(false), 0)
	if exists(leftover) {
		t.Fatal("interrupted delete not finished")
	}
}

// ---- small pieces ----

func TestParseVersion(t *testing.T) {
	for _, ok := range []string{"0.5.0", "10.20.30", "0.0.1"} {
		if !validVersion(ok) {
			t.Errorf("%s rejected", ok)
		}
	}
	for _, bad := range []string{"", "0.5", "0.5.0.1", "v0.5.0", "0.5.0-rc1", "0.5.0+dev", "../0.5", "0.5.x", "0..5", "-1.0.0", " 0.5.0"} {
		if validVersion(bad) {
			t.Errorf("%q accepted", bad)
		}
	}
	eq(t, "0.10.0 > 0.9.9", compareVersions("0.10.0", "0.9.9"), 1)
	eq(t, "equal", compareVersions("1.2.3", "1.2.3"), 0)
}

func TestParseReleaseRejectsBadNames(t *testing.T) {
	sha := strings.Repeat("a", 64)
	for _, name := range []string{"../evil.whl", `..\evil.whl`, "sub/evil.whl", "C:evil", "", ".."} {
		b := fmt.Sprintf(`{"schema": %q, "version": "0.5.0", "python": "3.12.8", "files": {"wheel": {"name": %q, "sha256": %q}}}`,
			releaseSchema, name, sha)
		if _, err := parseRelease([]byte(b)); err == nil {
			t.Errorf("name %q accepted", name)
		}
	}
	for _, b := range []string{
		`{"schema": "kerncount.release/1", "version": "../x", "python": "3.12.8", "files": {"wheel": {"name": "a.whl", "sha256": "` + sha + `"}}}`,
		`{"schema": "kerncount.release/1", "version": "0.5.0", "python": "3.12.8", "files": {"wheel": {"name": "a.whl", "sha256": "xyz"}}}`,
		`{"schema": "kerncount.release/1", "version": "0.5.0", "python": "3.12.8", "files": {}}`,
		`{"schema": "other", "version": "0.5.0", "python": "3.12.8", "files": {"wheel": {"name": "a.whl", "sha256": "` + sha + `"}}}`,
	} {
		if _, err := parseRelease([]byte(b)); err == nil {
			t.Errorf("accepted %s", b)
		}
	}
}

func TestWithEnvReplaces(t *testing.T) {
	env := withEnv([]string{"A=1", "KERNCOUNT_ROLLED_BACK=0.4.0", "B=2"}, map[string]string{"A": "9", "KERNCOUNT_ROLLED_BACK": ""})
	eqList(t, "env", env, []string{"B=2", "A=9"})
}

func TestDefaultPathsHonourKerncountHome(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("KERNCOUNT_HOME", dir)
	t.Setenv("KERNCOUNT_ENVS", "")
	p, err := defaultPaths()
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "home", p.Home, dir)
	eq(t, "envs", p.Envs, filepath.Join(dir, "versions"))
	eq(t, "legacy", p.LegacyEnv, filepath.Join(dir, "env"))
}

// Downloads the real pinned uv (about 20 MB) and checks its SHA-256 and version. Opt-in: KC_NETWORK_TEST=1.
func TestRealPinnedUVDownload(t *testing.T) {
	if os.Getenv("KC_NETWORK_TEST") != "1" {
		t.Skip("set KC_NETWORK_TEST=1 to download the real uv")
	}
	if _, ok := uvAssets[runtime.GOOS+"/"+runtime.GOARCH]; !ok {
		t.Skip("no pinned uv for this platform")
	}
	t.Setenv("KC_STUB", "")
	home := t.TempDir()
	out := &syncBuffer{}
	l := &Launcher{P: Paths{Home: home, Envs: filepath.Join(home, "versions")}, ExeDir: t.TempDir(), Out: out}
	uv, err := l.ensureUV()
	if err != nil {
		t.Fatalf("%v\n%s", err, out.String())
	}
	eq(t, "path", uv, l.P.UV())
	eq(t, "version", uvReportedVersion(uv), uvVersion)
}

// Regression (issue 09): a Mac launcher started without a terminal re-opens itself in Terminal, which drops the
// environment. With a folder/release override set it must not, or the re-opened launcher would install into the
// user's real kerncount folder (the end-to-end test starts the launcher without a terminal).
func TestNoTerminalReopenWithOverrides(t *testing.T) {
	env := func(kv map[string]string) func(string) string { return func(k string) string { return kv[k] } }
	if !reopenInTerminal("darwin", false, env(nil)) {
		t.Fatal("a Finder double-click must re-open in Terminal")
	}
	if reopenInTerminal("darwin", true, env(nil)) || reopenInTerminal("windows", false, env(nil)) {
		t.Fatal("only on the Mac and only without a terminal")
	}
	for _, k := range []string{"KERNCOUNT_HOME", "KERNCOUNT_ENVS", "KERNCOUNT_UPDATE_URL"} {
		if reopenInTerminal("darwin", false, env(map[string]string{k: "/tmp/x"})) {
			t.Fatalf("%s set: re-opening in Terminal would lose it", k)
		}
	}
}
