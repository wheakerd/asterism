---
name: asterism-monitor
description: The monitor - a background process that checks mailboxes on a timer, syncs the registry and requeues timed-out mail. Use it to start, stop or inspect the monitor.
---

# The monitor

The monitor loops over three jobs: sync the registry (a session whose process is gone is marked closed), requeue mail that was not acknowledged in time, and run the courier.

It is optional: sending mail and every session's hooks already run the courier. The monitor makes redelivery after a crashed session faster, and it notices sessions stuck on a permission prompt and tells their superior.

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
