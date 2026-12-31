---
name: asterism-mailbox
description: Mailboxes - send mail to a superior or subordinate position, list a mailbox, read a piece of mail, acknowledge it. Use it to give another position a task or a notice.
---

# Mailboxes

Every position has one mailbox. Mail is addressed to a **position**; the courier picks one of that position's sessions and delivers it there.

## Send

```bash
asterism mail send --to <position> --subject <subject> --body "<text>"
asterism mail send --to <position> --subject <subject> --body-file <file>
asterism mail send --to <position> --subject <subject> --type notice --body "<text>"   # a notice needs no reply
asterism mail send --to <position> --session <session ID> --type notice --subject <subject> --body "<text>"
```

- Mail only goes to your direct superior, a direct subordinate, or hr.
- The text can go into the command itself. For a long body, write it to a file with your file tool and pass `--body-file`; `--body-file -` reads standard input. A position session that is refused the file uses `--body`.
- The default type is task: the receiving session has to reply when the work is done.
- `--session` names one session of the receiving position: a notice about a task goes to the session that holds it. Without it the courier picks.
- The command prints the mail id and what the courier did with it (spawned, resumed, assigned and so on).
- After sending a task, end the turn. The reply is delivered into your session by itself.

## Receive

Mail is delivered into the session automatically: as the first prompt when the session starts, between two tool calls while a turn runs, when a turn ends, or by waking the session when it is idle. Do not poll the mailbox and do not sleep: mail never arrives while a command runs, so a command that waits for it only holds it back, and it is refused.

```bash
asterism mail open             # tasks you have claimed and not replied to yet
asterism mail show <mail id>   # the full text of one piece of mail
asterism mail inbox            # unfinished mail in your position's mailbox
asterism mail ack <mail id>    # acknowledge receipt (a turn that ends normally acknowledges too)
```

## Reply

See `asterism-reply`.

## Calling by hand

Outside a session, name the position with `--as <position>`, for example `asterism mail inbox --as manager`.
