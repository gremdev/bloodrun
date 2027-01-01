# Update and uninstall

## Update

```sh
bloodrun update
```

It looks up the newest version, checks the download against its published checksum and puts it in place of the one you have. If anything goes wrong, you keep the version you had. To get a certain version, newer or older, name it: `bloodrun update 0.2.0`.

Bloodrun never looks for updates by itself. Running the install command again does the same as `bloodrun update`.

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
