#!/bin/sh
# Regenerate the per-platform hashed dependency locks from pyproject.toml (ADR 0005, spec section 7):
#   locks/lock-windows-x86_64.txt   locks/lock-macos-arm64.txt   locks/lock-macos-x86_64.txt
#
#   sh scripts/lock.sh            update the locks (versions already pinned are kept unless pyproject forces a change)
#   sh scripts/lock.sh --upgrade  re-resolve everything to the newest allowed versions
#   sh scripts/lock.sh --check    exit 1 if a lock is stale relative to pyproject.toml (used by CI; files untouched)
#
# Needs uv (UV=/path/to/uv to use a specific binary) and network access to PyPI.
# The Intel Mac lock resolves TensorFlow 2.16.2, the last release with x86_64 macOS wheels.
set -eu
cd "$(dirname "$0")/.."
UV=${UV:-uv}
MODE=${1:-}
case "$MODE" in ""|--check|--upgrade) ;; *) echo "usage: sh scripts/lock.sh [--check|--upgrade]" >&2; exit 2 ;; esac

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p locks
stale=0
for pair in windows-x86_64:x86_64-pc-windows-msvc macos-arm64:aarch64-apple-darwin macos-x86_64:x86_64-apple-darwin; do
  name=${pair%%:*}
  triple=${pair#*:}
  lock="locks/lock-$name.txt"
  out="$TMP/lock-$name.txt"
  # the existing lock is the starting point, so uv keeps its pins (preferences) and only moves what it must
  if [ -f "$lock" ] && [ "$MODE" != "--upgrade" ]; then cp "$lock" "$out"; fi
  upgrade=""
  if [ "$MODE" = "--upgrade" ]; then upgrade="--upgrade"; fi
  "$UV" pip compile pyproject.toml $upgrade --quiet \
    --python-version 3.12 --python-platform "$triple" --generate-hashes \
    --custom-compile-command "sh scripts/lock.sh" \
    --output-file "$out"
  if [ "$MODE" = "--check" ]; then
    if ! cmp -s "$out" "$lock"; then
      echo "STALE: $lock (run: sh scripts/lock.sh, then commit locks/)" >&2
      diff -u "$lock" "$out" >&2 || true
      stale=1
    else
      echo "ok: $lock"
    fi
  else
    cp "$out" "$lock"
    echo "wrote $lock"
  fi
done
exit $stale
