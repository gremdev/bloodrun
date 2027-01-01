# Use it from an editor

Bloodrun speaks the Agent Client Protocol (ACP), so an editor that supports ACP can use it as its agent. The editor shows the chat; Bloodrun does the work with your models, tools and permission rules.

## Set up the editor

Add an agent that runs this command:

```sh
bloodrun acp
```

Most editors ask for a command and its arguments separately:

```json
{ "command": "bloodrun", "args": ["acp"] }
```

Use the full path to `bloodrun` if the editor cannot find it. Editors opened from the Dock often do not see your shell's `PATH`.

## What works

- New chats, and opening and listing saved ones.
- Changing the model, thinking level and permission mode.
- Permission questions, answered in the editor. Closing the editor counts as no.
- Stopping a reply.

`--zen` and `--no-zen` turn Zen mode on or off for this run.

Connect a model in the terminal app first, with `/connect`.

## The other way round

To use another ACP agent inside Bloodrun, see the `agents` page.
