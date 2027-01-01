# Security

## Report a problem

Please don't open a public issue. On GitHub, open the **Security** tab of this
repository and choose **Report a vulnerability**. Only the maintainers can read
what you send.

Say what you found, how to repeat it, and which version you used
(`bloodrun --version`). Don't include real keys or other people's data.

Bloodrun is looked after in spare time, so there is no promised reply time.
Please give us a fair chance to fix the problem before you publish it.

## What counts

For example:

- a command or file change that runs without the question it should have asked
- a folder's settings, plugins or servers used before you trust the folder
- a plugin that runs before you approve it
- keys or chat text that end up in logs, or go anywhere they should not

These are known limits:

- Full auto runs almost everything without asking. It is not a sandbox.
- A web page or file can contain text written to mislead an agent. It is a
  security problem if that gets past a question or a deny rule.
- Blood's own cryptography has not been audited. Bloodrun uses your system's
  `curl` for web requests.

For a problem in Blood itself, or in an agent that Bloodrun runs, tell its makers.

## Versions

Only the newest version gets fixes.
