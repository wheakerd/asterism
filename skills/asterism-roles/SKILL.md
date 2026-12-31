---
name: asterism-roles
description: How each position (assistant, manager, supervisor, lead, staff) works - splitting a task, handing parts to subordinates, waiting for replies, replying to the superior. Use it in an Asterism project when a task arrives or when work has to be handed out.
---

# How the positions work

Positions work together through **separate sessions and mail**. Do not use a subagent (the Agent or Task tool) in place of a subordinate position: to hand out work, send mail.

Run `asterism whoami` first to see your position, your superior, your subordinates and your open tasks.

## One round of work, for any position

1. A task arrives, either as the first prompt of the session or as mail delivered later.
2. Judge its size. A task that would visibly inflate the context of a single session gets split, and each part should be something that can be checked on its own.
3. Do what belongs to your position yourself. Send the rest to a subordinate: `asterism mail send --to <subordinate position> --subject <subject> --body "<text>"`.
4. End the turn once the mail is sent. The reply is delivered into your session by itself and wakes it. Do not poll and do not sleep: mail reaches a session at the end of its turn or between two tool calls, never while a command runs, so a command that waits for it (a loop, `sleep`, a watcher left in the background) only holds the reply back, and it is refused.
5. When every subordinate has replied, combine the results and reply to your superior: `asterism mail reply <task id> --body "<text>"`. The reply ends the task.

The text goes into the command itself. `--body-file <file>` reads a longer one from a file you wrote with your file tool; when writing that file is refused, use `--body`.

## A task is never left open silently

Your superior cannot see your session. What you write in your own conversation is read by nobody; only mail arrives. So a turn must not end with a task open and nothing on its way to you:

- When the task is done, reply.
- When it cannot be done, or you have a question, reply with exactly that. A reply that says what is missing is a good reply.
- When you are waiting for a subordinate, that is fine: its reply wakes you.

If a turn ends otherwise, you are told once, with the exact command, and the turn goes on. If it ends the same way again, your superior gets a notice from hr with the task, the tool calls you were refused and the last thing you said.

## Who does what

| Position | Receives | Does |
| --- | --- | --- |
| assistant | the user's request | passes it to the manager, tidied up or as it is, and relays the manager's reply to the user |
| manager | a request from the assistant | understands it, splits it by feature, sends each part to the supervisor whose duties match, combines the replies and replies to the assistant |
| supervisor | a feature area from the manager | splits it the way feature branches are split, one piece of mail per feature, sends them to leads, combines the replies and replies to the manager |
| lead | one feature | sends several pieces of mail to staff when the feature can move in parallel (one staff session each), otherwise just one; checks the result and replies to the supervisor |
| staff | one concrete task | implements it, tests it and replies to the lead |

## Writing a task

A session with no context at all should be able to start from the mail alone: the goal, the scope, which files may change, how the result is checked, and what to bring back.

## Keep in mind

- Mail only goes to a direct superior or a direct subordinate. To reach further, ask your superior to pass it on.
- A session with unanswered tasks is not closed. Once everything is answered it may be closed, which is normal.
- A background command you started ends with your session. Something that has to keep running after it, a server another position will use, has to be started detached (`nohup setsid <command> >/dev/null 2>&1 &`) and named in your reply, with what it is and how to stop it.
- A session whose context usage reaches the threshold, or that is compacted, retires when its current tasks are finished. Put everything the next session needs into the reply before that.

## When a tool call is refused

A position session runs unattended: nobody is there to answer a permission prompt. A tool call that would need approval is refused instead of asked, and the refusal says so ("Refused, not asked"). Nothing waits, and nobody is going to approve it later.

- Do not repeat the same call, and do not try to get the refused action done through another tool or command.
- Go on without it if the task itself can be done without that action.
- If it cannot, tell your superior by mail exactly what you need: the tool, the exact command or path, and why. Put it into the command itself: `asterism mail reply <task id> --body "<text>"`. Then end the turn. The request travels up to the assistant, and the user decides whether to allow it.
- That mail is never refused: `asterism` commands are allowed in a position session. Do not write the text into a file first; in a mode that asks for approval, writing the file is refused as well.
- A position session has no user. Where a refusal says to tell the user, or to stop, the one to tell is your superior, by mail. Writing that mail is not a retry of the refused call.
- Never try to change permission settings yourself.

The assistant is the session the user talks to and keeps its ordinary prompts.
