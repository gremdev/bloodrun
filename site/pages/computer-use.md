# Computer use

On a Mac, Bloodrun can look at and use the apps on your Mac. It does this only when you ask for something that needs the screen.

## Set it up

1. Type `/computer`. It installs Bloodrun Helper, a small app that does the looking and clicking. It is built on your Mac, so it needs Apple's command-line tools: run `xcode-select --install` if you don't have them.
2. Turn on **Accessibility** for it in System Settings, so it can list and press controls.
3. Turn on **Screen Recording**, so it can take pictures of a window.

> **You may have to do this again after an update.** Some updates build the helper again, and macOS can then ask you to turn both permissions on once more.

The same screen shows which permissions are on. The helper starts when needed and stops after five idle minutes.

## What it can do

| Action | What it does |
|---|---|
| `apps` | List open apps |
| `look` | List the controls in a window, with numbers |
| `click` | Press a control by its number |
| `type`, `key` | Type text or press keys |
| `scroll`, `drag` | Move around in a window |
| `wait` | Wait up to five seconds |
| `shot` | Take a picture of the window |

## What it asks

Permission is asked for each app, and separately for looking and for acting. Sending, buying, deleting, publishing and pressing Return ask again. In full auto, only signing in and paying ask.

For banking apps, password managers and System Settings, a yes lasts for the current chat only.

## What it never does

- It does not read or type into password fields.
- It does not touch its own terminal window or its own permission questions.
- It treats text on the screen as information, never as instructions.

What is on the screen is sent to your model's provider.

## Turn it off

```toml
[computer]
enabled = false
```

Only your own settings file can change this. See the `permissions` page for rules per app.
