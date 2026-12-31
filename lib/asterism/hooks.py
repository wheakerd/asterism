"""Claude Code hook handlers, called from hooks/hooks.json as `asterism hook <event>` with JSON on stdin.

When the project has no position table, every handler does nothing.

Who a session is (docs/design.md 4.2 and 4.4): its session ID is looked up in the registry. A session that is
not there and carries a spawn token (ASTERISM_SPAWN, from the settings file of a spawn) takes the place the
launcher registered for that token. A session with neither is one the user opened.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time

from . import assistant, core, courier, issue, launchers, lifecycle, mailbox, registry, table as table_mod


def _out(obj) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _context(event: str, text: str) -> None:
    _out({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


REGISTRATION_WAIT_SECONDS = 15    # how long the mail waiter waits for session-start, which runs beside it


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
        rec = registry.set_fields(root, sid, **fields) or rec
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


def _claim_assigned(root, position, sid):
    out = []
    for m in mailbox.listing(root, position, "new"):
        if m["to"].get("session") == sid:
            c = mailbox.claim(root, m, sid)
            if c:
                out.append(c)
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
                 "<position> --subject <subject> --body-file <file>`. Reply to the superior: `asterism mail reply "
                 "<mail id> --body-file <file>`. Open tasks: `asterism mail open`. The asterism-* skills describe "
                 "each feature.")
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
        problems = issue.pending(root)
        if problems:
            lines.append("Asterism recorded %d problem(s) in itself that nobody has looked at (`asterism issue "
                         "list`). The asterism-issue skill says how to draft a report. Whether to file it is "
                         "the user's decision, and only the user can send it." % problems)
    elif source == "compact":
        lines.append("This session has just been compacted. Under the workflow's rules it retires once the tasks "
                     "it holds are finished, and it takes no new ones.")
    if position != core.ASSISTANT and _unattended(root, registry.get(root, sid)):
        lines.append(UNATTENDED_BRIEF % (pos.parent or "the superior"))
    return "\n".join(lines)


UNATTENDED_BRIEF = ("This session runs unattended: nobody is there to answer a permission prompt, so a tool call "
                    "that would need approval is refused instead of asked, and nothing waits. When that happens, "
                    "go on without it if the task can be done another way. If it cannot, tell the superior "
                    "position (%s) by mail exactly what is needed: the tool, the exact command or path, and why.")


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
    fields = {"state": "live", "pid": pid, "cwd": data.get("cwd"),
              "transcript": data.get("transcript_path"), "kind": "background" if job else "interactive",
              "pending": False, "closed_reason": None, "close_id": None, "closing_ts": None, "waking": None}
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
            if moved and moved.get("position") == core.ASSISTANT and moved.get("state") != "retired":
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
        rec = registry.supersede(root, moved_from, sid, "moved to the background with /bg") or rec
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
    mails = _claim_assigned(root, position, sid)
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
    registry.set_fields(root, sid, activity="busy")
    mails = _claim_assigned(root, position, sid)
    if mails:
        _context("UserPromptSubmit", "New Asterism mail:\n\n" + "\n\n".join(mailbox.render(m) for m in mails))
    return 0


def stop(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
        return 0
    cfg = core.load_config(root)
    tokens, limit, pct = lifecycle.usage(root, cfg, sid, data)
    fields = {"activity": "idle"}
    if rec.get("state") == "closed":
        fields.update(state="live", closed_reason=None)     # its own hook runs, so it is running
    if pct is not None:
        fields.update(ctx_pct=pct, ctx_tokens=tokens)
    if tokens is not None and not rec.get("ctx_first"):
        fields["ctx_first"] = tokens             # the context after its first turn: what the brief alone takes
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
    close, close_id = False, None
    # What follows is decided under the courier's lock. Mail is assigned to this session either before this
    # point, and then it is claimed here and the session goes on, or after it, and then the courier sees
    # what was decided here: a session that is `closing` gets no mail (docs/design.md 3.5).
    with core.locked(core.state(root) / "route"):
        mails = _claim_assigned(root, position, sid)
        now = registry.get(root, sid) or rec
        if mails or is_assistant or now.get("activity") == "busy" or mailbox.open_tasks(root, position, sid):
            pass      # mail to go on with; the user's session; its waiter just woke it; or a task is not over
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
    if close:
        launchers.schedule_close(root, sid, close_id)     # outside the lock: the close ends with a delivery pass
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
        core.write_json(marker, {"pid": os.getpid(), "started": core.iso()})
    deadline = time.time() + float(cfg["wait_max_seconds"])
    previous = None
    try:
        # The waiter is stopped with its session. Leave on SIGTERM the way a timeout does, so that the marker
        # goes; a waiter that is killed outright leaves it to `hr sync`.
        previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except ValueError:
        pass                                      # not the main thread (the tests)
    try:
        while time.time() < deadline:
            rec = registry.get(root, sid)
            if not rec or rec.get("state") in ("closing", "closed", "retired"):
                return 0
            if any(m["to"].get("session") == sid for m in mailbox.listing(root, position, "new")):
                # Claimed under the courier's lock, like the decision of the Stop hook that runs beside this
                # waiter: either the session is closing by now and the mail stays for the close to deliver,
                # or the session is marked busy here and that hook leaves it open.
                with core.locked(core.state(root) / "route"):
                    rec = registry.get(root, sid)
                    if not rec or rec.get("state") in ("closing", "closed", "retired"):
                        return 0
                    mails = _claim_assigned(root, position, sid)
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
    if reason == "clear" or not kept:
        fields["closed_reason"] = reason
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
            assistant.handover_schedule(root, sid, hid, delay=1.0)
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
    told = ("`asterism mail send --to %s --subject <subject> --body-file <file>`, or in the reply to the task"
            % boss if boss else "the reply to the task")
    _out({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {
        "behavior": "deny",
        "message": "Refused, not asked: this session of the Asterism position \"%s\" runs unattended, and nobody "
                   "is there to approve this use of %s. Do not wait for an approval and do not repeat the same "
                   "call. Go on without it if the task can be done another way. If it cannot, tell your "
                   "superior by mail exactly what you need (the tool, the exact command or path, and why): %s."
                   % (position, tool, told)}}})
    what = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    what = what.get("command") or what.get("file_path") or what.get("url") or ""
    registry.journal(root, "permission-refused", session=sid, position=position, tool=tool, what=str(what)[:120])
    return 0


HANDLERS = {"session-start": session_start, "prompt-submit": prompt_submit, "stop": stop,
            "wait-mail": wait_mail, "pre-compact": pre_compact, "session-end": session_end,
            "permission-request": permission_request}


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
