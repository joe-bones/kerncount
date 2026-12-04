package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Windows: antivirus and the search indexer hold freshly written files for a moment, so renames and deletes are
// retried with backoff (spec section 7: 5 x 200 ms). Harmless elsewhere.
var retryAttempts = 5
var retryDelay = 200 * time.Millisecond

func retry(op func() error) error {
	var err error
	for i := 0; i < retryAttempts; i++ {
		if err = op(); err == nil {
			return nil
		}
		if i < retryAttempts-1 {
			time.Sleep(retryDelay)
		}
	}
	return err
}

func renameRetry(from, to string) error { return retry(func() error { return os.Rename(from, to) }) }

func removeRetry(p string) error {
	return retry(func() error {
		err := os.Remove(p)
		if os.IsNotExist(err) {
			return nil
		}
		return err
	})
}

// atomicWrite: write tmp, fsync, rename over path (retrying). A reader never sees a half-written file.
func atomicWrite(path, tmp string, data []byte) error {
	f, err := os.OpenFile(tmp, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	if _, err := f.Write(data); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	if err := f.Sync(); err != nil {
		f.Close()
		os.Remove(tmp)
		return err
	}
	if err := f.Close(); err != nil {
		os.Remove(tmp)
		return err
	}
	if err := renameRetry(tmp, path); err != nil {
		os.Remove(tmp)
		return err
	}
	return nil
}

const trashPrefix = ".deleting-"

// trashDir removes a folder safely: first rename it to a .deleting-* sibling, then delete that.
//   - On Windows a folder with an open file in it (a running Python's DLLs) cannot be renamed, so a folder in use
//     is left complete instead of half-deleted; the error says so and the caller defers.
//   - A deletion interrupted half way leaves only a .deleting-* folder, never a damaged version folder;
//     cleanTrash finishes it at the next start.
//
// A missing folder is not an error.
func trashDir(dir string) error {
	dst, err := moveToTrash(dir)
	if err != nil || dst == "" {
		return err
	}
	os.RemoveAll(dst) // leftovers (locked files) are retried by cleanTrash
	return nil
}

// moveToTrash: the quick first half of trashDir (the rename). Returns the .deleting-* path ("" if dir is missing).
func moveToTrash(dir string) (string, error) {
	if _, err := os.Lstat(dir); os.IsNotExist(err) {
		return "", nil
	}
	dst := filepath.Join(filepath.Dir(dir), fmt.Sprintf("%s%s-%d", trashPrefix, filepath.Base(dir), time.Now().UnixNano()))
	if err := renameRetry(dir, dst); err != nil {
		return "", fmt.Errorf("%s is in use (%w)", dir, err)
	}
	return dst, nil
}

// cleanTrash: finish deletions interrupted earlier.
func cleanTrash(parents ...string) {
	for _, parent := range parents {
		entries, err := os.ReadDir(parent)
		if err != nil {
			continue
		}
		for _, e := range entries {
			if strings.HasPrefix(e.Name(), trashPrefix) {
				os.RemoveAll(filepath.Join(parent, e.Name()))
			}
		}
	}
}

func copyFile(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	return writeStream(in, dst, 0o644)
}

// writeStream: write r to dst via dst.part + rename, so dst is either complete or absent.
func writeStream(r io.Reader, dst string, mode os.FileMode) error {
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	part := dst + ".part"
	w, err := os.OpenFile(part, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, mode)
	if err != nil {
		return err
	}
	if _, err := io.Copy(w, r); err != nil {
		w.Close()
		os.Remove(part)
		return err
	}
	if err := w.Close(); err != nil {
		os.Remove(part)
		return err
	}
	if err := renameRetry(part, dst); err != nil {
		os.Remove(part)
		return err
	}
	return nil
}
