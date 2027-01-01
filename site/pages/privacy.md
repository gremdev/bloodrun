# Privacy and security

## What leaves your computer

Bloodrun has no telemetry, no accounts and no server of its own.

- **To your model provider, or the outside agent you run:** your messages, and the files and command output the agent reads.
- **To search services and websites:** web searches and the pages it opens.
- **To your MCP servers:** what the agent sends them.
- **To public lists:** Bloodrun downloads lists of models and prices, and sends nothing about you with those requests.
- **To GitHub and bloodrun.dev:** to look up the newest version, at most every four hours while Bloodrun is open, and to download it when you say yes. Nothing about you or your projects is sent. To stop the automatic look, see the `updating` page.

## What stays

Chats, keys, accounts and logs stay in `~/.bloodrun/`, readable only by you. Logs never hold keys, chat text or file contents. `bloodrun report` prints a short report for you to read and share yourself. It sends nothing.

Keys typed into Bloodrun are saved in a private file, not in the macOS keychain. To keep a key elsewhere, use `env:NAME` or `cmd:...`. See the `providers-and-models` page.

## What protects you

- Every tool call is allowed, asked about or denied before it runs. A deny rule always wins. See the `permissions` page.
- A folder's own settings, plugins, servers and `AGENTS.md` are ignored until you trust the folder, and you are asked again when they change.
- Plugins stay off until you approve them, and again after they change.
- Secret-looking files ask first outside full auto.

## What does not

Full auto runs everything without asking, including commands that delete files. It is not a sandbox. Use it only on work you can restore.

A web page or file can contain text written to mislead an agent. Questions before edits and commands are your protection, so read them.

Bloodrun is written in Blood, a young language whose cryptography has not been audited. Web requests go through your system's `curl`.
