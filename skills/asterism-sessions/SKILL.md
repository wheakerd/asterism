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
asterism session retry <position>                       # a shortcut: deliver the waiting mail now, not at the courier's next try
asterism hr list                                        # see which sessions exist, and which positions are on hold
```

## Launchers

| Name | What it does |
| --- | --- |
| `claude-bg` | a `claude --bg` background session; list with `claude agents`, attach with `claude attach <short ID>` |
| `orca-tab` | runs in a new Orca tab; see `asterism-orca-tab` |
| `tmux` | a new tmux window |

When a position's Launcher is `auto`: inside Orca a new tab is opened, otherwise a background session. Inside a background session `auto` is always a background session.

When the launcher chosen for a position cannot start a session because Orca knows no workspace that is the project or contains it, or because Orca or tmux is missing or not running, the session is started with `claude-bg` instead. The assistant is told once, the chosen launcher is tried again at every start, and the fallback ends by itself when it works. `launcher_fallback: none` in `.asterism/config.json` turns that off. A launcher named with `--launcher` has no fallback.

## Session IDs

Claude Code assigns the ID of a background session itself. Such a session is spawned under a spawn token and shows in `asterism hr list` under that token, marked "no session ID yet", until its real ID is known; that takes a moment at most. Use the ID `asterism hr list` shows, never one you made up. A session in an Orca tab or a tmux window keeps the ID it was started with. A closed background session is resumed with `claude --bg --resume <session ID>` and no other flag, because any flag makes Claude Code start a copy under a new ID; `asterism session resume` does that for you.

## When a session cannot be started

The mail stays in the position's mailbox, and nothing is left in the registry. `asterism mail send` prints why and what to do, and the assistant gets a notice.

- The workspace was never trusted (`claude --bg` refuses it), Orca knows no workspace that is the project or contains it, a command is missing, or the launcher's program is not running: these are conditions of the environment. They are not recorded as problems in Asterism. For all but the first, `claude-bg` stands in (see Launchers). An untrusted workspace is the one thing only the user can fix: they run `claude` in the project once and accept the trust prompt. `asterism doctor` checks that beforehand.
- Anything else is recorded as a problem in Asterism itself (see `asterism-issue`).

The courier does not try again on every delivery. It waits `spawn_retry_seconds` (60 by default), twice as long after every further failure up to the `spawn_max_attempts`-th (5 by default), and then keeps trying at that interval for as long as mail waits. Nobody has to run anything; `asterism session retry <position>` only makes the next try happen now. A session that fails to resume `spawn_max_attempts` times in a row for a reason of its own is retired, and a new session takes its mail.

A launcher that reports success has shown nothing yet. `claude --bg --resume` exits with 0 for a conversation Claude Code no longer has, and the job fails a few seconds later. So a start counts only when the session's own SessionStart arrives. Meanwhile `asterism hr sync`, which the monitor runs, reads `claude agents --json --all`: a job listed as `failed` is a failed start of the session's own (not a problem in Asterism, and tried again at once, because a failed job costs nothing), and a background session that has a process and never sends its SessionStart runs without the plugin, so it is stopped. Mail that was claimed for a session that never came is put back without counting as a delivery.

A start you run by hand (`asterism session spawn`, `asterism session resume`) is never counted: when it fails you see why, and the position is not put on hold.

## Closing

When a session's task is over, it is `closing` for two or three seconds and then closed. While it is closing it gets no mail and cannot be resumed; mail for it is delivered right after the close. The close stops the session only if nothing took it up again in the meantime. `asterism session close` goes the same way.

A session's background commands end with it. `claude stop` ends the session's process and would leave its background shell commands running; a position session is started with `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1`, so Claude Code ends them with it, and the close then ends what is still left of the session's own process tree: a process that was below the session's process when the close began, is still alive, and carries the session's job directory or session ID in its environment. Nothing is found by a name or a command line.

What detached itself is left running. A process started with `nohup setsid <command> >/dev/null 2>&1 &` is no longer part of the session's process tree, and the close does not touch it; the journal notes it once (`left-running`, with its process ID and command name). That is how a session starts something that has to keep running after it, a server another position will use: detached, and named in its reply. Ending it later is up to whoever no longer needs it.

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

A position session never waits at a permission prompt, because nobody is there to answer: what would prompt is refused, and the session goes on or tells its superior by mail what it needs (see `asterism-roles`). Nothing is granted by that. `unattended_prompts: ask` in `.asterism/config.json` turns it back to prompting, and so does `permissions.denyInsteadOfPrompting: false` in `.asterism/claude-settings.json`; a session then waits until somebody answers. To let position sessions run a command, the user adds an allow rule to `.asterism/claude-settings.json`. That is the user's decision; do not edit that file on your own.

## What not to do

Do not use a subagent in place of a subordinate position's session. Do not type into another session's terminal; to make it do something, send mail.
