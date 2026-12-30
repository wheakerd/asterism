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
asterism hr list                                        # see which sessions exist
```

## Launchers

| Name | What it does |
| --- | --- |
| `claude-bg` | a `claude --bg` background session; list with `claude agents`, attach with `claude attach <short ID>` |
| `orca-tab` | runs in a new Orca tab; see `asterism-orca-tab` |
| `tmux` | a new tmux window |

When a position's Launcher is `auto`: inside Orca a new tab is opened, otherwise a background session.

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
