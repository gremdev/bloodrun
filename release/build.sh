#!/bin/sh
# Builds the download:
#   release/build.sh            for the computer it runs on
#   release/build.sh linux      for Linux, also on a Mac
# The result is in build/release.
#
# macOS: runs on 14.4 and newer, the oldest version Blood can build for.
# Linux: one static program, so it does not depend on the system's libraries.
# On Linux it needs musl-dev; on a Mac it needs Apple's `container` tool.
set -eu
cd "$(dirname "$0")/.."
out=build/release
host="$(uname -s) $(uname -m)"
if [ "${1:-}" = linux ]; then want="Linux x86_64"; else want=$host; fi
mkdir -p "$out"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

cross_setup() {
  command -v container >/dev/null 2>&1 || { echo "Building for Linux on a Mac needs: brew install container" >&2; exit 1; }
  container system start --enable-kernel-install >/dev/null
  container build --progress plain --arch amd64 -t bloodrun-link -f release/linux/link.Containerfile release/linux >"$tmp/image.log" 2>&1 \
    || { cat "$tmp/image.log" >&2; exit 1; }
  # The compiler on the Mac reads the C headers of that same image.
  mkdir -p "$tmp/musl/usr/lib" "$HOME/.cache/blood"
  container run --rm --progress none --arch amd64 -v "$tmp/musl/usr:/out" bloodrun-link \
    sh -c 'cp -R /usr/include /out/ && cp /usr/lib/*crt*.o /usr/lib/*.a /out/lib/'
  export BLOOD_CC="$PWD/release/linux/clang" BLOOD_MUSL_SYSROOT="$tmp/musl" OUT_DIR="$tmp"
}

case "$want" in
  "Darwin arm64")
    name=bloodrun-macos-arm64
    MACOSX_DEPLOYMENT_TARGET=14.4 blood build app.main --target macos-arm64 --opt=z --lto=full --strip-blame -o "$tmp/bloodrun"
    otool -l "$tmp/bloodrun" | grep -q 'minos 14\.4$' || { echo "The program is not built for macOS 14.4" >&2; exit 1; }
    ;;
  "Linux x86_64")
    name=bloodrun-linux-x86_64
    [ "$host" = "$want" ] || cross_setup
    blood build app.main --target x86_64-unknown-linux-musl --opt=z --lto=off --strip-blame -o "$tmp/bloodrun"
    file "$tmp/bloodrun" | grep -q 'x86-64.*\(statically linked\|static-pie linked\)' || { echo "The program is not a static Linux program" >&2; exit 1; }
    ;;
  *) echo "No release is made for $want" >&2; exit 1 ;;
esac

# The program contains parts of Blood, so its notices go along.
blood_home=$(dirname "$(command -v blood)")/../default
cp LICENSE "$tmp/LICENSE"
# How to run each of the other agents; only files that are in git.
git archive HEAD connectors | tar -xf - -C "$tmp"
{
  echo "Bloodrun is built with Blood and contains parts of it. Blood's license and"
  echo "notices follow."
  for f in LICENSE THIRD-PARTY-NOTICES.md UNICODE-LICENSE.txt; do
    printf '\n\n'
    cat "$blood_home/$f"
  done
} > "$tmp/THIRD-PARTY-NOTICES.txt"

# Without this, unpacking on Linux prints warnings about a Mac's file details.
if [ "${host%% *}" = Darwin ]; then export COPYFILE_DISABLE=1; plain="--no-xattrs --no-mac-metadata"; else plain=; fi
# shellcheck disable=SC2086
tar $plain -czf "$out/$name.tar.gz" -C "$tmp" bloodrun connectors LICENSE THIRD-PARTY-NOTICES.txt
echo "Built $out/$name.tar.gz"
