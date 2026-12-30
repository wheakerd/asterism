# Asterism design notes

Chinese version: [design.zh-CN.md](design.zh-CN.md)

This document explains why Asterism is built the way it is: which existing mechanisms it uses, which it leaves out, how a few inference orders were decided, and which behaviors have not been verified in real sessions yet. Code comments and the README that say "see the design notes" point here.

Environment at the time of writing: Fedora 45 (Linux x86_64), Claude Code 2.1.352, Orca 1.4.326.

Every conclusion has one of three sources, marked in the text:

| Marker | Meaning |
| --- | --- |
| [measured] | seen first-hand on the development machine, through read-only commands or the automated tests |
| [docs] | the official Claude Code documentation at `code.claude.com/docs` (read on 2026-12-29) or the `--help` text of a command |
| [unverified] | the documentation is unclear, or confirming it needs a real session. No real session was started during development; these paths were only tested with stubs |

Anything about what a session does after it has really been spawned, woken or closed is [unverified]. The list is in section 9.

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
| Orca orchestration (`orchestration send`, the worker tree) | Mail is addressed by Run, Dispatch and terminal handle; there is no notion of a position. The mapping "send to the manager mailbox and let the courier pick an idle session" has to be built either way. A worker can start helpers, but nesting is capped, and the exact number is not in the command-line help [unverified]; five levels of positions cannot be expressed as a worker tree. In the requirements Orca is an optional way to open sessions, so the backbone must not stop working when Orca is closed |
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
- The assistant does not retire. It is the session the user is talking to, and the user would bear the cost of replacing it, so it relies on Claude Code's own compaction and on hooks that put the context back (section 5).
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

- The process: a turn has ended and the session is waiting for input. Hooks keep the books (`UserPromptSubmit` marks busy, `Stop` marks idle, `SessionEnd` marks closed). Whether the process still exists is checked by `asterism hr sync`, which the monitor also runs every 30 seconds, against `claude agents --json` and the process ID.
- The task: the session holds no task that it has claimed and not replied to. A lead waiting for staff to reply has an idle process but work in hand.

### 3.2 The order in which the courier picks a session

The implementation is `_pick` in `lib/asterism/courier.py`. Retired and retiring sessions get no new mail. For each piece of mail, in order:

1. The mail names a session (a reply points at the session that sent the original task) and that session is not retired: it gets the mail, because it has the context. If `/clear` replaced it, the succession chain is followed to the current session.
2. The position has a session whose process is idle and that holds no open task: it gets the mail.
3. The position has a closed session that is not retired, and either the position's Reuse is `resume` or the mail is not a task: the most recently closed one is resumed.
4. The number of running sessions is below Max sessions: a new one is spawned.
5. At the limit: the idle session with the fewest open tasks gets it.
6. None of these: the mail stays in the mailbox and is tried again on the next pass.

The assistant is an exception. Its sessions are opened by the user and scripts never create one for it. Mail goes to the most recently active assistant session, or waits if there is none.

Mail for hr is not delivered to a session. The script handles it on the spot and replies. Each pass handles script-run positions first, so that their replies are routed in the same pass.

### 3.3 Getting mail into a session

1. Mail is waiting when a session's turn ends: the `Stop` hook returns `decision: "block"` with a `reason`, and the session carries on with the mail as its next input [docs].
2. Mail arrives while the session is idle: a command hook with `asyncRewake: true` runs in the background, and when it exits with code 2 it wakes the idle session and its stderr is given to the model [docs]. Every session gets a mail waiter (`asterism hook wait-mail`) at `SessionStart` and at `Stop`; it watches for mail assigned to the session, claims it, writes it to stderr and exits with 2. Whether the wake-up really works is [unverified].
3. The waiter is gone, or the session process has stopped: a background or tmux session is stopped and resumed with the mail (`claude stop`, then `claude --resume <session ID> --bg "<mail>"`; the documentation says a stopped session continues under the same ID). A session in an Orca tab gets `orca orchestration send --to <terminal handle>`, which is how Orca wants agents to message each other. Both are [unverified].

None of these routes types keystrokes into a terminal.

### 3.4 At least once

- Claimed mail moves to `cur`. It is acknowledged automatically when the session's turn ends, or by hand with `asterism mail ack`.
- Mail that was delivered more than `ack_timeout_seconds` (300 by default) ago, is still unacknowledged, and whose session is no longer busy goes back to the queue. The monitor does this; without the monitor, run `asterism monitor once` by hand.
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

### 3.6 Who may write to whom

Only a direct superior and subordinate in the position table may write to each other. The exceptions: replies, mail to or from hr, and an explicit `--force`.

## 4. Spawning sessions and their identity

### 4.1 Three launchers

| Launcher | Spawn | Close |
| --- | --- | --- |
| `claude-bg` | `claude --bg ...` | `claude stop <ID>` |
| `orca-tab` | `orca terminal create --worktree path:<project> --title <position> --command "<claude command line>" --json` | `orca terminal close --terminal <handle>` |
| `tmux` | `tmux new-window` or `new-session` | `tmux kill-window` or `kill-session` |

Which one is used: the Launcher column of the position table comes first, then `launcher` in the config. When both say `auto`, the environment decides: inside Orca (`ORCA_TERMINAL_HANDLE` or `ORCA_WORKTREE_ID` is set) it is `orca-tab`, otherwise `claude-bg`.

`orca agent launch` is not used because it cannot pass arguments such as `--session-id` and `--plugin-dir`.

### 4.2 How a session knows its position

Three routes are taken at once, and one working route is enough:

1. A UUID is generated in advance, registered, and the session is started with `--session-id <UUID>`. A hook looks the session ID up in the registry. Whether `--session-id` works together with `--bg` is [unverified].
2. The `env` block of `--settings <file>` carries `ASTERISM_ROOT`, `ASTERISM_POSITION` and `ASTERISM_SESSION`. `claude --bg` only promises to pass on `PATH` and the cloud-provider variables [docs], so a casually exported variable may not reach a background session, whereas the `env` block of `--settings` is documented.
3. The session name `<position>-<first 8 characters of the ID>`, for people to read.

The documentation does not say whether `--settings` can be given more than once [unverified], so the script merges `.asterism/claude-settings.json` and the identity into one file, `.asterism/run/settings-<session>.json`, and passes that.

### 4.3 The state directory is found by absolute path

A session spawned with `claude --bg` moves into its own git worktree under `.claude/worktrees/` before it changes files [docs], so its current directory changes. The state directory is therefore not found from the current directory but through the environment variable `ASTERISM_ROOT`, which points at the project root. Only when that variable is missing does the search walk up from the current directory looking for `POSITIONS.md`. Whether `ASTERISM_ROOT` is still in effect after the move into a worktree is [unverified].

### 4.4 Who is the assistant

A session spawned by the scripts carries a position marker. A session without one that has this plugin loaded in a project containing a position table is the assistant. When the user opens several sessions in one project, they are all sessions of the assistant position, and each gets the replies to its own mail. In a project without a position table, every hook does nothing.

### 4.5 Hook commands use exec form

The seven commands in `hooks/hooks.json` are all in exec form: `"command"` holds only the executable `${CLAUDE_PLUGIN_ROOT}/bin/asterism`, and the arguments are in `"args"`.

- In exec form Claude Code starts the executable directly, with no shell. `${CLAUDE_PLUGIN_ROOT}` is substituted as a plain string into `command` and into each element of `args`, and each element is one argument, so a plugin installed under a path with spaces is not split apart. The documentation recommends exec form for any hook that references a path placeholder; in shell form every placeholder has to be wrapped in double quotes [docs: hooks, "Exec form and shell form"].
- Claude Code 2.1.352 supports it: its own `claude plugin validate` offers exec form as a fix, the hook field descriptions inside the binary include `args` ("Argument list for exec form"), and after the change the validator no longer warns about these seven hooks [measured].
- Exec form has no shell to fall back on, so `bin/asterism` must be executable (Git records it as 100755).
- The tests run all seven hooks from a plugin path with spaces, the way exec form does: no shell, one argument each [measured]. How Claude Code calls these hooks in a real session is [unverified].

## 5. The assistant: going to the background, and handoff

### 5.1 Checking whether it is a background session

Two pieces of evidence: a background session has `CLAUDE_JOB_DIR` in its environment [docs] and an interactive one does not [measured]; and every entry of `claude agents --json` has `kind: interactive|background` and a `sessionId` [docs + measured]. `asterism assistant status` looks at both.

### 5.2 Only official routes to the background

1. The user types `/bg` (that is, `/background`) into the prompt once.
2. After exiting the session, run `asterism assistant resume-bg <session ID>`, which is `claude --resume <session ID> --bg`.
3. Start with `asterism assistant start`: the assistant is a background session from the start (`claude --bg`), and `claude attach` connects to it.

How the last two behave in practice is [unverified]. `claude --bg --resume <session ID>` cannot be used to move the running session itself to the background: while the session is still running it starts a second copy [docs].

### 5.3 Why nothing types into a terminal

A session has no interface for running slash commands itself, and a `/compact` or the like sent by another session is treated as plain text [docs]. The only way for a script to run `/bg` and `/clear` "automatically" would be to type keystrokes into its own terminal (`orca terminal send` inside Orca, `tmux send-keys` inside tmux). Asterism does not do this, for these reasons:

- When the assistant reaches the context limit, Claude Code's own compaction handles it; there is no need to switch to a new session through `/clear`. Compaction is not a cost problem, and task drift can be repaired through the official hook entry points (see 2.5).
- After `/bg` the Orca tab returns to the shell and `claude attach` has to be typed as well. The chain is long and fragile.
- Orca's documentation asks agents not to type into another agent's prompt. Typing into one's own pane is allowed, but it is working at the edge of the official interface.
- The path could not be tested during development.

This was decided together with the user. Accordingly, "turn itself into a background session" became two scripts: `asterism assistant status|background` checks and tells the user which official route to take, and `asterism assistant start` starts the assistant as a background session directly.

### 5.4 Handoff at the limit

| Step | Mechanism |
| --- | --- |
| Automatic preparation | When the `Stop` hook finds the assistant's usage over the threshold, it asks the assistant to write a handoff note to `.asterism/handoff/assistant.md` (once per session) |
| Before a compaction | The stdout of the `PreCompact` hook tells the summary to keep the position identity, the mail ids of open tasks and the handoff note |
| After a compaction | `SessionStart` (source `compact`) injects the position brief, the list of open tasks and the handoff note again |
| After the user types `/clear` | `SessionStart` (source `clear`) fires in the same process and injects the handoff note; the new session takes over the old session's position and the tasks it held, and the old session is recorded as retired |

How well the re-injected content prevents drift after a compaction is [unverified].

## 6. Permission configuration

An unattended session that meets a permission prompt stops in the `blocked` state and waits for a person [docs], and the whole chain stops with it. The approach:

- A dedicated project-level file, `.asterism/claude-settings.json`, is passed with `--settings` to every position session Asterism spawns. It can be committed.
- Its default content does not change the permission mode. It only allows the workflow's own command (`Bash(asterism *)`), so the effect is that the default session permissions are kept. In this version the built-in default mode in a terminal is `auto` [docs: permission-modes, since v2.1.283].
- To adjust all position sessions at once, the user edits this one file, for example by adding `permissions.defaultMode` or `permissions.denyInsteadOfPrompting`.
- The Permission mode column of the position table can override the mode per position. It becomes `--permission-mode`, which has the highest precedence.
- The project's `.claude/settings.json` is never changed.
- When `asterism hr sync` finds a session stuck on a permission prompt, it sends a notice to that session's superior position.

Why a dedicated file rather than `.claude/settings.json` [docs: settings, permissions]:

- `.claude/settings.json` applies to every session opened in the project, including the ones the user opens for everyday work and, once committed, those of collaborators. The dedicated file only affects position sessions that Asterism spawns.
- `auto` and `bypassPermissions` have no effect when written in a project's `.claude/settings.json`, and `denyInsteadOfPrompting` cannot be set by a repository either; all of them can be set through `--settings`. `denyInsteadOfPrompting` makes a call that would otherwise prompt fail directly while the session carries on, which is exactly what an unattended session needs.
- When the project already has a `.claude/settings.json`, the two would have to be merged, with the risk of damaging the user's configuration.

Precedence from high to low: managed settings, `--settings`, `.claude/settings.local.json`, `.claude/settings.json`, `~/.claude/settings.json`. The `--permission-mode` argument is above all settings.

## 7. MCP server

`asterism mcp` is optional and off by default.

- Why it is worth having: a session in restricted mode has no Bash tool and can only reach the mailboxes through MCP; tools with a parameter schema are harder to get wrong than a hand-built command line; other agents that speak MCP can use the same tools.
- Why it is off by default: every session would get one more long-lived child process, and the `CLAUDE_CODE_SESSION_ID` an MCP subprocess sees is the value from startup, which does not change after `/clear` [docs], whereas every call in Bash gets the current value. So the command line is the main interface and MCP is a thin wrapper over it.
- Implementation: hand-written JSON-RPC over stdio with the standard library, covering only `initialize`, `tools/list`, `tools/call` and `ping`.
- When a position session is spawned, the script generates `.asterism/run/mcp-config.json` with absolute paths and passes it with `--mcp-config`. Whether `${CLAUDE_PLUGIN_ROOT}` is expanded in a standalone `--mcp-config` file is [unverified], so nothing depends on it; `mcp/asterism.mcp.json` is only an example with placeholder paths.

## 8. Technology choices

| Item | Choice | Reason |
| --- | --- | --- |
| Language | Python 3, standard library only, written to the 3.9 grammar | Fedora and the RHEL family ship `python3` by default; JSON, file locks, subprocesses and unit tests are all in the standard library. Stateful logic in bash is error-prone, and Go or Rust would need compiling |
| Position table format | a Markdown table | It is a document for people and agents and can still be parsed row by row. The standard library has no YAML parser, and `tomllib` needs Python 3.11 or later |
| Entry point | `bin/asterism` (a bash wrapper) | A plugin's `bin/` directory is put on the Bash tool's `PATH` while the plugin is enabled [docs], so a session can run `asterism` directly. claude.ai does not accept plugins with a `bin/` directory; there is no plan to publish there |
| Where state lives | `.asterism/` in the root of the target project | The position table is per project, and the state goes with the project. The directory has its own `.gitignore` for runtime state; the two configuration files can be committed |
| Concurrency | atomic renames for mailboxes; `fcntl.flock` plus atomic replace for the registry | JSON files can be opened and read directly by people and agents, which suits a registry |
| Monitor | a polling loop; for hosting, only a systemd user unit template that is never installed automatically | The monitor is not required: sending mail routes on the spot and every session's hooks sweep as well. The monitor only makes redelivery after a crashed session faster |
| Install | loaded per session with `claude --plugin-dir <path>` | Nothing needs installing. `--plugin-dir` is carried along by `/bg` [docs], and the scripts pass it when they spawn position sessions |
| Tests | the standard library's `unittest`, with fake executables for `claude`, `orca` and `tmux` | No real session is started |

## 9. What is unverified

All of these need a real session. None was started during development; only stubs were used to test that the scripts issue the right commands and that state moves correctly.

1. Whether `claude --bg --session-id <UUID>` accepts a session ID chosen in advance.
2. Whether the `env` in `--settings` really reaches the hooks and the Bash environment of a background session. The implementation also identifies the position through the pre-registered session ID, and one working route is enough.
3. How an `asyncRewake` hook exiting with code 2 wakes an idle session in practice, and whether `timeout: 3600` is accepted. If it fails, idle sessions get no mail and the fallback is stop-and-resume or `orca orchestration send`, both of which are unverified themselves.
4. Whether `claude --resume <session ID> --bg "<prompt>"` after `claude stop` continues under the same ID.
5. Whether the detached process started in the `Stop` hook survives the session being closed and completes the close.
6. Whether a session started by `orca terminal create --command` is recognized by Orca as an agent, and whether `orca orchestration send --to <terminal handle>` can wake it.
7. Whether `ASTERISM_ROOT` still points at the main project after a `claude --bg` session has moved into its own worktree.
8. How well the content re-injected by `SessionStart` (source `compact`) prevents task drift after a compaction.
9. How exec-form hooks behave when Claude Code calls them in a real session. The validator accepts the form and the tests simulate the calls, but they were never triggered in a real session.
10. Whether the session ID changes after `/bg`. The implementation assumes it may: the new session is registered as one more session of the assistant position.
11. How it runs on Python 3.9 to 3.12 and on 3.14. The whole test suite ran and passed on 3.13.18 and on 3.15.3; for the other versions only a grammar check with `ast.parse(feature_version=(3, 9))` was done.
12. The exact cap on Orca worker nesting. It only affects the argument in 1.2, not the implementation.

## 10. What is not implemented

- Typing keystrokes into a terminal to run `/bg` and `/clear`: decided against, see 5.3.
- `inotify`: polling is used instead, see 1.2.
- Installing and enabling the systemd unit: only the template `systemd/asterism-monitor@.service` is provided.
- Other agents, such as Codex, as the runtime of position sessions: the requirements do not ask for it.
- Publishing on claude.ai: the `bin/` directory is not accepted there, and no icon has been prepared. There is no plan to publish there.
- `plugin.json` does not declare `network.hosts`. The plugin itself reaches no network host. `claude plugin validate` notes that the field is not declared, which does not change the validation result.
