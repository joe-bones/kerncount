package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Running launchers register in <home>/running/: each holds an exclusive OS lock on its own file for its lifetime
// (released by the OS if it crashes). A launcher that finds another live one is "not alone": it starts the current
// version as is and never switches, rolls back, repairs or deletes anything, because the other window may be
// running the very version folder it would touch.
type instance struct {
	lock *fileLock
	path string
}

func registerInstance(p Paths) (*instance, error) {
	dir := p.RunningDir()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, fmt.Sprintf("%d-%d.lock", os.Getpid(), time.Now().UnixNano()))
	lk, ok, err := tryLock(path)
	if err != nil {
		return nil, err
	}
	if !ok {
		return nil, fmt.Errorf("cannot lock %s", path)
	}
	return &instance{lock: lk, path: path}, nil
}

func (in *instance) release() {
	if in == nil {
		return
	}
	in.lock.release()
	os.Remove(in.path)
}

// staleAfter: a lock file not locked by anyone and older than this belongs to a dead launcher. (A brand-new file
// may be unlocked for a moment between its creation and its lock.)
var staleAfter = time.Minute

// othersRunning: is any other launcher alive?
func (in *instance) othersRunning(p Paths) bool {
	entries, err := os.ReadDir(p.RunningDir())
	if err != nil {
		return false
	}
	for _, e := range entries {
		path := filepath.Join(p.RunningDir(), e.Name())
		if path == in.path || !strings.HasSuffix(e.Name(), ".lock") {
			continue
		}
		lk, ok, err := tryLock(path)
		if err != nil || !ok {
			return true // locked: a live launcher (or unreadable: assume so)
		}
		lk.release()
		if fi, err := os.Stat(path); err == nil && time.Since(fi.ModTime()) > staleAfter {
			os.Remove(path)
		} else if err == nil {
			return true // too new to call stale
		}
	}
	return false
}
