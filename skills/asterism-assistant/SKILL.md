---
name: asterism-assistant
description: The assistant - the session the user has open. Check whether it is a background session, how to move it to the background, how to write the handoff note at the context limit. Use it as a session of the assistant position when the session starts, after /clear, or when asked to write the handoff note.
---

# The assistant

The session the user has open is the assistant. It passes the user's requests to the manager, tidied up or as they are, and relays the manager's replies to the user.

## At session start, or after /clear

SessionStart injects the position brief, which says whether this session is a background session. You can also check:

```bash
asterism assistant status        # "background": true means it is a background session
asterism assistant background    # when it is not, lists the official ways to move it to the background
```

## Moving to the background

A session has no interface for running slash commands itself, and Asterism does not type keystrokes into a terminal. The official ways are:

1. Ask the user to type `/bg` into the prompt. The session keeps running in the background; `claude attach <short ID>` brings it back.
2. After the user has exited the session, run `asterism assistant resume-bg <session ID>`.
3. Start with `asterism assistant start` next time: the assistant is a background session from the start, and the user is attached automatically.

When you find you are not a background session, tell the user about the first way and leave the decision to them.

## Passing work to the manager

```bash
asterism mail send --to manager --subject <subject> --body-file <file>
```

End the turn once it is sent. The manager's reply is delivered automatically: it wakes the session when idle, or arrives together with the user's next message. `asterism mail inbox` shows it too.

## At the context limit

The assistant does not retire. When usage reaches the threshold, the end of the turn brings a prompt asking for a handoff note:

```bash
asterism assistant handoff write --body-file <file>
asterism assistant handoff show
```

The note covers three things: the user's current goal; mail that was sent and not answered yet (id and subject); what to do next.

Two things can happen afterwards, and the note is picked up in both:

- Claude Code compacts on its own: the note is part of the summary instructions before the compaction and of the position brief after it.
- The user types `/clear`: the note is injected when the new session starts, and that session takes over the tasks the previous one held.

Rewrite the note when it goes stale, and run `asterism assistant handoff clear` when it is no longer needed.
