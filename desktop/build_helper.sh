#!/usr/bin/env bash
# Compiles Bloodrun Helper.app. It does not sign, install or launch the app.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${BUILD_DIR:-$DIR/helper/build}"
APP="$OUT/Bloodrun Helper.app"
MACOS="$APP/Contents/MacOS"
# The version the app expects, so there is one place to change it.
STAMP="${BUILD_STAMP:-$(sed -n 's/^pub const HELPER_BUILD_STAMP: str = "\(.*\)"$/\1/p' "$DIR/install.blood")}"
[ -n "$STAMP" ] || { echo "No HELPER_BUILD_STAMP in $DIR/install.blood" >&2; exit 1; }

mkdir -p "$MACOS" "$OUT"
cp "$DIR/helper/Info.plist" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $STAMP" "$APP/Contents/Info.plist"
swiftc -O -parse-as-library \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework ScreenCaptureKit \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  -framework Vision \
  "$DIR/helper/HelperMain.swift" \
  -o "$MACOS/Bloodrun Helper"

echo "Compiled: $APP (stamp=$STAMP, not signed)"
ls -lh "$MACOS/Bloodrun Helper"
