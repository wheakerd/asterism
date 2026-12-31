"""Launchers: spawn, resume, close and wake sessions. Three pluggable kinds:

  claude-bg  `claude --bg`: a background session hosted by Claude Code's supervisor
  orca-tab   `orca terminal create`: an interactive session in a new Orca tab
  tmux       a new tmux window

`current` is a session the user opened (the assistant). Scripts neither spawn, close nor wake it.
Nothing in this module types keystrokes into a terminal.

What Claude Code 2.1.352 was measured to do, and what this module does about it (docs/design.md 4.2, 9):

  - `claude --bg` ignores `--session-id` and assigns the session ID itself. A background session is therefore
    spawned under a spawn token. The token travels in the `env` block of its settings file, and the session
    is re-keyed to its real ID as soon as that is known: from `claude agents --json` right after the spawn,
    or by its own SessionStart hook, whichever comes first.
  - `claude --bg --resume <id>` with any flag starts a copy under a new ID. A background session is resumed
    without flags, which continues it with the options it saved at its first start.
  - A background session's processes take their environment from Claude Code's background daemon. Nothing
    here trusts an Orca marker found in such an environment.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid

from . import core, issue, mailbox, registry, table as table_mod

NAMES = ("claude-bg", "orca-tab", "tmux")
RETRY_CAP_SECONDS = 3600          # the wait between two tries never grows beyond this
NEVER_STARTED_SECONDS = 120       # how long a spawned session may take to show up

# Why a start failed. The first three are conditions of the environment: somebody has to act, and they are
# not problems in Asterism itself, so no report is recorded for them (docs/design.md 3.7).
ENVIRONMENT = ("workspace-not-trusted", "orca-workspace-unknown", "command-not-found")
CAUSES = ENVIRONMENT + ("never-started", "other")
_SAID = {
    "workspace-not-trusted": "Claude Code refuses to start a background session in a workspace that was never trusted",
    "orca-workspace-unknown": "Orca does not know the project as a workspace",
    "command-not-found": "the launcher's command was not found",
    "never-started": "the launcher reported success, and no session showed up",
    "other": "the launcher's command failed",
}


def choose(root, pos, cfg=None, env=None) -> str:
    """Choose the launcher for a position. The Launcher column of the position table comes first, then the
    config; with auto it depends on whether we are inside Orca. A background session is never inside Orca,
    whatever Orca markers its environment inherited."""
    cfg = cfg or core.load_config(root)
    name = pos.launcher if pos.launcher in NAMES else cfg.get("launcher", "auto")
    if name in NAMES:
        return name
    return "orca-tab" if core.in_orca(env) else "claude-bg"


def settings_path(root, token: str):
    return core.run_dir(root) / ("settings-%s.json" % token)


def build_settings(root, position: str, token: str):
    """Merge the project's claude-settings.json and the session's identity into one file for --settings.

    Claude Code keeps this path among a background session's saved options and uses it again on every
    resume, so the identity in it has to stay true for the session's whole life. The project root, the
    position and the spawn token do. The session ID does not (a background session gets its own, and /clear
    changes it), so it is not in here; the registry maps the token to the session that runs it now.
    The file is rewritten at every start and resume: the identity stays, the project's settings are fresh."""
    base = core.read_json(core.state(root) / "claude-settings.json", {}) or {}
    env = dict(base.get("env") or {})
    env.update({"ASTERISM_ROOT": str(root), "ASTERISM_POSITION": position, "ASTERISM_SPAWN": token})
    merged = dict(base)
    merged["env"] = env
    path = settings_path(root, token)
    core.write_json(path, merged)
    return path


def session_name(position: str, token: str) -> str:
    return "%s-%s" % (position, token[:8])


def claude_argv(root, pos, token: str, prompt: str, background: bool, resume=None, cfg=None):
    """The claude command line. token is the spawn token; resume is the ID of the session to continue.

    An interactive session takes the token as its session ID (`--session-id`), which Claude Code accepts
    there. A background session gets no `--session-id`, because `--bg` ignores it, and no flag at all on
    resume, because any flag makes Claude Code start a copy under a new ID."""
    cfg = cfg or core.load_config(root)
    settings = build_settings(root, pos.name, token)
    argv = [core.tool("claude")] + (["--bg"] if background else [])
    if resume:
        argv += ["--resume", resume]
    else:
        if not background:
            argv += ["--session-id", token]
        argv += ["--name", session_name(pos.name, token)]
        if pos.model:
            argv += ["--model", pos.model]
    if not (resume and background):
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


def _run(root, pos, token: str, prompt: str, launcher: str, resume=None) -> dict:
    """Run the launcher's command. Returns {"ok", "handle", "detail", "rc", "copy"}: rc is the exit code of
    the external command (None when none was run), copy the short ID of a copy Claude Code said it started."""
    if launcher not in NAMES:
        return {"ok": False, "handle": None, "rc": None, "copy": None,
                "detail": "This launcher cannot be started by a script: %s" % launcher}
    if launcher == "claude-bg":
        rc, out, err = core.run_cmd(claude_argv(root, pos, token, prompt, True, resume), cwd=root, timeout=120)
        said = out + err
        short = re.search(r"backgrounded\s*\S?\s*([0-9a-f]{6,})", said)
        copy = re.search(r"started a copy as\s+([0-9a-f]{6,})", said)
        return {"ok": rc == 0, "handle": short.group(1) if short else None, "detail": said.strip(), "rc": rc,
                "copy": copy.group(1) if copy and rc == 0 else None}
    base = claude_argv(root, pos, token, prompt, False, resume)
    if launcher == "orca-tab":
        argv = [core.tool("orca"), "terminal", "create", "--worktree", "path:%s" % root,
                "--title", session_name(pos.name, token), "--command", shlex.join(base), "--json"]
        rc, out, err = core.run_cmd(argv, cwd=root, timeout=120)
        handle = None
        try:
            handle = _find_handle(json.loads(out))
        except ValueError:
            pass
        return {"ok": rc == 0 and bool(handle), "handle": handle, "detail": (out + err).strip(), "rc": rc,
                "copy": None}
    cmd = shlex.join(base)                       # tmux
    if os.environ.get("TMUX"):
        argv = [core.tool("tmux"), "new-window", "-d", "-P", "-F", "#{window_id}",
                "-n", session_name(pos.name, token), "-c", str(root), cmd]
    else:
        argv = [core.tool("tmux"), "new-session", "-d", "-P", "-F", "#{session_name}",
                "-s", "asterism-" + token[:8], "-c", str(root), cmd]
    rc, out, err = core.run_cmd(argv, cwd=root, timeout=60)
    return {"ok": rc == 0, "handle": out.strip() or None, "detail": (out + err).strip(), "rc": rc, "copy": None}


# ---- failed starts: whose problem it is, who is told, and how often it is tried again ----

def classify(launcher: str, rc, detail: str) -> str:
    """Why a launcher's command failed, as one of CAUSES."""
    if rc == 127:
        return "command-not-found"
    if launcher == "claude-bg" and "Workspace not trusted" in (detail or ""):
        return "workspace-not-trusted"
    if launcher == "orca-tab" and "selector_not_found" in (detail or ""):
        return "orca-workspace-unknown"
    return "other"


def advice(root, position: str, launcher: str, cause: str) -> str:
    """What whoever has to act can do about a failed start."""
    retry = "Then run `asterism session retry %s`." % position
    root = shlex.quote(str(root))
    if cause == "workspace-not-trusted":
        return ("Run `claude` in %s once, accept the trust prompt and exit. %s `asterism doctor` checks this "
                "beforehand." % (root, retry))
    if cause == "orca-workspace-unknown":
        return ("The orca-tab launcher opens the tab with `--worktree path:%s`, and Orca accepts that only for a "
                "project it knows as a workspace. Add the project to Orca as a workspace, or choose another "
                "launcher for the position (claude-bg or tmux, in the Launcher column of the position table or "
                "as `launcher` in .asterism/config.json). %s" % (root, retry))
    if cause == "command-not-found":
        return "`asterism doctor` says which command is missing and how to get it. %s" % retry
    if cause == "never-started":
        return ("Look at what the launcher opened (`claude agents`, the Orca tab, the tmux window). An "
                "interactive session in a workspace that was never trusted waits at the trust prompt. %s" % retry)
    return ("It was recorded as a problem in Asterism itself (`asterism issue list`). When the cause is fixed, "
            "run `asterism session retry %s`." % position)


def held(root, position: str):
    """Why the courier may not start a session of this position right now, or None when it may."""
    h = registry.hold(root, position)
    if not h:
        return None
    said = _SAID.get(h.get("cause"), _SAID["other"])
    if h.get("stopped"):
        return ("%d starts of a %s session failed in a row (%s), so the courier has stopped trying. When the "
                "cause is fixed, run `asterism session retry %s`." % (h.get("failures") or 0, position, said, position))
    left = float(h.get("next_ts") or 0) - core.now_ts()
    if left > 0:
        return ("the last start of a %s session failed (%s); the courier tries again in %d seconds, or at once "
                "after `asterism session retry %s`." % (position, said, int(left) + 1, position))
    return None


def note_failure(root, position: str, launcher: str, cause: str, resume=False, exit_code=None, detail="") -> dict:
    """Count a failed start of a position, set the wait before the next try, and tell the assistant when
    somebody has to act: at once for a condition of the environment, otherwise when the courier stops trying.
    Returns the hold."""
    cfg = core.load_config(root)
    n = int((registry.hold(root, position) or {}).get("failures") or 0) + 1
    stopped = n >= max(1, int(cfg["spawn_max_attempts"]))
    wait = min(float(cfg["spawn_retry_seconds"]) * 2 ** (n - 1), RETRY_CAP_SECONDS)
    hold = registry.hold_failed(root, position, cause=cause, launcher=launcher, resume=bool(resume),
                                exit_code=exit_code, stopped=stopped,
                                next_ts=None if stopped else core.now_ts() + wait)
    registry.journal(root, "start-failed", position=position, launcher=launcher, resume=bool(resume), cause=cause,
                     exit_code=exit_code, failures=hold["failures"], stopped=stopped, detail=(detail or "")[:200])
    if not hold.get("notified") and (cause in ENVIRONMENT or stopped) and position != core.ASSISTANT:
        left = max(0, int(cfg["spawn_max_attempts"]) - hold["failures"])
        body = ("A session of position %s could not be %s with the %s launcher: %s.\n\n%s\n\n%s Mail for the "
                "position waits in its mailbox meanwhile."
                % (position, "resumed" if resume else "started", launcher, _SAID.get(cause, _SAID["other"]),
                   advice(root, position, launcher, cause),
                   "The courier has stopped trying." if stopped else
                   "The courier tries %d more time(s), with a growing wait in between, and then stops." % left))
        if resume:
            body += (" If one session keeps failing to resume, retire it with `asterism hr retire <session ID>`; "
                     "the next task then gets a new session.")
        try:
            mailbox.send(root, core.HR, None, core.ASSISTANT, "Sessions of %s cannot be started" % position, body,
                         type="notice")
            hold = registry.hold_update(root, position, notified=True) or hold
        except core.AsterismError:
            pass
    return hold


def _failed(root, pos, launcher: str, resume: bool, run: dict) -> dict:
    cause = classify(launcher, run["rc"], run["detail"])
    if run["rc"] is not None:
        if cause == "other":                     # an environment condition is not a problem in Asterism itself
            issue.record(root, "launcher:%s" % launcher, "resume-failed" if resume else "spawn-failed",
                         exit_code=run["rc"])
        note_failure(root, pos.name, launcher, cause, resume=resume, exit_code=run["rc"], detail=run["detail"])
    return {"ok": False, "session": None, "launcher": launcher, "handle": None, "detail": run["detail"],
            "cause": cause, "advice": advice(root, pos.name, launcher, cause) if run["rc"] is not None else None}


def explain(res: dict) -> str:
    """A failed start as one text for a person: what the launcher said, and what to do."""
    said = _SAID.get(res.get("cause"), _SAID["other"])
    return "%s. %s%s" % (said[0].upper() + said[1:], res.get("advice") or "",
                         "\nThe launcher said: %s" % res["detail"][:400] if res.get("detail") else "")


# ---- spawn and resume -----------------------------------------------------

def agents(all_sessions=False) -> dict:
    """The result of `claude agents --json`, keyed by full session ID. It is the official interface for
    whether a process is alive and whether it is busy."""
    argv = [core.tool("claude"), "agents", "--json"] + (["--all"] if all_sessions else [])
    rc, out, _ = core.run_cmd(argv, timeout=60)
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


def spawn(root, pos, prompt: str, launcher=None, activity="busy", cfg=None) -> dict:
    """Spawn a new session of a position. Returns {"ok", "session", "launcher", "handle", "detail", "cause",
    "advice"}. "session" is the session's key in the registry: its real ID when that is known already,
    otherwise its spawn token, which adopt() replaces later; registry.claim_mail takes either.

    A spawn that fails leaves no registry entry. A failure is counted against the position (note_failure);
    only one that is not explained by the environment is recorded as a problem in Asterism itself. The count
    is not reset here: a launcher that reports success has not shown that a session starts. The SessionStart
    of a session scripts started resets it, and so does `asterism session retry`."""
    cfg = cfg or core.load_config(root)
    launcher = launcher or choose(root, pos, cfg)
    if launcher not in NAMES:
        return _failed(root, pos, launcher, False, _run(root, pos, "", prompt, launcher))
    token = str(uuid.uuid4())
    registry.register(root, token, pos.name, state="starting", activity=activity, launcher=launcher,
                      pending=True, spawn=token, settings=str(settings_path(root, token)))
    run = _run(root, pos, token, prompt, launcher)
    if not run["ok"]:
        registry.remove(root, token)
        return _failed(root, pos, launcher, False, run)
    if run["handle"]:
        registry.set_fields(root, token, handle=run["handle"])
    if launcher == "claude-bg":                  # its real ID, if Claude Code lists the session already
        row = locate(agents().values(), run["handle"], session_name(pos.name, token))
        if row:
            registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                           handle=row.get("id") or run["handle"])
    cur = registry.current(root, token) or {}
    return {"ok": True, "session": cur.get("id") or token, "launcher": launcher,
            "handle": cur.get("handle") or run["handle"], "detail": run["detail"], "cause": None, "advice": None}


def resume(root, pos, session: dict, prompt: str) -> dict:
    """Resume a session whose process is gone. Returns what spawn returns.

    The session is `starting` while this runs. Should Claude Code continue it as a copy under a new ID all
    the same, the copy takes the session's place (registry.adopt) instead of being a stranger."""
    sid, launcher = session["id"], session.get("launcher")
    if launcher not in NAMES:
        return _failed(root, pos, launcher, True, _run(root, pos, "", prompt, launcher))
    token = session.get("spawn") or sid
    before = session.get("state") if session.get("state") in ("live", "closed", "retired") else "closed"
    if before != "retired":
        registry.set_fields(root, sid, state="starting", activity="busy")
    run = _run(root, pos, token, prompt, launcher, resume=sid)
    if not run["ok"]:
        registry.set_fields(root, sid, state=before, activity="idle")
        return _failed(root, pos, launcher, True, run)
    if run["copy"]:
        registry.journal(root, "resume-copied", session=sid, position=pos.name, copy=run["copy"])
        row = locate(agents().values(), run["copy"])
        if row:                                  # otherwise the copy's own SessionStart takes the place
            registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background", handle=run["copy"],
                           reason="continued as a copy that Claude Code started on resume")
    elif run["handle"]:
        registry.set_fields(root, sid, handle=run["handle"])
    cur = registry.current(root, sid) or {}
    return {"ok": True, "session": cur.get("id") or sid, "launcher": launcher,
            "handle": cur.get("handle") or run["handle"], "detail": run["detail"], "cause": None, "advice": None}


def abandon(root, session: dict) -> int:
    """A spawn whose session never showed up: close what the launcher opened, put its mail back in the queue,
    forget the entry (it was never a session, so there is nothing to resume) and count the failure. Returns
    how many pieces of mail went back."""
    sid, position, launcher = session["id"], session["position"], session.get("launcher")
    close(root, session)
    n = 0
    for m in mailbox.listing(root, position, "cur"):
        if m.get("claimed_by") == sid:
            mailbox.requeue(root, m)
            n += 1
    for m in mailbox.listing(root, position, "new"):
        if (m.get("to") or {}).get("session") == sid:
            mailbox.assign(root, m, None)
    registry.remove(root, sid)
    registry.journal(root, "abandon", session=sid, position=position, launcher=launcher, requeued=n)
    issue.record(root, "launcher:%s" % launcher, "session-never-started")
    note_failure(root, position, launcher, "never-started")
    return n


# ---- close and wake -------------------------------------------------------

def close(root, session: dict):
    """Close the session process; the conversation remains. Returns (whether a close ran, detail)."""
    launcher, handle = session.get("launcher"), session.get("handle")
    if launcher == "claude-bg":
        if not handle:
            handle = (agents(True).get(session["id"]) or {}).get("id")
        if not handle:
            return False, "cannot find the short ID of the background session"
        rc, out, err = core.run_cmd([core.tool("claude"), "stop", handle], timeout=60)
    elif launcher == "orca-tab":
        if not handle:
            return False, "no Orca terminal handle on record"
        rc, out, err = core.run_cmd([core.tool("orca"), "terminal", "close", "--terminal", handle], timeout=60)
    elif launcher == "tmux":
        if not handle:
            return False, "no tmux target on record"
        sub = "kill-window" if handle.startswith("@") else "kill-session"
        rc, out, err = core.run_cmd([core.tool("tmux"), sub, "-t", handle], timeout=30)
    else:
        return False, "a session the user opened is not closed by scripts"
    return rc == 0, (out + err).strip()


def wake(root, pos, session: dict, text: str):
    """Wake an idle session that has no mail waiter. Returns (ok, new handle or None).

    A session in a tab that the orca-tab launcher created gets `orca orchestration send`, which is how Orca
    wants agents to message each other. The handle is the one `orca terminal create` returned to that
    launcher; a handle from the environment is never used, and a session the user opened is never woken by
    a script. Background and tmux sessions are stopped and then resumed with the text as the prompt, except
    the assistant: it is the session the user talks to, also when `asterism assistant start` made it a
    background session, and it is never stopped under them.
    """
    launcher, handle = session.get("launcher"), session.get("handle") or ""
    if pos.name == core.ASSISTANT:
        return False, None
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
        stopped, _ = close(root, session)
        if not stopped and core.pid_alive(session.get("pid")):
            return False, None                   # still running: a resume now would make Claude Code start a copy
        res = resume(root, pos, session, text)
        if not res["ok"]:
            registry.set_fields(root, session["id"], state="closed", activity="idle",
                                closed_reason="stopped to be woken, and the resume failed")
        return res["ok"], None                   # resume() has recorded the handle where it belongs
    return False, None


def schedule_close(root, sid: str, delay=None) -> None:
    """Close the session after the hook has returned: a small process detached from this process group
    does it."""
    if delay is None:
        delay = core.load_config(root).get("close_delay_seconds", 2.0)
    if os.environ.get("ASTERISM_SYNC_CLOSE") == "1":   # for tests: run synchronously
        do_close(root, sid)
        return
    env = dict(os.environ)
    env["ASTERISM_ROOT"] = str(root)
    env["PYTHONPATH"] = str(core.PACKAGE_ROOT / "lib")
    subprocess.Popen([sys.executable, "-m", "asterism", "session", "close", sid, "--delay", str(delay)],
                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def do_close(root, sid: str, delay=0.0):
    if delay:
        time.sleep(float(delay))
    session = registry.get(root, sid)
    if not session:
        return False, "No such session in the registry: %s" % sid
    ok, detail = close(root, session)
    state = session.get("state")
    if ok or not core.pid_alive(session.get("pid")):
        if state not in ("retired", "closed"):
            registry.set_fields(root, sid, state="closed", activity="idle", closed_reason="closed by script")
    elif state == "closed":
        # The close did not happen and the process is still there. The registry must not call it closed.
        registry.set_fields(root, sid, state="live", activity="idle", closed_reason=None)
    registry.journal(root, "close", session=sid, position=session.get("position"), ok=ok, detail=detail[:200])
    return ok, detail


def position_of(root, session: dict):
    return table_mod.load(root).get(session["position"])
