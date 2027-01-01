#!/bin/sh
# Builds the download for the computer it runs on:
#   release/build.sh [folder]      (default: build/release)
#
# macOS: runs on 14.4 and newer, the oldest version Blood can build for.
# Linux: one static program, so it does not depend on the system's libraries.
# Linux needs musl-dev.
set -eu
cd "$(dirname "$0")/.."
out=${1:-build/release}
mkdir -p "$out"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

case "$(uname -s) $(uname -m)" in
  "Darwin arm64")
    name=bloodrun-macos-arm64
    MACOSX_DEPLOYMENT_TARGET=14.4 blood build app.main --target macos-arm64 --opt=z --lto=full --strip-blame -o "$tmp/bloodrun"
    otool -l "$tmp/bloodrun" | grep -q 'minos 14\.4$' || { echo "The program is not built for macOS 14.4" >&2; exit 1; }
    ;;
  "Linux x86_64")
    name=bloodrun-linux-x86_64
    blood build app.main --target x86_64-unknown-linux-musl --opt=z --lto=off --strip-blame -o "$tmp/bloodrun"
    readelf -lW "$tmp/bloodrun" > "$tmp/headers"
    if grep -q INTERP "$tmp/headers"; then echo "The program is not static" >&2; exit 1; fi
    ;;
  *) echo "No release is made for $(uname -s) $(uname -m)" >&2; exit 1 ;;
esac

# The program contains parts of Blood, so its notices go along.
blood_home=$(dirname "$(command -v blood)")/../default
cp LICENSE "$tmp/LICENSE"
{
  echo "Bloodrun is built with Blood and contains parts of it. Blood's license and"
  echo "notices follow."
  for f in LICENSE THIRD-PARTY-NOTICES.md UNICODE-LICENSE.txt; do
    printf '\n\n'
    cat "$blood_home/$f"
  done
} > "$tmp/THIRD-PARTY-NOTICES.txt"

COPYFILE_DISABLE=1 tar -czf "$out/$name.tar.gz" -C "$tmp" bloodrun LICENSE THIRD-PARTY-NOTICES.txt
echo "$("$tmp/bloodrun" --version): $out/$name.tar.gz"
