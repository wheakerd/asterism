# Asterism design notes

**English** | [简体中文](design.zh-CN.md)

This document explains why Asterism is built the way it is: which existing mechanisms it uses, which it leaves out, how a few inference orders were decided, and which behaviors have not been verified in real sessions yet. Code comments and the README that say "see the design notes" point here.

Environment at the time of writing: Fedora 45 (Linux x86_64), Claude Code 2.1.352, Orca 1.4.326, GitHub CLI 2.104.0.

Every conclusion has one of three sources, marked in the text:

| Marker | Meaning |
| --- | --- |
| [measured] | seen first-hand on the development machine, through read-only commands or the automated tests |
| [docs] | the official Claude Code documentation at `code.claude.com/docs` (read on 2026-12-29; the pages on hooks, permissions, settings and agent view again on 2026-12-30) or the `--help` text of a command |
| [unverified] | the documentation is unclear, or confirming it needs a real session. No real session was started during development; these paths were only tested with stubs |

What a session does after it has really been spawned, woken or closed was tried with real sessions on 2026-12-31; the results, the defects found and what is still unverified are in section 9. The defects are fixed in the code since then. The fixes were tested with stubs that behave the way Claude Code was measured to, and were re-verified with real sessions on 2026-12-31 (9.1). What that re-verification found (9.2, N1 to N5) is fixed in the code since then, and position sessions were changed so that nobody has to step in for them: failed starts are retried without end, another launcher stands in, a permission prompt is refused instead of waited at, and the monitor starts by itself (3.5, 3.7, 3.8, 6). Those changes are tested with stubs only. None of them has been run with real sessions yet.

Since then the assistant was changed so that the user never types `/bg` or `/clear` for it (section 5). That was built with real sessions at hand: every new path ran at least once, on 2026-12-31, and what those runs showed, with what is still unverified, is in 9.3.

## 1. Overall design

### 1.1 Shape

Asterism is a Claude Code plugin plus a command-line tool, `asterism`, that also works on its own. It uses only the Python 3 standard library.

- The backbone is built here: file mailboxes, the registry, hook handlers.
- The life cycle of sessions is left to existing tools: Claude Code background sessions (`claude --bg`, `claude stop`, `claude --resume`), Orca terminals (`orca terminal create`, `orca terminal close`) and tmux.
- Positions are data, not code. `POSITIONS.md` in the project root is the single source of positions, and the scripts only act on what the table says.
- Positions work together through separate sessions and mail, not through subagents.

### 1.2 Existing mechanisms that were not adopted

| Mechanism | Why it is not the backbone |
| --- | --- |
| Orca orchestration (`orchestration send`, the worker tree) | Mail is addressed by Run, Dispatch and terminal handle; there is no notion of a position. The mapping "send to the manager mailbox and let the courier pick an idle session" has to be built either way. The guide bundled with Orca 1.4.326 states no limit on how deep workers may start workers, and the argument does not need one: a worker tree is tied to one Run and to Orca being open. In the requirements Orca is an optional way to open sessions, so the backbone must not stop working when Orca is closed |
| Orca's `orchestration worker-start` | It puts the session into Orca's Run and Dispatch system, where it has to report the Orca way. That is a second system next to the position mailboxes |
| Claude Code cross-session messaging (`SendMessage`, `ListAgents`) | These are tools the model calls, not a script interface. There is no durable mailbox, so nothing can be sent while the receiving session is gone. Sessions that keep answering each other are throttled, and a person has to type something before it resumes [docs]. That is fatal for an unattended flow |
| Writing to another session's inbox socket | The documentation only describes a script writing to its own session's socket; the format of a message line is not published [unverified] |
| Channels | A research preview. The session has to be started with `--channels`, and a self-built channel is not on the official allowlist [docs] |
| Agent Teams | Teammates hang under one lead session. It is a team mechanism inside a single session, which does not match "positions work through separate sessions" |
| Claude Code's `Monitor` tool | The model calls it, and it stops when the session goes to the background or restarts [docs] |
| `inotify` | The Python standard library has no binding for it; it would take ctypes or installing `inotify-tools`. Scanning a few directories once a second costs next to nothing, so polling is used |
| The standard library's `mailbox.Maildir` and the RFC 5322 format | The reader is an agent, not a mail client, and a piece of mail carries structured fields such as who claimed it, when it was acknowledged and its task state. JSON is more direct. Only the Maildir directory convention is borrowed (`tmp -> new -> cur`, plus a `done`) |
| Orca's task DAG (`task-create --deps`) | Splitting work is each position session's own judgment and travels by mail. The requirements do not ask for a global DAG |

### 1.3 How ambiguities in the requirements were resolved

- The requirements use two near-identical words, one reading "login register" and one reading "registry". They are treated as the same thing: the registry, which records which position each session belongs to and whether it is still in service.
- hr is the sixth built-in position. Scripts run it; it has a mailbox and uses no model session.
- "Only a position with sessions in service accepts delivery" and "a new task brings up a session automatically" both hold: mail always goes into the position's mailbox first (the mailbox belongs to the position, not to a session). The courier skips retired sessions, and when no session is in service it creates one and delivers to it. "No replacement session" means nobody is added at the moment of retirement; one is added when mail arrives.
- A phrase in the supervisor's description that reads literally as "after claiming a completed session" is understood as "after taking the task".
- "Turn into a background session" means a Claude Code background session: hosted by the supervisor process, listed by `claude agents`, and still running after the terminal is closed.

## 2. Context usage and retirement

### 2.1 How usage is computed

Hook input carries `transcript_path`. Every assistant record in the transcript has `message.usage`, and the sum of `input_tokens`, `cache_creation_input_tokens` and `cache_read_input_tokens` is the size of the context that request carried [measured, read from the transcript of the session that did the development]. The last main-conversation record is used (`isSidechain` records are skipped) and divided by the denominator. The implementation is in `lib/asterism/lifecycle.py`.

### 2.2 The denominator of the 80% rule

The denominator is the auto-compact window, not the model's context window. The two can be far apart: a model with a native 1M window compacts at a default window of 400K, in practice at about 367K [docs: model-config]. With 1M as the denominator, 80% would be 800K, which a session never reaches, and the rule would mean nothing. Since v2.1.336 the status line's `used_percentage` is also relative to the auto-compact window [docs].

Hook input only gives the model window (`context_window.context_window_size`, since v2.1.345 [docs]), not the auto-compact window. So the denominator is taken in this order, and the first one that has a value wins:

1. `context_limit_tokens` written explicitly in `.asterism/config.json`.
2. The environment variable `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, for users who set their own window [docs]. Values such as `400k` and `1m` are understood.
3. 400K when the model window in the hook input is 1M or more, otherwise the model window. This step is derived from the documented default, so it is wrong after the window was changed with `/autocompact`; use the first option then.

When none of the three gives a value, usage cannot be computed and that turn does not trigger retirement by usage. A compaction still does.

### 2.3 The optional status line helper

`asterism statusline` can be wired into the user's own status line. It records the `used_percentage` that Claude Code computed, per session, in `.asterism/run/ctx-<session>.json`, and for 600 seconds the hooks prefer that number. It is not the default source because `statusLine` can only be configured in user or project settings, a plugin cannot provide it [docs], and the user may already have a status line.

### 2.4 Retirement rules

- A position session is marked retiring when its usage reaches `retire_pct` (80 by default) or when it has been compacted (the `PreCompact` hook, or `SessionStart` with `source: "compact"`). A retiring session gets no new mail; it retires and is closed once the tasks it holds are finished.
- Nobody replaces it. A new session is created when the position gets its next task.
- A stationed session retires all the same. Stationing only guarantees that the session is not closed when its task ends, and it is recorded on the position rather than on the session: after a stationed session retires, the next session created for the position is stationed too.
- The assistant does not retire the way a position session does: the user talks to it, so its position has to stay held at every moment. What happens at the limit depends on where it runs (section 5). As a background session it hands the position over to a new background session with a fresh context, which is the trade the 80% rule makes for position sessions (2.5), and `asterism assistant start` takes the attached user along. In a terminal the user opened it stays where it is and relies on Claude Code's own compaction and on the hooks that put the context back.
- A retired session that someone reopens still counts as retired.

### 2.5 Why position sessions retire instead of simply being compacted

The 80% rule came from a worry that compaction causes task drift and higher cost. The facts found:

| Fact | Source |
| --- | --- |
| Every request carries the whole conversation; on a cache hit it is billed at 0.1 times the base input price | [docs] costs |
| The cache has a lifetime: one hour for the main conversation on a subscription within its plan limits, five minutes otherwise. The first request after it expires rewrites the whole context at the cache-write price (1.25 times for the five-minute tier, 2 times for the one-hour tier) | [docs] prompt-caching |
| The cache lives on the server and depends only on the prefix content and the time gap, not on whether the process is alive. Keeping a process open and closing it then using `--resume` cost the same | [docs] prompt-caching |
| Compaction itself is one separate summarization request and is cheap while the cache is warm. After it the history is shorter and every later request is cheaper | [docs] prompt-caching, model-config |
| Compaction replaces history with a summary; "detailed instructions from early in the conversation may be lost", and context that hooks injected earlier is summarized away with the conversation | [docs] how-claude-code-works, context-window |
| There are two official ways to repair that: the stdout of a `PreCompact` hook becomes guidance for the summary, and `SessionStart` (source `compact`) runs after the compaction and its output is added to the new context | [docs] hooks, context-window |
| The documentation gives no numbers on how severe the drift is | [unverified] |

The conclusions drawn from them:

- Compaction does not raise cost. What costs money is a large context, and waking a session with a large context after a long gap.
- Task drift only affects instructions that exist nowhere but in the conversation. Asterism keeps tasks in mail and duties in the position table, both outside the conversation, so they can be put back unchanged after a compaction.
- Even so, replacing a position session is cheap (the tasks are all in mail) and a small context makes every request cheaper. Retirement is therefore a net saving, and it is insurance against drift that does not depend on how well the repair after compaction works.

## 3. Delivery

### 3.1 What "idle" means

The requirements do not define it. There are two levels:

- The process: a turn has ended and the session is waiting for input. Hooks keep the books (`UserPromptSubmit` marks busy, `Stop` marks idle, `SessionEnd` marks closed). A session that scripts spawned or resumed with a prompt is busy from the start, and `SessionStart` leaves that alone (in version 0.4.0 it was registered as idle for a moment, N5). Whether the process still exists is checked by `asterism hr sync`, which the monitor also runs every 30 seconds, against `claude agents --json` and the process ID.
- The task: the session holds no task that it has claimed and not replied to. A lead waiting for staff to reply has an idle process but work in hand.

### 3.2 The order in which the courier picks a session

The implementation is `_pick` in `lib/asterism/courier.py`. Retired and retiring sessions get no new mail. For each piece of mail, in order:

1. The mail names a session (a reply points at the session that sent the original task) and that session is not retired: it gets the mail, because it has the context. If that session has another ID by now (a background session that got its real ID, a session after `/clear`, a copy Claude Code made, see 4.2), the registry leads to the session that holds its place.
2. The position has a session whose process is idle and that holds no open task: it gets the mail.
3. The position has a closed session that is not retired, and either the position's Reuse is `resume` or the mail is not a task: the most recently closed one is resumed. A session that is `closing` (3.5) counts here too: when it is the most recent one, the mail waits the moment its close takes and is delivered right after.
4. The number of sessions that have a process (starting, live or closing) is below Max sessions: a new one is spawned.
5. At the limit: the idle session with the fewest open tasks gets it.
6. None of these: the mail stays in the mailbox and is tried again on the next pass.

Steps 3 and 4 start a process. They are skipped while the position is on hold after failed starts (3.7); the mail waits.

The assistant is an exception. Its sessions are the user's: the one they opened, or the background session that `asterism assistant start` runs. Scripts never start one for mail alone. Mail goes to the most recently active assistant session that runs. When none runs, a background session of the assistant whose process is gone is resumed with the mail (3.3); otherwise the mail waits. A session that is handing the position over gets nothing, and the session that takes over gets the mail when it starts (5.4).

Mail for hr is not delivered to a session. The script handles it on the spot and replies. Each pass handles script-run positions first, so that their replies are routed in the same pass.

**Mail that waits.** Every pass reports the mail it could not deliver, with the reason: the position is on hold after a failed start, it is at its session limit, its session is being closed or has not stopped yet, or, for the assistant, no session of the position is open. The journal gets a wait when it starts and when its reason changes, not at every pass. The monitor runs a pass every two seconds, and version 0.4.0 wrote a line each time, with the session limit as the assistant's reason although no assistant session was registered (N2). What each piece of mail waits for is kept between passes in `.asterism/run/waits.json`.

### 3.3 Getting mail into a session

1. Mail is waiting when a session's turn ends: the `Stop` hook returns `decision: "block"` with a `reason`, and the session carries on with the mail as its next input [docs]. The hook looks for that mail under the courier's lock (3.5).
2. Mail arrives while the session is idle: a command hook with `asyncRewake: true` runs in the background, and when it exits with code 2 it wakes the idle session and its stderr is given to the model [docs]. Every session gets a mail waiter (`asterism hook wait-mail`) at `SessionStart` and at `Stop`; it watches for mail assigned to the session, claims it under the courier's lock, writes it to stderr and exits with 2. The wake-up works for background sessions [measured, item 3 of section 9]. At `SessionStart` the waiter runs beside the hook that registers the session, so it waits up to 15 seconds for the registration instead of giving up. That covers a session that was stopped and is back: until its `SessionStart` has run, the registry still says `closed`, and in version 0.5.0 the waiter left at once then (9.3). The waiter's hook has a `timeout` of 86400 seconds, a day, and the waiter ends by itself a little earlier (`wait_max_seconds`); the documentation states no maximum [docs: hooks], and the value was accepted [measured, item 27]. Until version 0.5.0 it was an hour, after which an idle session had no waiter.
3. The waiter is gone, or the session process has stopped:
   - A background session is stopped and resumed with the mail: `claude stop <short ID>`, then `claude --bg --resume <session ID> "<mail>"` and no other flag. Without flags Claude Code continues the session under its ID with the options it saved at its first start; with any flag it starts a copy under a new ID [measured, item 4 of section 9]. If the stop fails and the process is still there, nothing is resumed, because resuming a running session also starts a copy [docs: `claude --help`]. After a stop that worked, the resume waits up to ten seconds until `claude agents --json` no longer lists the session with a process; while it does, nothing is resumed and the session stays live.
   - A tmux session is killed and resumed in a new window, with its flags (an interactive session has no saved options).
   - A session in a tab that the `orca-tab` launcher created gets `orca orchestration send --to <terminal handle>`, which is how Orca wants agents to message each other [measured, item 6]. The handle is the one `orca terminal create` returned to the launcher. A handle is never taken from the environment. Orca then asks the session to run `orca-ide orchestration check`, and the settings file built for a session in an Orca tab allows exactly that command (section 6).
   - The assistant as a background session is woken the same way as any background session, by a stop and a resume without flags, and only while it is idle. It is the session the user talks to, so two things are added. It is marked `waking` before the stop: `asterism assistant start`, whose `claude attach` returns when the session stops, reads the mark, waits for the session's `SessionStart` and attaches again, so the user stays with it without typing [measured, item 28]. And a session that is handing the position over is left alone (5.4). With a waiter that lives a day this route is for a waiter that died.
   - The assistant in a terminal the user opened is woken through Orca, and only when that terminal is certainly its own (4.4): `orca orchestration send --to <handle>`, right after `orca terminal show` confirmed the terminal [measured, item 29]. Orca then types its check command into that terminal. What the session's permission mode says about that command applies; the assistant keeps its prompts (6.2).
   - In any other terminal a session the user opened is not woken by a script. Its mail waits for its waiter or for the user's next prompt. (Version 0.3.0 sent to the `ORCA_TERMINAL_HANDLE` found in such a session's environment. A background session inherits that variable from an unrelated terminal, so the message could have gone to somebody else's terminal: D3. From 0.4.0 to 0.5.0 no session the user opened was woken at all.)

   The stop-and-resume without flags was seen once in the re-verification and kept the session's ID [measured, 9.1], and once more for the assistant [measured, item 28]. The wait for the listing was added after the first and is [unverified].

None of these routes types keystrokes into a terminal. With `orca orchestration send` it is Orca that types its own check command, which is its documented way to reach an agent.

**Never a session that still runs.** `claude --bg --resume` of a session that is still running starts a copy [docs: `claude --help`]. Before every resume the courier therefore reads `claude agents --json`: a row has `pid` only while the session's process is alive [docs: agent-view]. A session that is listed with a live process is not resumed. Its mail waits, and the next pass tries again. That is not a failed start and counts nowhere (3.7). Together with the `closing` state (3.5) this is what keeps a copy from being started; should Claude Code start one all the same, the copy takes the session's place (4.2).

### 3.4 At least once

- Claimed mail moves to `cur`. It is acknowledged automatically when the session's turn ends, or by hand with `asterism mail ack`.
- Mail that was delivered more than `ack_timeout_seconds` (300 by default) ago, is still unacknowledged, and whose session is no longer busy goes back to the queue. The monitor does this, and it is started automatically while such mail exists (3.8).
- Mail that has been delivered `max_attempts` (3 by default) times and is still unacknowledged is marked `stuck`, redelivery stops, and hr sends the sending position a notice.
- An acknowledged task stays in `cur` until it is replied to and then moves to `done`. An acknowledged reply or notice goes straight to `done`.

### 3.5 Close when the task ends; resume or new is decided per position

A session that holds no open task and is not stationed is closed when its turn ends. The conversation remains and can be resumed. A session still waiting for a subordinate's reply has not finished its task. The grounds for closing rather than leaving sessions idle:

| Dimension | Left idle | Closed, new task resumes the session | Closed, new task gets a new session |
| --- | --- | --- | --- |
| Processes alive at once | every session that is not retired; the number only grows | only sessions that are working or waiting for a reply | same |
| Memory | about 0.3 GB per idle session [measured: six samples of 220 to 290 MB, plus 35 to 90 MB of child processes] | none while idle | same |
| Orca tabs | they pile up | closed when the task ends | same |
| Usage spent while idle | some (session recap, idle compaction and so on [docs]); idle compaction would also trigger retirement | none | none |
| Cost of a task after a long gap | the whole old context is rewritten at the write price | exactly the same as leaving it idle | only the cost of a new session |
| Memory of earlier tasks | kept | kept | not kept; mail and project documents carry it |

What really affects cost is not whether the process is closed, but whether a new task continues the old conversation or starts a fresh one. Hence the Reuse column in the position table:

- `resume`: a new task first resumes a session of the position that is not retired. manager, supervisor and lead coordinate, their tasks follow on from each other, and they default to `resume`.
- `new`: every new task gets a new session, and an old session is resumed only for a reply or follow-up to its own task. staff defaults to `new`: a `claude --bg` session moves into its own git worktree before changing files [docs], and resuming it for a different feature would continue in the previous feature's worktree and branch.

**Between the end of the turn and the close.** The close cannot happen inside the `Stop` hook: the hook has to return first, so a detached process stops the session `close_delay_seconds` (2 by default) later. For that time the session is `closing`: its process still runs, so it is not `closed` yet. Version 0.4.0 marked it `closed` at once. Mail that arrived in the window made the courier resume a session that was still running, and the scheduled close did not check whether the session had been taken up again (N1). Three rules hold now; the implementation is `stop` in `lib/asterism/hooks.py`, `_pick` and `_deliver` in `courier.py`, `do_close` in `launchers.py` and `mark_closing`, `take_up` and `still_closing` in `registry.py`.

- The courier gives a `closing` session no mail, does not resume it and does not wake it. Mail that would go to it waits. The session still counts against Max sessions, because its process runs. A position whose Reuse is `new` gets a new session for a new task without waiting for the close.
- The `Stop` hook decides under the courier's lock. Mail was assigned to the session either before that moment, and then the hook claims it and the session goes on, or after it, and then the courier already sees `closing`. The session's mail waiter claims under the same lock and marks the session busy, and the hook leaves a busy session open.
- The scheduled close carries the ID of the decision it belongs to (`close_id`). Under the registry lock it checks that the session is still `closing` for that very decision, and stops nothing otherwise. A prompt that reaches the session in the window (`UserPromptSubmit`) makes it `live` again, so that close leaves it alone; when its turn ends again, a new close is scheduled and the earlier one stays void.

After the close, whatever came of it, the same process runs a delivery pass, so mail that waited reaches a session at once: the closed session resumed, another one, or a new one. Mail a session had claimed and never acknowledged goes back into the queue when the session is closed, so nothing stays delivered to a session that is gone. If the detached process dies before it has closed the session, `asterism hr sync` does the close once it is 30 seconds overdue; the monitor runs that (3.8). One window is left and cannot be closed from outside: a prompt that arrives after the check and before `claude stop` has finished meets a session that is being stopped, as it would with any stop.

`closed_reason` is the reason the session was closed for (`task finished`, `closed by script`, `process gone`). It stays when Claude Code's `SessionEnd` reports the end of the process afterwards; that report is kept as `end_reason` (in version 0.4.0 it replaced the reason, N5).

The tests cover these interleavings with stubs: mail that arrives in the window, a reply for the closing session, a session that is taken up again, mail assigned just before the decision, a waiter that claims beside the hook, a close that never ran. With real sessions all of it is [unverified].

### 3.6 Who may write to whom

Only a direct superior and subordinate in the position table may write to each other. The exceptions: replies, mail to or from hr, and an explicit `--force`.

### 3.7 When a session cannot be started

A spawn or a resume can fail. Nobody has to step in for a position session to start: the courier keeps trying, another launcher stands in where that helps, and a session that cannot be resumed is replaced. What only the user can do, such as accepting the trust prompt, they are told once. The implementation is `spawn`, `resume`, `classify`, `note_failure`, `held_why` and `fallback_for` in `lib/asterism/launchers.py`.

**Whose problem is it?** The launcher's output is classified:

| Cause | Recognized by | A problem in Asterism itself? |
| --- | --- | --- |
| `workspace-not-trusted` | `claude --bg` prints `Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.` and exits with 1 [measured] | no: the user has to accept the trust prompt |
| `orca-workspace-unknown` | `orca terminal create` answers with the error code `selector_not_found` [measured] | no: the project has to be a workspace Orca knows |
| `command-not-found` | the launcher's command does not exist (exit code 127) | no: `asterism doctor` says what is missing |
| `launcher-not-running` | `orca terminal create` answers with the error code `runtime_unavailable`, with which the CLI of Orca 1.4.326 says "Orca isn't running" [read in its files, not triggered]; tmux prints `no server running` or `error connecting to` [not triggered] | no: Orca or tmux has to be started |
| `never-started` | the launcher reported success and no session showed up within 120 seconds | recorded as `session-never-started`, as before |
| `other` | anything else | recorded as `spawn-failed` or `resume-failed` with the exit code, as before |

The first four are conditions of the environment. Nothing is recorded for them in `.asterism/issues/` (version 0.3.0 recorded them as problems in Asterism itself, D8). A session that Claude Code still lists with a process is not resumed at all (3.3); that is not a failed start and is in none of these rows.

**Another launcher stands in.** Three of those conditions are the launcher's own and `claude-bg` does not share them: `orca-workspace-unknown`, `command-not-found` and `launcher-not-running`. When the launcher that was chosen for a position (4.1) fails with one of them, the same spawn is tried with `claude-bg`, and the session starts as a background session.

- It is said once: one `launcher-fallback` line in the journal and one notice to the assistant per launcher and cause, however many sessions and positions follow. The notice names the cause and what removes it.
- The chosen launcher is tried first at every later start, which costs one command that fails at once. When it works again, the fallback ends by itself (`launcher-fallback-ended` in the journal).
- `launcher_fallback` in `.asterism/config.json` is `claude-bg` by default; `none` turns it off, and a position then waits for its own launcher.
- An untrusted workspace has no fallback: every launcher needs the trust, and only the user can give it. When the stand-in fails too, that failure is the one that is counted and reported, with the first one named beside it.
- A launcher that somebody names with `asterism session spawn --launcher` is their choice and has no fallback. Neither has a resume: a session is resumed by the launcher that started it.

**Who is told?** Whoever ran the command sees the cause and what to do: `asterism mail send` prints both under `Delivery: spawn failed`, and `asterism session spawn` fails with the same words. For the unattended case hr sends a notice to the assistant, the position that faces the user: at once for a condition of the environment, because somebody has to act before a retry can work, and otherwise after `spawn_max_attempts` failures in a row. One notice per run of failures.

A start that somebody runs by hand (`asterism session spawn`, `asterism session resume`) counts nowhere. They have read the error, and a launcher of their own choosing says nothing about the position's own, so it neither puts the position on hold nor sends a notice. In version 0.4.0 a failed `asterism session spawn --launcher orca-tab` held the whole position back (N4).

**How often is it tried again?** Not on every delivery pass (D9), and without end. Failures are counted per position in the registry (`holds`):

- After a failure the courier waits `spawn_retry_seconds` (60 by default) before it starts a process for that position again, and twice as long after every further failure in a row, up to the `spawn_max_attempts`-th (5 by default, which makes 16 minutes) and never more than one hour.
- It does not stop. It keeps trying at that interval for as long as mail waits for the position. Version 0.4.0 stopped after `spawn_max_attempts` failures until somebody ran `asterism session retry`.
- `asterism session retry <position>` forgets the count and delivers at once. It is a shortcut to the next try, for when the cause was just fixed; nothing depends on it.
- The count is reset when a session that scripts started reaches its `SessionStart`. A launcher that reports success has not shown that yet.
- While a position is on hold, a live session without a waiter is not stopped to be woken either: the resume would not be tried.
- A retry needs a process to run it when every session is idle. That is the monitor, which starts by itself while mail waits (3.8).

**A session that cannot be resumed.** A resume that fails for a reason of the session's own, not the environment's (Claude Code no longer has the conversation, say), is counted against the session as well. After `spawn_max_attempts` failed resumes in a row the session is retired, the mail it held goes back into the queue, the tasks it had taken and not answered included, and the count for the position is forgotten, so the next pass starts a new session. In version 0.4.0 the notice asked somebody to retire it by hand. A resume that fails because of the environment is not given up on: a new session would fail the same way.

**What is left behind?** Nothing. A spawn that fails, and one whose session never shows up, are removed from the registry together with the settings file that was written for them (`.asterism/run/settings-<token>.json`; version 0.4.0 left that file, N3). The journal keeps the event. A spawn that never became a session has no conversation to resume, so an entry for it would only make the courier try `--resume` on an ID that does not exist. Mail that was claimed for it goes back into the queue. A resume that fails leaves its session `closed`.

The same holds for sessions that are gone. When a session is closed, the marker of its mail waiter goes (the waiter is killed with the session and cannot remove it, N5) and so does the usage record of the status line helper. Its settings file stays while the session can be resumed, because Claude Code reads it again then, and goes when the session is retired. `asterism hr sync` sweeps `.asterism/run/` for anything else that belongs to no session: what an earlier version left, or a session that was killed.

### 3.8 The monitor runs without being started

Some work is moved on by time alone: the next try after a failed start, dropping a spawn that never started, requeuing mail that was not acknowledged, closing a session whose scheduled close never ran, telling a superior that a session is not moving. While a session's turn ends, its hooks do this in passing. When every session is idle or closed, nothing runs, and until version 0.4.0 somebody had to run `asterism monitor start` or `asterism monitor once`. The implementation is `ensure_monitor`, `has_work` and `monitor_loop` in `lib/asterism/courier.py`.

- **Started when there is work.** After every delivery pass, and so at every `SessionStart`, at the end of every turn and after every `asterism mail send`, Asterism checks whether there is such work and no monitor, and then starts one as a detached process (`asterism monitor run --auto`).
- **What counts as work:** a session that scripts started and that is starting, live or closing; a handover of the assistant position that is under way (5.4); mail that waits in the mailbox of a position scripts start sessions for, or of any position that has a session with a process; mail that was delivered and not acknowledged yet. The assistant's background session counts only while it starts or is being restarted: idle, it can sit for hours with nothing to watch. Mail for the assistant counts when a background session of it can be resumed. With no assistant session open and none to resume, its mail is not work: only the user opening a session moves it on, and that session's `SessionStart` delivers it.
- **One per project.** The monitor holds a file lock on `.asterism/run/monitor.json` for as long as it lives. A second one that is started at the same moment does not get the lock and leaves quietly. The lock, not the recorded process ID, says whether a monitor runs, so a process ID that another program got after a crash is never taken for it.
- **Gone when the work is.** A monitor that was started automatically exits after `monitor_idle_seconds` (60 by default) without work. One the user started (`asterism monitor start`, `asterism monitor run`, the systemd unit) stays until it is stopped.
- **The user's stop is respected.** `asterism monitor stop` stops the monitor and leaves a marker, `.asterism/run/monitor.stopped`. While the marker is there nothing starts a monitor in this project; `asterism monitor start` removes it. `monitor_autostart: false` in `.asterism/config.json` turns the automatic start off for good, for a project whose monitor runs under systemd for example.

The monitor resolves the `auto` launcher for the environment it was started in, which is the environment of the session or command that started it (4.1). Whether a monitor that a hook started outlives the session whose hook it was is [unverified]; the detached close does [measured, item 5 of section 9], and it is started the same way. Should it be stopped with that session, the next delivery pass starts another.

## 4. Spawning sessions and their identity

### 4.1 Three launchers

| Launcher | Spawn | Close |
| --- | --- | --- |
| `claude-bg` | `claude --bg ...` | `claude stop <short ID>` |
| `orca-tab` | `orca terminal create --worktree path:<project> --title <position> --command "<claude command line>" --json` | `orca terminal close --terminal <handle>` |
| `tmux` | `tmux new-window` or `new-session` | `tmux kill-window` or `kill-session` |

Which one is used: the Launcher column of the position table comes first, then `launcher` in the config. When both say `auto`, the environment decides: inside Orca (`ORCA_TERMINAL_HANDLE` or `ORCA_WORKTREE_ID` is set) it is `orca-tab`, otherwise `claude-bg`.

A background session is never inside Orca, whatever its environment says. Its processes take their environment from Claude Code's background daemon and not from the shell that ran `claude --bg`; on the development machine every background session carried the Orca markers of an unrelated terminal [measured, item 18 of section 9]. Where `CLAUDE_JOB_DIR` is set, which is in background sessions only (5.1), the Orca markers are ignored and `auto` is `claude-bg` (D5). The test is `core.in_orca`.

The `orca-tab` launcher needs the project to be a workspace Orca knows: `--worktree path:<project>` fails with `selector_not_found` for any other directory [measured, item 6]. See 3.7 and 12.7.

When the launcher that was chosen cannot start a session because Orca does not know the workspace, or because Orca or tmux is missing or not running, `claude-bg` stands in for it (3.7).

`orca agent launch` is not used because it cannot pass arguments such as `--session-id` and `--plugin-dir`.

### 4.2 How a session knows its position

Every session that scripts spawn gets a spawn token, a UUID generated before the launcher runs. The registry holds an entry for the token from that moment (`pending`), and a hook looks the session ID up in the registry.

1. **An interactive session** (`orca-tab`, `tmux`) is started with `--session-id <token>`. Claude Code keeps that ID [measured, item 1 of section 9], so the token is the session ID and the entry is the session's own from the start.
2. **A background session** cannot be given an ID: `claude --bg` ignores `--session-id` and assigns its own [measured, item 1]. No `--session-id` is passed. The session is registered under its token and re-keyed to its real ID as soon as that is known, by whichever of these comes first:
   - right after the spawn, the launcher reads the short ID from the line `backgrounded · <short ID> · <name>` and looks for the row with that `id` in `claude agents --json`, which has the real `sessionId` [measured];
   - the session's own `SessionStart` hook, which gets the real ID in its input and the token from its environment (below);
   - `asterism hr sync`, which looks for the row again, by short ID or by name.
3. The `env` block of `--settings <file>` carries `ASTERISM_ROOT`, `ASTERISM_POSITION` and `ASTERISM_SPAWN`, the token. It reaches the hooks and the Bash tool [measured, item 2]. `claude --bg` only promises to pass on `PATH` and the cloud-provider variables [docs], so a casually exported variable may not reach a background session, whereas the `env` block of `--settings` is documented.
4. The session name `<position>-<first 8 characters of the token>`, for people to read, and to find the row in `claude agents --json` when no short ID was printed.

**What the settings file may say.** Claude Code keeps the path of that file among a background session's saved options and uses it again on every resume (3.3), so whatever it says about identity has to stay true for the session's whole life. The project root, the position and the spawn token do. The session ID does not: a background session gets its own, and `/clear` changes it. That is why the file names the token and the registry maps the token to the session that runs it now (`spawns`). Version 0.3.0 wrote the pre-chosen ID there as `ASTERISM_SESSION`. The file, `.asterism/run/settings-<token>.json`, is rewritten at every start and resume with the same identity, the project's current `.asterism/claude-settings.json`, and what section 6 adds for a session nobody watches; whether a resumed background session reads it again is [unverified]. The documentation does not say whether `--settings` can be given more than once [unverified], which is why the two are merged into one file.

**The mail moves with the ID.** `registry.adopt` re-keys the entry and, under the same lock, moves every piece of the position's mail that was claimed by or assigned to the earlier ID. The courier claims through `registry.claim_mail`, which takes that lock and claims for whichever ID is current. Whether the courier or the hook is first, the mail ends up claimed by the real session, and at no moment is it lost. Until the real ID is known the mail is held under the token, where the session's own commands find it too: `asterism whoami` and `asterism mail` fall back from the session ID to the token.

**The short ID is not part of the session ID.** `claude stop` takes the short ID. It is the `id` of the row in `claude agents --json` and the last component of `CLAUDE_JOB_DIR`; on the development machine it was not the start of `sessionId` for 4 of 9 running background sessions [measured, read-only, item 19]. The registry stores it as the handle and never derives it.

**A session that arrives under another ID with a token already in use** takes that place when the session that held it is not running as another process: the session after `/clear` (the same process), or a copy that Claude Code started on resume all the same. The earlier entry is retired with a pointer to its successor, and the mail moves. When the holder is alive as another process, the newcomer merely inherited the environment, for example `claude -p` run from the session's Bash tool; it is left alone and gets no position.

**A spawn that never becomes a session.** When 120 seconds pass with no `SessionStart` and no row in `claude agents --json`, `asterism hr sync` closes what the launcher opened, puts the mail back in the queue, removes the entry and its settings file, and counts a failed start (3.7).

### 4.3 The state directory is found by absolute path

A session spawned with `claude --bg` moves into its own git worktree under `.claude/worktrees/` before it changes files [docs], so its current directory changes. The state directory is therefore not found from the current directory but through the environment variable `ASTERISM_ROOT`, which points at the project root. Only when that variable is missing does the search walk up from the current directory looking for `POSITIONS.md`. `ASTERISM_ROOT` still points at the main project after the move into a worktree [measured, item 7 of section 9].

### 4.4 Who is the assistant

A session spawned by the scripts carries a position marker (4.2). A session without one that has this plugin loaded in a project containing a position table is the assistant. When the user opens several sessions in one project, they are all sessions of the assistant position, and each gets the replies to its own mail. In a project without a position table, every hook does nothing.

A session the user opened is registered with the launcher `current`. Scripts never close it. A background session that carries a position marker is never registered that way, also when the registry does not know its token (its entry was dropped as never started, or the registry was reset): it is a `claude-bg` session with the short ID from `CLAUDE_JOB_DIR`, so scripts can close it. In version 0.3.0 every real background session ended up as `current`, with another terminal's handle (D2).

**The assistant as a background session.** It is registered with the launcher `claude-bg` and the short ID that `claude attach` and `claude stop` take, and there are three ways to get there:

- `asterism assistant start` spawned it, under a spawn token like any background session (4.2).
- It took the position over from another session, again under a spawn token (5.4, 5.5).
- It is an assistant the user had opened in a terminal, seen again under the same ID as a background session: continued after its process had ended (5.5).

The session Claude Code goes on in after the user typed `/bg` has a new ID and no token [measured, item 23]. It takes the place and the mail of the session it came from when the job's `state.json` names that session (`movedFromSessionId`). The files of a job are not a stable interface [docs: agent-view], so that record is a hint and nothing else depends on it. A background session with neither a spawn token nor that record is one the user dispatched: it stays `current`, scripts never stop it, and it does not hand its position over.

**The Orca terminal of a session the user opened.** `ORCA_TERMINAL_HANDLE` in a session's environment proves nothing. Every process started from an Orca terminal inherits it, a tmux server included, and Claude Code's background daemon passes the markers of an unrelated terminal to every background session (item 18). A handle is recorded for a session (`orca_handle`) only at its `SessionStart`, and only when all of this holds (`core.own_orca_terminal`):

- the session is not a background session;
- its `claude` process has a controlling terminal, and from it up to the shell that terminal started, every process sits on that same terminal and carries that same handle;
- the process that started this shell can be read and does not carry the handle. Orca's terminal host sets the variable for the shell it starts and does not have it itself; the shell of a tmux pane was started by a tmux server that inherited it [measured, item 29].

The handle is taken afresh at every `SessionStart` (after `/clear`, after a resume in another terminal), dropped as soon as the session is seen as a background session, and checked again right before anything is sent to it (`launchers.terminal_is_own`): the process on record is alive, is `claude`, sits on the same terminal, still carries the handle and is not a background session, and `orca terminal show` lists the terminal as connected, with a Claude agent in it. Orca reports neither a session ID nor a process for a terminal, so the check of the process is done locally. A check that fails drops the handle, and the session's mail waits for its next prompt.

### 4.5 Hook commands use exec form

The eight commands in `hooks/hooks.json` are all in exec form: `"command"` holds only the executable `${CLAUDE_PLUGIN_ROOT}/bin/asterism`, and the arguments are in `"args"`.

- In exec form Claude Code starts the executable directly, with no shell. `${CLAUDE_PLUGIN_ROOT}` is substituted as a plain string into `command` and into each element of `args`, and each element is one argument, so a plugin installed under a path with spaces is not split apart. The documentation recommends exec form for any hook that references a path placeholder; in shell form every placeholder has to be wrapped in double quotes [docs: hooks, "Exec form and shell form"].
- Claude Code 2.1.352 supports it: its own `claude plugin validate` offers exec form as a fix, the hook field descriptions inside the binary include `args` ("Argument list for exec form"), and after the change the validator no longer warns about these hooks [measured, for the seven there were then; the eighth, `PermissionRequest`, was added later in the same form].
- Exec form has no shell to fall back on, so `bin/asterism` must be executable (Git records it as 100755).
- The tests run all eight hooks from a plugin path with spaces, the way exec form does: no shell, one argument each [measured]. How Claude Code calls these hooks in a real session is [unverified].

## 5. The assistant: nobody types `/bg` or `/clear`

The requirement asks that the session the user has open checks whether it is a background session, that a reusable script turns it into one, and that at the context limit a new session takes over. Until version 0.5.0 the user typed `/bg` and `/clear` for that. On 2026-12-30 the user added that the workflow must need no such intervention. This section says how that is done with documented commands and hooks only; what real sessions showed is in 9.3.

### 5.1 Checking whether it is a background session

Two pieces of evidence: a background session has `CLAUDE_JOB_DIR` in its environment [docs] and an interactive one does not [measured]; and every entry of `claude agents --json` has `kind: interactive|background` and a `sessionId` [docs + measured]. `asterism assistant status` looks at both, and also names the background session that holds the assistant position. The position brief at `SessionStart`, also after `/clear`, tells the session which of the two it is.

`CLAUDE_JOB_DIR` is `~/.claude/jobs/<short ID>` [measured]. Its last component is the short ID that `claude attach`, `logs` and `stop` take, and the `id` of the session's row in `claude agents --json`.

### 5.2 What the user never has to type

| What was typed until 0.5.0 | What happens instead |
| --- | --- |
| `/bg`, to make the assistant a background session | `asterism assistant start` opens it as one from the start (5.3). An assistant opened with plain `claude` turns itself into one with `asterism assistant background`, and goes on as one by itself when its terminal is closed while work is pending (5.5) |
| `claude attach <short ID>`, again after every change | `asterism assistant start` stays in the terminal and attaches again by itself (5.3) |
| `/clear`, at the context limit | A background assistant hands the position over to a new session with a fresh context (5.4). An assistant in a terminal is compacted by Claude Code, and the hooks put its context back (5.5) |
| anything at all, so that waiting mail is read | The mail waiter lives a day; a background assistant without one is stopped and resumed with the mail; an assistant in its own Orca terminal is woken through Orca (3.3) |

What is left to the user, and why:

- **Opening the assistant**: `asterism assistant start`, or `claude`. Somebody has to open the session they want to talk to.
- **The trust dialog, once per workspace.** Claude Code asks the user, and no script may answer for them (12.7). `asterism assistant start` lets Claude Code show its own dialog in that terminal and goes on when it is accepted.
- **The assistant's own permission prompts.** It is the session the user talks to and keeps its prompts (6.2). A background assistant with nobody attached waits at one, as any Claude Code session does.
- **After `asterism assistant background` in a plain terminal**, running `asterism assistant start` once. Inside Orca or tmux a tab or window is opened for it; in a plain terminal emulator no script can open one.
- **An assistant in a plain terminal whose mail waiter is gone** gets its mail at the user's next prompt (3.3).

### 5.3 `asterism assistant start`: a background session from the start, and a terminal that follows it

`asterism assistant start` finds the background session that holds the assistant position (`assistant.holder`), or starts one with `claude --bg` like any background session (4.2: a spawn token, the launcher `claude-bg`, registered under the ID Claude Code assigns), and runs `claude attach <short ID>` as a child process. A holder whose process is gone is attached to all the same: `claude attach` restarts a stopped session under its ID [measured, item 22].

**The wrapper stays.** `claude attach` returns 0 however it ends [measured, item 21]: the user left with `Ctrl+Z`, or with `←`, `/exit` or a double `Ctrl+C`, which lead into agent view first and to the shell from there; or the session was stopped from outside, and then it prints `Session <id> has exited` within a second and returns 0 as well. The exit code says nothing, so the wrapper reads the registry and `claude agents --json` (`assistant.after_attach`):

| What it finds when `claude attach` has returned | What it does |
| --- | --- |
| a handover is under way, or the session is marked `waking`, or it is `starting` | waits for that to end; the mark is set before anything is stopped, so the wrapper never takes a restart for the user leaving. The wait is bounded |
| another session holds the position now | attaches to that session |
| the session was restarted to be given mail (its `wakes` count changed) | attaches to it again |
| the session runs and nothing changed | the user left: it ends and says how to come back |
| the session does not run and nothing is under way | somebody stopped it: it ends and says so. Mail for it resumes it (3.3), and the next `asterism assistant start` opens it |

The wrapper never starts a second session beside one that exists, and never stops one.

**The trust dialog.** `claude --bg` with pipes refuses an untrusted workspace (`Workspace not trusted`, 12.7). When that happens and the user is at a terminal, the wrapper runs the same command once more with that terminal as its own. Claude Code then shows its dialog ("Accessing workspace: ... Yes, I trust this folder / No, exit") [measured, item 32]. Declining makes `claude --bg` exit with 1; the wrapper says that no session was started, leaves nothing behind and records no problem, because it is the user's choice. Accepting was not tried [docs: the session starts once the user accepts]; nothing can be read from the command then, so the session is found by the name it was given, or by its own `SessionStart`.

### 5.4 A background assistant at the context limit: a new session takes over

This is what the requirement calls "prepare `/clear` and let a new session take over", without `/clear`. The implementation is `handover_run` in `lib/asterism/assistant.py` (kind `limit`) and `_assistant_turn_end` in `hooks.py`.

| Step | Mechanism |
| --- | --- |
| The note | The `Stop` hook finds usage at `retire_pct` and returns `decision: "block"`: write the handoff note with `asterism assistant handoff write`, tell the user that a new session takes over, end the turn. The note goes through the CLI because a background session cannot write into the shared checkout with the file tools, and a worktree of its own would have another `.asterism/`; the CLI finds the project through `ASTERISM_ROOT` (4.3) |
| Planned | At the end of the next turn the `Stop` hook plans the handover and returns. A detached process carries it out `close_delay_seconds` later, as it does for a close (3.5) |
| Begun | Under the courier's lock, and only if no prompt reached the session meanwhile: the successor is registered under a spawn token, the predecessor points at it, and the predecessor's mail and open tasks move to it |
| Started | `claude --bg` starts a new session with a fresh context. Its `SessionStart` injects the position brief, the handoff note and the open tasks, which it already holds; its first prompt says that it took over and asks it to tell the user |
| Moved | Only when the successor's `SessionStart` has arrived: the predecessor is recorded as retired, with a pointer to the successor, and is stopped with `claude stop`. Its conversation remains |
| Followed | `claude attach` returns in the user's terminal, and `asterism assistant start` attaches to the successor (5.3) |

In the real runs the successor was live 0.3 to 0.4 seconds after it was started, and the predecessor was stopped about half a second after the handover began [measured, item 33].

**The position is held at every moment, and no mail is lost.** The successor is registered before it is started, so mail for the assistant finds a session at every moment: the predecessor until the handover begins, the successor from then on. A successor that cannot be started, or whose `SessionStart` never arrives within `handover_wait_seconds`, undoes all of it: what was started is stopped, the entry and its settings file go, the mail moves back, and the predecessor keeps the position; a prompt it refused in the meantime comes back to it as mail to show to the user. The assistant is told once by a notice; the next try waits as a failed start does (3.7), and Claude Code compacts on its own meanwhile. A handover whose process died is settled by `asterism hr sync`: run if it never began, finished if the successor did start, undone otherwise.

**No prompt is lost in the window** (`_assistant_prompt` in `hooks.py`):

- *Planned, not begun.* A prompt that reaches the session calls the handover off (`UserPromptSubmit`), and the session takes it as usual. Because what it does next is not in the note, the note is asked for again at the end of that turn, and the handover is planned anew after it. The process that was to run the first plan finds it gone and does nothing. A turn the mail waiter started counts the same.
- *Begun.* The session must not take the prompt, or the two sessions would part ways. The hook refuses it (`decision: "block"`), which shows the user the reason and the prompt, and keeps the text in `.asterism/run/`. `asterism assistant start` then opens the successor with `claude --resume <session ID> "<prompt>"` instead of `claude attach`: in a terminal that sends the prompt to the running background session and attaches, the prompt arrives as the user's own, and it waits its turn while the session is busy [measured, item 30]. When no wrapper picks the text up within ten seconds, the successor gets it as mail that asks it to show the text to the user. The mail alone would not do: a session does not take text that reaches it through a hook for the user's prompt [measured, item 31].
- *Moved.* The predecessor no longer holds the position. A prompt typed there is refused, and the reason says where the assistant is.

One window cannot be closed from outside, as with any stop (3.5): a prompt submitted in the instant between the last check and `claude stop`, before Claude Code has run the hook. Text that is typed and not submitted when the view changes is lost as well.

**A threshold that cannot be met.** A session hands over only when its context has grown by a quarter since its first turn (`assistant.due`). With a threshold below what the brief alone takes, every successor would be over it from its first turn on; it then stays, and compaction applies.

### 5.5 An assistant the user opened with plain `claude`

It keeps working where it is, with no typing either.

**At the context limit** Claude Code compacts it, and the hooks put its context back:

| Step | Mechanism |
| --- | --- |
| Automatic preparation | When the `Stop` hook finds usage over the threshold, it asks for a handoff note in `.asterism/handoff/assistant.md` (once per session) |
| Before a compaction | The stdout of the `PreCompact` hook tells the summary to keep the position identity, the mail ids of open tasks and the handoff note |
| After a compaction | `SessionStart` (source `compact`) injects the position brief, the list of open tasks and the handoff note again [measured, item 8] |
| If the user types `/clear` anyway | `SessionStart` (source `clear`) fires in the same process and injects the handoff note; the new session takes over the old session's position and the tasks it held |

How well the re-injected content prevents drift after a compaction is [unverified].

**Into the background on request: `asterism assistant background`.** The assistant runs it itself, when the user wants the assistant in the background. Nothing happens until the turn ends; then `handover_run` (kind `convert`) does what 5.4 does, with two differences. The successor is a copy of the conversation, `claude --bg --resume <session ID> --fork-session` with `--name`, `--plugin-dir`, `--settings` and the model: a session that still runs cannot be moved, only copied [docs], and a session the user opened has no saved options, so the flags are given. The copy has the whole conversation and the plugin [measured, item 25]. And the original is the user's terminal: it is not stopped and nothing is typed into it. It is recorded as retired, and whoever types there is told where the assistant is. The new view, `asterism assistant start`, is opened in a tmux window when the session runs inside tmux, or in an Orca tab when it runs inside Orca, beside the user's own and without taking the focus (`assistant_view: none` turns that off). In a plain terminal nothing can be opened, and the session says which command opens the assistant.

**Into the background when its process ends with work pending.** Closing the terminal is all the user does. Claude Code runs `SessionEnd` then, with the reason `other` [measured, item 24]. The hook (`session_end`) looks whether the session still has something to see through (`assistant.pending_work`: tasks it took and did not answer, mail that waits for it or that it has not acknowledged, tasks it sent that are not answered), and if so a detached process continues the session once its process has gone: `claude --bg --resume <session ID>` with the same flags (kind `continue`). Claude Code continues such a session in place, under its ID, now as a background session [measured, item 26]; should it start a copy instead, the copy takes the place. The hook has to return at once, because `SessionEnd` hooks share 1.5 seconds [docs]. A process that was killed before the hook ran is noticed by `asterism hr sync`. Nothing is continued after `/clear`, a switch with `/resume` or a logout, for a session with nothing pending, or with `assistant_continue: never`; `asterism assistant resume-bg <session ID>` does it by hand.

**If the user types `/bg` anyway.** Claude Code ends the session (`SessionEnd`, reason `prompt_input_exit`) and goes on in a new background session under a new ID (`SessionStart`, source `fork`) [measured, item 23]. That session takes the place and the mail of the one it came from (4.4).

### 5.6 Why keystrokes are still not used

A session has no interface for running slash commands itself, and a `/compact` or the like sent by another session is treated as plain text [docs]. A script could only run `/bg` or `/clear` by typing into the terminal (`orca terminal send`, `tmux send-keys`). Asterism still does not:

- **Nothing needs it any more.** Everything above uses documented commands and hook decisions: `claude --bg`, `claude attach`, `claude stop`, `claude --bg --resume` with and without `--fork-session`, `claude --resume <ID> "<prompt>"`, `decision: "block"` in `Stop` and `UserPromptSubmit`, `orca terminal create`, `tmux new-window`, `orca orchestration send`.
- **Typed keys land wherever the terminal is.** The user may be typing, a dialog may be open, another program may have the terminal. A script cannot see which, and cannot take keys back.
- **`/bg` would not even keep the session.** It ends the session and starts another one under a new ID, and the terminal is left at the shell (item 23).
- **Orca asks agents not to type into another agent's prompt.** `orca orchestration send` is its documented way to reach one; the check command that appears in the terminal then is typed by Orca, not by Asterism.

The price is the last entry of 5.2: an assistant in a plain terminal whose waiter is gone waits for the user's next prompt.

## 6. Permission configuration

An unattended session that meets a permission prompt stops and waits for a person, and the whole chain stops with it: a background session with nobody attached stays paused at the prompt, and `claude agents --json` lists it as `blocked`, `waiting`, with `waitingFor: "permission prompt"` [docs: agent-view]. Nobody watches a position session. So a position session never waits at a prompt: what would be one is refused, and the session is told how to go on. In this section [docs] is the documentation as read on 2026-12-30.

### 6.1 The settings file of a position session

- A dedicated project-level file, `.asterism/claude-settings.json`, is passed with `--settings` to every position session Asterism spawns. It can be committed.
- Its default content does not change the permission mode. It only allows the workflow's own command (`Bash(asterism *)`), so the effect is that the default session permissions are kept. In this version the built-in default mode in a terminal is `auto`, and a session starts in manual mode where `auto` is not available [docs: permission-modes, since v2.1.283].
- To adjust all position sessions at once, the user edits this one file, for example by adding allow rules or `permissions.defaultMode`.
- The Permission mode column of the position table can override the mode per position. It becomes `--permission-mode`, which has the highest precedence.
- The project's `.claude/settings.json` is never changed.

Why a dedicated file rather than `.claude/settings.json` [docs: settings, permissions]:

- `.claude/settings.json` applies to every session opened in the project, including the ones the user opens for everyday work and, once committed, those of collaborators. The dedicated file only affects position sessions that Asterism spawns.
- `auto` and `bypassPermissions` have no effect when written in a project's `.claude/settings.json`, and `denyInsteadOfPrompting` cannot be set by a repository either; all of them can be set through `--settings`.
- When the project already has a `.claude/settings.json`, the two would have to be merged, with the risk of damaging the user's configuration.

Precedence from high to low: managed settings, `--settings`, `.claude/settings.local.json`, `.claude/settings.json`, `~/.claude/settings.json`. The `--permission-mode` argument is above all settings.

### 6.2 No prompt that nobody can answer

The means the documentation offers, and what was made of each:

| Means | Page | What it does | Verdict |
| --- | --- | --- | --- |
| `permissions.denyInsteadOfPrompting: true` | settings-reference, "permissions.denyInsteadOfPrompting"; settings, "Settings precedence" | Claude Code refuses a call that would wait at a prompt, and the turn continues. It works with whatever permission mode the session is in: what an allow rule, the mode or auto mode's classifier approves still runs. It is honored from user settings and from `--settings`, not from a repository (v2.1.319 or later). It also leaves out `AskUserQuestion`, `EnterPlanMode` and `ExitPlanMode` and cancels an MCP server's request for input, which are waits a hook does not reach. The refusal Claude reads is a fixed text | **Used**, as the floor: it is in the settings file built for a position session |
| A `PermissionRequest` hook that answers `deny` with a `message` | hooks, "PermissionRequest" | It runs when Claude Code is about to ask for permission, or would refuse a call because nobody can be asked. `hookSpecificOutput.decision.behavior: "deny"` refuses the call and `message` tells Claude why; without `interrupt` the session goes on. A hook that prints nothing makes no decision | **Used**, as the voice: it says what to do instead, which the setting cannot |
| `dontAsk` permission mode (`permissions.defaultMode`, `--permission-mode`) | permissions, "Permission modes"; permission-modes | Refuses every call that would prompt | Rejected as the default. It is a mode of its own, so it replaces the one the session would have: in `auto`, which is the default here, the classifier's approvals would be gone and far more would be refused than today. It would also override the Permission mode column. A user can still choose it there |
| `bypassPermissions`, or a `PermissionRequest` hook that answers `allow` | permission-modes; hooks | Nothing prompts because everything is allowed | Rejected: it grants. What a position session may do is the user's decision |
| `--permission-prompts none` | headless | The same refusal for one non-interactive `-p` run | Not applicable: position sessions are not `-p` runs |
| A `Notification` hook (`permission_prompt`, `agent_needs_input`) | hooks, "Notification" | Tells that a prompt has waited about six seconds; `agent_needs_input` only fires while agent view is open in a terminal | Rejected: it reports the wait, it does not end it |
| Leave the prompt and tell the superior (`asterism hr sync`) | agent-view, "Read session state from a script" | The session waits until somebody attaches and answers | Kept only as the fallback when prompting is turned back on (6.3) |

Two layers were chosen because each covers what the other does not, and both only refuse:

1. **The setting.** `lib/asterism/launchers.py` (`build_settings`) adds `permissions.denyInsteadOfPrompting: true` to the settings file it builds for a session. With it nothing waits, also at a question tool or an MCP request for input, and also when a hook fails or times out.
2. **The hook.** `hooks/hooks.json` has a `PermissionRequest` hook (`asterism hook permission-request`). For a position session that scripts spawned it answers `deny` with a message: the call was refused and not asked, do not wait and do not repeat it, go on without it if the task can be done another way, and otherwise tell the superior by mail exactly what is needed, the tool, the exact command or path, and why. The position brief at `SessionStart` says the same in advance. Each refusal is a `permission-refused` line in the journal.

What this does and does not do:

- **Nothing is granted.** Neither layer allows a call. What the session's permission mode, its allow rules or auto mode's classifier approve runs as before; only what would have prompted is refused.
- **The user's own sessions are untouched.** The setting is only in the file built for a spawned session. The hook is in the plugin and so runs in every session that has the plugin, but it answers only for a session scripts spawned for a position other than the assistant: it tells by the registry entry, or by the spawn token that only a spawn's settings file sets. For any other session it prints nothing, which is no decision, and Claude Code prompts as it always does. The assistant keeps its prompts also when `asterism assistant start` made it a background session.
- **It can be turned back to prompting.** `unattended_prompts` in `.asterism/config.json` is `deny` by default; `ask` leaves both layers out. `asterism doctor` then warns that a position session waits at a prompt.
- **An explicit choice is kept.** When `.asterism/claude-settings.json` sets `permissions.denyInsteadOfPrompting` itself, `true` or `false`, that value is passed on as it is and decides for the hook as well, whatever the config says. Everything else in that file is passed on unchanged, a `permissions.defaultMode` included. The Permission mode column is passed on as `--permission-mode`, as before: the mode decides what runs without asking, and the refusal only applies to what the mode would still have asked about.
- **The way out is mail.** A refused session writes to its superior, and that goes up to the assistant, which faces the user. The user then decides whether to allow the command in `.asterism/claude-settings.json`. That decision is theirs and is not automated.

The documentation lists where `denyInsteadOfPrompting` applies as `-p` runs, interactive terminal sessions, the VS Code extension, the desktop app, subagents and agent teams. Background sessions are not in that list, and whether the key applies in one is [unverified]; the hook does not depend on it. Whether a `PermissionRequest` hook's `deny` reaches a background session the way it is documented is [unverified] too. No permission prompt has appeared in any real-session run so far, because every test session ran in `auto` mode.

### 6.3 What the Orca check needs, and what `hr sync` says

A session in an Orca tab that has no mail waiter is woken with `orca orchestration send` (3.3). Orca then asks the session to run `orca-ide orchestration check`, which `Bash(asterism *)` does not allow [measured, item 6 of section 9]; with prompts refused, the woken session could not read its message at all. The settings file built for a session the `orca-tab` launcher starts therefore has one more allow rule, `Bash(orca-ide orchestration check *)`. It allows that one subcommand and nothing else of the Orca CLI, and never the bare name `orca` (12.4). Whether the rule matches the command Orca types in a real session is [unverified].

When `claude agents --json` lists a session as waiting, `asterism hr sync` sends a notice to that session's superior position, in the listing's own terms. The listing has `state`, `status` and, when `status` is `waiting`, `waitingFor`. Its documented values are `permission prompt`, `input needed`, `sandbox request`, `worker request` and `dialog open` [docs: agent-view, "List sessions as JSON"]; the notice quotes the value and says in a sentence what it means, and quotes any other text as it is. The state `blocked` without `waitingFor` is reported as exactly that: sessions that ended a turn saying they could not go on were `blocked` with no prompt anywhere [measured], so `blocked` alone is never called a permission prompt (D10). With prompts refused, a position session should not be listed at a permission prompt at all; the notice remains for a project that turned prompting back on, for a sandbox request, which no `PermissionRequest` hook is run for [docs: hooks], and for a session that says it cannot go on. None of the `waitingFor` values was seen in a real session [unverified].

## 7. MCP server

`asterism mcp` is optional and off by default.

- Why it is worth having: a session in restricted mode has no Bash tool and can only reach the mailboxes through MCP; tools with a parameter schema are harder to get wrong than a hand-built command line; other agents that speak MCP can use the same tools.
- Why it is off by default: every session would get one more long-lived child process, and the `CLAUDE_CODE_SESSION_ID` an MCP subprocess sees is the value from startup, which does not change after `/clear` [docs], whereas every call in Bash gets the current value. So the command line is the main interface and MCP is a thin wrapper over it. The server asks the registry which session holds the place of its spawn token, or of that old ID, now.
- Implementation: hand-written JSON-RPC over stdio with the standard library, covering only `initialize`, `tools/list`, `tools/call` and `ping`.
- Two of its tools belong to Quick Issue, `issue_list` and `issue_draft`. No tool sends a report (section 11.2).
- When a position session is spawned, the script generates `.asterism/run/mcp-config.json` with absolute paths and passes it with `--mcp-config`. Whether `${CLAUDE_PLUGIN_ROOT}` is expanded in a standalone `--mcp-config` file is [unverified], so nothing depends on it; `mcp/asterism.mcp.json` is only an example with placeholder paths.

## 8. Technology choices

| Item | Choice | Reason |
| --- | --- | --- |
| Language | Python 3.9 or later, standard library only | Fedora and the RHEL family ship `python3` by default; JSON, file locks, subprocesses and unit tests are all in the standard library. Stateful logic in bash is error-prone, and Go or Rust would need compiling |
| Position table format | a Markdown table | It is a document for people and agents and can still be parsed row by row. The standard library has no YAML parser, and `tomllib` needs Python 3.11 or later |
| Entry point | `bin/asterism` (a bash wrapper) | A plugin's `bin/` directory is put on the Bash tool's `PATH` while the plugin is enabled [docs], so a session can run `asterism` directly. claude.ai does not accept plugins with a `bin/` directory; there is no plan to publish there |
| Where state lives | `.asterism/` in the root of the target project | The position table is per project, and the state goes with the project. The directory has its own `.gitignore` for runtime state; the two configuration files can be committed |
| Concurrency | atomic renames for mailboxes; `fcntl.flock` plus atomic replace for the registry | JSON files can be opened and read directly by people and agents, which suits a registry |
| Monitor | a polling loop in a process of its own, started automatically while there is time-based work and gone when there is none (3.8); for permanent hosting, a systemd user unit template that is never installed automatically | Sending mail routes on the spot and every session's hooks sweep as well, but a retry after a wait, or the redelivery after a crashed session, needs a process when every session is idle. One detached process per project does it, with a file lock for "one" |
| Install | loaded per session with `claude --plugin-dir <path>` | Nothing needs installing. `--plugin-dir` is carried along by `/bg` [docs; measured, item 23], and the scripts pass it when they spawn position sessions and when they make a background session of one the user opened (5.5) |
| Tests | the standard library's `unittest`, with fake executables for `claude`, `orca`, `tmux` and `gh` | No real session is started and no issue is filed |

## 9. What real sessions showed

Until 2026-12-30 only stubs were used: the tests show that the scripts issue the right commands and that state moves correctly, not what Claude Code and Orca do with them. On 2026-12-31 the items below were tried with real sessions on the development machine (Fedora 45, Claude Code 2.1.352, Orca 1.4.326, Asterism 0.3.0), in a throwaway project, with position sessions on `claude-haiku-5-5`. `asterism doctor` (section 12) checked the prerequisites first; it verifies none of these items itself. [measured] marks what was observed in that run.

| # | Question | Result |
| --- | --- | --- |
| 1 | Does `claude --bg --session-id <UUID>` accept a session ID chosen in advance? | **No** [measured]. Claude Code prints `warning: --bg manages the session id; ignoring --session-id` and assigns its own ID, which `claude agents --json` reports. An interactive session (`claude --session-id`, without `--bg`) keeps the chosen ID. See D1. Asterism 0.4.0 no longer relies on it: it registers a background session under a spawn token and re-keys it to the real ID, which the re-verification of 2026-12-31 confirmed [measured]. |
| 2 | Does the `env` in `--settings` reach the hooks and the Bash tool? | Yes [measured]: `ASTERISM_ROOT`, `ASTERISM_POSITION` and `ASTERISM_SESSION` are set in both. In a background session `ASTERISM_SESSION` is the pre-chosen ID that item 1 ignores. (That was version 0.3.0. The file now carries `ASTERISM_SPAWN` in its place, see 4.2.) |
| 3 | Does an `asyncRewake` hook exiting with code 2 wake an idle session, and is `timeout: 3600` accepted? | Yes for background sessions [measured]: woken about a second after the mail arrived; the waiter survived 645 seconds idle. Not tried in an interactive session then, and the full `wait_max_seconds` was not waited out. Since then the timeout is a day, and an interactive session was woken too (item 27). |
| 4 | Does `claude --resume <ID> --bg "<prompt>"` after `claude stop` continue under the same ID? | **Not with the flags Asterism passes** [measured]. With `--plugin-dir` and `--settings`, Claude Code starts a copy under a new ID (`the flags you passed started a copy`); without flags it continues the same session with its saved options. See D4. Asterism 0.4.0 resumes a background session without flags: in the re-verification four resumes, one of them a wake by stop and resume, kept the session's ID and started no copy [measured]. |
| 5 | Does the detached process started in the `Stop` hook survive the session and complete the close? | Yes [measured], for an Orca tab and for a background session whose registration was correct. Re-verified on 0.4.0 without any manual correction: four closes, all `ok` [measured]. |
| 6 | Is a session started by `orca terminal create --command` an agent to Orca, and does `orca orchestration send --to <handle>` wake it? | Yes [measured]: Orca reports `agentIdentity: claude`, and the session ran the check command Orca typed and acknowledged the mail. The project has to be a workspace Orca knows, otherwise `selector_not_found` (D7). The woken session runs `orca-ide orchestration check`, which `Bash(asterism *)` does not allow. (The settings file built for a session in an Orca tab allows that one command since then, 6.3.) |
| 7 | Does `ASTERISM_ROOT` still point at the main project after a background session moved into its own worktree? | Yes [measured]. The session's transcript moves with it, so the transcript path registered at `SessionStart` goes stale (usage is computed from the path in the hook input, which stays right). |
| 8 | Does `SessionStart` with source `compact` re-inject the position's context? | The mechanism works [measured]: after `/compact` the `PreCompact` hook ran and the full position brief arrived as additional context. How well it prevents drift was not assessed. |
| 9 | How do exec-form hooks behave in a real session? | As intended [measured]: all seven hook commands ran with `claude` as their direct parent, with no shell in between. |
| 10 | Does the session ID change after `/bg`? | **Yes** [measured, item 23]: `/bg` ends the session and Claude Code goes on in a new background session under a new ID. |
| 11 | Does it run on every supported Python version? | Yes [measured, 2026-12-31, GitHub Actions on ubuntu-24.04]: the whole suite passes on 3.9, 3.10, 3.11, 3.12, 3.13, 3.14 and 3.15, and CI runs it on every pull request (`.github/workflows/tests.yml`). The suite uses stubs, so this is about the Python code, not about real sessions. |
| 12 | The cap on Orca worker nesting | Dropped: the guide bundled with Orca 1.4.326 states none, and the argument in 1.2 no longer relies on one. |
| 13 | What a real `gh issue create --repo ... --title ... --body-file -` does | Not run: it would file an issue in the public repository. |
| 14 | How GitHub renders `.github/ISSUE_TEMPLATE/problem-report.yml` | As designed [measured, 2026-12-30]: the chooser lists "Problem report"; the form shows the warning, the required report field and confirmation, and the optional description. |
| 15 | Does `claude --version` make a network request? | No [measured, 2026-12-30]. It was run in a network namespace of its own in which every IPv4 and IPv6 address was local and listeners sat on TCP 443, 80, 8080 and 53 and on UDP 53 and 443: it printed the version and made no connection attempt, during its run or in the ten seconds after. A control that does connect was caught the same way. |
| 16 | Are the agent markers of 11.2 in every kind of session, and is the process named `claude`? | Yes for background sessions and an interactive session in an Orca tab [measured]: `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_PID` and `CLAUDE_CODE_SESSION_ID` in the Bash tool and in hooks; `CLAUDE_JOB_DIR` only in background sessions; `CLAUDE_PLUGIN_ROOT` and `CLAUDE_PROJECT_DIR` only in hooks; the process is `claude`. tmux sessions and other versions were not tried. |
| 17 | Do the lines about recorded problems reach the user? | Yes [measured]. The line in the position brief reaches the model; the standard error of a failed command reaches the model; the standard error of a failed hook is shown in the user's interface. |
| 18 | Does what `asterism doctor` reads hold inside spawned sessions? | Partly not [measured]. A background session takes its environment from Claude Code's background daemon, not from the shell that ran `claude --bg`. On the development machine every background session carried the `ORCA_TERMINAL_HANDLE` and `ORCA_WORKTREE_ID` of an unrelated Orca terminal (D2, D5). |
| 19 | Is the short ID of a background session the start of its session ID? | Not always [measured, read-only, while the defects were being fixed]. In `claude agents --json` on the development machine the `id` of 4 of 9 running background sessions was not the start of their `sessionId`; of 1283 listed with `--all`, 4. Every `id` had a directory `~/.claude/jobs/<id>`, which is what `CLAUDE_JOB_DIR` names. The same listing showed the states `working`, `done`, `stopped` and `failed` and the statuses `idle`, `busy` and `waiting`. At one moment one row had the status `waiting` and one row had a text in `waitingFor`; whether it was the same row, and what the text said, was not captured. |
| 20 | How does Claude Code record that a workspace was trusted? | Established by reading only, see 12.7. Whether a trusted folder above the project is enough for `claude --bg` is [unverified]. |

Rows 19 and 20 were not part of the run of 2026-12-31. They come from read-only commands (`claude agents --json`, reading files) on the same machine and version; no session was started for them.

Every test session ran in `auto` permission mode, the machine's default. No permission prompt appeared, so whether `Bash(asterism *)` or auto mode let the `asterism` commands through could not be told apart, and the behavior under prompts is still unverified.

### 9.1 Defects found

These were found in that run, and all ten are fixed in version 0.4.0. The automated tests cover the fixes with a `claude` stub that behaves as measured (it ignores `--session-id` with `--bg`, prints the `backgrounded` line, starts a copy on a resume with flags, lists its sessions in `claude agents --json`, refuses an untrusted workspace). On 2026-12-31 the fixes were re-verified with real sessions (six `claude --bg` starts of two sessions on `claude-haiku-5-5`): D1, D2, D4, D5, D6, D7 and D8 hold; D3 and D9 hold in part (the close, leaving no entry and not retrying at once hold; a failed close, a user-opened session never being woken, the growing wait and the stop after `spawn_max_attempts` did not occur); D10 was not tested, because no session was listed as `blocked`. "Where" names the places in version 0.3.0; the last column says what was changed and where that is described.

| # | Defect | Where | Fix (0.4.0) |
| --- | --- | --- | --- |
| D1 | A background session's pre-chosen ID is ignored (item 1). Its registry entry and its claimed mail stay on an ID no session has, so the real session cannot acknowledge or answer its task. | `launchers.py` (`--session-id`); `courier.py`, `cli.py`, `assistant.py` (register first, then claim); `mailbox.py` | No `--session-id` with `--bg`. The session is spawned under a spawn token and re-keyed to its real ID from `claude agents --json`, by its `SessionStart` hook or by `hr sync`; its mail moves with it under one lock (4.2) |
| D2 | The real background session registers itself through `ASTERISM_POSITION` as a session the user opened (`launcher: current`) and takes the `ORCA_TERMINAL_HANDLE` in its environment, which belongs to another Orca terminal. | `hooks.py` (`session_start`) | A session with a spawn token takes the place registered for it, as `claude-bg`. No terminal handle is read from the environment for any session (4.2, 4.4) |
| D3 | Such a session is never closed by scripts (`a session the user opened is not closed by scripts`): the process keeps running while the registry says `closed`. Waking it would send `orca orchestration send` to that other terminal (read from the code, not triggered). | `launchers.py` (`close`, `wake`) | Registered as `claude-bg` with its short ID, it is closed with `claude stop`. A session the user opened is never woken, and only a handle from `orca terminal create` is sent to. A close that did not happen is no longer recorded as closed (3.3) |
| D4 | Resuming passes `--plugin-dir` and `--settings` again, so Claude Code starts a copy under a new ID (item 4). Waking after `claude stop` and resuming after a close are both affected. | `launchers.py` (`claude_argv`) | A background session is resumed with `claude --bg --resume <ID> "<prompt>"` and no flag. The settings file holds nothing that goes stale. A copy that Claude Code starts all the same takes the session's place (3.3, 4.2) |
| D5 | Inside a background session the `auto` launcher resolves to `orca-tab`, because the inherited Orca markers are always present (read from the code). | `launchers.py` (`choose`) | Orca markers are ignored where `CLAUDE_JOB_DIR` is set (4.1) |
| D6 | `doctor` reports ready while `claude --bg` refuses a workspace that was never trusted (`Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`). | `doctor.py` | A required check, Workspace trust, reads the trust record (12.7) |
| D7 | The `orca-tab` launcher needs the project to be a workspace Orca knows (`selector_not_found` otherwise), and `doctor` does not say so. | `launchers.py` (`orca-tab`), `doctor.py` | `doctor` lists it as a warning that says it was not checked; the launcher's error and the notice name the cause and the fix (3.7, 12.7) |
| D8 | A spawn that fails because of the environment (an untrusted workspace, an unknown Orca workspace) is recorded as a problem in Asterism itself. | `launchers.py` | Classified as a condition of the environment: nothing is recorded, and the user is told through the command's output and a notice to the assistant (3.7) |
| D9 | Each failed spawn leaves a `retired` registry entry and the mail stays new, so later deliveries retry it (the retry is read from the code). | `courier.py` | A failed spawn leaves no entry. Retries wait longer each time and stop after `spawn_max_attempts`; `asterism session retry` starts them again. (Since then the courier no longer stops, see 3.7.) |
| D10 | `hr sync` treats the `claude agents` state `blocked` as waiting on a permission prompt; sessions that ended a turn saying they could not go on were `blocked` with no prompt (the false notice is read from the code). | `hr.py` | The notice repeats what the listing says (`state`, `status`, `waitingFor`) and claims no prompt (section 6) |

What the re-verification showed besides [measured]: `claude agents --json` did list the session right after `claude --bg` returned, but the session's own `SessionStart` hook bound the real ID first; one full cycle of deliver, acknowledge, reply and close with `claude-bg` took 12 seconds; a wake by stop and resume without flags kept the ID; a background manager delegating through `auto` spawned `claude-bg`, although its environment carried another terminal's Orca markers; all three delivery paths of 3.3 were seen (`decision: block` in the `Stop` hook, the `asyncRewake` waiter, stop and resume). Still unverified: whether `claude --bg` accepts a workspace whose trust is recorded only for a folder above it (12.7 has the documented rule), the growing wait between retries, a failed close, D10, and the `orca-tab` and `tmux` launchers on 0.4.0.

Observed as well, and working as designed: when a turn ends normally, mail delivered to that session is acknowledged automatically, also when the session was told not to acknowledge it.

### 9.2 Found in the re-verification

Found on 2026-12-31 in the re-verification of 0.4.0. None of them stopped a task in that run. All five are fixed in the code since then, and the fixes are tested with stubs. None of the fixes has been run with real sessions yet.

| # | Finding | Where (0.4.0) | Fix: in the code, not re-verified |
| --- | --- | --- | --- |
| N1 | A possible race, not triggered. When a turn ends, the registry entry is marked `closed` first, and the detached process runs `claude stop` two to three seconds later [measured window]. Mail arriving in that window makes the courier resume a session that is still running, which makes Claude Code start a copy, and the scheduled close does not check whether the session was taken up again (the consequences are read from the code). | `hooks.py` (mark closed, then schedule the close); `courier.py` (resume a closed session); `launchers.py` (`do_close`) | A `closing` state that the courier neither delivers to nor resumes; the `Stop` hook decides under the courier's lock; the scheduled close rechecks under the registry lock and stops nothing when the session was taken up again; a delivery pass follows the close; no session is resumed while `claude agents --json` lists it with a process (3.3, 3.5) |
| N2 | Mail that has to wait writes a `deliver ... wait` line to the journal on every delivery pass, so the journal grows without bound while the monitor runs. For the assistant the stated reason, the session limit, is wrong: no assistant session was registered. | `courier.py` | A wait is written when it starts and when its reason changes. The assistant's wait says that no session of the position is open (3.2) |
| N3 | A failed spawn leaves its `settings-<token>.json` in `.asterism/run/`, although 3.7 says that nothing is left behind. | `launchers.py` | The file is removed with the entry, also for a spawn that never started; `hr sync` removes what earlier versions left (3.7) |
| N4 | A failed manual `asterism session spawn --launcher orca-tab` puts the whole position on hold and notifies the assistant, although the position's own launcher would not meet that cause. | `launchers.py` (`_failed`) | A start run by hand is not counted: no hold, no notice (3.7) |
| N5 | Cosmetic: `closed_reason` changes from `task finished` to `other` when `SessionEnd` runs; a stopped session leaves its `wait-<session>.json`; a session spawned with a first prompt is registered as `idle` for under a second. | `hooks.py` | `closed_reason` stays and `SessionEnd`'s reason is `end_reason`; the waiter's marker is removed when the session is closed, and the waiter removes it itself on SIGTERM; `SessionStart` leaves the activity of a session that was started with a prompt alone (3.1, 3.5, 3.7) |

Added in the same change, tested with stubs and [unverified] with real sessions, listed here so that the next real-session run can take them one by one:

- The retries that never stop, the wait that stops growing at `spawn_max_attempts`, and the retirement of a session that cannot be resumed (3.7).
- The fallback to `claude-bg`, and the two ways the launcher's own failure is recognized that were not triggered: `runtime_unavailable` from the Orca CLI and tmux without a server (3.7).
- That `claude agents --json` shows a stopped session without a process soon enough for the resume that follows a stop (3.3).
- The automatic monitor: that a monitor a hook started outlives that session, and that exactly one runs (3.8).
- The refusal instead of a prompt: `permissions.denyInsteadOfPrompting` in a background session, the `PermissionRequest` hook's `deny`, and the allow rule for `orca-ide orchestration check` (section 6).
- The documented values of `waitingFor` in `hr sync`'s notice (6.3), and the trust rule by repository root in `doctor` (12.7).

### 9.3 The assistant without `/bg` and `/clear`

Tried on 2026-12-31 on the development machine (Claude Code 2.1.352, Orca 1.4.326), while section 5 was being built, in a throwaway project and with every session on `claude-haiku-5-5`: 12 session starts in all, resumes and copies included, at most 2 alive at once, the sessions hosted in tmux panes and in one Orca tab that were created for it. It was also the first real run of version 0.5.0. The items continue the numbering of the table above.

| # | Question | Result |
| --- | --- | --- |
| 21 | What does `claude attach <short ID>` do and return when the user leaves, and when the session is stopped? | It returns 0 in every case [measured]. `Ctrl+Z` returns to the shell at once. `←` on an empty prompt, `/exit` and a double `Ctrl+C` lead into agent view, which lists all background sessions of the machine, and from there a double `Ctrl+C` returns to the shell; the session runs on in every case and no `SessionEnd` fires. When the session is stopped from outside (`claude stop`), `claude attach` prints ``Session <id> has exited — run `claude attach <id>` to resume it.`` within a second and returns 0. So the exit code tells nothing apart (5.3). |
| 22 | Does attaching to a stopped session resume it? | Yes [measured]: `claude attach <short ID>` restarted the session under the same ID in about two seconds (`SessionStart`, source `resume`). |
| 23 | What does `/bg`, typed into an interactive session, do to its ID and its registration? (item 10) | The session does not keep its ID [measured]. The interactive session ends (`SessionEnd`, reason `prompt_input_exit`), the terminal prints `backgrounded · <short ID>` and returns to the shell, and a new background session starts under a new ID (`SessionStart`, source `fork`). `--plugin-dir` is carried along, so the plugin's hooks run in it. The job's `state.json` names the session it came from as `movedFromSessionId`. Asterism registered the new session as one more session of the assistant, so the open tasks would have stayed with the ended one (read from the code); it now takes that session's place (4.4, 5.5). That is tested with stubs. |
| 24 | Which `reason` does `SessionEnd` give? | `other` when a background session is stopped with `claude stop`, and `other` when the terminal of an interactive session is closed (an Orca tab, closed with `orca terminal close`); `prompt_input_exit` at `/bg` [measured]. `/exit`, `Ctrl+D`, `/clear`, `/resume` and a logout were not tried. |
| 25 | Is a copy made from a running interactive session usable as the assistant? | Yes [measured]. `claude --bg --resume <ID> --fork-session` with `--name`, `--model`, `--plugin-dir` and `--settings` started a background session under a new ID (`SessionStart`, source `fork`) that had the whole conversation and the plugin, registered through its spawn token and answered its first prompt. The original went on running in its terminal. |
| 26 | Does a session that began interactively continue in the background under its ID after its process has gone, and with which flags is the plugin loaded again? | Yes, with the flags given [measured, twice]: `claude --bg --resume <ID>` with `--name`, `--model`, `--plugin-dir` and `--settings` continued the session in place, under the same ID, as a background session (`CLAUDE_JOB_DIR` set, `SessionStart` with source `resume`), with the plugin loaded and no copy. That differs from a session that already is a background session, where any flag starts a copy (item 4). Without flags it was not tried. |
| 27 | Is a long hook `timeout` accepted, and is the waiter alive? (item 3) | `timeout: 86400` was accepted: the waiter started at `SessionStart` and at `Stop` and stayed [measured, for the minutes of the run; a full day was not waited out]. It woke an idle background session and an idle interactive one about a second after the mail arrived; the interactive case was missing in item 3. Claude Code hands the waiter's text to the model as a task notification titled `Stop hook feedback`, and `UserPromptSubmit` fires for it. |
| 28 | Is an attached background assistant woken by a stop and a resume, and does the user stay with it? | Yes [measured]: the delivery took 1.2 seconds and reported `woken`, the session kept its ID (`SessionEnd` with `other`, `SessionStart` with `resume`, then `UserPromptSubmit` with the mail), and `asterism assistant start` attached to it again within two seconds. |
| 29 | Can an interactive session prove that an Orca terminal is its own, and is it woken through it? | Yes [measured]. In a session started in an Orca terminal, `claude` and the shell above it sit on the terminal and carry `ORCA_TERMINAL_HANDLE`; the process that started the shell, `orca-terminal-host`, does not. The handle recorded at `SessionStart` was the one `orca terminal create` had returned. `orca terminal show --json` reports `handle`, `connected`, `orphaned` and `agentIdentity`, and neither a session ID nor a process. With its waiter killed, the session was woken with `orca orchestration send`: Orca typed its check command, the session ran it and acknowledged the task, in `auto` mode without a prompt. The refusals (a tmux pane that inherited the handle, a terminal that changed) are tested with stubs. |
| 30 | Does `claude --resume <session ID> "<prompt>"` in a terminal deliver a prompt to a running background session? | Yes [measured]: it prints `Sent your prompt to the background session (<short ID>); opening it…` and attaches; the prompt arrives as `UserPromptSubmit` in the same process, and it waits for the end of the turn while the session is busy. It returns 0 when left. Two terminals can be attached to one session at once. |
| 31 | Does a session act on a user's prompt that reaches it as mail? | No [measured, once, on `claude-haiku-5-5`]: the session told the user that such a text had arrived as hook output, did not act on it, and asked to be told directly. That is why a prompt typed during a handover is carried by `asterism assistant start` as a prompt (5.4), and the mail only asks the session to show the text. |
| 32 | How does the trust dialog appear when `claude --bg` is started from a terminal? | Claude Code shows it in that terminal ("Accessing workspace: ... No, exit / Yes, I trust this folder") [measured]. Declined, it prints `Claude Code didn't start because this folder isn't trusted.` and exits with 1, and no session exists. Accepting was not tried; no trust prompt was accepted in any run. |
| 33 | How long does a handover at the limit take? | In three runs the successor's `SessionStart` arrived 0.3 to 0.4 seconds after it was started, and the predecessor was retired and stopped 0.5 to 0.55 seconds after the handover began [measured]. The successor told the user that it took over and read the handoff note. A prompt submitted inside that half second was refused by the predecessor's hook and reached the successor as a prompt, carried by `asterism assistant start`, which acted on it. A prompt during the planned delay called the handover off and was processed. |
| 34 | Did version 0.5.0 work in its first real run? | A background assistant started, registered under its real ID and answered. The monitor started by itself. One defect, below. |

**A defect of 0.5.0, found in this run and fixed.** A session that was restarted without a prompt had no mail waiter: `claude attach` on a stopped session, for one. `SessionStart` runs the waiter beside the hook that registers the session; the waiter found the session `closed`, as the stopped process had left it, and gave up at once. It now waits for the registration of its own process (3.3). A session resumed with mail was not affected, because the end of that turn starts a waiter.

**Still unverified.**

- A full day of the waiter, and what Claude Code does when the `timeout` is reached.
- Accepting the trust dialog through `asterism assistant start`.
- `asterism assistant background` inside Orca: the tab for the new view (the tmux window was seen).
- A handover that fails, and `asterism hr sync` settling one whose process died.
- A session whose process is killed without `SessionEnd`, and Claude Code starting a copy instead of continuing in place.
- `/bg` with the fix: that `state.json` names the session it came from at the moment `SessionStart` runs.
- The supervisor stopping an idle background assistant after about an hour [docs: agent-view, `claude daemon --help`], and mail resuming it.
- `SessionEnd` at `/exit`, `Ctrl+D`, `/clear`, `/resume` and a logout.
- Everything in 9.2 that was listed as unverified there stays so: this run started no position session.

## 10. What is not implemented

- Typing keystrokes into a terminal: still not done, and `/bg` and `/clear` are no longer needed, see 5.6.
- Turning an assistant the user opened with plain `claude` into a background session at its start, unasked: it happens when the assistant runs `asterism assistant background`, or when its process ends with work pending (5.5). The session the user chose to type into is not taken away under them.
- Opening a window for the assistant outside Orca and tmux: no script can open one in a plain terminal emulator; the session says which command opens it (5.5).
- Waking an assistant in a plain terminal whose mail waiter is gone: its mail waits for the next prompt (3.3).
- Carrying attachments of a prompt typed during a handover: only its text is kept and passed on (5.4).
- Approving anything for an unattended session: a permission prompt is refused, never answered with an approval (6.2). What a position session may do is decided by the user, in `.asterism/claude-settings.json` or the Permission mode column.
- A fallback for an untrusted workspace, and accepting the trust prompt: only the user can do that (3.7, 12.7).
- A fallback on resume: a session is resumed by the launcher that started it. One that cannot be resumed for a reason of its own is retired and replaced (3.7).
- Checking whether Orca runs or knows the project before a spawn: that would execute the Orca CLI for nothing; the spawn itself finds out, and `claude-bg` stands in (3.7).
- `inotify`: polling is used instead, see 1.2.
- Installing and enabling the systemd unit: only the template `systemd/asterism-monitor@.service` is provided. It is not needed for the monitor to run: the monitor starts by itself while there is work (3.8).
- Other agents, such as Codex, as the runtime of position sessions: the requirements do not ask for it.
- Publishing on claude.ai: the `bin/` directory is not accepted there. There is no plan to publish there. (The plugin icon now exists: `assets/asterism-icon.png`, named in `plugin.json`.)
- A free-text field in a report: decided against, see 11.3.
- Looking for an existing issue with the same report id before filing: it would be a request to GitHub before the user has confirmed.
- Labels on the filed issue: whether `gh issue create --label` works for a label the repository lacks, or for a reporter without the right to set labels, is [unverified]. The title starts with `[report]` instead.
- Recording a failed close, and a mail file that cannot be parsed: see 11.4. The second is skipped silently, as before; there is no error path to record it from.

## 11. Quick Issue: reporting a problem in Asterism itself

The requirement was added on 2026-12-30: when a problem occurs, quickly file an Issue to the current repository, without any confidential information; whether to file and send it is up to the user. "The current repository" is Asterism's own repository, so this reports problems in Asterism (a hook error, a courier or mailbox failure, a session that fails to spawn), not problems in the project Asterism is used in. The implementation is `lib/asterism/issue.py`.

In this section [docs] also covers the output of `gh issue create --help`, `gh help environment` and `gh help exit-codes` from GitHub CLI 2.104.0 on the development machine, read on 2026-12-30. During development no issue was filed, no real `gh issue create` was run and no browser was opened.

### 11.1 Established means

| Means | Used | Why |
| --- | --- | --- |
| `gh issue create --repo <host/owner/name> --title <title> --body-file -` | yes, to send | It files under the user's own `gh` login, so Asterism holds no credential. `--body-file -` reads the body from standard input [docs], so the text the user was shown is the text that is sent, with no file in between. The help says of `--title` and `--body` "Will prompt for one otherwise" [docs]; both are given, and `GH_PROMPT_DISABLED` is set too, which disables interactive prompting [docs]. `GH_NO_UPDATE_NOTIFIER` turns off gh's own version check [docs]. Exit code 4 means that authentication is required [docs] |
| `gh issue create --web` | no | It "open[s] the browser to create an issue" [docs]. The page is prefilled through its address, so opening it already carries the title and the body to GitHub, before the user has pressed Submit. It also needs a desktop browser |
| The prefilled new-issue address, `/issues/new?title=...&body=...` | no | The same: opening it is sending. The text would also stay in the browser's history. An address can only be so long; the limit was not looked up [unverified] |
| GitHub issue forms, `.github/ISSUE_TEMPLATE/*.yml` | yes, for filing by hand only | A form shapes what a person types in the browser; `gh issue create` with a title and a body does not go through it. `problem-report.yml` is for the user who has no `gh`: it warns against confidential content, takes the pasted report, and has a required confirmation box. How GitHub renders it is [unverified] |
| `gh api` on the issues endpoint | no | The same request with less checking of its arguments. Nothing is gained |
| ABRT, Fedora's crash reporter | no | `abrt-cli` and its Python hook (`python3-abrt-addon`) are installed on the development machine [measured]. It collects crashes for the whole system and has its own `report` command [docs]; where that sends them was not checked [unverified], and it is not a GitHub repository of ours. It is also not on every RPM-based system |
| Secret scanners (gitleaks, trufflehog, detect-secrets) | no | None is installed on the development machine [measured], none is in the Python standard library, and Asterism installs nothing. The redaction patterns follow the token shapes such tools look for |
| The standard library: the traceback object, `platform`, `pwd`, `socket.gethostname`, `ast` | yes | Frames are read from the traceback object (file, line, function). `platform` gives the Python version, the kernel release and the machine type. `pwd` and `socket.gethostname` give the names the redaction pass looks for. `ast` checks that a function name is real. `platform.node()` and `uname -n` are the host name, and `uname -v` can hold the host a kernel was built on, so none of them goes into a report. `socket.getfqdn()` asks DNS and is never called |
| Claude Code permission rules (an `ask` or `deny` rule for `Bash(asterism issue send*)`) | no | See 11.2 |

### 11.2 The user decides: drafting is local, sending needs the user at a terminal

Two facts make this the hard part:

- `.asterism/claude-settings.json` allows `Bash(asterism *)`, so any `asterism` subcommand runs without a prompt when an agent calls it. A subcommand that sends would send with nobody asked.
- Opening a prefilled new-issue page sends the title and the body in the address. Opening it is sending, so it has to be the user's own action as well.

What a command started by Claude Code looks like, on the development machine with Claude Code 2.1.352 [measured from the Bash tool of an interactive session inside Orca]:

- standard input, output and error are not terminals;
- there is no controlling terminal: opening `/dev/tty` fails with `ENXIO`;
- the environment has `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_ENTRYPOINT` and `CLAUDE_PID`;
- a process named `claude` is among its ancestors.

The shell of the Orca terminal in which that session was started has none of the four variables [measured, from its `/proc/<pid>/environ`, names only]. Claude Code sets them for what it starts, so a person typing in a terminal is not refused because of them.

The mechanisms that were considered:

| Mechanism | Verdict |
| --- | --- |
| A send command that an agent may call, with a Claude Code permission prompt (an `ask` rule) as the user's confirmation | Rejected. The prompt shows a command line, not the text of the report. The rule would live in `.asterism/claude-settings.json`, which position sessions load and the assistant does not, and which `asterism init` never rewrites in a project that was set up earlier. In a mode that answers prompts by itself, the user is not the one who decides |
| Print a `gh issue create` command for the user to paste | Rejected as the main way. The body would sit in a file between the review and the sending, where anything can change it, and the command is long. It is what filing by hand comes to when `gh` is missing |
| `gh issue create --web`, or a prefilled address | Rejected: opening is sending |
| Drafting is local and may be called by an agent; sending is a command that only runs for a person at an interactive terminal, who reads the text and types a one-time code | Chosen |

How `asterism issue send [id]` works:

1. It refuses when the environment has any of `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_PID`, `CLAUDE_JOB_DIR`, `CLAUDE_PLUGIN_ROOT`, `CLAUDE_PROJECT_DIR`, `ASTERISM_SPAWN` or `ASTERISM_SESSION`. The first four were measured. `CLAUDE_JOB_DIR` marks a background session (5.1). `ASTERISM_SPAWN` is set for every position session Asterism spawns (4.2); `ASTERISM_SESSION` was its name in version 0.3.0. `CLAUDE_PLUGIN_ROOT` and `CLAUDE_PROJECT_DIR` are set in hook commands only [measured, item 16 of section 9].
2. It refuses unless standard input and standard output are both terminals.
3. It refuses when a `claude` process is among its ancestors, read from `/proc`. A pseudo-terminal with the markers removed from its environment, started from the Bash tool, was stopped here [measured, against the `gh` stub].
4. It prints the complete title and body, and the repository they would go to.
5. It asks for a four-digit code that is new on every run. Anything else, an empty line included, cancels.
6. Only then it runs `gh issue create`, and pipes it the same string it printed.

No flag, environment variable or configuration key skips a step. `ASTERISM_GH_BIN` only names the `gh` executable; the tests use it for the stub. The MCP server has no tool that sends, and no hook sends.

When `gh` is not installed, the command prints the text and the plain address `https://<host>/<owner>/<name>/issues/new/choose`, which carries nothing, and the user pastes the report there. When `gh` is not logged in (exit code 4), nothing is filed and the user is told to run `gh auth login` themselves.

What this guarantees, and what it does not. No `asterism` command, hook or MCP tool makes report data leave the machine without the user. It cannot stop a process that runs as the user from faking a terminal: tmux, `expect`, or a new Orca terminal with typed keystrokes would pass the checks. Each of those needs a command other than `asterism`, which the `Bash(asterism *)` rule does not allow, and typing into a terminal, which Asterism never does (5.6); the skill forbids them in so many words. An agent that is allowed to run `gh` freely can also file an issue without Asterism. Claude Code's permissions govern that, not this tool.

One false refusal is known: a shell in a tmux server that was first started from inside a Claude Code session inherits that server's environment, the markers included. Running the command from another terminal works.

### 11.3 No confidential information: an allowlist first, redaction second

**The first layer is an allowlist.** A report is assembled from these fields and from nothing else:

| Field | Source | What it may be |
| --- | --- | --- |
| Component | the error path that recorded it, or `--component` | one of a fixed list: `hook:<event>`, `launcher:<name>`, `cli:<subcommand>`, `courier`, `monitor`, `mailbox`, `registry`, `hr`, `assistant`, `lifecycle`, `table`, `mcp`, `other` |
| Kind | the error path, or `--symptom` | one of a fixed list, such as `unhandled-exception`, `spawn-failed`, `mail-not-delivered` |
| Error type | the class of the exception | a builtin exception, `asterism.core.AsterismError`, or one of a dozen named standard-library exceptions |
| Errno | `OSError.errno` | a name from `errno.errorcode`, such as `ENOENT` |
| Exit code | the external command that failed | an integer from -255 to 255 |
| Traceback | the traceback object | per frame: a file of Asterism's package or of the Python standard library, relative to it; a line number; a function that this file defines. Any other frame is only counted |
| Occurrences | the counter of the record | an integer |
| Asterism, Python and Claude Code versions | `core.VERSION`, `platform`, `claude --version` | digits and dots; a Python version may end in `a1`, `rc2` or `+` |
| OS | `ID` and `VERSION_ID` in `/etc/os-release` | a distribution from a fixed list, otherwise `other`; a version of digits and dots |
| Kernel and machine | `platform.release()`, `platform.machine()` | the numeric start of the release, such as `7.3.10-300`; an architecture from a fixed list |
| Inside Orca, inside tmux, default launcher, MCP switch | the environment and `config.json` | yes or no; a launcher name from the list; on or off |

What never enters: exception messages, mail (bodies, subjects, ids), task text, transcripts, session ids, position names (an added position can be named after the project), paths, the project's name, the values of environment variables, host names, user names, email addresses, timestamps, and the output of external commands.

Capture already keeps only these fields, so `.asterism/issues/` holds no free text either. The record on disk is still not trusted, because any session can write files there. Every value is checked again when a report is rendered:

- a component or a kind that is not on its list becomes `other`;
- an exception type has to be found in `builtins` or in the fixed set;
- a frame's file has to exist in the installed package or in the standard library, and its function has to be defined in that file, which is checked by parsing the file with `ast`;
- a version has to match its shape, and whatever fails becomes a fixed word such as `unknown`.

The tests rewrite a stored record with secrets in every field and check that none of them reaches the text.

There is no free-text field. A problem that was not recorded is described with `asterism issue draft --component <from the list> --symptom <from the list>`. A description in the user's own words belongs in the issue after it is filed, where the user writes it themselves.

**The second layer is a redaction pass** over the finished title and body, in this order:

1. private-key blocks, from `-----BEGIN ... PRIVATE KEY-----` to the matching end line, or to the end of the text when there is none;
2. anything with a URL scheme (`scheme://...`), credentials included;
3. tokens in known shapes: GitHub (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`), Anthropic (`sk-ant-`), other `sk-` keys, GitLab, Slack, AWS access key ids, Google API keys, npm, Hugging Face, Stripe, JSON Web Tokens, and the value after `Bearer` or `Basic`;
4. the value in `NAME=value` or `NAME: value` when the name contains `token`, `secret`, `password`, `api_key`, `access_key`, `private_key` or `credential`;
5. email addresses;
6. this project's root path with everything under it, then the home directory with everything under it;
7. as whole words, in any letter case: the name of the project directory, the login name, the real name from the password database, the host name and its short form. Names shorter than three characters are skipped, and so are a few that identify nobody (`localhost`, `fedora`, `root` and the like) and the tool's own name;
8. any other absolute path, IPv4 addresses, UUIDs, hexadecimal strings of 32 characters or more, and any unbroken run of 40 or more letters, digits and `+/_=-`.

Each hit becomes `[redacted:<kind>]`. After that, every character that is not printable ASCII or a newline becomes `?`, so that a terminal shows exactly what is sent, and `@` becomes `(at)`, so that a report can never notify a GitHub account. The pass reads the machine's names locally (`pwd`, `socket.gethostname`, `/etc/hostname`) and asks no network. On an ordinary report it finds nothing; `draft` says so when it did replace something, because that means the first layer let something through.

Its limits are why it is the second layer and not the first: it knows this machine's names, not the names of other machines. A bare internal host name with no scheme in front of it is not recognized.

**The user sees the final text.** `draft` and `show` print it. `send` renders it again from the validated record, prints it, and pipes that same string to `gh`.

### 11.4 Where problems are captured

| Error path | Recorded as |
| --- | --- |
| An exception other than `AsterismError` anywhere under `asterism <command>` | `cli:<command>`, `unhandled-exception`. The traceback is printed as before, followed by one line that names the report id |
| A hook handler: an unexpected exception, or an `AsterismError` that the hook swallows | `hook:<event>`, `unhandled-exception` or `error` |
| `launchers.spawn` and `launchers.resume`: the external command failed, or Orca returned no handle, and the cause is not a condition of the environment (3.7) | `launcher:<name>`, `spawn-failed` or `resume-failed`, with the exit code |
| `launchers.wake`: `orca orchestration send` failed | `launcher:<name>`, `wake-failed`, with the exit code |
| `hr.sync`: a session that is still `starting` after 120 seconds, has no process and is not listed by `claude agents --json` | `launcher:<name>`, `session-never-started` |
| `courier.sweep_acks`: mail given up on after `max_attempts` deliveries | `courier`, `delivery-gave-up` |
| The monitor loop catching an `AsterismError` | `monitor`, `error` |

Not recorded: an `AsterismError` from a command somebody typed (a wrong mail id is the caller's error, not a problem in Asterism); a start that failed because of the environment, that is an untrusted workspace, a project Orca does not know as a workspace, a missing command, or a launcher's program that is not running (3.7); a failed close (closing a session that has already exited is expected to fail; real sessions were not observed [unverified]); a broken pipe.

The state is `.asterism/issues/reports.json`, written under a file lock:

- One record per distinct problem. The id is the first ten hex digits of a SHA-256 over the Asterism version, the component, the kind, the exception types with their frames, and the exit code. The same problem again only raises a counter.
- At most 20 records. When the store is full, filed reports go first, then the oldest problems nobody drafted; drafts go last. A record keeps at most 3 chained exceptions with 25 frames each.
- A record is `recorded`, then `drafted` (the facts about the environment are added, and the user can review it), then `sent` (with the URL of the issue). A problem that recurs after it was filed is counted and not offered again.
- The directory holds its own `.gitignore` with `*`, so it is also ignored in projects that were set up before this feature. New projects get `issues/` in `.asterism/.gitignore` as well.
- Recording never raises. A failure path must not fail a second time because of it.

So that a recorded problem gets seen, a crashed command says so on standard error, and the assistant's position brief at `SessionStart` gets one line when there are problems nobody has looked at. Whether a real session shows either one is [unverified].

### 11.5 The target repository

The target is read from the `repository` field of the plugin's own `.claude-plugin/plugin.json` (`https://<host>/<owner>/<name>`) each time it is needed. It is passed to `gh` as `--repo <host>/<owner>/<name>`, host included, so that `GH_HOST` cannot move it, and `GH_REPO` is removed from the environment `gh` gets. A fork that changes its manifest reports to itself. A manifest without a usable `repository` makes drafting and sending fail with a message.

`plugin.json` now declares `network.hosts: ["api.github.com"]`. That is the host `gh` is expected to talk to for a repository on github.com; no request was made, so it was not observed [unverified]. `claude plugin validate` accepts the field and lists the host as declared [measured]. Nothing reaches it except `gh issue create`, after the user's confirmation.

### 11.6 Surfaces

- Command line: `asterism issue list|draft|show|send|discard`.
- Skill: `skills/asterism-issue/SKILL.md` tells an agent to draft, to hand the send command to the user, and what never to do.
- MCP: `issue_list` and `issue_draft`. They need no position. There is no tool that sends.
- Tests: `gh` is the stub `tests/stubs/gh`, reached through `ASTERISM_GH_BIN`. A pseudo-terminal from the standard library's `pty` stands in for the user's terminal.

## 12. Doctor: what "ready" means

`asterism doctor` answers one question before any real session is started: can Asterism's expected behavior run on this machine and in this project? The behaviors of section 9 can only be verified where the prerequisites hold, so the command that says whether they hold has to be reliable and must not disturb anything. The implementation is `lib/asterism/doctor.py`. `asterism init` runs the same checks when it has finished and prints their summary; its exit code stays its own (non-zero only when the position table has problems).

### 12.1 Read-only and local

- It changes nothing: no file is written, nothing is installed, no service and no session is started. The tests compare the project tree before and after a run [measured].
- It asks nothing of the network. One external command is run, `claude --version`, the same one drafting a report runs (item 15 of section 9). Everything else is answered by finding a command on `PATH` or by reading a file: `/etc/os-release`, the plugin's own files, the project's files, the type of the user manager's socket, the first 16 KiB of a candidate for the Orca CLI, the `.git` entry of the folders from the project upward, and one key of Claude Code's own configuration file (12.7).
- No other tool is executed, not even with `--version`. A version is only needed where a minimum is stated, and that is Claude Code alone.

Established means that were looked at:

| Means | Used | Why |
| --- | --- | --- |
| `claude doctor` | no | It checks "the health of your Claude Code installation" [docs: `claude --help`]. That is a different question: it knows nothing of Asterism's minimum version, launchers or project files. It was not run during development |
| `gh auth status` | no | It contacts GitHub. `gh` is only used by `asterism issue send`, which already reports a missing login at the moment it matters (exit code 4, section 11.2). There is no flag that turns such a check on |
| `systemctl --user is-system-running` | no | A request to the user manager. The file type of `$XDG_RUNTIME_DIR/systemd/private`, its socket, answers the same question by reading |
| `git check-ignore` | no | It needs git and a repository. The lines of `.asterism/.gitignore` are compared with the ones `init` writes |
| `git rev-parse --show-toplevel` | no | It needs git, which is optional. The repository root is found by reading: the nearest folder upward that holds `.git`. Where `.git` is a file, its `gitdir:` line tells a linked worktree, whose root is the main checkout's, from a submodule, which is a repository of its own |
| `rpm`, `dnf` | no | The distribution family is read from `ID` and `ID_LIKE` in `/etc/os-release` |
| `shutil.which`, `platform`, `sys.version_info`, `os.access`, `os.stat` | yes | The standard library answers everything else without running anything |
| Reading `projects[<path>].hasTrustDialogAccepted` in Claude Code's configuration file | yes | It is where Claude Code records an accepted trust prompt (12.7). No command reports it without starting a session |
| Running `claude` in the project to see whether the trust prompt appears | no | It starts a session, and accepting the prompt is the user's decision |
| `orca worktree ps --json`, which lists the workspaces Orca knows | no | It executes the Orca CLI (12.4). Orca's own files under `~/.config/orca` are databases with no published format |

### 12.2 The definition

Every check ends in one of three states, with what was observed and, when it is not ready, how to fix it:

| State | Meaning |
| --- | --- |
| `ready` | the check passed |
| `warning` | usable, but something may not behave the way Asterism was developed and tested |
| `missing` | absent or unusable |

A check is also required or optional. Required means that Asterism's expected behavior needs it on this machine or in this project.

**The result is ready when no required check is `missing`.** A `warning` never changes the result, and neither does an optional check that is `missing`. `asterism doctor` exits with 0 when the result is ready and with 1 when it is not; `--json` prints the same report with `ready`, `project`, `missing`, `warnings`, `optional_missing` and the list of checks.

The project is the root given with `--root`, otherwise `ASTERISM_ROOT`, otherwise the nearest position table from the current directory upward. A root that was named is checked even when it holds nothing. When there is no project, only the machine is checked, the optional components stay optional, and the result says that no project was checked.

### 12.3 The checks

| Check | Required | Ready when |
| --- | --- | --- |
| Linux | yes | the system is Linux |
| x86_64 | yes | the machine type is `x86_64` |
| Distribution | no | `/etc/os-release` names an RPM-family distribution. Anything else is a warning: Asterism was not run there |
| Python 3.9+ | yes | the running interpreter is 3.9 or later and `python3` is on `PATH`, because `bin/asterism`, which the hooks start, runs that name. A `python3` on `PATH` that is another interpreter is a warning |
| bash | yes | `bash` is on `PATH` |
| Claude Code 2.1.345+ | yes | `claude --version` prints 2.1.345 or later, the minimum the README states |
| git | no | `git` is on `PATH`. Asterism never calls it; a `claude --bg` session moves into a git worktree before it changes files [docs]. Missing is a warning |
| Asterism plugin files | yes | `bin/asterism` is executable, `hooks/hooks.json` and `.claude-plugin/plugin.json` parse, and the three templates exist |
| Orca CLI | when a position opens in an Orca tab from this environment | see 12.4 |
| tmux | when a position uses the `tmux` launcher | `tmux` is on `PATH` |
| GitHub CLI | no | `gh` is on `PATH`. Only `asterism issue send` uses it |
| systemd user session | no | `systemctl` is on `PATH` and the user manager's socket exists. Only the monitor unit needs it |
| Position table | yes | it exists, it parses, and the checks behind `asterism table check` find no problem |
| State directory | yes | `.asterism/` exists and can be written to |
| `config.json` | yes | it exists, it is a JSON object, and every known key has a valid value. An unknown key is a warning |
| `claude-settings.json` | yes | it exists, it is a JSON object, and `env`, `permissions`, `permissions.allow` and, when it is there, `permissions.denyInsteadOfPrompting` have the right shape. Without a `Bash(asterism ...)` rule it is a warning |
| Mailboxes | yes | every position in the table has its `tmp`, `new`, `cur` and `done` |
| Runtime state ignored | yes | `.asterism/.gitignore` has the lines `init` writes. `issues/` is not asked for, because that directory ignores itself (11.4) |
| Launchers in use | no | always; it lists which launcher opens which position |
| Launcher fallback | no | always, except that `launcher_fallback: none` is a warning while a position uses a launcher other than `claude-bg`. It lists which launcher falls back to `claude-bg` for which positions (3.7) |
| Unattended prompts | no | a position session refuses what would be a permission prompt (6.2). It is a warning when prompting was turned back on, by `unattended_prompts: ask` or by `permissions.denyInsteadOfPrompting: false` in `claude-settings.json`: a position session then waits at a prompt |
| Workspace trust | yes | Claude Code's configuration file has a trust record that covers the project by the documented rule: for the root of the git repository the project is in, or, outside a repository, for the project or a folder above it. A file that cannot be read is a warning; no covering record is missing. See 12.7 |
| Orca workspace | no | never. It is listed only when a position opens in an Orca tab, and always as a warning that says it was not checked. See 12.7 |
| Git repository | no | the project is inside a git repository. Outside one it is a warning: what a background session does there is [unverified] |

Notes on a few of them:

- The project checks are exactly what `asterism init` sets up. A file or directory that is absent names `asterism init` as its fix, and `init` creates it without overwriting anything. A file that exists but is wrong (a table with problems, a configuration file that does not parse, a `.gitignore` that lacks lines) is left alone by `init`; its fix says what to correct.
- `core.read_json` returns the default for a file it cannot parse, so a broken `config.json` silently becomes the defaults and an invalid `launcher` silently becomes `auto`. `doctor` parses the two configuration files itself and reports exactly that.
- Whether a launcher is needed is decided the way the courier decides it: the Launcher column first, then `launcher` in the configuration, and for `auto` the environment (4.1). `doctor` can only resolve `auto` for the environment it runs in, and says which one that is. Run inside Orca it reports `orca-tab`; run in a plain shell, or in a background session whatever Orca markers that inherited, it reports `claude-bg`.
- Running in an Orca terminal does not by itself make the Orca CLI required. An assistant the user opened in an Orca terminal is woken through Orca only when its mail waiter is gone (3.3), and without the Orca CLI its mail waits for the next prompt, so nothing stops working. Until version 0.3.0 every such session was woken that way, and the check was required there.
- The Orca CLI and tmux stay required where a position's launcher reaches them, although `claude-bg` would stand in when they fail (3.7). Ready means that the launchers the project chose can work, not that something else would cover for them. The Launcher fallback check says what would.

### 12.4 The Orca CLI is never executed

On a Linux desktop `/usr/bin/orca` is GNOME's screen reader, a Python script that starts speaking when it is run [measured: read, not run, on the development machine]. The Orca CLI is installed as `orca-ide`; inside an Orca terminal `ORCA_CLI_COMMAND` names Orca's own shim for it, and the directory of that shim comes first on `PATH` [measured, Orca 1.4.326]. `core.tool("orca")` returns what `ASTERISM_ORCA_BIN` or `ORCA_CLI_COMMAND` names, and `orca-ide` when neither is set. It never returns the bare name `orca`, which in a shell outside Orca is the screen reader. (Before version 0.3.0 it fell back to that bare name, so a launcher or the monitor running outside an Orca terminal could start the screen reader.)

So `doctor`:

- takes as the Orca CLI what `ASTERISM_ORCA_BIN` or `ORCA_CLI_COMMAND` names, otherwise `orca-ide` on `PATH`, and never the bare name `orca`;
- executes no candidate at all. It resolves the path and reads the start of the file. A Python script that carries the header of the Orca project or imports the `orca` package is reported as the screen reader, also when a variable names it;
- compares that with what the launchers would run. They run `orca-ide` when neither variable is set; should they ever resolve to another bare name, `doctor` says so, says what that name is on this machine, and names `orca-ide` if that is on `PATH`. That is `missing` when the Orca CLI is required and a `warning` when it is not, because `asterism session spawn --launcher orca-tab` would still reach it.

Recognising the screen reader by its content is a guard, not a proof: a build of it that looks different would not be recognised. That is why nothing is executed either way.

### 12.5 What ready does not say

Ready is about prerequisites. It verifies none of the behaviors of section 9. It also does not check:

- that Claude Code is logged in, or that `claude --bg` works on this machine beyond the workspace being trusted;
- that the Orca application is running, that Orca knows the project as a workspace (12.7), or that `gh` is logged in;
- that a position session really refuses what would be a permission prompt. The check reports how the project is configured; what Claude Code does with it in a background session is [unverified] (6.2);
- the environment of the sessions Asterism spawns. `PATH`, `ORCA_CLI_COMMAND` and the Orca markers are read from the shell `doctor` runs in; a background session sees other values [measured, item 18 of section 9].

### 12.6 Surfaces

- Command line: `asterism doctor [--root <project>] [--json]`, and the summary at the end of `asterism init`.
- Skill: `skills/asterism-doctor/SKILL.md`.
- MCP: none. The checks are meant to run before any session exists, and a session without the Bash tool has no use for them.
- Tests: the group `Doctor` in `tests/test_asterism.py`, with the usual stubs. The screen reader is a planted file that would leave a marker if anything ran it. Claude Code's configuration file is a planted one as well, named by `ASTERISM_CLAUDE_CONFIG`; the tests check that it is byte for byte the same after every run and that nothing else from it appears in the output.

### 12.7 Workspace trust, and the Orca workspace

Both are conditions a script cannot meet for the user, and both stopped a spawn in the real-session run while `doctor` said ready (D6, D7).

**Workspace trust.** `claude --bg` refuses to start a session in a workspace that was never trusted: `Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`, exit code 1 [measured, section 9]. An interactive session shows the trust prompt instead and waits, which a session started by a script cannot answer [unverified for the launchers; it is how Claude Code starts in a new folder].

How Claude Code 2.1.352 records trust was established by reading only. No trust prompt was accepted and no file was written:

| Fact | Source |
| --- | --- |
| The record is `projects["<absolute path>"].hasTrustDialogAccepted` in `~/.claude.json`, a boolean | [measured] The file on the development machine has 21 entries under `projects`, each with that key. The key is named in the messages inside the `claude` binary (`... set projects[...].hasTrustDialogAccepted: true in ...`), and no other key in the file mentions trust |
| The keys are absolute paths with symbolic links resolved | [measured] Every key whose directory still exists equals its own real path |
| The project the user works in has `true`; a project deleted with `claude purge` has no entry | [measured] The maintenance workspace has `true`. The test project of the run of 2026-12-31 was trusted, used, then purged, and has no entry; the `--help` text of `purge` says it deletes the project's "entry in ~/.claude.json" |
| Inside a git repository trust is keyed on the repository root and covers the whole repository, apart from a git repository nested in it, such as a submodule. In a worktree it is the main checkout's root | [docs: permissions, "Project allow rules and workspace trust"]. Consistent with the file: none of the 12 trusted entries that still exist lies inside a repository below its root |
| Outside a repository trust is keyed on the folder Claude Code was started in and covers its subfolders, apart from a git repository nested in it, such as a clone | [docs: the same section] |
| Trust for the home directory is held for the session only and never saved | [docs: the same section] and [measured]: its entry has `false`, and the binary's message says "home-directory trust is never saved" |
| Before it starts or restarts a background session, Claude Code checks workspace trust for the folder the session runs in; where no dialog can appear, `claude --bg` exits with `Workspace not trusted` | [docs: the same section, and agent-view] and [measured, section 9] |
| With `CLAUDE_CONFIG_DIR` set, the file is `.claude.json` in that directory | [unverified] Not set on the development machine |

From this the check decides by the folder trust is keyed on. The repository root is found by reading, never by running git (12.1), with symbolic links resolved:

| Found | Status |
| --- | --- |
| the project is in a repository, and the repository root has a record with `true` | `ready`, also for a project in a subfolder: the whole repository is covered |
| the project is in a repository whose root has no record | `missing`. A record for a folder above the repository root does not count, and the report says so when there is one |
| the project is in a repository whose root has no record, and the project folder below the root has one | `warning`: the rule does not key on that folder, and what Claude Code does with such a record could not be established by reading |
| the project is not in a repository, and the project or a folder above it has a record | `ready` |
| the folder trust is keyed on is the home directory | `missing`: use a project directory |
| no record covers the project | `missing`: the user runs `claude` in the project once and accepts the prompt |
| the file is absent, unreadable or not a JSON object | `warning`: it could not be established |

Until version 0.4.0 a record that only a folder above the project had was a `warning` in every case, because the rule was only known from messages in the binary. With the documented rule it is `ready` outside a repository and does not count inside one. That `claude --bg` behaves as documented in both cases was not tried with a real session [unverified].

The check is required, because every project needs it: the assistant's own session cannot start without the prompt being accepted either. `doctor` opens the file for reading, looks at that one key along the project's path, and prints the path of the file and the path of the folder whose record it found. Nothing else from the file is printed or kept; the file holds account data. It never writes the file and never accepts a prompt: the fix is always the user's.

**The Orca workspace.** `orca terminal create --worktree path:<project>` works only for a project Orca knows as a workspace; for any other it answers `selector_not_found` [measured, item 6 of section 9]. Whether Orca knows a project can be asked of the Orca CLI (`orca worktree ps --json`, named in that error), which `doctor` never executes (12.4), or read from Orca's own databases, whose format is not published. So `doctor` does not check it. When a position opens in an Orca tab it lists "Orca workspace" as a `warning` that says exactly that, with the command the user can run. It is never `ready`, and it is not `missing` either, because nothing was observed. When the spawn then fails, the launcher says why (3.7).
