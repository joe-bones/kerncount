package main

import (
	"archive/tar"
	"archive/zip"
	"bytes"
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"time"
)

// Pinned uv (https://github.com/astral-sh/uv/releases/tag/0.13.12). The SHA-256s are the release's own
// <asset>.sha256 files. To bump: change all four constants together.
const uvVersion = "0.13.12"

var uvAssets = map[string]Asset{
	"darwin/arm64":  {Name: "uv-aarch64-apple-darwin.tar.gz", Sha256: "d905e1a64548255c3ed1235fc933e5f7d0d5b7351d2b458c715d47577fe1412c"},
	"darwin/amd64":  {Name: "uv-x86_64-apple-darwin.tar.gz", Sha256: "ed4e96c5b2c69dc1d3f0866ad5e3b659eeb6bd3e0f2dcf60b7c7d8fa39e77e72"},
	"windows/amd64": {Name: "uv-x86_64-pc-windows-msvc.zip", Sha256: "12c4aa5774d2924cbc8b9b7a6b351951f9dfc5d7f11995742ed558434114bd1d"},
}

func uvAssetURL(a Asset) string {
	return "https://github.com/astral-sh/uv/releases/download/" + uvVersion + "/" + a.Name
}

// uvReportedVersion: "uv 0.13.12 (abc 2026-12-01)" -> "0.13.12"; "" if uv does not run.
func uvReportedVersion(uv string) string {
	v, _ := uvVersionOf(uv)
	return v
}

// uvVersionOf: like uvReportedVersion, plus why uv did not run (e.g. blocked by an application-control policy).
func uvVersionOf(uv string) (string, error) {
	out, err := exec.Command(uv, "--version").Output()
	if err != nil {
		return "", err
	}
	f := strings.Fields(string(out))
	if len(f) < 2 {
		return "", fmt.Errorf("uv --version printed %q", strings.TrimSpace(string(out)))
	}
	return f[1], nil
}

// ensureUV: the pinned uv in <home>. Downloaded (and checksum-verified) when missing or another version, e.g. the
// unpinned uv that v0.4.x put in the same place. If that fails, an existing uv (in <home>, next to the launcher,
// or on PATH) is used with a warning, so a proxy problem does not block a working installation.
func (l *Launcher) ensureUV() (string, error) {
	dst := l.P.UV()
	v, verr := uvVersionOf(dst)
	if v == uvVersion {
		return dst, nil
	}
	if blockedByPolicy(verr) {
		// Windows application control refuses uv.exe: downloading it again (every start) would not help
		return "", fmt.Errorf("Windows blocked %s from starting: %w", dst, verr)
	}
	err := l.downloadUV(dst)
	if err == nil && uvReportedVersion(dst) == uvVersion {
		return dst, nil
	}
	if err == nil {
		err = fmt.Errorf("downloaded uv does not run")
	}
	l.logEvent("uv-download-failed", err.Error())
	name := filepath.Base(dst)
	cands := []string{dst, filepath.Join(l.ExeDir, name)}
	if p, lerr := exec.LookPath(name); lerr == nil {
		cands = append(cands, p)
	}
	for _, c := range cands {
		if v := uvReportedVersion(c); v != "" {
			l.printf("WARNING: could not get uv %s (%v); using uv %s from %s\n", uvVersion, err, v, c)
			return c, nil
		}
	}
	a := uvAssets[runtime.GOOS+"/"+runtime.GOARCH]
	return "", fmt.Errorf("could not download uv (%v). Download %s yourself, unpack it, and put %s next to kerncount",
		err, uvAssetURL(a), name)
}

func (l *Launcher) downloadUV(dst string) error {
	a, ok := uvAssets[runtime.GOOS+"/"+runtime.GOARCH]
	if !ok {
		return fmt.Errorf("no pinned uv for %s/%s; install uv yourself (https://docs.astral.sh/uv/)", runtime.GOOS, runtime.GOARCH)
	}
	if err := os.MkdirAll(l.P.Home, 0o755); err != nil {
		return err
	}
	l.printf("Downloading uv %s (one file, ~20 MB)...\n", uvVersion)
	archive := filepath.Join(l.P.Home, a.Name)
	defer os.Remove(archive)
	if err := l.download(uvAssetURL(a), archive, maxUVBytes); err != nil {
		return err
	}
	if !fileMatches(archive, a.Sha256) {
		return fmt.Errorf("uv download damaged (checksum mismatch)")
	}
	data, err := os.ReadFile(archive)
	if err != nil {
		return err
	}
	name := filepath.Base(dst)
	var r io.Reader
	if strings.HasSuffix(a.Name, ".tar.gz") {
		r, err = untarMember(data, name)
	} else {
		r, err = unzipMember(data, name)
	}
	if err != nil {
		return err
	}
	// write next to it, then replace (an old uv.exe may be running: retry)
	return writeStream(r, dst, 0o755)
}

func untarMember(data []byte, name string) (io.Reader, error) {
	gz, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return nil, fmt.Errorf("uv download is not a .tar.gz: %w", err)
	}
	tr := tar.NewReader(gz)
	for {
		h, err := tr.Next()
		if err == io.EOF {
			return nil, fmt.Errorf("%s not found in the uv download", name)
		}
		if err != nil {
			return nil, err
		}
		if filepath.Base(h.Name) == name && h.Typeflag == tar.TypeReg {
			b, err := io.ReadAll(tr)
			return bytes.NewReader(b), err
		}
	}
}

func unzipMember(data []byte, name string) (io.Reader, error) {
	zr, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return nil, fmt.Errorf("uv download is not a zip: %w", err)
	}
	for _, f := range zr.File {
		if filepath.Base(f.Name) == name {
			rc, err := f.Open()
			if err != nil {
				return nil, err
			}
			defer rc.Close()
			b, err := io.ReadAll(rc)
			return bytes.NewReader(b), err
		}
	}
	return nil, fmt.Errorf("%s not found in the uv download", name)
}

// errTooLarge: the server sent (or announced) more bytes than the download may have.
var errTooLarge = errors.New("the download is larger than expected")

// noCache: latest.json requests ask caches to revalidate (a caching proxy must not serve an old release list).
func noCache(url string) bool { return strings.HasSuffix(url, "/latest.json") }

// download: url -> dst (via dst.part), reading at most limit bytes (the size in latest.json, or a cap). Go only
// honours proxy environment variables, so on failure the system's own tools are tried (PowerShell uses the Windows
// proxy settings, curl the usual variables); their result is checked against the limit afterwards.
func (l *Launcher) download(url, dst string, limit int64) error {
	if !urlAllowed(url, overrideBase()) {
		return fmt.Errorf("refusing a non-HTTPS or non-GitHub download: %s", url)
	}
	err := httpGet(url, dst, limit)
	if err == nil {
		return nil
	}
	if strings.Contains(err.Error(), "HTTP 404") || errors.Is(err, errTooLarge) {
		return err
	}
	l.printf("Direct download failed (%v); trying another way...\n", err)
	part := dst + ".part"
	os.Remove(part)
	var dl *exec.Cmd
	if runtime.GOOS == "windows" {
		hdr := ""
		if noCache(url) {
			hdr = " -Headers @{'Cache-Control'='no-cache'}"
		}
		dl = exec.Command("powershell", "-NoProfile", "-Command",
			fmt.Sprintf("[Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest -UseBasicParsing%s -Uri '%s' -OutFile '%s'", hdr, url, part))
	} else {
		args := []string{"-fsSL", "--proto", "=https", "--max-filesize", strconv.FormatInt(limit, 10)}
		if noCache(url) {
			args = append(args, "-H", "Cache-Control: no-cache")
		}
		dl = exec.Command("curl", append(args, "-o", part, url)...)
	}
	dl.Stdout, dl.Stderr = l.Out, l.Out
	if perr := dl.Run(); perr != nil {
		os.Remove(part)
		return err
	}
	if fi, serr := os.Stat(part); serr != nil || fi.Size() > limit {
		os.Remove(part)
		return errTooLarge
	}
	return renameRetry(part, dst)
}

// cappedReader: r, failing with errTooLarge once more than left bytes were read.
type cappedReader struct {
	r    io.Reader
	left int64
}

func (c *cappedReader) Read(p []byte) (int, error) {
	if int64(len(p)) > c.left+1 {
		p = p[:c.left+1] // never read more than one byte past the limit
	}
	n, err := c.r.Read(p)
	c.left -= int64(n)
	if c.left < 0 {
		return 0, errTooLarge
	}
	return n, err
}

var httpTimeout = 10 * time.Minute

func httpGet(url, dst string, limit int64) error {
	client := &http.Client{
		Timeout: httpTimeout,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if !urlAllowed(req.URL.String(), overrideBase()) {
				return fmt.Errorf("redirect to %s refused", req.URL)
			}
			if len(via) > 10 {
				return fmt.Errorf("too many redirects")
			}
			return nil
		},
	}
	req, err := http.NewRequest("GET", url, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", "kerncount-launcher/2")
	if noCache(url) {
		req.Header.Set("Cache-Control", "no-cache")
	}
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	if resp.ContentLength > limit {
		return fmt.Errorf("%w (%d bytes announced, at most %d expected)", errTooLarge, resp.ContentLength, limit)
	}
	return writeStream(&cappedReader{r: resp.Body, left: limit}, dst, 0o644)
}
