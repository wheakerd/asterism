#!/usr/bin/env python3
"""Stand-in for claude, orca and tmux. Dispatches on the name it was called by, logs every call to
$STUB_LOG and starts no real process."""
import json
import os
import sys

tool = os.path.basename(sys.argv[0])
argv = sys.argv[1:]
log = os.environ.get("STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"tool": tool, "argv": argv, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")


def value(flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


rc = 0
if tool == "claude":
    if argv[:1] == ["agents"]:
        path = os.environ.get("STUB_AGENTS")
        print(open(path, encoding="utf-8").read() if path and os.path.exists(path) else "[]")
    elif "--bg" in argv:
        rc = int(os.environ.get("STUB_CLAUDE_RC", "0"))
        sid = value("--session-id") or value("--resume") or "00000000"
        if rc == 0:
            print("backgrounded \u00b7 %s" % sid.replace("-", "")[:8])
        else:
            sys.stderr.write("stub: launch failed\n")
elif tool == "orca":
    if argv[:2] == ["terminal", "create"]:
        n = sum(1 for _ in open(log, encoding="utf-8")) if log else 0
        print(json.dumps({"result": {"terminal": {"handle": "term_stub_%d" % n}}}))
    elif argv[:2] == ["orchestration", "send"]:
        rc = int(os.environ.get("STUB_ORCA_SEND_RC", "0"))
elif tool == "tmux":
    if argv[:1] == ["new-window"]:
        print("@7")
    elif argv[:1] == ["new-session"]:
        print(value("-s") or "asterism-stub")
sys.exit(rc)
