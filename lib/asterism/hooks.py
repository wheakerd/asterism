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
    return sid, (rec or {}).get("position") or os.environ.get("ASTERISM_POSITION"), rec


def _job_id():
    """The short ID of this background session, which `claude stop` takes: the name of its job directory
    (CLAUDE_JOB_DIR, set in background sessions only). None in an interactive session."""
    job = os.environ.get("CLAUDE_JOB_DIR")
    return os.path.basename(job.rstrip("/")) or None if job else None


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
        if st["background"]:
            lines.append("This session is a background session, hosted by Claude Code's supervisor.")
        else:
            lines.append("This session is interactive, not a background session. Official ways to move it to the "
                         "background: the user types `/bg` into the prompt, or starts with `asterism assistant "
                         "start` next time. See `asterism assistant background`.")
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
              "pending": False, "closed_reason": None, "close_id": None, "closing_ts": None}
    token = os.environ.get("ASTERISM_SPAWN")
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
    if position not in table_mod.load(root).positions:
        return 0
    if rec and rec.get("state") == "retired":
        fields.pop("state")                       # a retired session that someone reopens stays retired
    rec = registry.register(root, sid, position, **fields)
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


def prompt_submit(root, data) -> int:
    sid, position, rec = _identify(root, data)
    if not rec:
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
        if over and not rec.get("handoff_prompted"):
            registry.set_fields(root, sid, handoff_prompted=True)
            _out({"decision": "block", "reason":
                  "Context usage is about %s%%, which reaches the %s%% threshold. Claude Code compacts on its own "
                  "near the limit, and the session after a compaction or /clear picks up from the handoff note, "
                  "so write that note now: `asterism assistant handoff write --body-file <file>`. Include the "
                  "user's current goal, mail that was sent and not answered yet, and the next steps. Then this "
                  "turn can end." % (pct, cfg["retire_pct"])})
        return 0
    if close:
        launchers.schedule_close(root, sid, close_id)     # outside the lock: the close ends with a delivery pass
    return 0


def wait_mail(root, data) -> int:
    """The in-session monitor (an asyncRewake hook): watch for mail assigned to this session, claim it and
    wake the session with exit code 2."""
    sid, position, rec = _identify(root, data)
    deadline = time.time() + REGISTRATION_WAIT_SECONDS
    while not rec and sid and time.time() < deadline:
        # At SessionStart this hook runs beside session-start, which registers the session (a background
        # session only gets its place in the registry there). Give it a moment instead of leaving the
        # session without a waiter until its first turn ends.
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
    registry.set_fields(root, sid, **fields)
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
