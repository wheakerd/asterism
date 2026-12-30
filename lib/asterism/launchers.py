"""Launchers: spawn, resume, close and wake sessions. Three pluggable kinds:

  claude-bg  `claude --bg`: a background session hosted by Claude Code's supervisor
  orca-tab   `orca terminal create`: an interactive session in a new Orca tab
  tmux       a new tmux window

`current` is a session the user opened (the assistant). Scripts neither spawn nor close it.
Nothing in this module types keystrokes into a terminal.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time

from . import core, issue, registry, table as table_mod

NAMES = ("claude-bg", "orca-tab", "tmux")


def choose(root, pos, cfg=None, env=None) -> str:
    """Choose the launcher for a position. The Launcher column of the position table comes first, then the
    config; with auto it depends on whether we are inside Orca."""
    env = os.environ if env is None else env
    cfg = cfg or core.load_config(root)
    name = pos.launcher if pos.launcher in NAMES else cfg.get("launcher", "auto")
    if name in NAMES:
        return name
    in_orca = bool(env.get("ORCA_TERMINAL_HANDLE") or env.get("ORCA_WORKTREE_ID"))
    return "orca-tab" if in_orca else "claude-bg"


def build_settings(root, position: str, sid: str):
    """Merge the project's claude-settings.json and the position identity into one file for --settings."""
    base = core.read_json(core.state(root) / "claude-settings.json", {}) or {}
    env = dict(base.get("env") or {})
    env.update({"ASTERISM_ROOT": str(root), "ASTERISM_POSITION": position, "ASTERISM_SESSION": sid})
    merged = dict(base)
    merged["env"] = env
    path = core.run_dir(root) / ("settings-%s.json" % sid)
    core.write_json(path, merged)
    return path


def session_name(position: str, sid: str) -> str:
    return "%s-%s" % (position, sid[:8])


def claude_argv(root, pos, sid: str, prompt: str, resume=False, cfg=None):
    """The claude command line, without --bg."""
    cfg = cfg or core.load_config(root)
    argv = [core.tool("claude")]
    if resume:
        argv += ["--resume", sid]
    else:
        argv += ["--session-id", sid, "--name", session_name(pos.name, sid)]
        if pos.model:
            argv += ["--model", pos.model]
    argv += ["--plugin-dir", str(core.PACKAGE_ROOT), "--settings", str(build_settings(root, pos.name, sid))]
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


def start(root, pos, sid: str, prompt: str, launcher: str, resume=False):
    """Spawn or resume a session. Returns (ok, handle, detail). A failure is recorded as a problem in
    Asterism itself (component and exit code only), so that the user can report it."""
    ok, handle, detail, rc = _start(root, pos, sid, prompt, launcher, resume)
    if not ok and rc is not None:
        issue.record(root, "launcher:%s" % launcher, "resume-failed" if resume else "spawn-failed", exit_code=rc)
    return ok, handle, detail


def _start(root, pos, sid: str, prompt: str, launcher: str, resume: bool):
    """Returns (ok, handle, detail, exit code of the external command or None when none was run)."""
    base = claude_argv(root, pos, sid, prompt, resume=resume)
    if launcher == "claude-bg":
        argv = [base[0], "--bg"] + base[1:]
        rc, out, err = core.run_cmd(argv, cwd=root, timeout=120)
        m = re.search(r"backgrounded\s*\S?\s*([0-9a-f]{6,})", out)
        return rc == 0, (m.group(1) if m else None), (out + err).strip(), rc
    if launcher == "orca-tab":
        argv = [core.tool("orca"), "terminal", "create", "--worktree", "path:%s" % root,
                "--title", session_name(pos.name, sid), "--command", shlex.join(base), "--json"]
        rc, out, err = core.run_cmd(argv, cwd=root, timeout=120)
        handle = None
        try:
            handle = _find_handle(json.loads(out))
        except ValueError:
            pass
        return rc == 0 and bool(handle), handle, (out + err).strip(), rc
    if launcher == "tmux":
        cmd = shlex.join(base)
        if os.environ.get("TMUX"):
            argv = [core.tool("tmux"), "new-window", "-d", "-P", "-F", "#{window_id}",
                    "-n", session_name(pos.name, sid), "-c", str(root), cmd]
        else:
            argv = [core.tool("tmux"), "new-session", "-d", "-P", "-F", "#{session_name}",
                    "-s", "asterism-" + sid[:8], "-c", str(root), cmd]
        rc, out, err = core.run_cmd(argv, cwd=root, timeout=60)
        return rc == 0, (out.strip() or None), (out + err).strip(), rc
    return False, None, "This launcher cannot be started by a script: %s" % launcher, None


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

    A session in an Orca terminal gets `orca orchestration send`, which is how Orca wants agents to message
    each other. Background and tmux sessions are stopped and then resumed with the text as the prompt.
    """
    launcher, handle = session.get("launcher"), session.get("handle") or ""
    if launcher == "orca-tab" or (launcher == "current" and handle.startswith("term_")):
        rc, _, _ = core.run_cmd([core.tool("orca"), "orchestration", "send", "--to", handle,
                                 "--subject", "Asterism mail", "--body", text], timeout=60)
        if rc != 0:
            issue.record(root, "launcher:%s" % launcher, "wake-failed", exit_code=rc)
        return rc == 0, None
    if launcher in ("claude-bg", "tmux"):
        close(root, session)
        ok, new_handle, _ = start(root, pos, session["id"], text, launcher, resume=True)
        return ok, new_handle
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
    if session.get("state") not in ("retired", "closed"):
        registry.set_fields(root, sid, state="closed", activity="idle", closed_reason="closed by script")
    registry.journal(root, "close", session=sid, position=session.get("position"), ok=ok, detail=detail[:200])
    return ok, detail


def position_of(root, session: dict):
    return table_mod.load(root).get(session["position"])
