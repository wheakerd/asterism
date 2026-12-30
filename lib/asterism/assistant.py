"""The assistant: background-session check, starting as a background session, and the handoff note.

Going to the background only uses Claude Code's official routes; nothing types keystrokes into a terminal
(the reasons are in docs/design.md 5.3).
"""
from __future__ import annotations

import os
import uuid

from . import core, launchers, registry, table as table_mod

BACKGROUND_HELP = """Official ways to turn the assistant session into a background session (pick one):
  1. Type /bg (same as /background) into this session's prompt. The session keeps running in the
     background; reattach later with `claude attach <short ID>`.
  2. Exit this session, then run `asterism assistant resume-bg <session ID>`
     (that is `claude --resume <session ID> --bg`).
  3. Next time, start with `asterism assistant start`: the assistant is a background session from the
     start, and you are attached to it automatically.
A session has no interface for running slash commands itself, so the first way needs the user to type it."""


def status(env=None) -> dict:
    """Whether the current session is a background session. Evidence: such a session has CLAUDE_JOB_DIR set."""
    env = os.environ if env is None else env
    job = env.get("CLAUDE_JOB_DIR")
    return {"session": env.get("CLAUDE_CODE_SESSION_ID"), "background": bool(job),
            "kind": "background" if job else "interactive", "job_dir": job,
            "in_orca": bool(env.get("ORCA_TERMINAL_HANDLE"))}


def status_checked(env=None) -> dict:
    """Like status, plus a cross-check against `claude agents --json`."""
    st = status(env)
    entry = launchers.agents().get(st["session"] or "")
    if entry:
        st["agents_kind"] = entry.get("kind")
        st["short_id"] = entry.get("id")
        st["background"] = st["background"] or entry.get("kind") == "background"
        st["kind"] = "background" if st["background"] else "interactive"
    return st


def _handoff_path(root, position):
    return core.state(root) / "handoff" / ("%s.md" % position)


def handoff_write(root, position, text: str, session=None):
    if not text.strip():
        raise core.AsterismError("The handoff note is empty.")
    header = "<!-- written %s, session %s -->\n" % (core.iso(), session or "-")
    core.atomic_write(_handoff_path(root, position), header + text.strip() + "\n")
    registry.journal(root, "handoff", position=position, session=session, chars=len(text))
    return _handoff_path(root, position)


def handoff_read(root, position):
    try:
        return _handoff_path(root, position).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def handoff_clear(root, position) -> bool:
    try:
        _handoff_path(root, position).unlink()
        return True
    except OSError:
        return False


def start(root, prompt=None, attach=True, runner=None):
    """Start the assistant as a background session and, optionally, attach to it.
    Returns (session ID, short ID, detail)."""
    pos = table_mod.load(root).get(core.ASSISTANT)
    sid = str(uuid.uuid4())
    registry.register(root, sid, core.ASSISTANT, state="starting", launcher="claude-bg")
    ok, handle, detail = launchers.start(root, pos, sid, prompt or "", "claude-bg")
    if not ok:
        registry.retire(root, sid, "spawn failed: %s" % detail[:200])
        raise core.AsterismError("Could not start the assistant as a background session: %s" % detail)
    registry.set_fields(root, sid, handle=handle)
    if attach and handle:
        (runner or os.execvp)(core.tool("claude"), [core.tool("claude"), "attach", handle])
    return sid, handle, detail


def resume_bg(sid: str, root=None):
    """After a session has exited, continue it in the background."""
    rc, out, err = core.run_cmd([core.tool("claude"), "--resume", sid, "--bg"], cwd=root, timeout=120)
    if rc != 0:
        raise core.AsterismError("Could not resume in the background: %s" % (out + err).strip())
    return (out + err).strip()
