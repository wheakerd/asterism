"""The asterism command line. Every subcommand is a reusable script entry point with --help."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from . import (assistant, core, courier, doctor, hooks, hr, issue, launchers, lifecycle, mailbox, registry,
               table as table_mod)
from .core import AsterismError

GITIGNORE = core.STATE_GITIGNORE


def _print(obj, as_json=False) -> None:
    if as_json or not isinstance(obj, str):
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(obj)


def whoami(root, args=None) -> dict:
    """Who is calling: session ID and position. Detected inside a session; by hand, --as names the position."""
    sid, rec = registry.caller(root)
    position = getattr(args, "as_position", None) or (rec or {}).get("position") or os.environ.get("ASTERISM_POSITION")
    if not position:
        raise AsterismError("Cannot tell the current position: this is not a registered session. "
                            "When calling by hand, add --as <position>.")
    table_mod.load(root).get(position)
    return {"session": sid if rec or not getattr(args, "as_position", None) else None, "position": position}


# ---- init / table ---------------------------------------------------------

def cmd_init(args) -> int:
    root = os.path.abspath(args.root or os.getcwd())
    tpl = core.PACKAGE_ROOT / "templates"
    dst = os.path.join(root, core.table_name())
    made = []
    if not os.path.exists(dst) or args.force:
        shutil.copyfile(tpl / core.TABLE_NAME, dst)
        made.append(dst)
    st = core.state(root)
    st.mkdir(parents=True, exist_ok=True)
    for name, text in ((".gitignore", GITIGNORE),):
        if not (st / name).exists():
            core.atomic_write(st / name, text)
            made.append(str(st / name))
    for name in ("config.json", "claude-settings.json"):
        if not (st / name).exists():
            shutil.copyfile(tpl / name, st / name)
            made.append(str(st / name))
    tbl = table_mod.load(root)
    for p in tbl.positions:
        mailbox.ensure(root, p)
    probs = tbl.problems()
    print("Project root: %s" % root)
    print("Created: %s" % (", ".join(made) if made else "nothing (everything already exists, nothing overwritten)"))
    for p in probs:
        print("Table problem: %s" % p)
    print(doctor.brief(doctor.run(root)))        # the same checks as `asterism doctor`; the exit code stays init's own
    return 1 if probs else 0


def cmd_doctor(args) -> int:
    report = doctor.run(args.root)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else doctor.render(report))
    return 0 if report["ready"] else 1


def cmd_table(args) -> int:
    root = core.require_root()
    tbl = table_mod.load(root)
    if args.action == "check":
        probs = tbl.problems()
        print("\n".join(probs) if probs else "The position table has no problems (%d positions)." % len(tbl.positions))
        return 1 if probs else 0
    _print([p.to_dict() for p in tbl.positions.values()], True)
    return 0


def cmd_whoami(args) -> int:
    root = core.require_root()
    me = whoami(root, args)
    tbl = table_mod.load(root)
    pos = tbl.get(me["position"])
    me.update(superior=pos.parent, duties=pos.duty, subordinates=[k.name for k in tbl.children(pos.name)],
              open_tasks=[m["id"] for m in mailbox.open_tasks(root, pos.name, me["session"] or "")])
    _print(me, True)
    return 0


# ---- mail -----------------------------------------------------------------

def cmd_mail(args) -> int:
    root = core.require_root()
    a = args.action
    if a == "show":
        mail, b = mailbox.find(root, args.id)
        print("[%s] %s" % (b, mailbox.render(mail)))
        return 0
    me = whoami(root, args)
    if a == "send":
        body = core.read_text_arg(args.body, args.body_file)
        mail = mailbox.send(root, me["position"], me["session"], args.to, args.subject, body,
                            type=args.type, force=args.force, affinity=args.session)
        _wrote(root, me, args.to)
        acts = courier.route_all(root)
        print("Sent %s -> %s" % (mail["id"], args.to))
        for x in acts:
            if x.get("mail") == mail["id"]:
                print("Delivery: %s%s" % (x["action"], " (session %s)" % x["session"] if x.get("session") else ""))
                _why(x)
        if args.type == "task" and me["session"] and registry.get(root, me["session"]) and args.to != core.HR:
            # said to a session, where it reads it whichever skill it loaded: what to do after sending
            print("The reply is delivered into this session by itself. End the turn now; a command that waits "
                  "or polls for it does not bring it sooner and is refused.")
    elif a == "reply":
        body = core.read_text_arg(args.body, args.body_file)
        rep = mailbox.reply(root, args.id, me["position"], me["session"], body, subject=args.subject)
        _wrote(root, me, rep["to"]["position"])
        courier.route_all(root)
        print("Replied to %s -> %s (reply %s); the original task is finished."
              % (args.id, rep["to"]["position"], rep["id"]))
    elif a == "ack":
        mailbox.ack(root, args.id, me["session"])
        print("Acknowledged %s" % args.id)
    elif a == "open":
        rows = mailbox.open_tasks(root, me["position"], me["session"] or "")
        _print([{"id": m["id"], "subject": m["subject"], "from": m["from"]["position"], "state": m["state"]}
                for m in rows], True)
    elif a == "inbox":
        position = args.position or me["position"]
        boxes = ("new", "cur", "done") if args.all else ("new", "cur")
        rows = []
        for b in boxes:
            for m in mailbox.listing(root, position, b):
                rows.append({"box": b, "id": m["id"], "type": m["type"], "subject": m["subject"],
                             "from": m["from"]["position"], "state": m["state"], "claimed_by": m.get("claimed_by")})
        _print(rows, True)
    return 0


def _wrote(root, me: dict, to: str) -> None:
    """A session wrote to its superior position. What it was refused is taken as told, and the notice the
    Stop hook would send in its place is not sent (hooks._idle_with_task)."""
    pos = table_mod.load(root).positions.get(me["position"])
    if not me.get("session") or not pos or pos.parent != to:
        return

    def fn(s):
        s["refusals"] = []
        if s.get("nudge"):
            s["nudge"] = dict(s["nudge"], wrote=core.iso())
    registry.change(root, me["session"], fn)


def _why(action: dict) -> None:
    """Under a delivery that did not happen: why, and what whoever has to act can do. The mail stays queued."""
    if action.get("cause"):
        print("  %s" % launchers.explain(action).replace("\n", "\n  "))
    elif action.get("reason"):
        print("  %s" % action["reason"])


# ---- courier / monitor ----------------------------------------------------

def cmd_monitor(args) -> int:
    root = core.require_root()
    a = args.action
    if a == "once":
        hr.sync(root)
        _print({"acks": courier.sweep_acks(root), "route": courier.route_all(root)}, True)
    elif a == "run":
        courier.monitor_loop(root, auto=args.auto)
    elif a == "start":
        again = courier.monitor_allow(root)        # takes back an earlier `monitor stop`
        if courier.monitor_status(root)["running"]:
            print("The monitor is already running.%s" % (" It is started automatically again." if again else ""))
            return 0
        print("Monitor started, pid %d." % courier.start_monitor(root))
    elif a == "stop":
        r = courier.monitor_stop(root, by_user=True)
        print("%s It is not started automatically in this project again until `asterism monitor start`."
              % ("The monitor is not running." if r is None else "Monitor stopped." if r
                 else "The monitor did not stop in time."))
        return 0 if r is not False else 1
    else:
        _print(courier.monitor_status(root), True)
    return 0


# ---- hr -------------------------------------------------------------------

def cmd_hr(args) -> int:
    root = core.require_root()
    a = args.action
    if a == "list":
        hr.look(root)                            # an assistant whose process is gone is not listed as running
        rows = registry.sessions(root, position=args.position)
        holds = {k: v for k, v in registry.load(root)["holds"].items() if args.position in (None, k)}
        if args.json:
            _print({"sessions": rows, "stations": registry.load(root)["stations"], "holds": holds,
                    "fallbacks": registry.load(root)["fallbacks"]}, True)
        else:
            print("%-11s %-9s %-8s %-6s %-10s %s" % ("position", "state", "activity", "ctx%", "launcher", "session"))
            for s in rows:
                flag = " retiring" if s.get("retiring") and s.get("state") != "retired" else ""
                flag += " stationed" if registry.is_stationed(root, s) else ""
                flag += " (no session ID yet)" if s.get("pending") and s.get("launcher") == "claude-bg" else ""
                print("%-11s %-9s %-8s %-6s %-10s %s%s" % (s["position"], s["state"], s.get("activity"),
                      s.get("ctx_pct") if s.get("ctx_pct") is not None else "-", s.get("launcher"), s["id"], flag))
            for name in sorted(holds):
                why = launchers.held(root, name)
                print("on hold: %s" % why if why else "%s: %d failed start(s) in a row; the next delivery tries "
                      "again." % (name, holds[name].get("failures") or 0))
            for name, f in sorted(registry.load(root)["fallbacks"].items()):
                print("fallback: sessions of the %s launcher start with %s (%s)."
                      % (name, f.get("used"), launchers.said(f.get("cause"), name)))
    elif a == "add-position":
        pos = hr.add_position(root, args.name, args.parent, args.duty, cap=args.cap, after=args.after,
                              reuse=args.reuse, launcher=args.launcher, mode=args.mode, model=args.model)
        print("Added position %s to %s." % (pos.name, core.table_name()))
    elif a == "station":
        hr.station(root, args.position, by=args.by, session=args.session)
        print("Stationed: %s%s" % (args.position, " (session %s)" % args.session if args.session else ""))
    elif a == "unstation":
        registry.unstation(root, args.position, session=args.session)
        print("No longer stationed: %s" % args.position)
    elif a == "retire":
        hr.retire(root, args.session, args.reason)
        print("Session %s is retired." % args.session)
    elif a == "register":
        registry.register(root, args.session, args.position, state=args.state, launcher=args.launcher)
        print("Registered %s -> %s" % (args.session, args.position))
    elif a == "sync":
        _print(hr.sync(root), True)
    return 0


# ---- session --------------------------------------------------------------

def cmd_session(args) -> int:
    root = core.require_root()
    a = args.action
    if a == "close":
        ok, detail = launchers.do_close(root, args.session, delay=args.delay, expect=args.expect)
        print("Closed." if ok else "No close was run: %s" % detail)
        return 0 if ok else 1
    tbl = table_mod.load(root)
    if a == "spawn":
        pos = tbl.get(args.position)
        if pos.is_system or pos.launcher in ("script", "current"):
            raise AsterismError("Sessions of position %s are not spawned by scripts." % pos.name)
        prompt = args.prompt or ('This session belongs to the Asterism position "%s". Run `asterism whoami` for '
                                 "the position brief, then wait for mail." % pos.name)
        # By hand: tried whatever failed before, and a failure is the caller's to read. It is not counted
        # against the position, so it never puts the position on hold and sends no notice.
        res = launchers.spawn(root, pos, prompt, args.launcher, count=False)
        if not res["ok"]:
            raise AsterismError("Spawn failed. %s" % launchers.explain(res))
        rec = registry.get(root, res["session"]) or {}
        out = {"session": res["session"], "position": pos.name, "launcher": res["launcher"], "handle": res["handle"]}
        if res.get("fallback_from"):
            out["fallback_from"] = res["fallback_from"]     # the position's own launcher could not start it
        if rec.get("pending") and res["launcher"] == "claude-bg":
            # Claude Code assigns the ID of a background session; it is registered when the session starts
            out.update(session=None, spawn=res["session"])
        _print(out, True)
    elif a == "resume":
        s = registry.current(root, args.session)
        if not s:
            raise AsterismError("No such session in the registry: %s" % args.session)
        if s.get("state") == "retired":
            raise AsterismError("The session is retired and is not brought back.")
        if s.get("pending"):
            raise AsterismError("That spawn has not become a session yet; there is nothing to resume.")
        if s.get("state") == "closing":
            raise AsterismError("The session is being closed and still runs; it can be resumed once it is closed.")
        res = launchers.resume(root, tbl.get(s["position"]), s, args.prompt or "", count=False)
        if not res["ok"]:
            raise AsterismError("Resume failed. %s" % launchers.explain(res))
        print("Resumed %s" % res["session"])
    elif a == "retry":
        tbl.get(args.position)
        was = registry.hold_clear(root, args.position)
        print("Forgot %d failed start(s) of %s." % (was.get("failures") or 0, args.position) if was
              else "No failed start of %s was on record." % args.position)
        for x in courier.route_all(root):
            if x.get("position") == args.position:
                print("Delivery of %s: %s%s" % (x["mail"], x["action"],
                                                " (session %s)" % x["session"] if x.get("session") else ""))
                _why(x)
    return 0


# ---- assistant ------------------------------------------------------------

def cmd_assistant(args) -> int:
    a = args.action
    if a == "status":
        st = assistant.status_checked()
        root = core.find_root()
        if root is not None:
            hr.look(root)
            held = assistant.holder(root)
            st["holder"] = ({"session": held["id"], "short_id": held.get("handle"), "state": held.get("state")}
                            if held else None)
        _print(st, True)
        return 0
    root = core.require_root()
    if a == "background":
        print(assistant.request_background(root))
    elif a == "resume-bg":
        print(assistant.resume_bg(root, args.session))
    elif a == "start":
        return assistant.start(root, prompt=args.prompt, attach=not args.no_attach, moving=args.moving)
    elif a == "handover":
        return 0 if assistant.handover_run(root, args.session, args.expect, delay=args.delay) else 1
    elif a == "strays":
        _print(assistant.settle_strays(root), True)
    elif a == "handoff":
        position = getattr(args, "position", None) or core.ASSISTANT
        if args.op == "write":
            sid, _ = registry.caller(root)
            p = assistant.handoff_write(root, position, core.read_text_arg(args.body, args.body_file), sid)
            print("Handoff note written to %s. The session that takes over the position gets it at its start, "
                  "and so does this one after a compaction or /clear." % p)
        elif args.op == "show":
            print(assistant.handoff_read(root, position) or "(no handoff note)")
        else:
            print("Cleared." if assistant.handoff_clear(root, position) else "There was no handoff note.")
    return 0


# ---- issue ----------------------------------------------------------------

def cmd_issue(args) -> int:
    root = core.require_root()
    a = args.action
    if a == "send":
        return issue.send(root, args.id)
    if a == "list":
        rows = issue.reports(root)
        if args.json:
            _print(rows, True)
        elif not rows:
            print("No problem in Asterism itself has been recorded in this project.")
        else:
            print("%-11s %-9s %-6s %-21s %s" % ("id", "state", "count", "last seen", "problem"))
            for r in rows:
                what = r["error"] or ("exit %d" % r["exit_code"] if r["exit_code"] is not None else None)
                print("%-11s %-9s %-6d %-21s %s: %s%s%s" % (
                    r["id"], r["state"], r["count"], r["last"] or "-", r["component"], r["kind"],
                    " (%s)" % what if what else "", "  " + r["url"] if r["url"] else ""))
            print("\n`asterism issue draft <id>` builds the report text. Drafting sends nothing; only the user "
                  "can send, with `asterism issue send <id>` in their own terminal.")
    elif a == "draft":
        print(issue.review(root, *issue.draft(root, args.id, args.component, args.symptom)))
    elif a == "show":
        print(issue.review(root, *issue.show(root, args.id)))
    elif a == "discard":
        if bool(args.id) == bool(args.all):
            raise AsterismError("Give one report id, or --all.")
        print("Discarded %d report(s)." % issue.discard(root, args.id, everything=args.all))
    return 0


def cmd_statusline(args) -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        data = {}
    root = core.find_root(data.get("cwd"))
    pct = (data.get("context_window") or {}).get("used_percentage")
    if root is not None:
        lifecycle.record_statusline(root, data)
    print("context %s%%" % (int(pct) if pct is not None else "--"))
    return 0


def cmd_hook(args) -> int:
    return hooks.main(args.event)


def cmd_mcp(args) -> int:
    from . import mcp_server
    return mcp_server.serve()


# ---- argument parsing -----------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="asterism", description="Asterism: command-line tool of the position-based multi-session AI workflow.")
    p.add_argument("--version", action="version", version=core.VERSION)
    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    def who(sp):
        sp.add_argument("--as", dest="as_position", metavar="POSITION",
                        help="when calling by hand, act as this position")

    def body(sp):
        sp.add_argument("--body", help="body text")
        sp.add_argument("--body-file", metavar="FILE", help="read the body from a file; - means standard input")

    s = sub.add_parser("init", help="put the default position table in the project root and create .asterism/, "
                                    "then run the checks of `asterism doctor` and print their summary")
    s.add_argument("--root", help="project root; the current directory by default")
    s.add_argument("--force", action="store_true", help="overwrite an existing position table")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("doctor", help="read-only checks: can Asterism's expected behavior run on this machine "
                                      "and in this project? Exits 0 only when no required check is missing")
    s.add_argument("--root", help="project root to check; by default ASTERISM_ROOT, then the nearest position "
                                  "table from the current directory upward")
    s.add_argument("--json", action="store_true", help="print the report as JSON")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("table", help="show or check the position table")
    s.add_argument("action", choices=["show", "check"])
    s.set_defaults(fn=cmd_table)

    s = sub.add_parser("whoami", help="position, superior, subordinates and open tasks of the current session")
    who(s)
    s.set_defaults(fn=cmd_whoami)

    s = sub.add_parser("mail", help="mailbox: send, list, acknowledge, reply to the superior")
    ms = s.add_subparsers(dest="action", metavar="<action>", required=True)
    x = ms.add_parser("send", help="send mail to a position's mailbox (direct superior or subordinate, or hr)")
    x.add_argument("--to", required=True, metavar="POSITION")
    x.add_argument("--subject", required=True, metavar="SUBJECT")
    x.add_argument("--type", default="task", choices=["task", "notice"], help="task (default) or notice")
    x.add_argument("--session", metavar="SESSION_ID",
                   help="the session of the receiving position this is for, when one of them is meant: the one "
                        "that holds a task, for a notice about that task. Without it the courier picks")
    x.add_argument("--force", action="store_true", help="skip the superior/subordinate check")
    body(x); who(x)
    x = ms.add_parser("reply", help="reply to the superior: answer the sending position and finish the task")
    x.add_argument("id", metavar="MAIL_ID")
    x.add_argument("--subject", metavar="SUBJECT")
    body(x); who(x)
    x = ms.add_parser("ack", help="acknowledge a piece of mail")
    x.add_argument("id", metavar="MAIL_ID"); who(x)
    x = ms.add_parser("show", help="show the full text of a piece of mail")
    x.add_argument("id", metavar="MAIL_ID")
    x = ms.add_parser("open", help="tasks the current session has claimed and not replied to yet"); who(x)
    x = ms.add_parser("inbox", help="list a position's mailbox")
    x.add_argument("--position", metavar="POSITION", help="the current position by default")
    x.add_argument("--all", action="store_true", help="include finished mail"); who(x)
    s.set_defaults(fn=cmd_mail)

    s = sub.add_parser("monitor", help="monitor and courier: once runs one pass, run loops in the foreground, "
                                       "start/stop/status manage the background process. The monitor is started "
                                       "automatically when there is work for it; after `stop` it stays off "
                                       "until `start`")
    s.add_argument("action", choices=["once", "run", "start", "stop", "status"])
    s.add_argument("--auto", action="store_true",
                   help="with run: end when there has been no work for `monitor_idle_seconds`, and end quietly "
                        "when a monitor already runs (how the automatic start runs it)")
    s.set_defaults(fn=cmd_monitor)

    s = sub.add_parser("hr", help="hr: registry, stationing, retirement, adding positions")
    hs = s.add_subparsers(dest="action", metavar="<action>", required=True)
    x = hs.add_parser("list", help="list the registry")
    x.add_argument("--position", metavar="POSITION"); x.add_argument("--json", action="store_true")
    x = hs.add_parser("add-position", help="add a position (written into the position table)")
    x.add_argument("name", metavar="NAME"); x.add_argument("--parent", required=True, metavar="SUPERIOR")
    x.add_argument("--duty", required=True, metavar="DUTIES")
    x.add_argument("--cap", type=int, default=1, metavar="MAX_SESSIONS")
    x.add_argument("--after", default="close", choices=sorted(table_mod.AFTER))
    x.add_argument("--reuse", default="resume", choices=sorted(table_mod.REUSE))
    x.add_argument("--launcher", default="auto", choices=sorted(table_mod.LAUNCHERS))
    x.add_argument("--mode", metavar="PERMISSION_MODE"); x.add_argument("--model", metavar="MODEL")
    x = hs.add_parser("station", help="station a position: its sessions stay open after their tasks end")
    x.add_argument("position", metavar="POSITION")
    x.add_argument("--session", metavar="SESSION_ID", help="station this one session only")
    x.add_argument("--by", metavar="POSITION", help="the position giving the order")
    x = hs.add_parser("unstation", help="withdraw a station order")
    x.add_argument("position", metavar="POSITION"); x.add_argument("--session", metavar="SESSION_ID")
    x = hs.add_parser("retire", help="retire a session")
    x.add_argument("session", metavar="SESSION_ID"); x.add_argument("--reason", default="retired manually")
    x = hs.add_parser("register", help="register a session by hand (hooks normally do this)")
    x.add_argument("session", metavar="SESSION_ID"); x.add_argument("position", metavar="POSITION")
    x.add_argument("--state", default="live", choices=registry.VALID_STATES)
    x.add_argument("--launcher", default="current")
    hs.add_parser("sync", help="check the registry against `claude agents --json`")
    s.set_defaults(fn=cmd_hr)

    s = sub.add_parser("session", help="sessions: spawn, resume, close, and retry after failed starts")
    ss = s.add_subparsers(dest="action", metavar="<action>", required=True)
    x = ss.add_parser("spawn", help="spawn a new session for a position")
    x.add_argument("position", metavar="POSITION"); x.add_argument("--prompt", metavar="PROMPT")
    x.add_argument("--launcher", choices=launchers.NAMES,
                   help="claude-bg: background session; orca-tab: new Orca tab; tmux: new window")
    x = ss.add_parser("resume", help="resume a closed session that is not retired")
    x.add_argument("session", metavar="SESSION_ID"); x.add_argument("--prompt", metavar="PROMPT")
    x = ss.add_parser("close", help="close a session's process (the conversation remains)")
    x.add_argument("session", metavar="SESSION_ID"); x.add_argument("--delay", type=float, default=0.0, metavar="SECONDS")
    x.add_argument("--expect", metavar="CLOSE_ID",
                   help="the close that was scheduled when the session's task ended: stop the session only if it "
                        "is still waiting for this very close, and run a delivery pass afterwards")
    x = ss.add_parser("retry", help="a shortcut: forget a position's failed starts and deliver its waiting "
                                    "mail now, instead of at the courier's next try")
    x.add_argument("position", metavar="POSITION")
    s.set_defaults(fn=cmd_session)

    s = sub.add_parser("assistant", help="assistant: open it as a background session, turn the current "
                                         "session into one, handoff note")
    as_ = s.add_subparsers(dest="action", metavar="<action>", required=True)
    as_.add_parser("status", help="whether the current session is a background session, and which background "
                                  "session holds the assistant position")
    as_.add_parser("background", help="run by the assistant itself: turn this session into a background session "
                                      "when the turn ends, with nobody typing /bg")
    x = as_.add_parser("start", help="open the assistant: find or start its background session, attach to it, "
                                     "and attach again by itself when the position moves to another session")
    x.add_argument("--prompt", metavar="PROMPT", help="first prompt of a session that is started now")
    x.add_argument("--no-attach", action="store_true", help="start or find it only, do not attach")
    x.add_argument("--await", dest="moving", metavar="SESSION_ID",
                   help="internal: wait for the background session that takes the position over from this "
                        "session, which asked to become one, and open that; start none")
    x = as_.add_parser("resume-bg", help="by hand: continue an ended session of the assistant as a background "
                                         "session (it happens by itself when work is pending)")
    x.add_argument("session", metavar="SESSION_ID")
    x = as_.add_parser("handover", help="internal: carry out a handover of the assistant position that a hook "
                                        "planned")
    x.add_argument("session", metavar="SESSION_ID")
    x.add_argument("--expect", required=True, metavar="HANDOVER_ID")
    x.add_argument("--delay", type=float, default=0.0, metavar="SECONDS")
    as_.add_parser("strays", help="internal: stop a continuation of the assistant that was not needed, because "
                                  "the session the user's /bg started holds the position")
    x = as_.add_parser("handoff", help="handoff note: write, show or clear it")
    x.add_argument("op", choices=["write", "show", "clear"]); x.add_argument("--position", metavar="POSITION")
    body(x)
    s.set_defaults(fn=cmd_assistant)

    s = sub.add_parser("issue", help="report a problem in Asterism itself: list, draft, show; only the user "
                                     "can send")
    is_ = s.add_subparsers(dest="action", metavar="<action>", required=True)
    x = is_.add_parser("list", help="problems recorded in this project, and the reports drafted from them")
    x.add_argument("--json", action="store_true")
    x = is_.add_parser("draft", help="build the report text from allowlisted fields; sends nothing")
    x.add_argument("id", nargs="?", metavar="REPORT_ID", help="the most recent unreported problem by default")
    x.add_argument("--component", choices=sorted(issue.COMPONENTS), metavar="COMPONENT",
                   help="report something that was not recorded; one of: %s" % ", ".join(sorted(issue.COMPONENTS)))
    x.add_argument("--symptom", choices=issue.SYMPTOMS, metavar="SYMPTOM",
                   help="what went wrong; one of: %s" % ", ".join(issue.SYMPTOMS))
    x = is_.add_parser("show", help="show the final text of a drafted or filed report")
    x.add_argument("id", nargs="?", metavar="REPORT_ID", help="the most recent draft by default")
    x = is_.add_parser("send", help="for the user, at an interactive terminal: review the final text, type the "
                                    "code shown, and file it with `gh issue create`. Refuses anywhere else")
    x.add_argument("id", nargs="?", metavar="REPORT_ID", help="the most recent unsent report by default")
    x = is_.add_parser("discard", help="forget a report (local only)")
    x.add_argument("id", nargs="?", metavar="REPORT_ID")
    x.add_argument("--all", action="store_true", help="forget every report")
    s.set_defaults(fn=cmd_issue)

    s = sub.add_parser("hook", help="Claude Code hook entry point (called from hooks/hooks.json)")
    s.add_argument("event", choices=sorted(hooks.HANDLERS))
    s.set_defaults(fn=cmd_hook)
    s = sub.add_parser("statusline", help="optional status line helper: records the context usage Claude Code computed")
    s.set_defaults(fn=cmd_statusline)
    s = sub.add_parser("mcp", help="run as an MCP server (stdio)")
    s.set_defaults(fn=cmd_mcp)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return 2
    try:
        return int(args.fn(args) or 0)
    except AsterismError as e:
        sys.stderr.write("asterism: %s\n" % e)
        return 1
    except BrokenPipeError:
        raise                                     # the reader went away (`asterism ... | head`): not a problem
    except Exception as e:                        # a problem in Asterism itself: keep the traceback, record it
        import traceback
        traceback.print_exc()
        rid = getattr(e, "_asterism_recorded", None) or issue.record(
            None, "hook:%s" % args.event if args.cmd == "hook" else "cli:%s" % args.cmd, "unhandled-exception", exc=e)
        if isinstance(rid, str):
            sys.stderr.write("asterism: this is a problem in Asterism itself, recorded as %s. `asterism issue "
                             "draft %s` builds a report from allowlisted fields only; sending it is the user's "
                             "decision.\n" % (rid, rid))
        return 1
