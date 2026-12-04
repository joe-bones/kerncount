package main

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
)

// limitServer: serves body at every path; records request headers. chunked = no Content-Length.
func limitServer(t *testing.T, body []byte, chunked bool) (*httptest.Server, func() []http.Header) {
	var mu sync.Mutex
	var seen []http.Header
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		seen = append(seen, r.Header.Clone())
		mu.Unlock()
		if !chunked {
			w.Header().Set("Content-Length", strconv.Itoa(len(body)))
		}
		for i := 0; i < len(body); i += 4096 { // several writes, so an unannounced body is streamed
			w.Write(body[i:min(i+4096, len(body))])
			if f, ok := w.(http.Flusher); ok && chunked {
				f.Flush()
			}
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("KERNCOUNT_UPDATE_URL", srv.URL)
	return srv, func() []http.Header { mu.Lock(); defer mu.Unlock(); return append([]http.Header(nil), seen...) }
}

func TestHTTPGetStopsAtTheLimit(t *testing.T) {
	for _, chunked := range []bool{false, true} {
		srv, _ := limitServer(t, make([]byte, 100_000), chunked)
		dst := filepath.Join(t.TempDir(), "f")
		err := httpGet(srv.URL+"/download/v0.5.0/x.whl", dst, 1000)
		if !errors.Is(err, errTooLarge) {
			t.Fatalf("chunked=%v: err=%v, want errTooLarge", chunked, err)
		}
		if exists(dst) || exists(dst+".part") {
			t.Fatalf("chunked=%v: nothing may be left behind", chunked)
		}
		if err := httpGet(srv.URL+"/download/v0.5.0/x.whl", dst, 100_000); err != nil {
			t.Fatalf("chunked=%v: exact limit refused: %v", chunked, err)
		}
	}
}

func TestEnsureAssetRefusesMoreThanDeclaredSize(t *testing.T) {
	h := newHarness(t)
	_, rel := fakeRelease("0.5.2")
	a := rel.Files["wheel"]
	_, _ = limitServer(t, make([]byte, int(*a.Size)+50_000), true)
	_, err := h.launcher().ensureAsset(rel, "wheel")
	if err == nil || !strings.Contains(err.Error(), "larger than expected") {
		t.Fatalf("err=%v", err)
	}
	if entries, _ := os.ReadDir(h.P.DownloadsDir("0.5.2")); len(entries) != 0 {
		t.Fatalf("left behind: %v", entries)
	}
}

func TestEnsureAssetRefusesWrongSize(t *testing.T) {
	h := newHarness(t)
	_, rel := fakeRelease("0.5.2")
	a := rel.Files["wheel"]
	_, _ = limitServer(t, make([]byte, int(*a.Size)-1), false) // short: the SHA-256 would catch it too
	_, err := h.launcher().ensureAsset(rel, "wheel")
	if err == nil || !strings.Contains(err.Error(), "size") {
		t.Fatalf("err=%v", err)
	}
}

func TestLatestJSONCappedAndNotCached(t *testing.T) {
	h := newHarness(t)
	_, seen := limitServer(t, make([]byte, maxManifestBytes+1), true)
	_, err := h.launcher().ensureRelease("0.5.2") // not embedded: fetched from the release
	if err == nil || !strings.Contains(err.Error(), "larger than expected") {
		t.Fatalf("err=%v", err)
	}
	hs := seen()
	if len(hs) == 0 || hs[0].Get("Cache-Control") != "no-cache" {
		t.Fatalf("latest.json request headers: %v", hs)
	}
}

func TestAssetRequestsMayBeCached(t *testing.T) {
	srv, seen := limitServer(t, []byte("x"), false)
	if err := httpGet(srv.URL+"/download/v0.5.0/kerncount-0.5.0-py3-none-any.whl", filepath.Join(t.TempDir(), "w"), 10); err != nil {
		t.Fatal(err)
	}
	if got := seen()[0].Get("Cache-Control"); got != "" {
		t.Fatalf("Cache-Control on an immutable asset: %q", got)
	}
}

func TestManifestWithoutSizeStillCapped(t *testing.T) {
	if (Asset{Name: "x"}).limit() != maxAssetBytes {
		t.Fatal("an asset without size must use the global cap")
	}
	n := int64(7)
	if (Asset{Name: "x", Size: &n}).limit() != 7 {
		t.Fatal("declared size is the limit")
	}
}
