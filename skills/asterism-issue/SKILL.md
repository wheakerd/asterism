---
name: asterism-issue
description: Quick Issue - report a problem in Asterism itself (a hook error, a courier or mailbox failure, a session that failed to spawn, a crashed asterism command) to Asterism's own repository. Use it when Asterism misbehaves - draft the report, then tell the user how to review and send it. Only the user can send.
---

# Quick Issue

When Asterism itself fails, a report can be filed in Asterism's own repository. This is for problems in the workflow tool: a hook error, mail that never arrived, a session that did not spawn, wake or close, an `asterism` command that crashed. It is not for problems in the project you are working on.

Two rules are fixed:

- **The user decides.** Whether a report is filed, and whether it is sent, is the user's decision. You draft; the user reviews and sends. No agent can send, and you must not try.
- **No confidential information.** A report is built from a fixed list of fields and nothing else.

## What is recorded

Asterism's own error paths record a problem when it happens: an exception in a hook or a command, a launcher that failed to spawn, resume or wake a session, a session that never started, mail the courier gave up on. Only the component, the kind of problem, the exception type, an exit code, and the file, line and function of each frame are kept. Messages, mail, paths and names are not.

```bash
asterism issue list            # what was recorded in this project, and the state of each: recorded, drafted, sent
```

## Draft

```bash
asterism issue draft           # the most recent problem nobody has looked at
asterism issue draft <id>      # a specific one
asterism issue draft --component courier --symptom mail-not-delivered    # something that was not recorded
asterism issue show <id>       # print a draft again
```

`draft` prints the complete text of the report, exactly as it would be sent, and the command the user runs to send it. Drafting is local and sends nothing.

A problem that was not recorded is described by picking a component and a symptom from the lists in `asterism issue draft --help`. There is no free-text field, on purpose.

## Then tell the user

Tell the user in the conversation:

1. that Asterism hit a problem, in one sentence of your own;
2. the report id, and that a draft is ready;
3. the command `draft` printed, for them to run in their own terminal:

```bash
ASTERISM_ROOT=<project root> <plugin root>/bin/asterism issue send <id>
```

That command shows the final text again, names the repository it goes to, and asks the user to type a four-digit code. Anything else cancels. If the user does not want to file it, leave it at that; `asterism issue discard <id>` forgets a report when they ask.

A position session with no user in front of it drafts the report and names the report id in its reply to its superior. The assistant passes it on to the user.

## Never

- Never run `asterism issue send`. It refuses outside an interactive terminal and inside an agent session. Do not work around that with a pseudo-terminal, tmux, `script`, `expect`, a changed environment, or by typing into a terminal.
- Never run `gh issue create` or `gh api` for this, and never open a new-issue URL. Opening a prefilled page already sends its content.
- Never add text to a report, and never edit `.asterism/issues/`. A report must not hold mail, task text, a transcript, a path, a project name, a host or user name, an email address, a token or a key.
- Never file on the user's behalf because they agreed in the conversation. Sending is something the user does themselves.
