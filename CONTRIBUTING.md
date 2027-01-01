# Contributing to Bloodrun

Thank you for helping. The way to contribute is to open an
[issue](https://github.com/gremdev/bloodrun/issues), for bugs, requests and
questions alike. **Pull requests are not accepted for now.**

Bloodrun is at an early stage and looked after in spare time, so a reply can take
a while, and not every request will fit.

## Before you open an issue

- Search the open and closed issues first. If yours is there, add what you know
  to it.
- Keep to one bug or request per issue.
- Never paste API keys or private code.
- For a security problem, follow [SECURITY.md](SECURITY.md) instead.

## Report a bug

Include:

- what you did, what you expected and what happened
- your system and terminal
- a screenshot, if it is about how something looks
- the output of `bloodrun report`, which prints the version and the last 50 log
  lines. Read it before you share it.

## Request a feature

Describe what you are trying to do and what gets in the way today. That helps
more than a finished design.

## Tell us what works

Codex, other agents that speak ACP, the full screen on Linux and Intel Macs have
had little or no testing so far. If you try one, an issue that says how it went
is useful, even when everything worked.

## If you found the fix

Describe it in the issue, with a few lines of code if that makes it clearer. By
posting code, you agree that it can be used under the [MIT License](LICENSE), and
you confirm that you have the right to share it.

## Issues written with AI

You may use AI tools to write an issue, but check that the problem is real and
that you can repeat it. Reports that nobody has checked will be closed.

## Your own copy

The MIT License lets you change Bloodrun for yourself. Follow "What you need" and
"Build and start" in the [README](README.md), then check your changes with:

```sh
blood check
blood lint
blood test
```

## Be kind

Be respectful and keep to the subject. Insults, harassment and spam are removed,
and the people behind them can be blocked.
