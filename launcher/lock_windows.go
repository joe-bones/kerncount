//go:build windows

package main

import (
	"os"
	"syscall"
	"unsafe"
)

var (
	modkernel32      = syscall.NewLazyDLL("kernel32.dll")
	procLockFileEx   = modkernel32.NewProc("LockFileEx")
	procUnlockFileEx = modkernel32.NewProc("UnlockFileEx")
)

const (
	lockfileFailImmediately = 0x1
	lockfileExclusiveLock   = 0x2
	errorLockViolation      = syscall.Errno(33)
	errorIOPending          = syscall.Errno(997)
)

// lockFileNB: exclusive lock on byte 0 (length 1), the same range msvcrt.locking(fd, LK_LOCK, 1) locks at offset 0.
func lockFileNB(f *os.File) (bool, error) {
	ol := new(syscall.Overlapped) // offset 0
	r1, _, e := procLockFileEx.Call(f.Fd(), lockfileExclusiveLock|lockfileFailImmediately, 0, 1, 0,
		uintptr(unsafe.Pointer(ol)))
	if r1 != 0 {
		return true, nil
	}
	if e == errorLockViolation || e == errorIOPending {
		return false, nil
	}
	return false, e
}

func unlockFile(f *os.File) {
	ol := new(syscall.Overlapped)
	procUnlockFileEx.Call(f.Fd(), 0, 1, 0, uintptr(unsafe.Pointer(ol)))
}
