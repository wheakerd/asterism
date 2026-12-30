---
name: asterism-reply
description: Reply to the superior - send the result back to the position that gave the task, which also finishes the task. Use it when a task is done.
---

# Reply to the superior

```bash
asterism mail reply <task id> --body-file <file>
```

- The reply goes to the mailbox of the sending position, and preferably to the very session that sent the task, since that one has the context. Another session of that position takes it only if the original one has retired.
- The reply finishes the original task. A session with no open task left may be closed when its turn ends.
- A task can be replied to once. To add something later, send a notice: `asterism mail send --to <superior> --type notice ...`.

## What goes into a reply

- The outcome: what is done and what is not.
- The evidence: which files changed, which checks ran and how they came out.
- What is left: anything the superior still has to decide or follow up.

The superior cannot see your session. The reply is the only way it learns what happened.

## Lost the id?

```bash
asterism mail open
```

This lists the tasks the current session has not replied to yet.
