"""The courier and the monitor.

The courier (route_all) scans the new box of every position mailbox, picks a session for each piece of
mail and delivers it.
The monitor (monitor_loop) loops over three jobs: sync the registry, run the courier, and requeue mail that
was delivered but never acknowledged.

A position whose sessions fail to start is not tried on every pass: launchers.held says when the next try
is due, and after `spawn_max_attempts` failures in a row the courier stops until `asterism session retry`
(docs/design.md 3.7).

How a session is picked (docs/design.md 3.2):
  1. a reply goes back to the original session (affinity), or to the session that holds its place now;
     another one takes it only if that one retired
  2. a session of the position that is idle and has no open task
  3. when the position's Reuse is resume, the most recently closed session that is not retired
  4. a new session, while the position is below its session limit
  5. the idle session with the fewest open tasks
  6. otherwise the mail waits in the mailbox
Retired and retiring sessions get no new mail.
"""
from __future__ import annotations

import os
import signal
import time

from . import core, issue, launchers, mailbox, registry, table as table_mod


def waiter_alive(root, sid: str) -> bool:
    data = core.read_json(core.run_dir(root) / ("wait-%s.json" % sid)) or {}
    return core.pid_alive(data.get("pid"))


def _pick(root, pos, mail, sess):
    """Returns ("session", session) | ("spawn", None) | ("wait", None)."""
    by_id = {s["id"]: s for s in sess}
    # the session the sender named, or whichever session holds its place now: its real ID after a background
    # spawn, its successor after /clear or after a copy Claude Code made
    aff = registry.current(root, mail["affinity"]) if mail.get("affinity") else None
    aff = by_id.get(aff["id"]) if aff else None
    if aff and aff.get("state") != "retired" and aff.get("position") == pos.name:
        return "session", aff
    cands = [s for s in sess if registry.eligible(s)]
    live = [s for s in sess if s.get("state") in ("starting", "live")]

    def load_of(s):
        return len(mailbox.open_tasks(root, pos.name, s["id"]))

    idle = [s for s in cands if s.get("state") == "live" and s.get("activity") == "idle"]
    free = [s for s in idle if load_of(s) == 0]
    if pos.name == core.ASSISTANT or pos.launcher == "current":
        users = sorted([s for s in cands if s.get("state") == "live"], key=lambda s: s.get("updated", ""))
        return ("session", users[-1]) if users else ("wait", None)
    if free:
        return "session", free[0]
    closed = sorted([s for s in cands if s.get("state") == "closed" and s.get("launcher") in launchers.NAMES],
                    key=lambda s: s.get("updated", ""))
    if closed and (pos.reuse == "resume" or mail.get("type") != "task"):
        return "session", closed[-1]
    if pos.cap is None or len(live) < pos.cap:
        return "spawn", None
    if idle:
        return "session", min(idle, key=load_of)
    return "wait", None


def _first_prompt(pos, mail) -> str:
    return ('This session belongs to the Asterism position "%s"; its superior position is "%s". The position '
            "brief is injected by SessionStart, and `asterism whoami` shows it again.\n\n%s"
            % (pos.name, pos.parent or "-", mailbox.render(mail)))


def _deliver(root, pos, mail, kind, target, cfg, actions, self_sid=None):
    def note(action, **kw):
        rec = {"mail": mail["id"], "position": pos.name, "action": action}
        rec.update(kw)
        actions.append(rec)
        registry.journal(root, "deliver", **rec)

    def failed(action, res, **kw):
        note(action, launcher=res["launcher"], cause=res["cause"], detail=res["detail"][:200],
             advice=res["advice"], **kw)

    def claim(key):
        """Claim for the session that holds this ID or spawn token now; returns the ID it was claimed for."""
        return (registry.claim_mail(root, mail, key) or {}).get("claimed_by") or key

    if kind == "wait":
        note("wait", reason="no session available and the position is at its session limit")
        return
    s = target
    if kind == "spawn" or s.get("state") == "closed":
        why = launchers.held(root, pos.name)     # failed starts are not repeated on every pass
        if why:
            note("wait", reason=why, **({"session": s["id"]} if s else {}))
            return
    if kind == "spawn":
        res = launchers.spawn(root, pos, _first_prompt(pos, mail), cfg=cfg)
        if not res["ok"]:
            failed("spawn failed", res)
            return
        note("spawned", session=claim(res["session"]), launcher=res["launcher"], handle=res["handle"])
        return
    sid = s["id"]
    if s.get("state") == "closed":
        res = launchers.resume(root, pos, s, mailbox.render(mail))
        if not res["ok"]:
            failed("resume failed", res, session=sid)
            return
        note("resumed", session=claim(sid), launcher=res["launcher"])
        return
    if mail["to"].get("session") != sid:
        mail = mailbox.assign(root, mail, sid)
    if sid == self_sid:
        note("assigned")                         # the caller is this very session; it claims the mail itself
    elif s.get("state") == "live" and s.get("activity") == "idle" and not waiter_alive(root, sid):
        ok, _ = launchers.wake(root, pos, s, mailbox.render(mail))
        if ok:
            sid = claim(sid)                     # a copy that Claude Code started holds the position by now
            registry.set_fields(root, sid, activity="busy")
            note("woken", session=sid)
        else:
            note("assigned, waiting for the session to claim it", session=sid)
    else:
        note("assigned", session=sid)


def route_all(root, self_sid=None) -> list:
    """Run the courier once and return the list of what it did. self_sid is the caller's own session (used
    in hooks); it is never woken."""
    from . import hr
    actions = []
    with core.locked(core.state(root) / "route"):
        tbl = table_mod.load(root)
        cfg = core.load_config(root)
        def by_script(name):
            pos = tbl.positions.get(name)
            return bool(pos and (pos.is_system or pos.launcher == "script"))
        # script-run positions (hr) go first: handling their mail produces replies, and those replies must be
        # routed in this same pass whatever the alphabetical order of the position names is
        # the assistant goes last: a failed start earlier in the pass sends it a notice
        names = sorted(mailbox.positions_with_mail(root), key=lambda n: (not by_script(n), n == core.ASSISTANT))
        for name in names:
            pos = tbl.positions.get(name)
            if pos is None:
                continue
            for mail in mailbox.listing(root, name, "new"):
                if pos.is_system or pos.launcher == "script":
                    actions.append(hr.process(root, mail))
                    continue
                sess = registry.sessions(root, position=name)
                assigned = mail["to"].get("session")
                if assigned:
                    cur = next((s for s in sess if s["id"] == assigned), None)
                    if cur and cur.get("state") in ("starting", "live", "closed"):
                        if assigned == self_sid or cur.get("state") != "closed" and (
                                cur.get("activity") == "busy" or waiter_alive(root, assigned)):
                            continue               # it claims the mail itself when its turn ends or while waiting
                        _deliver(root, pos, mail, "session", cur, cfg, actions)
                        continue
                    mail = mailbox.assign(root, mail, None)
                kind, target = _pick(root, pos, mail, sess)
                _deliver(root, pos, mail, kind, target, cfg, actions, self_sid)
    return actions


def sweep_acks(root) -> list:
    """Mail delivered but not acknowledged in time: left alone while the session is busy, otherwise requeued.
    After too many attempts it is marked stuck and the sending position is notified."""
    cfg = core.load_config(root)
    out = []
    now = core.now_ts()
    for name in mailbox.positions_with_mail(root):
        for mail in mailbox.listing(root, name, "cur"):
            if mail.get("state") != "delivered":
                continue
            if now - float(mail.get("delivered_ts") or now) < float(cfg["ack_timeout_seconds"]):
                continue
            s = registry.get(root, mail.get("claimed_by") or "")
            if s and s.get("state") in ("starting", "live") and s.get("activity") == "busy":
                continue
            if int(mail.get("attempts") or 0) >= int(cfg["max_attempts"]):
                m = {k: v for k, v in mail.items() if not k.startswith("_")}
                m["state"] = "stuck"
                core.write_json(mail["_path"], m)
                frm = mail["from"].get("position")
                if frm and frm != core.USER:
                    try:
                        mailbox.send(root, core.HR, None, frm, "Mail delivery failed: %s" % mail["subject"],
                                     "Mail %s was delivered %s times without being acknowledged. Redelivery "
                                     "has stopped." % (mail["id"], mail["attempts"]),
                                     type="notice")
                    except core.AsterismError:
                        pass
                out.append({"mail": mail["id"], "action": "gave up"})
                issue.record(root, "courier", "delivery-gave-up")
            else:
                mailbox.requeue(root, mail)
                out.append({"mail": mail["id"], "action": "requeued"})
            registry.journal(root, "ack-timeout", **out[-1])
    return out


def _pidfile(root):
    return core.run_dir(root) / "monitor.json"


def monitor_status(root) -> dict:
    data = core.read_json(_pidfile(root)) or {}
    return {"running": core.pid_alive(data.get("pid")), "pid": data.get("pid"), "started": data.get("started")}


def monitor_loop(root, once=False, ticks=None) -> int:
    """The monitor's main loop. once=True runs a single pass."""
    from . import hr
    cfg = core.load_config(root)
    if not once:
        st = monitor_status(root)
        if st["running"] and st["pid"] != os.getpid():
            raise core.AsterismError("The monitor is already running (pid %s)." % st["pid"])
        core.write_json(_pidfile(root), {"pid": os.getpid(), "started": core.iso()})
    stop = {"flag": False}

    def on_signal(*_):
        stop["flag"] = True
    if not once:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    n = 0
    last_sync = 0.0
    try:
        while not stop["flag"]:
            try:
                if once or core.now_ts() - last_sync >= 30:
                    hr.sync(root)
                    last_sync = core.now_ts()
                sweep_acks(root)
                route_all(root)
            except core.AsterismError as e:
                registry.journal(root, "monitor-error", error=str(e))
                issue.record(root, "monitor", "error", exc=e)
            n += 1
            if once or (ticks and n >= ticks):
                break
            time.sleep(float(cfg["monitor_interval_seconds"]))
    finally:
        if not once:
            try:
                _pidfile(root).unlink()
            except OSError:
                pass
    return n


def monitor_stop(root, timeout=10.0) -> bool:
    """Stop the monitor. Returns None if it was not running, True if it stopped, False on timeout."""
    st = monitor_status(root)
    if not st["running"]:
        return None
    os.kill(int(st["pid"]), signal.SIGTERM)
    deadline = time.time() + timeout
    while time.time() < deadline and core.pid_alive(st["pid"]):
        time.sleep(0.1)
    return not core.pid_alive(st["pid"])
