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
3. Do what belongs to your position yourself. Send the rest to a subordinate: `asterism mail send --to <subordinate position> --subject <subject> --body-file <file>`.
4. End the turn once the mail is sent. Replies are delivered to you automatically. Do not poll and do not sleep.
5. When every subordinate has replied, combine the results and reply to your superior: `asterism mail reply <task id> --body-file <file>`. The reply ends the task.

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
- A session whose context usage reaches the threshold, or that is compacted, retires when its current tasks are finished. Put everything the next session needs into the reply before that.

## When a tool call is refused

A position session runs unattended: nobody is there to answer a permission prompt. A tool call that would need approval is refused instead of asked, and the refusal says so ("Refused, not asked"). Nothing waits, and nobody is going to approve it later.

- Do not repeat the same call, and do not try to get the refused action done through another tool or command.
- Go on without it if the task itself can be done without that action.
- If it cannot, tell your superior by mail exactly what you need: the tool, the exact command or path, and why. Then end the turn. The request travels up to the assistant, and the user decides whether to allow it.
- Never try to change permission settings yourself.

The assistant is the session the user talks to and keeps its ordinary prompts.
