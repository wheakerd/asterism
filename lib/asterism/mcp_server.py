"""Optional MCP server (stdio, JSON-RPC 2.0, one message per line). A thin wrapper over the command line,
standard library only.

It implements initialize, ping, tools/list and tools/call only. Identity comes from the environment:
ASTERISM_POSITION (required, unless a call passes `as`), and for the session ASTERISM_SPAWN, the spawn
token of a session scripts spawned, or CLAUDE_CODE_SESSION_ID.
Note: the session ID an MCP subprocess sees is the one from startup and does not change after /clear, so
the registry is asked which session holds that place now. The command line does not have this problem.
"""
from __future__ import annotations

import json
import os
import sys

from . import core, courier, hr, issue, mailbox, registry, table as table_mod

PROTOCOL = "2025-06-18"


def _s(desc, **props):
    required = [k for k, v in props.items() if v.pop("required", False)]
    return {"type": "object", "properties": props, "required": required, "description": desc}


def _str(desc, required=False):
    return {"type": "string", "description": desc, "required": required}


TOOLS = {
    "mail_send": ("Send mail to a position's mailbox (direct superior, direct subordinate or hr only)", _s(
        "send", to=_str("receiving position", True), subject=_str("subject", True), body=_str("body", True),
        type=_str("task or notice; task by default"))),
    "mail_reply": ("Reply to the superior: answer the sending position and finish the original task", _s(
        "reply", id=_str("id of the task being replied to", True), body=_str("body", True))),
    "mail_ack": ("Acknowledge a piece of mail", _s("ack", id=_str("mail id", True))),
    "mail_show": ("Show the full text of a piece of mail", _s("show", id=_str("mail id", True))),
    "mail_open": ("Tasks the current session has claimed and not replied to yet", _s("open tasks")),
    "mail_inbox": ("Unfinished mail in a position's mailbox", _s(
        "inbox", position=_str("position; the current one by default"))),
    "positions": ("The position table: every position with its superior and duties", _s("positions")),
    "registry_list": ("The registry: the sessions of each position and their state", _s(
        "registry", position=_str("only this position"))),
    "station": ("Station a position, so that its sessions stay open after their tasks end", _s(
        "station", position=_str("position", True))),
    "issue_list": ("Problems Asterism recorded in itself in this project, and the reports drafted from them",
                   _s("issue list")),
    "issue_draft": ("Draft a report about a problem in Asterism itself, from allowlisted fields only, and return "
                    "its complete text. Nothing is sent: only the user can send, from their own terminal", _s(
                        "issue draft", id=_str("report id from issue_list; the most recent unreported problem by "
                                               "default"),
                        component=_str("for a problem that was not recorded: one of %s" % ", ".join(sorted(issue.COMPONENTS))),
                        symptom=_str("for a problem that was not recorded: one of %s" % ", ".join(issue.SYMPTOMS)))),
}


def _me(root, args):
    # This process keeps the environment it was started with: after /clear its CLAUDE_CODE_SESSION_ID is the
    # old one, so the spawn token and the succession chain decide which session is current.
    sid, rec = registry.caller(root, follow=True)
    position = args.get("as") or (rec or {}).get("position") or os.environ.get("ASTERISM_POSITION")
    if not position:
        raise core.AsterismError("Cannot tell the current position: set ASTERISM_POSITION.")
    return position, sid


def call(name: str, args: dict) -> str:
    root = core.require_root()
    if name == "issue_list":                     # the issue tools need no position; there is none that sends
        return json.dumps(issue.reports(root), ensure_ascii=False)
    if name == "issue_draft":
        return issue.review(root, *issue.draft(root, args.get("id"), args.get("component"), args.get("symptom")))
    position, sid = _me(root, args)
    if name == "mail_send":
        m = mailbox.send(root, position, sid, args["to"], args["subject"], args["body"], type=args.get("type") or "task")
        courier.route_all(root)
        return "Sent %s -> %s" % (m["id"], args["to"])
    if name == "mail_reply":
        r = mailbox.reply(root, args["id"], position, sid, args["body"])
        courier.route_all(root)
        return "Replied with %s; the original task is finished." % r["id"]
    if name == "mail_ack":
        mailbox.ack(root, args["id"], sid)
        return "Acknowledged %s" % args["id"]
    if name == "mail_show":
        mail, box = mailbox.find(root, args["id"])
        return "[%s] %s" % (box, mailbox.render(mail))
    if name == "mail_open":
        return json.dumps([{"id": m["id"], "subject": m["subject"], "from": m["from"]["position"]}
                           for m in mailbox.open_tasks(root, position, sid or "")], ensure_ascii=False)
    if name == "mail_inbox":
        pos = args.get("position") or position
        return json.dumps([{"box": b, "id": m["id"], "type": m["type"], "subject": m["subject"],
                            "from": m["from"]["position"]}
                           for b in ("new", "cur") for m in mailbox.listing(root, pos, b)], ensure_ascii=False)
    if name == "positions":
        return json.dumps([p.to_dict() for p in table_mod.load(root).positions.values()], ensure_ascii=False)
    if name == "registry_list":
        return json.dumps([{k: s.get(k) for k in ("id", "position", "state", "activity", "ctx_pct", "retiring")}
                           for s in registry.sessions(root, position=args.get("position"))], ensure_ascii=False)
    if name == "station":
        hr.station(root, args["position"], by=position)
        return "Stationed: %s" % args["position"]
    raise core.AsterismError("No such tool: %s" % name)


def handle(req: dict):
    """Handle one JSON-RPC message. A notification (no id) returns None."""
    method, rid = req.get("method"), req.get("id")
    if rid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": (req.get("params") or {}).get("protocolVersion") or PROTOCOL,
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "asterism", "version": core.VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s) in TOOLS.items()]}
    elif method == "tools/call":
        params = req.get("params") or {}
        try:
            text, is_error = call(params.get("name"), params.get("arguments") or {}), False
        except (core.AsterismError, KeyError) as e:
            text, is_error = "Failed: %s" % e, True
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found: %s" % method}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(stdin=None, stdout=None) -> int:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = handle(req)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0
