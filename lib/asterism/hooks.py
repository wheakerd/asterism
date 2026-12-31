"""Claude Code hook handlers, called from hooks/hooks.json as `asterism hook <event>` with JSON on stdin.

When the project has no position table, every handler does nothing.

Who a session is (docs/design.md 4.2 and 4.4): its session ID is looked up in the registry. A session that is
not there and carries a spawn token (ASTERISM_SPAWN, from the settings file of a spawn) takes the place the
launcher registered for that token. A session with neither is one the user opened.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import time

from . import assistant, core, courier, issue, launchers, lifecycle, mailbox, registry, table as table_mod


def _out(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _context(event: str, text: str) -> None:
    _out({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


REGISTRATION_WAIT_SECONDS = 15    # how long the mail waiter waits for session-start, which runs beside it
BUSY_PROBE_SECONDS = 15           # how long mail may wait for a session the registry calls busy before the mail
                                  # waiter asks `claude agents --json` whether its turn is really still running
REFUSALS_KEPT = 8                 # how many refused tool calls of a session are kept for its superior
SAID_CHARS = 1500                 # how much of a session's last message its superior is told


def _identify(root, data):
    sid = data.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")
    rec = registry.get(root, sid) if sid else None
    job = _job_id()
    if rec and job and rec.get("launcher") == "current" and rec.get("kind") == "interactive":
        # A session the user opened in a terminal, seen here as a background session: the same session,
        # continued in the background after its process had ended. The terminal it was opened in is no
        # longer its own, and the assistant is from now on a background session with a short ID, which
        # scripts can stop and resume (docs/design.md 4.4). A background session that registered itself
        # as one, which the user dispatched, stays the user's: scripts never stop it.
        fields = {"kind": "background", "orca_handle": None, "orca_tty": None}
        if rec.get("position") == core.ASSISTANT:
            fields.update(launcher="claude-bg", handle=job)

        def turn(s):                              # once: two hooks of one start see it side by side
            if s.get("launcher") != "current" or s.get("kind") != "interactive":
                return False
            s.update(fields)
            return True
        news = registry.change(root, sid, turn)
        rec = registry.get(root, sid) or rec
        if news:
            registry.journal(root, "became-background", session=sid, position=rec.get("position"), handle=job)
    return sid, (rec or {}).get("position") or os.environ.get("ASTERISM_POSITION"), rec


def _job_id():
    """The short ID of this background session, which `claude stop` takes: the name of its job directory
    (CLAUDE_JOB_DIR, set in background sessions only). None in an interactive session."""
    job = os.environ.get("CLAUDE_JOB_DIR")
    return os.path.basename(job.rstrip("/")) or None if job else None


def _moved_from():
    """The session this background session was made from when the user typed `/bg`, or None. Claude Code
    records it as `movedFromSessionId` in the job's `state.json` (measured on 2.1.352). The files of a job
    are not a stable interface [docs: agent-view], so this is a hint: when it is absent, the session
    registers as a session of its own, as it did before."""
    job = os.environ.get("CLAUDE_JOB_DIR")
    if not job:
        return None
    data = core.read_json(os.path.join(job, "state.json"), None)
    moved = data.get("movedFromSessionId") if isinstance(data, dict) else None
    return moved if isinstance(moved, str) and moved else None


def _claim_assigned(root, position, sid, how):
    """Claim the mail the courier assigned to this session. `how` says where the session gets it: at its
    start, with a prompt, between two tool calls, at the end of its turn, or from its mail waiter. New mail
    is something to go on with, so what was said to a session that had nothing to go on with (the nudge)
    is over."""
    out = []
    for m in mailbox.listing(root, position, "new"):
        if m["to"].get("session") == sid:
            c = mailbox.claim(root, m, sid)
            if c:
                out.append(c)
                registry.journal(root, "claim", mail=c["id"], session=sid, position=position, how=how)
    if out and (registry.get(root, sid) or {}).get("nudge"):
        registry.set_fields(root, sid, nudge=None)
    return out


def _auto_ack(root, position, sid) -> None:
    """A turn that ended normally has read the mail delivered during it, so that mail counts as acknowledged."""
    for m in mailbox.listing(root, position, "cur"):
        if m.get("claimed_by") == sid and m.get("state") == "delivered":
            try:
                mailbox.ack(root, m["id"], sid)
            except core.AsterismError:
                pass


def brief(root, position: str, sid: str, source: str) -> str:
    """The position brief injected into a session. Written as statements."""
    tbl = table_mod.load(root)
    pos = tbl.get(position)
    lines = ["This project uses the Asterism position-based workflow (project root: %s). Positions work together "
             "through separate sessions and mail, not through subagents." % root,
             "Position of this session: %s. Superior: %s. Duties: %s"
             % (pos.name, pos.parent or "none", pos.duty or "(not filled in)")]
    kids = tbl.children(position)
    if kids:
        lines.append("Subordinate positions:")
        for k in kids:
            n = len([s for s in registry.sessions(root, position=k.name) if registry.eligible(s)])
            lines.append("  - %s: %s (%d sessions in service, limit %s)"
                         % (k.name, k.duty, n, k.cap if k.cap is not None else "none"))
    lines.append("Mail only goes between direct superiors and subordinates. Send: `asterism mail send --to "
                 "<position> --subject <subject> --body \"<text>\"`. Reply to the superior: `asterism mail reply "
                 "<mail id> --body \"<text>\"`. The text goes into the command itself; `--body-file <file>` reads "
                 "a longer one from a file. %s What has arrived so far: `asterism mail inbox`. Open tasks: "
                 "`asterism mail open`. The asterism-* skills describe each feature." % mailbox.AFTER_SENDING)
    tasks = mailbox.open_tasks(root, position, sid)
    if tasks:
        lines.append("Open tasks (full text with `asterism mail show <id>`):")
        lines += ['  - %s "%s" from %s' % (m["id"], m["subject"], m["from"].get("position")) for m in tasks]
    if position == core.ASSISTANT:
        st = assistant.status()
        me = registry.get(root, sid) or {}
        if me.get("state") == "retired" and me.get("successor"):
            lines.append("This session no longer holds the assistant position. %s Prompts typed here are not "
                         "the assistant's; tell whoever types here where it is." % assistant.where(root, me))
        elif st["background"]:
            lines.append("This session is a background session, hosted by Claude Code's supervisor. The user "
                         "opens it with `asterism assistant start`. Nobody has to type `/bg` or `/clear`: when "
                         "context usage reaches the threshold, the end of the turn asks for a handoff note, "
                         "written with `asterism assistant handoff write`, and a new session then takes the "
                         "position over by itself.")
        else:
            lines.append("This session is interactive, not a background session. It works as it is: Claude Code "
                         "compacts on its own near the limit, and if its terminal is closed while work is "
                         "pending, it goes on as a background session by itself. `asterism assistant "
                         "background` turns it into a background session now, with nobody typing `/bg`; run it "
                         "when the user wants the assistant in the background.")
        note = assistant.handoff_read(root, position)
        if note and source in ("clear", "compact", "startup", "resume", "fork"):
            lines += ["Handoff note left by the previous stretch of this conversation:", note]
        left = assistant.still_running(root)
        if left:
            lines.append(assistant.LEFT_RUNNING % "\n".join(assistant.process_line(x) for x in left))
        problems = issue.pending(root)
        if problems:
            lines.append("Asterism recorded %d problem(s) in itself that nobody has looked at (`asterism issue "
                         "list`). The asterism-issue skill says how to draft a report. Whether to file it is "
                         "the user's decision, and only the user can send it." % problems)
    elif source == "compact":
        lines.append("This session has just been compacted. Under the workflow's rules it retires once the tasks "
                     "it holds are finished, and it takes no new ones.")
    if position != core.ASSISTANT and (registry.get(root, sid) or {}).get("launcher") in launchers.NAMES:
        lines.append(ENDS_WITH_IT)
    if position != core.ASSISTANT and _unattended(root, registry.get(root, sid)):
        lines.append(UNATTENDED_BRIEF % (pos.parent or "the superior"))
    return "\n".join(lines)


# Said to a session that scripts start and close (docs/design.md 3.5).
ENDS_WITH_IT = ("A background command this session starts ends with the session, which is closed when its work is "
                "over. What has to keep running after it (a server another position will use) has to be started "
                "detached, `nohup setsid <command> >/dev/null 2>&1 &`, and named in the reply.")


UNATTENDED_BRIEF = ("This session runs unattended: nobody is there to answer a permission prompt, so a tool call "
                    "that would need approval is refused instead of asked, and nothing waits. When that happens, "
                    "go on without it if the task can be done another way. If it cannot, tell the superior "
                    "position (%s) by mail exactly what is needed: the tool, the exact command or path, and why. "
                    "That mail is never refused: `asterism` commands are allowed in this session, and the text "
                    "goes into the command itself (`asterism mail reply <task id> --body \"<text>\"`), so no file "
                    "has to be written for it. This session has no user. Where a refusal says to tell the user, "
                    "or to stop, that means: tell the superior by mail. Writing that mail is not a retry of the "
                    "refused call, and nobody reads what is only written in this conversation.")


def _unattended(root, rec) -> bool:
    """Whether this is a session scripts spawned in a project where such a session refuses what would be a
    permission prompt. A session the user opened is never one, and neither is the assistant."""
    return bool(rec and rec.get("launcher") in launchers.NAMES and rec.get("position") != core.ASSISTANT
                and launchers.unattended(root)["mode"] == "deny")


def session_start(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not sid:
        return 0
    source = data.get("source") or "startup"
    pid = int(os.environ.get("CLAUDE_PID") or os.getppid())
    job = _job_id()
    fields = {"state": "live", "pid": pid, "pid_start": (core.PROCS.stat(pid) or {}).get("start"),
              "cwd": data.get("cwd"),
              "transcript": data.get("transcript_path"), "kind": "background" if job else "interactive",
              "pending": False, "closed_reason": None, "close_id": None, "closing_ts": None, "waking": None,
              # the session's own job directory, as its own environment names it: what is left of the session
              # when it is closed is found by it (launchers.reap)
              "job_dir": os.environ.get("CLAUDE_JOB_DIR") or None,
              # The session is here: whatever resume was tried before, it came back (launchers._resume_failed).
              "resume_failures": 0, "resume_copy": None, "failed_before": None, "resuming": None,
              "stopping": None, "nudge": None}
    token, moved_from = os.environ.get("ASTERISM_SPAWN"), None
    if rec is not None and token and job:
        # A session the registry knows, running a spawn it does not know it for: Claude Code continued an
        # assistant the user had opened in place, as a background session (assistant.handover_run).
        rec = registry.absorb(root, token, sid, handle=job) or rec
    held_by = registry.current(root, token) if rec is None and token else None
    # Activity is the hooks' own bookkeeping (UserPromptSubmit, Stop). It is only set here for a session whose
    # process had ended: one that scripts spawned or resumed with a prompt is `starting` and already busy with
    # it, and a compaction in the middle of a turn does not end the turn.
    if (rec or held_by or {}).get("state") in ("closing", "closed", "retired"):
        fields["activity"] = "idle"
    if held_by is not None:
        # A session that scripts spawned, here under an ID the registry has not seen: a background session,
        # whose ID Claude Code assigned, or the session after /clear, or a copy Claude Code made on resume.
        # It takes the place registered for its spawn token, and the mail held for that place.
        took = dict(fields, handle=job) if job and held_by.get("launcher") == "claude-bg" else fields
        rec, how = registry.adopt(root, token, sid, reason="cleared by /clear" if source == "clear" else
                                  "continued as another session (%s)" % source, **took)
        if rec is None:
            return 0          # the spawn's session is alive as another process: this one only inherited the token
        position = rec["position"]
    elif rec is None:
        prev = None
        if source == "clear":       # /clear: same process, new session ID; inherit the old position and tasks
            same = [s for s in registry.sessions(root) if s.get("pid") == pid and s["id"] != sid
                    and s.get("closed_reason") == "clear"]
            prev = sorted(same, key=lambda s: s.get("updated", ""))[-1] if same else None
        if prev:
            position = prev["position"]
            fields.update(launcher=prev.get("launcher"), handle=prev.get("handle"), successor_of=prev["id"],
                          stationed=prev.get("stationed", False))
            registry.set_fields(root, prev["id"], state="retired", retiring=True, successor=sid,
                                retire_reason="cleared by /clear")
            mailbox.repoint(root, position, prev["id"], sid)
        elif job and (token or os.environ.get("ASTERISM_POSITION")):
            # A background session that carries a position and that the registry does not know (its entry was
            # dropped as never started, or the registry was reset). Only a spawn's settings file sets these
            # variables, so it is a session scripts spawned, never one the user opened.
            fields.update(launcher="claude-bg", handle=job, spawn=token)
        else:
            # A session the user opened: the assistant, unless the user named a position. Scripts neither
            # close nor wake it, and no terminal handle is taken from the environment: a background session
            # inherits the Orca markers of an unrelated terminal (docs/design.md 9, item 18).
            position = position or core.ASSISTANT
            fields.update(launcher="current", handle=None)
            moved = registry.get(root, _moved_from() or "") if job and position == core.ASSISTANT else None
            if moved and assistant.moved_place(root, moved):
                # The user typed `/bg`: Claude Code ended that session and goes on in this one, a background
                # session under a new ID (measured, docs/design.md 9.3). It takes the place and the mail.
                fields.update(launcher="claude-bg", handle=job)
                moved_from = moved["id"]
    if position not in table_mod.load(root).positions:
        return 0
    if (fields.get("launcher") or (rec or {}).get("launcher")) == "current":
        # The Orca terminal of a session the user opened, only when it is certainly this session's own
        # (core.own_orca_terminal). It is looked at again at every start: after /clear, after a resume in
        # another terminal. A background session never has one.
        own = None if job else core.own_orca_terminal()
        fields.update(orca_handle=own[0] if own else None, orca_tty=own[1] if own else None)
    if rec and rec.get("state") == "retired":
        fields.pop("state")                       # a retired session that someone reopens stays retired
    rec = registry.register(root, sid, position, **fields)
    if moved_from:
        # Under the courier's lock, which a continuation of that session takes when it begins: whichever of
        # the two reports first, this session ends up with the position and the mail, and what the
        # continuation started is not left running (assistant.moved_here, docs/design.md 5.5).
        with core.locked(core.state(root) / "route"):
            took, strays = assistant.moved_here(root, moved_from, sid)
        if took:
            rec = took
            if strays:
                assistant.strays_schedule(root)
        else:                                     # the place went elsewhere in this very moment
            rec = registry.set_fields(root, sid, launcher="current", handle=None) or rec
    if rec.get("launcher") in launchers.NAMES:
        registry.hold_clear(root, position)       # a session that scripts started has shown up: starts work again
        spawn = rec.get("spawn")
        if spawn and not launchers.settings_path(root, spawn).exists():
            # its settings file was removed with an entry that was given up on; a resume reads it again
            launchers.build_settings(root, position, spawn, rec.get("launcher"))
    if source == "compact" and position != core.ASSISTANT:
        registry.set_fields(root, sid, compacted=True, retiring=True, retire_reason="compacted")
        registry.journal(root, "retiring", session=sid, position=position, reason="compacted")
    try:
        courier.route_all(root, self_sid=sid)
    except core.AsterismError:
        pass
    text = brief(root, position, sid, source)
    mails = _claim_assigned(root, position, sid, "start")
    if mails:
        text += "\n\nNew Asterism mail:\n\n" + "\n\n".join(mailbox.render(m) for m in mails)
    _context("SessionStart", text)
    return 0


def _block_prompt(reason: str) -> int:
    """Refuse a prompt and tell the user why. Claude Code shows the reason, with the prompt, to the user."""
    _out({"decision": "block", "reason": reason})
    return 0


def _assistant_prompt(root, sid, rec, data):
    """A prompt reached a session of the assistant that is giving the position away, or has. Returns
    whether the prompt was refused (docs/design.md 5.4, 5.5).

      - The handover is only planned: the prompt calls it off, and the session goes on as before.
      - The session that takes over has been started: this one must not take the prompt, or the two would
        part ways. The prompt is refused and its text kept, and the user is told. `asterism assistant start`
        hands it to the successor as a prompt, or the successor is told about it by mail.
      - The session no longer holds the position: the user is told where the assistant is."""
    h = rec.get("handover") or {}
    token = os.environ.get("ASTERISM_SPAWN")
    if token and _job_id() and h.get("stage") == "switching" and h.get("successor") == token:
        # The session the position is moving to is this very session: Claude Code continued it in place, as
        # a background session, and this is the first prompt it was started with, not something typed into
        # a session that is giving the position away. Its SessionStart takes the spawn's entry in; should
        # that not have happened, it happens here. In version 0.7.0 this prompt was kept and refused, and
        # the session did not go on with its work (docs/design.md 9.5).
        rec = registry.absorb(root, token, sid, handle=_job_id()) or registry.get(root, sid) or rec
        h = rec.get("handover") or {}
    if h.get("stage") == "scheduled":
        if assistant.handover_cancel(root, sid, "a prompt reached the session"):
            return False
        rec = registry.get(root, sid) or rec     # it began at this very moment
    text = data.get("prompt")
    if assistant.handing_over(rec):
        with core.locked(core.state(root) / "route"):
            # Under the courier's lock, which the end of the handover takes too: either the prompt is kept
            # here before the position has moved, and whatever finishes the handover finds it, or the
            # position has moved by now and the user is told where to.
            rec = registry.get(root, sid) or rec
            if assistant.handing_over(rec):
                if isinstance(text, str) and text.strip():
                    assistant.carry_prompt(root, sid, text)
                    registry.journal(root, "prompt-kept", session=sid)
                _block_prompt("Asterism: the assistant is moving to another session right now (%s), so this "
                              "session did not take the prompt. It is kept: `asterism assistant start` passes it "
                              "on when it follows the assistant there, and otherwise the new session is told "
                              "about it." % (h.get("reason") or "handover"))
                return True
        if rec.get("state") != "retired":
            return False                         # the handover was undone just now: this session keeps the position
    if rec.get("state") == "retired" and rec.get("successor"):
        _block_prompt("Asterism: this session no longer holds the assistant position, and the prompt was not "
                      "processed. %s" % assistant.where(root, rec))
        return True
    return False


def prompt_submit(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    if position == core.ASSISTANT and _assistant_prompt(root, sid, rec, data):
        return 0
    if rec.get("state") == "closing":
        # A prompt reached a session whose close is scheduled: it is taken up again, and that close finds
        # the session live and stops nothing.
        registry.take_up(root, sid, activity="busy")
    elif rec.get("state") == "closed":
        registry.set_fields(root, sid, state="live", activity="busy", closed_reason=None)   # evidently running
    registry.set_fields(root, sid, activity="busy", nudge=None)      # a prompt is something to go on with
    mails = _claim_assigned(root, position, sid, "prompt")
    if mails:
        _context("UserPromptSubmit", "New Asterism mail:\n\n" + "\n\n".join(mailbox.render(m) for m in mails))
    return 0


def stop(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    cfg = core.load_config(root)
    # The transcript is written a moment after the turn's last message, so the hook waits for it: without
    # that, what it records is one request behind (docs/design.md 2.1, 9.5).
    tokens, limit, pct, whole = lifecycle.reading(root, cfg, sid, data, settle=lifecycle.SETTLE_SECONDS)
    fields = {"activity": "idle"}
    if rec.get("state") == "closed":
        fields.update(state="live", closed_reason=None)     # its own hook runs, so it is running
    if pct is not None:
        fields.update(ctx_pct=pct, ctx_tokens=tokens)
    if tokens is not None and not rec.get("ctx_first"):
        # The context after its first turn: what the brief alone takes. From a reading that has the turn's
        # last request; when the transcript did not get there in time, from the end of the next turn, by
        # which even a reading that is one request behind includes the whole first turn.
        if whole or rec.get("ctx_seen"):
            fields["ctx_first"] = tokens
        else:
            fields["ctx_seen"] = True
    over = pct is not None and pct >= float(cfg["retire_pct"])
    is_assistant = position == core.ASSISTANT
    if not is_assistant and (over or rec.get("compacted")) and not rec.get("retiring"):
        reason = "context usage %s%%" % pct if over else "compacted"
        fields.update(retiring=True, retire_reason=reason)
        registry.journal(root, "retiring", session=sid, position=position, reason=reason)
    rec = registry.set_fields(root, sid, **fields) or rec
    _auto_ack(root, position, sid)
    try:
        courier.route_all(root, self_sid=sid)
    except core.AsterismError:
        pass
    close, close_id, tasks = False, None, []
    # What follows is decided under the courier's lock. Mail is assigned to this session either before this
    # point, and then it is claimed here and the session goes on, or after it, and then the courier sees
    # what was decided here: a session that is `closing` gets no mail (docs/design.md 3.5).
    with core.locked(core.state(root) / "route"):
        mails = _claim_assigned(root, position, sid, "stop")
        now = registry.get(root, sid) or rec
        if mails or is_assistant or now.get("activity") == "busy":
            pass      # mail to go on with; the user's session; or its waiter just woke it
        elif mailbox.open_tasks(root, position, sid):
            tasks = mailbox.open_tasks(root, position, sid)      # a task is not over: see _idle_with_task
        else:
            scripted = rec.get("launcher") in launchers.NAMES     # scripts never close a session the user opened
            if rec.get("retiring"):
                registry.retire(root, sid, rec.get("retire_reason") or "retirement condition met")
                close = scripted
            elif scripted and not registry.is_stationed(root, rec) \
                    and table_mod.load(root).get(position).after != "keep":
                closing = registry.mark_closing(root, sid, "task finished")
                if closing:
                    close, close_id = True, closing["close_id"]
                    registry.journal(root, "closing", session=sid, position=position, reason="task finished")
            # otherwise the user's own, stationed, or the table says keep: it stays open
    if mails:
        registry.set_fields(root, sid, activity="busy")
        _out({"decision": "block", "reason": "New Asterism mail has arrived; keep going with it:\n\n"
              + "\n\n".join(mailbox.render(m) for m in mails)})
        return 0
    if is_assistant:
        return _assistant_turn_end(root, cfg, sid, rec, tokens, pct, over)
    if tasks:
        return _idle_with_task(root, sid, position, registry.get(root, sid) or rec, tasks, data)
    if close:
        launchers.schedule_close(root, sid, close_id)     # outside the lock: the close ends with a delivery pass
    return 0


def _refused(rows) -> str:
    return "\n".join("  - %s: %s (%s)" % (r.get("tool"), r.get("what") or "(no command or path on record)",
                                          r.get("how")) for r in rows)


def _idle_with_task(root, sid, position, rec, tasks, data) -> int:
    """The turn of a position session has ended while it holds a task it has not answered.

    That is in order while something is on its way to it: the reply to a task it sent, or the end of a
    background command it started (Claude Code wakes the session then; the Stop hook's input lists those as
    `background_tasks`). With neither, nothing will ever wake it, and what it wrote in its own conversation
    is read by nobody: its superior only gets mail. This is how a session that was refused a tool call left
    its task open in the real-session runs (docs/design.md 9.4). A task must not stay open silently:

      1. Once, the session is told so, with the exact command, and its turn goes on (`decision: "block"`).
      2. When its turn ends again in the same way and it wrote nothing to its superior, the superior is told
         by a notice: which task, what the session was refused, as the journal has it, and the last thing
         the session said. Nothing depends on the model for that.

    New mail, or a prompt, starts this over (_claim_assigned, prompt_submit)."""
    if rec.get("launcher") not in launchers.NAMES:
        return 0                                  # a session the user opened: the user is there
    if mailbox.sent_open(root, position, sid) or data.get("background_tasks") or data.get("session_crons"):
        return 0                                  # a reply, or the end of its own background work, wakes it
    tbl = table_mod.load(root)
    pos = tbl.positions.get(position)
    task = tasks[0]
    sender = (task.get("from") or {}).get("position")
    boss = sender if sender in tbl.positions and sender != core.HR else (pos.parent if pos else None)
    nudge, refused = dict(rec.get("nudge") or {}), list(rec.get("refusals") or [])
    if not nudge.get("asked"):
        registry.set_fields(root, sid, nudge={"asked": core.iso()}, activity="busy")
        registry.journal(root, "nudge", session=sid, position=position, task=task["id"], refusals=len(refused))
        _out({"decision": "block", "reason":
              "This turn is ending while task %s (\"%s\", from %s) is still open, and nothing is on its way to "
              "this session: it has no task out with another position and no background command running. "
              "Nothing wakes a session in that state, and what is written in this conversation is read by "
              "nobody: the superior position only gets mail.%s\n\nWhichever applies:\n"
              "- The task is done, or it cannot be done: `asterism mail reply %s --body \"<text>\"`, with the "
              "result, or with exactly what is missing (the tool, the exact command or path, and why). A "
              "question for the superior goes into the same reply. That reply is mail: `asterism` commands "
              "are allowed in this session, and writing it is not a retry of anything that was refused.\n"
              "- Part of the work belongs to a subordinate position: send it there, then end the turn.\n\n"
              "If the turn ends again with none of these, %s is told by a notice what this session was "
              "refused and what it said last."
              % (task["id"], task.get("subject"), sender or "the superior",
                 "\nRefused in this session so far:\n" + _refused(refused) if refused else "",
                 task["id"], boss or "the superior")})
        return 0
    if nudge.get("told"):
        return 0
    if nudge.get("wrote") or not boss or boss == core.USER:
        registry.set_fields(root, sid, nudge=dict(nudge, told="by itself"), refusals=[])
        return 0                                  # it wrote to its superior itself after it was asked
    said = " ".join(str(data.get("last_assistant_message") or "").split())
    body = ("Session %s of position %s ended its turn twice without answering task %s (\"%s\") and without "
            "writing to you. Nothing is on its way to it, so it stays idle with the task open until it gets "
            "mail.\n\n%s%s"
            "The task stays with that session. A notice sent to it tells it how to go on: `asterism mail send "
            "--to %s --session %s --type notice --subject <subject> --body \"<text>\"`. If it needs a tool call "
            "allowed, that is the user's decision: pass the request up as it is, and the user adds an allow rule "
            "to .asterism/claude-settings.json. Nothing was granted by this notice."
            % (sid, position, task["id"], task.get("subject"),
               "Tool calls it was refused (it runs unattended; what would need an approval is refused, not "
               "asked):\n%s\n\n" % _refused(refused) if refused else "",
               "The last thing it said in its own conversation:\n  %s%s\n\n"
               % (said[:SAID_CHARS], " [...]" if len(said) > SAID_CHARS else "") if said else "",
               position, sid))
    try:
        notice = mailbox.send(root, core.HR, None, boss, "A task is open and its session waits for nothing: %s"
                              % position, body, type="notice", affinity=(task.get("from") or {}).get("session"))
    except core.AsterismError:
        return 0
    registry.set_fields(root, sid, nudge=dict(nudge, told=core.iso()), refusals=[])
    registry.journal(root, "stuck-reported", session=sid, position=position, task=task["id"], to=boss,
                     mail=notice["id"], refusals=len(refused))
    try:
        courier.route_all(root, self_sid=sid)
    except core.AsterismError:
        pass
    return 0


NOTE_ASKS = ("Include the user's current goal, mail that was sent and not answered yet (id and subject), and the "
             "next steps.")


def _assistant_turn_end(root, cfg, sid, rec, tokens, pct, over) -> int:
    """The assistant's turn has ended with no mail to go on with. Nobody types `/bg` or `/clear` for it
    (docs/design.md 5):

      - A request to become a background session (`asterism assistant background`) is carried out now.
      - A background assistant whose context usage reached the threshold first writes its handoff note, and
        at the end of the turn after that a new background session takes the position over.
      - An assistant the user opened stays where it is: it is asked for the note once, and Claude Code's own
        compaction does the rest, with the hooks putting the context back."""
    if rec.get("state") == "retired" or rec.get("handover"):
        return 0
    background = rec.get("launcher") == "claude-bg"
    if rec.get("convert_requested") and not background:
        registry.set_fields(root, sid, convert_requested=None)
        hid = assistant.handover_begin(root, sid, "convert", "it becomes a background session at the user's request")
        if hid:
            assistant.handover_schedule(root, sid, hid)
        return 0
    if not (assistant.due(cfg, rec, tokens, pct) if background else over):
        return 0
    if not rec.get("handoff_prompted"):
        registry.set_fields(root, sid, handoff_prompted=True)
        if background:
            _out({"decision": "block", "reason":
                  "Context usage is about %s%%, which reaches the %s%% threshold. When this turn ends, a new "
                  "session takes over the assistant position with a fresh context; it gets the position brief, "
                  "the open tasks and the handoff note, and nothing else of this conversation. Write that note "
                  "now: `asterism assistant handoff write --body-file <file>`, or pipe the text into `asterism "
                  "assistant handoff write --body-file -`. %s Tell the user in one sentence that a new session "
                  "takes over next. Then end the turn." % (pct, cfg["retire_pct"], NOTE_ASKS)})
        else:
            _out({"decision": "block", "reason":
                  "Context usage is about %s%%, which reaches the %s%% threshold. Claude Code compacts on its own "
                  "near the limit, and the session after a compaction or /clear picks up from the handoff note, "
                  "so write that note now: `asterism assistant handoff write --body-file <file>`. %s Then this "
                  "turn can end." % (pct, cfg["retire_pct"], NOTE_ASKS)})
        return 0
    if background and not assistant.held_back(cfg, rec):
        hid = assistant.handover_begin(root, sid, "limit", "context usage %s%%" % pct)
        if hid:
            assistant.handover_schedule(root, sid, hid)
    return 0


def wait_mail(root, data) -> int:
    """The in-session monitor (an asyncRewake hook): watch for mail assigned to this session, claim it and
    wake the session with exit code 2."""
    sid, position, rec = _identify(root, data)
    me = int(os.environ.get("CLAUDE_PID") or os.getppid())
    deadline = time.time() + REGISTRATION_WAIT_SECONDS

    def registered(r):
        """Whether session-start has registered this very process: the record is there, and it is not the
        one a stopped process left behind."""
        return bool(r) and (r.get("state") not in ("closed", "starting") or r.get("pid") == me)
    def _turn_over(session, now):
        """Whether a session the registry calls busy has in fact ended its turn. The registry learns that
        from the Stop hook, which does not run when a turn is interrupted or ends with an API error
        [docs: hooks]. So when mail has waited BUSY_PROBE_SECONDS for a busy session, `claude agents --json`
        is asked, at most that often: `status: idle` means no turn is running."""
        nonlocal waiting_since, probed
        if waiting_since is None:
            waiting_since = now
        if now - waiting_since < BUSY_PROBE_SECONDS or now - probed < BUSY_PROBE_SECONDS:
            return False
        probed = now
        return (launchers.agents().get(session) or {}).get("status") == "idle"

    while not registered(rec) and sid and time.time() < deadline:
        # At SessionStart this hook runs beside session-start, which registers the session (a background
        # session only gets its place in the registry there, and a session that was stopped and is back is
        # still `closed` until then). Give it a moment instead of leaving the session without a waiter
        # until its first turn ends. In version 0.5.0 a session that was restarted without a prompt, by
        # `claude attach` for one, had no waiter at all (docs/design.md 9.3).
        time.sleep(0.2)
        sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    cfg = core.load_config(root)
    marker = core.run_dir(root) / ("wait-%s.json" % sid)
    with core.locked(marker):
        cur = core.read_json(marker) or {}
        if core.pid_alive(cur.get("pid")) and cur.get("pid") != os.getpid():
            return 0                              # this session already has a mail waiter
        core.write_json(marker, {"pid": os.getpid(), "started": core.iso(), "of": me})
    deadline = time.time() + float(cfg["wait_max_seconds"])
    previous, waiting_since, probed = None, None, 0.0
    try:
        # The waiter is stopped with its session. Leave on SIGTERM the way a timeout does, so that the marker
        # goes; a waiter that is killed outright leaves it to `hr sync`.
        previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except ValueError:
        pass                                      # not the main thread (the tests)
    try:
        while time.time() < deadline:
            if not core.pid_alive(me):
                # The session's process is gone and this waiter was not stopped with it: it was killed.
                # A waiter can wake nobody then, and one that stays makes the session look reachable: in
                # version 0.7.0 mail was assigned to a dead session for it (docs/design.md 9.5).
                return 0
            rec = registry.get(root, sid)
            if not rec or rec.get("state") in ("closing", "closed", "retired"):
                return 0
            if not any(m["to"].get("session") == sid for m in mailbox.listing(root, position, "new")):
                waiting_since = None
            elif rec.get("activity") == "busy" and not _turn_over(sid, time.time()):
                # A turn is running. This waiter wakes an idle session; what it hands over mid-turn, Claude
                # Code holds back until the turn has ended, and until then the mail would be claimed and seen
                # by nobody (in the real-session run a reply waited nine minutes that way, docs/design.md
                # 9.4). The mail stays where the running turn finds it: the PostToolBatch hook hands it over
                # between two tool calls, the Stop hook when the turn ends, and `asterism mail inbox` shows it.
                pass
            else:
                # Claimed under the courier's lock, like the decision of the Stop hook that runs beside this
                # waiter: either the session is closing by now and the mail stays for the close to deliver,
                # or the session is marked busy here and that hook leaves it open.
                with core.locked(core.state(root) / "route"):
                    rec = registry.get(root, sid)
                    if not rec or rec.get("state") in ("closing", "closed", "retired"):
                        return 0
                    mails = _claim_assigned(root, position, sid, "waiter")
                    if mails:
                        registry.set_fields(root, sid, activity="busy")
                if mails:
                    sys.stderr.write("New Asterism mail:\n\n" + "\n\n".join(mailbox.render(m) for m in mails)
                                     + "\n")
                    return 2
            time.sleep(float(cfg["wait_poll_seconds"]))
        return 0
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        cur = core.read_json(marker) or {}
        if cur.get("pid") == os.getpid():
            try:
                marker.unlink()
            except OSError:
                pass


def pre_compact(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    if position != core.ASSISTANT:
        registry.set_fields(root, sid, compacted=True, retiring=True, retire_reason="compacted")
        registry.journal(root, "retiring", session=sid, position=position, reason="compacted")
    tasks = mailbox.open_tasks(root, position, sid)
    lines = ['Keep these in the summary: this session belongs to the Asterism position "%s"; ' % position
             + ("the mail ids of its open tasks: %s; " % ", ".join(m["id"] for m in tasks) if tasks
                else "it has no open task right now; ")
             + "what was sent to subordinates and still awaits a reply; the latest goals and constraints from "
               "the user or the superior."]
    note = assistant.handoff_read(root, position)
    if note:
        lines.append("Handoff note already written (keep its points as they are):\n" + note)
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


def session_end(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    reason = data.get("reason") or "other"
    fields = {"activity": "idle", "end_reason": reason, "close_id": None, "closing_ts": None}
    # `closed_reason` is the reason the session was closed for. When scripts closed it (its task ended, it
    # retired), that reason stays; what Claude Code says about the end of the process is `end_reason`.
    # /clear is the exception: the session that follows in the same process is found through it.
    kept = rec.get("state") in ("closing", "closed", "retired") and rec.get("closed_reason")
    if rec.get("stopping") and reason != "clear":
        fields["closed_reason"] = rec["stopping"]   # scripts stopped it, and said why before they did
    elif reason == "clear" or not kept:
        fields["closed_reason"] = reason
    fields["stopping"] = None
    if rec.get("state") != "retired":
        fields["state"] = "closed"
    if reason != "clear":
        fields["pid"] = None                      # the process ends, or goes on with another session (/resume)
    rec = registry.set_fields(root, sid, **fields) or rec
    if reason not in ("clear", "resume", "logout"):
        # An assistant the user opened ends, its terminal was closed for one, and work is still pending: it
        # goes on as a background session by itself. The hook has to return at once (SessionEnd hooks share
        # 1.5 seconds), so a detached process does it once this process has gone.
        hid = assistant.continue_if_pending(root, rec, "its process ended (%s)" % reason)
        if hid:
            assistant.handover_schedule(root, sid, hid, delay=assistant.continue_delay())
    return 0


def permission_request(root, data) -> int:
    """PermissionRequest: Claude Code is about to ask for permission, or would refuse a call because nobody
    can be asked. In a position session that scripts spawned nobody is there to answer, and a session that
    waits at a prompt stops the whole chain. So the call is refused, with a message that tells the session
    how to go on. Nothing is ever allowed here, and a session the user opened, the assistant included,
    gets no answer from this hook: no output is no decision, and Claude Code prompts as it always does."""
    sid, position, rec = _identify(root, data)
    token = os.environ.get("ASTERISM_SPAWN")
    if rec is None and token:
        # not registered under this ID (yet): the place its spawn token holds, or, when the registry does not
        # know the token either, the position its settings file names. Only a spawn's settings file sets these.
        rec = registry.current(root, token) or {"launcher": "claude-bg", "position": position}
    if not rec or not _unattended(root, rec):
        return 0
    position = rec.get("position")
    pos = table_mod.load(root).positions.get(position)
    boss = pos.parent if pos and pos.parent and pos.parent != core.USER else None
    tool = str(data.get("tool_name") or "this tool")
    tasks = mailbox.open_tasks(root, position, rec.get("id") or sid or "")
    reply = "`asterism mail reply %s --body \"<text>\"`" % (tasks[0]["id"] if len(tasks) == 1 else "<task id>")
    told = ("%s, or `asterism mail send --to %s --subject <subject> --body \"<text>\"`" % (reply, boss)
            if boss else reply)
    _out({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
        "behavior": "deny",
        "message": "Refused, not asked: this session of the Asterism position \"%s\" runs unattended, and nobody "
                   "is there to approve this use of %s. Do not wait for an approval and do not repeat the same "
                   "call. Go on without it if the task can be done another way. If it cannot, tell your "
                   "superior by mail exactly what you need (the tool, the exact command or path, and why): %s. "
                   "That mail is not refused: `asterism` commands are allowed in this session. Put the text "
                   "into the command itself; writing a file for it first would need an approval too. Telling "
                   "the superior is not a retry of the refused call. This session has no user: where a refusal "
                   "says to tell the user, or to stop, the superior is who is told, by mail, and what is only "
                   "written in this conversation is read by nobody."
                   % (position, tool, told)}}})
    what = _what(data)
    registry.journal(root, "permission-refused", session=sid, position=position, tool=tool, what=what)
    _refusal(root, rec.get("id") or sid, tool, what, "refused instead of a permission prompt")
    return 0


def _what(data) -> str:
    """What a tool call was about, for the journal and for the session's superior: the command, path or
    address in its input, cut short."""
    given = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    return " ".join(str(given.get("command") or given.get("file_path") or given.get("url") or "").split())[:240]


def _refusal(root, sid, tool, what, how) -> None:
    """Keep what a position session was refused until it has reached the session's superior: in the reply or
    mail the session writes itself, or in the notice the Stop hook sends for it (_idle_with_task)."""
    def fn(s):
        s["refusals"] = (list(s.get("refusals") or []) + [{"tool": tool, "what": what, "how": how,
                                                         "at": core.iso()}])[-REFUSALS_KEPT:]
    registry.change(root, sid, fn)


def permission_denied(root, data) -> int:
    """PermissionDenied: auto mode's classifier denied a tool call [docs: hooks]. No prompt was involved, so
    the PermissionRequest hook never saw the call, and in auto mode, the default, this is how a position
    session is refused. The denial stands; this only records it, so that the session's superior learns what
    it was when the session itself does not say (_idle_with_task). A session the user opened is left alone."""
    sid, position, rec = _identify(root, data)
    if not rec or rec.get("launcher") not in launchers.NAMES or position == core.ASSISTANT:
        return 0
    tool, what = str(data.get("tool_name") or "a tool"), _what(data)
    why = " ".join(str(data.get("reason") or "").split())[:160]
    registry.journal(root, "permission-denied", session=sid, position=position, tool=tool, what=what, reason=why)
    _refusal(root, sid, tool, what, "denied by auto mode%s" % (": %s" % why if why else ""))
    return 0


# ---- waiting for mail inside a command ---------------------------------------------

_WORD = r"(?<![\w./-])%s(?![\w-])"
_MAIL = re.compile(_WORD % r"asterism\s+(?:mail|whoami|hr)" + r"|\.asterism/mail")
_PAUSE = re.compile(_WORD % r"(?:sleep|usleep|inotifywait|watch)" + r"|\bsleep\s*\(|" + _WORD % r"tail\s+-\w*[fF]")
# `while read ...; do` goes through lines it is given and waits for nothing
_UNTIL = re.compile(_WORD % r"(?:while|until)" + r"(?!\s+(?:IFS=\S*\s+)?read(?![\w-]))[^\n]*?[;\n]\s*do(?![\w-])",
                    re.S)
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", re.S | re.M)
_QUOTED = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")
_SLEEP = re.compile(r"^(?:sleep|usleep)\s+([0-9]*\.?[0-9]+)([smhd]?)$")
_FILLER = re.compile(r"^(?:echo|printf|true|:|date)(?:\s.*)?$")
BARE_SLEEP_SECONDS = 5            # a command that only sleeps this long, or longer, is a wait


def waits_for_mail(command: str, awaiting: bool):
    """Why a Bash command is a wait for mail, as a short phrase, or None when it is not one.

      - It pauses or loops (`sleep`, `watch`, `inotifywait`, `tail -f`, `while`, `until`) and reads the
        mailbox (`asterism mail`, `asterism whoami`, `asterism hr`, or the files under `.asterism/mail`).
      - It does nothing but sleep, for BARE_SLEEP_SECONDS or longer, while the session has a task out with
        another position (awaiting).

    Three of four position sessions in the real-session run waited in loops of the first kind, for 550
    seconds each and one for an hour in the background (docs/design.md 9.4). A `for` loop over mail IDs is
    not a wait, neither is `while read id; do ...; done` over a list of them, and neither is a pause in a
    command that has nothing to do with mail. The words are looked
    for where the shell reads them as commands: the text a command only carries, in quotes or in a here
    document, is not read, so a mail body may say "sleep" or "while"."""
    text = _HEREDOC.sub("", command or "")
    words = _QUOTED.sub('""', text)
    if _MAIL.search(text) and (_PAUSE.search(words) or _UNTIL.search(words)):
        return "it pauses or loops around the mailbox"
    if not awaiting:
        return None
    total, slept = 0.0, False
    for part in re.split(r"[;\n&|]+", text):
        part = part.strip()
        if not part:
            continue
        m = _SLEEP.match(part)
        if m:
            slept = True
            total += float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
        elif not _FILLER.match(part):
            return None
    if slept and total >= BARE_SLEEP_SECONDS:
        return "it only sleeps while a task is out with another position"
    return None


def pre_tool(root, data) -> int:
    """PreToolUse, for the Bash tool: a command that waits for mail is refused, and the refusal says what
    works instead. Mail reaches a session at the end of its turn or between two tool calls and never while
    a command runs, so such a command only holds the reply back until it has finished, and a watcher left
    in the background keeps a process going for nothing until the session is closed. Nothing else is decided here: no output is no
    decision, and the call goes through Claude Code's permission flow as it always does."""
    if data.get("tool_name") not in (None, "Bash"):
        return 0
    given = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    command = str(given.get("command") or "")
    if not (_PAUSE.search(command) or _UNTIL.search(command)):
        return 0                                  # nothing in it can wait: no need to know who is asking
    sid, position, rec = _identify(root, data)
    if not rec or rec.get("state") == "retired":
        return 0
    why = waits_for_mail(command, bool(mailbox.sent_open(root, position, sid)))
    if not why:
        return 0
    _out({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
          "permissionDecisionReason":
              "Not run: this command waits for Asterism mail (%s), and waiting inside a command cannot work. "
              "Mail reaches this session at the end of its turn or between two tool calls, never while a "
              "command runs, so a loop or a sleep only holds the reply back until it has finished, and a "
              "watcher left in the background is ended with the session. Nothing is lost by not waiting: "
              "when the work is with another position, end the turn now. The reply is delivered into this "
              "session by itself and wakes it. `asterism mail inbox` shows what has arrived so far." % why}})
    registry.journal(root, "wait-refused", session=sid, position=position, why=why,
                     what=" ".join(command.split())[:200], background=bool(given.get("run_in_background")))
    return 0


def tool_batch(root, data) -> int:
    """PostToolBatch: every tool call of a batch has resolved, and the next request to the model has not
    been sent [docs: hooks]. Mail that was assigned to this session while its turn was running is handed
    over here, as context beside the tool results, instead of waiting for the end of the turn."""
    sid, position, rec = _identify(root, data)
    if not rec or rec.get("state") in ("closing", "closed", "retired") or assistant.handing_over(rec):
        return 0
    if not any(m["to"].get("session") == sid for m in mailbox.listing(root, position, "new")):
        return 0
    with core.locked(core.state(root) / "route"):
        rec = registry.get(root, sid)
        if not rec or rec.get("state") in ("closing", "closed", "retired") or assistant.handing_over(rec):
            return 0
        mails = _claim_assigned(root, position, sid, "tool-batch")
    if mails:
        registry.set_fields(root, sid, activity="busy")
        _context("PostToolBatch", "New Asterism mail arrived while this turn was running:\n\n"
                 + "\n\n".join(mailbox.render(m) for m in mails))
    return 0


HANDLERS = {"session-start": session_start, "prompt-submit": prompt_submit, "stop": stop,
            "wait-mail": wait_mail, "pre-compact": pre_compact, "session-end": session_end,
            "permission-request": permission_request, "permission-denied": permission_denied,
            "pre-tool": pre_tool, "tool-batch": tool_batch}


def main(event: str, stdin=None) -> int:
    if event not in HANDLERS:
        raise core.AsterismError("Unknown hook event: %s (supported: %s)" % (event, ", ".join(HANDLERS)))
    raw = (stdin or sys.stdin).read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    root = core.find_root(data.get("cwd"))
    if root is None:
        return 0
    try:
        return HANDLERS[event](root, data)
    except core.AsterismError as e:
        issue.record(root, "hook:%s" % event, "error", exc=e)
        sys.stderr.write("asterism hook %s: %s\n" % (event, e))
        return 0 if event != "wait-mail" else 1
    except Exception as e:                        # recorded here, where the project root is known; cli.main reports it
        issue.mark_recorded(e, issue.record(root, "hook:%s" % event, "unhandled-exception", exc=e))
        raise
