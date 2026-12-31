---
name: asterism-monitor
description: The monitor - a background process that checks mailboxes on a timer, syncs the registry and requeues timed-out mail. It starts by itself while there is work. Use it to inspect, stop or start the monitor.
---

# The monitor

The monitor loops over three jobs: sync the registry (a session whose process is gone is marked closed; a spawn that never became a session is dropped and its mail requeued), requeue mail that was not acknowledged in time, and run the courier.

Sending mail and every session's hooks already run the courier. The monitor is the process that does what only time moves on while every session is idle: the next try after a failed start, redelivery after a crashed session, closing a session whose scheduled close never ran, giving up on a session whose job Claude Code lists as failed, stopping a session that runs without the plugin's hooks, and telling a session's superior when `claude agents` lists that session as waiting for a person. It also runs while an assistant the user opened has work pending, so that a process that was killed is noticed within a pass and the work goes on in the background; it does not run for an assistant that sits idle.

## It starts by itself

Nobody has to start the monitor. After every delivery pass, and so whenever a session starts, a turn ends or mail is sent, Asterism starts one if there is such work and none is running. There is one per project. A monitor that was started this way exits when there has been no work for `monitor_idle_seconds` (60 by default).

`asterism monitor stop` is respected: after it, nothing starts a monitor in this project until `asterism monitor start`. Do not run `stop` unless the user asked for it. `monitor_autostart: false` in `.asterism/config.json` turns the automatic start off for good.

That notice repeats what the listing says and no more. It is sent only when the listing names what the session waits for (`waitingFor`: `permission prompt`, `input needed`, `sandbox request`, `worker request`, `dialog open`); the notice quotes it and says what it means. The state `blocked` alone is not reported: a session that has had no turn yet is listed that way, and so is one whose turn a hook kept going. A position session normally never waits at a permission prompt: it refuses the call instead, and when its turn ends with its task open, the end of that turn sees to it that its superior learns why (see `asterism-roles`).

```bash
asterism monitor status    # is it running, is the automatic start on, is there work
asterism monitor start     # start it yourself; it then stays until it is stopped
asterism monitor stop      # stop it, and keep it off in this project until `start`
asterism monitor run       # run in the foreground (for systemd or tmux)
asterism monitor once      # one pass only
```

The log is `.asterism/run/monitor.log`.

## The monitor inside each session

When a session starts and whenever its turn ends, it gets a mail waiter (`asterism hook wait-mail`) that watches for mail assigned to that session and wakes it when some arrives. The plugin's hooks manage it; there is nothing to start by hand.

## Running it permanently

The repository has a systemd user unit template, `systemd/asterism-monitor@.service`, with the install steps at the top of the file. It is not needed for the monitor to run. Whether to install it is the user's decision.

## What not to do

Do not write your own polling loop to watch a mailbox, and do not sleep while waiting for a reply. Mail is delivered to you.
