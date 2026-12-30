---
name: asterism-orca-tab
description: Open position sessions in a new Orca tab. Use it when working inside Orca and position sessions should be visible as tabs.
---

# Open a session in a new Orca tab

## When it applies

- The position's Launcher is `auto` and you are in an Orca terminal (the environment has `ORCA_TERMINAL_HANDLE`): the courier opens a new tab whenever it creates a session.
- The position's Launcher is `orca-tab`: always a new tab.
- By hand:

```bash
asterism session spawn <position> --launcher orca-tab
```

## The command that actually runs

```text
orca terminal create --worktree path:<project root> --title "<position>-<short session ID>" --command "claude --session-id <ID> --name ... --plugin-dir ... --settings ... '<first prompt>'" --json
```

The terminal handle it returns is stored in the registry and used later to close the tab (`orca terminal close --terminal <handle>`) or to wake an idle session (`orca orchestration send --to <handle>`).

The Orca CLI comes from the environment variable `ORCA_CLI_COMMAND`, or is `orca-ide` on `PATH` when that is not set; Asterism never runs the bare name `orca`. `asterism doctor` reports what that resolves to; never run `orca` yourself to find out, because on a Linux desktop the bare name is also GNOME's screen reader (see `asterism-doctor`). When Orca is not running the command fails, the mail stays in the mailbox and the next delivery tries again. You can also set `launcher` in `.asterism/config.json` to `claude-bg`.

## After closing

The tab is closed when the task ends, and the conversation remains. When the position's Reuse is `resume`, the next task resumes the same conversation in a new tab with `claude --resume`.

## What not to do

Do not use `orca terminal send` to type into another session's prompt. Asterism never injects keystrokes.
