#!/bin/sh
# Installs Bloodrun, or updates it:
#   curl -fsSL https://bloodrun.dev/install.sh | sh
#
# It downloads Bloodrun from GitHub and checks it against the published checksum.
# The program goes in ~/.local/bin, and the files it needs to run your other
# agents in ~/.local/share/bloodrun/connectors. It never asks for a password and
# changes nothing else. Optional settings:
#   BLOODRUN_VERSION=v0.1.0      a certain version, instead of the newest
#   BLOODRUN_BIN=/some/folder    another folder for the program

# Everything is in a function, so a download that stops halfway runs nothing.
main() {
  set -eu
  repo=https://github.com/gremdev/bloodrun
  version=${BLOODRUN_VERSION:-latest}
  bin=${BLOODRUN_BIN:-$HOME/.local/bin}
  bin=${bin%/}

  case "$(uname -s) $(uname -m)" in
    "Darwin arm64") name=bloodrun-macos-arm64 ;;
    "Linux x86_64" | "Linux amd64") name=bloodrun-linux-x86_64 ;;
    *) fail "There is no download for $(uname -s) $(uname -m). See https://bloodrun.dev/docs/install/" ;;
  esac
  if [ "$(uname -s)" = Darwin ]; then
    mac=$(sw_vers -productVersion)
    echo "$mac" | awk -F. '{ exit !($1 > 14 || ($1 == 14 && $2 >= 4)) }' || fail "Bloodrun needs macOS 14.4 or newer. This Mac has $mac."
  fi
  for tool in curl tar; do
    command -v "$tool" >/dev/null 2>&1 || fail "Please install $tool first."
  done
  if [ "$version" = latest ]; then from=$repo/releases/latest/download; else from=$repo/releases/download/$version; fi
  from=${BLOODRUN_DOWNLOAD:-$from} # for testing this script

  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  trap 'exit 1' HUP INT TERM

  echo "Downloading Bloodrun ($name)"
  get "$from/$name.tar.gz" "$tmp/$name.tar.gz"
  get "$from/SHA256SUMS" "$tmp/SHA256SUMS"

  want=$(awk -v f="$name.tar.gz" '$2 == f || $2 == "*" f { print $1 }' "$tmp/SHA256SUMS")
  if command -v sha256sum >/dev/null 2>&1; then got=$(sha256sum "$tmp/$name.tar.gz"); else got=$(shasum -a 256 "$tmp/$name.tar.gz"); fi
  got=${got%% *}
  if [ -z "$want" ] || [ "$want" != "$got" ]; then fail "The download does not match its checksum, so nothing was installed."; fi

  tar -xzf "$tmp/$name.tar.gz" -C "$tmp"
  chmod 755 "$tmp/bloodrun"
  "$tmp/bloodrun" --version >/dev/null 2>&1 || fail "The program does not start on this computer, so nothing was installed. Please report it: $repo/issues"

  # How to run each of the other agents. Bloodrun looks in both of these places.
  case "$bin" in
    */bin) agents=${bin%/bin}/share/bloodrun/connectors ;;
    *) agents=$bin/connectors ;;
  esac
  for agent in "$tmp"/connectors/*/; do
    [ -d "$agent" ] || continue # versions before 0.1.1 have none
    to=$agents/$(basename "$agent")
    mkdir -p "$agents"
    rm -rf "$to.new" && cp -R "${agent%/}" "$to.new"
    rm -rf "$to" && mv "$to.new" "$to"
  done

  mkdir -p "$bin"
  # Copy next to the old program, then swap, so a running one is not disturbed.
  cp "$tmp/bloodrun" "$bin/.bloodrun.new.$$"
  mv -f "$bin/.bloodrun.new.$$" "$bin/bloodrun"

  echo "Installed $("$bin/bloodrun" --version) in $bin"
  case ":$PATH:" in
    *":$bin:"*) echo "Open a project folder and run: bloodrun" ;;
    *)
      echo
      echo "Your shell does not look in that folder yet. Add this line to its"
      echo "startup file (~/.zshrc or ~/.bashrc), then open a new terminal:"
      echo
      echo "  export PATH=\"$bin:\$PATH\""
      ;;
  esac
}

get() {
  code=$(curl -sSL --retry 3 -o "$2" -w '%{http_code}' "$1") || fail "Could not download $1"
  case $code in
    200) ;;
    404)
      if [ "$version" = latest ]; then fail "There is no Bloodrun download yet. You can build it from source: https://bloodrun.dev/docs/install/#from-source"; fi
      fail "There is no Bloodrun version called $version. See $repo/releases"
      ;;
    *) fail "Could not download $1 (the server answered $code)." ;;
  esac
}

fail() {
  echo "$1" >&2
  exit 1
}

main "$@"
