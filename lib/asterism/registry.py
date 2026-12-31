"""The registry: which position each session belongs to, whether it is still in service, whether it is
busy, and its context usage. Maintained by hr, which is automation.

Session state:
  starting  spawned or resumed, its SessionStart has not arrived yet
  live      the process is running
  closing   its task is over and a close is scheduled; the process still runs. The courier gives it no
            mail and never resumes it; the close checks that it is still closing before it stops anything
  closed    the process is gone, the conversation remains and can be brought back with --resume
  retired   retired: takes no new tasks and is never brought back

A session that scripts spawn has a spawn token. For an interactive launcher the token is the session ID,
which `claude --session-id` accepts. `claude --bg` picks the session ID itself, so a background session is
registered under its token first (`pending`) and re-keyed to its real ID by adopt() as soon as that is
known. "spawns" maps every token to the session that runs it now; "holds" counts the failed starts of a
position; "fallbacks" names the launchers that cannot start a session here at the moment, and what starts
their sessions instead. See docs/design.md 3.5, 3.7 and 4.2.
"""
from __future__ import annotations

import json
import os
import uuid

from . import core, mailbox

VALID_STATES = ("starting", "live", "closing", "closed", "retired")
RUNNING = ("starting", "live", "closing")        # the states in which a session has, or is getting, a process


def _path(root):
    return core.state(root) / "registry.json"


def load(root) -> dict:
    data = core.read_json(_path(root), None) or {}
    data.setdefault("version", 1)
    data.setdefault("sessions", {})
    data.setdefault("stations", {})
    data.setdefault("spawns", {})
    data.setdefault("holds", {})
    data.setdefault("fallbacks", {})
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


def _current(data, key):
    """The record of the session that is current for a session ID or a spawn token: the token's session,
    then along the succession chain."""
    by_id = data["sessions"]
    sid = data["spawns"].get(key, key)
    seen = set()
    while sid in by_id and by_id[sid].get("successor") and sid not in seen:
        seen.add(sid)
        nxt = by_id[sid]["successor"]
        nxt = data["spawns"].get(nxt, nxt)       # a successor named by its spawn token has its real ID by now
        if nxt not in by_id:
            break                                # a successor that is gone: the last one known holds the place
        sid = nxt
    return by_id.get(sid)


def current(root, key):
    """Like get, for a session ID or a spawn token, following a replacement (/clear, a copy) to the session
    that holds the position now."""
    return _current(load(root), key) if key else None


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
    """Update a session. sid may be the spawn token of a session that has got its real ID in the meantime."""
    def fn(data):
        s = data["sessions"].get(sid) or data["sessions"].get(data["spawns"].get(sid))
        if s is None:
            return None
        s.update(fields)
        s["updated"] = core.iso()
        return dict(s)
    return update(root, fn)


def change(root, sid, fn):
    """Change one session under the registry lock: fn(record) decides and changes the record in place.
    Returns what fn returns, or None when the registry does not know the session. For a check and a change
    that have to be one step, such as a handover that is called off when a prompt reaches the session."""
    def step(data):
        s = data["sessions"].get(sid) or data["sessions"].get(data["spawns"].get(sid))
        if s is None:
            return None
        out = fn(s)
        s["updated"] = core.iso()
        return out
    return update(root, step)


def caller(root, env=None, follow=False):
    """(session ID, record) of the session a command was started from; the record is None when the registry
    does not know it. The session ID in the environment comes first. A session that is not registered under
    it (a background session whose SessionStart has not run) is found through its spawn token. With follow,
    for a process that outlives /clear, the token and the succession chain win over an ID gone stale."""
    env = os.environ if env is None else env
    data = load(root)
    ids = [env.get("CLAUDE_CODE_SESSION_ID"), env.get("ASTERISM_SESSION")]     # the second: spawned by 0.3.0
    held = _current(data, env["ASTERISM_SPAWN"]) if env.get("ASTERISM_SPAWN") else None
    if follow and held:
        return held["id"], held
    for sid in ids:
        rec = (_current(data, sid) if follow else data["sessions"].get(sid)) if sid else None
        if rec:
            return rec["id"], rec
    if held:
        return held["id"], held
    return next((sid for sid in ids if sid), None), None


def remove(root, sid):
    """Forget a session that never came to exist: a spawn that failed, or one that never started. Returns
    the removed record."""
    def fn(data):
        s = data["sessions"].pop(sid, None)
        for token in [t for t, cur in data["spawns"].items() if cur == sid]:
            del data["spawns"][token]
        return s
    return update(root, fn)


def adopt(root, token, sid, pid=None, reason="replaced", **fields):
    """Session `sid` runs spawn `token` from now on. Returns (record, how):

      "bound"      the spawn was registered under its token and now has its real session ID
      "succeeded"  sid replaces the session that ran the spawn before (/clear, or a copy Claude Code made)
      "same"       sid already was that session
      None         nothing was adopted: the registry does not know the token, or the session that runs it is
                   alive as another process (a session that merely inherited the token is not the position)

    Mail claimed by or assigned to the earlier ID moves to sid under the same lock that claim_mail takes, so
    mail is never left on an ID that no session has."""
    if pid is not None:
        fields = dict(fields, pid=pid)

    def fn(data, fields=fields):
        by_id = data["sessions"]
        cur = _current(data, token)
        if cur is None or (sid in by_id and cur["id"] != sid):
            return None, None
        if cur["id"] == sid:
            cur.update(fields)
            cur["updated"] = core.iso()
            return dict(cur), "same"
        old = cur["id"]
        if cur.get("pending"):
            del by_id[old]
            cur.update(id=sid, pending=False)
            rec, how = cur, "bound"
        else:
            other = cur.get("pid") not in (None, pid) and core.pid_alive(cur.get("pid"))
            if cur.get("state") in ("live", "closing") and other:
                return None, None
            rec = {"id": sid, "position": cur["position"], "state": "starting", "activity": "idle",
                   "created": core.iso(), "launcher": cur.get("launcher"), "handle": cur.get("handle"),
                   "pid": None, "ctx_pct": None, "ctx_tokens": None, "compacted": False, "retiring": False,
                   "stationed": cur.get("stationed", False), "pending": False, "spawn": cur.get("spawn"),
                   "settings": cur.get("settings"), "successor_of": old}
            if cur.get("state") == "retired":         # a retired session that comes back stays retired
                rec.update(retiring=True, retire_reason=cur.get("retire_reason"))
                fields = dict(fields, state="retired")
            else:
                cur.update(state="retired", retiring=True, retire_reason=reason, activity="idle")
            cur.update(successor=sid, updated=core.iso())
            how = "succeeded"
        rec.update(fields)
        rec["updated"] = core.iso()
        by_id[sid] = rec
        data["spawns"][token] = sid
        mailbox.repoint(root, rec["position"], old, sid)
        return dict(rec), how
    rec, how = update(root, fn)
    if how in ("bound", "succeeded"):
        journal(root, "adopt", session=sid, position=rec.get("position"), spawn=token, how=how,
                launcher=rec.get("launcher"), **({"successor_of": rec["successor_of"]} if how == "succeeded" else {}))
    return rec, how


def absorb(root, token, sid, **fields):
    """The session that was to take over from `sid` under spawn `token` turned out to be `sid` itself: Claude
    Code continued an ended session in place, as a background session. The entry of the spawn goes, `sid`
    runs the spawn from now on, and the mail that had moved to the token comes back. The handover is over
    with that: the position has arrived where it was going, so the session takes its prompts again, its own
    first prompt included (in version 0.7.0 it stayed "handing over" until the process that ran the handover
    had noticed, and refused that prompt, docs/design.md 9.5). Returns the record, or None when there is no
    such pending takeover, or the session no longer holds the position."""
    def fn(data):
        by_id = data["sessions"]
        ent, s = by_id.get(token), by_id.get(sid)
        if s is None or ent is None or not ent.get("pending") or ent.get("takes_over") != sid \
                or s.get("state") == "retired":
            return None
        del by_id[token]
        data["spawns"][token] = sid
        s.update(spawn=token, settings=ent.get("settings"), launcher=ent.get("launcher"),
                 handle=ent.get("handle"), successor=None, pending=False, takeover=ent.get("takeover"),
                 handover=None, handover_failed=None)
        s.update(fields)
        s["updated"] = core.iso()
        mailbox.repoint(root, s["position"], token, sid)
        return dict(s)
    rec = update(root, fn)
    if rec:
        journal(root, "adopt", session=sid, position=rec.get("position"), spawn=token, how="in place",
                launcher=rec.get("launcher"))
    return rec


def supersede(root, old, new, reason: str, **fields):
    """Session `new` holds the place of session `old` from now on, which did not run a spawn of its own: an
    assistant the user opened that became a background session, or an assistant that handed over at the
    context limit. `old` is retired with a pointer to `new`, and the position's mail that it claimed or was
    assigned moves to `new`, under the lock claim_mail takes. Either may be named by a spawn token. Returns
    the record of `new`, or None when one of the two is unknown or they are the same session."""
    def fn(data):
        by_id = data["sessions"]
        a = by_id.get(data["spawns"].get(old, old))
        b = by_id.get(data["spawns"].get(new, new))
        if a is None or b is None or a["id"] == b["id"]:
            return None
        if a.get("state") != "retired":
            a.update(state="retired", retiring=True, retire_reason=reason, activity="idle")
        a.update(successor=b["id"], handover=None, updated=core.iso())
        b.update(successor_of=a["id"], stationed=b.get("stationed") or a.get("stationed", False),
                 updated=core.iso())
        b.update(fields)
        mailbox.repoint(root, b["position"], a["id"], b["id"])
        return dict(b)
    rec = update(root, fn)
    if rec:
        journal(root, "supersede", session=rec["id"], position=rec.get("position"), successor_of=rec["successor_of"],
                reason=reason)
    return rec


def claim_mail(root, mail: dict, key):
    """Claim mail for the session that is current for a session ID or spawn token. It takes the lock adopt()
    takes, so a spawn that gets its real ID at this very moment still ends up holding the mail."""
    with core.locked(_path(root)):
        cur = _current(load(root), key)
        return mailbox.claim(root, mail, cur["id"] if cur else key)


def mark_closing(root, sid, reason: str):
    """The session's task is over: from now on the courier gives it no mail and does not resume it, and the
    close that is scheduled next stops it unless it is taken up again first. Returns the record, with the
    `close_id` the scheduled close has to show, or None when the session is not running."""
    def fn(data):
        s = data["sessions"].get(sid)
        if s is None or s.get("state") not in ("starting", "live", "closing"):
            return None
        s.update(state="closing", activity="idle", closed_reason=reason, close_id=uuid.uuid4().hex,
                 closing_ts=core.now_ts(), updated=core.iso())
        return dict(s)
    return update(root, fn)


def take_up(root, sid, **fields):
    """A session that was about to be closed has work again (a prompt reached it): it is live, and the
    scheduled close finds that out and leaves it alone. Returns the record when it was closing, else None."""
    def fn(data):
        s = data["sessions"].get(sid)
        if s is None or s.get("state") != "closing":
            return None
        s.update(state="live", closed_reason=None, close_id=None, closing_ts=None, updated=core.iso())
        s.update(fields)
        return dict(s)
    rec = update(root, fn)
    if rec:
        journal(root, "taken-up", session=sid, position=rec.get("position"))
    return rec


def still_closing(root, sid, close_id):
    """The record of the session if it is still waiting for the close that carries this `close_id`, read
    under the registry lock; None when it was taken up again, closed by something else, or replaced."""
    def fn(data):
        s = data["sessions"].get(sid)
        if s is None or s.get("state") != "closing" or s.get("close_id") != close_id:
            return None
        return dict(s)
    return update(root, fn)


def closed(root, sid, reason: str):
    """The session's process was stopped, or is gone. A retired session stays retired, and the reason a
    session was closed for is kept when one is on record already. Returns the record."""
    def fn(data):
        s = data["sessions"].get(sid)
        if s is None:
            return None
        if s.get("state") != "retired":
            s["state"] = "closed"
        s.update(activity="idle", pid=None, close_id=None, closing_ts=None, stopping=None, updated=core.iso(),
                 closed_reason=s.get("closed_reason") or reason)
        return dict(s)
    return update(root, fn)


def hold(root, position):
    """The record of a position's failed starts, or None."""
    return load(root)["holds"].get(position)


def hold_failed(root, position, **fields) -> dict:
    """Count one more failed start of a position. Returns the hold; "failures" is the count in a row."""
    def fn(data):
        h = data["holds"].setdefault(position, {"failures": 0, "notified": False, "since": core.iso()})
        h["failures"] = int(h.get("failures") or 0) + 1
        h.update(fields)
        h["last"] = core.iso()
        return dict(h)
    return update(root, fn)


def hold_update(root, position, **fields):
    def fn(data):
        h = data["holds"].get(position)
        if h is not None:
            h.update(fields)
        return dict(h) if h is not None else None
    return update(root, fn)


def hold_clear(root, position):
    """Forget a position's failed starts. Returns the hold that was there, or None."""
    if position not in load(root)["holds"]:
        return None
    return update(root, lambda data: data["holds"].pop(position, None))


def fallback(root, launcher):
    """What starts the sessions of a launcher that cannot start them at the moment, or None."""
    return load(root)["fallbacks"].get(launcher)


def fallback_set(root, launcher: str, used: str, cause: str, position: str):
    """Record that `used` starts the sessions `launcher` cannot start (`cause`). Returns (record, whether
    this is news): news is the first time, or another cause or stand-in than the one on record."""
    def fn(data):
        old = data["fallbacks"].get(launcher) or {}
        new = (old.get("used"), old.get("cause")) != (used, cause)
        if new:
            data["fallbacks"][launcher] = {"used": used, "cause": cause, "since": core.iso(), "notified": False,
                                           "positions": []}
        rec = data["fallbacks"][launcher]
        if position not in rec.setdefault("positions", []):
            rec["positions"].append(position)
        return dict(rec), new
    return update(root, fn)


def fallback_update(root, launcher, **fields):
    def fn(data):
        f = data["fallbacks"].get(launcher)
        if f is not None:
            f.update(fields)
        return dict(f) if f is not None else None
    return update(root, fn)


def fallback_clear(root, launcher):
    """The launcher starts sessions again. Returns the record that was there, or None."""
    if launcher not in load(root)["fallbacks"]:
        return None
    return update(root, lambda data: data["fallbacks"].pop(launcher, None))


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
    return session.get("state") in ("starting", "live", "closing", "closed") and not session.get("retiring")
