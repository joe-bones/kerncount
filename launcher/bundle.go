package main

import (
	"bytes"
	"crypto/sha256"
	"embed"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// The release bundle embedded at build time by build.sh: latest.json + the kerncount wheel + the three platform
// locks. bundle/ holds only a README in git; a launcher built without build.sh has no bundle and says so.
//
//go:embed all:bundle
var embeddedFiles embed.FS

func defaultBundle() fs.FS {
	sub, err := fs.Sub(embeddedFiles, "bundle")
	if err != nil {
		panic(err)
	}
	return sub
}

const releaseSchema = "kerncount.release/1"

// Release is latest.json (spec "Contracts"); unknown fields are ignored.
type Release struct {
	Schema  string           `json:"schema"`
	Version string           `json:"version"`
	Tag     string           `json:"tag"`
	Python  string           `json:"python"`
	Files   map[string]Asset `json:"files"`
}

// Asset: one file of a release. Size (bytes) is optional for manifests written before it existed: without it a
// download is still capped at maxAssetBytes (= kerncount.update.net.MAX_ASSET_BYTES).
type Asset struct {
	Name   string `json:"name"`
	Sha256 string `json:"sha256"`
	Size   *int64 `json:"size,omitempty"`
}

// Download limits (prior-art gap 5, "endless data"): a broken proxy or bad mirror must not fill the disk.
const (
	maxManifestBytes = 1 << 20   // latest.json itself (= kerncount.update.net.MAX_LATEST_BYTES)
	maxAssetBytes    = 1 << 30   // a release file whose latest.json has no size
	maxSafeSize      = 1<<53 - 1 // largest size accepted in latest.json (JSON-safe integer, both sides)
	maxUVBytes       = 128 << 20 // the pinned uv archive (~20 MB)
)

// limit: the most bytes a download of a may read.
func (a Asset) limit() int64 {
	if a.Size != nil {
		return *a.Size
	}
	return maxAssetBytes
}

// Release base URL; assets are <base>/download/<tag>/<name>, the newest release's latest.json is
// <base>/latest/download/latest.json. KERNCOUNT_UPDATE_URL replaces the base (test builds; the launcher prints a
// visible warning when it is set). Identical in kerncount.update.release (tests/fixtures/update-contract/urls.json).
const defaultReleaseBase = "https://github.com/joe-bones/kerncount/releases"

const updateURLEnv = "KERNCOUNT_UPDATE_URL"

func overrideBase() string { return strings.TrimRight(strings.TrimSpace(os.Getenv(updateURLEnv)), "/") }

func releaseBase() string {
	if u := overrideBase(); u != "" {
		return u
	}
	return defaultReleaseBase
}

func assetURL(tag, name string) string { return releaseBase() + "/download/" + tag + "/" + name }

// latestURL: what the GUI's update check reads (the launcher itself only fetches a given version's files).
func latestURL() string { return releaseBase() + "/latest/download/latest.json" }

var (
	plainNameRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}$`)
	pythonRE    = regexp.MustCompile(`^3\.[0-9]{1,3}(\.[0-9]{1,3})?$`)
	sha256RE    = regexp.MustCompile(`^[0-9a-fA-F]{64}$`)
	tagRE       = regexp.MustCompile(`^v([0-9.]+)(-rc[0-9]{1,4})?$`)
)

// plainName: safe as a local file name and a URL segment on every OS (= kerncount.update.release.is_plain_name).
func plainName(n string) bool {
	if !plainNameRE.MatchString(n) || strings.Contains(n, "..") || strings.HasSuffix(n, ".") {
		return false
	}
	stem := strings.ToUpper(strings.SplitN(n, ".", 2)[0])
	switch stem {
	case "CON", "PRN", "AUX", "NUL":
		return false
	}
	if len(stem) == 4 && (strings.HasPrefix(stem, "COM") || strings.HasPrefix(stem, "LPT")) && stem[3] >= '0' && stem[3] <= '9' {
		return false
	}
	return true
}

func parseRelease(b []byte) (*Release, error) {
	// files is decoded per entry below, so an unknown kind of asset is ignored whatever its fields hold
	var raw struct {
		Release
		Files map[string]json.RawMessage `json:"files"`
	}
	if err := json.Unmarshal(b, &raw); err != nil {
		return nil, fmt.Errorf("latest.json is not valid JSON: %w", err)
	}
	r := raw.Release
	if r.Schema != releaseSchema {
		return nil, fmt.Errorf("latest.json schema %q is not %s", r.Schema, releaseSchema)
	}
	if !validVersion(r.Version) {
		return nil, fmt.Errorf("latest.json version %q is not X.Y.Z", r.Version)
	}
	// the same checks as kerncount.update.release.parse_release for everything the launcher uses
	// (tests/fixtures/update-contract/release.json)
	// the git tag: v<version>, or v<version>-rcN for a release candidate (its assets live under that tag)
	if m := tagRE.FindStringSubmatch(r.Tag); m == nil || m[1] != r.Version {
		return nil, fmt.Errorf("latest.json tag %q does not match version %s", r.Tag, r.Version)
	}
	if !pythonRE.MatchString(r.Python) {
		return nil, fmt.Errorf("latest.json python %q is not a version like 3.12.8", r.Python)
	}
	files := map[string]Asset{}
	seen := map[string]bool{}
	for k, ra := range raw.Files {
		if k != "wheel" && !strings.HasPrefix(k, "lock-") {
			continue // unknown kinds of assets are ignored
		}
		var a Asset
		if err := json.Unmarshal(ra, &a); err != nil {
			return nil, fmt.Errorf("latest.json files.%s is not a name + sha256 (+ size in bytes): %w", k, err)
		}
		if !plainName(a.Name) {
			return nil, fmt.Errorf("latest.json file name %q (%s) is not a plain file name", a.Name, k)
		}
		if !sha256RE.MatchString(a.Sha256) {
			return nil, fmt.Errorf("latest.json sha256 of %s is not a SHA-256 hex digest", a.Name)
		}
		if a.Size != nil && (*a.Size < 0 || *a.Size > maxSafeSize) {
			return nil, fmt.Errorf("latest.json size of %s is not a byte count", a.Name)
		}
		lower := strings.ToLower(a.Name)
		if seen[lower] || lower == "latest.json" {
			return nil, fmt.Errorf("latest.json: file names must be distinct and not latest.json (%s)", a.Name)
		}
		seen[lower] = true
		if strings.HasPrefix(k, "lock-") && !strings.HasSuffix(a.Name, ".txt") {
			return nil, fmt.Errorf("latest.json: %s %q is not a .txt lock file", k, a.Name)
		}
		a.Sha256 = strings.ToLower(a.Sha256)
		files[k] = a
	}
	w, ok := files["wheel"]
	if !ok {
		return nil, fmt.Errorf("latest.json has no wheel")
	}
	if !strings.HasPrefix(w.Name, "kerncount-"+r.Version+"-") || !strings.HasSuffix(w.Name, ".whl") {
		return nil, fmt.Errorf("latest.json wheel %q does not belong to kerncount %s", w.Name, r.Version)
	}
	r.Files = files
	return &r, nil
}

func sha256File(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// sizeMatches: path has a's declared size (true when latest.json declares none).
func sizeMatches(path string, a Asset) bool {
	if a.Size == nil {
		return true
	}
	fi, err := os.Stat(path)
	return err == nil && fi.Size() == *a.Size
}

func fileMatches(path, sha string) bool {
	got, err := sha256File(path)
	return err == nil && strings.EqualFold(got, sha)
}

// embeddedRelease: the release this launcher carries (nil + error if it was built without a bundle).
func (l *Launcher) embeddedRelease() (*Release, []byte, error) {
	b, err := fs.ReadFile(l.Bundle, "latest.json")
	if err != nil {
		return nil, nil, fmt.Errorf("this launcher was built without a kerncount release bundle (run launcher/build.sh)")
	}
	r, err := parseRelease(b)
	if err != nil {
		return nil, nil, fmt.Errorf("the launcher's embedded release is damaged: %w", err)
	}
	return r, b, nil
}

// ensureRelease: a valid <home>/downloads/<v>/latest.json for version v, from (1) that folder, (2) the embedded
// bundle if it is the same version, (3) the GitHub release v<v>.
func (l *Launcher) ensureRelease(v string) (*Release, error) {
	dir := l.P.DownloadsDir(v)
	path := filepath.Join(dir, "latest.json")
	if b, err := os.ReadFile(path); err == nil {
		if r, err := parseRelease(b); err == nil && r.Version == v {
			return r, nil
		}
		l.logEvent("downloads-invalid", path)
	}
	if r, b, err := l.embeddedRelease(); err == nil && r.Version == v {
		if err := writeStream(bytes.NewReader(b), path, 0o644); err != nil {
			return nil, err
		}
		return r, nil
	}
	url := assetURL("v"+v, "latest.json")
	l.printf("Downloading the release description of kerncount %s...\n", v)
	if err := l.download(url, path, maxManifestBytes); err != nil {
		return nil, fmt.Errorf("could not download %s: %w", url, err)
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	r, err := parseRelease(b)
	if err != nil {
		os.Remove(path)
		return nil, err
	}
	if r.Version != v {
		os.Remove(path)
		return nil, fmt.Errorf("release v%s describes version %s", v, r.Version)
	}
	return r, nil
}

// ensureAsset: <home>/downloads/<v>/<name> with the SHA-256 from latest.json, from (1) that folder, (2) the
// embedded bundle, (3) the GitHub release. Returns its path.
func (l *Launcher) ensureAsset(r *Release, key string) (string, error) {
	a, ok := r.Files[key]
	if !ok {
		return "", fmt.Errorf("release %s has no %s", r.Version, key)
	}
	dst := filepath.Join(l.P.DownloadsDir(r.Version), a.Name)
	if sizeMatches(dst, a) && fileMatches(dst, a.Sha256) {
		return dst, nil
	}
	if exists(dst) {
		l.logEvent("checksum-mismatch", dst)
		os.Remove(dst)
	}
	if f, err := l.Bundle.Open(a.Name); err == nil {
		err = writeStream(f, dst, 0o644)
		f.Close()
		if err == nil && fileMatches(dst, a.Sha256) {
			return dst, nil
		}
		os.Remove(dst)
	}
	url := assetURL(r.Tag, a.Name)
	l.printf("Downloading %s...\n", a.Name)
	if err := l.download(url, dst, a.limit()); err != nil {
		return "", fmt.Errorf("could not download %s: %w", url, err)
	}
	if !sizeMatches(dst, a) {
		os.Remove(dst)
		return "", fmt.Errorf("download damaged (size is not the %d bytes latest.json says): %s", *a.Size, a.Name)
	}
	if !fileMatches(dst, a.Sha256) {
		os.Remove(dst)
		return "", fmt.Errorf("download damaged (checksum mismatch): %s", a.Name)
	}
	return dst, nil
}

var (
	allowedHosts    = map[string]bool{"github.com": true, "api.github.com": true}
	allowedSuffixes = []string{".githubusercontent.com"}
	loopbackHosts   = map[string]bool{"127.0.0.1": true, "localhost": true, "::1": true}
)

// urlAllowed: the request and redirect policy (= kerncount.update.net.url_allowed): HTTPS to GitHub, or the
// KERNCOUNT_UPDATE_URL origin (HTTPS, or plain HTTP on a loopback address only).
func urlAllowed(raw, override string) bool {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" {
		return false
	}
	scheme, host := strings.ToLower(u.Scheme), strings.ToLower(u.Hostname())
	if override != "" {
		if o, err := url.Parse(override); err == nil {
			same := scheme == strings.ToLower(o.Scheme) && host == strings.ToLower(o.Hostname()) && u.Port() == o.Port()
			if same && (scheme == "https" || (scheme == "http" && loopbackHosts[host])) {
				return true
			}
		}
	}
	if scheme != "https" {
		return false
	}
	if allowedHosts[host] {
		return true
	}
	for _, s := range allowedSuffixes {
		if strings.HasSuffix(host, s) {
			return true
		}
	}
	return false
}
