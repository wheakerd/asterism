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

Measured on 2026-12-31 with real sessions, for the assistant (docs/design.md 9.3):

  - `claude attach <short id>` returns 0 however it ends: the user left it, or the session was stopped
    from outside, and then it prints `Session <id> has exited — run `claude attach <id>` to resume it.`
    Attaching to a stopped session restarts it under its ID.
  - `claude --resume <session id> "<prompt>"`, without `--bg` and in a terminal, sends the prompt to a
    running background session and attaches: `Sent your prompt to the background session (<short id>);
    opening it…`. It returns 0 as well.
  - `claude --bg --resume <id> --fork-session` with flags starts a copy of a session that still runs,
    without the `note:` line.
  - `claude --bg --resume <id>` with flags, for a session the user had opened and whose process has gone,
    continues that session in place: the same ID, now a background session, with the flags applied. (For a
    session that already is a background session, flags start a copy, as above.)
  - Declining the trust dialog makes `claude --bg` print `Claude Code didn't start because this folder
    isn't trusted.` and exit with 1.
  - `orca terminal show --terminal <handle> --json` answers with the terminal's `handle`, `connected`,
    `orphaned` and `agentIdentity`, and with an error for a handle Orca does not have (the wording of that
    error is not measured).

Measured on 2026-12-31 with real sessions (docs/design.md 9.4):

  - `claude --bg --resume <id>` for a conversation Claude Code does not have exits 0 and says that it
    started a copy. The copy never gets a process, and `claude agents --json --all` lists it with `state:
    failed` (the stub's job fails at once; the real one took about 11 seconds). Resuming that failed job
    again exits 0 as well, and it stays failed.
  - `orca terminal create --worktree path:<folder>` works only for a folder that is itself a workspace Orca
    knows, and answers `selector_not_found` for a subfolder of one. `orca worktree current --json` names
    the workspace that contains the current directory (`result.worktree.path`), and answers
    `selector_not_found` when none does.

Measured on 2026-12-31 with real sessions (docs/design.md 9.5):

  - A session that `claude --bg` starts or continues runs the plugin's hooks itself: `SessionStart` first,
    and then `UserPromptSubmit` for the prompt it was started with, as for a prompt a user types. A hook
    that answers `decision: "block"` there keeps the session from taking that prompt. With STUB_HOOKS=1 the
    stub does the same for the session it starts or continues, before it returns (the real one does it a
    moment after): it runs the `SessionStart` and `UserPromptSubmit` commands of the `hooks/hooks.json`
    in the session's `--plugin-dir`, in the environment the session's `--settings` file gives, and keeps
    what the prompt's hook answered in the session's row (`blocked`). Hooks with `asyncRewake` are left
    out: they wait for mail. Without the switch the tests send the hooks themselves, at the moment they
    choose; the row keeps the prompt for that (`prompt`).

  - A background session whose process was killed is still listed by `claude agents --json`, without `pid`,
    and Claude Code starts it again by itself about eleven seconds later. `claude --bg --resume <id>`
    without flags inside those seconds exits 0 and starts a copy, which has none of the session's saved
    options (its own are `--model` alone): no plugin, no settings file. After `claude stop <short id>`,
    which only says `stopped` for a session without a process, the same command continues the session
    under its ID. The stub keeps such a session as `crashed` until it is stopped or resumed (the tests
    set that; the stub starts nothing by itself).

Documented, not measured (code.claude.com/docs, read on 2026-12-30):

  - `claude --bg` started from a terminal in a workspace that was never trusted shows the trust dialog and
    starts the session once the user accepts [agent-view]. Only declining was tried. The stub takes the
    dialog as shown when STUB_TERMINAL is set, which the tests set where the command gets the terminal.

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
  STUB_ORCA_UNKNOWN_WORKSPACE=1  Orca knows no workspace: `orca terminal create` and `orca worktree current`
                                 fail with selector_not_found
  STUB_ORCA_WORKSPACES     the folders Orca knows as workspaces, separated like PATH. `orca terminal create
                           --worktree path:<folder>` works for exactly these, and `orca worktree current` names
                           the one that contains the current directory. Unset: every folder is one
  STUB_ORCA_NOT_RUNNING=1        `orca terminal create` fails with runtime_unavailable
  STUB_STOP_RC             exit code of `claude stop` when it is not 0: the session keeps running
  STUB_RESUME_RC           exit code of `claude --bg --resume` when it is not 0: the command itself fails
  STUB_GONE_LINGERS=1      the copy started for a conversation that is gone is listed as `working`, without a
                           process, until the test marks it failed in $STUB_STATE (the real one took 11 seconds)
  STUB_TERMINAL=1          the command was given a terminal: an untrusted workspace shows the trust dialog
  STUB_TRUST_DIALOG        `accept` or `decline` (the default): what the user answers in that dialog
  STUB_ATTACH              a JSON file with a list of what happens during the next `claude attach` calls,
                           one entry each: `stop` (the session is stopped from outside), anything else or
                           nothing (the user leaves). The first entry is used and removed
  STUB_ORCA_TERMINALS      a JSON file: terminal handle -> the fields `orca terminal show` reports for it
  STUB_ORCA_SEND_RC, STUB_GH_RC  exit codes of `orca orchestration send` and of `gh`
  STUB_HOOKS=1             `claude --bg` runs the hooks of the session it starts or continues (above). Only
                           where the caller holds no lock that a hook takes: the real hooks run after the
                           command has returned
"""
import json
import os
import subprocess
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


def first_prompt():
    """The prompt a `claude` command line ends with, or None: what is neither a flag nor a flag's value."""
    rest, skip = [], False
    for a in argv:
        if skip:
            skip = False
        elif a in FLAGS + ("--resume",):
            skip = True
        elif not a.startswith("--"):
            rest.append(a)
    return rest[-1] if rest else None


def keep(row):
    """Remember what a session was started with: the values of the options it keeps, and its prompt."""
    for f in SAVED:
        if f in argv:
            row.setdefault("saved", {})[f] = value(f)
    row["prompt"] = first_prompt()
    return row


def run_hooks(row, source):
    """What Claude Code does for a session it starts or continues (measured): its SessionStart hooks, then
    UserPromptSubmit for the prompt it was started with. Returns the reason when that prompt was refused."""
    if os.environ.get("STUB_HOOKS") != "1":
        return None
    saved = row.get("saved") or {}
    plugin = saved.get("--plugin-dir")
    try:
        with open(os.path.join(plugin, "hooks", "hooks.json"), encoding="utf-8") as f:
            hooks = json.load(f)["hooks"]
    except (OSError, TypeError, ValueError, KeyError):
        return None
    env = dict(os.environ)
    try:
        with open(saved.get("--settings"), encoding="utf-8") as f:
            env.update(json.load(f).get("env") or {})
    except (OSError, TypeError, ValueError):
        pass
    jobs = os.environ.get("ASTERISM_CLAUDE_JOBS") or "/home/someone/.claude/jobs"
    env.update(CLAUDE_CODE_SESSION_ID=row["sessionId"], CLAUDE_JOB_DIR=os.path.join(jobs, row["id"]),
               CLAUDE_PLUGIN_ROOT=plugin, CLAUDE_PID=str(row.get("pid") or os.getppid()))
    env.pop("STUB_HOOKS", None)                  # what a hook starts is not this session
    blocked = None
    events = [("SessionStart", {"source": source})]
    if row.get("prompt"):
        events.append(("UserPromptSubmit", {"prompt": row["prompt"]}))
    for event, more in events:
        data = dict({"session_id": row["sessionId"], "cwd": row.get("cwd") or os.getcwd(),
                     "hook_event_name": event}, **more)
        for group in hooks.get(event) or []:
            for h in group.get("hooks") or []:
                if h.get("asyncRewake"):
                    continue
                cmd = [x.replace("${CLAUDE_PLUGIN_ROOT}", plugin) for x in [h["command"]] + (h.get("args") or [])]
                r = subprocess.run(cmd, input=json.dumps(data), capture_output=True, text=True, env=env,
                                   timeout=60)
                try:
                    out = json.loads(r.stdout) if r.stdout.strip() else {}
                except ValueError:
                    out = {}
                if event == "UserPromptSubmit" and out.get("decision") == "block":
                    blocked = out.get("reason") or "blocked"
    return blocked


def started(rows, row, source):
    """A session was started or continued: save it, run its hooks, and keep what became of its prompt."""
    save_state(rows)
    blocked = run_hooks(row, source)
    if blocked is not None:
        rows = load_state()
        for r in rows:
            if r["sessionId"] == row["sessionId"]:
                r["blocked"] = blocked
        save_state(rows)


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
        rc = int(os.environ.get("STUB_RESUME_RC", "0"))
        if rc:
            sys.stderr.write("stub: resume failed\n")
            return rc
        target = value("--resume")
        old = next((r for r in rows if target in (r["sessionId"], r["id"])), None)
        if old is None:
            # No such conversation: exit 0 all the same, and a copy that fails as a job (measured; the
            # wording of the note is the one for a copy, the job's own detail names the missing source)
            copy = new_session(rows, None, [])
            copy.update(pid=None, status=None)
            if os.environ.get("STUB_GONE_LINGERS") != "1":
                copy.update(running=False, state="failed", detail="source session %s not found" % target)
            print("note: started a copy as %s." % copy["id"])
            backgrounded(copy, with_name=False)
            save_state(rows)
            return 0
        if old.get("state") == "failed":         # a failed job resumed: accepted, and it stays failed
            backgrounded(old)
            return 0
        if "--fork-session" in argv:             # a copy on purpose: no note
            copy = keep(new_session(rows, value("--name") or old.get("name"), [f for f in SAVED if f in argv],
                                    derived_from=old["sessionId"]))
            backgrounded(copy)
            started(rows, copy, "fork")
        elif old.get("kind") == "interactive" and not old.get("running"):
            # a session the user had opened, its process gone: continued in place, with the flags
            old.update(kind="background", id=old["sessionId"][:8], running=True, state="working", status="busy",
                       pid=os.getppid(), options=[f for f in SAVED if f in argv], name=value("--name") or old.get("name"))
            backgrounded(keep(old))
            started(rows, old, "resume")
        elif given:
            copy = keep(new_session(rows, old.get("name"), [f for f in SAVED if f in argv],
                                    derived_from=old["sessionId"]))
            print("note: background session %s keeps its own saved options, so the flags you passed started a copy "
                  "as %s. Without flags, the same command continues %s itself." % (old["id"], copy["id"], old["id"]))
            backgrounded(copy, with_name=False)
            started(rows, copy, "resume")
        elif old.get("crashed"):                 # killed, and not stopped: Claude Code counts it as running
            copy = new_session(rows, None, ["--model"], derived_from=old["sessionId"])
            copy["prompt"] = first_prompt()
            print("note: session %s is already running, so this started a copy as %s." % (old["id"], copy["id"]))
            backgrounded(copy, with_name=False)
            started(rows, copy, "resume")
        elif old.get("running"):                 # the wording of this note is not measured
            copy = new_session(rows, old.get("name"), old.get("options") or [], derived_from=old["sessionId"])
            copy.update(saved=dict(old.get("saved") or {}), prompt=first_prompt())
            print("note: session %s is already running, so this started a copy as %s." % (old["id"], copy["id"]))
            backgrounded(copy, with_name=False)
            started(rows, copy, "resume")
        else:
            old.update(running=True, state="working", status="busy", pid=os.getppid(), prompt=first_prompt())
            print("note: woke session %s with its saved options (%s)." % (old["id"], ", ".join(old.get("options") or [])))
            backgrounded(old)
            started(rows, old, "resume")
        return 0
    if os.environ.get("STUB_CLAUDE_UNTRUSTED") == "1":
        if os.environ.get("STUB_TERMINAL") != "1":
            sys.stderr.write("Workspace not trusted. Run `claude` in %s once and accept the trust prompt, then "
                             "retry.\n" % os.getcwd())
            return 1
        if os.environ.get("STUB_TRUST_DIALOG") != "accept":
            print("Claude Code didn't start because this folder isn't trusted.\nRun claude again and choose Yes, "
                  "or run it in another folder.")
            return 1
    rc = int(os.environ.get("STUB_CLAUDE_RC", "0"))
    if rc:
        sys.stderr.write("stub: launch failed\n")
        return rc
    if "--session-id" in argv:
        sys.stderr.write("warning: --bg manages the session id; ignoring --session-id (use --resume <id> to continue "
                         "an existing session)\n")
    row = keep(new_session(rows, value("--name"), [f for f in SAVED if f in argv]))
    backgrounded(row)
    started(rows, row, "startup")
    return 0


def claude_agents():
    rows = [] if os.environ.get("STUB_AGENTS_LAG") == "1" else load_state()
    if "--all" not in argv:
        rows = [r for r in rows if r.get("running") or r.get("crashed")]
    listed = [{k: v for k, v in r.items() if k not in ("running", "options", "derivedFrom", "saved", "prompt",
                                                       "blocked", "crashed")} for r in rows]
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
    row.update(running=False, state="stopped", status=None, pid=None, crashed=False)
    save_state(rows)
    return 0


def claude_attach():
    """`claude attach <short id>`: restarts a stopped session, then something ends it (STUB_ATTACH)."""
    rows = load_state()
    row = next((r for r in rows if argv[1:2] == [r["id"]]), None)
    if row is None:                              # the wording of this error is not measured
        sys.stderr.write("No background session with that id.\n")
        return 1
    if not row.get("running"):
        row.update(running=True, state="done", status="idle", pid=os.getppid())
    script = os.environ.get("STUB_ATTACH")
    events = []
    if script and os.path.exists(script):
        with open(script, encoding="utf-8") as f:
            events = json.load(f)
    event = events.pop(0) if events else "leave"
    if script and os.path.exists(script):
        with open(script, "w", encoding="utf-8") as f:
            json.dump(events, f)
    if event == "stop":
        row.update(running=False, state="stopped", status=None, pid=None)
        print("Session %s has exited \u2014 run `claude attach %s` to resume it." % (row["id"], row["id"]))
    save_state(rows)
    return 0


def claude_send():
    """`claude --resume <session id> "<prompt>"` in a terminal: the prompt goes to the running background
    session, and the terminal attaches to it."""
    target = value("--resume")
    row = next((r for r in load_state() if target in (r["sessionId"], r["id"])), None)
    if row is None or not row.get("running") or row.get("kind") != "background":
        sys.stderr.write("stub: no running background session %s\n" % target)
        return 1
    print("Sent your prompt to the background session (%s); opening it\u2026" % row["id"])
    return 0


def orca_show():
    path, handle = os.environ.get("STUB_ORCA_TERMINALS"), value("--terminal")
    known = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            known = json.load(f)
    if handle not in known:                      # the wording of this error is not measured
        print(json.dumps({"id": "stub", "ok": False, "error": {"code": "terminal_not_found"}}))
        return 1
    term = {"handle": handle, "connected": True, "orphaned": False, "writable": True, "agentIdentity": "claude"}
    term.update(known[handle])
    print(json.dumps({"id": "stub", "ok": True, "result": {"terminal": term}}))
    return 0


rc = 0
if tool == "claude":
    if argv[:1] == ["--version"]:
        print(os.environ.get("STUB_CLAUDE_VERSION", "9.8.7 (Claude Code)"))
    elif argv[:1] == ["agents"]:
        rc = claude_agents()
    elif argv[:1] == ["stop"]:
        rc = claude_stop()
    elif argv[:1] == ["attach"]:
        rc = claude_attach()
    elif "--bg" in argv:
        rc = claude_bg()
    elif "--resume" in argv:
        rc = claude_send()
elif tool == "orca":
    known = None                                 # the folders Orca knows as workspaces; None: every folder
    if os.environ.get("STUB_ORCA_UNKNOWN_WORKSPACE") == "1":
        known = []
    elif os.environ.get("STUB_ORCA_WORKSPACES") is not None:
        known = [os.path.realpath(x) for x in os.environ["STUB_ORCA_WORKSPACES"].split(os.pathsep) if x]
    if argv[:2] == ["worktree", "current"]:
        here = os.path.realpath(os.getcwd())
        inside = [w for w in ([here] if known is None else known) if here == w or here.startswith(w + os.sep)]
        if os.environ.get("STUB_ORCA_NOT_RUNNING") == "1":
            print(json.dumps({"id": "stub", "ok": False, "error": {
                "code": "runtime_unavailable", "message": "Orca isn't running."}}))
            rc = 1
        elif inside:
            path = max(inside, key=len)
            print(json.dumps({"id": "stub", "ok": True, "result": {"worktree": {"id": "repo::" + path, "path": path}}}))
        else:
            print(json.dumps({"id": "local", "ok": False, "error": {
                "code": "selector_not_found",
                "message": "No Orca workspace contains the current directory: %s" % os.getcwd()}}))
            rc = 1
    elif argv[:2] == ["terminal", "create"]:
        selector = value("--worktree") or ""
        if os.environ.get("STUB_ORCA_NOT_RUNNING") == "1":
            print(json.dumps({"id": "stub", "ok": False, "error": {
                "code": "runtime_unavailable", "message": "Orca isn't running."}, "_meta": {"runtimeId": None}},
                indent=2))
            rc = 1
        elif known is not None and os.path.realpath(selector[len("path:"):]) not in known:
            print(json.dumps({"id": "stub", "ok": False, "error": {
                "code": "selector_not_found", "message": "selector_not_found",
                "data": {"selector": value("--worktree")}}, "_meta": {"runtimeId": None}}, indent=2))
            rc = 1
        else:
            n = sum(1 for _ in open(log, encoding="utf-8")) if log else 0
            print(json.dumps({"result": {"terminal": {"handle": "term_stub_%d" % n}}}))
    elif argv[:2] == ["orchestration", "send"]:
        rc = int(os.environ.get("STUB_ORCA_SEND_RC", "0"))
    elif argv[:2] == ["terminal", "show"]:
        rc = orca_show()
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
