"""The registry: which position each session belongs to, whether it is still in service, whether it is
busy, and its context usage. Maintained by hr, which is automation.

Session state:
  starting  spawned, its SessionStart has not arrived yet
  live      the process is running
  closed    the process is gone, the conversation remains and can be brought back with --resume
  retired   retired: takes no new tasks and is never brought back
"""
from __future__ import annotations

import json

from . import core

VALID_STATES = ("starting", "live", "closed", "retired")


def _path(root):
    return core.state(root) / "registry.json"


def load(root) -> dict:
    data = core.read_json(_path(root), None) or {}
    data.setdefault("version", 1)
    data.setdefault("sessions", {})
    data.setdefault("stations", {})
    return data


def update(root, fn):
    """Read, modify and write under a lock. Returns whatever fn(data) returns."""
    p = _path(root)
    with core.locked(p):
        data = load(root)
        result = fn(data)
        core.write_json(p, data)
    return result


def journal(root, event: str, **fields) -> None:
    """The journal: append only."""
    rec = {"time": core.iso(), "event": event}
    rec.update(fields)
    p = core.state(root) / "journal.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def get(root, sid):
    return load(root)["sessions"].get(sid)


def sessions(root, position=None, states=None):
    out = []
    for s in load(root)["sessions"].values():
        if position and s.get("position") != position:
            continue
        if states and s.get("state") not in states:
            continue
        out.append(s)
    return sorted(out, key=lambda s: s.get("created", ""))


def register(root, sid, position, **fields) -> dict:
    """Register a session, or update one."""
    def fn(data):
        s = data["sessions"].get(sid)
        created = s is None
        if created:
            s = {"id": sid, "position": position, "state": "starting", "activity": "idle",
                 "created": core.iso(), "launcher": None, "handle": None, "pid": None,
                 "ctx_pct": None, "ctx_tokens": None, "compacted": False, "retiring": False,
                 "stationed": False}
            data["sessions"][sid] = s
        s["position"] = position
        s.update(fields)
        s["updated"] = core.iso()
        return dict(s), created
    rec, created = update(root, fn)
    if created:
        journal(root, "register", session=sid, position=position, launcher=rec.get("launcher"))
    return rec


def set_fields(root, sid, **fields):
    def fn(data):
        s = data["sessions"].get(sid)
        if s is None:
            return None
        s.update(fields)
        s["updated"] = core.iso()
        return dict(s)
    return update(root, fn)


def retire(root, sid, reason: str):
    rec = set_fields(root, sid, state="retired", retiring=True, retire_reason=reason, activity="idle")
    if rec:
        journal(root, "retire", session=sid, position=rec.get("position"), reason=reason)
    return rec


def is_stationed(root, session: dict) -> bool:
    if session.get("stationed"):
        return True
    return session.get("position") in load(root)["stations"]


def station(root, position, by=None, session=None):
    """Station a position. Recorded on the position by default; with session, on that one session only."""
    def fn(data):
        if session:
            s = data["sessions"].get(session)
            if s is None:
                raise core.AsterismError("No such session in the registry: %s" % session)
            s["stationed"] = True
        else:
            data["stations"][position] = {"by": by, "at": core.iso()}
    update(root, fn)
    journal(root, "station", position=position, session=session, by=by)


def unstation(root, position, session=None):
    def fn(data):
        if session:
            s = data["sessions"].get(session)
            if s:
                s["stationed"] = False
        else:
            data["stations"].pop(position, None)
    update(root, fn)
    journal(root, "unstation", position=position, session=session)


def eligible(session: dict) -> bool:
    """In service: not retired and not marked for retirement."""
    return session.get("state") in ("starting", "live", "closed") and not session.get("retiring")
