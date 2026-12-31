---
name: asterism-sessions
description: Spawning, reusing, stationing and closing sessions - open a new session for a position, resume a closed one, keep one in place. Use it when position sessions have to be managed by hand; normally the courier does all of it.
---

# Sessions: spawn, reuse, station, close

Normally nothing here is done by hand: send mail to a position and the courier resumes or creates a session. The commands below are for stepping in manually.

```bash
asterism session spawn <position>                       # spawn a new session for a position
asterism session spawn <position> --launcher orca-tab   # choose how it is opened
asterism session resume <session ID> --prompt <prompt>  # resume a closed session that is not retired
asterism session close <session ID>                     # close the process; the conversation remains
asterism session retry <position>                       # after failed starts: forget them and deliver the waiting mail now
asterism hr list                                        # see which sessions exist, and which positions are on hold
```

## Launchers

| Name | What it does |
| --- | --- |
| `claude-bg` | a `claude --bg` background session; list with `claude agents`, attach with `claude attach <short ID>` |
| `orca-tab` | runs in a new Orca tab; see `asterism-orca-tab` |
| `tmux` | a new tmux window |

When a position's Launcher is `auto`: inside Orca a new tab is opened, otherwise a background session. Inside a background session `auto` is always a background session.

## Session IDs

Claude Code assigns the ID of a background session itself. Such a session is spawned under a spawn token and shows in `asterism hr list` under that token, marked "no session ID yet", until its real ID is known; that takes a moment at most. Use the ID `asterism hr list` shows, never one you made up. A session in an Orca tab or a tmux window keeps the ID it was started with. A closed background session is resumed with `claude --bg --resume <session ID>` and no other flag, because any flag makes Claude Code start a copy under a new ID; `asterism session resume` does that for you.

## When a session cannot be started

The mail stays in the position's mailbox, and nothing is left in the registry. `asterism mail send` prints why and what to do, and the assistant gets a notice.

- The workspace was never trusted (`claude --bg` refuses it), Orca does not know the project as a workspace, or a command is missing: these are conditions of the environment. They are not recorded as problems in Asterism, and the fix is the user's. `asterism doctor` checks the first and the last beforehand.
- Anything else is recorded as a problem in Asterism itself (see `asterism-issue`).

The courier does not try again on every delivery. It waits `spawn_retry_seconds` (60 by default), twice as long after every further failure, and stops after `spawn_max_attempts` failures in a row (5 by default). When the cause is fixed, run `asterism session retry <position>`.

## Reuse

The Reuse column of the position table decides how a new task finds a session: `resume` first resumes a session of the position that is not retired; `new` opens a new session for every new task. A reply always goes back to the original session.

## Stationing

A superior can station a position, so that its sessions stay open after their tasks end:

```bash
asterism hr station <position> --by <your position>
asterism hr unstation <position>
```

## Permissions

Every position session starts with the project-level settings file `.asterism/claude-settings.json`, passed through `--settings`. By default it leaves the permission mode alone and only allows the `asterism` command. The Permission mode column of the position table can set a mode per position.

## What not to do

Do not use a subagent in place of a subordinate position's session. Do not type into another session's terminal; to make it do something, send mail.
