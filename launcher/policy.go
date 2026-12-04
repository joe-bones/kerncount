package main

import (
	"errors"
	"fmt"
	"strings"
	"syscall"
)

// Windows application-control errors (prior-art gap 2). Starting the venv's python.exe (or uv.exe) fails with one
// of these when Smart App Control / WDAC or AppLocker / Software Restriction Policies block unsigned executables in
// %LOCALAPPDATA%. Reinstalling does not help, so the launcher must not repair or roll back: it stops with one
// message for IT naming the paths to allow.
//
// The check is portable (syscall.Errno exists on every OS): on macOS/Linux errno values are small (< 200), so these
// numbers never match there, and the classification can be unit-tested anywhere.
const (
	errSystemIntegrityPolicyViolation syscall.Errno = 4551 // ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION (SAC/WDAC)
	errAccessDisabledByPolicy         syscall.Errno = 1260 // ERROR_ACCESS_DISABLED_BY_POLICY (AppLocker/SRP)
)

// blockedByPolicy: err (anywhere in its chain, e.g. *os.PathError from exec.Cmd.Start) is a Windows
// application-control refusal.
func blockedByPolicy(err error) bool {
	var en syscall.Errno
	if !errors.As(err, &en) {
		return false
	}
	return en == errSystemIntegrityPolicyViolation || en == errAccessDisabledByPolicy
}

// policyBlockedMessage: the one message for IT. Names the folders and executables to allow.
func (l *Launcher) policyBlockedMessage(v string) string {
	var b strings.Builder
	b.WriteString("Windows blocked kerncount's Python from starting (an application-control policy: Smart App Control,\n")
	b.WriteString("WDAC, AppLocker or Software Restriction Policies). Reinstalling does not help, so nothing was changed.\n")
	b.WriteString("Please ask IT to allow these programs (publisher: unsigned; they are installed per user):\n")
	if v != "" {
		fmt.Fprintf(&b, "  - %s\n", pythonIn(l.P.VersionDir(v)))
	}
	fmt.Fprintf(&b, "  - everything under %s (one folder per kerncount version, each with Scripts\\python.exe)\n", l.P.Envs)
	fmt.Fprintf(&b, "  - everything under %s (the Python those versions run on)\n", l.P.PythonInstallDir())
	fmt.Fprintf(&b, "  - %s (the installer, uv)\n", l.P.UV())
	b.WriteString("Then start kerncount again.")
	return b.String()
}

// failBlocked: stop because of an application-control policy. Logged once (event blocked-by-policy), no repair,
// no rollback: the installed files are fine, and state.json is left as it is for the next start.
func (l *Launcher) failBlocked(v string, err error) int {
	msg := l.policyBlockedMessage(v)
	l.logEvent("blocked-by-policy", fmt.Sprintf("%s: %v", v, err))
	l.printf("\n%s\n", msg)
	l.printf("Details: %s\n", l.P.LogFile())
	return 1
}

// failInstall: an install/repair error, unless it was an application-control refusal (then the IT message).
func (l *Launcher) failInstall(v, prefix string, err error) int {
	if blockedByPolicy(err) {
		return l.failBlocked(v, err)
	}
	return l.fail(prefix + err.Error() + installHint)
}
