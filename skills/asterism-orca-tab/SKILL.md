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

When the project is not a workspace of its own but lies inside one, Orca answers `selector_not_found` to that. Asterism then asks Orca which workspace contains the project (`orca worktree current`, run in the project folder; it only reads) and opens the tab there, with the session started in the project folder:

```text
orca terminal create --worktree path:<workspace folder> --title ... --command "env -C <project root> claude --session-id <ID> ..." --json
```

The terminal handle it returns is stored in the registry and used later to close the tab (`orca terminal close --terminal <handle>`) or to wake an idle session (`orca orchestration send --to <handle>`). Only a handle that this command returned is ever used: Asterism never sends to a terminal it did not create, and never takes a handle from the environment.

When Orca wakes a session this way, it asks the session to run `orca-ide orchestration check`, which prints the message. A session in an Orca tab is allowed exactly that command; run it as Orca gives it. Nothing else of the Orca CLI is allowed in a position session.

## The project has to be, or lie inside, a workspace Orca knows

Orca opens a tab only in a workspace it knows. A project that is one, or that lies in a subfolder of one, gets its tabs. For a project no workspace contains, no tab opens. That is a condition of the environment, not a problem in Asterism, and the work does not stop for it: the session is started as a background session (`claude-bg`) instead, and the assistant gets one notice that says why and what removes the cause. `asterism doctor` cannot check it, because it never runs the Orca CLI, and says so in a warning. To get tabs, the user adds the project, or a folder above it, to Orca as a workspace; the `orca-tab` launcher is tried again at every start, so nothing else has to be done. With `launcher_fallback: none` in `.asterism/config.json` there is no stand-in: the mail waits and the courier keeps trying.

The Orca CLI comes from the environment variable `ORCA_CLI_COMMAND`, or is `orca-ide` on `PATH` when that is not set; Asterism never runs the bare name `orca`. `asterism doctor` reports what that resolves to; never run `orca` yourself to find out, because on a Linux desktop the bare name is also GNOME's screen reader (see `asterism-doctor`). When Orca is not running, or its CLI is missing, the same happens: the session starts as a background session instead (see `asterism-sessions`). You can also set `launcher` in `.asterism/config.json` to `claude-bg`.

## After closing

The tab is closed when the task ends, and the conversation remains. When the position's Reuse is `resume`, the next task resumes the same conversation in a new tab with `claude --resume`.

## What not to do

Do not use `orca terminal send` to type into another session's prompt. Asterism never injects keystrokes.
