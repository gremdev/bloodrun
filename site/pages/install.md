# Install

**Bloodrun is at an early stage.** It is built with Blood, a language that is still in pre-alpha, so an update can change or break things. See the `tested` page for what has been tried.

Bloodrun runs on macOS and Linux. There is nothing else to install, apart from `curl` and `git`, which it uses for web requests and for worktrees.

## With the install script

```sh
curl -fsSL https://bloodrun.dev/install.sh | sh
bloodrun
```

It downloads Bloodrun for your computer from GitHub and checks it against the published checksum. The program goes in `~/.local/bin`, and the files it needs to run your other agents in `~/.local/share/bloodrun`. It asks for no password and changes nothing else. If your shell does not look in that folder, it tells you which line to add. You can [read the script](/install.sh) first.

There are downloads for macOS 14.4 or newer on Apple silicon, and for Linux on x86_64 processors with AVX2 (most made since 2013). You do not need Blood for these. To change what it does, set one of these in front of `sh`:

- `BLOODRUN_VERSION=v0.1.0` installs that version instead of the newest.
- `BLOODRUN_BIN=/some/folder` uses another folder.

## From source

You need Blood 0.0.30, exactly, and on a Mac, macOS 15 or newer. Blood is in pre-alpha and does not promise that code for one version works with the next, so other versions may not build it.

```sh
curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.30/tools/install/install.sh -o install-blood.sh
sh install-blood.sh --version 0.0.30
export PATH="$HOME/.blood/bin:$PATH"
```

Then get the source and build it:

```sh
git clone https://github.com/gremdev/bloodrun.git
cd bloodrun
blood pkg fetch
mkdir -p build
blood build app.main --opt=z --lto=full --strip-blame -o build/bloodrun
./build/bloodrun
```

The full build needs about 9 GB of memory. Leave out `--opt`, `--lto` and `--strip-blame` for a quicker build while you work on the code.

## What works where

- **macOS on Apple silicon**: everything, including computer use. Needs macOS 14.4 or newer.
- **Linux x86_64**: everything except computer use. Commands that only read ask first, because the read-only sandbox is macOS only.
- **Windows**: not supported.

See the `tested` page for what has been tried on each system.

## Next

Open `bloodrun` in a project folder and follow the `quickstart` page.
