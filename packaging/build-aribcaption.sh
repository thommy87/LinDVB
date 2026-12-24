#!/bin/bash
# Build the ARIB caption decoder (native/aribcaption, from libaribcaption)
# and copy it to where LinDVB loads it from: lindvb/native/ in the package,
# or the folder given.
# Usage: packaging/build-aribcaption.sh [destination folder] [build folder]
# Needs a C++17 compiler, meson and ninja. Prints the path of the library.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$(realpath -m "${1:-$SRC/lindvb/native}")"
BUILD="$(realpath -m "${2:-$SRC/build/aribcaption}")"
rm -rf "$BUILD"
meson setup "$BUILD" "$SRC/native/aribcaption" --buildtype=release >&2
ninja -C "$BUILD" >&2
LIB="$BUILD/libaribcaption.so"
strip --strip-unneeded "$LIB" 2>/dev/null || true
mkdir -p "$DEST"
install -m644 "$LIB" "$DEST/"
echo "$DEST/libaribcaption.so"
