---
name: asterism-courier
description: The courier - how mail reaches a session of the receiving position, how the session is picked, what happens when delivery fails. Use it to find out why a piece of mail did not arrive or who received it.
---

# The courier

The courier is a script, not a session. It runs every time mail is sent or replied to and every time a session's turn ends. The monitor also runs it on a timer, and the monitor starts by itself while mail waits (see `asterism-monitor`).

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

Retired and retiring sessions get no new mail. Neither does a session that is `closing`: its task is over and its close is scheduled, which takes two or three seconds. Mail for it waits that long and is delivered right after the close, by the same process that closed it. When a position has no session in service, a new task creates one.

## How mail gets into a session

| State of the session | What happens |
| --- | --- |
| busy | the mail is assigned, and the session gets it between two tool calls (the PostToolBatch hook) or when its turn ends (the Stop hook). Its mail waiter leaves a running turn alone: what it handed over mid-turn would be held back until the turn has ended |
| idle, with a mail waiter | the waiter claims the mail and wakes the session |
| idle, without a mail waiter | in a tab the `orca-tab` launcher created: `orca orchestration send`; a background session is stopped and resumed with the mail |
| closing | the mail waits for the close, then the closed session is resumed with it, or another session takes it |
| closed, not retired | `claude --resume` with the mail (a background session: `claude --bg --resume <session ID>` and no other flag). Never while Claude Code still lists the session with a process: the mail waits and the next pass tries again |
| no session available | a new one is spawned |

The assistant is the user's session, and no session is started for its mail alone. Its waiter, which lives a day, wakes it when it is idle. Without a waiter: as a background session it is stopped and resumed with the mail like any other, and `asterism assistant start` keeps an attached user with it; one whose process is gone is resumed with the mail, also when nothing had reported its end: every delivery pass looks at the processes of the assistant's sessions first. An assistant the user opened whose process has ended is never resumed; when it had work pending it goes on as a background session by itself, and its mail reaches it there. In a terminal the user opened it is woken through Orca only when that terminal is certainly its own, and anywhere else the mail is delivered the next time the user speaks. A session that is handing the assistant position over gets nothing; the session that takes over does.

## Trace one piece of mail

```bash
asterism mail show <mail id>     # the box is in square brackets: new = unclaimed, cur = claimed, done = finished
```

The journal is `.asterism/journal.jsonl`; every delivery has an entry. Mail that waits has one entry when the wait starts and one more whenever its reason changes, with the reason in words: the position is on hold after a failed start, it is at its session limit, its session is being closed or has not stopped yet, or no session of the position is open (the assistant).

## Failed delivery

Mail that was delivered but never acknowledged is requeued after `ack_timeout_seconds`. After `max_attempts` deliveries the courier gives up and notifies the sending position. Both values are in `.asterism/config.json`.

When a session cannot be started or resumed, the mail waits in the mailbox and `asterism mail send` says why. The courier tries again after a growing wait and keeps trying for as long as mail waits; nobody has to start it again. The assistant is told once. `asterism session retry <position>` only makes the next try happen now. A delivery to a session that never started, or never came back, is not counted against `max_attempts`. See `asterism-sessions`.

## A task that is open and waits for nothing

A position session whose turn ends with a task open, no task out with a subordinate and no background command running would never be woken again. It is told so once and its turn goes on. If it ends the same way again without writing to its superior, hr sends the superior a notice: the task, the tool calls the session was refused, and the last thing it said. `asterism mail send --to <position> --session <session ID> --type notice ...` answers that very session.
