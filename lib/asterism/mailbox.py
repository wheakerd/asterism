"""Mailboxes: one directory per position, one JSON file per piece of mail.

The layout borrows from Maildir: mail is written to tmp and renamed atomically into new; a session that
claims it renames it from new to cur; finished mail is renamed to done. Renames are atomic, so no lock is
needed.

  new   not claimed yet (a value in to.session means the courier has assigned it to a session)
  cur   claimed by a session (claimed_by); a task stays here until it is replied to
  done  finished
"""
from __future__ import annotations

import os
from pathlib import Path

from . import core, table as table_mod
from .core import AsterismError

BOXES = ("tmp", "new", "cur", "done")
TYPES = ("task", "reply", "notice")


def box(root, position: str, name: str) -> Path:
    d = core.state(root) / "mail" / position / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def ensure(root, position: str) -> None:
    for b in BOXES:
        box(root, position, b)


def _write(path: Path, mail: dict) -> None:
    core.write_json(path, mail)


def listing(root, position: str, name: str):
    out = []
    d = box(root, position, name)
    for f in sorted(d.glob("*.json")):
        m = core.read_json(f)
        if m:
            m["_path"] = str(f)
            out.append(m)
    return out


def positions_with_mail(root):
    d = core.state(root) / "mail"
    return sorted(p.name for p in d.iterdir() if p.is_dir()) if d.is_dir() else []


def find(root, mail_id: str):
    """Find mail by id. Returns (mail, box); raises when there is none."""
    for pos in positions_with_mail(root):
        for b in ("new", "cur", "done"):
            f = box(root, pos, b) / (mail_id + ".json")
            if f.exists():
                m = core.read_json(f)
                if m:
                    m["_path"] = str(f)
                    return m, b
    raise AsterismError("No such mail: %s" % mail_id)


def _clean(mail: dict) -> dict:
    return {k: v for k, v in mail.items() if not k.startswith("_")}


def send(root, from_position, from_session, to_position, subject, body, type="task",
         in_reply_to=None, thread=None, affinity=None, force=False) -> dict:
    """Send mail to a position's mailbox. Only direct superiors and subordinates may write to each other;
    hr and replies are exempt."""
    tbl = table_mod.load(root)
    tbl.get(to_position)
    if type not in TYPES:
        raise AsterismError("The mail type must be task, reply or notice")
    if not (force or type == "reply" or core.HR in (to_position, from_position)
            or tbl.related(from_position, to_position)):
        raise AsterismError(
            "%s and %s are not direct superior and subordinate, so they cannot write to each other "
            "(add --force when it is really needed)." % (from_position, to_position))
    if not (subject or "").strip():
        raise AsterismError("Mail needs a subject.")
    mid = core.new_id("m")
    mail = {
        "id": mid, "thread": thread or mid, "type": type,
        "from": {"position": from_position, "session": from_session},
        "to": {"position": to_position, "session": None},
        "affinity": affinity,          # session the sender prefers as recipient (used by replies)
        "subject": subject.strip(), "body": body, "in_reply_to": in_reply_to,
        "created": core.iso(), "state": "new", "claimed_by": None,
        "delivered_at": None, "acked_at": None, "done_at": None, "attempts": 0,
    }
    ensure(root, to_position)
    tmp = box(root, to_position, "tmp") / (mid + ".json")
    _write(tmp, mail)
    os.replace(tmp, box(root, to_position, "new") / (mid + ".json"))
    return mail


def assign(root, mail: dict, session_id) -> dict:
    """The courier assigns mail in new to a session, or clears the assignment."""
    m = _clean(mail)
    m["to"]["session"] = session_id
    _write(Path(mail["_path"]), m)
    m["_path"] = mail["_path"]
    return m


def claim(root, mail: dict, session_id: str):
    """A session claims mail: new -> cur. Returns None when another session got there first."""
    src = Path(mail["_path"])
    pos = mail["to"]["position"]
    dst = box(root, pos, "cur") / src.name
    try:
        os.replace(src, dst)
    except FileNotFoundError:
        return None
    m = _clean(mail)
    m.update(state="delivered", claimed_by=session_id, delivered_at=core.iso(),
             delivered_ts=core.now_ts(), attempts=int(m.get("attempts") or 0) + 1)
    m["to"]["session"] = session_id
    _write(dst, m)
    m["_path"] = str(dst)
    return m


def _finish(root, mail: dict) -> dict:
    src = Path(mail["_path"])
    dst = box(root, mail["to"]["position"], "done") / src.name
    m = _clean(mail)
    m.update(state="done", done_at=core.iso())
    _write(src, m)
    os.replace(src, dst)
    m["_path"] = str(dst)
    return m


def ack(root, mail_id: str, session_id=None) -> dict:
    """Acknowledge receipt. A reply or notice is finished once acknowledged; a task stays in cur until it
    is replied to."""
    mail, b = find(root, mail_id)
    if b == "done":
        return mail
    if b == "new":
        raise AsterismError("This mail has not been delivered to any session yet: %s" % mail_id)
    if session_id and mail.get("claimed_by") not in (None, session_id):
        raise AsterismError("This mail was claimed by session %s, not by the current session."
                            % mail.get("claimed_by"))
    m = _clean(mail)
    m.update(state="acked", acked_at=core.iso())
    _write(Path(mail["_path"]), m)
    m["_path"] = mail["_path"]
    return _finish(root, m) if m["type"] != "task" else m


def requeue(root, mail: dict, clear_assignment=True, refund=False) -> dict:
    """cur -> new: requeue after a failed delivery or an acknowledgement timeout. With refund, the delivery
    is not counted: the session it was claimed for never came to exist, or never came back, so the mail
    was not delivered to anybody, and `max_attempts` is about deliveries."""
    src = Path(mail["_path"])
    dst = box(root, mail["to"]["position"], "new") / src.name
    m = _clean(mail)
    m.update(state="new", claimed_by=None, delivered_at=None, delivered_ts=None)
    if refund:
        m["attempts"] = max(0, int(m.get("attempts") or 0) - 1)
    if clear_assignment:
        m["to"]["session"] = None
    _write(src, m)
    os.replace(src, dst)
    m["_path"] = str(dst)
    return m


def release(root, position: str, session_id: str, tasks=False, refund=False) -> int:
    """Take a position's mail back from a session that is gone: what it claimed and never acknowledged goes
    back into the queue, and what was assigned to it and not claimed loses the assignment. With tasks, the
    tasks it acknowledged and never answered go back too (a session that is never coming back). With
    refund, the delivery of what it never acknowledged is not counted (requeue). Returns how many pieces of
    mail were touched."""
    n = 0
    for m in listing(root, position, "cur"):
        if m.get("claimed_by") != session_id:
            continue
        if m.get("state") == "delivered" or (tasks and m.get("type") == "task"):
            requeue(root, m, refund=refund and m.get("state") == "delivered")
            n += 1
    for m in listing(root, position, "new"):
        if (m.get("to") or {}).get("session") == session_id:
            assign(root, m, None)
            n += 1
    return n


def repoint(root, position: str, old: str, new: str) -> int:
    """Move a position's mail from one session ID to another: what `old` claimed, and what was assigned to
    it. Used when a session gets another ID (its real ID after a background spawn, /clear, a copy)."""
    n = 0
    for name in ("cur", "new"):
        for m in listing(root, position, name):
            to = m.get("to") if isinstance(m.get("to"), dict) else {}
            if old not in (m.get("claimed_by"), to.get("session")):
                continue
            c = _clean(m)
            if c.get("claimed_by") == old:
                c["claimed_by"] = new
            if to.get("session") == old:
                c["to"]["session"] = new
            _write(Path(m["_path"]), c)
            n += 1
    return n


def open_tasks(root, position: str, session_id: str):
    """Tasks a session has claimed and not replied to yet."""
    return [m for m in listing(root, position, "cur")
            if m.get("type") == "task" and m.get("claimed_by") == session_id]


def sent_open(root, position: str, session_id: str):
    """Tasks a session sent that are not answered yet: a session that has one is waiting for a reply."""
    out = []
    for name in positions_with_mail(root):
        for b in ("new", "cur"):
            for m in listing(root, name, b):
                frm = m.get("from") or {}
                if m.get("type") == "task" and frm.get("position") == position and frm.get("session") == session_id:
                    out.append(m)
    return out


def reply(root, mail_id: str, from_position: str, from_session, body: str, subject=None,
          force=False) -> dict:
    """Reply to the superior: the reply goes to the sending position's mailbox, preferably to the session
    that sent the task, and the original task is finished."""
    orig, b = find(root, mail_id)
    if orig.get("type") != "task" and not force:
        raise AsterismError("Only a task needs a reply; this is a %s." % (orig.get("type") or "message"))
    if orig["to"]["position"] != from_position and not force:
        raise AsterismError("This mail was sent to %s; the current position is %s."
                            % (orig["to"]["position"], from_position))
    if b == "done" and not force:
        raise AsterismError("This task has already been replied to: %s" % mail_id)
    src = orig["from"]
    rep = send(root, from_position, from_session, src["position"],
               subject or ("Re: " + orig["subject"]), body, type="reply",
               in_reply_to=orig["id"], thread=orig.get("thread"), affinity=src.get("session"))
    if b == "cur":
        _finish(root, orig)
    elif b == "new":
        claimed = claim(root, orig, from_session or "-")
        if claimed:
            _finish(root, claimed)
    return rep


# Said wherever a session reads how mail works: the position brief, the end of every task, and what
# `asterism mail send` prints. A session that waits for a reply inside a command does not get it sooner:
# mail reaches a session at the end of its turn, or between two tool calls (docs/design.md 3.3).
AFTER_SENDING = ("After sending mail to another position, end the turn: the reply is delivered into this session "
                 "by itself and wakes it. A command that waits or polls for it (a loop, `sleep`, a background "
                 "watcher) does not bring it sooner and is refused.")


def render(mail: dict) -> str:
    """Render mail as text for the model. Statements, not commands."""
    frm, to = mail["from"], mail["to"]
    head = "[Asterism mail] id %s | %s | %s -> %s" % (
        mail["id"], mail["type"], frm.get("position"), to.get("position"))
    lines = [head, "Subject: %s" % mail["subject"]]
    if mail.get("in_reply_to"):
        lines.append("In reply to: %s" % mail["in_reply_to"])
    lines += ["", mail.get("body") or "", ""]
    if mail["type"] == "task":
        lines.append("This is a task. Acknowledge it with `asterism mail ack %s`. When the work is done, or "
                     "cannot be done, reply to the superior with `asterism mail reply %s --body \"<text>\"`; the "
                     "reply ends the task. The text goes into the command itself, so no file has to be written "
                     "first (`--body-file <file>` reads a longer one). %s" % (mail["id"], mail["id"], AFTER_SENDING))
    else:
        lines.append("Acknowledge it with `asterism mail ack %s`." % mail["id"])
    return "\n".join(lines)
