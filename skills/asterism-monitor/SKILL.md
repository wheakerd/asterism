---
name: asterism-monitor
description: The monitor - a background process that checks mailboxes on a timer, syncs the registry and requeues timed-out mail. It starts by itself while there is work. Use it to inspect, stop or start the monitor.
---

# The monitor

The monitor loops over three jobs: sync the registry (a session whose process is gone is marked closed; a spawn that never became a session is dropped and its mail requeued), requeue mail that was not acknowledged in time, and run the courier.

Sending mail and every session's hooks already run the courier. The monitor is the process that does what only time moves on while every session is idle: the next try after a failed start, redelivery after a crashed session, closing a session whose scheduled close never ran, and telling a session's superior when `claude agents` lists that session as waiting.

## It starts by itself

Nobody has to start the monitor. After every delivery pass, and so whenever a session starts, a turn ends or mail is sent, Asterism starts one if there is such work and none is running. There is one per project. A monitor that was started this way exits when there has been no work for `monitor_idle_seconds` (60 by default).

`asterism monitor stop` is respected: after it, nothing starts a monitor in this project until `asterism monitor start`. Do not run `stop` unless the user asked for it. `monitor_autostart: false` in `.asterism/config.json` turns the automatic start off for good.

That notice repeats what the listing says and no more. When the listing names what the session waits for (`permission prompt`, `input needed`, `sandbox request`, `worker request`, `dialog open`), the notice quotes it and says what it means. A session listed as `blocked` without that is not necessarily at a permission prompt: one that ended its turn saying it could not go on is listed the same way. Look at the session (`claude attach <short ID>`, `claude logs <short ID>`) before assuming a prompt. A position session normally never waits at a permission prompt: it refuses the call instead (see `asterism-roles`).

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
