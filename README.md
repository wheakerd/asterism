<div align="center">

<img src="assets/asterism-mark.svg" alt="Asterism logo: three asterisks joined in a triangle" width="112">

# Asterism

**Every position, its own session.**

**English** | [简体中文](README.zh-CN.md)

[![Version](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fraw.githubusercontent.com%2Fwheakerd%2Fasterism%2Fmain%2F.claude-plugin%2Fplugin.json&query=%24.version&label=version&style=for-the-badge&color=0f766e)](.claude-plugin/plugin.json) [![Claude Code 2.1.345 or later](https://img.shields.io/badge/Claude%20Code-2.1.345%2B-6d28d9?style=for-the-badge)](#requirements) [![Platform: Linux x86_64](https://img.shields.io/badge/platform-Linux%20x86__64-0369a1?style=for-the-badge)](#requirements) [![Python 3, standard library only](https://img.shields.io/badge/python-3%20%C2%B7%20stdlib%20only-3776ab?style=for-the-badge)](#requirements) [![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-b45309?style=for-the-badge)](LICENSE)

A position-based multi-session AI workflow for Claude Code. Positions work together through separate sessions and mail, not through subagents.

[![Star Asterism on GitHub](https://img.shields.io/github/stars/wheakerd/asterism?style=for-the-badge&logo=github&label=star&color=f59e0b)](https://github.com/wheakerd/asterism/stargazers)

</div>

The built-in positions are assistant, manager, supervisor, lead and staff, plus hr, which keeps the registry and is automation with no model session. Positions are defined in `POSITIONS.md` in the root of the target project, and more can be added.

The reasoning behind the design is in [docs/design.md](docs/design.md).

## Requirements

- Linux x86_64. Developed on Fedora 45; any RPM-based distribution should do.
- `python3` (standard library only, written to the 3.9 grammar; the full test suite has run on 3.13 and 3.15, and no other version has actually been run) and `bash`.
- Claude Code 2.1.345 or later (the `context_window` field in hook input, `asyncRewake`, background sessions).
- Optional: Orca (to open sessions in new tabs) and tmux.

There are no other dependencies and no packages to install.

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
  assistant.py            the assistant: background-session check, start, handoff
  mcp_server.py           the optional MCP server
  cli.py                  subcommands
hooks/hooks.json          the plugin's hooks (exec form, so a plugin path with spaces works)
skills/                   12 skill documents for agents
templates/                default position table, config.json, claude-settings.json
scripts/init-project.sh   set up a target project
scripts/run-tests.sh      run the tests
mcp/asterism.mcp.json     example MCP configuration
systemd/                  systemd user unit template for the monitor (never installed automatically)
tests/                    automated tests and the stubs for claude, orca and tmux
assets/                   project icon: asterism-mark.svg, and asterism-icon.png for the plugin manifest
.claude-plugin/           plugin.json (the plugin manifest) and marketplace.json (this repository as a marketplace)
.github/                  the daily Record star history workflow and its script, and the social preview image (repository upkeep only)
docs/design.md            design notes: trade-offs, inference orders, what is unverified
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

Then open the assistant session in the project:

```bash
cd /path/to/project
claude --plugin-dir /path/to/asterism           # the ordinary way
/path/to/asterism/bin/asterism assistant start  # or: start the assistant as a background session and attach to it
```

The session the user opens in this project is the assistant. Tell it what you want and it sends mail to the manager; the courier spawns manager, supervisor, lead and staff sessions as they are needed.

## How it works

- **Mailboxes**: one directory per position, `.asterism/mail/<position>/`, one JSON file per piece of mail. `new` is unclaimed, `cur` is claimed, `done` is finished.
- **The courier**: runs when mail is sent or replied to and whenever a session's turn ends. It picks a session for each piece of mail: a reply goes to the original session first, then an idle session, a session that can be resumed, or a new one.
- **Getting mail into a session**: a busy session gets it when its turn ends (the Stop hook); an idle one is woken by its own mail waiter (an `asyncRewake` hook); a closed one is resumed with the mail through `claude --resume`.
- **The registry**: `.asterism/registry.json`, kept up to date by the hooks. `.asterism/journal.jsonl` is an append-only journal.
- **Retirement**: a session whose context usage reaches 80% of the auto-compact window, or that is compacted, retires and is closed once its current tasks are finished. Nobody replaces it; a new session is created when the next task arrives. The assistant does not retire.
- **End of task**: a session with no unanswered task is closed, and its conversation remains. A stationed position, or one whose After task is `keep`, is not closed.
- **How sessions are opened**: in a new tab when running inside Orca, otherwise as a `claude --bg` background session. This can be set per position or per call.
- **What it never does**: use subagents, or type keystrokes into any terminal.

## Commands

Every subcommand has `--help`.

| Command | Purpose |
| --- | --- |
| `asterism init` | set up a project |
| `asterism table show\|check` | show or validate the position table |
| `asterism whoami` | position, superior, subordinates and open tasks of the current session |
| `asterism mail send\|reply\|ack\|show\|open\|inbox` | mailboxes |
| `asterism monitor once\|run\|start\|stop\|status` | the courier and the monitor |
| `asterism hr list\|add-position\|station\|unstation\|retire\|register\|sync` | hr and the registry |
| `asterism session spawn\|resume\|close` | manage sessions by hand |
| `asterism assistant status\|background\|start\|resume-bg\|handoff` | the assistant |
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
| `mcp` | false | whether spawned position sessions also get the MCP server |

`.asterism/claude-settings.json` holds the Claude Code settings shared by all position sessions; it is passed with `--settings` when they are spawned. By default it only allows the `asterism` command and leaves the permission mode alone. To adjust permissions for all of them, edit this one file, for example by adding `permissions.defaultMode` or `permissions.denyInsteadOfPrompting`. It does not affect sessions you open by hand, and it never touches the project's `.claude/settings.json`. The Permission mode column of the position table can override the mode per position.

## MCP server (optional)

`asterism mcp` is a thin wrapper over the command line with nine tools: `mail_send`, `mail_reply`, `mail_ack`, `mail_show`, `mail_open`, `mail_inbox`, `positions`, `registry_list` and `station`. It suits sessions without the Bash tool and other agents that speak MCP. `mcp/asterism.mcp.json` is an example configuration; with `mcp` set to `true` in `config.json`, spawned position sessions get the server automatically.

## Monitor (optional)

The monitor is not required. It makes redelivery after a crashed session faster and reports sessions stuck on a permission prompt to their superior.

```bash
asterism monitor start      # start in the background
asterism monitor stop
```

To run it at login, use `systemd/asterism-monitor@.service`; the install steps are at the top of that file.

## Tests

```bash
scripts/run-tests.sh            # all tests
scripts/run-tests.sh -v         # one line per test
PYTHON=python3.13 scripts/run-tests.sh    # another interpreter (used by the test process, bin/asterism and the stubs)
PYTHONPATH=lib python3 -m unittest tests.test_asterism.Lifecycle    # one group
claude plugin validate "$PWD"   # validate the plugin manifest (read-only, starts no session)
```

In the tests, `claude`, `orca` and `tmux` are the stubs under `tests/stubs/`. They only record the arguments they were called with and start no real session.

## Known limitations

- What real sessions do after being spawned, woken or closed has not been verified on a real machine. The tests cover that the scripts issue the right commands and that state moves correctly. The list is in section 9 of [docs/design.md](docs/design.md).
- A session cannot run `/bg` or `/clear` itself; the user has to type them.
- Claude Code is the only supported session runtime.
- Installing from the marketplace has not been tried in a real session. Position sessions always get `--plugin-dir` as well, and how Claude Code treats the same plugin from an installation and from `--plugin-dir` at once has not been verified.
- The command-line entry point lives in `bin/`. Claude Code accepts plugins with a `bin/` directory and claude.ai does not. There is no plan to publish on claude.ai, so the layout was left as it is; publishing there would mean moving the entry point elsewhere and calling it by path.

## Star history

The `Record star history` workflow (`.github/workflows/record-star-history.yml`) redraws this chart every day and commits it to the `stats` branch.

![Star history of wheakerd/asterism](https://raw.githubusercontent.com/wheakerd/asterism/stats/stars.svg)

## License

Licensed under the Apache License 2.0. The full text is in `LICENSE`.
