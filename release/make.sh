#!/bin/sh
# Makes a release on a Mac with Apple silicon:
#   release/make.sh           build both downloads and test them
#   release/make.sh --draft   the same, then put them in a draft on GitHub
# Needs Blood, Python and Apple's `container` tool (brew install container), and
# the GitHub CLI for a draft. Nothing is public until you publish the draft.
set -eu
cd "$(dirname "$0")/.."
step() { printf '\n== %s\n' "$1"; }
stop() { echo "$1" >&2; exit 1; }

[ "$(uname -s) $(uname -m)" = "Darwin arm64" ] || stop "This needs a Mac with Apple silicon."
draft=no
case "${1:-}" in
  "") ;;
  --draft) draft=yes ;;
  *) stop "usage: release/make.sh [--draft]" ;;
esac
version=$(sed -n 's/^pub const APP_VERSION_TEXT: str = "\(.*\)"$/\1/p' core/paths.blood)
[ -n "$version" ] || stop "Could not read the version in core/paths.blood"
if [ $draft = yes ]; then
  [ -z "$(git status --porcelain)" ] || stop "Commit your changes first."
  git fetch -q origin main
  [ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || stop "Push main first: the release is made from what is on GitHub."
  if gh release view "v$version" >/dev/null 2>&1; then stop "There is already a release v$version. Change APP_VERSION_TEXT in core/paths.blood."; fi
fi
commit=$(git rev-parse HEAD)
# Leave the container tool as it was.
container system status >/dev/null 2>&1 || trap 'container system stop >/dev/null 2>&1' EXIT
out=$PWD/build/release
rm -rf "$out"
mkdir -p "$out"

step "Checks and unit tests"
blood check
blood test > "$out/unit-tests.log" 2>&1 || { tail -40 "$out/unit-tests.log" >&2; stop "Unit tests failed. See $out/unit-tests.log"; }
tail -1 "$out/unit-tests.log"

# One after the other: a full build can use about 9 GB of memory.
step "Bloodrun $version for macOS"
release/build.sh
release/check.sh
step "Bloodrun $version for Linux"
release/build.sh linux
container build --progress plain --arch amd64 -t bloodrun-test -f release/linux/test.Containerfile release/linux > "$out/image.log" 2>&1 \
  || { cat "$out/image.log" >&2; exit 1; }

# The container sees only what the tests read, and cannot change it.
linux() {
  mkdir -p "$out/linux"
  chmod 777 "$out/linux"
  set -- bloodrun-test "$@"
  for d in app connectors mcpc release site/public tools; do set -- -v "$PWD/$d:/repo/$d:ro" "$@"; done
  container run --rm --progress none --arch amd64 --cpus 6 --memory 6g --user 1000 -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$out/linux:/repo/build/release" "$@"
}
mkdir -p "$out/linux"
cp "$out/bloodrun-linux-x86_64.tar.gz" "$out/linux/"
linux /repo/release/check.sh
for image in debian:11 ubuntu:20.04 rockylinux:8 amazonlinux:2 alpine:3.18; do
  echo "$image: $(container run --rm --progress none --arch amd64 -v "$out/linux/installed:/b:ro" "docker.io/library/$image" /b/bloodrun --version)"
done

step "Terminal tests on Linux"
linux sh /repo/release/screen-tests.sh /repo/build/release/installed/bloodrun /repo/build/release/screen-tests 5
step "Terminal tests on macOS"
release/screen-tests.sh "$out/installed/bloodrun" "$out/screen-tests" 4

(cd "$out" && shasum -a 256 bloodrun-*.tar.gz > SHA256SUMS && cat SHA256SUMS)
if [ $draft = no ]; then
  step "Ready"
  echo "Both downloads are in build/release. Nothing was uploaded."
  exit 0
fi
step "Draft on GitHub"
[ -z "$(git status --porcelain)" ] && [ "$(git rev-parse HEAD)" = "$commit" ] || stop "The project changed while this ran, so nothing was uploaded."
gh release create "v$version" --draft --target "$commit" --title "Bloodrun v$version" --generate-notes \
  "$out/bloodrun-macos-arm64.tar.gz" "$out/bloodrun-linux-x86_64.tar.gz" "$out/SHA256SUMS"
echo "Read it over on GitHub, then publish it as a normal release."
