---
name: asterism-orca-tab
description: Open position sessions in a new Orca tab. Use it when working inside Orca and position sessions should be visible as tabs.
---

# Open a session in a new Orca tab

## When it applies

- The position's Launcher is `auto` and you are in an Orca terminal (the environment has `ORCA_TERMINAL_HANDLE` or `ORCA_WORKTREE_ID`): the courier opens a new tab whenever it creates a session. A background session is never "in Orca": it inherits such variables from an unrelated terminal, so `auto` is a background session there.
- The position's Launcher is `orca-tab`: always a new tab.
- By hand:

```bash
asterism session spawn <position> --launcher orca-tab
```

## The command that actually runs

```text
orca terminal create --worktree path:<project root> --title "<position>-<short session ID>" --command "claude --session-id <ID> --name ... --plugin-dir ... --settings ... '<first prompt>'" --json
```

The terminal handle it returns is stored in the registry and used later to close the tab (`orca terminal close --terminal <handle>`) or to wake an idle session (`orca orchestration send --to <handle>`). Only a handle that this command returned is ever used: Asterism never sends to a terminal it did not create, and never takes a handle from the environment.

## The project has to be a workspace Orca knows

`--worktree path:<project root>` only works for a project that Orca knows as a workspace. For any other project the command fails with `selector_not_found`, no tab opens, and the mail stays in the mailbox. That is a condition of the environment, not a problem in Asterism: the assistant gets a notice that says what to do, and no report is recorded. `asterism doctor` cannot check it, because it never runs the Orca CLI, and says so in a warning. The fix is the user's: add the project to Orca as a workspace, or choose another launcher (`claude-bg` or `tmux`). Then run `asterism session retry <position>`.

The Orca CLI comes from the environment variable `ORCA_CLI_COMMAND`, or is `orca-ide` on `PATH` when that is not set; Asterism never runs the bare name `orca`. `asterism doctor` reports what that resolves to; never run `orca` yourself to find out, because on a Linux desktop the bare name is also GNOME's screen reader (see `asterism-doctor`). When Orca is not running the command fails and the mail stays in the mailbox. The courier tries again after a growing wait and stops after a few failures in a row (see `asterism-sessions`). You can also set `launcher` in `.asterism/config.json` to `claude-bg`.

## After closing

The tab is closed when the task ends, and the conversation remains. When the position's Reuse is `resume`, the next task resumes the same conversation in a new tab with `claude --resume`.

## What not to do

Do not use `orca terminal send` to type into another session's prompt. Asterism never injects keystrokes.
