# Update and uninstall

## Update

There is no built-in updater yet. Run the install command again to get the newest version:

```sh
curl -fsSL https://bloodrun.dev/install.sh | sh
```

To update a copy you built from source, get the newest source and build it again. See the `install` page.

Your settings, keys, accounts and chats are in `~/.bloodrun/`, separate from the program. Replacing the program does not change them.

Finish or stop running work first, then start the new version. A running Bloodrun keeps using the old program until you quit it.

## Uninstall

1. Quit Bloodrun.
2. Delete the program: `~/.local/bin/bloodrun`, or wherever you put it.
3. To remove your data too, delete `~/.bloodrun/`. This removes your settings, saved keys, agent sign-ins and every chat, and cannot be undone.

On macOS, also remove Bloodrun Helper from Accessibility and Screen Recording in System Settings if you set up computer use.

Projects can hold a `.bloodrun/` folder with project settings. It belongs to the project, so check before deleting it.

## Where everything is

```sh
bloodrun paths
```

This lists every folder and file Bloodrun uses.
