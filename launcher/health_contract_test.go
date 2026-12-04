package main

// The launcher's half of the started.json + /api/health contract (tests/fixtures/update-contract/health.json); the
// GUI's half is tests/test_gui_update.py, which also checks the real GUI's output against the accepted cases.

import (
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
)

func TestContractHealth(t *testing.T) {
	var c struct {
		Cases []struct {
			What, Version string
			Started       *string
			Status        int
			Health        string
			Healthy       bool
		}
	}
	loadContract(t, "health.json", &c)
	if len(c.Cases) == 0 {
		t.Fatal("no cases")
	}
	for _, tc := range c.Cases {
		t.Run(tc.What, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/health" {
					http.NotFound(w, r)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.Status)
				io.WriteString(w, tc.Health)
			}))
			defer srv.Close()
			port := srv.Listener.Addr().(*net.TCPAddr).Port
			home := t.TempDir()
			l := &Launcher{P: Paths{Home: home, Envs: filepath.Join(home, "versions")}}
			if tc.Started != nil {
				body := strings.ReplaceAll(*tc.Started, "PORT", strconv.Itoa(port))
				if err := os.WriteFile(l.P.StartedFile(), []byte(body), 0o644); err != nil {
					t.Fatal(err)
				}
			}
			if _, ok := l.healthy(tc.Version); ok != tc.Healthy {
				t.Errorf("healthy(%s) = %v, want %v", tc.Version, ok, tc.Healthy)
			}
		})
	}
}
