# Bloodrun

Bloodrun is a terminal app, written in Blood, for working with coding agents. It
has a coding agent of its own, and it can hand work to agents you already have:
Claude Code, Codex, Antigravity, OpenCode and Pi.

## What you need

- Linux or macOS. Continuous integration checks Linux x86_64 on pushes and pull
  requests; macOS on Apple silicon is checked when started by hand. Computer use
  works on macOS only.
- Blood 0.0.30, exactly.
- `curl` and `git`.

Install Blood 0.0.30:

```sh
curl -fsSL https://raw.githubusercontent.com/anomalyco/blood/v0.0.30/tools/install/install.sh -o install-blood.sh
sh install-blood.sh --version 0.0.30
export PATH="$HOME/.blood/bin:$PATH"
blood --version
```

## Build and start

```sh
git clone https://github.com/gremdev/bloodrun.git
cd bloodrun
blood pkg fetch
mkdir -p build
blood build app.main --opt=z --lto=full --strip-blame -o build/bloodrun
./build/bloodrun
```

Building the whole program takes a lot of memory (around 9 GB in CI's build,
which turns link-time optimization off). For a quicker build while working on
the code, leave out the three `--opt`, `--lto` and `--strip-blame` flags.

## First steps

**Connect a model.** Type `/connect` in the app. You can use an API key, a local
model (such as Ollama), or any other address in OpenAI or Anthropic format.

**Connect another agent.** Install the agent's own program first.

- Claude Code, Codex and Antigravity: press `Ctrl+G`, then `Tab` for Accounts,
  and sign in there. Bloodrun uses only the accounts you sign in to inside it.
- OpenCode and Pi: Bloodrun uses whatever you already connected in them.
- Another agent that speaks ACP: run `bloodrun connect PROGRAM`.

Then ask in the chat, for example "have codex review this".

**Settings.** Yours are in `~/.bloodrun/config.toml`, next to your keys, chats,
accounts and logs. A project can have `.bloodrun/config.toml`, which applies
only after you trust the folder. `bloodrun config check` looks for mistakes, and
`bloodrun paths` lists every folder.

`bloodrun --help` shows the command line, including `-p "task"` for one answer
without the screen.

## Manual

The manual is built into the program: type `/help`. Its source is in
[`docs/`](docs/).

## Working on the code

```sh
blood check
blood lint
blood test
```

## What leaves your computer

Bloodrun has no telemetry and no server of its own. It downloads public lists of
models and prices, and sends nothing with those requests. Your messages, and the
files and command output the agent reads, go to the model provider you chose, or
to the outside agent you run. Web search and page reads go to the sites and
search services involved, and MCP servers get what the agent sends them. Chats,
keys, accounts and logs stay in `~/.bloodrun/`, readable only by you.

## License

MIT. See [LICENSE](LICENSE).
