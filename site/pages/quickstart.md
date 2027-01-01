# Your first task

This takes you from an empty screen to a reviewed change.

## 1. Open a project

```sh
cd ~/code/my-project
bloodrun
```

If the folder brings its own settings, skills or `AGENTS.md`, Bloodrun asks whether you trust it. Nothing from the folder is read until you say yes.

## 2. Connect a model

Type `/connect`. Use an API key, a local model such as Ollama, or any address in OpenAI or Anthropic format. See the `providers-and-models` page.

To use an agent you already pay for, press `Ctrl+G`, then `Tab` for Accounts, and sign in there. See the `accounts` page.

## 3. Ask for something

```text
The login test fails sometimes. Find out why and fix it.
```

Bloodrun reads what it needs. Before it edits a file or runs a command, it shows you what it wants to do:

- `y` allows it once.
- `a` allows it from now on, when that is offered.
- `n` says no.
- `e` lets you change a command before it runs.

## 4. Hand over part of the work

Name the agent you want:

```text
Have claude review this change.
```

Workers that edit get their own git worktree. Their changes stay there until you bring them in. Press `Ctrl+G` to see every worker.

## 5. Take it back if it is wrong

`/undo` takes back the last message and restores the files Bloodrun changed. `/redo` puts them back. Files changed by your own shell commands are not covered. See the `sessions` page.
