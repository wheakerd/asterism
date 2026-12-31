<div align="center">

<img src="assets/asterism-mark.svg" alt="Asterism logo: three asterisks joined in a triangle" width="112">

# Asterism

**Every position, its own session.**

**English** | [简体中文](README.zh-CN.md)

[![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fwheakerd%2Fasterism%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=version&style=for-the-badge&color=0f766e)](.claude-plugin/plugin.json) [![Claude Code 2.1.345 or later](https://img.shields.io/badge/Claude%20Code-2.1.345%2B-6d28d9?style=for-the-badge)](#requirements) [![Platform: Linux x86_64](https://img.shields.io/badge/platform-Linux%20x86__64-0369a1?style=for-the-badge)](#requirements) [![Python 3, standard library only](https://img.shields.io/badge/python-3%20%C2%B7%20stdlib%20only-3776ab?style=for-the-badge)](#requirements) [![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-b45309?style=for-the-badge)](LICENSE)

[![Tests](https://github.com/wheakerd/asterism/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/wheakerd/asterism/actions/workflows/tests.yml)

A position-based multi-session AI workflow for Claude Code. Positions work together through separate sessions and mail, not through subagents.

[![Star Asterism on GitHub](https://img.shields.io/github/stars/wheakerd/asterism?style=for-the-badge&logo=github&label=star&color=f59e0b)](https://github.com/wheakerd/asterism/stargazers)

</div>

The built-in positions are assistant, manager, supervisor, lead and staff, plus hr, which keeps the registry and is automation with no model session. Positions are defined in `POSITIONS.md` in the root of the target project, and more can be added.

The reasoning behind the design is in [docs/design.md](docs/design.md).

## Requirements

- Linux x86_64. Developed on Fedora 45; any RPM-based distribution should do.
- `python3`, 3.9 or later (standard library only; the test suite runs in CI on every version from 3.9 to 3.15), and `bash`.
- Claude Code 2.1.345 or later (the `context_window` field in hook input, `asyncRewake`, background sessions).
- Optional: Orca (to open sessions in new tabs), tmux, and the GitHub CLI `gh` (to send a report about a problem in Asterism itself).

There are no other dependencies and no packages to install.

`asterism doctor` checks these requirements on the machine it runs on and changes nothing; see [Check that it is ready](#check-that-it-is-ready).

## Layout

```text
bin/asterism              command-line entry point; on the Bash tool's PATH while the plugin is enabled
lib/asterism/             the implementation (Python standard library)
  core.py                 paths, config, file locks, external commands
  table.py                the position table: parsing, validation, adding positions
  registry.py             the registry and the journal
  mailbox.py              mailboxes: send, claim, acknowledge, reply
  courier.py              the courier and the monitor
  launchers.py            spawn, resume, close and wake sessions (claude-bg, orca-tab, tmux)
  lifecycle.py            context usage
  hooks.py                Claude Code hook handlers
  hr.py                   hr: registry upkeep, stationing, adding positions, the hr mailbox
  assistant.py            the assistant: opened as a background session, followed by its terminal, handed over at the limit
  issue.py                Quick Issue: record problems in Asterism itself, draft a report, let the user send it
  doctor.py               doctor: read-only checks of the machine and of a project
  mcp_server.py           the optional MCP server
  cli.py                  subcommands
hooks/hooks.json          the plugin's hooks (exec form, so a plugin path with spaces works)
skills/                   14 skill documents for agents
templates/                default position table, config.json, claude-settings.json
scripts/init-project.sh   set up a target project
scripts/run-tests.sh      run the tests
mcp/asterism.mcp.json     example MCP configuration
systemd/                  systemd user unit template for the monitor (never installed automatically)
tests/                    automated tests and the stubs for claude, orca, tmux and gh
assets/                   project icon: asterism-mark.svg, and asterism-icon.png for the plugin manifest
.claude-plugin/           plugin.json (the plugin manifest) and marketplace.json (this repository as a marketplace)
.github/                  the issue form for filing a problem report by hand (ISSUE_TEMPLATE/); for repository upkeep only,
                          the test workflow, the daily Record star history workflow and its script, and the social
                          preview image
docs/design.md            design notes: trade-offs, inference orders, real-session results
                          (Chinese version: docs/design.zh-CN.md)
```

## Install

Asterism is a Claude Code plugin, and this repository is also its marketplace. Installing it is your decision: an installed plugin is loaded in your sessions, and its hooks return at once in a project without `POSITIONS.md`.

Install in one step, in a session (Claude Code 2.1.275 or later) or from a shell (2.1.292 or later):

```text
/plugin install asterism --marketplace wheakerd/asterism
claude plugin install asterism --marketplace wheakerd/asterism
```

Or add the marketplace first, then install from it:

```text
/plugin marketplace add wheakerd/asterism
/plugin install asterism@asterism
```

To try it without installing, load it for one session from a clone:

```bash
claude --plugin-dir /path/to/asterism
```

Position sessions spawned by Asterism get `--plugin-dir` automatically.

To use the command line from a plain shell, add `bin/` to `PATH` or call `bin/asterism` by its full path.

## Enable it in a project

```bash
scripts/init-project.sh /path/to/project      # or run `asterism init` in the project root
```

It does three things and never overwrites an existing file:

1. Puts the default `POSITIONS.md` in the project root.
2. Creates `.asterism/`: `config.json` (Asterism's configuration), `claude-settings.json` (the Claude settings shared by all position sessions) and a mailbox for every position.
3. Ignores runtime state in `.asterism/.gitignore`. The two configuration files can be committed.

When it has finished, `init` runs the checks of `asterism doctor` and prints their summary: the result, and every check that needs attention. Its exit code is its own, as before: non-zero only when the position table has problems.

### Check that it is ready

```bash
asterism doctor                            # this machine, and the project found from the current directory
asterism doctor --root /path/to/project    # name the project
asterism doctor --json                     # the same report for a script
```

`doctor` answers one question: can Asterism's expected behavior run here? It only reads. It writes no file, installs nothing, starts no service and no session, and asks nothing of the network. The one command it runs is `claude --version`; everything else is answered by finding a command on `PATH` or by reading a file. One of those files is Claude Code's own configuration file (`~/.claude.json`): `doctor` reads the single key that records whether the project's workspace was trusted, reports nothing else from it and never writes it.

Every check ends as `ready`, `missing` or `warning`, with what was observed and, when it is not ready, how to fix it. A check is required or optional.

**Ready means that no required check is `missing`.** A `warning` does not change the result, and neither does an optional check that is `missing`. `asterism doctor` exits with 0 when the result is ready and with 1 when it is not. Outside a project only the machine is checked, and the result says so.

- **Environment**, required: Linux, x86_64, Python 3.9 or later with `python3` on `PATH`, `bash`, Claude Code 2.1.345 or later, and Asterism's own plugin files. A distribution outside the RPM family is a warning, and so is a missing `git`.
- **Optional components**, judged against the project: the Orca CLI is required when a position opens in an Orca tab from this environment (the `orca-tab` launcher, or `auto` inside Orca); `tmux` is required when a position uses the `tmux` launcher. `gh` and a systemd user session are never required. Without a project all four are optional.
- **Project**, required: the position table exists and `asterism table check` finds no problem in it; `.asterism/` exists and can be written to; `config.json` and `claude-settings.json` are valid; every position has a mailbox; `.asterism/.gitignore` ignores the runtime state. What is absent here is what `asterism init` creates: running it again adds it and overwrites nothing. A file that exists but is wrong has to be corrected by hand, and its `fix:` line says how. A project outside a git repository is a warning.
- **Workspace trust**, required: Claude Code has a trust record that covers the project. `claude --bg` refuses to start a session in a workspace that was never trusted, and no script can accept the trust prompt for you. When the check is `missing`, run `claude` in the project once and accept the prompt. The check follows Claude Code's documented rule: inside a git repository the record of the repository root decides, so a project in a subfolder of a trusted repository is covered and a record for a folder above the repository does not count; outside a repository the project or any folder above it counts.
- **Launcher fallback** and **Unattended prompts**, never required: what starts a position's sessions when its own launcher cannot here, and whether a position session refuses what would be a permission prompt or waits at it. Both are warnings when you turned the default off.
- **Orca workspace**, listed only when a position opens in an Orca tab: the `orca-tab` launcher opens its tab in the Orca workspace that is the project or contains it. Only the Orca CLI can tell whether there is one, and `doctor` never runs it, so this is always a warning that says it was not checked.

The Orca CLI is what `ORCA_CLI_COMMAND` names (Orca sets that variable in its own terminals), otherwise `orca-ide` on `PATH`. Asterism never runs the bare name `orca`: on Linux that is also GNOME's screen reader, which starts speaking when it is run. `doctor` resolves the Orca CLI the same way and executes no candidate; it reports when `orca-ide` is missing, or when the command found is the screen reader.

Ready is about prerequisites. It does not say that a real session behaves as designed; the real-session results are in section 9 of [docs/design.md](docs/design.md), and every check is listed in section 12.

Then open the assistant in the project:

```bash
cd /path/to/project
/path/to/asterism/bin/asterism assistant start  # the assistant as a background session, and this terminal attached to it
claude --plugin-dir /path/to/asterism           # or an ordinary session in this terminal
```

The session you open in this project is the assistant. Tell it what you want and it sends mail to the manager; the courier spawns manager, supervisor, lead and staff sessions as they are needed.

### Open the assistant: nothing to type afterwards

You never type `/bg` or `/clear` for the assistant, and you do not have to type anything for it to read its mail.

- **`asterism assistant start`** starts the assistant as a background session, or finds the one that runs, or resumes one that was stopped, and attaches your terminal to it. It keeps running when you leave (`Ctrl+Z`, or `←` and then out of agent view) or close the terminal, and the same command opens it again from any terminal. The command stays in charge of the terminal: when the assistant moves to another session, or is restarted to be given mail, it attaches again by itself.
- **At the context limit** a background assistant writes a handoff note, and a new background session takes the position over with a fresh context: it gets the position brief, the note and the open tasks, and tells you that it took over. Your terminal follows it. Something you typed in the half second of the switch is not lost: it is passed on to the new session as your prompt. What the previous session had started in the background and what still runs then is not ended: the new session is told, with process ID and command, tells you about it, and ends one only on your word.
- **With plain `claude`** the assistant works in your terminal as before. At the limit Claude Code compacts it and the hooks put its context back. Ask it to go to the background and it does (`asterism assistant background`, which it runs itself): a tab or window named `assistant` opens inside Orca or tmux, a background copy takes the position over when the turn ends, and your terminal is left alone. The assistant tells you what was opened, or the one command to run when nothing could be. If you close its terminal while work is pending, it goes on as a background session by itself and takes its work up at once; the same happens within seconds when its process is killed. If you type `/bg` after all, the session Claude Code goes on in takes the position and the open tasks, and nothing else is left running beside it. (Claude Code refuses `/bg` in a session that has had no message from you yet; `asterism assistant background` has no such limit.)
- **The first time in a project** Claude Code asks whether you trust the folder. `asterism assistant start` shows that dialog in your terminal; the answer is yours, and no script gives it. Every position session needs it to have been accepted: `claude --bg` does not start in a workspace that was never trusted.

What is left to you: opening the assistant, that one trust dialog, and the assistant's own permission prompts. In a plain terminal, outside Orca and tmux, you also run `asterism assistant start` yourself after the assistant went to the background, because no script can open a terminal window there; the same holds inside Orca for a project that no workspace Orca knows contains.

## How it works

- **Mailboxes**: one directory per position, `.asterism/mail/<position>/`, one JSON file per piece of mail. `new` is unclaimed, `cur` is claimed, `done` is finished.
- **The courier**: runs when mail is sent or replied to and whenever a session's turn ends. It picks a session for each piece of mail: a reply goes to the original session first, then an idle session, a session that can be resumed, or a new one. Mail that cannot be delivered yet waits in the mailbox, and the journal says once why.
- **Getting mail into a session**: a busy session gets it between two tool calls (the PostToolBatch hook) or when its turn ends (the Stop hook); an idle one is woken by its own mail waiter (an `asyncRewake` hook that lives a day); a closed one is resumed with the mail through `claude --resume`, never while Claude Code still lists it with a process. Mail never arrives while a command runs, so a session ends its turn after sending, and a command that waits or polls for mail is refused with that advice. The assistant is reached the same way as a background session; in a terminal of yours it is woken through Orca only when that terminal is certainly its own, and in a plain terminal without a waiter its mail waits for your next prompt. A background assistant whose process is gone is found at the delivery itself and resumed, also when no `SessionEnd` ever said so (Claude Code stops an idle background session by itself after about an hour); `asterism hr list` and `asterism assistant start` then say that it is stopped.
- **The registry**: `.asterism/registry.json`, kept up to date by the hooks. `.asterism/journal.jsonl` is an append-only journal.
- **Retirement**: a session whose context usage reaches 80% of the auto-compact window, or that is compacted, retires and is closed once its current tasks are finished. Nobody replaces it; a new session is created when the next task arrives. The assistant does not retire: as a background session it hands its position over to a new one at the limit, and in your terminal it is compacted.
- **End of task**: a session with no unanswered task is closed, and its conversation remains. A stationed position, or one whose After task is `keep`, is not closed. For the two or three seconds between the end of its turn and the close the session is `closing`: it gets no mail and is not resumed, the close stops it only if nothing took it up again, and mail that arrived meanwhile is delivered right after. A session's background commands end with it, and the close ends what is still left of the session's own process tree. A process that detached itself, such as a server started with `nohup setsid` for the position that works next, keeps running and is noted in the journal.
- **A task never stays open silently**: a position session whose turn ends with a task open, and with nothing on its way to it, is told so once, with the exact command for its reply. If it ends its turn the same way again, its superior gets a notice with the task, the tool calls the session was refused and the last thing it said.
- **How sessions are opened**: in a new tab when running inside Orca, otherwise as a `claude --bg` background session. This can be set per position or per call. The tab is opened in the Orca workspace that is the project or contains it, and the session starts in the project folder. Claude Code assigns the ID of a background session itself, so such a session is spawned under a spawn token and registered under its real ID as soon as that is known. When the chosen launcher cannot start a session because Orca knows no workspace that is the project or contains it, or because Orca or tmux is missing or not running, the session starts as a background session instead, and you are told once.
- **When a session cannot be started**: the mail waits in the mailbox and nothing is left behind, neither a registry entry nor a file. An untrusted workspace, a project that no Orca workspace contains, a missing command or a launcher that is not running is a condition of the environment: you are told once what to do, and no problem is recorded. The courier tries again after a growing wait and keeps trying for as long as mail waits; nobody has to start it again, and `asterism session retry <position>` is only a shortcut to the next try. A start counts only when the session itself reports in: `claude --bg --resume` exits with 0 for a conversation that is gone, and the job fails afterwards. A session that cannot be resumed is retired after a few tries, which are over in a minute or two, and a new one takes its mail; the tries do not count against the mail. Only an untrusted workspace needs you: accept the trust prompt once.
- **No prompt that nobody can answer**: a position session that would stop at a permission prompt refuses the call instead and goes on, or tells its superior by mail exactly what it needs; that reaches you through the assistant. When it says nothing, its superior is told for it (the item above). Nothing is granted by this, and the sessions you open yourself, the assistant included, keep their prompts. `unattended_prompts` turns it back to prompting.
- **The monitor**: the process that does what only time moves on (the next try after a failed start, mail that was never acknowledged, a session whose job failed, a session that waits for a person). It starts by itself while there is such work and exits when there is none.
- **Problems in Asterism itself**: the error paths record them in `.asterism/issues/`, as a fixed list of fields with no free text. A report can be drafted from a record; only the user can send it. See "Report a problem in Asterism" below.
- **What it never does**: use subagents, type keystrokes into any terminal, close a terminal you opened, accept a trust dialog, approve a permission for a session, or send anything off the machine without the user.

## Commands

Every subcommand has `--help`.

| Command | Purpose |
| --- | --- |
| `asterism init` | set up a project, then print the summary of the `doctor` checks |
| `asterism doctor` | read-only checks: can Asterism's expected behavior run on this machine and in this project |
| `asterism table show\|check` | show or validate the position table |
| `asterism whoami` | position, superior, subordinates and open tasks of the current session |
| `asterism mail send\|reply\|ack\|show\|open\|inbox` | mailboxes |
| `asterism monitor once\|run\|start\|stop\|status` | the courier and the monitor; the monitor starts by itself, and after `stop` it stays off until `start` |
| `asterism hr list\|add-position\|station\|unstation\|retire\|register\|sync` | hr and the registry |
| `asterism session spawn\|resume\|close\|retry` | manage sessions by hand; `retry` delivers a position's waiting mail now instead of at the courier's next try |
| `asterism assistant start\|status\|background\|resume-bg\|handoff` | the assistant: `start` opens it as a background session and follows it; `background`, run by the assistant, turns a session in your terminal into one |
| `asterism issue list\|draft\|show\|send\|discard` | report a problem in Asterism itself; `send` only runs for the user at a terminal |
| `asterism statusline` | optional: wire it into the status line to record the context usage Claude Code computed |
| `asterism mcp` | run as an MCP server |
| `asterism hook <event>` | hook entry point, called by the plugin |

Outside a session, name the position with `--as <position>`, for example `asterism mail inbox --as manager`.

## Configuration

`.asterism/config.json`:

| Key | Default | Meaning |
| --- | --- | --- |
| `retire_pct` | 80 | retirement threshold, in percent |
| `context_limit_tokens` | empty | the denominator of that percentage. When empty: `CLAUDE_CODE_AUTO_COMPACT_WINDOW` if set; otherwise 400K when the model window is 1M or more; otherwise the model window. Set it here if you changed the window with `/autocompact` |
| `launcher` | `auto` | default launcher: `auto`, `claude-bg`, `orca-tab` or `tmux` |
| `ack_timeout_seconds` | 300 | how long delivered mail may stay unacknowledged before it is redelivered |
| `max_attempts` | 3 | how many times one piece of mail is delivered at most |
| `spawn_retry_seconds` | 60 | how long the courier waits after a session of a position failed to start before it tries again; twice as long after every further failure in a row |
| `spawn_max_attempts` | 5 | after this many failed starts in a row the wait stops growing (16 minutes with the defaults, one hour at most) and you are told, if you were not told already. The courier keeps trying |
| `launcher_fallback` | `claude-bg` | what starts a session when the position's own launcher cannot here (Orca knows no workspace that is the project or contains it, Orca or tmux is missing or not running). `none` waits for that launcher instead |
| `unattended_prompts` | `deny` | what a position session does where a permission prompt would appear: `deny` refuses the call and tells the session how to go on; `ask` lets Claude Code prompt, and the session waits until somebody answers |
| `monitor_autostart` | true | start the monitor automatically while there is time-based work. `asterism monitor stop` turns it off for the project until `asterism monitor start` |
| `monitor_idle_seconds` | 60 | a monitor that was started automatically exits after this long without work |
| `assistant_continue` | `pending` | what becomes of an assistant in your terminal when its process ends, the terminal being closed for one: `pending` continues it as a background session when it still has work pending (a task it took or sent that is not answered, mail it has not read); `never` leaves it ended |
| `assistant_view` | `auto` | after the assistant in your terminal became a background session: `auto` opens `asterism assistant start` in a new tmux window or Orca tab when it runs inside one; `none` opens nothing |
| `handover_wait_seconds` | 120 | how long the session that takes the assistant position over may take to start before the handover is undone and the position stays where it was |
| `mcp` | false | whether spawned position sessions also get the MCP server |

`.asterism/claude-settings.json` holds the Claude Code settings shared by all position sessions; it is passed with `--settings` when they are spawned. By default it only allows the `asterism` command and leaves the permission mode alone. To adjust permissions for all of them, edit this one file, for example by adding allow rules or `permissions.defaultMode`. It does not affect sessions you open by hand, and it never touches the project's `.claude/settings.json`. The Permission mode column of the position table can override the mode per position.

Three things are added to what a position session gets, and none of them changes this file. `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1` in its environment, so that Claude Code ends the background commands a session started when the session is stopped; a value you set for it in this file's `env` is kept. `permissions.denyInsteadOfPrompting: true`, so that the session refuses what would be a permission prompt instead of waiting at it: it is left out when `unattended_prompts` is `ask`, and a value you set for that key in this file yourself, `true` or `false`, is kept and decides. And, for a session in an Orca tab, an allow rule for `orca-ide orchestration check`, the one command Orca asks a session to run when it wakes it. A permission mode you chose, here or in the position table, is passed on as it is: the mode decides what runs without asking, and the refusal applies only to what would still have asked.

## Report a problem in Asterism (Quick Issue)

When Asterism itself fails (a hook error, mail that never arrives, a session that does not spawn, an `asterism` command that crashes), a report can be filed in Asterism's own repository, the one named in `.claude-plugin/plugin.json`. It is not for problems in your project.

```bash
asterism issue list              # problems recorded in this project
asterism issue draft [<id>]      # build the report and print its complete text; sends nothing
asterism issue draft --component courier --symptom mail-not-delivered    # something that was not recorded
asterism issue send [<id>]       # you, in your own terminal: read the text, type the code shown, and it is filed
asterism issue discard <id>      # forget a report
```

- **No confidential information.** A report holds a fixed list of fields: the component, the kind of problem, the exception type, an exit code, file, line and function of each frame, and the versions of Asterism, Python, Claude Code, the OS and the kernel. It never holds an exception message, mail, task text, a transcript, a path, the project's name, an environment value, a host or user name. There is no free-text field. A redaction pass then runs over the finished text as a second layer.
- **You decide.** An agent can record and draft. It cannot send: `asterism issue send` refuses unless a person is at an interactive terminal outside any agent session, shows the final text, and files it with `gh issue create` only after you typed the four-digit code it shows. Anything else cancels.
- **Without `gh`.** The command prints the text and the address of the new-issue page; paste the report into the "Problem report" form there.

Issues in a public repository can be read by anyone. The design, with what it does and does not guarantee, is in section 11 of [docs/design.md](docs/design.md).

## MCP server (optional)

`asterism mcp` is a thin wrapper over the command line with eleven tools: `mail_send`, `mail_reply`, `mail_ack`, `mail_show`, `mail_open`, `mail_inbox`, `positions`, `registry_list`, `station`, `issue_list` and `issue_draft`. None of them sends a report. It suits sessions without the Bash tool and other agents that speak MCP. `mcp/asterism.mcp.json` is an example configuration; with `mcp` set to `true` in `config.json`, spawned position sessions get the server automatically.

## Monitor

The monitor is the process that does time-based work while every session is idle: the next try after a failed start, requeuing mail that was not acknowledged, dropping a spawn that never started, giving up on a session whose job Claude Code lists as failed, and telling a session's superior when `claude agents` lists that session as waiting for a person. That notice is sent only when the listing names what the session waits for (`waitingFor`), and it repeats what the listing says; the state `blocked` alone is not reported.

Nobody has to start it. Asterism starts one when a session starts or mail is delivered and there is such work, there is one per project, and it exits by itself when the work is done.

```bash
asterism monitor status     # is it running, and is the automatic start on
asterism monitor stop       # stop it; it stays off in this project until `asterism monitor start`
asterism monitor start      # start it yourself: it then stays until you stop it
```

To run it permanently, use `systemd/asterism-monitor@.service`; the install steps are at the top of that file. That is optional.

## Tests

Every pull request and every push to `main` runs the suite on Python 3.9 to 3.15 (`.github/workflows/tests.yml`). Locally:

```bash
scripts/run-tests.sh            # all tests
scripts/run-tests.sh -v         # one line per test
PYTHON=python3.13 scripts/run-tests.sh    # another interpreter (used by the test process, bin/asterism and the stubs)
PYTHONPATH=lib python3 -m unittest tests.test_asterism.Lifecycle    # one group
claude plugin validate "$PWD"   # validate the plugin manifest (read-only, starts no session)
```

In the tests, `claude`, `orca`, `tmux` and `gh` are the stubs under `tests/stubs/`. They record what they were called with, and the `claude` stub keeps a list of the background sessions it "started", so that it answers the way Claude Code 2.1.352 was measured to: it ignores `--session-id` with `--bg`, assigns the session ID itself, starts a copy when a background session is resumed with flags or while it still runs, continues a session the user had opened in place, exits with 0 and lists a failed job when it is asked to resume a conversation it does not have, lists its sessions in `claude agents --json`, and returns 0 from `claude attach` whatever ended it. The `orca` stub knows which folders are workspaces and names the one that contains a folder, as the Orca CLI was measured to. Where a test relies on documented behavior that was not measured, the stub says so in a comment. No real session starts, no issue is filed and nothing reaches the network.

## Known limitations

- Versions 0.5.0 and 0.6.0 were verified with real sessions on 2026-12-31. What held, what did not and what was fixed is in section 9.4 of [docs/design.md](docs/design.md). The fixes for the position sessions and for Orca were run with real sessions the same day: one request went through all five positions in about a minute with nobody touching anything (11 minutes before), a refused session got its need to its superior with and without the model's cooperation, a session whose conversation was gone was given up on in 43 seconds and a new one took its mail, and a project in a subfolder of an Orca workspace got its tabs.
- Not seen in a real session, and tested with stubs only: a denial by auto mode's classifier (the `PermissionDenied` hook); the refusal of a command that waits for mail and the handover of mail between two tool calls, because no session tried to wait in that run; a session that runs without the plugin's hooks and is stopped; the close ending a process itself, because in the real run the stop had already ended everything that was the session's own (the tests end real processes); Orca not running; the `tmux` launcher, which has not been run with real sessions since 0.3.0.
- The assistant no longer needs `/bg` or `/clear`. What the verification of 0.5.0 and 0.6.0 found on the assistant's own side (A1 to A6 in section 9.4) is fixed, and the fixes were run with real sessions on 2026-12-31 (section 9.5): an assistant whose terminal was closed with work pending was working in the background two seconds later and handled the mail that waited in its first turn; one whose process was killed was noticed two seconds later, without any mail; the usage recorded at the end of a turn matched the transcript; a background assistant whose process was gone was listed as stopped, and the next mail resumed it under its ID; `/bg` and the handover at the limit held, and the session that took over told the user what its predecessor had left running. Still unverified with real sessions: the notice for a handover that fails, a continuation that is faster than the session `/bg` starts (the stubs make the two meet in every order), a full day of the mail waiter, accepting the trust dialog through `asterism assistant start`, a handover whose process dies, and what `asterism assistant background` says when no tab can be opened. An assistant in a plain terminal whose mail waiter is gone gets its mail at your next prompt, and a continuation that fails is not tried again by itself: its notice names the command.
- A background assistant with nobody attached waits at a permission prompt until you open it: it keeps its prompts.
- `asterism issue send` has only run against a stub of `gh`. No real issue was filed during development, and the issue form was never rendered by GitHub.
- Claude Code is the only supported session runtime.
- Installing from the marketplace was tried in an isolated configuration, not in a real session. Position sessions always get `--plugin-dir` as well; Claude Code's documentation says that a `--plugin-dir` plugin replaces an installed plugin of the same name for that session, so the plugin is not loaded twice. That has not been observed in a real session.
- The command-line entry point lives in `bin/`. Claude Code accepts plugins with a `bin/` directory and claude.ai does not. There is no plan to publish on claude.ai, so the layout was left as it is; publishing there would mean moving the entry point elsewhere and calling it by path.

## Star history

The `Record star history` workflow (`.github/workflows/record-star-history.yml`) redraws this chart every day and commits it to the `stats` branch.

![Star history of wheakerd/asterism](https://raw.githubusercontent.com/wheakerd/asterism/stats/stars.svg)

## License

Licensed under the Apache License 2.0. The full text is in `LICENSE`.
