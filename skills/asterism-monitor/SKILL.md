---
name: asterism-monitor
description: The monitor - a background process that checks mailboxes on a timer, syncs the registry and requeues timed-out mail. Use it to start, stop or inspect the monitor.
---

# The monitor

The monitor loops over three jobs: sync the registry (a session whose process is gone is marked closed; a spawn that never became a session is dropped and its mail requeued), requeue mail that was not acknowledged in time, and run the courier.

It is optional: sending mail and every session's hooks already run the courier. The monitor makes redelivery after a crashed session faster, and it tells a session's superior when `claude agents` lists that session as waiting.

That notice repeats what the listing says and no more. A session listed as `blocked` is not necessarily at a permission prompt: one that ended its turn saying it could not go on is listed the same way. Look at the session (`claude attach <short ID>`, `claude logs <short ID>`) before assuming a prompt.

```bash
asterism monitor status    # is it running
asterism monitor start     # start it in the background
asterism monitor stop      # stop it
asterism monitor run       # run in the foreground (for systemd or tmux)
asterism monitor once      # one pass only
```

The log is `.asterism/run/monitor.log`.

## The monitor inside each session

When a session starts and whenever its turn ends, it gets a mail waiter (`asterism hook wait-mail`) that watches for mail assigned to that session and wakes it when some arrives. The plugin's hooks manage it; there is nothing to start by hand.

## Running it permanently

The repository has a systemd user unit template, `systemd/asterism-monitor@.service`, with the install steps at the top of the file. Whether to install it is the user's decision.

## What not to do

Do not write your own polling loop to watch a mailbox, and do not sleep while waiting for a reply. Mail is delivered to you.
