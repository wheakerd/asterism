---
name: asterism-registry
description: The registry - which sessions each position has, whether they are in service, busy or idle, and how full their context is. Use it to find out whether a position has a usable session right now.
---

# The registry

The registry records, for every session, its position, state, activity, context usage and whether it is stationed. The file is `.asterism/registry.json`. hr, which is automation, maintains it, and session hooks register sessions automatically, so nothing has to be registered by hand.

```bash
asterism hr list                         # every session
asterism hr list --position supervisor   # one position
asterism hr list --json                  # machine-readable, including stationing and positions on hold
asterism hr sync                         # check it against `claude agents --json`
```

## States

| State | Meaning | Takes new tasks |
| --- | --- | --- |
| starting | spawned or resumed, not fully started yet | yes |
| live | the process is running | yes |
| closing | its task is over and its close is scheduled; the process still runs for two or three seconds | no; mail for it waits and is delivered right after the close |
| closed | the process is gone, the conversation remains and can be resumed | yes, when the position's Reuse is `resume` |
| retired | retired | no |

A session flagged `retiring` is still finishing its current tasks but takes no new ones. A session "in service" is one that is neither retired nor retiring.

For the assistant's sessions `asterism hr list` looks at the process on record before it prints: a session whose process is gone is listed as `closed`, also when no hook ever reported its end.

A background session is listed under its spawn token, marked "no session ID yet", until Claude Code's own ID for it is known; the entry is then renamed, and its mail goes with it. A spawn that fails or never becomes a session leaves no entry and no file. `asterism hr list` also prints the positions whose sessions failed to start ("on hold", with the time of the next try) and the launchers that `claude-bg` stands in for ("fallback"); see `asterism-sessions`.

`closed_reason` is the reason a session was closed for (`task finished`, `closed by script`, `stopped to be woken`, `process gone`, `did not come back (...)`); what Claude Code reported when the process ended is `end_reason`. `refusals` lists the tool calls a position session was refused and has not told its superior about yet. The journal's `reaped` line says what a close ended of the session's own processes, and `left-running` names a process that had detached itself and was left alone.

## The journal

`.asterism/journal.jsonl` is append-only and records every event: registration, retirement, stationing, delivery, closing and so on.

Do not edit `registry.json` directly. To change a state, use the `asterism hr` subcommands; see `asterism-hr`.
