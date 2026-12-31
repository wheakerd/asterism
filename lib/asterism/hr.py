"""The hr position: it keeps the registry. It is an automated system position with a mailbox and no model
session.

Other positions use it in two ways: run `asterism hr ...` directly, or send the hr mailbox a piece of mail
whose body is JSON. The courier hands that to process(), which executes it deterministically and sends the
result back as a reply.
"""
from __future__ import annotations

import json

from . import assistant, core, issue, launchers, mailbox, registry, table as table_mod
from .core import AsterismError


def add_position(root, name, parent, duty, **kw):
    pos = table_mod.load(root).add(name, parent, duty, **kw)
    mailbox.ensure(root, name)
    registry.journal(root, "add-position", position=name, parent=parent)
    return pos


def station(root, position, by=None, session=None):
    table_mod.load(root).get(position)
    registry.station(root, position, by=by, session=session)


def retire(root, sid, reason="retired manually"):
    rec = registry.retire(root, sid, reason)
    if rec is None:
        raise AsterismError("No such session in the registry: %s" % sid)
    return rec


# What `waitingFor` can say, and what that means for whoever is told [docs: agent-view, "List sessions as
# JSON"; none of them was seen in a real session]. A text that is not in this list is quoted as it is.
WAITING_FOR = {
    "permission prompt": "it waits at a permission prompt for an approval",
    "input needed": "it waits for an answer to a question it asked, or to an MCP server's request for input",
    "sandbox request": "it waits for a decision on a sandbox request",
    "worker request": "it waits for a decision on a request of one of its workers",
    "dialog open": "it has a dialog open that somebody has to answer",
}


def waiting(entry: dict):
    """What `claude agents --json` tells about a session that is not moving on, as a sentence, or None when
    the listing does not say that it waits.

    The listing has `state`, `status` and, when `status` is `waiting`, `waitingFor`, which names the open
    prompt: one of the documented values in WAITING_FOR. Only that says that a session waits for a person.
    The state `blocked` alone does not: a session that has had no turn yet is listed as `blocked` and `idle`,
    and so is one whose turn a hook kept going and one that ended its turn with a question (measured on
    Claude Code 2.1.352, docs/design.md 9.4). Until version 0.6.0 `blocked` alone was reported too, and
    those notices said nothing anybody could act on. What becomes of a session that ended its turn with
    its task open is the Stop hook's business (hooks._idle_with_task)."""
    state, status, what = entry.get("state"), entry.get("status"), entry.get("waitingFor")
    what = " ".join(what.split())[:200] if isinstance(what, str) else ""
    if not (what or status == "waiting"):
        return None
    listed = " and ".join("%s `%s`" % (k, v) for k, v in (("state", state), ("status", status))
                          if isinstance(v, str) and v)
    if what:
        meaning = WAITING_FOR.get(what)
        return ("`claude agents` lists it as waiting for: %s%s.%s"
                % (what, " (%s)" % listed if listed else "", " That is: %s." % meaning if meaning else ""))
    return "`claude agents` lists it with %s and does not say what it waits for." % listed


def look(root) -> list:
    """Look at the processes of the assistant's sessions, in /proc alone, and settle what is found gone.
    Returns what changed.

    `sync` does this for every session, with `claude agents --json`, and it runs in the monitor, which does
    not run for an assistant that sits idle (courier.has_work). So the registry went on calling a session
    `live` whose process was gone without a SessionEnd: a background assistant that Claude Code had stopped
    by itself after an idle hour, an assistant that was killed (docs/design.md 9.5). This is cheap enough
    to run wherever the registry is read for a person (`asterism hr list`, `asterism assistant start` and
    `status`) and before every delivery pass, so what they say and do is true: a session that is gone is
    `closed`, mail resumes it instead of "waking" it, and an assistant the user opened that was killed with
    work pending goes on in the background within a pass of the monitor, which runs while it has such work.

    Only a process that is certainly gone counts: the one on record, by its ID and start time, and not
    listed by Claude Code under another one (a session that restarted and has not reported yet). A session
    scripts are restarting right now is left alone."""
    changes, seen = [], None
    for s in registry.sessions(root, position=core.ASSISTANT, states=("live",)):
        if s.get("pending") or s.get("waking") or s.get("stopping") or launchers.process_alive(s) is not False:
            continue
        if seen is None:
            seen = launchers.agents()
        entry = seen.get(s["id"]) or {}
        if core.pid_alive(entry.get("pid")):      # it runs, as another process: its SessionStart says so soon
            registry.set_fields(root, s["id"], pid=entry["pid"],
                                pid_start=(core.PROCS.stat(entry["pid"]) or {}).get("start"))
            continue
        changes.append(_gone(root, s))
    return changes


def _gone(root, s: dict) -> dict:
    """The process of a session is gone and no hook said so. It is closed in the registry; an assistant the
    user opened that still has work pending goes on as a background session (its SessionEnd hook plans
    that when it runs; this is for a process that was killed before it could); otherwise what the session
    never acknowledged goes back into the queue. Returns the change."""
    sid = s["id"]
    gone = registry.closed(root, sid, launchers.GONE)
    hid = assistant.continue_if_pending(root, gone or s, "its process is gone")
    if hid:
        launchers.forget_run_files(root, sid)    # the marker of a mail waiter that was orphaned and has ended
        assistant.handover_schedule(root, sid, hid, delay=0)
        return {"session": sid, "change": "closed; it goes on as a background session"}
    # What it never acknowledged goes back into the queue. A session that was resumed and never came back
    # was delivered nothing, so that try is not counted against the mail.
    mailbox.release(root, s["position"], sid, refund=s.get("state") == "starting")
    launchers.forget_run_files(root, sid)
    registry.journal(root, "sync", session=sid, result="process gone, marked closed")
    if s.get("state") == "starting":             # resumed, and it never came back
        launchers.never_resumed(root, s)
    return {"session": sid, "change": "closed"}


def sync(root) -> list:
    """Sync the registry with `claude agents --json`: a background session that is still registered under
    its spawn token gets its real ID; a spawn that never became a session is dropped and its mail requeued;
    a session whose process is gone is marked closed; a session whose scheduled close never ran is closed
    now; a session the listing shows as waiting is reported to its superior position, in the listing's own
    terms. Files that sessions which are gone left in .asterism/run/ are removed.

    A session scripts started or resumed is `starting` until its own SessionStart arrives. Two things are
    looked for meanwhile, because a launcher that reports success has shown nothing (docs/design.md 3.7):
    a job Claude Code lists as failed, and a session that has a process and never sends its SessionStart,
    which runs without the plugin's hooks and is stopped."""
    changes = list(assistant.handover_sweep(root))   # a handover whose process is gone is settled first
    live = registry.sessions(root, states=registry.RUNNING)
    if not live:
        launchers.sweep_run_files(root)
        return changes
    seen = launchers.agents()
    tbl = table_mod.load(root)
    every = None                                 # `claude agents --json --all`, read once when it is needed
    for s in live:
        if s.get("state") == "closing":
            # the process that was to close it is gone (it was killed, or the machine went down in between)
            if launchers.close_overdue(root, s):
                changes.append({"session": s["id"], "change": "its scheduled close was overdue; closed now"})
            continue
        if s.get("pending") and s.get("launcher") == "claude-bg":
            token = s.get("spawn") or s["id"]
            row = launchers.locate(seen.values(), s.get("handle"), launchers.session_name(s["position"], token))
            rec, how = registry.adopt(root, token, row["sessionId"], pid=row.get("pid"), kind="background",
                                      handle=row.get("id") or s.get("handle")) if row else (None, None)
            if how:
                s = rec
                changes.append({"session": s["id"], "change": "bound to its session ID"})
        sid, entry = s["id"], seen.get(s["id"])
        pid = s.get("pid") or (entry or {}).get("pid")
        age = core.now_ts() - _ts(s.get("updated"))
        if s.get("state") == "starting" and s.get("launcher") == "claude-bg" and (
                s.get("position") != core.ASSISTANT or (s.get("resuming") and not s.get("pending"))):
            # Only a background session: an interactive one that has not started may be waiting at the trust
            # prompt in its tab or window, where somebody can answer it. Of the assistant's sessions, one the
            # courier resumed: a session that takes the position over in a handover is watched by the
            # handover itself (assistant.handover_run).
            if every is None:
                every = list(launchers.agents(True).values())
            # A job that was listed as failed before this try began may still be listed so for a moment.
            settled = not s.get("failed_before") or age >= launchers.FAILED_SETTLE_SECONDS
            failed = launchers.failed_job(every, s) if settled else None
            row = entry or launchers.locate(seen.values(), s.get("resume_copy") or s.get("handle"))
            unhooked = bool(row) and core.pid_alive(row.get("pid")) and age >= launchers.UNHOOKED_SECONDS
            if failed or unhooked:
                changes.append(_did_not_start(root, s, failed, row))
                continue
        if entry is None and not core.pid_alive(pid):
            if s.get("state") == "starting" and age < launchers.NEVER_STARTED_SECONDS:
                continue                        # just spawned, give it a moment
            if s.get("pending"):                # the launcher reported success, yet no session ever started
                launchers.abandon(root, s)
                changes.append({"session": sid, "change": "never started; dropped, its mail requeued"})
                continue
            changes.append(_gone(root, s))
            continue
        if entry:
            fields = {}
            if entry.get("pid") and entry.get("pid") != s.get("pid"):
                fields["pid"] = entry["pid"]
            if entry.get("id") and entry["id"] != s.get("handle") and s.get("launcher") == "claude-bg":
                fields["handle"] = entry["id"]  # the short ID `claude stop` takes
            waits = waiting(entry)
            if waits and not s.get("blocked_notified"):
                pos = tbl.positions.get(s["position"])
                boss = pos.parent if pos else None
                if boss and boss != core.USER and boss in tbl.positions:
                    short = entry.get("id") or s.get("handle")
                    mailbox.send(root, core.HR, None, boss, "A session is not moving on: %s" % s["position"],
                                 "Session %s of position %s: %s Someone may have to step in: %s."
                                 % (sid, s["position"], waits,
                                    "`claude attach %s`, or `claude logs %s` to read what it said" % (short, short)
                                    if short else "go to its tab or window"), type="notice")
                fields["blocked_notified"] = True
                changes.append({"session": sid, "change": "waiting"})
            elif not waits and s.get("blocked_notified"):
                fields["blocked_notified"] = False
            if fields:
                registry.set_fields(root, sid, **fields)
    launchers.sweep_run_files(root)
    return changes


def _did_not_start(root, s: dict, failed, row=None) -> dict:
    """A session scripts started or resumed that did not come to exist as a session of its position: Claude
    Code lists its job as failed (`failed` is that row), or it has a process and never sent its SessionStart.
    What runs is stopped, and nothing of it is left running; the mail it was to get goes back into the queue
    without counting as a delivery. A spawn is dropped. A resume is counted against the session, which is
    given up on after `spawn_max_attempts` tries (launchers._resume_failed). Neither is a problem in Asterism
    itself, so nothing is recorded as one."""
    sid, position, launcher = s["id"], s["position"], s.get("launcher")
    cause = "job-failed" if failed else "no-hooks"
    detail = " ".join(str((failed or {}).get("detail") or "").split())[:200]
    stopped = None
    if not failed:                               # what runs is the session, or the copy started in its place
        running = dict(s, handle=(row or {}).get("id") or s.get("handle"), pid=(row or {}).get("pid") or s.get("pid"))
        # (the assistant's sessions are only stopped: what one of them started may be the user's)
        stopped, _ = launchers.close(root, running, reap_left=position != core.ASSISTANT)
    registry.journal(root, "did-not-start", session=sid, position=position, launcher=launcher, cause=cause,
                     detail=detail, stopped=stopped)
    if not s.get("resuming"):                    # a spawn: it never was a session of its position
        n = mailbox.release(root, position, sid, tasks=True, refund=True)
        registry.remove(root, sid)
        launchers.forget_run_files(root, sid, token=s.get("spawn") or sid)
        registry.journal(root, "abandon", session=sid, position=position, launcher=launcher, requeued=n)
        launchers.note_failure(root, position, launcher, cause, detail=detail)
        return {"session": sid, "change": "did not start (%s); dropped, its mail requeued" % cause}
    registry.closed(root, sid, "did not come back (%s)" % cause)
    mailbox.release(root, position, sid, refund=True)
    launchers.forget_run_files(root, sid)
    launchers.never_resumed(root, s, cause, detail)
    return {"session": sid, "change": "did not come back (%s)" % cause}


def _ts(iso_text) -> float:
    return core.ts_of(iso_text)


ACTIONS = "add-position, station, unstation, retire, list"


def process(root, mail: dict) -> dict:
    """Handle one piece of mail sent to hr. The body is JSON: {"action": "...", ...}."""
    frm = mail["from"]
    claimed = mailbox.claim(root, mail, "hr-automation") or mail
    try:
        req = json.loads(mail.get("body") or "")
        if not isinstance(req, dict):
            raise ValueError
    except ValueError:
        result, ok = ("hr is automated and only handles requests whose body is JSON. Supported actions: %s."
                      % ACTIONS), False
    else:
        try:
            result, ok = _execute(root, req, frm), True
        except (AsterismError, KeyError, TypeError) as e:
            result, ok = "Request rejected: %s" % e, False
    if claimed.get("type") == "task" and frm.get("position") not in (None, core.USER):
        mailbox.reply(root, claimed["id"], core.HR, None, result, force=True)
    else:
        mailbox.ack(root, claimed["id"]) if claimed.get("type") != "task" else mailbox._finish(root, claimed)
    registry.journal(root, "hr-request", mail=mail["id"], ok=ok, result=result[:200])
    return {"mail": mail["id"], "position": core.HR, "action": "hr request", "ok": ok}


def _execute(root, req: dict, frm: dict) -> str:
    action = req.get("action")
    if action == "add-position":
        pos = add_position(root, req["name"], req.get("parent") or frm.get("position"), req.get("duty", ""),
                           cap=req.get("cap", 1), after=req.get("after", "close"), reuse=req.get("reuse", "resume"))
        return "Added position %s, reporting to %s." % (pos.name, pos.parent)
    if action == "station":
        station(root, req["position"], by=frm.get("position"), session=req.get("session"))
        return "Stationed: %s." % req["position"]
    if action == "unstation":
        registry.unstation(root, req["position"], session=req.get("session"))
        return "No longer stationed: %s." % req["position"]
    if action == "retire":
        retire(root, req["session"], req.get("reason") or "retired at the superior's request")
        return "Session %s is retired." % req["session"]
    if action == "list":
        rows = registry.sessions(root, position=req.get("position"))
        return json.dumps([{k: s.get(k) for k in ("id", "position", "state", "activity", "ctx_pct")}
                           for s in rows], ensure_ascii=False)
    raise AsterismError("Unknown action: %s. Supported: %s." % (action, ACTIONS))
