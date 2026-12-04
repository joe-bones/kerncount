package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
)

func TestBlockedByPolicyClassification(t *testing.T) {
	pathErr := func(n syscall.Errno) error { return &os.PathError{Op: "fork/exec", Path: `C:\x\python.exe`, Err: n} }
	cases := []struct {
		what string
		err  error
		want bool
	}{
		{"Smart App Control / WDAC (4551)", syscall.Errno(4551), true},
		{"AppLocker / SRP (1260)", syscall.Errno(1260), true},
		{"as exec.Cmd.Start returns it", pathErr(4551), true},
		{"wrapped twice", fmt.Errorf("uv venv failed: %w", fmt.Errorf("start: %w", pathErr(1260))), true},
		{"exec.Error", &exec.Error{Name: "uv.exe", Err: syscall.Errno(1260)}, true},
		{"access denied (5) is not a policy block", pathErr(5), false},
		{"file not found", pathErr(syscall.ENOENT), false},
		{"a plain error mentioning 4551", errors.New("error 4551"), false},
		{"nil", nil, false},
	}
	for _, c := range cases {
		if got := blockedByPolicy(c.err); got != c.want {
			t.Errorf("%s: got %v, want %v", c.what, got, c.want)
		}
	}
}

// blockedLauncher: a launcher whose GUI start is refused by Windows application control.
func blockedLauncher(h *harness, code syscall.Errno) *Launcher {
	l := h.launcher()
	l.startCmd = func(cmd *exec.Cmd) error { return &os.PathError{Op: "fork/exec", Path: cmd.Path, Err: code} }
	return l
}

func TestPolicyBlockedStartDoesNotRepair(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	eq(t, "exit code", blockedLauncher(h, 4551).Run(false), 1)

	eq(t, "no repair", len(h.uvCalls("pip", "sync")), 0)
	eq(t, "no reinstall of uv/python", len(h.uvCalls("venv")), 0)
	if !h.P.isReady("0.5.0") {
		t.Fatal("the blocked version must be left alone")
	}
	eq(t, "current unchanged", h.state().Current, "0.5.0")
	log := h.logText()
	eq(t, "blocked-by-policy logged once", strings.Count(log, "\tblocked-by-policy\t"), 1)
	for _, ev := range []string{"\tstart-failed\t", "\trepair-start\t", "\tgave-up\t"} {
		if strings.Contains(log, ev) {
			t.Fatalf("unexpected %q in update.log:\n%s", ev, log)
		}
	}
	out := h.out.String()
	for _, want := range []string{"ask IT", pythonIn(h.P.VersionDir("0.5.0")), h.P.Envs, h.P.UV(),
		h.P.PythonInstallDir(), h.P.LogFile()} {
		if !strings.Contains(out, want) {
			t.Fatalf("message lacks %q:\n%s", want, out)
		}
	}
	if strings.Contains(out, "Repairing") {
		t.Fatalf("repair announced:\n%s", out)
	}
}

func TestPolicyBlockedTrialDoesNotRollBack(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.installFake("0.5.1", true)
	h.setState(State{Current: "0.5.1", Old: "0.5.0"})
	eq(t, "exit code", blockedLauncher(h, 1260).Run(false), 1)
	st := h.state()
	eq(t, "current", st.Current, "0.5.1")
	eq(t, "old kept: still a trial next time", st.Old, "0.5.0")
	if !h.P.isReady("0.5.1") || !h.P.isReady("0.5.0") {
		t.Fatal("no version folder may be deleted")
	}
	if strings.Contains(h.logText(), "\trollback\t") {
		t.Fatalf("rolled back:\n%s", h.logText())
	}
}

func TestOtherStartErrorStillRepairs(t *testing.T) {
	h := newHarness(t)
	h.installFake("0.5.0", true)
	h.setState(State{Current: "0.5.0"})
	h.gui("0.5.0", "ok:0")
	l := h.launcher()
	n := 0
	l.startCmd = func(cmd *exec.Cmd) error {
		n++
		if n == 1 {
			return &os.PathError{Op: "fork/exec", Path: cmd.Path, Err: syscall.ENOENT}
		}
		return cmd.Start()
	}
	eq(t, "exit code", l.Run(false), 0)
	eq(t, "one repair", len(h.uvCalls("pip", "sync")), 1)
	if strings.Contains(h.logText(), "blocked-by-policy") {
		t.Fatal("a missing python.exe is not a policy block")
	}
}
