#!/usr/bin/env python3
"""Stand-in for claude, orca, tmux and gh. Dispatches on the name it was called by, logs every call to
$STUB_LOG and starts no real process. It never reaches the network.

The `claude` stub behaves the way Claude Code 2.1.352 was measured to (docs/design.md, section 9):

  - `claude --bg` ignores `--session-id`, says so, assigns the session ID itself and prints
    `backgrounded · <short id> · <name>`. It refuses a workspace that was never trusted.
  - `claude --bg --resume <id>` without flags continues that session with its saved options. With any flag
    it starts a copy under a new ID and says so. It also starts a copy when the session is still running
    (the `--help` text says so; the wording of that note is not measured).
  - `claude agents --json` lists the sessions with `sessionId`, the short `id`, `name`, `kind`, `pid`,
    `state` and `status`. The short ID is usually the start of the session ID, and not always.
  - `claude stop <short id>` stops a session.

Documented, not measured (code.claude.com/docs, read on 2026-12-30):

  - A row of `claude agents --json` has `pid` and `status` only while the session's process is alive, and
    `waitingFor` when `status` is `waiting`: `permission prompt`, `input needed`, `sandbox request`,
    `worker request` or `dialog open` [agent-view, "List sessions as JSON"]. The stub lists a stopped
    session without `pid`; the tests plant rows with `waitingFor` through STUB_AGENTS.

Read in the files of the installed Orca CLI (1.4.326), not measured and not documented:

  - with the Orca application not running, the CLI answers with the error code `runtime_unavailable`
    ("Orca isn't running.").

The sessions live in the JSON file $STUB_STATE. Switches, all environment variables:

  STUB_CLAUDE_VERSION      what `claude --version` prints
  STUB_CLAUDE_RC           exit code of `claude --bg` (a failure other than the ones below)
  STUB_CLAUDE_UNTRUSTED=1  `claude --bg` refuses: the workspace was never trusted
  STUB_SHORT_DIFFERS=1     the short ID of a new session is not the start of its session ID
  STUB_AGENTS_LAG=1        `claude agents --json` does not list the sessions of $STUB_STATE (not listed yet)
  STUB_AGENTS              a JSON file with more rows for `claude agents --json`
  STUB_ORCA_UNKNOWN_WORKSPACE=1  `orca terminal create` fails with selector_not_found
  STUB_ORCA_NOT_RUNNING=1        `orca terminal create` fails with runtime_unavailable
  STUB_STOP_RC             exit code of `claude stop` when it is not 0: the session keeps running
  STUB_ORCA_SEND_RC, STUB_GH_RC  exit codes of `orca orchestration send` and of `gh`
"""
import json
import os
import sys
import uuid

tool = os.path.basename(sys.argv[0])
argv = sys.argv[1:]
log = os.environ.get("STUB_LOG")
entry = {"tool": tool, "argv": argv, "cwd": os.getcwd()}
if tool == "gh":                                 # also log what gh was handed: the body and the switches
    entry["stdin"] = sys.stdin.read() if "-" in argv else ""
    entry["env"] = {k: os.environ.get(k) for k in ("GH_PROMPT_DISABLED", "GH_NO_UPDATE_NOTIFIER", "GH_REPO")}
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

SAVED = ("--plugin-dir", "--settings", "--model", "--permission-mode", "--mcp-config")   # options a session keeps
FLAGS = SAVED + ("--name", "--session-id")       # every flag that takes a value, next to --resume


def value(flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def load_state():
    path = os.environ.get("STUB_STATE")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, TypeError, ValueError):
        return []


def save_state(rows):
    path = os.environ.get("STUB_STATE")
    if path:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1)


def new_session(rows, name, options, derived_from=None):
    sid = str(uuid.uuid4())
    short = uuid.uuid4().hex[:8] if os.environ.get("STUB_SHORT_DIFFERS") == "1" else sid[:8]
    row = {"id": short, "sessionId": sid, "name": name, "kind": "background", "cwd": os.getcwd(),
           "pid": os.getppid(), "state": "working", "status": "busy", "running": True, "options": options}
    if derived_from:
        row["derivedFrom"] = derived_from
    rows.append(row)
    return row


def backgrounded(row, with_name=True):
    print("backgrounded \u00b7 %s%s" % (row["id"], " \u00b7 %s" % row["name"] if with_name and row.get("name") else ""))
    for sub, what in (("agents", "list sessions"), ("attach %s" % row["id"], "open in this terminal"),
                      ("logs %s" % row["id"], "show recent output"), ("stop %s" % row["id"], "stop this session")):
        print("  claude %-18s %s" % (sub, what))


def claude_bg():
    rows = load_state()
    given = [f for f in FLAGS if f in argv]
    if "--resume" in argv:
        target = value("--resume")
        old = next((r for r in rows if target in (r["sessionId"], r["id"])), None)
        if old is None:                          # the wording of this error is not measured
            sys.stderr.write("No conversation found with session ID: %s\n" % target)
            return 1
        if given:
            copy = new_session(rows, old.get("name"), [f for f in SAVED if f in argv], derived_from=old["sessionId"])
            print("note: background session %s keeps its own saved options, so the flags you passed started a copy "
                  "as %s. Without flags, the same command continues %s itself." % (old["id"], copy["id"], old["id"]))
            backgrounded(copy, with_name=False)
        elif old.get("running"):                 # the wording of this note is not measured
            copy = new_session(rows, old.get("name"), old.get("options") or [], derived_from=old["sessionId"])
            print("note: session %s is already running, so this started a copy as %s." % (old["id"], copy["id"]))
            backgrounded(copy, with_name=False)
        else:
            old.update(running=True, state="working", status="busy", pid=os.getppid())
            print("note: woke session %s with its saved options (%s)." % (old["id"], ", ".join(old.get("options") or [])))
            backgrounded(old)
        save_state(rows)
        return 0
    if os.environ.get("STUB_CLAUDE_UNTRUSTED") == "1":
        sys.stderr.write("Workspace not trusted. Run `claude` in %s once and accept the trust prompt, then retry.\n"
                         % os.getcwd())
        return 1
    rc = int(os.environ.get("STUB_CLAUDE_RC", "0"))
    if rc:
        sys.stderr.write("stub: launch failed\n")
        return rc
    if "--session-id" in argv:
        sys.stderr.write("warning: --bg manages the session id; ignoring --session-id (use --resume <id> to continue "
                         "an existing session)\n")
    backgrounded(new_session(rows, value("--name"), [f for f in SAVED if f in argv]))
    save_state(rows)
    return 0


def claude_agents():
    rows = [] if os.environ.get("STUB_AGENTS_LAG") == "1" else load_state()
    if "--all" not in argv:
        rows = [r for r in rows if r.get("running")]
    listed = [{k: v for k, v in r.items() if k not in ("running", "options", "derivedFrom")} for r in rows]
    extra = os.environ.get("STUB_AGENTS")
    if extra and os.path.exists(extra):
        with open(extra, encoding="utf-8") as f:
            listed += json.load(f)
    print(json.dumps(listed))
    return 0


def claude_stop():
    rc = int(os.environ.get("STUB_STOP_RC", "0"))
    if rc:
        sys.stderr.write("stub: stop failed\n")
        return rc
    rows = load_state()
    row = next((r for r in rows if argv[1:2] == [r["id"]]), None)
    if row is None:
        if os.environ.get("STUB_STATE"):         # the wording of this error is not measured
            sys.stderr.write("No background session with that id.\n")
            return 1
        return 0
    row.update(running=False, state="stopped", status=None, pid=None)
    save_state(rows)
    return 0


rc = 0
if tool == "claude":
    if argv[:1] == ["--version"]:
        print(os.environ.get("STUB_CLAUDE_VERSION", "9.8.7 (Claude Code)"))
    elif argv[:1] == ["agents"]:
        rc = claude_agents()
    elif argv[:1] == ["stop"]:
        rc = claude_stop()
    elif "--bg" in argv:
        rc = claude_bg()
elif tool == "orca":
    if argv[:2] == ["terminal", "create"]:
        if os.environ.get("STUB_ORCA_NOT_RUNNING") == "1":
            print(json.dumps({"id": "stub", "ok": False, "error": {
                "code": "runtime_unavailable", "message": "Orca isn't running."}, "_meta": {"runtimeId": None}},
                indent=2))
            rc = 1
        elif os.environ.get("STUB_ORCA_UNKNOWN_WORKSPACE") == "1":
            print(json.dumps({"id": "stub", "ok": False, "error": {
                "code": "selector_not_found", "message": "selector_not_found",
                "data": {"selector": value("--worktree")}}, "_meta": {"runtimeId": None}}, indent=2))
            rc = 1
        else:
            n = sum(1 for _ in open(log, encoding="utf-8")) if log else 0
            print(json.dumps({"result": {"terminal": {"handle": "term_stub_%d" % n}}}))
    elif argv[:2] == ["orchestration", "send"]:
        rc = int(os.environ.get("STUB_ORCA_SEND_RC", "0"))
elif tool == "tmux":
    if argv[:1] == ["new-window"]:
        print("@7")
    elif argv[:1] == ["new-session"]:
        print(value("-s") or "asterism-stub")
elif tool == "gh":
    rc = int(os.environ.get("STUB_GH_RC", "0"))
    if rc:
        sys.stderr.write("stub: gh failed\n")
    elif argv[:2] == ["issue", "create"]:
        print("https://%s/issues/42" % value("--repo"))
sys.exit(rc)
