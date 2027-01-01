#!/bin/sh
# Installs the download in a folder the way a user would, and starts it:
#   release/check.sh [folder]      (default: build/release)
# The installed program is left at <folder>/installed/bloodrun for more tests.
set -eu
cd "$(dirname "$0")/.."
out=$(cd "${1:-build/release}" && pwd)
port=${PORT:-4398}
tmp=$(mktemp -d)
if command -v sha256sum >/dev/null 2>&1; then sum=sha256sum; else sum="shasum -a 256"; fi
mkdir "$tmp/files"
cp "$out"/*.tar.gz "$tmp/files/"
(cd "$tmp/files" && $sum *.tar.gz > SHA256SUMS)

python3 -m http.server "$port" --bind 127.0.0.1 --directory "$tmp/files" >/dev/null 2>&1 &
server=$!
trap 'kill $server 2>/dev/null; wait $server 2>/dev/null || :; rm -rf "$tmp"' EXIT
tries=0
until curl -fsS -o /dev/null "http://127.0.0.1:$port/SHA256SUMS" 2>/dev/null; do
  tries=$((tries + 1))
  [ $tries -lt 30 ] || { echo "The local server did not start" >&2; exit 1; }
  sleep 1
done

BLOODRUN_DOWNLOAD=http://127.0.0.1:$port BLOODRUN_BIN=$out/installed sh site/public/install.sh
# An empty environment: nothing from Blood may be needed.
env -i HOME="$tmp" PATH=/usr/bin:/bin TERM=xterm "$out/installed/bloodrun" --help | grep -F 'usage: bloodrun'
