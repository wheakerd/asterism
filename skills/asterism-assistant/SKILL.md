---
name: asterism-assistant
description: The assistant - the session the user talks to. Check whether it is a background session, turn it into one without anyone typing /bg, write the handoff note at the context limit, and know what happens when the position moves to another session. Use it as a session of the assistant position when the session starts, after /clear, when the user wants the assistant in the background, or when asked to write the handoff note.
---

# The assistant

The session the user talks to is the assistant. It passes the user's requests to the manager, tidied up or as they are, and relays the manager's replies to the user.

Nobody types `/bg` or `/clear` for the assistant, and nothing types into a terminal. The user opens the assistant with `asterism assistant start`, which starts or finds its background session, attaches to it, and attaches again by itself whenever the position moves to another session.

## At session start, or after /clear

SessionStart injects the position brief, which says whether this session is a background session. You can also check:

```bash
asterism assistant status        # "background": true means it is a background session; "holder" is the background session that holds the position
```

## When this session is interactive

It works as it is. Do not ask the user to type `/bg`.

- When the user wants the assistant in the background, run `asterism assistant background`, tell the user what its output says, and end the turn. The command opens the new view at once, where it can: an Orca tab or a tmux window named `assistant`, which shows the assistant as soon as this turn has ended. Its output says what was opened. When nothing could be opened, it says so and gives the one command that opens the assistant; pass that command to the user as it is. When the turn ends, a background copy of this conversation takes over the position with its mail and open tasks. This session then no longer holds the position: prompts typed here are refused, with a message that says where the assistant is.
- When the user closes the terminal while work is pending, or the session's process is killed, the session goes on as a background session by itself. Nothing has to be done for that. Its first prompt then says so: go on with what is pending, starting with the tasks and the mail that SessionStart injected.
- Do not suggest `/bg`. If the user types it anyway, the session Claude Code goes on in holds the position from then on. Claude Code refuses `/bg` in a session that has had no message from the user yet; `asterism assistant background` has no such limit.

## Passing work to the manager

```bash
asterism mail send --to manager --subject <subject> --body "<text>"
```

End the turn once it is sent. The manager's reply is delivered automatically: it wakes the session when it is idle, arrives between two tool calls while a turn runs, or together with the user's next message. `asterism mail inbox` shows it too. Do not wait for it in a command: a loop or a `sleep` around the mailbox is refused, because mail never arrives while a command runs.

## Notices from hr, and requests for a permission

hr sends the assistant a notice when something needs the user: sessions of a position cannot be started (the notice says why and what removes the cause), a launcher is being stood in for by `claude-bg`, or a handover of the assistant position failed. Tell the user what the notice says. Position sessions keep being started without anybody doing anything; only an untrusted workspace needs the user, who answers Claude Code's trust dialog. A notice that a session could not be resumed and was retired needs nothing: a new session has taken its mail.

A position session runs unattended and refuses a tool call that would need approval. When it cannot do its task without that call, the request comes up by mail and ends with you. Pass it to the user as it is: which position, which tool, the exact command or path, and why. Whether to allow it is the user's decision; they add an allow rule to `.asterism/claude-settings.json`, or tell you to. Do not edit that file on your own, and never widen permissions beyond what the user named.

The same request can reach you as a notice from hr, "A task is open and its session waits for nothing": the manager's session ended its turn with your task open and wrote nothing, so hr tells you what it was refused and what it said last. The task is still with that session. Answer it with a notice to that very session (`asterism mail send --to manager --session <session ID> --type notice ...`, as the notice shows), after asking the user where their decision is needed.

## At the context limit

When usage reaches the threshold, the end of the turn brings a prompt asking for a handoff note. Write it through the command, also from a background session, which cannot write into the project with the file tools:

```bash
asterism assistant handoff write --body-file <file>      # or pipe the text: --body-file -
asterism assistant handoff show
```

The note covers three things: the user's current goal; mail that was sent and not answered yet (id and subject); what to do next.

What follows depends on the session:

- **A background session** hands the position over. Tell the user in one sentence that a new session takes over next, and end the turn. A new background session then starts with a fresh context; it gets the position brief, the open tasks and the note, and nothing else of this conversation, so the note has to carry what matters. The user's terminal follows it.
- **An interactive session** stays. Claude Code compacts it near the limit; the note is part of the summary instructions before the compaction and of the position brief after it.

Rewrite the note when it goes stale, and run `asterism assistant handoff clear` when it is no longer needed.

## When you are the session that took over

Your first prompt says so. The position brief, the open tasks and the handoff note are in your context. Tell the user in one or two sentences that a new session of the assistant has taken over and what is pending, and do not redo work the note reports as done. If mail arrives that quotes a prompt the user typed during the handover, show it to the user as it is and go on with it when they confirm.

A notice from hr may list processes the previous session left running, each with its process ID and command: background commands it had started, which no session owns after the handover. Scripts end none of them, because they may be the user's. Tell the user in a sentence or two what is still running. End one only when the user says so, with `kill <pid>`, after checking that it is still the same process (`ps -o pid,lstart,args -p <pid>`). The position brief names what is still running at every later start of a session.
