"""The courier and the monitor.

The courier (route_all) scans the new box of every position mailbox, picks a session for each piece of
mail and delivers it.
The monitor (monitor_loop) loops over three jobs: sync the registry, run the courier, and requeue mail that
was delivered but never acknowledged. It is the process that does time-based work while every session is
idle, and it is started automatically when there is such work (ensure_monitor, docs/design.md 3.8).

A position whose sessions fail to start is not tried on every pass: launchers.held_why says when the next
try is due. The courier never stops trying while mail waits (docs/design.md 3.7).

How a session is picked (docs/design.md 3.2):
  1. a reply goes back to the original session (affinity), or to the session that holds its place now;
     another one takes it only if that one retired
  2. a session of the position that is idle and has no open task
  3. when the position's Reuse is resume, the most recently closed session that is not retired
  4. a new session, while the position is below its session limit
  5. the idle session with the fewest open tasks
  6. otherwise the mail waits in the mailbox
Retired and retiring sessions get no new mail. Neither does a session that is `closing`: its close is
scheduled, and mail for it waits the moment the close takes and is delivered right after (3.5).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

from . import assistant, core, issue, launchers, mailbox, registry, table as table_mod

SYNC_SECONDS = 30                 # how often the monitor runs `hr sync`
SYNC_STARTING_SECONDS = 5         # and how often while a session scripts started has not shown up yet: whether
                                  # its job failed is read from `claude agents --json` (docs/design.md 3.7)
_in_monitor = False               # set in the monitor's own process: it does not start another one


def waiter_alive(root, sid: str) -> bool:
    """Whether a session has a mail waiter that can wake it: the waiter's process is alive, and so is the
    session process it belongs to (`of`, which the waiter records). A waiter whose session was killed is
    orphaned, not stopped; it ends by itself within a poll (hooks.wait_mail), and until then it does not
    count."""
    data = core.read_json(core.run_dir(root) / ("wait-%s.json" % sid)) or {}
    return core.pid_alive(data.get("pid")) and ("of" not in data or core.pid_alive(data.get("of")))


def reachable(s: dict) -> bool:
    """Whether scripts can get mail to a session at all: it runs, or it is one they can resume. A session
    the user opened whose process has ended is neither: nothing resumes it (in version 0.7.0 the courier
    tried, and journaled a failed resume with the launcher `current`, docs/design.md 9.5)."""
    return s.get("state") != "closed" or s.get("launcher") in launchers.NAMES


class _Waits:
    """What each piece of waiting mail waits for, kept in .asterism/run/waits.json between passes. A wait
    goes into the journal when it starts and when its reason changes, not at every pass: the monitor runs a
    pass every two seconds. Only touched under the route lock."""

    def __init__(self, root):
        self.path = core.run_dir(root) / "waits.json"
        old = core.read_json(self.path, {})
        self.old = old if isinstance(old, dict) else {}
        self.new = {}

    def changed(self, mail_id: str, key: str) -> bool:
        self.new[mail_id] = key
        return self.old.get(mail_id) != key

    def save(self) -> None:
        if self.new == self.old:
            return
        if self.new:
            core.write_json(self.path, self.new)
        else:
            core.unlink(self.path)


def _pick(root, pos, mail, sess):
    """Returns (kind, session, why): ("session", session, None), ("spawn", None, None) or
    ("wait", None, (key, text)). A session that is `closing` can be the pick: the mail then waits for its
    close, which _deliver says."""
    by_id = {s["id"]: s for s in sess}
    # the session the sender named, or whichever session holds its place now: its real ID after a background
    # spawn, its successor after /clear or after a copy Claude Code made
    aff = registry.current(root, mail["affinity"]) if mail.get("affinity") else None
    aff = by_id.get(aff["id"]) if aff else None
    if aff and aff.get("state") != "retired" and aff.get("position") == pos.name and reachable(aff):
        return "session", aff, None
    cands = [s for s in sess if registry.eligible(s)]
    running = [s for s in sess if s.get("state") in registry.RUNNING]

    def load_of(s):
        return len(mailbox.open_tasks(root, pos.name, s["id"]))

    idle = [s for s in cands if s.get("state") == "live" and s.get("activity") == "idle"]
    free = [s for s in idle if load_of(s) == 0]
    if pos.name == core.ASSISTANT or pos.launcher == "current":
        # The assistant. Its sessions are the user's: the one they opened, or the background session that
        # `asterism assistant start` runs. No session is started for mail alone, but a background assistant
        # whose process is gone is resumed with it, and one that is just taking the position over gets it
        # when it starts. A session that is giving the position away gets nothing (docs/design.md 3.2, 5).
        able = sorted([s for s in cands if not (s.get("handover") or {}).get("stage") == "switching"],
                      key=lambda s: s.get("updated", ""))
        for state in ("live", "starting", "closed"):
            users = [s for s in able if s.get("state") == state
                     and (state == "live" or s.get("launcher") in launchers.NAMES)]
            if users:
                return "session", users[-1], None
        going = [s for s in sess if (s.get("handover") or {}).get("kind") == "continue"]
        if going:
            return "wait", None, ("continuing", "session %s of position %s has ended and goes on as a background "
                                  "session; the mail is delivered when that has started."
                                  % (going[-1]["id"], pos.name))
        return "wait", None, ("no-session", "no session of position %s is open. Its sessions are opened by the "
                              "user and never by scripts; the mail is delivered when one starts." % pos.name)
    if free:
        return "session", free[0], None
    if pos.reuse == "resume" or mail.get("type") != "task":
        back = sorted([s for s in cands if s.get("state") in ("closing", "closed")
                       and s.get("launcher") in launchers.NAMES], key=lambda s: s.get("updated", ""))
        if back:
            return "session", back[-1], None
    if pos.cap is None or len(running) < pos.cap:
        return "spawn", None, None
    if idle:
        return "session", min(idle, key=load_of), None
    return "wait", None, ("limit", "no session available and the position is at its session limit")


def _first_prompt(pos, mail) -> str:
    return ('This session belongs to the Asterism position "%s"; its superior position is "%s". The position '
            "brief is injected by SessionStart, and `asterism whoami` shows it again.\n\n%s"
            % (pos.name, pos.parent or "-", mailbox.render(mail)))


def _deliver(root, pos, mail, kind, target, cfg, actions, waits, self_sid=None, why=None):
    def note(action, **kw):
        rec = {"mail": mail["id"], "position": pos.name, "action": action}
        rec.update(kw)
        actions.append(rec)
        registry.journal(root, "deliver", **rec)

    def parked(key, action, **kw):
        """The mail stays where it is. Every pass reports it; the journal gets it once per reason."""
        rec = {"mail": mail["id"], "position": pos.name, "action": action}
        rec.update(kw)
        actions.append(rec)
        if waits.changed(mail["id"], key):
            registry.journal(root, "deliver", why=key, **rec)

    def failed(action, res, **kw):
        if res.get("first"):                     # the chosen launcher failed, and then its stand-in did
            kw["first"] = {"launcher": res["first"]["launcher"], "cause": res["first"]["cause"]}
        note(action, launcher=res["launcher"], cause=res["cause"], detail=res["detail"][:200],
             advice=res["advice"], **kw)

    def claim(key):
        """Claim for the session that holds this ID or spawn token now; returns the ID it was claimed for."""
        return (registry.claim_mail(root, mail, key) or {}).get("claimed_by") or key

    if kind == "wait":
        parked(why[0], "wait", reason=why[1])
        return
    s = target
    if s and s.get("state") == "closing":
        parked("closing:%s" % s["id"], "wait", session=s["id"],
               reason="session %s is being closed; the mail is delivered right after the close." % s["id"])
        return
    if kind == "spawn" or s.get("state") == "closed":
        held = launchers.held_why(root, pos.name)    # failed starts are not repeated on every pass
        if held:
            parked(held[0], "wait", reason=held[1], **({"session": s["id"]} if s else {}))
            return
    if kind == "spawn":
        res = launchers.spawn(root, pos, _first_prompt(pos, mail), cfg=cfg)
        if not res["ok"]:
            failed("spawn failed", res)
            return
        note("spawned", session=claim(res["session"]), launcher=res["launcher"], handle=res["handle"],
             **({"fallback_from": res["fallback_from"]} if res.get("fallback_from") else {}))
        return
    sid = s["id"]
    if s.get("state") == "closed":
        res = launchers.resume(root, pos, s, mailbox.render(mail))
        if res.get("cause") == launchers.STILL_RUNNING:
            parked("running:%s" % sid, "wait", session=sid,
                   reason="session %s has not stopped yet; it is resumed with the mail as soon as it has." % sid)
            return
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
            parked("parked:%s" % sid, "assigned, waiting for the session to claim it", session=sid)
    else:
        note("assigned", session=sid)


def route_all(root, self_sid=None) -> list:
    """Run the courier once and return the list of what it did. self_sid is the caller's own session (used
    in hooks); it is never woken."""
    from . import hr
    actions = []
    try:
        hr.look(root)                            # before the lock: what it settles may take the lock itself
    except core.AsterismError:
        pass
    with core.locked(core.state(root) / "route"):
        tbl = table_mod.load(root)
        cfg = core.load_config(root)
        waits = _Waits(root)

        def by_script(name):
            pos = tbl.positions.get(name)
            return bool(pos and (pos.is_system or pos.launcher == "script"))
        # script-run positions (hr) go first: handling their mail produces replies, and those replies must be
        # routed in this same pass whatever the alphabetical order of the position names is
        # the assistant goes last: a failed start earlier in the pass sends it a notice
        names = sorted(mailbox.positions_with_mail(root), key=lambda n: (not by_script(n), n == core.ASSISTANT))
        try:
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
                        if cur and cur.get("state") in ("starting", "live", "closing", "closed") and reachable(cur):
                            if assigned == self_sid or cur.get("state") in ("starting", "live") and (
                                    cur.get("activity") == "busy" or waiter_alive(root, assigned)):
                                continue           # it claims the mail itself when its turn ends or while waiting
                            _deliver(root, pos, mail, "session", cur, cfg, actions, waits)
                            continue
                        mail = mailbox.assign(root, mail, None)
                    kind, target, why = _pick(root, pos, mail, sess)
                    _deliver(root, pos, mail, kind, target, cfg, actions, waits, self_sid, why)
        finally:
            waits.save()
    ensure_monitor(root)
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


# ---- the monitor ----------------------------------------------------------

def _pidfile(root):
    return core.run_dir(root) / "monitor.json"


def _stopped_marker(root):
    return core.run_dir(root) / "monitor.stopped"


def monitor_status(root) -> dict:
    """Whether the monitor runs. The monitor holds a lock on its pid file for as long as it lives, so a pid
    that another process got after a crash is never taken for it."""
    data = core.read_json(_pidfile(root)) or {}
    probe = core.try_lock(_pidfile(root))
    if probe is not None:
        probe.close()
    running = probe is None and core.pid_alive(data.get("pid"))
    off = autostart_off(root)
    return {"running": running, "pid": data.get("pid") if running else None,
            "started": data.get("started") if running else None, "auto": bool(data.get("auto")) if running else None,
            "autostart": "off: %s" % off if off else "on", "work": has_work(root)}


def autostart_off(root):
    """Why the monitor is not started automatically in this project, or None when it is."""
    if os.environ.get("ASTERISM_NO_MONITOR") == "1":
        return "ASTERISM_NO_MONITOR is set"
    if not core.load_config(root).get("monitor_autostart", True):
        return "`monitor_autostart` is false in .asterism/config.json"
    if _stopped_marker(root).exists():
        return "`asterism monitor stop` was run; `asterism monitor start` turns it on again"
    return None


def has_work(root) -> bool:
    """Whether there is work that only time moves on, which is what the monitor is for:

      - a session scripts started that is starting, running or closing: `hr sync` watches it (a process that
        is gone, a spawn that never started, a session listed as waiting, a close that is overdue). The
        assistant's background session counts only while it starts or is being restarted;
      - an assistant the user opened, while it has work pending: every pass looks whether its process is
        still there (hr.look), and one that was killed goes on as a background session;
      - a handover of the assistant position that is under way (`hr sync` settles one that got stuck), and
        a continuation that was dropped for the session the user's `/bg` started, until it is certainly
        not running;
      - mail waiting in the mailbox of a position that scripts start sessions for (a retry after a failed
        start, a session limit), or of any position that has a session in the registry's running states,
        or of the assistant when a background session of it can be resumed;
      - mail that was delivered and not acknowledged yet (the acknowledgement timeout).

    Mail for the assistant with no assistant session open is not such work: only the user opening a session
    moves it on, and that session's SessionStart delivers it."""
    try:
        tbl = table_mod.load(root)
    except core.AsterismError:
        return False
    everyone = registry.sessions(root)
    sessions = [s for s in everyone if s.get("state") in registry.RUNNING]

    def watched(s):
        """A session scripts started is watched while it has a process. The assistant's background session
        is the user's and can sit idle for hours: it is watched only while something is under way. An
        assistant the user opened is watched while it has work pending, so that a process that was killed
        is noticed and the work goes on (hr.look); with nothing pending there is nothing to go on with."""
        if s.get("launcher") not in launchers.NAMES:
            return (s.get("position") == core.ASSISTANT and s.get("launcher") == "current"
                    and s.get("state") == "live" and continues and bool(assistant.pending_work(root, s["id"])))
        return s.get("position") != core.ASSISTANT or s.get("state") != "live" or bool(s.get("waking"))
    continues = core.load_config(root).get("assistant_continue") == "pending"
    if any(watched(s) for s in sessions) or any(s.get("handover") or s.get("stray") for s in everyone):
        return True
    occupied = {s.get("position") for s in sessions}
    if any(s.get("position") == core.ASSISTANT and s.get("state") == "closed" and registry.eligible(s)
           and s.get("launcher") in launchers.NAMES for s in everyone):
        occupied.add(core.ASSISTANT)             # a background assistant that mail resumes
    for name in mailbox.positions_with_mail(root):
        pos = tbl.positions.get(name)
        if pos is None:
            continue
        scripted = not (pos.is_system or pos.launcher in ("script", "current") or name == core.ASSISTANT)
        if (scripted or name in occupied) and any(mailbox.box(root, name, "new").glob("*.json")):
            return True
        if any(m.get("state") == "delivered" for m in mailbox.listing(root, name, "cur")):
            return True
    return False


def start_monitor(root, auto=False):
    """Start the monitor as a process of its own, detached from this one. Returns its pid."""
    # The monitor is not part of the session whose hook or command starts it: it carries none of that
    # session's marks, and closing that session does not end it (core.clean_env, launchers.reap).
    env = dict(core.clean_env(), ASTERISM_ROOT=str(root), PYTHONPATH=str(core.PACKAGE_ROOT / "lib"))
    with open(core.run_dir(root) / "monitor.log", "a") as log:
        p = subprocess.Popen([sys.executable, "-m", "asterism", "monitor", "run"] + (["--auto"] if auto else []),
                             env=env, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                             start_new_session=True)
    return p.pid


def ensure_monitor(root) -> bool:
    """Start the monitor when there is work for it, none is running, and nothing says it should stay off:
    the user's `asterism monitor stop`, or `monitor_autostart` in the config. Called when a session starts
    and after every delivery pass. A monitor started here exits by itself when the work is done. Returns
    whether one was started."""
    if _in_monitor or autostart_off(root):
        return False
    probe = core.try_lock(_pidfile(root))
    if probe is None:
        return False                             # one is running
    probe.close()
    if not has_work(root):
        return False
    try:
        start_monitor(root, auto=True)
    except OSError as e:
        registry.journal(root, "monitor-error", error="could not start the monitor: %s" % type(e).__name__)
        return False
    return True                                  # the monitor journals its own start, once it holds the lock


def monitor_loop(root, once=False, ticks=None, auto=False) -> int:
    """The monitor's main loop. once=True runs a single pass. With auto, the way ensure_monitor starts it,
    the loop ends when there has been no work for `monitor_idle_seconds`, and it ends quietly at once when
    another monitor already runs. There is one monitor per project: it holds a lock for as long as it lives."""
    global _in_monitor
    from . import hr
    cfg = core.load_config(root)
    lock = None
    if not once:
        for _ in range(20):                      # a status probe holds the lock for an instant
            lock = core.try_lock(_pidfile(root))
            if lock is not None:
                break
            time.sleep(0.05)
        if lock is None:
            if auto:
                return 0
            raise core.AsterismError("The monitor is already running (pid %s)."
                                     % (core.read_json(_pidfile(root)) or {}).get("pid"))
        core.write_json(_pidfile(root), {"pid": os.getpid(), "started": core.iso(), "auto": bool(auto)})
        _in_monitor = True
        # Journaled here, by the one that got the lock. Two starts at the same moment (a command and a hook)
        # used to leave two lines, although only one monitor ran.
        registry.journal(root, "monitor-started", pid=os.getpid(), auto=bool(auto))
    stop = {"flag": False}

    def on_signal(*_):
        stop["flag"] = True
    if not once:
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
    n = 0
    last_sync = 0.0
    idle_since = None
    try:
        while not stop["flag"]:
            try:
                starting = any(s.get("launcher") in launchers.NAMES
                               for s in registry.sessions(root, states=("starting",)))
                if once or core.now_ts() - last_sync >= (SYNC_STARTING_SECONDS if starting else SYNC_SECONDS):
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
            if auto:
                if has_work(root):
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.time()
                elif time.time() - idle_since >= float(cfg["monitor_idle_seconds"]):
                    registry.journal(root, "monitor-exit", reason="no work", passes=n)
                    break
            time.sleep(float(cfg["monitor_interval_seconds"]))
    finally:
        if not once:
            _in_monitor = False
            if (core.read_json(_pidfile(root)) or {}).get("pid") == os.getpid():
                core.unlink(_pidfile(root))
            lock.close()
    return n


def monitor_stop(root, timeout=10.0, by_user=False):
    """Stop the monitor. Returns None if it was not running, True if it stopped, False on timeout. With
    by_user, as `asterism monitor stop` calls it, the monitor is not started automatically again in this
    project until `asterism monitor start`."""
    if by_user:
        core.write_json(_stopped_marker(root), {"at": core.iso()})
    st = monitor_status(root)
    if not st["running"]:
        return None
    os.kill(int(st["pid"]), signal.SIGTERM)
    deadline = time.time() + timeout
    while time.time() < deadline and core.pid_alive(st["pid"]):
        time.sleep(0.1)
    return not core.pid_alive(st["pid"])


def monitor_allow(root) -> bool:
    """Take back an earlier `asterism monitor stop`. Returns whether there was one."""
    return core.unlink(_stopped_marker(root))
