#!/bin/sh
# Build the one-click launchers (Go >= 1.22, any OS; a universal Mac binary needs lipo, i.e. a Mac):
#   dist/kerncount.exe       Windows, 64-bit
#   dist/kerncount-mac.zip   kerncount.app for Mac (Apple silicon + Intel)
#   sh launcher/build.sh
#
# Each launcher embeds a release bundle (launcher/bundle/): latest.json + the kerncount wheel + the three
# per-platform hashed locks. The first start installs exactly that into a version folder.
#
#   KERNCOUNT_RELEASE_DIR=release/   release build: embed the wheel, locks and latest.json from that folder as they
#                                    are (the files that are published), after checking their SHA-256s.
#   otherwise (development build):   build the wheel from this checkout; take locks/lock-*.txt (issue 02), or, if
#                                    they are missing, generate them with uv (DEV ONLY, loud warning); write
#                                    latest.json with scripts/release_manifest.py, or a minimal one if that fails.
#   PYTHON_VERSION=3.12.16           exact Python for a development bundle (release builds take it from latest.json)
set -eu
cd "$(dirname "$0")/.."
ROOT=$(pwd)
BUNDLE="$ROOT/launcher/bundle"
PLATFORMS="windows-x86_64 macos-arm64 macos-x86_64"
PYTHON_VERSION=${PYTHON_VERSION:-3.12.16}
VERSION=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)

find "$BUNDLE" -mindepth 1 ! -name README.txt -exec rm -rf {} + 2>/dev/null || true
mkdir -p "$BUNDLE" dist

if [ -n "${KERNCOUNT_RELEASE_DIR:-}" ]; then
  echo "release bundle from $KERNCOUNT_RELEASE_DIR"
  cp "$KERNCOUNT_RELEASE_DIR/latest.json" "$BUNDLE/"
  python3 - "$KERNCOUNT_RELEASE_DIR" "$BUNDLE" <<'EOF'
import hashlib, json, shutil, sys
from pathlib import Path
src, dst = Path(sys.argv[1]), Path(sys.argv[2])
rel = json.loads((dst / "latest.json").read_text())
for key in ["wheel", "lock-windows-x86_64", "lock-macos-arm64", "lock-macos-x86_64"]:
    f = rel["files"][key]
    data = (src / f["name"]).read_bytes()
    if hashlib.sha256(data).hexdigest() != f["sha256"]:
        sys.exit(f"{f['name']}: SHA-256 does not match latest.json")
    if "size" in f and len(data) != f["size"]:
        sys.exit(f"{f['name']}: size does not match latest.json")
    shutil.copy2(src / f["name"], dst / f["name"])
print(f"bundle: kerncount {rel['version']}, Python {rel['python']}")
EOF
else
  echo "DEVELOPMENT bundle: kerncount $VERSION (wheel built from this checkout)"
  if command -v uv >/dev/null 2>&1; then
    uv build --wheel --out-dir "$BUNDLE" --quiet
  else
    python3 -m pip wheel --no-deps --no-build-isolation -q -w "$BUNDLE" . 2>/dev/null ||
      python3 -m pip wheel --no-deps -q -w "$BUNDLE" .
  fi
  for p in $PLATFORMS; do
    if [ -f "locks/lock-$p.txt" ]; then
      cp "locks/lock-$p.txt" "$BUNDLE/"
    fi
  done
  missing=""
  for p in $PLATFORMS; do [ -f "$BUNDLE/lock-$p.txt" ] || missing="$missing $p"; done
  if [ -n "$missing" ]; then
    echo "################################################################################"
    echo "WARNING: locks/lock-*.txt missing for:$missing"
    echo "DEV FALLBACK: resolving them now with uv pip compile. Fine for testing, never for a release:"
    echo "commit locks with scripts/lock.sh (issue 02) so every install gets the same libraries."
    echo "################################################################################"
    if ! command -v uv >/dev/null 2>&1; then
      echo "ERROR: uv is needed to generate the missing locks (https://docs.astral.sh/uv/)." >&2
      exit 1
    fi
    for p in $missing; do
      case $p in
        windows-x86_64) triple=x86_64-pc-windows-msvc ;;
        macos-arm64) triple=aarch64-apple-darwin ;;
        macos-x86_64) triple=x86_64-apple-darwin ;;
      esac
      uv pip compile pyproject.toml --quiet --python-version 3.12 --python-platform "$triple" \
        --generate-hashes --output-file "$BUNDLE/lock-$p.txt"
    done
  fi
  if [ -f scripts/release_manifest.py ] &&
     python3 scripts/release_manifest.py build --tag "v$VERSION" --python "$PYTHON_VERSION" --assets "$BUNDLE" \
       >/dev/null 2>&1; then
    rm -f "$BUNDLE/SHA256SUMS"
    echo "latest.json from scripts/release_manifest.py"
  else
    echo "latest.json: minimal development version (scripts/release_manifest.py missing or failed)"
    python3 - "$BUNDLE" "$VERSION" "$PYTHON_VERSION" <<'EOF'
import datetime, hashlib, json, sys
from pathlib import Path
bundle, version, python = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def entry(name):
    data = (bundle / name).read_bytes()
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
wheels = sorted(bundle.glob("kerncount-*.whl"))
if len(wheels) != 1:
    sys.exit(f"expected one wheel in {bundle}, found {len(wheels)}")
files = {"wheel": entry(wheels[0].name)}
for p in ["windows-x86_64", "macos-arm64", "macos-x86_64"]:
    files[f"lock-{p}"] = entry(f"lock-{p}.txt")
rel = {"schema": "kerncount.release/1", "version": version, "tag": f"v{version}",
       "published": datetime.date.today().isoformat(), "results_impact": "may-change-results",
       "results_impact_detail": ["development build"], "notes_md": "Development build.",
       "min_launcher": 2, "python": python, "files": files, "history": []}
(bundle / "latest.json").write_text(json.dumps(rel, indent=2) + "\n")
EOF
  fi
fi
ls -l "$BUNDLE"

cd launcher
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../dist/kerncount.exe .
echo "built dist/kerncount.exe"

# Mac: a minimal .app bundle
APP=../dist/kerncount.app
rm -rf "$APP" ../dist/kerncount-mac.zip
mkdir -p "$APP/Contents/MacOS"
# universal binary (Apple silicon + Intel) when lipo is available (macOS), else Apple silicon only
GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../dist/kerncount-arm64 .
GOOS=darwin GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../dist/kerncount-amd64 .
if command -v lipo >/dev/null 2>&1; then
  lipo -create -output "$APP/Contents/MacOS/kerncount" ../dist/kerncount-arm64 ../dist/kerncount-amd64
else
  echo "WARNING: lipo not found; kerncount.app will run on Apple silicon only (build on a Mac for Intel support)"
  cp ../dist/kerncount-arm64 "$APP/Contents/MacOS/kerncount"
fi
rm -f ../dist/kerncount-arm64 ../dist/kerncount-amd64
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>kerncount</string>
  <key>CFBundleDisplayName</key><string>kerncount</string>
  <key>CFBundleIdentifier</key><string>dev.kerncount.launcher</string>
  <key>CFBundleExecutable</key><string>kerncount</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${VERSION}</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
  <key>LSArchitecturePriority</key><array><string>arm64</string><string>x86_64</string></array>
</dict></plist>
PLIST
if command -v codesign >/dev/null 2>&1; then
  xattr -cr "$APP"                          # no extended attributes: they become ._ files in the zip
  codesign --force --deep --sign - "$APP"   # ad-hoc signature (Apple silicon refuses unsigned code)
fi
cd ../dist
if command -v ditto >/dev/null 2>&1; then
  # no resource forks / attributes, so any unzip tool (not only Finder) gives a validly signed app
  ditto -c -k --norsrc --noextattr --noacl --keepParent kerncount.app kerncount-mac.zip
else
  zip -qr kerncount-mac.zip kerncount.app
fi
echo "built dist/kerncount.app and dist/kerncount-mac.zip"
