---
name: asterism-hr
description: The hr position - the automated position that keeps the registry. Use it to station a position or withdraw that, to retire a session, or to add a position.
---

# hr

hr is a system position: scripts run it, it has a mailbox, and it uses no model session. There are two ways to use it.

## Run the commands

```bash
asterism hr station <position> --by <your position>      # station it: its sessions stay open after their tasks end
asterism hr station <position> --session <session ID>    # station one session only
asterism hr unstation <position>                         # withdraw the station order
asterism hr retire <session ID> --reason <reason>        # retire a session
asterism hr add-position <name> --parent <superior> --duty <duties>
asterism hr list
```

## Send hr mail

Without Bash access, send the hr mailbox a piece of mail whose body is JSON. hr executes it deterministically and replies with the result:

```bash
asterism mail send --to hr --subject "station" --body '{"action": "station", "position": "lead"}'
```

Supported values of `action`:

| action | Fields |
| --- | --- |
| `station` | `position`, optional `session` |
| `unstation` | `position`, optional `session` |
| `retire` | `session`, optional `reason` |
| `add-position` | `name`, `duty`, optional `parent` (default: the sending position), `cap`, `after`, `reuse` |
| `list` | optional `position` |

When the body is not JSON, hr replies with the usage. It does not guess what you meant.

## Stationing

Stationing only guarantees that a session is not closed when its task ends. A stationed session still retires when it reaches the context threshold or is compacted. Stationing is recorded on the position, so after that retirement the next session created for the position is stationed too.
