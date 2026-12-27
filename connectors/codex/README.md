# Codex connector

This connector and `test.jsonl` were built from Codex's public documentation
and open-source protocol files on 27 December 2026, **not recorded from a real
run**. Codex was not installed on this machine.

Sources and version used:

- App-server guide: https://developers.openai.com/codex/app-server (rendered page; markdown at https://developers.openai.com/codex/app-server.md)
- CLI reference (login, logout, login status, app-server options): https://developers.openai.com/codex/cli/reference.md
- Configuration reference (approval policy, approvals reviewer, sandbox): https://developers.openai.com/codex/config-reference.md
- Agent approvals and security: https://developers.openai.com/codex/agent-approvals-security.md
- Open source protocol/schemas: `openai/codex` main commit
  `b78f3a1653d39a37b975a8a8c1a0b9e7a6ff1b4e`, files under
  `codex-rs/app-server-protocol/schema/json/` (`ClientRequest.json`,
  `ServerRequest.json`, `ServerNotification.json`,
  `codex_app_server_protocol.schemas.json`) and
  `codex-rs/app-server-protocol/src/protocol/v2/{thread,turn,item,permissions}.rs`.

The connector is off by default (`enabled = false`) and labeled `not tested`
until the owner has a Codex account/API credit and runs it for real. The
transcript in `test.jsonl` is marked in each row as made from the docs, not
recorded; every value in it is taken from the schema and examples above.

Codex is started with `codex app-server` (stdio JSONL). The driver sends
`initialize` with `clientInfo` name `bloodrun`, `initialized`, then
`thread/start` or `thread/resume`, and sends `turn/start` with on-request
approvals, the user as reviewer, and a read-only sandbox on every thread,
resume and turn. It never reads Codex's saved credential file.

## Review fixes (safety behavior)

These rules were added after a safety review and are covered by the
fake app-server tests in `agents/codex_tests.blood`:

- **Project trust / project config:** `initialize` declares
  `capabilities.experimentalApi = true`, and `thread/start` sends
  `disableImplicitProjectTrust = true`. Official source
  (`b78f3a1653d39a37b975a8a8c1a0b9e7a6ff1b4e`) defines that option in
  `codex-rs/app-server-protocol/src/protocol/v2/thread.rs` and enforces it in
  `codex-rs/app-server/src/request_processors/thread_processor.rs`, returning
  `thread start would implicitly trust the project` before calling
  `set_project_trust_level` (which writes `config.toml`). Codex's app-server
  exposes no request/CLI option to skip an already-trusted project's
  `.codex/config.toml` (`LoaderOverrides.ignore_project_config` is internal),
  and that file can enable hooks, rules and MCP servers outside Bloodrun's
  approvals. Therefore the driver refuses to start (and resume) in a project
  containing `.codex`, before spawning, and explains why in the error. The
  user's/account `config.toml` is left byte-for-byte unchanged across start,
  resume and a turn.
- **`grantRoot`:** `item/fileChange/requestApproval` with `grantRoot` is never
  shown as an ordinary one-time approval. The connector replies `decline`
  automatically and reports a clear `ApprovalDenied` event explaining that a
  session-wide write grant is wider than a one-time approval.
- **Token usage:** Codex's `inputTokens` includes both `cachedInputTokens` and
  `cacheWriteInputTokens` (source `codex-rs/tui/src/chatwidget/statusline_state/usage.rs`
  computes `other = input - cached - cache_write`). The mapper sets
  `fresh = max(0, inputTokens - cachedInputTokens - cacheWriteInputTokens)` so
  cached input is counted once in Bloodrun's disjoint `Usage` fields.
- **Notification scoping:** turn-scoped notifications (`item/*`,
  `turn/tokenUsage/updated`, deltas and top-level `error`) belonging to a
  different active `threadId`/`turnId` are ignored.
- **Errors:** top-level `error` notifications with `willRetry:false` map to
  `Failed` with the error message; `willRetry:true` notifications are left
  non-fatal because the turn stays active.
- **User input:** `item/tool/requestUserInput` is answered with a valid empty
  `{answers:{}}` result so the turn can continue, and the questions are shown
  to the user in a readable notice.
- **Stderr in handshake errors:** errors contain only a short fixed message
  plus at most the cleaned, key-free first stderr line; ANSI escapes/control
  bytes are stripped and lines that look like tokens or keys are omitted.
