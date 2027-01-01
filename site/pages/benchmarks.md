# Benchmarks

How big Bloodrun is, how soon it shows something, and how much memory it holds while it waits for you, next to four other terminal agents. Measured on 1 January 2027.

These numbers say nothing about how good or how fast an answer is. That depends mostly on the model you choose.

## Results

| Tool | Version | Size on disk | First text | Memory, idle | CPU, idle |
|---|---|---|---|---|---|
| **Bloodrun** | 0.1.0 | 6.9 MB | 17 ms | 5.7 MB | 0.1% |
| Claude Code | 2.1.358 | 339.7 MB | 88 ms | 37 MB | 0.0% |
| Antigravity | 1.6.7 | 316.4 MB | 154 ms | 112 MB | 0.1% |
| Pi | 1.12.0 | 319.8 MB | 170 ms | 104 MB | 0.0% |
| OpenCode | 2.7.0 | 238.1 MB | 548 ms | 352 MB | 2.3% |

Middle value of 20 starts, and of 3 idle runs. Range of the start times:

| Tool | Fastest | Slowest |
|---|---|---|
| Bloodrun | 15 ms | 19 ms |
| Claude Code | 86 ms | 90 ms |
| Antigravity | 149 ms | 157 ms |
| Pi | 168 ms | 172 ms |
| OpenCode | 475 ms | 564 ms |

## The computer

Apple M5, 10 cores, 16 GB of memory, macOS 27.2.1, on power. Nothing else heavy was running.

## How it is measured

Every tool starts in a terminal of 120 by 30, in a new empty home folder and an empty project folder. So each one shows its first screen for a new user, with nobody signed in and no settings, plugins or servers.

- **Size on disk** is the program file. Pi is its package plus the Node.js program it needs. MB means 1,000,000 bytes.
- **First text** is the time from starting the program until at least 20 visible characters have been printed. Colours and cursor movements do not count. The tools take turns, and the first round is thrown away because it fills the disk cache.
- **Memory, idle** is the physical footprint that macOS reports, 30 seconds after the start, added up over the program and everything it started.
- **CPU, idle** is the processor time used between 15 and 30 seconds after the start, as a share of one core.

The script answers the questions a normal terminal answers, such as its colours and cursor position, so no tool waits for a reply that never comes.

## What to keep in mind

- **First text is not "ready".** Some tools print a line before their full screen is there. Antigravity's first text is a sign-in message.
- **OpenCode was started with `--standalone`.** Normally it shares one background server between its windows. In an empty home folder that server did not start in our test, so this runs its server inside the measurement. Later windows would add less memory than the first.
- **A signed-in tool with plugins, servers and a long chat uses more.** That goes for Bloodrun too.
- **OpenCode was measured separately,** right after the others, on the same computer.
- **Codex is missing** because it was not installed on this computer.
- **One computer, one day.** We make Bloodrun, so check it yourself.

## Run it yourself

Get [bench.py](/bench/bench.py) and [tools.json](/bench/tools.json). The script is one Python file with no packages to install. It needs macOS.

```sh
python3 bench.py start tools.json 20
python3 bench.py idle tools.json bloodrun
```

`tools.json` lists the command for each tool:

```json
{
  "bloodrun": ["bloodrun"],
  "claude": ["claude"],
  "agy": ["agy"],
  "pi": ["pi"],
  "opencode": ["opencode", "--standalone"]
}
```

If you get very different numbers, [open an issue](https://github.com/gremdev/bloodrun/issues) with your computer, the versions and the output.
