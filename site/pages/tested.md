# What is tested

Bloodrun is at an early stage. This page says what has been tried with the real thing, and what is built but has not.

## What early stage means

- Settings, commands and saved chats can still change between versions.
- Bloodrun is built with Blood, which is in pre-alpha. Blood says it "will change a lot, with no backward compatibility before 1.0". Each Bloodrun version is built with one exact Blood version, currently 0.0.30.
- Blood's own cryptography has not been audited. The `privacy` page says what Bloodrun uses for web requests.
- Use it on projects you keep in git, so you can undo a change you don't want.

## Tested

| What | How |
|---|---|
| The terminal app on macOS, Apple silicon | 2,068 automated tests and 115 tests that drive the real screen, last run on 2 January 2027 |
| Linux x86_64 | The automated tests, on every change. The same 115 screen tests, in a Linux container on an Apple silicon Mac, last run on 2 January 2027 |
| Claude Code | With version 2.1.358 |
| Antigravity | With version 1.6.4 |
| OpenCode | With version 2.6.7 |
| Pi | With version 1.12.0 |
| Computer use | On macOS, Apple silicon |

## Built, not tested yet

| What | State |
|---|---|
| Codex | Never run with the real program. Switched off until it is. |
| Other ACP agents you connect yourself | Only the first handshake is checked. They show as "Custom (not tested by us)". |
| The full screen on a PC with an Intel or AMD processor | The Linux screen tests have only been run in a container on a Mac, which translates the program. |
| macOS 14 | Bloodrun is built for 14.4 and newer, but has only been run on newer versions. |
| Macs with an Intel processor | Never built or run. |

If you try one of these, `bloodrun report` prints the details worth adding to an issue.

## Not available

- Windows.
- Computer use on Linux.
- A read-only sandbox on Linux, so commands that only read ask first there.
