"""The assistant: the session the user talks to.

The user never has to type `/bg` or `/clear` for it (docs/design.md 5):

  - `asterism assistant start` opens it as a background session from the start and stays in charge of the
    terminal: it runs `claude attach`, and when that returns because Asterism moved the position to another
    session or restarted the session, it attaches again by itself (start, watch).
  - At the context limit a background assistant hands the position over to a new background session with a
    fresh context (handover kind `limit`).
  - An assistant the user opened with plain `claude` keeps working as it is. `asterism assistant background`
    turns it into a background session (kind `convert`), and when its process ends while work is pending it
    goes on in the background by itself (kind `continue`).

Nothing here types keystrokes into a terminal, and nothing closes a terminal the user opened. What Claude
Code 2.1.352 was measured to do, and what this module relies on (docs/design.md 9):

  - `claude attach <short ID>` returns 0 however it ends: the user left (`←`, `Ctrl+Z`, `/exit`, a double
    `Ctrl+C`), or the session was stopped from outside, in which case it prints that the session has exited.
    So the exit code says nothing, and what happened is read from the registry and `claude agents --json`.
  - `claude attach` on a stopped session restarts it under its ID.
  - `claude --bg --resume <ID>` of a session that still runs starts a copy; with `--fork-session` that is
    what was asked for.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
import uuid

from . import core, issue, launchers, mailbox, registry, table as table_mod

KINDS = ("limit", "convert", "continue")
REASONS = {
    "limit": "handed over at the context limit",
    "convert": "became a background session at the user's request",
    "continue": "continued as a background session after its process ended",
}
GROWTH = 1.25                     # a session hands over only when its context has grown this much since its first turn
OVERDUE_SECONDS = 60              # how long a handover may be overdue before `hr sync` settles it
CARRY_WAIT_SECONDS = 10           # how long a prompt typed during a handover waits for `asterism assistant start`
STARTING_SECONDS = 20             # how long a session that is being resumed is waited for before it is attached to
MOVE_WAIT_SECONDS = 600           # how long the view opened for an assistant that moves to the background waits
                                  # for the move: the turn in which it was asked for has to end first


def status(env=None) -> dict:
    """Whether the current session is a background session. Evidence: such a session has CLAUDE_JOB_DIR set."""
    env = os.environ if env is None else env
    job = env.get("CLAUDE_JOB_DIR")
    return {"session": env.get("CLAUDE_CODE_SESSION_ID"), "background": bool(job),
            "kind": "background" if job else "interactive", "job_dir": job,
            "in_orca": core.in_orca(env)}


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


# ---- the handoff note -----------------------------------------------------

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


# ---- who holds the position -----------------------------------------------

def handing_over(session: dict) -> bool:
    """Whether the position is moving away from this session right now: the session that takes over has
    been started, and this one takes no prompt and no mail any more."""
    return (session.get("handover") or {}).get("stage") == "switching"


def _carry_path(root, sid):
    return core.run_dir(root) / ("carry-%s.json" % sid)


def carry_prompt(root, sid: str, text: str) -> None:
    """Keep a prompt the user typed into session `sid` while the position was moving away from it."""
    path = _carry_path(root, sid)
    with core.locked(path):
        rows = core.read_json(path, []) or []
        rows.append({"text": text, "at": core.iso()})
        core.write_json(path, rows)


def take_carried(root, sid) -> list:
    """Take the prompts kept for session `sid`: whoever takes them delivers them, and nobody else does."""
    if not sid:
        return []
    path = _carry_path(root, sid)
    if not path.exists():
        return []
    with core.locked(path):
        rows = core.read_json(path, []) or []
        core.unlink(path)
    core.unlink(str(path) + ".lock")
    return [r["text"] for r in rows if isinstance(r, dict) and isinstance(r.get("text"), str) and r["text"].strip()]


def carried_to_mail(root, sid: str, heir: str, wait=None) -> int:
    """What becomes of kept prompts when no `asterism assistant start` picks them up within a moment: the
    session that holds the position now gets them as mail. A session does not take text that reaches it
    through a hook for the user's own prompt (measured, docs/design.md 9.3), so the mail asks it to show
    the text to the user, which is what makes the prompt not lost. Returns how many were sent."""
    deadline = time.time() + float(CARRY_WAIT_SECONDS if wait is None else wait)
    while _carry_path(root, sid).exists() and time.time() < deadline:
        time.sleep(0.25)
    n = 0
    for text in take_carried(root, sid):
        try:
            where_typed = ("this session while it was about to hand the position over, which it then did not do"
                           if heir == sid else
                           "the previous session of the assistant while the position was moving here")
            mail = mailbox.send(root, core.USER, None, core.ASSISTANT, "A prompt the user typed during the handover",
                                "The user typed this into %s, and it could not be handed over as a prompt. Show it "
                                "to the user as it is, and go on with it when the user confirms:\n\n%s"
                                % (where_typed, text), type="notice", force=True)
            mailbox.assign(root, mailbox.find(root, mail["id"])[0], heir)
            registry.journal(root, "prompt-forwarded", session=sid, to=heir, mail=mail["id"])
            n += 1
        except core.AsterismError:
            pass
    return n


def holder(root):
    """The background session that holds the assistant position now, or None: a session `asterism assistant
    start` started, one that took the position over, or one the user sent to the background. A running one
    comes before a stopped one, and the most recently active one first."""
    rows = [s for s in registry.sessions(root, position=core.ASSISTANT)
            if s.get("launcher") == "claude-bg" and s.get("state") != "retired" and not s.get("retiring")]
    rows.sort(key=lambda s: (s.get("state") in registry.RUNNING, s.get("updated", "")))
    return rows[-1] if rows else None


def where(root, session: dict) -> str:
    """Where the assistant is now, for whoever meets a session that no longer holds the position."""
    cur = registry.current(root, session["id"])
    if cur is None or cur["id"] == session["id"]:
        cur = holder(root)
    if cur is None:
        return "No session holds the assistant position at the moment; `asterism assistant start` opens one."
    short = cur.get("handle") or "its short ID is not known yet"
    view = (session.get("view") or {}).get("how")
    return ("The assistant is background session %s now. `asterism assistant start` opens it in a terminal%s."
            % (short, {"orca-tab": "; an Orca tab named `assistant` was opened for it",
                       "tmux": "; a tmux window named `assistant` was opened for it"}.get(view, "")))


def pending_work(root, sid: str) -> list:
    """What a session of the assistant still has to see through, as mail ids: tasks it took and has not
    answered, mail that waits for it or that it has not acknowledged, and tasks it sent that are not
    answered yet. An assistant with none of these can end without anything being lost."""
    out = []
    for m in mailbox.listing(root, core.ASSISTANT, "cur"):
        if m.get("claimed_by") == sid and (m.get("type") == "task" or m.get("state") == "delivered"):
            out.append(m["id"])
    for m in mailbox.listing(root, core.ASSISTANT, "new"):
        if sid in ((m.get("to") or {}).get("session"), m.get("affinity")):
            out.append(m["id"])
    for name in mailbox.positions_with_mail(root):
        if name == core.ASSISTANT:
            continue
        for box in ("new", "cur"):
            for m in mailbox.listing(root, name, box):
                frm = m.get("from") or {}
                if m.get("type") == "task" and frm.get("position") == core.ASSISTANT and frm.get("session") == sid:
                    out.append(m["id"])
    return out


# ---- handing the position over --------------------------------------------

def due(cfg: dict, session: dict, tokens, pct) -> bool:
    """Whether a session's context usage calls for a handover: it reached `retire_pct`, and the context has
    grown since the session's first turn. A session that is over the threshold from its first turn on (a
    threshold below what the brief alone takes) would hand over to a session in the same state."""
    if pct is None or pct < float(cfg["retire_pct"]):
        return False
    first = session.get("ctx_first")
    return not first or tokens is None or tokens >= float(first) * GROWTH


def held_back(cfg: dict, session: dict) -> bool:
    """Whether a handover of this session failed too recently to try again: the wait grows as it does for
    a position whose sessions fail to start (launchers.retry_wait)."""
    failed = session.get("handover_failed") or {}
    if not failed:
        return False
    wait = launchers.retry_wait(cfg, int(failed.get("failures") or 1))
    return core.now_ts() - float(failed.get("ts") or 0) < wait


def handover_begin(root, sid: str, kind: str, reason: str):
    """Plan a handover of the assistant position away from session `sid`. Nothing moves yet: the session
    keeps the position, and a prompt that reaches it first calls the handover off (handover_cancel). Returns
    the ID the run has to show, or None when the session is retired or already handing over."""
    hid = uuid.uuid4().hex

    def fn(s):
        if s.get("state") == "retired" or s.get("handover"):
            return None
        s["handover"] = {"id": hid, "kind": kind, "stage": "scheduled", "reason": reason, "ts": core.now_ts()}
        return hid
    out = registry.change(root, sid, fn)
    if out:
        registry.journal(root, "handover-scheduled", session=sid, kind=kind, reason=reason)
    return out


def handover_cancel(root, sid: str, why: str) -> bool:
    """Call off a handover that has not started moving the position. Returns whether there was one."""
    def fn(s):
        if (s.get("handover") or {}).get("stage") != "scheduled":
            return False
        s["handover"] = None
        s["handoff_prompted"] = False            # what it does next is not in the note: the note is asked for again
        return True
    done = bool(registry.change(root, sid, fn))
    if done:
        registry.journal(root, "handover-cancelled", session=sid, why=why)
    return done


def handover_schedule(root, sid: str, hid: str, delay=None) -> None:
    """Run the handover after the hook has returned, in a process detached from this one."""
    if delay is None:
        delay = core.load_config(root).get("close_delay_seconds", 2.0)
    if os.environ.get("ASTERISM_SYNC_CLOSE") == "1":   # for tests: run synchronously
        handover_run(root, sid, hid)
        return
    # not part of the session whose hook starts it: closing that session does not end it (launchers.reap)
    env = dict(core.clean_env(), ASTERISM_ROOT=str(root), PYTHONPATH=str(core.PACKAGE_ROOT / "lib"))
    subprocess.Popen([sys.executable, "-m", "asterism", "assistant", "handover", sid, "--expect", hid,
                      "--delay", str(delay)], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def _first_prompt(kind: str, old: str) -> str:
    if kind == "limit":
        return ("This session takes over the Asterism assistant position from session %s, which reached the "
                "context limit and handed over. SessionStart has injected the position brief, the handoff note "
                "that session left, and the open tasks: they are yours now. Tell the user in one or two "
                "sentences that a new session of the assistant has taken over and what is pending, then wait "
                "for the user or for mail. Do not redo work the note reports as done." % old)
    if kind == "convert":
        return ("From now on this is the background session of the Asterism assistant position. It continues "
                "the conversation of session %s, which the user has open in a terminal and which no longer "
                "holds the position; its mail and open tasks moved here. Confirm in one sentence that the "
                "assistant now runs in the background, then wait for the user or for mail." % old)
    return ("The process of this session ended while work was still pending, so it goes on as a background "
            "session of the Asterism assistant position. SessionStart has injected the open tasks and any "
            "mail. Go on with what is pending; when nothing can be done until mail arrives, end the turn. The "
            "user opens this session again with `asterism assistant start`.")


def handover_run(root, sid: str, expect: str, delay=0.0) -> bool:
    """Move the assistant position from session `sid` to a background session. Returns whether it moved.

      limit     a new session with a fresh context; it gets the position brief, the handoff note and the open
                tasks at its SessionStart. The predecessor, a background session, is stopped afterwards.
      convert   a background copy of the conversation (`claude --bg --resume <ID> --fork-session`). The
                original stays open in the user's terminal and is told that it no longer holds the position.
      continue  the session itself, once its process has gone (`claude --bg --resume <ID>`, with the flags an
                interactive session has no saved copy of).

    The order keeps the position held at every moment and loses no mail. Under the courier's lock the
    handover begins only if it is still the one that was planned (a prompt that reached the session first
    called it off): the successor is registered under a spawn token, the predecessor points at it, and the
    predecessor's mail moves to it, so the successor's SessionStart already finds the open tasks. Then the
    successor is started. Only when its SessionStart has arrived is the predecessor retired and, for
    `limit`, stopped. A successor that cannot be started, or never shows up, undoes all of it: the
    predecessor keeps the position and its mail.

    From the moment the handover begins, a prompt typed into the predecessor is not lost: its
    UserPromptSubmit hook passes the text on to the successor as mail and says so (hooks.prompt_submit)."""
    if delay:
        time.sleep(float(delay))
    cfg = core.load_config(root)
    pos = table_mod.load(root).get(core.ASSISTANT)
    token = str(uuid.uuid4())
    with core.locked(core.state(root) / "route"):
        def begin(s):
            h = s.get("handover") or {}
            if h.get("id") != expect or h.get("stage") != "scheduled" or s.get("state") == "retired":
                return None
            if h.get("kind") != "continue" and s.get("activity") == "busy":
                s["handover"] = None             # it has work again: its next turn end plans a new one
                return None
            if h.get("kind") == "continue" and (s.get("state") != "closed" or s.get("launcher") != "current"):
                s["handover"] = None             # it did not end after all: it runs, here or in the background
                return None
            h.update(stage="switching", switching_ts=core.now_ts(), successor=token)
            s["successor"] = token
            return dict(s)
        old = registry.change(root, sid, begin)
        if not old:
            now = registry.get(root, sid) or {}
            registry.journal(root, "handover-skipped", session=sid, state=now.get("state"),
                             activity=now.get("activity"))
            return False
        kind = old["handover"]["kind"]
        registry.register(root, token, core.ASSISTANT, state="starting", activity="busy", launcher="claude-bg",
                          pending=True, spawn=token, settings=str(launchers.settings_path(root, token)),
                          takes_over=sid, takeover=kind)
        mailbox.repoint(root, core.ASSISTANT, sid, token)
    if kind == "continue" and launchers.running(sid, settle=launchers.STOP_WAIT_SECONDS):
        return _undo(root, sid, token, launchers.STILL_RUNNING, None)
    run = launchers.run_bg(root, pos, token, _first_prompt(kind, sid), resume=None if kind == "limit" else sid,
                           carry={"convert": "fork", "continue": "flags"}.get(kind))
    if not run["ok"]:
        return _undo(root, sid, token, launchers.classify("claude-bg", run["rc"], run["detail"]), run)
    if run["handle"]:
        registry.set_fields(root, token, handle=run["handle"])
    new = _await_start(root, sid, token, run, float(cfg["handover_wait_seconds"]))
    if new is None:
        return _undo(root, sid, token, "never-started", run)
    return _finish(root, old, new, kind, cfg)


def _await_start(root, sid, token, run, seconds):
    """Wait for the SessionStart of the session that takes over, which shows that the plugin's hooks run in
    it. Returns its record, or None when it never came. The record is that of `sid` itself when Claude Code
    continued the session in place."""
    deadline = time.time() + seconds
    name = launchers.session_name(core.ASSISTANT, token)
    while True:
        cur = registry.current(root, token)
        if cur and not cur.get("pending") and cur.get("state") == "live":
            return cur
        if cur and cur.get("pending"):           # its real ID, if Claude Code lists the session already
            row = launchers.locate(launchers.agents().values(), run.get("copy") or run.get("handle"), name)
            if row and row["sessionId"] != sid:
                registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                               handle=row.get("id") or run.get("handle"))
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def _finish(root, old: dict, new: dict, kind: str, cfg: dict) -> bool:
    sid = old["id"]
    view = None
    if new["id"] == sid:
        # Claude Code continued the session in place: the same session, now a background session. Its
        # SessionStart took the spawn's entry in (registry.absorb).
        registry.set_fields(root, sid, handover=None, successor=None, handover_failed=None)
    else:
        with core.locked(core.state(root) / "route"):
            registry.supersede(root, sid, new["id"], REASONS[kind], takes_over=None)
        if kind == "limit":
            # the predecessor is a background session; its conversation remains, and it is not brought back
            registry.set_fields(root, sid, closed_reason="handed over")    # before its SessionEnd reports the stop
            # Stopped, and no more: the assistant is the session the user talks to, and what it started
            # may be the user's. A position session's close also ends what is left of its process tree.
            ok, detail = launchers.close(root, old)
            registry.closed(root, sid, "handed over")
            launchers.forget_run_files(root, sid)
            registry.journal(root, "close", session=sid, position=core.ASSISTANT, ok=ok, detail=detail[:200])
        elif kind == "convert":
            # The view was opened when the session asked to move (request_background), which is when the
            # session could still tell the user what had and had not been opened. It follows the move.
            view = ((registry.get(root, sid) or {}).get("view") or {}).get("how")
    registry.journal(root, "handover", kind=kind, session=new["id"], successor_of=sid, handle=new.get("handle"),
                     in_place=new["id"] == sid, **({"view": view} if kind == "convert" else {}))
    if new["id"] != sid:
        carried_to_mail(root, sid, new["id"])    # a prompt typed during the switch that nobody carried over
    return True


def _undo(root, sid: str, token: str, cause: str, run) -> bool:
    """The session that was to take over did not start: the predecessor keeps the position and its mail,
    and nothing of the attempt is left. Always returns False."""
    with core.locked(core.state(root) / "route"):
        ent = registry.current(root, token)      # under its real ID, if Claude Code listed it meanwhile
        if ent and ent["id"] == sid:
            ent = None
        key = ent["id"] if ent else token
        if ent and run and run.get("ok"):
            launchers.close(root, ent)           # what the launcher opened, if anything
        for held in {key, token}:
            mailbox.repoint(root, core.ASSISTANT, held, sid)
        registry.remove(root, key)
        core.unlink(launchers.settings_path(root, token))

        def fn(s):
            h = s.get("handover") or {}
            n = int((s.get("handover_failed") or {}).get("failures") or 0) + 1
            if s.get("successor") == token:
                s["successor"] = None
            s["handover"] = None
            if cause != launchers.STILL_RUNNING:
                s["handover_failed"] = {"ts": core.now_ts(), "cause": cause, "failures": n, "kind": h.get("kind")}
            return h.get("kind"), n
        kind, n = registry.change(root, sid, fn) or (None, 1)
    detail = ((run or {}).get("detail") or "")[:200]
    registry.journal(root, "handover-failed", session=sid, kind=kind, cause=cause, failures=n, detail=detail)
    carried_to_mail(root, sid, sid, wait=0)      # a prompt it refused meanwhile: it holds the position after all
    if cause == launchers.STILL_RUNNING:
        return False                             # the process is still there: nothing ended, nothing to continue
    if cause in ("never-started", "other"):
        issue.record(root, "assistant", "session-never-started" if cause == "never-started" else "spawn-failed",
                     exit_code=(run or {}).get("rc"))
    if n == 1:
        what = {"limit": "The assistant could not hand over to a new session at the context limit",
                "convert": "The assistant could not be turned into a background session",
                "continue": "The assistant could not go on as a background session after its process ended"}
        after = {"limit": "The session keeps the position; Claude Code compacts on its own near the limit, and "
                          "the handover is tried again at a later end of a turn.",
                 "convert": "The session keeps the position as it is. `asterism assistant background` tries "
                            "again.",
                 "continue": "Its mail waits for the next session of the assistant; `asterism assistant "
                             "start` opens one."}
        try:
            mailbox.send(root, core.HR, None, core.ASSISTANT, "%s" % what.get(kind, what["limit"]),
                         "%s: %s.\n\n%s\n\n%s" % (what.get(kind, what["limit"]), launchers.said(cause, "claude-bg"),
                                                launchers.remedy(root, "claude-bg", cause), after.get(kind, "")),
                         type="notice")
        except core.AsterismError:
            pass
    return False


def handover_sweep(root) -> list:
    """Settle handovers whose detached process is gone (it was killed, or the machine went down in between).
    One that was planned and never ran is run now; one that began and never finished is finished when the
    successor did start, and undone otherwise. `hr sync` runs this. Returns what was done."""
    cfg, out = core.load_config(root), []
    for s in registry.sessions(root, position=core.ASSISTANT):
        h = s.get("handover") or {}
        if not h:
            continue
        if h.get("stage") == "scheduled":
            if core.now_ts() - float(h.get("ts") or 0) < float(cfg.get("close_delay_seconds") or 0) + OVERDUE_SECONDS:
                continue
            moved = handover_run(root, s["id"], h.get("id"))
            out.append({"session": s["id"], "change": "its handover was overdue; %s" % ("done" if moved else "dropped")})
            continue
        age = core.now_ts() - float(h["switching_ts"] if h.get("switching_ts") is not None else h.get("ts") or 0)
        if age < float(cfg["handover_wait_seconds"]) + OVERDUE_SECONDS:
            continue
        new = registry.current(root, h.get("successor") or "")
        if new and new["id"] != s["id"] and not new.get("pending") and new.get("state") == "live":
            _finish(root, s, new, h.get("kind"), cfg)
            out.append({"session": s["id"], "change": "its handover was finished"})
        else:
            _undo(root, s["id"], h.get("successor") or "", "never-started", {"ok": True, "rc": None, "detail": ""})
            out.append({"session": s["id"], "change": "its handover was undone"})
    return out


def start_command(root, moving=None) -> list:
    """The one command that opens the assistant of this project, from any folder and without `asterism` on
    the PATH. With moving, it first waits for the background session that takes the position over from
    that session."""
    return (["env", "ASTERISM_ROOT=%s" % root, str(core.PACKAGE_ROOT / "bin" / "asterism"), "assistant", "start"]
            + (["--await", moving] if moving else []))


def open_view(root, cfg=None, env=None, moving=None):
    """Open `asterism assistant start` where the user can see it without anything being typed: a new tmux
    window when this runs inside tmux, a new Orca tab when it runs inside Orca. The window or tab is opened
    beside the user's own, which is left as it is. Returns (how, detail, handle): how is `tmux` or
    `orca-tab`, and None when nothing was opened, with the reason as the detail; handle is the tmux window
    or the Orca terminal that was opened. For an Orca tab the detail is the folder of the workspace it is in.

    The Orca tab is opened the way a position's tab is (launchers.orca_tab): in the project when Orca knows
    it as a workspace, otherwise in the workspace that contains it. In version 0.6.0 only the first was
    tried, so for a project in a subfolder of a workspace no tab was opened, after the session had already
    said that one would be (docs/design.md 9.4)."""
    cfg = cfg or core.load_config(root)
    env = os.environ if env is None else env
    if cfg.get("assistant_view") != "auto":
        return None, "`assistant_view` is not `auto` in .asterism/config.json", None
    argv, why = start_command(root, moving), []
    if env.get("TMUX"):
        rc, out, err = core.run_cmd([core.tool("tmux"), "new-window", "-d", "-P", "-F", "#{window_id}",
                                     "-n", "assistant", "-c", str(root), shlex.join(argv)], cwd=root, timeout=30)
        if rc == 0:
            return "tmux", out.strip(), out.strip()
        why.append("tmux could not open a window")
    if core.in_orca(env):
        res = launchers.orca_tab(root, "assistant", argv)
        if res["ok"]:
            return "orca-tab", res["workspace"], res["handle"]
        why.append(launchers.said(launchers.classify("orca-tab", res["rc"], res["detail"]), "orca-tab"))
    return None, "; ".join(why) or "this session runs neither inside tmux nor inside Orca", None


def await_move(root, sid: str, sleep=time.sleep, seconds=None):
    """Wait for the background session that takes the assistant position over from session `sid`, which
    asked to become a background session (`asterism assistant background`). The move happens when that
    session's turn has ended. Returns the record of the session that holds the position, or None when the
    move was called off or did not come about."""
    deadline = time.time() + float(MOVE_WAIT_SECONDS if seconds is None else seconds)
    quiet = None
    while True:
        rec = registry.get(root, sid)
        if rec is None:
            return None
        cur = registry.current(root, sid)
        if cur and cur["id"] != sid and not cur.get("pending") and cur.get("state") == "live" and cur.get("handle"):
            return cur
        if rec.get("convert_requested") or rec.get("handover"):
            quiet = None
        else:                                    # neither asked for nor under way: for a moment, or for good
            quiet = quiet or time.time()
            if time.time() - quiet >= 2.0:
                return None
        if time.time() >= deadline:
            return None
        sleep(0.3)


def request_background(root, env=None) -> str:
    """`asterism assistant background`, run by the assistant itself: turn this session into a background
    session without anybody typing `/bg`. The switch happens when the turn ends. Returns what to tell."""
    env = os.environ if env is None else env
    st = status_checked(env)
    if st["background"]:
        return "This session is already a background session. Nothing to do."
    sid, rec = registry.caller(root, env)
    if not rec or rec.get("position") != core.ASSISTANT:
        raise core.AsterismError("This is not a registered session of the assistant position. Run it from the "
                                 "assistant's own session; from a shell, `asterism assistant start` opens the "
                                 "assistant as a background session.")
    if rec.get("state") == "retired":
        return "This session no longer holds the assistant position. %s" % where(root, rec)
    registry.set_fields(root, sid, convert_requested=core.iso(), handover_failed=None)
    registry.journal(root, "convert-requested", session=sid)
    # The view is opened now, while this session can still say what was opened and what was not. It waits
    # for the move and then shows the background session.
    how, detail, handle = open_view(root, env=env, moving=sid)
    registry.set_fields(root, sid, view={"how": how, "detail": detail, "handle": handle})
    registry.journal(root, "view", session=sid, how=how, detail=str(detail)[:200], handle=handle)
    command = shlex.join(start_command(root))
    if how == "orca-tab":
        view = ("An Orca tab named `assistant` was opened for it just now, in the Orca workspace at %s. It shows "
                "the assistant as soon as this turn has ended. From any other terminal, `%s` opens it."
                % (detail, command))
    elif how == "tmux":
        view = ("A tmux window named `assistant` was opened for it just now. It shows the assistant as soon as "
                "this turn has ended. From any other terminal, `%s` opens it." % command)
    else:
        view = ("No tab or window was opened for it (%s). The one command that opens the assistant, in any "
                "terminal: `%s`. Give the user that command as it is." % (detail, command))
    return ("When this turn ends, the assistant becomes a background session: a background copy of this "
            "conversation takes over the position, with its mail and open tasks, and this session stops being "
            "the assistant. Nobody has to type anything for that. %s Tell the user now what is written here, "
            "and that this terminal can be closed afterwards. Then end the turn." % view)


def resume_bg(root, sid: str) -> str:
    """`asterism assistant resume-bg <session ID>`, by hand: continue a session of the assistant that has
    ended as a background session. It is what happens by itself when an interactive assistant ends while
    work is pending."""
    rec = registry.get(root, sid)
    if not rec or rec.get("position") != core.ASSISTANT:
        raise core.AsterismError("No such session of the assistant position in the registry: %s" % sid)
    if rec.get("state") == "retired":
        raise core.AsterismError("That session no longer holds the assistant position. %s" % where(root, rec))
    if rec.get("launcher") == "claude-bg":
        raise core.AsterismError("That session is a background session already; `asterism assistant start` "
                                 "opens it.")
    hid = handover_begin(root, sid, "continue", "continued by hand")
    if not hid:
        raise core.AsterismError("A handover of that session is under way already.")
    if not handover_run(root, sid, hid):
        raise core.AsterismError("Could not continue it in the background; `asterism hr list` and the journal "
                                 "say why.")
    cur = registry.current(root, sid) or {}
    return "The assistant goes on as background session %s. `asterism assistant start` opens it." % cur.get("handle")


def continue_if_pending(root, session: dict, why: str):
    """An assistant the user opened has ended. When work is still pending and the config allows it, plan
    its continuation as a background session and return the handover ID; otherwise None. The caller
    schedules it."""
    if session.get("position") != core.ASSISTANT or session.get("launcher") != "current":
        return None
    if session.get("state") == "retired" or session.get("handover"):
        return None
    if core.load_config(root).get("assistant_continue") != "pending":
        return None
    work = pending_work(root, session["id"])
    if not work:
        return None
    return handover_begin(root, session["id"], "continue", "%s with %d piece(s) of mail pending" % (why, len(work)))


# ---- asterism assistant start ---------------------------------------------

DETACHED = ("Left the assistant; it keeps running in the background as session %s. `asterism assistant start` "
            "opens it again.")
STOPPED = ("The assistant session %s is stopped; its conversation is kept. `asterism assistant start` opens it "
           "again, and mail for it resumes it.")


def _in_flight(session: dict, cfg: dict) -> bool:
    """Whether Asterism is moving or restarting this session right now, so that `claude attach` returning
    does not mean the user left."""
    fresh = float(cfg["handover_wait_seconds"])
    if session.get("state") == "starting":       # resumed a moment ago; its SessionStart makes it `live`
        return core.now_ts() - core.ts_of(session.get("updated")) < STARTING_SECONDS
    if handing_over(session):
        h = session["handover"]
        return core.now_ts() - float(h.get("switching_ts") or 0) < fresh + OVERDUE_SECONDS
    return bool(session.get("waking")) and core.now_ts() - float(session.get("waking") or 0) < fresh


def after_attach(root, session: dict, wakes: int, cfg=None, sleep=time.sleep):
    """`claude attach` has returned. Returns (the session to attach to next or None, what to tell).

    The exit code of `claude attach` is 0 whatever happened, so this reads the registry: another session
    holds the position now (a handover), or this one was restarted to be given mail, and then the user is
    carried over; otherwise the user left, or somebody stopped the session, and the wrapper ends."""
    cfg = cfg or core.load_config(root)
    sid = session["id"]
    deadline = time.time() + float(cfg["handover_wait_seconds"]) + OVERDUE_SECONDS
    while True:
        rec = registry.get(root, sid)
        if rec is None:
            return None, "The registry no longer knows session %s. `asterism assistant start` opens the assistant." % sid
        if _in_flight(rec, cfg) and time.time() < deadline:
            sleep(0.3)                           # a handover or a restart is under way: see what comes of it
            continue
        cur = registry.current(root, sid)
        if cur and cur["id"] != sid and cur.get("state") != "retired":
            return cur, ("The assistant position moved to session %s (%s). Attaching to it."
                         % (cur.get("handle") or cur["id"], rec.get("retire_reason")
                            or (rec.get("handover") or {}).get("reason") or "handover"))
        if int(rec.get("wakes") or 0) != wakes:
            return rec, "The assistant session was restarted to be given mail. Attaching to it again."
        if launchers.running(sid):
            return None, DETACHED % (rec.get("handle") or sid)
        return None, STOPPED % (rec.get("handle") or sid)


def _attach(argv) -> int:
    """Run `claude attach` (or `claude --resume <ID> <prompt>`) in this terminal and wait for it. Claude Code
    draws the session and takes the keys; this process only waits."""
    try:
        return subprocess.call([str(a) for a in argv], env=core.clean_env())
    except KeyboardInterrupt:
        return 130


def attach_argv(root, session: dict, terminal: bool, say):
    """The command that opens a session in this terminal: `claude attach <short ID>`.

    When the user typed a prompt into the session this one took the position from, while the position was
    moving, that prompt is carried along: `claude --resume <session ID> "<prompt>"`, which in a terminal
    sends the prompt to a running background session and attaches to it (measured: it arrives as the
    user's prompt, and waits its turn while the session is busy). It needs a terminal and a session that
    runs; otherwise the prompt stays where it is and reaches the session as mail (carried_to_mail)."""
    claude = core.tool("claude")
    old = session.get("successor_of")
    if old and terminal and not session.get("pending") and _carry_path(root, old).exists() \
            and launchers.running(session["id"]):
        texts = take_carried(root, old)
        if texts:
            registry.journal(root, "prompt-carried", session=old, to=session["id"], prompts=len(texts))
            say("Passing on what you typed while the assistant was moving.")
            return [claude, "--resume", session["id"], "\n\n".join(texts)]
    return [claude, "attach", session["handle"]]


def _spawn(root, prompt, terminal: bool, say):
    """Start a new background session for the assistant position. In a workspace that was never trusted,
    and with the user at a terminal, `claude --bg` is run once more with that terminal as its own, so that
    Claude Code shows its trust dialog; a script cannot accept it and this one does not try."""
    pos = table_mod.load(root).get(core.ASSISTANT)
    activity = "busy" if prompt else "idle"
    res = launchers.spawn(root, pos, prompt or "", "claude-bg", activity=activity, count=False)
    if not res["ok"] and res.get("cause") == "workspace-not-trusted" and terminal:
        say("Claude Code has not been told to trust this folder yet, and it asks before it starts a session "
            "here. Its own dialog follows; the choice is yours.")
        res = launchers.spawn(root, pos, prompt or "", "claude-bg", activity=activity, count=False, terminal=True)
        if not res["ok"]:
            raise core.AsterismError("No assistant session was started: the folder was not trusted in Claude "
                                     "Code's dialog. Nothing was changed; `asterism assistant start` asks again.")
    if not res["ok"]:
        raise core.AsterismError("Could not start the assistant as a background session. %s" % launchers.explain(res))
    return registry.current(root, res["session"]) or registry.get(root, res["session"])


def start(root, prompt=None, attach=True, runner=None, say=None, terminal=None, moving=None) -> int:
    """`asterism assistant start`: open the assistant. It finds the background session that holds the
    position, or starts one, attaches to it, and stays in charge of the terminal: when `claude attach`
    returns because the position moved to another session or the session was restarted, it attaches again
    without the user typing anything; when the user left on purpose, it ends and says how to come back.
    With moving (`--await <session ID>`), the view opened for an assistant that asked to become a
    background session, it waits for that move first and starts no session of its own. Returns the exit
    code."""
    say = say or (lambda text: print("asterism: %s" % text, flush=True))
    if terminal is None:
        terminal = sys.stdin.isatty() and sys.stdout.isatty()
    cfg = core.load_config(root)
    s = holder(root)
    if moving and (s is None or s["id"] == moving or s.get("state") not in registry.RUNNING):
        say("The assistant is moving to the background. This shows it as soon as its turn in the other "
            "terminal has ended.")
        s = await_move(root, moving)
        if s is None:
            say("The assistant did not move to the background: it is still the session in its own terminal, "
                "which says why. `%s` opens a background assistant once there is one."
                % shlex.join(start_command(root)))
            return 1
    fresh = s is None
    if s is None:
        s = _spawn(root, prompt, terminal, say)
        say("Started the assistant as background session %s." % (s.get("handle") or "(its short ID is not known yet)"))
    elif s.get("state") in registry.RUNNING:
        say("The assistant is background session %s." % s.get("handle"))
    else:
        say("The assistant is background session %s, which is stopped; opening it resumes it." % s.get("handle"))
    if not attach:
        say("`asterism assistant start` opens it in a terminal and follows it when the position moves to another "
            "session.")
        return 0
    while True:
        deadline = time.time() + float(cfg["handover_wait_seconds"])
        while not s.get("handle") or (not fresh and _in_flight(s, cfg)):
            # its short ID is not known yet (it was started through the trust dialog), or it is being
            # restarted: `claude attach` would restart a stopped session by itself, beside the resume. A
            # session that was started just now is attached to at once; `claude attach` waits for it.
            if time.time() >= deadline:
                break
            time.sleep(0.3)
            s = registry.current(root, s["id"]) or s
        fresh = False
        if not s.get("handle"):
            raise core.AsterismError("The assistant session did not show up. `claude agents` lists what is "
                                     "running; `asterism assistant start` tries again.")
        wakes = int(s.get("wakes") or 0)
        (runner or _attach)(attach_argv(root, s, terminal, say))
        nxt, told = after_attach(root, s, wakes, cfg)
        say(told)
        if nxt is None:
            return 0
        s = nxt
