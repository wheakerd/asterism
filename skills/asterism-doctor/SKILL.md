---
name: asterism-doctor
description: Doctor - read-only checks of whether Asterism can run on this machine and in this project (Claude Code version, launchers and their fallback, position table, configuration, mailboxes, workspace trust, unattended permission prompts). Use it after setting up a project, before relying on position sessions, and first of all when a session does not spawn or a launcher fails.
---

# Doctor

`asterism doctor` answers one question: can Asterism's expected behavior run here? It only reads. It writes no file, installs nothing, starts no session and asks nothing of the network.

```bash
asterism doctor                          # this machine, and the project of the current session
asterism doctor --root <project root>    # another project
asterism doctor --json                   # the same report as JSON: ready, missing, warnings, checks
```

## Reading the result

Every check ends as `ready`, `missing` or `warning`, with what was observed and, when it is not ready, a `fix:` line. A check is `required` or `optional`.

- **Ready** means that no required check is `missing`. The exit code is 0 when the result is ready and 1 when it is not.
- A `warning`, and an optional check that is `missing`, do not change the result. Read them all the same.
- Outside a project only the machine is checked, and the last line says so.

Whether Orca or tmux is required depends on the project: only when a position's launcher reaches it from the environment the command runs in. `gh` and a systemd user session are never required.

Two checks are about what a script cannot do for the user:

- **Workspace trust**, required. `claude --bg` refuses to start a session in a workspace that was never trusted. `doctor` reads the one key in Claude Code's own configuration file that records it, reports nothing else from that file and never writes it. It decides by Claude Code's documented rule. Inside a git repository the record of the repository root counts: a project in a subfolder of a trusted repository is covered, and a record for a folder above the repository is not enough. Outside a repository the project or any folder above it counts. `missing` means no record covers the project: the user has to run `claude` in the project once and accept the trust prompt. A file that cannot be read is a `warning`.
- **Orca workspace**, listed only when a position opens in an Orca tab. The `orca-tab` launcher opens its tab in the Orca workspace that is the project or contains it, and falls back to a background session when there is none. Only the Orca CLI can tell, and `doctor` never runs it, so this is always a `warning` that says it was not checked. It is never `ready`. The user can see for themselves with `orca-ide worktree current` in the project folder.

Two more say how the project is set up to run without anybody stepping in. Neither is ever required:

- **Launcher fallback**: which launcher falls back to `claude-bg` for which positions when it cannot start a session here. A `warning` when `launcher_fallback` is `none` while a position uses another launcher.
- **Unattended prompts**: whether a position session refuses what would be a permission prompt (the default) or waits at it. A `warning` when prompting was turned back on, because a waiting session stops the chain.

## When to run it

- After `asterism init`. `init` prints the summary of the same checks, but its exit code is its own; `asterism doctor` is the one that says ready.
- Before work that depends on position sessions being spawned.
- When a session does not spawn, a launcher fails or a hook reports an error: run it before anything else, and before drafting a report with `asterism-issue`.

## What to do with a result that is not ready

Report it to the user, or to your superior by mail, with the `fix:` lines as they are printed.

- Something missing in the project (`.asterism/`, a configuration file, a mailbox): `asterism init --root <project root>` creates what is absent and overwrites nothing. You may run it.
- A problem in the position table: see `asterism-positions`.
- Anything outside the project is the user's decision: installing or updating a program, setting an environment variable such as `ORCA_CLI_COMMAND`, changing the machine, accepting the trust prompt, adding the project or a folder above it to Orca. Say what is missing and stop there. Never accept a trust prompt for the user and never edit Claude Code's configuration file.

## What not to do

- Never run `orca` or `/usr/bin/orca` to see what it is. On a Linux desktop that name is GNOME's screen reader, and it starts speaking. `doctor` reads the file instead of running it, and its report says what the name resolves to.
- Do not take ready as proof that sessions behave as designed. It is about prerequisites.
