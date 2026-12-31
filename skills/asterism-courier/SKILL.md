---
name: asterism-courier
description: The courier - how mail reaches a session of the receiving position, how the session is picked, what happens when delivery fails. Use it to find out why a piece of mail did not arrive or who received it.
---

# The courier

The courier is a script, not a session. It runs every time mail is sent or replied to and every time a session's turn ends. The monitor also runs it on a timer.

```bash
asterism monitor once     # one manual pass: sync the registry, requeue timed-out mail, deliver
```

## How a session is picked

1. A reply goes to the session that sent the original task, or to the session that holds its place now (after `/clear`, for example). Another one takes it only if that one has retired.
2. A session of the position that is idle and has no open task.
3. When the position's Reuse is `resume`: the most recently closed session that is not retired is resumed.
4. A new session, while the position is below its session limit.
5. The idle session with the fewest open tasks.
6. Otherwise the mail stays in the mailbox until a session is free.

Retired and retiring sessions get no new mail. When a position has no session in service, a new task creates one.

## How mail gets into a session

| State of the session | What happens |
| --- | --- |
| busy | the mail is assigned, and the Stop hook hands it over when the turn ends |
| idle, with a mail waiter | the waiter claims the mail and wakes the session |
| idle, without a mail waiter | in a tab the `orca-tab` launcher created: `orca orchestration send`; a background session is stopped and resumed with the mail |
| closed, not retired | `claude --resume` with the mail (a background session: `claude --bg --resume <session ID>` and no other flag) |
| no session available | a new one is spawned |

The assistant is a session the user opened, so scripts never stop, restart or wake it, in an Orca terminal or anywhere else. Mail for the assistant wakes it when it is idle and its waiter is still there; otherwise the mail is delivered the next time the user speaks.

## Trace one piece of mail

```bash
asterism mail show <mail id>     # the box is in square brackets: new = unclaimed, cur = claimed, done = finished
```

The journal is `.asterism/journal.jsonl`; every delivery has an entry.

## Failed delivery

Mail that was delivered but never acknowledged is requeued after `ack_timeout_seconds`. After `max_attempts` deliveries the courier gives up and notifies the sending position. Both values are in `.asterism/config.json`.

When a session cannot be started or resumed, the mail waits in the mailbox and `asterism mail send` says why. The courier tries again after a growing wait, stops after `spawn_max_attempts` failures in a row, and tells the assistant; `asterism session retry <position>` starts it again once the cause is fixed. See `asterism-sessions`.
