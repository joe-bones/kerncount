package main

import (
	"fmt"
	"os"
	"path/filepath"
	"time"
)

// Cross-process file locks, shared with the Python side (contract: "under the file lock <home>/state.lock").
//
// Mechanism (the Python side must use the same one): an exclusive OS lock on the lock file itself, released by
// the OS when the process dies, so a crash never leaves a stale lock.
//   - Mac/Linux: flock(fd, LOCK_EX)                   Python: fcntl.flock(f, fcntl.LOCK_EX)
//   - Windows:   LockFileEx, exclusive, byte 0, len 1  Python: msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
//     at offset 0
//
// The file's content is irrelevant (never deleted, never read).
type fileLock struct {
	f    *os.File
	path string
}

var lockPoll = 50 * time.Millisecond

// tryLock: take the lock without waiting. ok=false means another holder has it.
func tryLock(path string) (*fileLock, bool, error) {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return nil, false, err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o644)
	if err != nil {
		return nil, false, err
	}
	ok, err := lockFileNB(f)
	if err != nil || !ok {
		f.Close()
		return nil, false, err
	}
	return &fileLock{f: f, path: path}, true, nil
}

// acquireLock waits up to timeout. onWait (optional) is called once if the lock is busy.
func acquireLock(path string, timeout time.Duration, onWait func()) (*fileLock, error) {
	deadline := time.Now().Add(timeout)
	waited := false
	for {
		l, ok, err := tryLock(path)
		if err != nil {
			return nil, err
		}
		if ok {
			return l, nil
		}
		if !waited && onWait != nil {
			onWait()
		}
		waited = true
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("%s is held by another kerncount process (waited %s)", path, timeout)
		}
		time.Sleep(lockPoll)
	}
}

func (l *fileLock) release() {
	if l == nil || l.f == nil {
		return
	}
	unlockFile(l.f)
	l.f.Close()
	l.f = nil
}
