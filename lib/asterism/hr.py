"""The hr position: it keeps the registry. It is an automated system position with a mailbox and no model
session.

Other positions use it in two ways: run `asterism hr ...` directly, or send the hr mailbox a piece of mail
whose body is JSON. The courier hands that to process(), which executes it deterministically and sends the
result back as a reply.
"""
from __future__ import annotations

import json

from . import core, issue, launchers, mailbox, registry, table as table_mod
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


def waiting(entry: dict):
    """What `claude agents --json` tells about a session that is not moving on, as a sentence, or None when
    the listing does not say that it waits.

    The listing has `state`, `status` and sometimes `waitingFor`. A session is `blocked` when it ended its
    turn saying it could not go on, with no permission prompt anywhere (measured on Claude Code 2.1.352), so
    `blocked` alone is never reported as a prompt: the sentence repeats what the listing says and no more."""
    state, status, what = entry.get("state"), entry.get("status"), entry.get("waitingFor")
    what = " ".join(what.split())[:200] if isinstance(what, str) else ""
    if not (what or state == "blocked" or status == "waiting"):
        return None
    listed = " and ".join("%s `%s`" % (k, v) for k, v in (("state", state), ("status", status))
                          if isinstance(v, str) and v)
    if what:
        return "`claude agents` lists it as waiting for: %s%s." % (what, " (%s)" % listed if listed else "")
    return ("`claude agents` lists it with %s and does not say what it waits for. A session that ended its turn "
            "saying it could not go on is listed the same way, so it may or may not be at a prompt." % listed)


def sync(root) -> list:
    """Sync the registry with `claude agents --json`: a background session that is still registered under
    its spawn token gets its real ID; a spawn that never became a session is dropped and its mail requeued;
    a session whose process is gone is marked closed; a session the listing shows as waiting is reported to
    its superior position, in the listing's own terms."""
    changes = []
    live = registry.sessions(root, states=("starting", "live"))
    if not live:
        return changes
    seen = launchers.agents()
    tbl = table_mod.load(root)
    for s in live:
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
        if entry is None and not core.pid_alive(pid):
            age = core.now_ts() - _ts(s.get("updated"))
            if s.get("state") == "starting" and age < launchers.NEVER_STARTED_SECONDS:
                continue                        # just spawned, give it a moment
            if s.get("pending"):                # the launcher reported success, yet no session ever started
                launchers.abandon(root, s)
                changes.append({"session": sid, "change": "never started; dropped, its mail requeued"})
                continue
            if s.get("state") == "starting":    # resumed, and it never came back
                issue.record(root, "launcher:%s" % s.get("launcher"), "session-never-started")
                launchers.note_failure(root, s["position"], s.get("launcher"), "never-started", resume=True)
            registry.set_fields(root, sid, state="closed", activity="idle", closed_reason="process gone")
            registry.journal(root, "sync", session=sid, result="process gone, marked closed")
            changes.append({"session": sid, "change": "closed"})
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
    return changes


def _ts(iso_text) -> float:
    import calendar
    import time
    try:
        return calendar.timegm(time.strptime(iso_text, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0.0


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
