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


def sync(root) -> list:
    """Sync the registry: a session whose process is gone is marked closed; a session stuck on a permission
    prompt is reported to its superior position."""
    changes = []
    live = registry.sessions(root, states=("starting", "live"))
    if not live:
        return changes
    seen = launchers.agents()
    tbl = table_mod.load(root)
    for s in live:
        sid, entry = s["id"], seen.get(s["id"])
        pid = s.get("pid") or (entry or {}).get("pid")
        if entry is None and not core.pid_alive(pid):
            age = core.now_ts() - _ts(s.get("updated"))
            if s.get("state") == "starting" and age < 120:
                continue                        # just spawned, give it a moment
            if s.get("state") == "starting":    # the launcher reported success, yet no session ever started
                issue.record(root, "launcher:%s" % s.get("launcher"), "session-never-started")
            registry.set_fields(root, sid, state="closed", activity="idle", closed_reason="process gone")
            registry.journal(root, "sync", session=sid, result="process gone, marked closed")
            changes.append({"session": sid, "change": "closed"})
            continue
        if entry:
            fields = {}
            if entry.get("pid") and entry.get("pid") != s.get("pid"):
                fields["pid"] = entry["pid"]
            if entry.get("id") and not s.get("handle") and s.get("launcher") == "claude-bg":
                fields["handle"] = entry["id"]
            blocked = entry.get("state") == "blocked" or entry.get("status") == "waiting"
            if blocked and not s.get("blocked_notified"):
                pos = tbl.positions.get(s["position"])
                boss = pos.parent if pos else None
                if boss and boss != core.USER and boss in tbl.positions:
                    mailbox.send(root, core.HR, None, boss, "A session is waiting for a person: %s" % s["position"],
                                 "Session %s of position %s has stopped at: %s. Someone needs to step in "
                                 "(claude attach, or go to its tab)."
                                 % (sid, s["position"], entry.get("waitingFor") or "waiting for input"), type="notice")
                fields["blocked_notified"] = True
                changes.append({"session": sid, "change": "blocked"})
            elif not blocked and s.get("blocked_notified"):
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
