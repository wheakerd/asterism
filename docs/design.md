# Asterism design notes

**English** | [简体中文](design.zh-CN.md)

This document explains why Asterism is built the way it is: which existing mechanisms it uses, which it leaves out, how a few inference orders were decided, and which behaviors have not been verified in real sessions yet. Code comments and the README that say "see the design notes" point here.

Environment at the time of writing: Fedora 45 (Linux x86_64), Claude Code 2.1.352, Orca 1.4.326, GitHub CLI 2.104.0.

Every conclusion has one of three sources, marked in the text:

| Marker | Meaning |
| --- | --- |
| [measured] | seen first-hand on the development machine, through read-only commands or the automated tests |
| [docs] | the official Claude Code documentation at `code.claude.com/docs` (read on 2026-12-29) or the `--help` text of a command |
| [unverified] | the documentation is unclear, or confirming it needs a real session. No real session was started during development; these paths were only tested with stubs |

What a session does after it has really been spawned, woken or closed was tried with real sessions on 2026-12-31; the results, the defects found and what is still unverified are in section 9.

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
- Two of its tools belong to Quick Issue, `issue_list` and `issue_draft`. No tool sends a report (section 11.2).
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
| Tests | the standard library's `unittest`, with fake executables for `claude`, `orca`, `tmux` and `gh` | No real session is started and no issue is filed |

## 9. What real sessions showed

Until 2026-12-30 only stubs were used: the tests show that the scripts issue the right commands and that state moves correctly, not what Claude Code and Orca do with them. On 2026-12-31 the items below were tried with real sessions on the development machine (Fedora 45, Claude Code 2.1.352, Orca 1.4.326, Asterism 0.3.0), in a throwaway project, with position sessions on `claude-haiku-5-5`. `asterism doctor` (section 12) checked the prerequisites first; it verifies none of these items itself. [measured] marks what was observed in that run.

| # | Question | Result |
| --- | --- | --- |
| 1 | Does `claude --bg --session-id <UUID>` accept a session ID chosen in advance? | **No** [measured]. Claude Code prints `warning: --bg manages the session id; ignoring --session-id` and assigns its own ID, which `claude agents --json` reports. An interactive session (`claude --session-id`, without `--bg`) keeps the chosen ID. See D1. |
| 2 | Does the `env` in `--settings` reach the hooks and the Bash tool? | Yes [measured]: `ASTERISM_ROOT`, `ASTERISM_POSITION` and `ASTERISM_SESSION` are set in both. In a background session `ASTERISM_SESSION` is the pre-chosen ID that item 1 ignores. |
| 3 | Does an `asyncRewake` hook exiting with code 2 wake an idle session, and is `timeout: 3600` accepted? | Yes for background sessions [measured]: woken about a second after the mail arrived; the waiter survived 645 seconds idle. Not tried in an interactive session, and the full `wait_max_seconds` was not waited out. |
| 4 | Does `claude --resume <ID> --bg "<prompt>"` after `claude stop` continue under the same ID? | **Not with the flags Asterism passes** [measured]. With `--plugin-dir` and `--settings`, Claude Code starts a copy under a new ID (`the flags you passed started a copy`); without flags it continues the same session with its saved options. See D4. |
| 5 | Does the detached process started in the `Stop` hook survive the session and complete the close? | Yes [measured], for an Orca tab and for a background session whose registration was correct. |
| 6 | Is a session started by `orca terminal create --command` an agent to Orca, and does `orca orchestration send --to <handle>` wake it? | Yes [measured]: Orca reports `agentIdentity: claude`, and the session ran the check command Orca typed and acknowledged the mail. The project has to be a workspace Orca knows, otherwise `selector_not_found` (D7). The woken session runs `orca-ide orchestration check`, which `Bash(asterism *)` does not allow. |
| 7 | Does `ASTERISM_ROOT` still point at the main project after a background session moved into its own worktree? | Yes [measured]. The session's transcript moves with it, so the transcript path registered at `SessionStart` goes stale (usage is computed from the path in the hook input, which stays right). |
| 8 | Does `SessionStart` with source `compact` re-inject the position's context? | The mechanism works [measured]: after `/compact` the `PreCompact` hook ran and the full position brief arrived as additional context. How well it prevents drift was not assessed. |
| 9 | How do exec-form hooks behave in a real session? | As intended [measured]: all seven hook commands ran with `claude` as their direct parent, with no shell in between. |
| 10 | Does the session ID change after `/bg`? | Not tested: it needs the user to type `/bg`. |
| 11 | Python 3.9 to 3.11 and 3.14 | Not run; the full test suite ran on 3.12, 3.13 and 3.15, and the rest had a grammar check only. |
| 12 | The cap on Orca worker nesting | Not tested. It only affects the argument in 1.2. |
| 13 | What a real `gh issue create --repo ... --title ... --body-file -` does | Not run: it would file an issue in the public repository. |
| 14 | How GitHub renders `.github/ISSUE_TEMPLATE/problem-report.yml` | As designed [measured, 2026-12-30]: the chooser lists "Problem report"; the form shows the warning, the required report field and confirmation, and the optional description. |
| 15 | Does `claude --version` make a network request? | Not traced; `strace` is not installed. |
| 16 | Are the agent markers of 11.2 in every kind of session, and is the process named `claude`? | Yes for background sessions and an interactive session in an Orca tab [measured]: `CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_PID` and `CLAUDE_CODE_SESSION_ID` in the Bash tool and in hooks; `CLAUDE_JOB_DIR` only in background sessions; `CLAUDE_PLUGIN_ROOT` and `CLAUDE_PROJECT_DIR` only in hooks; the process is `claude`. tmux sessions and other versions were not tried. |
| 17 | Do the lines about recorded problems reach the user? | Yes [measured]. The line in the position brief reaches the model; the standard error of a failed command reaches the model; the standard error of a failed hook is shown in the user's interface. |
| 18 | Does what `asterism doctor` reads hold inside spawned sessions? | Partly not [measured]. A background session takes its environment from Claude Code's background daemon, not from the shell that ran `claude --bg`. On the development machine every background session carried the `ORCA_TERMINAL_HANDLE` and `ORCA_WORKTREE_ID` of an unrelated Orca terminal (D2, D5). |

Every test session ran in `auto` permission mode, the machine's default. No permission prompt appeared, so whether `Bash(asterism *)` or auto mode let the `asterism` commands through could not be told apart, and the behavior under prompts is still unverified.

### 9.1 Defects found

These were found in that run and are not fixed yet. The places are those of version 0.3.0.

| # | Defect | Where |
| --- | --- | --- |
| D1 | A background session's pre-chosen ID is ignored (item 1). Its registry entry and its claimed mail stay on an ID no session has, so the real session cannot acknowledge or answer its task. | `launchers.py` (`--session-id`); `courier.py`, `cli.py`, `assistant.py` (register first, then claim); `mailbox.py` |
| D2 | The real background session registers itself through `ASTERISM_POSITION` as a session the user opened (`launcher: current`) and takes the `ORCA_TERMINAL_HANDLE` in its environment, which belongs to another Orca terminal. | `hooks.py` (`session_start`) |
| D3 | Such a session is never closed by scripts (`a session the user opened is not closed by scripts`): the process keeps running while the registry says `closed`. Waking it would send `orca orchestration send` to that other terminal (read from the code, not triggered). | `launchers.py` (`close`, `wake`) |
| D4 | Resuming passes `--plugin-dir` and `--settings` again, so Claude Code starts a copy under a new ID (item 4). Waking after `claude stop` and resuming after a close are both affected. | `launchers.py` (`claude_argv`) |
| D5 | Inside a background session the `auto` launcher resolves to `orca-tab`, because the inherited Orca markers are always present (read from the code). | `launchers.py` (`choose`) |
| D6 | `doctor` reports ready while `claude --bg` refuses a workspace that was never trusted (`Workspace not trusted. Run claude in <dir> once and accept the trust prompt, then retry.`). | `doctor.py` |
| D7 | The `orca-tab` launcher needs the project to be a workspace Orca knows (`selector_not_found` otherwise), and `doctor` does not say so. | `launchers.py` (`orca-tab`), `doctor.py` |
| D8 | A spawn that fails because of the environment (an untrusted workspace, an unknown Orca workspace) is recorded as a problem in Asterism itself. | `launchers.py` |
| D9 | Each failed spawn leaves a `retired` registry entry and the mail stays new, so later deliveries retry it (the retry is read from the code). | `courier.py` |
| D10 | `hr sync` treats the `claude agents` state `blocked` as waiting on a permission prompt; sessions that ended a turn saying they could not go on were `blocked` with no prompt (the false notice is read from the code). | `hr.py` |

Observed as well, and working as designed: when a turn ends normally, mail delivered to that session is acknowledged automatically, also when the session was told not to acknowledge it.

## 10. What is not implemented

- Typing keystrokes into a terminal to run `/bg` and `/clear`: decided against, see 5.3.
- `inotify`: polling is used instead, see 1.2.
- Installing and enabling the systemd unit: only the template `systemd/asterism-monitor@.service` is provided.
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

1. It refuses when the environment has any of `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_ENTRYPOINT`, `CLAUDE_PID`, `CLAUDE_JOB_DIR`, `CLAUDE_PLUGIN_ROOT`, `CLAUDE_PROJECT_DIR` or `ASTERISM_SESSION`. The first four were measured. `CLAUDE_JOB_DIR` marks a background session (5.1), and `ASTERISM_SESSION` is set for every position session Asterism spawns (4.2). `CLAUDE_PLUGIN_ROOT` and `CLAUDE_PROJECT_DIR` are expected in hook commands and were not measured [unverified].
2. It refuses unless standard input and standard output are both terminals.
3. It refuses when a `claude` process is among its ancestors, read from `/proc`. A pseudo-terminal with the markers removed from its environment, started from the Bash tool, was stopped here [measured, against the `gh` stub].
4. It prints the complete title and body, and the repository they would go to.
5. It asks for a four-digit code that is new on every run. Anything else, an empty line included, cancels.
6. Only then it runs `gh issue create`, and pipes it the same string it printed.

No flag, environment variable or configuration key skips a step. `ASTERISM_GH_BIN` only names the `gh` executable; the tests use it for the stub. The MCP server has no tool that sends, and no hook sends.

When `gh` is not installed, the command prints the text and the plain address `https://<host>/<owner>/<name>/issues/new/choose`, which carries nothing, and the user pastes the report there. When `gh` is not logged in (exit code 4), nothing is filed and the user is told to run `gh auth login` themselves.

What this guarantees, and what it does not. No `asterism` command, hook or MCP tool makes report data leave the machine without the user. It cannot stop a process that runs as the user from faking a terminal: tmux, `expect`, or a new Orca terminal with typed keystrokes would pass the checks. Each of those needs a command other than `asterism`, which the `Bash(asterism *)` rule does not allow, and typing into a terminal, which Asterism never does (5.3); the skill forbids them in so many words. An agent that is allowed to run `gh` freely can also file an issue without Asterism. Claude Code's permissions govern that, not this tool.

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
| `launchers.start`: the external command failed, or Orca returned no handle | `launcher:<name>`, `spawn-failed` or `resume-failed`, with the exit code |
| `launchers.wake`: `orca orchestration send` failed | `launcher:<name>`, `wake-failed`, with the exit code |
| `hr.sync`: a session that is still `starting` after 120 seconds and has no process | `launcher:<name>`, `session-never-started` |
| `courier.sweep_acks`: mail given up on after `max_attempts` deliveries | `courier`, `delivery-gave-up` |
| The monitor loop catching an `AsterismError` | `monitor`, `error` |

Not recorded: an `AsterismError` from a command somebody typed (a wrong mail id is the caller's error, not a problem in Asterism); a failed close (closing a session that has already exited is expected to fail; real sessions were not observed [unverified]); a broken pipe.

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
- It asks nothing of the network. One external command is run, `claude --version`, the same one drafting a report runs (item 15 of section 9). Everything else is answered by finding a command on `PATH` or by reading a file: `/etc/os-release`, the plugin's own files, the project's files, the type of the user manager's socket, and the first 16 KiB of a candidate for the Orca CLI.
- No other tool is executed, not even with `--version`. A version is only needed where a minimum is stated, and that is Claude Code alone.

Established means that were looked at:

| Means | Used | Why |
| --- | --- | --- |
| `claude doctor` | no | It checks "the health of your Claude Code installation" [docs: `claude --help`]. That is a different question: it knows nothing of Asterism's minimum version, launchers or project files. It was not run during development |
| `gh auth status` | no | It contacts GitHub. `gh` is only used by `asterism issue send`, which already reports a missing login at the moment it matters (exit code 4, section 11.2). There is no flag that turns such a check on |
| `systemctl --user is-system-running` | no | A request to the user manager. The file type of `$XDG_RUNTIME_DIR/systemd/private`, its socket, answers the same question by reading |
| `git check-ignore` | no | It needs git and a repository. The lines of `.asterism/.gitignore` are compared with the ones `init` writes |
| `rpm`, `dnf` | no | The distribution family is read from `ID` and `ID_LIKE` in `/etc/os-release` |
| `shutil.which`, `platform`, `sys.version_info`, `os.access`, `os.stat` | yes | The standard library answers everything else without running anything |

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
| Orca CLI | when a position opens in an Orca tab from this environment, or the command runs in an Orca terminal | see 12.4 |
| tmux | when a position uses the `tmux` launcher | `tmux` is on `PATH` |
| GitHub CLI | no | `gh` is on `PATH`. Only `asterism issue send` uses it |
| systemd user session | no | `systemctl` is on `PATH` and the user manager's socket exists. Only the monitor unit needs it |
| Position table | yes | it exists, it parses, and the checks behind `asterism table check` find no problem |
| State directory | yes | `.asterism/` exists and can be written to |
| `config.json` | yes | it exists, it is a JSON object, and every known key has a valid value. An unknown key is a warning |
| `claude-settings.json` | yes | it exists, it is a JSON object, and `env`, `permissions` and `permissions.allow` have the right shape. Without a `Bash(asterism ...)` rule it is a warning |
| Mailboxes | yes | every position in the table has its `tmp`, `new`, `cur` and `done` |
| Runtime state ignored | yes | `.asterism/.gitignore` has the lines `init` writes. `issues/` is not asked for, because that directory ignores itself (11.4) |
| Launchers in use | no | always; it lists which launcher opens which position |
| Git repository | no | the project is inside a git repository. Outside one it is a warning: what a background session does there is [unverified] |

Notes on a few of them:

- The project checks are exactly what `asterism init` sets up. A file or directory that is absent names `asterism init` as its fix, and `init` creates it without overwriting anything. A file that exists but is wrong (a table with problems, a configuration file that does not parse, a `.gitignore` that lacks lines) is left alone by `init`; its fix says what to correct.
- `core.read_json` returns the default for a file it cannot parse, so a broken `config.json` silently becomes the defaults and an invalid `launcher` silently becomes `auto`. `doctor` parses the two configuration files itself and reports exactly that.
- Whether a launcher is needed is decided the way the courier decides it: the Launcher column first, then `launcher` in the configuration, and for `auto` the environment (4.1). `doctor` can only resolve `auto` for the environment it runs in, and says which one that is. Run inside Orca it reports `orca-tab`; run in a plain shell it reports `claude-bg`.
- Run in an Orca terminal, the Orca CLI is also required when no position opens a tab: an idle assistant session there is woken with `orca orchestration send` (3.3).

### 12.4 The Orca CLI is never executed

On a Linux desktop `/usr/bin/orca` is GNOME's screen reader, a Python script that starts speaking when it is run [measured: read, not run, on the development machine]. The Orca CLI is installed as `orca-ide`; inside an Orca terminal `ORCA_CLI_COMMAND` names Orca's own shim for it, and the directory of that shim comes first on `PATH` [measured, Orca 1.4.326]. `core.tool("orca")` returns what `ASTERISM_ORCA_BIN` or `ORCA_CLI_COMMAND` names, and `orca-ide` when neither is set. It never returns the bare name `orca`, which in a shell outside Orca is the screen reader. (Before version 0.3.0 it fell back to that bare name, so a launcher or the monitor running outside an Orca terminal could start the screen reader.)

So `doctor`:

- takes as the Orca CLI what `ASTERISM_ORCA_BIN` or `ORCA_CLI_COMMAND` names, otherwise `orca-ide` on `PATH`, and never the bare name `orca`;
- executes no candidate at all. It resolves the path and reads the start of the file. A Python script that carries the header of the Orca project or imports the `orca` package is reported as the screen reader, also when a variable names it;
- compares that with what the launchers would run. They run `orca-ide` when neither variable is set; should they ever resolve to another bare name, `doctor` says so, says what that name is on this machine, and names `orca-ide` if that is on `PATH`. That is `missing` when the Orca CLI is required and a `warning` when it is not, because `asterism session spawn --launcher orca-tab` would still reach it.

Recognising the screen reader by its content is a guard, not a proof: a build of it that looks different would not be recognised. That is why nothing is executed either way.

### 12.5 What ready does not say

Ready is about prerequisites. It verifies none of the behaviors of section 9. It also does not check:

- that Claude Code is logged in, or that `claude --bg` works on this machine;
- that the Orca application is running, or that `gh` is logged in;
- the environment of the sessions Asterism spawns. `PATH`, `ORCA_CLI_COMMAND` and the Orca markers are read from the shell `doctor` runs in; a background session sees other values [measured, item 18 of section 9].

### 12.6 Surfaces

- Command line: `asterism doctor [--root <project>] [--json]`, and the summary at the end of `asterism init`.
- Skill: `skills/asterism-doctor/SKILL.md`.
- MCP: none. The checks are meant to run before any session exists, and a session without the Bash tool has no use for them.
- Tests: the group `Doctor` in `tests/test_asterism.py`, with the usual stubs. The screen reader is a planted file that would leave a marker if anything ran it.
