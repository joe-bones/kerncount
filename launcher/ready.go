package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
)

const readySchema = "kerncount.ready/1"

// Ready is READY.json, written last into a version folder by `python -m kerncount.update.finalize`. Unknown fields
// are ignored. selftest.stardist: true = StarDist was required and passed; null = not tested (finalize never
// writes false: a required StarDist that fails means no READY.json at all).
type Ready struct {
	Schema       string `json:"schema"`
	Version      string `json:"version"`
	Python       string `json:"python"`
	Platform     string `json:"platform"` // lock key, e.g. macos-arm64
	FilesChecked *int   `json:"files_checked"`
	Selftest     *struct {
		ClassicalCount *int  `json:"classical_count"`
		Stardist       *bool `json:"stardist"`
	} `json:"selftest"`
}

// stardistPassed: StarDist was tested in this version and worked.
func (r *Ready) stardistPassed() bool {
	return r != nil && r.Selftest != nil && r.Selftest.Stardist != nil && *r.Selftest.Stardist
}

func readReady(dir string) (*Ready, error) {
	b, err := os.ReadFile(filepath.Join(dir, "READY.json"))
	if err != nil {
		return nil, err
	}
	var r Ready
	if err := json.Unmarshal(b, &r); err != nil {
		return nil, fmt.Errorf("READY.json is damaged: %w", err)
	}
	if r.Schema != readySchema {
		return nil, fmt.Errorf("READY.json schema %q is not %s", r.Schema, readySchema)
	}
	if r.Version != filepath.Base(dir) {
		return nil, fmt.Errorf("READY.json is for version %q, folder is %s", r.Version, filepath.Base(dir))
	}
	// the same required fields as kerncount.update.state.read_ready (tests/fixtures/update-contract/ready.json);
	// json.Unmarshal already rejected wrong types (a bool or 12.5 for an int, a string for stardist)
	if r.FilesChecked == nil || r.Selftest == nil || r.Selftest.ClassicalCount == nil {
		return nil, fmt.Errorf("READY.json is incomplete")
	}
	return &r, nil
}

// isReady: a version folder counts only with a valid READY.json and its interpreter present.
func (p Paths) isReady(v string) bool {
	if !validVersion(v) {
		return false
	}
	dir := p.VersionDir(v)
	if _, err := readReady(dir); err != nil {
		return false
	}
	return exists(pythonIn(dir))
}
