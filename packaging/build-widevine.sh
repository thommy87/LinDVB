#!/bin/bash
# Build LinDVB's Widevine decryptor (native/widevine, a GStreamer plugin) and
# copy it to where LinDVB loads it from: lindvb/native/ in the package, or
# the folder given. It contains no part of Google's Widevine module, which is
# loaded at run time (lindvb/widevine.py).
# Usage: packaging/build-widevine.sh [destination folder] [build folder]
# Needs a C++17 compiler, meson, ninja, libgstreamer1.0-dev and
# libgstreamer-plugins-base1.0-dev. Prints the path of the built plugin.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$(realpath -m "${1:-$SRC/lindvb/native}")"
BUILD="$(realpath -m "${2:-$SRC/build/widevine}")"
rm -rf "$BUILD"
meson setup "$BUILD" "$SRC/native/widevine" --buildtype=release >&2
ninja -C "$BUILD" >&2
LIB="$BUILD/libgstlindvbwidevine.so"
strip --strip-unneeded "$LIB" 2>/dev/null || true
mkdir -p "$DEST"
install -m644 "$LIB" "$DEST/"
echo "$DEST/libgstlindvbwidevine.so"
