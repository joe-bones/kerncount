package main

import (
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// exitRestart: the GUI asks for a restart (EX_TEMPFAIL); the launcher re-reads state.json and starts again.
const exitRestart = 75

// launcherProtocol: KERNCOUNT_LAUNCHER, compared with min_launcher in latest.json.
const launcherProtocol = "2"

// Launcher supervises the kerncount GUI (spec section 2, "Who does what", and "Contracts").
type Launcher struct {
	P       Paths
	ExeDir  string   // working folder of the GUI (a data folder next to the launcher is the workspace)
	GuiArgs []string // passed through to `kerncount gui`
	Out     io.Writer
	Bundle  fs.FS

	HealthTimeout time.Duration // 90 s (contract)
	HealthPoll    time.Duration

	uv    string
	uvErr error

	// startCmd starts the GUI process (nil = cmd.Start); tests inject start errors such as a policy block
	startCmd func(*exec.Cmd) error
	inst     *instance
	alone    bool

	warnPause   time.Duration
	interrupted atomic.Bool
	logMu       sync.Mutex

	// carried across restarts within one launcher session
	port          int    // the GUI's port once it was healthy
	browserOpened bool   // a browser tab already shows kerncount: restarts use --no-browser --port <same>
	rolledBack    string // version that failed to start; passed once as KERNCOUNT_ROLLED_BACK
	repaired      bool   // one repair per launcher start (D3), never a loop
	restarts      []time.Time
}

// A GUI that asks for a restart again and again (a bug) must not spin forever.
const maxQuickRestarts = 5

var quickRestartWindow = 2 * time.Minute

func (l *Launcher) restartStorm() bool {
	now := time.Now()
	recent := l.restarts[:0]
	for _, t := range l.restarts {
		if now.Sub(t) < quickRestartWindow {
			recent = append(recent, t)
		}
	}
	l.restarts = append(recent, now)
	return len(l.restarts) > maxQuickRestarts
}

func newLauncher(p Paths, exeDir string, guiArgs []string, out io.Writer) *Launcher {
	return &Launcher{P: p, ExeDir: exeDir, GuiArgs: guiArgs, Out: out, Bundle: defaultBundle(),
		HealthTimeout: 90 * time.Second, HealthPoll: 250 * time.Millisecond, warnPause: 4 * time.Second}
}

func (l *Launcher) printf(format string, a ...any) { fmt.Fprintf(l.Out, format, a...) }

// update.log line format, identical to kerncount.update.log.format_line (tests/fixtures/update-contract/log.json):
// UTC time YYYY-MM-DDTHH:MM:SSZ, TAB, actor, TAB, event ("-" if empty), TAB, detail (at most 2000 characters +
// "..."); runs of tabs, line breaks and other control characters inside a field become one space, and fields are
// trimmed.
var logJunk = regexp.MustCompile(`[\t\r\n\x00-\x08\x0b\x0c\x0e-\x1f\x{85}\x{2028}\x{2029}]+`)

const logMaxDetail = 2000

func logClean(s string) string { return strings.TrimSpace(logJunk.ReplaceAllString(s, " ")) }

func formatLogLine(t time.Time, actor, event, detail string) string {
	event, detail = logClean(event), logClean(detail)
	if event == "" {
		event = "-"
	}
	if r := []rune(detail); len(r) > logMaxDetail {
		detail = string(r[:logMaxDetail]) + "..."
	}
	return t.UTC().Format("2006-01-02T15:04:05Z") + "\t" + actor + "\t" + event + "\t" + detail + "\n"
}

// logEvent appends one line to update.log (one write on an O_APPEND file, like the GUI).
func (l *Launcher) logEvent(event, detail string) {
	l.logMu.Lock()
	defer l.logMu.Unlock()
	line := formatLogLine(time.Now(), "launcher", event, detail)
	os.MkdirAll(l.P.Home, 0o755)
	f, err := os.OpenFile(l.P.LogFile(), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	f.WriteString(line)
	f.Close()
}

// fail prints the one message the user sees when kerncount cannot start, plus where the details are.
func (l *Launcher) fail(msg string) int {
	l.logEvent("gave-up", msg)
	l.printf("\n%s\n", msg)
	l.printf("Details: %s\n", l.P.LogFile())
	return 1
}

// Run: the whole launcher session. reinstall = --reinstall (repair the current version before starting).
func (l *Launcher) Run(reinstall bool) int {
	if err := os.MkdirAll(l.P.Home, 0o755); err != nil {
		return l.fail(fmt.Sprintf("Cannot create %s: %v", l.P.Home, err))
	}
	if u := os.Getenv("KERNCOUNT_UPDATE_URL"); u != "" {
		l.printf("*** TEST UPDATE SOURCE: %s ***\n", u)
	}
	inst, err := registerInstance(l.P)
	if err != nil {
		return l.fail(fmt.Sprintf("Cannot write to %s: %v", l.P.RunningDir(), err))
	}
	l.inst = inst
	defer inst.release()
	stop := l.watchSignals()
	defer stop()

	l.uv, l.uvErr = l.ensureUV()
	if l.uvErr != nil {
		l.logEvent("uv-missing", l.uvErr.Error())
	}

	if _, source, problems := l.P.readState(); len(problems) > 0 {
		l.logEvent("state-recovered", fmt.Sprintf("using %s: %s", source, strings.Join(problems, "; ")))
	}
	l.alone = !inst.othersRunning(l.P)
	if l.alone {
		l.tidyUp()
	}

	if reinstall {
		if !l.alone {
			return l.fail("kerncount is open in another window. Close it, then run --reinstall again.")
		}
		st, _, _ := l.P.readState()
		l.repaired = true
		if st.Current != "" {
			if err := l.repair(st.Current); err != nil {
				return l.failInstall(st.Current, "Repair failed: ", err)
			}
		} else if err := l.firstInstall(); err != nil {
			return l.failInstall("", "Install failed: ", err)
		}
	}

	for {
		if l.interrupted.Load() {
			return 130
		}
		l.alone = !inst.othersRunning(l.P) // re-checked every time: a window opened meanwhile pins its version
		st, err := l.beginStart()
		if err != nil {
			return l.fail("Cannot read kerncount's state: " + err.Error())
		}
		if st.Current == "" {
			if err := l.firstInstall(); err != nil {
				return l.failInstall("", "Install failed: ", err)
			}
			continue
		}
		v := st.Current
		trial := l.alone && st.Old != "" && l.P.isReady(st.Old)
		var res startResult
		if !l.P.isReady(v) {
			res = startResult{reason: fmt.Sprintf("the folder of kerncount %s is incomplete (no valid READY.json)", v)}
		} else {
			if trial {
				l.printf("Starting kerncount %s (updated from %s)...\n", v, st.Old)
			} else {
				l.printf("Starting the kerncount web interface (%s)...\n", v)
			}
			res = l.startOnce(v, trial)
		}
		if res.interrupted {
			return res.code
		}
		if res.blocked {
			// Windows application control refused to start python.exe: the files are fine and reinstalling would
			// be blocked the same way, so no repair and no rollback (a trial stays a trial for the next start)
			return l.failBlocked(v, res.err)
		}
		if res.healthy {
			if res.code == exitRestart {
				if l.restartStorm() {
					return l.fail("kerncount keeps restarting itself, so the launcher stopped it.")
				}
				l.logEvent("restart", v)
				l.printf("\nRestarting kerncount...\n")
				continue
			}
			return res.code
		}
		if res.exited && res.code == 0 {
			return 0 // ended cleanly before it was up: not a failure (a trial stays a trial for next time)
		}
		l.logEvent("start-failed", v+": "+res.reason)
		l.printf("\nkerncount %s did not start: %s\n", v, res.reason)
		if !l.alone {
			return l.fail("kerncount is also open in another window, so nothing was changed. Close all kerncount windows and start it again.")
		}
		if trial {
			l.rollback(v, st.Old)
			continue
		}
		if !l.repaired {
			l.repaired = true
			l.printf("\nRepairing kerncount... (needs internet, a few minutes)\n")
			if err := l.repair(v); err != nil {
				return l.failInstall(v, "kerncount could not be repaired: ", err)
			}
			continue
		}
		return l.fail(fmt.Sprintf("kerncount %s still does not start after a repair.", v))
	}
}

const installHint = "\nBehind a university/company proxy? Check you can open https://github.com in a browser, then start kerncount again."

// tidyUp (only when no other launcher runs, so nothing here is in use): finish interrupted deletions, delete
// version folders that are not current/old/pending (interrupted installs without READY.json, D12, and
// leftovers), record a v0.4.x installation in state.legacy.
//
// Under the state lock, so a GUI can't make a folder pending between the check and the delete (the folders are
// only renamed to .deleting-* there; the slow delete happens after). A folder whose version a GUI is preparing
// (it holds <home>/downloads/<v>/.lock) is skipped: a GUI started without this launcher (a source install, or
// one left running after its launcher died) may be building it right now.
func (l *Launcher) tidyUp() {
	cleanTrash(l.P.Envs, l.P.Home)
	lk, err := acquireLock(l.P.StateLock(), stateLockTimeout, nil)
	if err != nil {
		l.logEvent("state-error", err.Error())
		return
	}
	var trash []string
	st, err := l.P.updateStateLocked(func(s *State) {
		if s.Legacy == "" {
			s.Legacy = l.P.detectLegacy()
		} else if l.P.detectLegacy() == "" {
			s.Legacy = ""
		}
	})
	if err == nil {
		keep := map[string]bool{st.Current: true, st.Old: true, st.Pending: true}
		entries, _ := os.ReadDir(l.P.Envs)
		for _, e := range entries {
			if !e.IsDir() || !validVersion(e.Name()) || keep[e.Name()] {
				continue
			}
			if l.P.prepareLockHeld(e.Name()) {
				l.logEvent("cleanup-skipped", e.Name()+" is being prepared by kerncount")
				continue
			}
			if dst, err := moveToTrash(l.P.VersionDir(e.Name())); err != nil {
				l.logEvent("cleanup-deferred", err.Error())
			} else {
				trash = append(trash, dst)
				l.logEvent("cleanup", "removed unused version folder "+e.Name())
			}
		}
	}
	lk.release()
	if err != nil {
		l.logEvent("state-error", err.Error())
	}
	for _, d := range trash {
		os.RemoveAll(d) // leftovers (locked files) are retried by cleanTrash
	}
}

// prepareLockHeld: a GUI holds <home>/downloads/<v>/.lock (it is preparing v). Same OS lock as state.lock.
func (p Paths) prepareLockHeld(v string) bool {
	path := p.PrepareLock(v)
	if !exists(path) {
		return false
	}
	lk, ok, err := tryLock(path)
	if err != nil {
		return true // can't tell: leave the folder alone
	}
	if !ok {
		return true
	}
	lk.release()
	return false
}

// beginStart: step 1 of "Who does what". Under the state lock: report a damaged state.json, switch to a READY
// pending version (old := current), drop references to folders that are gone.
func (l *Launcher) beginStart() (State, error) {
	lk, err := acquireLock(l.P.StateLock(), stateLockTimeout, nil)
	if err != nil {
		return State{}, err
	}
	defer lk.release()
	st, source, problems := l.P.readState()
	if len(problems) > 0 {
		l.logEvent("state-recovered", fmt.Sprintf("from %s: %s", source, strings.Join(problems, "; ")))
	}
	if !l.alone {
		return st, nil // another launcher owns the state; just run what is there
	}
	before := string(st.marshal())
	if st.Current == "" {
		st.Current = l.P.highestReady()
	}
	if st.Pending != "" {
		switch {
		case st.Pending == st.Current:
			st.Pending = ""
		case l.P.isReady(st.Pending):
			l.logEvent("switch", fmt.Sprintf("%s -> %s", st.Current, st.Pending))
			if st.Current != "" && l.P.isReady(st.Current) {
				if st.Old != "" && st.Old != st.Current {
					// an unfinished earlier trial: its old version is no longer needed for rollback
					trashDir(l.P.VersionDir(st.Old))
				}
				st.Old = st.Current
			}
			st.Current, st.Pending = st.Pending, ""
		case l.P.prepareLockHeld(st.Pending):
			l.logEvent("pending-busy", st.Pending+" has no valid READY.json yet and is being prepared")
		default:
			l.logEvent("pending-ignored", st.Pending+" has no valid READY.json")
			if err := trashDir(l.P.VersionDir(st.Pending)); err != nil {
				l.logEvent("cleanup-deferred", err.Error())
			}
			st.Pending = ""
		}
	}
	if st.Old != "" && (st.Old == st.Current || !l.P.isReady(st.Old)) {
		st.Old = ""
	}
	if source != "state.json" || string(st.marshal()) != before {
		if err := l.P.writeState(st); err != nil {
			return st, err
		}
	}
	return st, nil
}

// firstInstall: no usable version at all, so install the release embedded in this launcher.
func (l *Launcher) firstInstall() error {
	rel, _, err := l.embeddedRelease()
	if err != nil {
		return err
	}
	lk, err := acquireLock(l.P.InstallLock(), installLockTimeout, func() {
		l.printf("Another kerncount window is installing; waiting for it...\n")
	})
	if err != nil {
		return err
	}
	defer lk.release()
	if st, _, _ := l.P.readState(); st.Current != "" && l.P.isReady(st.Current) {
		return nil // the other window finished it
	}
	if v := l.P.highestReady(); v != "" {
		_, err := l.P.updateState(func(s *State) { s.Current = v })
		return err
	}
	l.printf("Setting up kerncount %s (first start). This needs internet and takes a few minutes.\n", rel.Version)
	l.printf("Nothing is installed system-wide; everything goes into %s and %s\n", l.P.Home, l.P.Envs)
	if err := l.installVersion(rel.Version, false, false); err != nil {
		l.logEvent("install-failed", err.Error())
		return err
	}
	if _, err := l.P.updateState(func(s *State) {
		s.Current, s.Old = rel.Version, ""
		if s.Pending == rel.Version {
			s.Pending = ""
		}
		if s.Legacy == "" {
			s.Legacy = l.P.detectLegacy()
		}
	}); err != nil {
		return err
	}
	l.logEvent("installed", rel.Version)
	l.warnIfNoStardist(rel.Version)
	return nil
}

// repair (D3): reinstall v from <home>/downloads/<v> into a fresh folder, bypassing uv's cache.
func (l *Launcher) repair(v string) error {
	lk, err := acquireLock(l.P.InstallLock(), installLockTimeout, func() {
		l.printf("Another kerncount window is installing; waiting for it...\n")
	})
	if err != nil {
		return err
	}
	defer lk.release()
	requireStardist := false
	if r, err := readReady(l.P.VersionDir(v)); err == nil && r.stardistPassed() {
		requireStardist = true
	}
	l.logEvent("repair-start", v)
	if err := l.installVersion(v, true, requireStardist); err != nil {
		l.logEvent("repair-failed", v+": "+err.Error())
		return err
	}
	if _, err := l.P.updateState(func(s *State) { s.Current = v }); err != nil {
		return err
	}
	l.logEvent("repaired", v)
	l.warnIfNoStardist(v)
	return nil
}

// rollback: the new version failed its first start; go back to old and make sure the failed folder is never
// picked up again (READY.json removed first, then the folder).
func (l *Launcher) rollback(failed, old string) {
	l.printf("Going back to kerncount %s.\n", old)
	if _, err := l.P.updateState(func(s *State) {
		if s.Current == failed {
			s.Current, s.Old = old, ""
		}
		if s.Pending == failed {
			s.Pending = ""
		}
	}); err != nil {
		l.logEvent("state-error", err.Error())
	}
	removeRetry(l.P.VersionDir(failed) + string(os.PathSeparator) + "READY.json")
	if err := trashDir(l.P.VersionDir(failed)); err != nil {
		l.logEvent("cleanup-deferred", err.Error())
	}
	l.logEvent("rollback", fmt.Sprintf("%s failed to start; back on %s", failed, old))
	l.rolledBack = failed
}

type startResult struct {
	healthy     bool
	exited      bool // the process ended before it was healthy
	code        int
	reason      string
	interrupted bool
	blocked     bool  // the process could not be started: an application-control policy refused it
	err         error // the start error, if any
}

// startOnce: start <envs>/<v>, wait for its health check, then (healthy) finish a switch and wait for it to exit.
func (l *Launcher) startOnce(v string, trial bool) startResult {
	if l.alone {
		os.Remove(l.P.StartedFile()) // no other GUI can be writing it
	}
	startedAt := time.Now()
	args := []string{"-P", "-m", "kerncount.cli", "gui"}
	args = append(args, l.GuiArgs...)
	if l.browserOpened && l.port > 0 {
		args = append(args, "--no-browser", "--port", strconv.Itoa(l.port))
	}
	cmd := exec.Command(pythonIn(l.P.VersionDir(v)), args...)
	cmd.Dir = l.ExeDir
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, l.Out, l.Out
	cmd.Env = l.guiEnv()
	start := cmd.Start
	if l.startCmd != nil {
		start = func() error { return l.startCmd(cmd) }
	}
	if err := start(); err != nil {
		return startResult{reason: err.Error(), err: err, blocked: blockedByPolicy(err)}
	}
	l.logEvent("start", fmt.Sprintf("%s pid=%d", v, cmd.Process.Pid))
	done := make(chan int, 1)
	go func() {
		err := cmd.Wait()
		code := 0
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else if err != nil {
			code = 1
		}
		done <- code
	}()

	deadline := time.Now().Add(l.HealthTimeout)
	port := 0
	for {
		select {
		case code := <-done:
			if l.interrupted.Load() {
				return startResult{interrupted: true, code: code}
			}
			if code == exitRestart {
				return startResult{exited: true, code: code, reason: "it asked for a restart before it was up"}
			}
			return startResult{exited: true, code: code, reason: fmt.Sprintf("it stopped with exit code %d", code)}
		case <-time.After(l.HealthPoll):
		}
		if p, ok := l.healthySince(v, startedAt); ok {
			port = p
			break
		}
		if time.Now().After(deadline) {
			cmd.Process.Kill()
			code := <-done
			if l.interrupted.Load() {
				return startResult{interrupted: true, code: code}
			}
			return startResult{code: code,
				reason: fmt.Sprintf("it did not answer within %d s", int(l.HealthTimeout.Seconds()))}
		}
	}

	l.logEvent("healthy", fmt.Sprintf("%s port=%d", v, port))
	l.port, l.browserOpened, l.rolledBack = port, true, ""
	var wg sync.WaitGroup
	if l.alone {
		wg.Add(1)
		go func() { defer wg.Done(); l.afterHealthy(v, trial) }()
	}
	code := <-done
	wg.Wait()
	if l.interrupted.Load() && code != exitRestart {
		return startResult{healthy: true, interrupted: true, code: code}
	}
	return startResult{healthy: true, code: code}
}

func (l *Launcher) guiEnv() []string {
	return pyEnv(map[string]string{
		"KERNCOUNT_LAUNCHER":    launcherProtocol,
		"KERNCOUNT_HOME":        l.P.Home,
		"KERNCOUNT_ENVS":        l.P.Envs,
		"KERNCOUNT_UV":          l.uv,
		"KERNCOUNT_MODELS":      l.P.ModelsDir(),
		"PYTHONIOENCODING":      "utf-8",
		"KERNCOUNT_ROLLED_BACK": l.rolledBack, // "" removes an inherited value
	})
}

// healthy: started.json names version v and /api/health answers 200 {"ok": true, "version": v}.
func (l *Launcher) healthy(v string) (int, bool) { return l.healthySince(v, time.Time{}) }

// healthySince: also require started.json to be written after since (another window's GUI may have written an
// older one; 2 s of slack for coarse file-system timestamps).
func (l *Launcher) healthySince(v string, since time.Time) (int, bool) {
	fi, err := os.Stat(l.P.StartedFile())
	if err != nil || fi.ModTime().Before(since.Add(-2*time.Second)) {
		return 0, false
	}
	b, err := os.ReadFile(l.P.StartedFile())
	if err != nil {
		return 0, false
	}
	var s struct {
		Version string `json:"version"`
		Port    int    `json:"port"`
	}
	if json.Unmarshal(b, &s) != nil || s.Version != v || s.Port <= 0 || s.Port > 65535 {
		return 0, false
	}
	client := &http.Client{Timeout: 2 * time.Second}
	resp, err := client.Get(fmt.Sprintf("http://127.0.0.1:%d/api/health", s.Port))
	if err != nil {
		return 0, false
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return 0, false
	}
	var h struct {
		OK      bool   `json:"ok"`
		Version string `json:"version"`
	}
	if json.NewDecoder(io.LimitReader(resp.Body, 1<<16)).Decode(&h) != nil || !h.OK || h.Version != v {
		return 0, false
	}
	return s.Port, true
}

// afterHealthy: the new version passed its health check. Delete the old version and the v0.4.x installation,
// then prune uv's cache. Runs while the GUI is in use; anything that cannot be deleted yet stays recorded and is
// retried at the next start.
func (l *Launcher) afterHealthy(v string, trial bool) {
	st, _, _ := l.P.readState()
	deleted := false
	if trial && st.Old != "" && st.Current == v {
		old := st.Old
		if err := trashDir(l.P.VersionDir(old)); err != nil {
			l.logEvent("cleanup-deferred", err.Error())
		} else {
			deleted = true
			trashDir(l.P.DownloadsDir(old))
			l.P.updateState(func(s *State) {
				if s.Old == old {
					s.Old = ""
				}
			})
			l.logEvent("old-deleted", old)
		}
	}
	if st.Legacy != "" || l.P.detectLegacy() != "" {
		if l.deleteLegacy() {
			deleted = true
			l.P.updateState(func(s *State) { s.Legacy = "" })
		}
	}
	if deleted && l.uv != "" {
		cmd := exec.Command(l.uv, "cache", "prune")
		cmd.Env = l.uvEnv()
		if out, err := cmd.CombinedOutput(); err != nil {
			l.logEvent("cache-prune-failed", firstLine(string(out)))
		} else {
			l.logEvent("cache-pruned", "")
		}
	}
}

// watchSignals: Ctrl-C / closing the Terminal reach the GUI too. Remember it, so a GUI stopped by the user is never
// mistaken for a failed start (no rollback, no repair).
func (l *Launcher) watchSignals() func() {
	ch := make(chan os.Signal, 2)
	signal.Notify(ch, os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	stop := make(chan struct{})
	go func() {
		for {
			select {
			case <-ch:
				l.interrupted.Store(true)
			case <-stop:
				return
			}
		}
	}()
	return func() { signal.Stop(ch); close(stop) }
}
