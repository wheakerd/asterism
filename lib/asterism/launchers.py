"""Launchers: spawn, resume, close and wake sessions. Three pluggable kinds:

  claude-bg  `claude --bg`: a background session hosted by Claude Code's supervisor
  orca-tab   `orca terminal create`: an interactive session in a new Orca tab
  tmux       a new tmux window

`current` is a session the user opened (the assistant). Scripts neither spawn nor close it, and they wake it
only through an Orca terminal that is certainly its own (terminal_is_own).
Nothing in this module types keystrokes into a terminal.

What Claude Code 2.1.352 was measured to do, and what this module does about it (docs/design.md 4.2, 9):

  - `claude --bg` ignores `--session-id` and assigns the session ID itself. A background session is therefore
    spawned under a spawn token. The token travels in the `env` block of its settings file, and the session
    is re-keyed to its real ID as soon as that is known: from `claude agents --json` right after the spawn,
    or by its own SessionStart hook, whichever comes first.
  - `claude --bg --resume <id>` with any flag starts a copy under a new ID. A background session is resumed
    without flags, which continues it with the options it saved at its first start.
  - `claude --bg --resume <id>` of a session that is still running starts a copy as well. A session is
    resumed only when `claude agents --json` no longer lists it with a live process, and a session whose
    close is scheduled is `closing`, which nothing resumes (docs/design.md 3.5).
  - A background session's processes take their environment from Claude Code's background daemon. Nothing
    here trusts an Orca marker found in such an environment.
  - A session the user opened has no saved options. Made into a background session, it is given the flags
    again: as a copy while it still runs (`--fork-session`), in place once its process has gone (9.3).

Nobody has to step in for a position session to start (docs/design.md 3.7): a failed start is tried again
for as long as mail waits, a launcher that cannot start sessions here is stood in for by `claude-bg`, and a
session that cannot be resumed is retired so that a new one takes its mail. The settings file built for a
spawned session makes it refuse what would be a permission prompt instead of waiting at it (section 6).

Measured on 2026-12-30 and 2026-12-31 with real sessions on Claude Code 2.1.352 (docs/design.md 9.4):

  - `claude --bg --resume <id>` for a conversation Claude Code no longer has exits 0 and says it started a
    copy; the job fails seconds later, and `claude agents --json --all` lists it with `state: failed`. A
    launcher that reports success has therefore shown nothing: a resume counts as done only when the
    session's SessionStart arrives, and `hr sync` reads the listing for a job that failed.
  - `claude stop` ends a session's process and leaves the background shell commands it started running;
    Claude Code carries them over to the session's next process on purpose [docs: agent-view], unless
    `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1` is set, which the settings file of a position session does.
    A process that detached itself (`nohup`, `setsid`) outlives both `claude stop` and `claude rm`.
    Closing a session ends what was part of the session's own process tree when the close began and is
    still there after the stop (reap). What detached itself is left running, and journaled: a server that
    is meant to stay, or a daemon that serves others, is exactly what detaches itself.
  - `orca terminal create --worktree path:<dir>` works only for a folder that is itself a workspace Orca
    knows. `orca worktree current`, run in a folder, names the workspace that contains it.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

from . import core, issue, lifecycle, mailbox, registry, table as table_mod

NAMES = ("claude-bg", "orca-tab", "tmux")
RETRY_CAP_SECONDS = 3600          # the wait between two tries never grows beyond this
NEVER_STARTED_SECONDS = 120       # how long a spawned session may take to show up
CLOSE_GRACE_SECONDS = 30          # how long a scheduled close may be overdue before `hr sync` does it
STOP_WAIT_SECONDS = 10            # how long a session that was just stopped may take to leave the listing
TRUST_WAIT_SECONDS = 15           # how long a session started through the trust dialog may take to be listed
UNHOOKED_SECONDS = 45             # how long a session with a process may take to send its SessionStart; one that
                                  # has not by then runs without the plugin's hooks and is stopped
FAILED_SETTLE_SECONDS = 20        # how long a job that was listed as failed before it was resumed may go on being
                                  # listed so before that counts for the new try (it took 11 seconds to fail)
REAP_WAIT_SECONDS = 3             # how long what is left of a closed session gets to end after SIGTERM
REAP_GRACE_SECONDS = 2            # how long what Claude Code is still ending itself (an MCP server of the session,
                                  # say) gets to leave before anything is signalled

# Why a start failed. The first four are conditions of the environment: somebody has to act, and they are
# not problems in Asterism itself, so no report is recorded for them (docs/design.md 3.7).
ENVIRONMENT = ("workspace-not-trusted", "orca-workspace-unknown", "command-not-found", "launcher-not-running")
# The conditions another launcher does not share. An untrusted workspace is not one: only the user can
# accept the trust prompt, and every launcher needs it.
FALLBACK_CAUSES = ("orca-workspace-unknown", "command-not-found", "launcher-not-running")
# A session's own failures to start: `job-failed` is Claude Code's verdict on a job it started (the
# conversation to resume is no longer there, for one), `no-hooks` a session that runs and never sent its
# SessionStart, so the plugin is not loaded in it. Neither is a problem in Asterism itself.
OWN = ("job-failed", "no-hooks")
CAUSES = ENVIRONMENT + OWN + ("never-started", "other")
STILL_RUNNING = "still-running"   # not a failed start: the session to resume has not stopped yet
_SAID = {
    "workspace-not-trusted": "Claude Code refuses to start a background session in a workspace that was never trusted",
    "orca-workspace-unknown": "Orca knows no workspace that is the project or contains it",
    "command-not-found": "the launcher's command was not found",
    "launcher-not-running": "the launcher's program is not running",
    "never-started": "the launcher reported success, and no session showed up",
    "job-failed": "Claude Code started the job and lists it as failed",
    "no-hooks": "the session ran without ever sending its SessionStart, so Asterism's hooks are not loaded in it, "
                "and it was stopped",
    STILL_RUNNING: "the session's process is still running, and resuming a running session makes Claude Code "
                   "start a copy",
    "other": "the launcher's command failed",
}
_NOT_RUNNING = {"orca-tab": "Orca is not running", "tmux": "the tmux server is not running"}

# The command Orca asks a session to run when it was woken with `orca orchestration send` (measured on Orca
# 1.4.326, docs/design.md 9 item 6). It prints the message; nothing else of the Orca CLI is allowed, and the
# bare name `orca`, which is GNOME's screen reader outside an Orca terminal, never is.
ORCA_CHECK_RULE = "Bash(orca-ide orchestration check *)"
WOKEN = "stopped to be woken"     # why a session without a mail waiter was stopped: it is resumed with the mail
GONE = "process gone"             # why a session is closed whose process went away and nothing had stopped it


def said(cause, launcher=None) -> str:
    if cause == "launcher-not-running" and launcher in _NOT_RUNNING:
        return _NOT_RUNNING[launcher]
    return _SAID.get(cause, _SAID["other"])


def choose(root, pos, cfg=None, env=None) -> str:
    """Choose the launcher for a position. The Launcher column of the position table comes first, then the
    config; with auto it depends on whether we are inside Orca. A background session is never inside Orca,
    whatever Orca markers its environment inherited."""
    cfg = cfg or core.load_config(root)
    name = pos.launcher if pos.launcher in NAMES else cfg.get("launcher", "auto")
    if name in NAMES:
        return name
    return "orca-tab" if core.in_orca(env) else "claude-bg"


def fallback_for(cfg, launcher: str, cause=None):
    """The launcher that starts a session when `launcher` cannot for a reason of the environment the other
    one does not share, or None: `launcher_fallback` in the config, `claude-bg` by default, `none` to wait
    for the chosen launcher instead. Without a cause: what it would be for any of those reasons."""
    name = (cfg or {}).get("launcher_fallback", core.DEFAULT_CONFIG["launcher_fallback"])
    if name not in NAMES or name == launcher or launcher not in NAMES:
        return None
    return name if cause is None or cause in FALLBACK_CAUSES else None


def unattended(root, cfg=None) -> dict:
    """What a position session does where a permission prompt would appear: {"mode", "source"}.

      deny  the call is refused and the session is told to go on without it or to tell its superior
      ask   Claude Code prompts, and the session waits until somebody answers

    An explicit `permissions.denyInsteadOfPrompting` in the project's claude-settings.json decides. Without
    one, `unattended_prompts` in config.json does, and that is `deny` by default."""
    base = core.read_json(core.state(root) / "claude-settings.json", {}) or {}
    perms = base.get("permissions") if isinstance(base, dict) else None
    explicit = perms.get("denyInsteadOfPrompting") if isinstance(perms, dict) else None
    if isinstance(explicit, bool):
        return {"mode": "deny" if explicit else "ask", "source": "claude-settings.json"}
    mode = (cfg or core.load_config(root)).get("unattended_prompts")
    return {"mode": mode if mode in core.UNATTENDED_PROMPTS else core.DEFAULT_CONFIG["unattended_prompts"],
            "source": "config.json"}


def settings_path(root, token: str):
    return core.run_dir(root) / ("settings-%s.json" % token)


def build_settings(root, position: str, token: str, launcher=None):
    """Merge the project's claude-settings.json and the session's identity into one file for --settings.

    Claude Code keeps this path among a background session's saved options and uses it again on every
    resume, so the identity in it has to stay true for the session's whole life. The project root, the
    position and the spawn token do. The session ID does not (a background session gets its own, and /clear
    changes it), so it is not in here; the registry maps the token to the session that runs it now.
    The file is rewritten at every start and resume: the identity stays, the project's settings are fresh.

    Two things are added for a session nobody watches (docs/design.md 6). Neither grants anything beyond
    what is named here, and neither is written over a choice the project's file makes itself:

      - `permissions.denyInsteadOfPrompting`, unless the project's file sets it or `unattended_prompts` is
        `ask`: Claude Code refuses a call that would wait at a permission prompt. The assistant keeps its
        prompts: it is the session the user talks to.
      - for a session in an Orca tab, an allow rule for `orca-ide orchestration check`, the command Orca asks
        a session to run when it was woken with `orca orchestration send`.

    And one for a session that is closed when its task ends: `CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF=1` in its
    environment, with which Claude Code ends the background shell commands a session started when the
    session's process is stopped, instead of carrying them over to its next process [docs: env-vars,
    agent-view; measured, docs/design.md 9.4]. The assistant, the session the user talks to, keeps Claude
    Code's default."""
    base = core.read_json(core.state(root) / "claude-settings.json", {}) or {}
    env = dict(base.get("env") or {})
    if position != core.ASSISTANT:
        env.setdefault("CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF", "1")
    env.update({"ASTERISM_ROOT": str(root), "ASTERISM_POSITION": position, "ASTERISM_SPAWN": token})
    merged = dict(base)
    merged["env"] = env
    perms = dict(base["permissions"]) if isinstance(base.get("permissions"), dict) else {}
    if launcher == "orca-tab":
        allow = list(perms["allow"]) if isinstance(perms.get("allow"), list) else []
        perms["allow"] = allow + [r for r in (ORCA_CHECK_RULE,) if r not in allow]
    if position != core.ASSISTANT and "denyInsteadOfPrompting" not in perms and unattended(root)["mode"] == "deny":
        perms["denyInsteadOfPrompting"] = True
    if perms:
        merged["permissions"] = perms
    path = settings_path(root, token)
    core.write_json(path, merged)
    return path


def session_name(position: str, token: str) -> str:
    return "%s-%s" % (position, token[:8])


def claude_argv(root, pos, token: str, prompt: str, background: bool, resume=None, cfg=None, launcher=None,
                carry=None):
    """The claude command line. token is the spawn token; resume is the ID of the session to continue.

    An interactive session takes the token as its session ID (`--session-id`), which Claude Code accepts
    there. A background session gets no `--session-id`, because `--bg` ignores it, and no flag at all on
    resume, because any flag makes Claude Code start a copy under a new ID.

    carry is for a background session made from a session the user opened, which has no saved options, so
    the flags are given: "fork" asks for a copy of a session that still runs (`--fork-session`), and "flags"
    continues a session whose process has gone (docs/design.md 5.4, 5.5)."""
    cfg = cfg or core.load_config(root)
    settings = build_settings(root, pos.name, token, launcher or ("claude-bg" if background else None))
    argv = [core.tool("claude")] + (["--bg"] if background else [])
    if resume:
        argv += ["--resume", resume] + (["--fork-session"] if carry == "fork" else [])
    elif not background:
        argv += ["--session-id", token]
    if not resume or carry:
        argv += ["--name", session_name(pos.name, token)]
        if pos.model:
            argv += ["--model", pos.model]
    if not (resume and background) or carry:
        argv += ["--plugin-dir", str(core.PACKAGE_ROOT), "--settings", str(settings)]
        if pos.mode:
            argv += ["--permission-mode", pos.mode]
        if cfg.get("mcp"):
            mcp = core.run_dir(root) / "mcp-config.json"     # generated with absolute paths, no variable expansion
            core.write_json(mcp, {"mcpServers": {"asterism": {
                "command": str(core.PACKAGE_ROOT / "bin" / "asterism"), "args": ["mcp"]}}})
            argv += ["--mcp-config", str(mcp)]
    if prompt:
        argv.append(prompt)
    return argv


def _find_handle(obj):
    if isinstance(obj, dict):
        if isinstance(obj.get("handle"), str):
            return obj["handle"]
        for v in obj.values():
            h = _find_handle(v)
            if h:
                return h
    elif isinstance(obj, list):
        for v in obj:
            h = _find_handle(v)
            if h:
                return h
    return None


def orca_workspace(root):
    """The folder of the Orca workspace that contains the project, or None when Orca knows none: what `orca
    worktree current` answers when it is run in the project folder (measured on Orca 1.4.326: it goes by the
    current directory, not by the Orca markers in the environment, and answers `selector_not_found` in a
    folder no workspace contains). It only reads. The answer is checked here before it is used: the folder
    has to be the project or a folder above it."""
    rc, out, _ = core.run_cmd([core.tool("orca"), "worktree", "current", "--json"], cwd=root, timeout=60,
                              env=core.clean_env())
    try:
        path = ((json.loads(out).get("result") or {}).get("worktree") or {}).get("path") if rc == 0 else None
    except (ValueError, AttributeError):
        path = None
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    here, there = os.path.realpath(str(root)), os.path.realpath(path)
    return path if here == there or here.startswith(there.rstrip(os.sep) + os.sep) else None


def orca_tab(root, title: str, argv) -> dict:
    """Open an Orca tab that runs a command in the project folder. Returns {"ok", "handle", "detail", "rc",
    "copy", "workspace"}; "workspace" is the folder of the Orca workspace the tab was opened in.

    Orca opens a tab in a workspace it knows. The project is tried as one first (`--worktree path:<project>`).
    When Orca answers `selector_not_found`, the project is not a workspace of its own, a subfolder of one for
    example: Orca is asked which workspace contains it (orca_workspace), the tab is opened there, and the
    command is started in the project folder with `env -C`. Orca types the command into the shell of the new
    tab, and `env -C <folder> <command>` means the same in every shell. A project that no workspace contains
    keeps the first answer, `selector_not_found`, which the caller reports or falls back from."""
    def create(selector, command):
        rc, out, err = core.run_cmd([core.tool("orca"), "terminal", "create", "--worktree", selector,
                                     "--title", title, "--command", command, "--json"], cwd=root, timeout=120,
                                    env=core.clean_env())
        handle = None
        try:
            handle = _find_handle(json.loads(out))
        except ValueError:
            pass
        return {"ok": rc == 0 and bool(handle), "handle": handle, "detail": (out + err).strip(), "rc": rc,
                "copy": None, "workspace": None}
    argv = [str(a) for a in argv]
    res = create("path:%s" % root, shlex.join(argv))
    if res["ok"]:
        return dict(res, workspace=str(root))
    if classify("orca-tab", res["rc"], res["detail"]) != "orca-workspace-unknown":
        return res
    where = orca_workspace(root)
    if not where:
        return res
    res = create("path:%s" % where, shlex.join(["env", "-C", str(root)] + argv))
    return dict(res, workspace=where if res["ok"] else None)


def run_bg(root, pos, token: str, prompt: str, resume=None, carry=None, terminal=False) -> dict:
    """Run `claude --bg`. Returns {"ok", "handle", "detail", "rc", "copy"}: rc is the exit code, handle the
    short ID Claude Code printed, copy the short ID of a copy it said it started.

    With terminal, the command gets this process's terminal instead of pipes. That is for a workspace that
    was never trusted: from a terminal Claude Code shows its trust dialog and starts the session once the
    user accepts, and where no dialog can appear it refuses [docs: agent-view]. What it prints goes to the
    user then, so there is no short ID to read; the session is found by its name."""
    argv = claude_argv(root, pos, token, prompt, True, resume, carry=carry)
    if terminal:
        try:
            rc = subprocess.call([str(a) for a in argv], cwd=str(root), env=core.clean_env())
        except FileNotFoundError:
            rc = 127
        except KeyboardInterrupt:
            rc = 130
        return {"ok": rc == 0, "handle": None, "detail": "", "rc": rc, "copy": None}
    # Every `claude` command is run without the marks of the session it is run from (core.clean_env): one
    # of them may be what starts Claude Code's daemon, whose environment the background sessions take theirs
    # from, and a mark that got in there would be on every one of them.
    rc, out, err = core.run_cmd(argv, cwd=root, timeout=120, env=core.clean_env())
    text = out + err
    short = re.search(r"backgrounded\s*\S?\s*([0-9a-f]{6,})", text)
    copy = re.search(r"started a copy as\s+([0-9a-f]{6,})", text)
    return {"ok": rc == 0, "handle": short.group(1) if short else None, "detail": text.strip(), "rc": rc,
            "copy": copy.group(1) if copy and rc == 0 else None}


def _run(root, pos, token: str, prompt: str, launcher: str, resume=None, terminal=False) -> dict:
    """Run the launcher's command. Returns {"ok", "handle", "detail", "rc", "copy"}: rc is the exit code of
    the external command (None when none was run), copy the short ID of a copy Claude Code said it started."""
    if launcher not in NAMES:
        return {"ok": False, "handle": None, "rc": None, "copy": None,
                "detail": "This launcher cannot be started by a script: %s" % launcher}
    if launcher == "claude-bg":
        return run_bg(root, pos, token, prompt, resume, terminal=terminal)
    base = claude_argv(root, pos, token, prompt, False, resume, launcher=launcher)
    if launcher == "orca-tab":
        return orca_tab(root, session_name(pos.name, token), base)
    cmd = shlex.join(base)                       # tmux
    if os.environ.get("TMUX"):
        argv = [core.tool("tmux"), "new-window", "-d", "-P", "-F", "#{window_id}",
                "-n", session_name(pos.name, token), "-c", str(root), cmd]
    else:
        argv = [core.tool("tmux"), "new-session", "-d", "-P", "-F", "#{session_name}",
                "-s", "asterism-" + token[:8], "-c", str(root), cmd]
    rc, out, err = core.run_cmd(argv, cwd=root, timeout=60, env=core.clean_env())
    return {"ok": rc == 0, "handle": out.strip() or None, "detail": (out + err).strip(), "rc": rc, "copy": None}


# ---- failed starts: whose problem it is, who is told, and how often it is tried again ----

def classify(launcher: str, rc, detail: str) -> str:
    """Why a launcher's command failed, as one of CAUSES.

    `Workspace not trusted` and `selector_not_found` were measured. `runtime_unavailable` is the error code
    with which the CLI of Orca 1.4.326 says "Orca isn't running" (read in its files, not triggered), and
    `no server running` / `error connecting to` is what tmux prints without a server (not triggered)."""
    detail = detail or ""
    if rc == 127:
        return "command-not-found"
    if launcher == "claude-bg" and "Workspace not trusted" in detail:
        return "workspace-not-trusted"
    if launcher == "orca-tab":
        if "selector_not_found" in detail:
            return "orca-workspace-unknown"
        if "runtime_unavailable" in detail:
            return "launcher-not-running"
    if launcher == "tmux" and ("no server running" in detail or "error connecting to" in detail):
        return "launcher-not-running"
    return "other"


def remedy(root, launcher: str, cause: str) -> str:
    """What removes the cause of a failed start. Somebody has to do it; nothing does it for them."""
    root = shlex.quote(str(root))
    other = ("choose another launcher for the position (claude-bg or tmux, in the Launcher column of the position "
             "table or as `launcher` in .asterism/config.json)")
    if cause == "workspace-not-trusted":
        return ("Run `claude` in %s once, accept the trust prompt and exit. `asterism doctor` checks this "
                "beforehand." % root)
    if cause == "orca-workspace-unknown":
        return ("The orca-tab launcher opens the tab in the Orca workspace that is %s or contains it, and Orca "
                "knows no such workspace. Add the project, or a folder above it, to Orca as a workspace, or %s."
                % (root, other))
    if cause == "command-not-found":
        return "`asterism doctor` says which command is missing and how to get it."
    if cause == "launcher-not-running":
        return "Start %s, or %s." % ("Orca" if launcher == "orca-tab" else "a tmux server (any tmux session)", other)
    if cause == "never-started":
        if launcher == "claude-bg":
            return ("`claude agents --json --all` lists the job with its state, and `claude logs <short ID>` "
                    "shows what it printed.")
        return ("Look at what the launcher opened (the Orca tab, the tmux window). An interactive session in a "
                "workspace that was never trusted waits at the trust prompt.")
    if cause == "job-failed":
        return ("That is Claude Code's own verdict on the job; the usual reason for a resume is that the "
                "conversation is no longer on disk (deleted, or removed by transcript cleanup). Nothing has to "
                "be done: a session that cannot be resumed is retired, and a new one takes its mail.")
    if cause == "no-hooks":
        return ("A session that Claude Code starts without the saved options of the session it was to continue "
                "has neither the plugin nor the position's settings. Nothing has to be done: it is not left "
                "running, and a new session takes the mail.")
    if cause == STILL_RUNNING:
        return "It is resumed as soon as it has stopped."
    return "It was recorded as a problem in Asterism itself (`asterism issue list`)."


def advice(root, position: str, launcher: str, cause: str, by_hand=False) -> str:
    """What whoever has to act can do about a failed start. The courier tries again by itself; `asterism
    session retry` only makes the next try happen at once. A start somebody ran by hand is not the
    courier's: nothing tries that one again, so nothing is said about it."""
    if cause == STILL_RUNNING or by_hand:
        return remedy(root, launcher, cause)
    return ("%s The courier tries again by itself; `asterism session retry %s` makes it try at once."
            % (remedy(root, launcher, cause), position))


def held_why(root, position: str):
    """Why the courier may not start a session of this position right now, as (key, text), or None when it
    may. The key names the reason and stays the same while only the remaining time changes."""
    h = registry.hold(root, position)
    if not h:
        return None
    left = float(h.get("next_ts") or 0) - core.now_ts()
    if left <= 0:
        return None
    key = "hold:%s:%s" % (h.get("cause"), h.get("failures"))
    return key, ("the last start of a %s session failed (%s); the courier tries again in %d seconds, or at once "
                 "after `asterism session retry %s`."
                 % (position, said(h.get("cause"), h.get("launcher")), int(left) + 1, position))


def held(root, position: str):
    """The text of held_why, or None."""
    why = held_why(root, position)
    return why[1] if why else None


def retry_wait(cfg, failures: int) -> float:
    """How long the courier waits after this many failed starts in a row: `spawn_retry_seconds`, twice as
    long after every further failure up to the `spawn_max_attempts`-th, and never more than an hour. After
    that it stays there: the courier keeps trying for as long as mail waits."""
    steps = min(max(1, int(failures)), max(1, int(cfg["spawn_max_attempts"])))
    return min(float(cfg["spawn_retry_seconds"]) * 2 ** (steps - 1), RETRY_CAP_SECONDS)


def note_failure(root, position: str, launcher: str, cause: str, resume=False, exit_code=None, detail="",
                 extra="", tell=False, wait=None, notify=True) -> dict:
    """Count a failed start of a position, set the wait before the next try, and tell the assistant when
    somebody ought to look: at once for a condition of the environment, otherwise after `spawn_max_attempts`
    failures in a row, or when the caller says so (tell). One notice per run of failures. The courier never
    stops trying. With wait, the caller sets the wait itself; with notify=False it tells the assistant
    itself. Returns the hold."""
    cfg = core.load_config(root)
    limit = max(1, int(cfg["spawn_max_attempts"]))
    n = int((registry.hold(root, position) or {}).get("failures") or 0) + 1
    wait = retry_wait(cfg, n) if wait is None else float(wait)
    hold = registry.hold_failed(root, position, cause=cause, launcher=launcher, resume=bool(resume),
                                exit_code=exit_code, wait=wait, next_ts=core.now_ts() + wait)
    registry.journal(root, "start-failed", position=position, launcher=launcher, resume=bool(resume), cause=cause,
                     exit_code=exit_code, failures=hold["failures"], wait=int(wait), detail=(detail or "")[:200])
    if notify and not hold.get("notified") and (tell or cause in ENVIRONMENT or n >= limit) \
            and position != core.ASSISTANT:
        body = ("A session of position %s could not be %s with the %s launcher: %s.\n\n%s\n\nMail for the "
                "position waits in its mailbox meanwhile. The courier keeps trying for as long as mail waits, "
                "every %d seconds at most; nobody has to start it again. This notice is sent once for this run "
                "of failures (%d so far)."
                % (position, "resumed" if resume else "started", launcher, said(cause, launcher),
                   advice(root, position, launcher, cause), int(retry_wait(cfg, limit)), hold["failures"]))
        if extra:
            body += "\n\n" + extra
        try:
            mailbox.send(root, core.HR, None, core.ASSISTANT, "Sessions of %s cannot be started" % position, body,
                         type="notice")
            hold = registry.hold_update(root, position, notified=True) or hold
        except core.AsterismError:
            pass
    return hold


def _failure(root, pos, launcher: str, resume: bool, run: dict, by_hand=False) -> dict:
    """What spawn and resume return for a launcher's command that failed. Only a failure the environment
    does not explain is recorded as a problem in Asterism itself. Nothing is counted here."""
    cause = classify(launcher, run["rc"], run["detail"])
    if run["rc"] is not None and cause == "other":
        issue.record(root, "launcher:%s" % launcher, "resume-failed" if resume else "spawn-failed",
                     exit_code=run["rc"])
    return {"ok": False, "session": None, "launcher": launcher, "handle": None, "detail": run["detail"],
            "cause": cause, "rc": run["rc"],
            "advice": advice(root, pos.name, launcher, cause, by_hand) if run["rc"] is not None else None}


def explain(res: dict) -> str:
    """A failed start as one text for a person: what the launcher said, and what to do."""
    text = said(res.get("cause"), res.get("launcher"))
    out = "%s. %s%s" % (text[0].upper() + text[1:], res.get("advice") or "",
                        "\nThe launcher said: %s" % res["detail"][:400] if res.get("detail") else "")
    first = res.get("first")
    if first:
        out += ("\nBefore that the %s launcher, the one chosen for the position, could not start it either: %s."
                % (first.get("launcher"), said(first.get("cause"), first.get("launcher"))))
    return out


# ---- spawn and resume -----------------------------------------------------

def agents(all_sessions=False) -> dict:
    """The result of `claude agents --json`, keyed by full session ID. It is the official interface for
    whether a process is alive and whether it is busy."""
    argv = [core.tool("claude"), "agents", "--json"] + (["--all"] if all_sessions else [])
    rc, out, _ = core.run_cmd(argv, timeout=60, env=core.clean_env())
    try:
        rows = json.loads(out) if rc == 0 else []
    except ValueError:
        rows = []
    return {r["sessionId"]: r for r in rows if isinstance(r, dict) and r.get("sessionId")}


def locate(rows, short=None, name=None):
    """The row of a background session in `claude agents --json`, by the short ID that `claude --bg` printed
    or, without one, by the name it was given. The short ID is the row's `id`; it is not always the start of
    `sessionId` (measured on Claude Code 2.1.352), so it is never derived from one."""
    rows = [r for r in rows if r.get("kind", "background") == "background"]
    if short:
        return next((r for r in rows if r.get("id") == short), None)
    named = [r for r in rows if name and r.get("name") == name]
    return named[0] if len(named) == 1 else None


def running(sid: str, settle=0.0) -> bool:
    """Whether Claude Code lists the session with a process that is alive: `pid` is in a row of `claude
    agents --json` only while the process is [docs: agent-view]. With settle, a session that was stopped a
    moment ago is given that many seconds to leave."""
    deadline = time.time() + float(settle or 0)
    while True:
        row = agents().get(sid)
        if not (row and core.pid_alive(row.get("pid"))):
            return False
        if time.time() >= deadline:
            return True
        time.sleep(0.5)


def _spawn_with(root, pos, prompt: str, launcher: str, activity: str, terminal=False, by_hand=False) -> dict:
    """One try with one launcher. A try that fails leaves nothing behind: no registry entry and no settings
    file. With terminal, `claude --bg` gets the user's terminal, for the trust dialog (run_bg)."""
    if launcher not in NAMES:
        return _failure(root, pos, launcher, False, _run(root, pos, "", prompt, launcher), by_hand)
    token = str(uuid.uuid4())
    registry.register(root, token, pos.name, state="starting", activity=activity, launcher=launcher,
                      pending=True, spawn=token, settings=str(settings_path(root, token)))
    run = _run(root, pos, token, prompt, launcher, terminal=terminal)
    row = None
    if run["ok"] and terminal:
        # Nothing could be read from the command. A session that started is listed under the name it was
        # given, or has registered itself by now; when neither happens the dialog was declined.
        deadline = time.time() + TRUST_WAIT_SECONDS
        while True:
            row = locate(agents().values(), None, session_name(pos.name, token))
            if row or not (registry.get(root, token) or {}).get("pending") or time.time() >= deadline:
                break
            time.sleep(0.5)
        if not row and (registry.get(root, token) or {}).get("pending"):
            run = dict(run, ok=False, detail="no session was started")
    if not run["ok"]:
        registry.remove(root, token)
        core.unlink(settings_path(root, token))
        if terminal:
            # The user was asked and no session started: they declined the dialog (`claude --bg` then exits
            # with 1, measured) or left it. That is their choice, not a problem in Asterism: nothing is
            # recorded, and the workspace is as untrusted as before.
            return {"ok": False, "session": None, "launcher": launcher, "handle": None, "rc": run["rc"],
                    "detail": run["detail"] or "the trust dialog was not accepted", "cause": "workspace-not-trusted",
                    "advice": advice(root, pos.name, launcher, "workspace-not-trusted", by_hand)}
        return _failure(root, pos, launcher, False, run, by_hand)
    if run["handle"]:
        registry.set_fields(root, token, handle=run["handle"])
    if launcher == "claude-bg":                  # its real ID, if Claude Code lists the session already
        row = row or locate(agents().values(), run["handle"], session_name(pos.name, token))
        if row:
            registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                           handle=row.get("id") or run["handle"])
    cur = registry.current(root, token) or {}
    return {"ok": True, "session": cur.get("id") or token, "launcher": launcher,
            "handle": cur.get("handle") or run["handle"], "detail": run["detail"], "cause": None, "advice": None,
            "rc": run["rc"]}


def _note_fallback(root, position: str, launcher: str, used: str, cause: str) -> None:
    """Sessions of `launcher` are started with `used` from now on: said once in the journal and once in a
    notice to the assistant, however many sessions and positions it concerns."""
    rec, news = registry.fallback_set(root, launcher, used, cause, position)
    if news:
        registry.journal(root, "launcher-fallback", launcher=launcher, used=used, cause=cause, position=position)
    if rec.get("notified"):
        return
    body = ("The %s launcher cannot start sessions here: %s. Until it can, the sessions it would open are "
            "started with the %s launcher instead (first for position %s). %s\n\n%s\n\nNothing has to be "
            "done for the work to go on. The %s launcher is tried again at every start, and this ends by itself "
            "when it works. To wait for it instead of standing in, set `launcher_fallback` to `none` in "
            ".asterism/config.json."
            % (launcher, said(cause, launcher), used, position,
               "Background sessions are listed by `claude agents`; `claude attach <short ID>` opens one."
               if used == "claude-bg" else "", remedy(root, launcher, cause), launcher))
    try:
        mailbox.send(root, core.HR, None, core.ASSISTANT,
                     "Sessions start with %s instead of %s" % (used, launcher), body, type="notice")
        registry.fallback_update(root, launcher, notified=True)
    except core.AsterismError:
        pass


def spawn(root, pos, prompt: str, launcher=None, activity="busy", cfg=None, count=None, terminal=False) -> dict:
    """Spawn a new session of a position. Returns {"ok", "session", "launcher", "handle", "detail", "cause",
    "advice"}. "session" is the session's key in the registry: its real ID when that is known already,
    otherwise its spawn token, which adopt() replaces later; registry.claim_mail takes either.

    Without a launcher the position's own is chosen. When that one cannot start a session for a reason of
    the environment that another launcher does not share (Orca does not know the workspace, Orca or tmux is
    missing or not running), the session is started with the fallback launcher instead, `claude-bg` unless
    the config says otherwise, and "fallback_from" names the launcher that could not. A launcher that was
    named is the caller's choice and has no fallback.

    A spawn that fails leaves no registry entry and no file. With count, the failure is counted against the
    position (note_failure): that is the courier's bookkeeping, so it is the default only when the launcher
    was chosen here, and a start somebody runs by hand passes count=False and never puts a position on hold.
    The count is not reset here: a launcher that reports success has not shown that a session starts. The
    SessionStart of a session scripts started resets it, and so does `asterism session retry`."""
    cfg = cfg or core.load_config(root)
    chosen = launcher is None
    count = chosen if count is None else count
    launcher = launcher or choose(root, pos, cfg)
    res = _spawn_with(root, pos, prompt, launcher, activity, terminal=terminal, by_hand=not count)
    if chosen and res["ok"]:
        if registry.fallback_clear(root, launcher):
            registry.journal(root, "launcher-fallback-ended", launcher=launcher, position=pos.name)
    elif chosen and res.get("rc") is not None:
        other = fallback_for(cfg, launcher, res["cause"])
        if other:
            second = _spawn_with(root, pos, prompt, other, activity, by_hand=not count)
            if second["ok"]:
                _note_fallback(root, pos.name, launcher, other, res["cause"])
                return dict(second, fallback_from=launcher, fallback_cause=res["cause"])
            res = dict(second, first=res)
    if not res["ok"] and count and res.get("rc") is not None:
        note_failure(root, pos.name, res["launcher"], res["cause"], exit_code=res["rc"], detail=res["detail"],
                     extra=("The %s launcher was tried because %s, the one chosen for the position, could not "
                            "start the session either: %s."
                            % (res["launcher"], res["first"]["launcher"],
                               said(res["first"]["cause"], res["first"]["launcher"])) if res.get("first") else ""))
    return res


def _resume_failed(root, pos, session: dict, launcher: str, cause: str, exit_code=None, detail="") -> None:
    """Count a failed resume against the position and against the session. A session that keeps failing to
    resume for a reason of its own (not the environment's) is given up on after `spawn_max_attempts` tries:
    it is retired, the mail it held goes back into the queue without counting as a delivery, and the
    position's next start is a new session. Nobody has to retire it by hand.

    The count is the session's `resume_failures`. Only the session's own SessionStart resets it (hooks.
    session_start): a launcher that reports success has shown nothing, because `claude --bg --resume` exits
    0 for a conversation Claude Code no longer has and the job fails afterwards (docs/design.md 9.4). A
    failure that is the session's own (OWN) is not spaced out either: no request is made for a job that
    fails, so the next try costs nothing, and the tries are over in a moment."""
    sid = session["id"]
    n = int((registry.get(root, sid) or {}).get("resume_failures") or 0) + 1
    registry.set_fields(root, sid, resume_failures=n)
    limit = max(1, int(core.load_config(root)["spawn_max_attempts"]))
    give_up = n >= limit and cause not in ENVIRONMENT
    note_failure(root, pos.name, launcher, cause, resume=True, exit_code=exit_code, detail=detail,
                 wait=0 if cause in OWN else None, notify=not give_up)
    if not give_up:
        return
    registry.retire(root, sid, "could not be resumed (%s)" % cause)
    back = mailbox.release(root, pos.name, sid, tasks=True, refund=True)
    registry.hold_clear(root, pos.name)          # the failures were this session's: a new one is tried at once
    registry.journal(root, "resume-gave-up", session=sid, position=pos.name, cause=cause, failures=n,
                     requeued=back)
    forget_run_files(root, sid)
    if pos.name == core.ASSISTANT:
        return
    said_it = said(cause, launcher) + (" (%s)" % detail.strip()[:200] if detail and detail.strip() else "")
    try:
        mailbox.send(root, core.HR, None, core.ASSISTANT,
                     "A session of %s could not be resumed and was retired" % pos.name,
                     "Session %s of position %s could not be resumed with the %s launcher, %d time(s) in a row: "
                     "%s. %s\n\nIt was retired, so it is not tried again. The mail it held went back into the "
                     "queue without counting as a delivery, and a new session of the position takes it at the "
                     "next delivery pass. Nothing has to be done."
                     % (sid, pos.name, launcher, n, said_it, remedy(root, launcher, cause)), type="notice")
    except core.AsterismError:
        pass


def resume(root, pos, session: dict, prompt: str, count=True, settle=0.0) -> dict:
    """Resume a session whose process is gone. Returns what spawn returns.

    A session that Claude Code still lists with a live process is not resumed: resuming it would start a
    copy. The result then has the cause `still-running`, which is not a failed start; the caller leaves the
    mail waiting and the next delivery pass tries again. settle gives a session that was stopped just now
    that many seconds to leave the listing.

    The session is `starting` while this runs. Should Claude Code continue it as a copy under a new ID all
    the same, the copy takes the session's place (registry.adopt) instead of being a stranger. With count,
    a failure is counted against the position and the session; a resume run by hand passes count=False."""
    sid, launcher = session["id"], session.get("launcher")
    if launcher not in NAMES:
        return _failure(root, pos, launcher, True, _run(root, pos, "", prompt, launcher), by_hand=not count)
    if running(sid, settle):
        return {"ok": False, "session": None, "launcher": launcher, "handle": None, "detail": "", "rc": None,
                "cause": STILL_RUNNING, "advice": advice(root, pos.name, launcher, STILL_RUNNING)}
    if launcher == "claude-bg" and session.get("closed_reason") == GONE:
        # Its process went away and nothing had stopped it. Claude Code still counts such a session as one
        # that runs: about eleven seconds after a kill its supervisor started the session again by itself,
        # and a `claude --bg --resume` inside those seconds was answered with a copy under a new ID, which
        # ran without the plugin and its settings, while the original came back beside it (measured,
        # docs/design.md 9.5). `claude stop` is what makes Claude Code count the session as stopped; for one
        # that has no process it only says so. After it, the resume continues the session under its ID.
        _stop(session)
    token = session.get("spawn") or sid
    before = session.get("state") if session.get("state") in ("live", "closed", "retired") else "closed"
    was_failed = launcher == "claude-bg" and bool(failed_job(agents(True).values(), dict(session, resume_copy=None)))
    if before != "retired":
        registry.set_fields(root, sid, state="starting", activity="busy", closed_reason=None, resume_copy=None,
                            failed_before=was_failed, resuming=True)
    run = _run(root, pos, token, prompt, launcher, resume=sid)
    if not run["ok"]:
        registry.set_fields(root, sid, state=before, activity="idle", closed_reason=session.get("closed_reason"),
                            resuming=None)
        res = _failure(root, pos, launcher, True, run, by_hand=not count)
        if count and run["rc"] is not None:
            _resume_failed(root, pos, session, launcher, res["cause"], exit_code=run["rc"], detail=run["detail"])
        return res
    # `resume_failures` is not reset here: the launcher reporting success is not the session coming back.
    if run["copy"]:
        registry.journal(root, "resume-copied", session=sid, position=pos.name, copy=run["copy"],
                         detail=run["detail"][:300])
        row = locate(agents().values(), run["copy"])
        if row:                                  # otherwise the copy's own SessionStart takes the place
            rec, how = registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                                      handle=run["copy"],
                                      reason="continued as a copy that Claude Code started on resume")
            if how == "succeeded":               # the tries count on, whichever ID Claude Code continues under
                registry.set_fields(root, rec["id"], resuming=True,
                                    resume_failures=int(session.get("resume_failures") or 0))
        else:                                    # hr sync looks at that job until a SessionStart arrives
            registry.set_fields(root, sid, resume_copy=run["copy"])
    elif run["handle"]:
        registry.set_fields(root, sid, handle=run["handle"])
    cur = registry.current(root, sid) or {}
    return {"ok": True, "session": cur.get("id") or sid, "launcher": launcher,
            "handle": cur.get("handle") or run["handle"], "detail": run["detail"], "cause": None, "advice": None,
            "rc": run["rc"]}


def abandon(root, session: dict) -> int:
    """A spawn whose session never showed up: close what the launcher opened, put its mail back in the queue,
    forget the entry and its files (it was never a session, so there is nothing to resume) and count the
    failure. Returns how many pieces of mail went back."""
    sid, position, launcher = session["id"], session["position"], session.get("launcher")
    close(root, session, reap_left=True)
    n = mailbox.release(root, position, sid, tasks=True, refund=True)    # it was delivered to nobody
    registry.remove(root, sid)
    forget_run_files(root, sid, token=session.get("spawn") or sid)
    registry.journal(root, "abandon", session=sid, position=position, launcher=launcher, requeued=n)
    issue.record(root, "launcher:%s" % launcher, "session-never-started")
    note_failure(root, position, launcher, "never-started")
    return n


def never_resumed(root, session: dict, cause="never-started", detail="") -> None:
    """A resume the launcher reported as started, and the session never came back (`hr sync` found out).
    The cause is `never-started` when nothing says why, and one of OWN when the listing does: those are
    the session's own and are not recorded as a problem in Asterism itself."""
    pos = table_mod.load(root).positions.get(session["position"])
    if cause not in OWN:
        issue.record(root, "launcher:%s" % session.get("launcher"), "session-never-started")
    if pos is not None:
        _resume_failed(root, pos, session, session.get("launcher"), cause, detail=detail)


def failed_job(rows, session: dict):
    """The row with which `claude agents --json --all` lists a session scripts started as a failed job, or
    None: the session itself, or the job the launcher named (the short ID on record). `state: failed` is
    Claude Code's verdict that the job ended with an error [docs: agent-view]; for a resume it was measured
    as what becomes of `claude --bg --resume` when the conversation is no longer there (9.4)."""
    short = [x for x in (session.get("handle"), session.get("resume_copy")) if x]
    for r in rows:
        if r.get("state") == "failed" and r.get("kind", "background") == "background" \
                and (r.get("sessionId") == session["id"] or r.get("id") in short):
            return r
    return None


# ---- what a session leaves in .asterism/run/ ------------------------------

def _settings_needed(data: dict, token: str) -> bool:
    """Whether a session that runs, or that can still be resumed, was started with this token's settings
    file. Claude Code reads the file again when it resumes a background session."""
    for s in data["sessions"].values():
        if token in (s.get("spawn"), s.get("id")) and (s.get("state") != "retired" or core.pid_alive(s.get("pid"))):
            return True
    return False


def _forget_waiter(root, sid: str) -> None:
    marker = core.run_dir(root) / ("wait-%s.json" % sid)
    if not core.pid_alive((core.read_json(marker) or {}).get("pid")):
        core.unlink(marker)
        core.unlink(str(marker) + ".lock")


def forget_run_files(root, sid: str, token=None) -> None:
    """Remove what a session that is gone left in .asterism/run/: the marker of its mail waiter, which is
    killed with the session and cannot clean up after itself, the usage record of the status line helper,
    and its settings file once no session that can come back was started with it."""
    _forget_waiter(root, sid)
    core.unlink(core.run_dir(root) / ("ctx-%s.json" % sid))
    rec = registry.get(root, sid) or {}
    token = token or rec.get("spawn")
    if token and not _settings_needed(registry.load(root), token):
        core.unlink(settings_path(root, token))


def sweep_run_files(root) -> int:
    """The same for everything in .asterism/run/, whoever left it there: a failed spawn of an earlier
    version, a session that was killed, a registry that was reset. `hr sync` runs it. Returns how many
    files went."""
    data, run, n = registry.load(root), core.run_dir(root), 0
    by_id = data["sessions"]

    def gone(sid):
        return (by_id.get(sid) or {}).get("state") not in registry.RUNNING

    for f in run.glob("settings-*.json"):
        if not _settings_needed(data, f.name[len("settings-"):-len(".json")]):
            n += core.unlink(f)
    for f in run.glob("wait-*.json"):
        if not core.pid_alive((core.read_json(f) or {}).get("pid")):
            n += core.unlink(f)
    for f in run.glob("wait-*.json.lock"):
        if gone(f.name[len("wait-"):-len(".json.lock")]) and not os.path.exists(str(f)[:-len(".lock")]):
            n += core.unlink(f)
    for f in run.glob("ctx-*.json"):
        try:
            old = core.now_ts() - f.stat().st_mtime > lifecycle.STATUSLINE_FRESH_SECONDS
        except OSError:
            continue
        if old and gone(f.name[len("ctx-"):-len(".json")]):
            n += core.unlink(f)
    return n


# ---- close and wake -------------------------------------------------------

def _carries(session: dict, pid) -> bool:
    """Whether a process carries the marks of this session in its environment: the session's own job
    directory when it has one (a background session; its SessionStart recorded the value), otherwise the
    session ID that Claude Code sets for whatever a session starts."""
    env = core.PROCS.env(pid)
    if not env:
        return False
    job, sid = session.get("job_dir"), session.get("id")
    if job:
        return env.get("CLAUDE_JOB_DIR") == job
    return bool(sid) and session.get("kind") != "background" and env.get("CLAUDE_CODE_SESSION_ID") == sid


def leftovers(session: dict) -> list:
    """Every process that carries the session's marks in its environment (_carries), this process and the
    ones above it left out. That is more than the session's own: a mark is inherited by whatever was ever
    started from the session's tools, so this list is what reap looks at, not what it ends."""
    if not session.get("job_dir") and (not session.get("id") or session.get("kind") == "background"):
        return []
    mine = _lineage()
    return sorted(pid for pid in core.PROCS.all() if pid not in mine and _carries(session, pid))


def process_alive(session: dict):
    """Whether the process on record for a session is alive, read from /proc alone: True, False, or None
    when no process is on record. A process ID that another process got in the meantime does not count: the
    start time recorded with it (`pid_start`, taken at the session's SessionStart) has to be the same."""
    pid = session.get("pid")
    if not pid:
        return None
    if session.get("pid_start") is not None:
        return _same(pid, session["pid_start"])
    return core.pid_alive(pid)


def left_behind(session: dict) -> list:
    """What a session that is gone left running, for whoever holds its position next: every process that
    still carries the session's marks (leftovers), as {"pid", "start", "comm", "cmd"}. Nothing is ended
    here, and nothing is by any caller: this is told to the session that takes over, which tells the user."""
    out = []
    for pid in leftovers(session):
        st = core.PROCS.stat(pid)
        if st and core.pid_alive(pid):
            cmd = " ".join(core.PROCS.cmdline(pid).split())
            if len(cmd) > 160:                   # the shell Claude Code wraps a command in: its end says what runs
                cmd = cmd[:60] + " [...] " + cmd[-90:]
            out.append({"pid": pid, "start": st.get("start"), "comm": st.get("comm") or "?", "cmd": cmd})
    return out


def _lineage() -> set:
    """This process and the ones above it."""
    mine, cur = set(), os.getpid()
    for _ in range(64):
        mine.add(cur)
        st = core.PROCS.stat(cur)
        if not st or st["ppid"] <= 1:
            break
        cur = st["ppid"]
    return mine


def _same(pid, start) -> bool:
    """Whether the process with this ID is alive and is the one that started at `start`, not a later one
    that got its process ID."""
    st = core.PROCS.stat(pid)
    return bool(st) and st.get("start") == start and core.pid_alive(pid)


def snapshot(session: dict) -> dict:
    """{process ID: start time} of what is part of the session right now: the processes below the session's
    own process that carry the session's marks. Taken before a session is stopped; reap ends nothing that is
    not in it. This process and the ones above it are left out."""
    try:
        top = int(session.get("pid"))
    except (TypeError, ValueError):
        return {}
    below, start = {}, {}
    for pid in core.PROCS.all():
        st = core.PROCS.stat(pid)
        if st:
            below.setdefault(st["ppid"], []).append(pid)
            start[pid] = st.get("start")
    mine, found, todo = _lineage(), {}, [top]
    while todo:
        for pid in below.get(todo.pop(), []):
            if pid not in found:
                found[pid] = start[pid]
                todo.append(pid)
    return {pid: at for pid, at in found.items() if pid not in mine and _carries(session, pid)}


def reap(root, session: dict, before: dict) -> list:
    """End what is left of a session that was just closed, and only what was the session's own: the
    processes that were part of its process tree when the close began (`before`, from snapshot), are still
    alive after the stop, are the same processes, and still carry the session's marks. Returns the process
    IDs that were ended.

    `claude stop` ends the session's process, its MCP servers and, with the setting a position session is
    started with, the background shell commands it started (measured, docs/design.md 9.4). This is for what
    of that is still there afterwards. The session's own process is given a moment to leave first, because
    its SessionEnd hook runs before it does, and so is what Claude Code is still ending itself. What remains
    gets SIGTERM, and SIGKILL when it is still there after REAP_WAIT_SECONDS.

    Nothing else is signalled, whatever it carries. A process that carries the session's marks and was not
    part of that tree detached itself before the close: a server the session started for the position that
    works next, a daemon some command started on demand and that serves others by now, a Claude Code daemon
    born from a `claude` command. Such a process is left running and journaled once (`left-running`), with
    its process ID and command name, so that it is on record."""
    deadline = time.time() + STOP_WAIT_SECONDS
    main = session.get("pid")
    while main not in _lineage() and core.pid_alive(main) and time.time() < deadline:
        time.sleep(0.1)                          # (a session that closes itself is not waited for)

    def there():
        return [pid for pid, at in before.items() if _same(pid, at) and _carries(session, pid)]
    pids, deadline = there(), time.time() + REAP_GRACE_SECONDS
    while pids and time.time() < deadline:
        time.sleep(0.2)
        pids = there()
    what = sorted({(core.PROCS.stat(pid) or {}).get("comm") or "?" for pid in pids})
    for pid in pids:
        core.PROCS.kill(pid, signal.SIGTERM)
    deadline = time.time() + REAP_WAIT_SECONDS
    while pids and time.time() < deadline and any(core.pid_alive(pid) for pid in pids):
        time.sleep(0.1)
    for pid in pids:
        if _same(pid, before[pid]) and _carries(session, pid):     # still the same process, and this session's
            core.PROCS.kill(pid, signal.SIGKILL)
    sid, position = session.get("id"), session.get("position")
    if before:
        # `own` is what was the session's when the close began, `stopped` what the stop itself ended, and
        # `processes` what was still there and was ended here
        registry.journal(root, "reaped", session=sid, position=position, own=len(before),
                         stopped=len(before) - len(pids), processes=len(pids), what=what[:10])
    known = [tuple(x) for x in (registry.get(root, sid) or {}).get("left_running") or []] if sid else []
    left = []
    for pid in leftovers(session):
        st = core.PROCS.stat(pid) or {}
        if pid in before or (pid, st.get("start")) in known:
            continue                             # the session's own, dealt with above; or said at an earlier close
        left.append({"pid": pid, "comm": st.get("comm") or "?", "start": st.get("start")})
    if left:
        registry.journal(root, "left-running", session=sid, position=position,
                         processes=[{"pid": x["pid"], "comm": x["comm"]} for x in left[:20]])
        registry.set_fields(root, sid, left_running=(known + [(x["pid"], x["start"]) for x in left])[-50:])
    return pids


def close(root, session: dict, reap_left=False):
    """Close the session process; the conversation remains. Returns (whether a close ran, detail). With
    reap_left, for a session that is closed and not merely restarted, what was part of the session's process
    tree and is still there after the stop is ended as well (reap). What that tree is, is read before the
    stop."""
    before = snapshot(session) if reap_left else None
    ok, detail = _stop(session)
    if ok and reap_left:
        reap(root, session, before)
    return ok, detail


def _stop(session: dict):
    launcher, handle = session.get("launcher"), session.get("handle")
    if launcher == "claude-bg":
        if not handle:
            handle = (agents(True).get(session["id"]) or {}).get("id")
        if not handle:
            return False, "cannot find the short ID of the background session"
        rc, out, err = core.run_cmd([core.tool("claude"), "stop", handle], timeout=60, env=core.clean_env())
    elif launcher == "orca-tab":
        if not handle:
            return False, "no Orca terminal handle on record"
        rc, out, err = core.run_cmd([core.tool("orca"), "terminal", "close", "--terminal", handle], timeout=60,
                                    env=core.clean_env())
    elif launcher == "tmux":
        if not handle:
            return False, "no tmux target on record"
        sub = "kill-window" if handle.startswith("@") else "kill-session"
        rc, out, err = core.run_cmd([core.tool("tmux"), sub, "-t", handle], timeout=30, env=core.clean_env())
    else:
        return False, "a session the user opened is not closed by scripts"
    return rc == 0, (out + err).strip()


def terminal_is_own(session: dict):
    """Whether the Orca terminal on record for a session the user opened is still that session's own, checked
    right before anything is sent to it. Returns (ok, why not).

    The handle was taken at the session's SessionStart, where core.own_orca_terminal proved it. Since then
    the session may have ended, moved to the background, or left the terminal to another program. So the
    process on record has to be alive, be `claude`, sit on the same terminal and still carry the handle,
    and not be a background session; and Orca has to list the terminal as connected, with a Claude agent
    in it (`orca terminal show`, read-only)."""
    handle, pid = session.get("orca_handle"), session.get("pid")
    if not handle or not pid:
        return False, "no terminal of its own on record"
    st, env = core.PROCS.stat(pid), core.PROCS.env(pid)
    if not st or not core.pid_alive(pid):
        return False, "its process is gone"
    if st["comm"] != "claude" or st["tty"] != session.get("orca_tty") or env is None \
            or env.get("ORCA_TERMINAL_HANDLE") != handle or env.get("CLAUDE_JOB_DIR"):
        return False, "the process on record is no longer that session in that terminal"
    rc, out, _ = core.run_cmd([core.tool("orca"), "terminal", "show", "--terminal", handle, "--json"], timeout=30)
    try:
        term = (json.loads(out).get("result") or {}).get("terminal") or {} if rc == 0 else {}
    except (ValueError, AttributeError):
        term = {}
    if term.get("handle") != handle or not term.get("connected") or term.get("orphaned"):
        return False, "Orca does not list the terminal as connected"
    if term.get("agentIdentity") != "claude":
        return False, "Orca does not see a Claude session in the terminal"
    return True, None


def wake(root, pos, session: dict, text: str):
    """Wake an idle session that has no mail waiter. Returns (ok, new handle or None).

    A session in a tab that the orca-tab launcher created gets `orca orchestration send`, which is how Orca
    wants agents to message each other. The handle is the one `orca terminal create` returned to that
    launcher. Background and tmux sessions are stopped and then resumed with the text as the prompt. The
    resume waits until Claude Code no longer lists the stopped session with a process; while it does,
    nothing is resumed.

    The assistant (docs/design.md 3.3):

      - as a background session it is woken the same way, by a stop and a resume without flags. It is marked
        `waking` before the stop, so that `asterism assistant start`, whose `claude attach` returns at the
        stop, knows to wait and attach again instead of taking it for the user leaving. A session that is
        handing the position over is left alone.
      - as a session the user opened in an Orca terminal it gets `orca orchestration send` to that terminal,
        but only with a handle that is certainly its own: proved at its SessionStart, never taken from a
        background session's environment, and checked again here (terminal_is_own).
      - in any other terminal it is not woken by a script. Its mail waits for its waiter or the next prompt.
    """
    launcher, handle, sid = session.get("launcher"), session.get("handle") or "", session["id"]
    own = pos.name == core.ASSISTANT
    if own and (session.get("handover") or launcher not in ("claude-bg", "current")):
        return False, None
    if own and launcher == "current":
        ok, why = terminal_is_own(session)
        if not ok:
            if session.get("orca_handle"):       # it stopped being true: never try that handle again
                registry.set_fields(root, sid, orca_handle=None, orca_tty=None)
                registry.journal(root, "terminal-dropped", session=sid, why=why)
            return False, None
        launcher, handle = "orca-tab", session["orca_handle"]
    if launcher == "orca-tab":
        if not handle:
            return False, None
        rc, _, _ = core.run_cmd([core.tool("orca"), "orchestration", "send", "--to", handle,
                                 "--subject", "Asterism mail", "--body", text], timeout=60)
        if rc != 0:
            issue.record(root, "launcher:%s" % launcher, "wake-failed", exit_code=rc)
        return rc == 0, None
    if launcher in ("claude-bg", "tmux"):
        if held(root, pos.name):
            return False, None                   # a resume would not be tried now: leave the session running
        # The reason for the stop is on record before the stop, so that the SessionEnd it causes does not
        # replace it with Claude Code's own `other` (hooks.session_end).
        registry.set_fields(root, sid, stopping=WOKEN, **({"waking": core.now_ts()} if own else {}))
        ok, alive = False, True
        try:
            stopped, _ = close(root, session)
            if not stopped and core.pid_alive(session.get("pid")):
                return False, None               # still running: a resume now would make Claude Code start a copy
            if own:                              # it was stopped: whoever is attached is carried over
                registry.change(root, sid, lambda s: s.update(wakes=int(s.get("wakes") or 0) + 1))
            res = resume(root, pos, session, text, settle=STOP_WAIT_SECONDS)
            if res.get("cause") == STILL_RUNNING:
                return False, None               # it did not stop: it stays live, and the next pass tries again
            alive = False
            if not res["ok"]:
                registry.closed(root, sid, "%s, and the resume failed" % WOKEN)
            ok = res["ok"]
            return ok, None                      # resume() has recorded the handle where it belongs
        finally:
            if not ok:                           # on success its SessionStart clears the marks
                gone = {} if alive else {"closed_reason": "%s, and the resume failed" % WOKEN}
                registry.set_fields(root, sid, stopping=None, **dict(gone, **({"waking": None} if own else {})))
    return False, None


def schedule_close(root, sid: str, close_id=None, delay=None) -> None:
    """Close the session after the hook has returned: a small process detached from this process group
    does it. close_id is what registry.mark_closing returned: the close stops the session only if it is
    still waiting for this very close by then."""
    if delay is None:
        delay = core.load_config(root).get("close_delay_seconds", 2.0)
    if os.environ.get("ASTERISM_SYNC_CLOSE") == "1":   # for tests: run synchronously
        do_close(root, sid, expect=close_id)
        return
    env = core.clean_env()                       # not part of the session it closes (reap)
    env["ASTERISM_ROOT"] = str(root)
    env["PYTHONPATH"] = str(core.PACKAGE_ROOT / "lib")
    argv = [sys.executable, "-m", "asterism", "session", "close", sid, "--delay", str(delay)]
    subprocess.Popen(argv + (["--expect", close_id] if close_id else []), env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def do_close(root, sid: str, delay=0.0, expect=None, deliver=None):
    """Close a session. Returns (whether the close ran, detail).

    With expect, this is the close that was scheduled when the session's task ended. It rechecks under the
    registry lock that the session is still `closing` for this very close and stops nothing otherwise: a
    session that was taken up again in the meantime (a prompt reached it) stays as it is. Whatever came of
    it, a delivery pass follows, so that mail which arrived while the session was closing reaches a session
    at once: this one resumed, another one, or a new one.

    Mail the session had claimed and never acknowledged goes back into the queue, so nothing stays delivered
    to a session that was closed."""
    if delay:
        time.sleep(float(delay))
    deliver = expect is not None if deliver is None else deliver
    if expect is not None:
        session = registry.still_closing(root, sid, expect)
    else:
        session = registry.get(root, sid)
        if session and session.get("state") in ("starting", "live"):
            # A close somebody runs by hand goes the same way as a scheduled one. The session is `closing`
            # while it is stopped, so nothing resumes it in between, and the reason is on record before
            # Claude Code's SessionEnd reports the end of the process (which says `other`).
            session = registry.mark_closing(root, sid, "closed by script") or session
    if not session:
        now = registry.get(root, sid)
        if expect is None or now is None:
            return False, "No such session in the registry: %s" % sid
        detail = "not closed: the session is %s, no longer waiting for this close" % now.get("state")
        registry.journal(root, "close-skipped", session=sid, position=now.get("position"), state=now.get("state"))
        if deliver:
            _deliver_after_close(root)
        return False, detail
    ok, detail = close(root, session, reap_left=True)
    state = session.get("state")
    if ok or not core.pid_alive(session.get("pid")):
        registry.closed(root, sid, "closed by script")
        mailbox.release(root, session["position"], sid)
        forget_run_files(root, sid)
    elif state in ("closed", "closing"):
        # The close did not happen and the process is still there. The registry must not call it closed.
        registry.set_fields(root, sid, state="live", activity="idle", closed_reason=None, close_id=None,
                            closing_ts=None)
    registry.journal(root, "close", session=sid, position=session.get("position"), ok=ok, detail=detail[:200])
    if deliver:
        _deliver_after_close(root)
    return ok, detail


def _deliver_after_close(root) -> None:
    from . import courier                        # courier imports this module
    try:
        courier.route_all(root)
    except core.AsterismError as e:
        registry.journal(root, "deliver-error", error=str(e)[:200])


def close_overdue(root, session: dict) -> bool:
    """A session that has been `closing` for longer than its close can take: the process that was to close it
    is gone. Do the close now. Returns whether this session was overdue."""
    cfg = core.load_config(root)
    age = core.now_ts() - float(session.get("closing_ts") or 0)
    if age < float(cfg.get("close_delay_seconds") or 0) + CLOSE_GRACE_SECONDS:
        return False
    do_close(root, session["id"], expect=session.get("close_id"), deliver=False)
    return True


def position_of(root, session: dict):
    return table_mod.load(root).get(session["position"])
