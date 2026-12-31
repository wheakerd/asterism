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
BG_REASON = "moved to the background with /bg"
VOID = object()                   # what _await_start returns when the position went elsewhere meanwhile
CONTINUE_DELAY_SECONDS = 1.0      # how long after an assistant's process ended its continuation starts
BG_LOOKBACK_SECONDS = 300         # how old the job of a `/bg` may be to count for a session that ended just now
BG_WINDOW_SECONDS = 120           # how long after a continuation started a `/bg` of its origin still takes its place
STRAY_SECONDS = 90                # how long a continuation that was not needed is looked for before it is forgotten
GROWTH = 1.25                     # a session hands over only when its context has grown this much since its first turn
OVERDUE_SECONDS = 60              # how long a handover may be overdue before `hr sync` settles it
CARRY_WAIT_SECONDS = 10           # how long a prompt typed during a handover waits for `asterism assistant start`
STARTING_SECONDS = 20             # how long a session that is being resumed is waited for before it is attached to
MOVE_WAIT_SECONDS = 600           # how long the view opened for an assistant that moves to the background waits
                                  # for the move: the turn in which it was asked for has to end first
# The openings of the first prompts Asterism itself gives a session (_first_prompt): never a prompt of the user
OWN_PROMPTS = ("This session takes over the Asterism assistant position",
               "From now on this is the background session of the Asterism assistant position",
               "The process of this session ended while work was still pending")
LEFT_RUNNING = ("Processes that earlier sessions of the assistant started and that are still running. No session "
                "owns them any more, and scripts end none of them, because they may be the user's. End one only "
                "on the user's word, with `kill <pid>`:\n%s")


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
        if text.startswith(OWN_PROMPTS):
            continue                             # a first prompt of Asterism's own (kept by version 0.7.0)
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
    if tokens is None:
        return True                              # only the status line helper's percentage is known
    first = session.get("ctx_first")
    if not first:
        return False                             # what its first turn took is not known yet: the next turn's end says
    return tokens >= float(first) * GROWTH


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


def continue_delay() -> float:
    """How long after an assistant's process ended its continuation starts. ASTERISM_CONTINUE_DELAY is for
    tests, which make the continuation and the session `/bg` starts meet in either order."""
    try:
        return float(os.environ["ASTERISM_CONTINUE_DELAY"])
    except (KeyError, ValueError):
        return CONTINUE_DELAY_SECONDS


def moved_to(sid: str, newer_than=None):
    """The short ID of the background session Claude Code went on in when the user typed `/bg` into session
    `sid`, or None: the job whose `state.json` names that session as `movedFromSessionId` (measured on
    2.1.352). The files of a job are not a stable interface [docs: agent-view], so this is a hint: what it
    spares is a continuation that would be started and stopped again, and the outcome does not depend on
    it (moved_here). Only jobs whose directory changed after `newer_than` are read."""
    try:
        entries = list(os.scandir(str(core.jobs_dir())))
    except OSError:
        return None
    for e in entries:
        try:
            if not e.is_dir() or (newer_than and e.stat().st_mtime < newer_than):
                continue
        except OSError:
            continue
        data = core.read_json(os.path.join(e.path, "state.json"), None)
        if isinstance(data, dict) and data.get("movedFromSessionId") == sid:
            return e.name
    return None


def moved_place(root, origin):
    """The session whose place a background session takes that Claude Code made of `origin` when the user
    typed `/bg` into it: `origin` itself while it holds a place, and the session that continues it when
    that continuation was the faster of the two (docs/design.md 5.5). None when `origin` gave its place
    away in another way, or long ago: then the newcomer is a session of its own."""
    if not origin or origin.get("position") != core.ASSISTANT:
        return None
    if origin.get("state") != "retired":
        return origin
    if origin.get("retire_reason") != REASONS["continue"]:
        return None
    cur = registry.current(root, origin["id"])
    if cur and cur["id"] != origin["id"] and cur.get("state") != "retired" and cur.get("takeover") == "continue" \
            and core.now_ts() - core.ts_of(cur.get("created")) < BG_WINDOW_SECONDS:
        return cur
    return None


def moved_here(root, origin_id: str, sid: str):
    """The user typed `/bg` into session `origin_id`: Claude Code ended it and goes on in session `sid`, a
    background session under a new ID. `sid` takes the place and the mail. Returns (the record of `sid`,
    the sessions that may have a process to stop), or (None, []) when there is no place to take.

    The session that ended had work pending when a continuation of it is planned too (hooks.session_end),
    and the two can meet in any order. Whichever it is, `sid` holds the position afterwards, because it is
    the session Claude Code told the user about, and nothing is left running beside it:

      - the continuation has not begun: it finds its session retired and does nothing (handover_run);
      - it has begun and nothing has started yet: the entry registered for it goes, its mail comes here, and
        the process that runs the handover stops what it starts (_await_start, _void);
      - it runs already, in place or as a copy: it gives the place up, and its process is stopped
        (settle_strays).

    Called under the courier's lock, which the beginning and the end of a handover take as well."""
    place = moved_place(root, registry.get(root, origin_id))
    if not place or place["id"] == sid:
        return None, []
    h = place.get("handover") or {}
    token = h.get("successor") if h.get("stage") == "switching" and h.get("kind") == "continue" else None
    rec = registry.supersede(root, place["id"], sid, BG_REASON)
    if rec is None:
        return None, []
    strays = []
    if token:
        data = registry.load(root)
        ent = data["sessions"].get(data["spawns"].get(token, token))
        if ent and ent["id"] not in (place["id"], sid):
            if ent.get("pending"):               # not a session yet: nothing of it stays
                mailbox.repoint(root, core.ASSISTANT, ent["id"], sid)
                registry.remove(root, ent["id"])
            else:                                # a copy Claude Code started for the continuation
                registry.supersede(root, ent["id"], sid, BG_REASON)
                strays.append(ent["id"])
        strays.append(place["id"])               # whatever `claude --bg --resume` makes of it is not needed
    elif place.get("launcher") == "claude-bg" and place.get("takeover") == "continue":
        strays.append(place["id"])               # the continuation runs already
    for x in strays:
        registry.set_fields(root, x, stray={"ts": core.now_ts(), "token": token or place.get("spawn"), "heir": sid})
    if strays:
        registry.journal(root, "continuation-dropped", session=place["id"], heir=sid, sessions=strays)
    return rec, strays


def strays_schedule(root) -> None:
    """Stop what a continuation started that turned out not to be needed, in a process detached from the
    hook that found out."""
    if os.environ.get("ASTERISM_SYNC_CLOSE") == "1":   # for tests: run synchronously
        settle_strays(root)
        return
    env = dict(core.clean_env(), ASTERISM_ROOT=str(root), PYTHONPATH=str(core.PACKAGE_ROOT / "lib"))
    subprocess.Popen([sys.executable, "-m", "asterism", "assistant", "strays"], env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def settle_strays(root) -> list:
    """Stop the background process of every session that was marked as a continuation nobody needs
    (moved_here): the session `/bg` started holds the position, and this one must not run beside it. Only a
    process Claude Code lists as a background session under that session's ID is stopped, by its short ID;
    a terminal the user has open is never touched. The mark stays for STRAY_SECONDS, because the process
    may only be starting, and `hr sync` looks again meanwhile. Returns what was done."""
    out, rows = [], None
    for s in registry.sessions(root, position=core.ASSISTANT):
        mark = s.get("stray")
        if not mark:
            continue
        if rows is None:
            rows = launchers.agents()
        row = rows.get(s["id"]) or {}
        if row.get("kind") == "background" and row.get("id") and core.pid_alive(row.get("pid")):
            ok, detail = launchers.close(root, {"id": s["id"], "launcher": "claude-bg", "handle": row["id"]})
            registry.journal(root, "stray-stopped", session=s["id"], handle=row["id"], heir=mark.get("heir"),
                             ok=ok, detail=detail[:200])
            if ok:
                registry.closed(root, s["id"], "its continuation was not needed")
                launchers.forget_run_files(root, s["id"])
            out.append({"session": s["id"], "change": "a continuation that was not needed was stopped"})
        if core.now_ts() - float(mark.get("ts") or 0) >= STRAY_SECONDS:
            registry.set_fields(root, s["id"], stray=None)
    return out


def _await_bg(root, sid: str, expect: str, cfg: dict, sleep=time.sleep) -> None:
    """Before a session that ended is continued: when the user typed `/bg` into it, Claude Code goes on in
    a background session of its own, and that session takes the position when it reports (moved_here).
    `/bg` and `/exit` end a session with the same reason, `prompt_input_exit`; what tells them apart is the
    job Claude Code made for `/bg` (moved_to). When there is one, the continuation waits for that session
    instead of starting a second one beside it, for as long as a session may take to start. Should it never
    report, the continuation goes ahead."""
    h = (registry.get(root, sid) or {}).get("handover") or {}
    if h.get("id") != expect or h.get("kind") != "continue" or h.get("stage") != "scheduled":
        return
    short = moved_to(sid, float(h.get("ts") or 0) - BG_LOOKBACK_SECONDS)
    if not short:
        return
    registry.journal(root, "handover-deferred", session=sid, job=short,
                     why="the user typed /bg: Claude Code goes on in background session %s, which takes the "
                         "position when it reports" % short)
    deadline = time.time() + float(cfg["handover_wait_seconds"])
    while time.time() < deadline:
        rec = registry.get(root, sid) or {}
        if rec.get("state") == "retired" or (rec.get("handover") or {}).get("id") != expect:
            return
        sleep(0.25)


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
    UserPromptSubmit hook keeps the text, and it reaches the successor (hooks.prompt_submit).

    A session Claude Code started itself for the user's `/bg` comes before a continuation: the continuation
    waits for it (_await_bg), and gives way when that session reports while it is under way (_void)."""
    if delay:
        time.sleep(float(delay))
    cfg = core.load_config(root)
    pos = table_mod.load(root).get(core.ASSISTANT)
    _await_bg(root, sid, expect, cfg)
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
        if _voided(root, sid, token):
            return _void(root, sid, token, None)
        return _undo(root, sid, token, launchers.STILL_RUNNING, None)
    if _voided(root, sid, token):
        return _void(root, sid, token, None)
    run = launchers.run_bg(root, pos, token, _first_prompt(kind, sid), resume=None if kind == "limit" else sid,
                           carry={"convert": "fork", "continue": "flags"}.get(kind))
    if not run["ok"]:
        if _voided(root, sid, token):
            return _void(root, sid, token, run)
        return _undo(root, sid, token, launchers.classify("claude-bg", run["rc"], run["detail"]), run)
    if run["handle"]:
        registry.set_fields(root, token, handle=run["handle"])
    new = _await_start(root, sid, token, run, float(cfg["handover_wait_seconds"]))
    if new is VOID:
        return _void(root, sid, token, run)
    if new is None:
        return _undo(root, sid, token, "never-started", run)
    return _finish(root, old, new, kind, cfg, run)


def _voided(root, sid: str, token: str) -> bool:
    """Whether the position went elsewhere while a handover from `sid` under spawn `token` was under way:
    `sid` was retired, and not in favor of the session this handover started. That is the session Claude
    Code went on in after the user's `/bg`, which reported in between (moved_here)."""
    old = registry.get(root, sid)
    if old is None:
        return True
    if old.get("state") != "retired":
        return False
    return (registry.current(root, sid) or {}).get("spawn") != token


def _await_start(root, sid, token, run, seconds):
    """Wait for the SessionStart of the session that takes over, which shows that the plugin's hooks run in
    it. Returns its record, None when it never came, or VOID when the position went elsewhere meanwhile.
    The record is that of `sid` itself when Claude Code continued the session in place."""
    deadline = time.time() + seconds
    name = launchers.session_name(core.ASSISTANT, token)
    while True:
        if _voided(root, sid, token):
            return VOID
        cur = registry.current(root, token)
        if cur and cur.get("spawn") == token and not cur.get("pending") and cur.get("state") == "live":
            return cur
        if cur and cur.get("pending"):           # its real ID, if Claude Code lists the session already
            row = launchers.locate(launchers.agents().values(), run.get("copy") or run.get("handle"), name)
            if row and row["sessionId"] != sid:
                registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                               handle=row.get("id") or run.get("handle"))
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def _finish(root, old: dict, new: dict, kind: str, cfg: dict, run=None) -> bool:
    sid = old["id"]
    view, left = None, []
    if new["id"] == sid:
        # Claude Code continued the session in place: the same session, now a background session. Its
        # SessionStart took the spawn's entry in and ended the handover there (registry.absorb).
        def settle(s):
            if s.get("state") != "retired":
                s.update(handover=None, successor=None, handover_failed=None)
        registry.change(root, sid, settle)
    else:
        with core.locked(core.state(root) / "route"):
            if _voided(root, sid, new.get("spawn") or ""):
                moved = False                    # the session `/bg` started took the place in this very moment
            else:
                moved = bool(registry.supersede(root, sid, new["id"], REASONS[kind], takes_over=None))
        if not moved:
            return _void(root, sid, new.get("spawn") or "", run or {"ok": True, "handle": new.get("handle")})
        if kind == "limit":
            # the predecessor is a background session; its conversation remains, and it is not brought back
            registry.set_fields(root, sid, closed_reason="handed over")    # before its SessionEnd reports the stop
            # Stopped, and no more: the assistant is the session the user talks to, and what it started
            # may be the user's. A position session's close also ends what is left of its process tree.
            ok, detail = launchers.close(root, old)
            registry.closed(root, sid, "handed over")
            launchers.forget_run_files(root, sid)
            registry.journal(root, "close", session=sid, position=core.ASSISTANT, ok=ok, detail=detail[:200])
            left = _left_by(old) if ok else []
        elif kind == "convert":
            # The view was opened when the session asked to move (request_background), which is when the
            # session could still tell the user what had and had not been opened. It follows the move.
            view = ((registry.get(root, sid) or {}).get("view") or {}).get("how")
        else:                                    # a copy continues a session whose process is gone
            left = launchers.left_behind(old)
    registry.journal(root, "handover", kind=kind, session=new["id"], successor_of=sid, handle=new.get("handle"),
                     in_place=new["id"] == sid, **({"view": view} if kind == "convert" else {}))
    if new["id"] != sid:
        if left:
            tell_left_behind(root, sid, new["id"], left)
        carried_to_mail(root, sid, new["id"])    # a prompt typed during the switch that nobody carried over
    return True


def _left_by(old: dict) -> list:
    """What a predecessor that was stopped just now left running (launchers.left_behind). Its own process
    is waited for first, and what Claude Code is still ending itself gets a moment to leave; nothing is
    waited for when nothing carries the session's mark."""
    if not launchers.left_behind(old):
        return []
    main, deadline = old.get("pid"), time.time() + launchers.STOP_WAIT_SECONDS
    while main not in launchers._lineage() and core.pid_alive(main) and time.time() < deadline:
        time.sleep(0.1)
    time.sleep(launchers.REAP_GRACE_SECONDS)
    return launchers.left_behind(old)


def process_line(x: dict) -> str:
    return "  - pid %s: `%s`" % (x.get("pid"), x.get("cmd") or x.get("comm") or "?")


def tell_left_behind(root, old: str, heir: str, left: list) -> None:
    """Tell the session that took the assistant position over what its predecessor left running. After a
    handover to another session ID no session owns the background commands the predecessor started: Claude
    Code carries them over to a session's own next process only [docs: agent-view]. Nothing is ended by
    script here, because the assistant is the session the user talks to and what it started may be the
    user's. So the successor is told, with process ID and command, tells the user, and ends one on the
    user's word. It is kept on the predecessor's record, from which the position brief names what is still
    running at every later start of a session (still_running)."""
    registry.set_fields(root, old, left_behind=left)
    registry.journal(root, "left-running", session=old, position=core.ASSISTANT, heir=heir,
                     processes=[{"pid": x["pid"], "comm": x["comm"]} for x in left[:20]])
    body = ("Session %s of the assistant position, which this session took over from, has ended, and %d "
            "process(es) it had started are still running:\n\n%s\n\nNo session owns them any more: Claude Code "
            "carries a session's background commands over to that same session's next process only. Scripts "
            "end none of them, because they may be the user's. Tell the user in a sentence or two what is "
            "still running. End one only when the user says so, with `kill <pid>`, after checking that it is "
            "still the same process (`ps -o pid,lstart,args -p <pid>`). The position brief names what is "
            "still running at every later start of a session."
            % (old, len(left), "\n".join(process_line(x) for x in left)))
    try:
        mail = mailbox.send(root, core.HR, None, core.ASSISTANT,
                            "Processes the previous session of the assistant left running", body, type="notice")
        mailbox.assign(root, mailbox.find(root, mail["id"])[0], heir)
    except core.AsterismError:
        pass


def still_running(root) -> list:
    """What earlier sessions of the assistant left running and that still runs: the same processes, not
    later ones that got their process IDs."""
    out = []
    for s in registry.sessions(root, position=core.ASSISTANT):
        for x in s.get("left_behind") or []:
            if isinstance(x, dict) and launchers._same(x.get("pid"), x.get("start")):
                out.append(x)
    return out


def _void(root, sid: str, token: str, run) -> bool:
    """The position went elsewhere while this handover was under way: the user typed `/bg`, and the session
    Claude Code went on in reported in between and took the place (moved_here). What this handover started
    is stopped and nothing of it is left. Nothing failed, so nothing is counted, recorded or told. Always
    returns False."""
    with core.locked(core.state(root) / "route"):
        heir = registry.current(root, sid) or {}
        ent = registry.get(root, token)
        if ent and ent.get("pending"):
            mailbox.repoint(root, core.ASSISTANT, token, heir.get("id") or sid)
            registry.remove(root, token)
    handle, stopped = (run or {}).get("copy") or (run or {}).get("handle"), None
    if run and run.get("ok") and handle:
        stopped, _ = launchers.close(root, {"id": sid, "launcher": "claude-bg", "handle": handle})
        for s in registry.sessions(root, position=core.ASSISTANT):
            if s.get("state") == "retired" and s.get("handle") == handle and s.get("stray"):
                registry.closed(root, s["id"], "its continuation was not needed")
    launchers.forget_run_files(root, sid, token=token)
    registry.journal(root, "handover-void", session=sid, heir=heir.get("id"), handle=handle, stopped=stopped)
    return False


def _failed_notice(root, kind: str, cause: str, run, failures: int, cfg: dict):
    """(subject, body) of the notice for a handover that did not come about. It says what happened, what
    holds now, and what there is to do, in the terms of a `claude --bg` session: no tab, no window."""
    run = run or {}
    short = run.get("copy") or run.get("handle")
    what = {"limit": "The assistant could not hand over to a new session at the context limit",
            "convert": "The assistant could not be turned into a background session",
            "continue": "The assistant could not go on as a background session after its process ended"}
    subject = what.get(kind, what["limit"])
    said = (" ".join(str(run.get("detail") or "").split()))[:300]
    happened = {
        "never-started": "`claude --bg` reported that it had started the session%s, and the session's "
                         "SessionStart did not arrive within %d seconds, so it is not known to run with the "
                         "plugin's hooks. It was stopped again"
                         % (" (short ID %s)" % short if short else "", int(float(cfg["handover_wait_seconds"]))),
        "workspace-not-trusted": "Claude Code refuses to start a background session in a workspace that was "
                                 "never trusted",
        "command-not-found": "the `claude` command was not found",
    }.get(cause, "`claude --bg` failed%s%s" % (" with exit code %s" % run["rc"] if run.get("rc") is not None else "",
                                              ": %s" % said if said else ""))
    now = {"limit": "This session keeps the assistant position, with its mail and open tasks, and nothing of the "
                    "attempt is left. Nothing has to be done: the handover is tried again at the end of a later "
                    "turn, not before %d seconds have passed, and Claude Code compacts on its own near the limit "
                    "meanwhile." % int(launchers.retry_wait(cfg, failures)),
           "convert": "This session keeps the assistant position as it is, and nothing of the attempt is left. "
                      "`asterism assistant background` tries again.",
           "continue": "That session stays ended, with its conversation kept, and nothing of the attempt is left. "
                       "Its mail and open tasks wait for the next session of the assistant: `asterism assistant "
                       "start` opens one, and `asterism assistant resume-bg <session ID>` tries this "
                       "continuation again."}
    look = {"never-started": "Should it happen again: `claude agents --json --all` lists the job%s with its state"
                             "%s. It was recorded as a problem in Asterism itself (`asterism issue list`); whether "
                             "to report it is the user's decision."
                             % (" %s" % short if short else "",
                                ", and `claude logs %s` shows what it printed" % short if short else ""),
            "workspace-not-trusted": launchers.remedy(root, "claude-bg", cause),
            "command-not-found": launchers.remedy(root, "claude-bg", cause),
            }.get(cause, "It was recorded as a problem in Asterism itself (`asterism issue list`); whether to "
                         "report it is the user's decision.")
    return subject, "%s: %s.\n\n%s\n\n%s" % (subject, happened, now.get(kind, now["limit"]), look)


def _undo(root, sid: str, token: str, cause: str, run) -> bool:
    """The session that was to take over did not start: the predecessor keeps the position and its mail,
    and nothing of the attempt is left. Always returns False."""
    with core.locked(core.state(root) / "route"):
        ent = registry.current(root, token)      # under its real ID, if Claude Code listed it meanwhile
        if ent and (ent["id"] == sid or ent.get("spawn") != token):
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
        try:
            subject, body = _failed_notice(root, kind, cause, run, n, core.load_config(root))
            mailbox.send(root, core.HR, None, core.ASSISTANT, subject, body, type="notice")
        except core.AsterismError:
            pass
    return False


def _sweep_carried(root) -> list:
    """Prompts that were kept during a handover and that nobody passed on: the process that was to do it is
    gone. They reach the session that holds the position as mail, as they would have (carried_to_mail).
    `hr sync` runs this."""
    out = []
    for f in core.run_dir(root).glob("carry-*.json"):
        sid = f.name[len("carry-"):-len(".json")]
        rec = registry.get(root, sid)
        try:
            young = core.now_ts() - f.stat().st_mtime < CARRY_WAIT_SECONDS + OVERDUE_SECONDS
        except OSError:
            continue
        if young or (rec and handing_over(rec)):
            continue
        heir = registry.current(root, sid) or holder(root) or {}
        n = carried_to_mail(root, sid, heir.get("id") or sid, wait=0)
        core.unlink(f)
        out.append({"session": sid, "change": "%d prompt(s) kept during a handover were passed on as mail" % n})
    return out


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
    return out + settle_strays(root) + _sweep_carried(root)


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
    from . import hr                             # hr imports this module
    hr.look(root)                                # a process that is gone is not announced as running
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
