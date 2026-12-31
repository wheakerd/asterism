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
| closed | the process is gone, the conversation remains and can be resumed | yes, when the position's Reuse is `resume` |
| retired | retired | no |

A session flagged `retiring` is still finishing its current tasks but takes no new ones. A session "in service" is one that is neither retired nor retiring.

A background session is listed under its spawn token, marked "no session ID yet", until Claude Code's own ID for it is known; the entry is then renamed, and its mail goes with it. A spawn that fails or never becomes a session leaves no entry. `asterism hr list` also prints the positions whose sessions failed to start ("on hold"); see `asterism-sessions`.

## The journal

`.asterism/journal.jsonl` is append-only and records every event: registration, retirement, stationing, delivery, closing and so on.

Do not edit `registry.json` directly. To change a state, use the `asterism hr` subcommands; see `asterism-hr`.
