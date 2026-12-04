package main

import (
	"os"
	"path/filepath"
	"regexp"
	"testing"
)

// The locks are produced (scripts/lock.sh in CI) and tested with the same uv the launcher installs them with.
func TestCIUsesThePinnedUV(t *testing.T) {
	re := regexp.MustCompile(`(?m)^\s*UV_VERSION:\s*"([^"]+)"`)
	// every workflow that sets up uv, not a fixed list (a new workflow must not drift)
	files, err := filepath.Glob(filepath.Join("..", ".github", "workflows", "*.yml"))
	if err != nil || len(files) == 0 {
		t.Fatalf("no workflows found: %v", err)
	}
	for _, path := range files {
		wf := filepath.Base(path)
		b, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if !regexp.MustCompile(`astral-sh/setup-uv@`).Match(b) {
			continue
		}
		m := re.FindSubmatch(b)
		if m == nil {
			t.Fatalf("%s: sets up uv without a UV_VERSION env", wf)
		}
		if string(m[1]) != uvVersion {
			t.Errorf("%s: UV_VERSION %s, launcher pins uv %s", wf, m[1], uvVersion)
		}
		if regexp.MustCompile(`(?m)^\s*version:\s*"`).Match(b) {
			t.Errorf("%s: a setup-uv step has a literal version; use ${{ env.UV_VERSION }}", wf)
		}
	}
}
