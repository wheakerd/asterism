---
name: asterism-retire
description: Automatic session retirement - a session whose context usage reaches 80%, or that is compacted, is closed after its task and takes no new work. Use it to understand why a session was closed and when a session retires.
---

# Automatic session retirement

## The rules

- A session whose context usage reaches the threshold (80% by default), or that has been compacted, is marked **retiring**.
- A retiring session finishes the tasks it holds (a compaction in the middle of a task is acceptable) but takes no new ones.
- Once all its tasks are replied to, the session **retires** and is closed. A retired session is never resumed.
- Nobody replaces it at that moment. The courier creates a new session the next time the position gets a task.
- The assistant does not retire like a position session: the user talks to it, so its position stays held. As a background session it writes a handoff note at the limit and a new background session takes the position over; in a terminal the user opened, Claude Code compacts it and the handoff note is put back. See `asterism-assistant`.

## Sessions that are not retired

A session whose task is over (no unanswered task left) and that is not stationed is closed, which is not retirement: the conversation remains, and when the position's Reuse is `resume` the next task resumes it. A position whose After task is `keep` is not closed.

## How usage is computed

The Stop hook computes it at the end of every turn: the input tokens of the last request in the transcript, divided by the auto-compact window. The window is taken in this order: `context_limit_tokens` in `.asterism/config.json`; the environment variable `CLAUDE_CODE_AUTO_COMPACT_WINDOW`; 400K when the model window is 1M or more, otherwise the model window.

If the compaction window was changed with `/autocompact`, put the real value into `context_limit_tokens`, or the percentage will be off.

## Look and adjust

```bash
asterism hr list                      # the ctx% column and the "retiring" flag
asterism hr retire <session ID>       # retire a session by hand
```

The threshold is `retire_pct` in `.asterism/config.json`.

## For the session itself

When you read "This session has just been compacted", or are told you are retiring: finish the tasks you hold as usual, and put everything that is needed later into your reply. The session that takes over cannot see your context.
