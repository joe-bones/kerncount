package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"time"
)

const stateSchema = "kerncount.state/1"

// State is state.json (spec "Contracts"). The launcher writes Current, Old and Legacy; the GUI writes Pending (the
// launcher only clears it when it switches). Unknown fields written by a newer GUI are kept as they are.
type State struct {
	Current string
	Pending string
	Old     string
	Legacy  string
	extra   map[string]json.RawMessage
}

var stateLockTimeout = 30 * time.Second

var knownStateKeys = map[string]bool{"schema": true, "current": true, "pending": true, "old": true, "legacy": true}

// parseState is strict: any doubt (not JSON, wrong schema, a version that is not X.Y.Z, wrong types) means the file
// is not trusted at all and the reader falls back to state.json.bak, then to reconstruction.
func parseState(b []byte) (State, error) {
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(b, &raw); err != nil {
		return State{}, fmt.Errorf("not JSON: %w", err)
	}
	if raw == nil {
		return State{}, fmt.Errorf("not a JSON object")
	}
	var schema string
	if err := json.Unmarshal(raw["schema"], &schema); err != nil || schema != stateSchema {
		return State{}, fmt.Errorf("schema is not %s", stateSchema)
	}
	str := func(key string, version bool) (string, error) {
		v, ok := raw[key]
		if !ok || bytes.Equal(bytes.TrimSpace(v), []byte("null")) {
			return "", nil
		}
		var s string
		if err := json.Unmarshal(v, &s); err != nil {
			return "", fmt.Errorf("%s is not a string", key)
		}
		if version && !validVersion(s) {
			return "", fmt.Errorf("%s=%q is not an X.Y.Z version", key, s)
		}
		return s, nil
	}
	var s State
	var err error
	if s.Current, err = str("current", true); err != nil {
		return State{}, err
	}
	if s.Pending, err = str("pending", true); err != nil {
		return State{}, err
	}
	if s.Old, err = str("old", true); err != nil {
		return State{}, err
	}
	if s.Legacy, err = str("legacy", false); err != nil {
		return State{}, err
	}
	for k, v := range raw {
		if !knownStateKeys[k] {
			if s.extra == nil {
				s.extra = map[string]json.RawMessage{}
			}
			s.extra[k] = v
		}
	}
	return s, nil
}

func (s State) marshal() []byte {
	m := map[string]any{"schema": stateSchema}
	for k, v := range s.extra {
		m[k] = v
	}
	opt := func(v string) any {
		if v == "" {
			return nil
		}
		return v
	}
	m["current"], m["pending"], m["old"], m["legacy"] = opt(s.Current), opt(s.Pending), opt(s.Old), opt(s.Legacy)
	b, _ := json.MarshalIndent(m, "", "  ")
	return append(b, '\n')
}

// readState reads state.json, falling back to state.json.bak, then to the version folders (D3). source says which
// one was used: "state.json", "state.json.bak", "reconstructed" (problems lists why the files were rejected).
func (p Paths) readState() (s State, source string, problems []string) {
	for _, name := range []string{p.StateFile(), p.StateFile() + ".bak"} {
		b, err := os.ReadFile(name)
		if err != nil {
			if !os.IsNotExist(err) {
				problems = append(problems, fmt.Sprintf("%s: %v", name, err))
			}
			continue
		}
		st, err := parseState(b)
		if err != nil {
			problems = append(problems, fmt.Sprintf("%s: %v", name, err))
			continue
		}
		if name == p.StateFile() {
			return st, "state.json", problems
		}
		// .bak is one write behind (right after a first install it still says current: null). Its current must
		// name an installed version, or the start-up clean-up would delete the installed one as "unused" and
		// reinstall it: without a usable current, take it from the version folders, as reconstruction does.
		if st.Current == "" || !p.isReady(st.Current) {
			if v := p.highestReady(); v != "" {
				problems = append(problems, fmt.Sprintf("%s: current %q is not installed; using %s", name, st.Current, v))
				st.Current = v
			}
		}
		return st, "state.json.bak", problems
	}
	return State{Current: p.highestReady()}, "reconstructed", problems
}

// writeState: the contract's write sequence. The caller holds the state lock.
// The existing file is copied to state.json.bak only when it is itself valid, so a damaged state.json never
// overwrites the last good backup.
func (p Paths) writeState(s State) error {
	if err := os.MkdirAll(p.Home, 0o755); err != nil {
		return err
	}
	if b, err := os.ReadFile(p.StateFile()); err == nil {
		if _, perr := parseState(b); perr == nil {
			if err := atomicWrite(p.StateFile()+".bak", p.StateFile()+".bak.tmp", b); err != nil {
				return fmt.Errorf("backing up state.json: %w", err)
			}
		}
	}
	return atomicWrite(p.StateFile(), p.StateFile()+".tmp", s.marshal())
}

// updateState: lock, re-read (so the GUI's pending is never lost), apply fn, write if fn changed anything.
func (p Paths) updateState(fn func(s *State)) (State, error) {
	lk, err := acquireLock(p.StateLock(), stateLockTimeout, nil)
	if err != nil {
		return State{}, err
	}
	defer lk.release()
	return p.updateStateLocked(fn)
}

// updateStateLocked: updateState for a caller that already holds the state lock (flock is per open file, so this
// process taking it a second time would wait for itself).
func (p Paths) updateStateLocked(fn func(s *State)) (State, error) {
	s, source, _ := p.readState()
	before := s.marshal()
	fn(&s)
	if source != "state.json" || !bytes.Equal(before, s.marshal()) {
		if err := p.writeState(s); err != nil {
			return s, err
		}
	}
	return s, nil
}

// readyVersions: X.Y.Z folders in Envs that hold a valid READY.json.
func (p Paths) readyVersions() []string {
	entries, err := os.ReadDir(p.Envs)
	if err != nil {
		return nil
	}
	var out []string
	for _, e := range entries {
		if e.IsDir() && validVersion(e.Name()) && p.isReady(e.Name()) {
			out = append(out, e.Name())
		}
	}
	return out
}

func (p Paths) highestReady() string {
	best := ""
	for _, v := range p.readyVersions() {
		if best == "" || compareVersions(v, best) > 0 {
			best = v
		}
	}
	return best
}
