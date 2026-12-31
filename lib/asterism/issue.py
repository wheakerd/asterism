"""Quick Issue: report a problem in Asterism itself to Asterism's own repository.

The reasoning is in docs/design.md, section 11. Three rules shape this module:

  1. A report is built from an allowlist of fields. Capture keeps the component, the kind of problem, the
     exception type, an errno name, an exit code, and file, line and function of each frame. Exception
     messages are never captured, and neither are mail, task text, paths, names or environment values.
     Every stored value is checked against the allowlist again when a report is rendered, so a record
     edited on disk cannot carry other text into a report.
  2. A redaction pass then runs over the whole rendered text, as a second layer.
  3. Recording, listing, drafting and showing are local and may be called by an agent. Sending is not: it
     needs a person at an interactive terminal who has read the final text and typed a one-time code.
     No command, flag or environment variable skips that.
"""
from __future__ import annotations

import ast
import builtins
import errno
import hashlib
import json
import os
import platform
import pwd
import re
import secrets
import shlex
import shutil
import socket
import sys
import sysconfig
from pathlib import Path

from . import core
from .core import AsterismError

MAX_REPORTS = 20        # reports kept in .asterism/issues/reports.json
MAX_FRAMES = 25         # innermost frames kept per exception
MAX_CHAIN = 3           # exceptions kept from one cause/context chain
MAX_BODY = 16000        # hard cap on the body of a report, in characters

# ---- the allowlist --------------------------------------------------------
# The names below are literal on purpose: a report may only name a component or a kind that is listed here.
# The tests check that they match the hook handlers, the launchers and the subcommands that really exist.

HOOK_EVENTS = ("session-start", "prompt-submit", "stop", "wait-mail", "pre-compact", "session-end",
               "permission-request", "permission-denied", "pre-tool", "tool-batch")
LAUNCHERS = ("claude-bg", "orca-tab", "tmux", "current")
CLI_COMMANDS = ("init", "doctor", "table", "whoami", "mail", "monitor", "hr", "session", "assistant", "issue",
                "statusline", "mcp")
AREAS = ("courier", "monitor", "mailbox", "registry", "hr", "assistant", "lifecycle", "table", "mcp", "other")
COMPONENTS = frozenset(["hook:" + e for e in HOOK_EVENTS] + ["launcher:" + n for n in LAUNCHERS]
                       + ["cli:" + c for c in CLI_COMMANDS] + list(AREAS))

AUTO_KINDS = ("unhandled-exception", "error", "spawn-failed", "resume-failed", "wake-failed",
              "session-never-started", "delivery-gave-up")       # recorded by the error paths
SYMPTOMS = ("session-not-spawned", "session-not-woken", "session-not-closed", "mail-not-delivered",
            "mail-delivered-twice", "reply-not-routed", "not-retired", "retired-too-early",
            "registry-out-of-date", "wrong-position", "hook-error", "command-failed", "other")
KINDS = frozenset(AUTO_KINDS + SYMPTOMS)                         # SYMPTOMS are picked by hand, see draft()
STATES = ("recorded", "drafted", "sent")

# Exception types outside builtins that may be named. A builtin exception is recognized by looking it up.
_KNOWN_TYPES = frozenset((
    "asterism.core.AsterismError", "json.decoder.JSONDecodeError", "subprocess.CalledProcessError",
    "subprocess.SubprocessError", "subprocess.TimeoutExpired", "shutil.Error", "shutil.SameFileError",
    "re.error", "re.PatternError", "argparse.ArgumentError", "argparse.ArgumentTypeError", "binascii.Error"))
_FUNC_SPECIAL = frozenset(("<module>", "<lambda>", "<listcomp>", "<dictcomp>", "<setcomp>", "<genexpr>"))
_OS_IDS = frozenset((
    "fedora", "rhel", "centos", "rocky", "almalinux", "ol", "amzn", "opensuse-leap", "opensuse-tumbleweed",
    "sles", "mageia", "openmandriva", "debian", "ubuntu", "arch", "alpine", "gentoo", "nixos", "linuxmint",
    "manjaro", "pop"))
_MACHINES = frozenset(("x86_64", "aarch64", "arm64", "i686", "riscv64", "ppc64le", "s390x"))
_IMPLS = frozenset(("CPython", "PyPy"))
_CONFIG_LAUNCHERS = frozenset(("auto", "claude-bg", "orca-tab", "tmux"))

_ID_RE = re.compile(r"[0-9a-f]{10}")
_STAMP_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/\d+")
_SHAPES = {
    "asterism": re.compile(r"\d{1,4}(?:\.\d{1,6}){1,2}"),
    "python": re.compile(r"\d\.\d{1,3}\.\d{1,3}(?:(?:a|b|rc)\d{1,2})?\+?"),
    "claude_code": re.compile(r"\d{1,4}\.\d{1,6}\.\d{1,6}"),
    "os_version": re.compile(r"\d{1,4}(?:\.\d{1,4}){0,2}"),
    "kernel": re.compile(r"\d{1,3}\.\d{1,3}(?:\.\d{1,4})?(?:-\d{1,5})?"),
}


def _shape(value, key: str, default="unknown") -> str:
    return value if isinstance(value, str) and _SHAPES[key].fullmatch(value) else default


def _choice(value, allowed, default="other") -> str:
    return value if isinstance(value, str) and value in allowed else default


def _yesno(value) -> str:
    return "yes" if value is True else "no" if value is False else "unknown"


def _clean_exit(code):
    return code if type(code) is int and -255 <= code <= 255 else None


def _clean_count(n) -> int:
    return n if type(n) is int and 0 < n <= 10 ** 6 else 1


def _clean_type(name) -> str:
    if isinstance(name, str):
        if name in _KNOWN_TYPES:
            return name
        obj = getattr(builtins, name, None) if name.isidentifier() else None
        if isinstance(obj, type) and issubclass(obj, BaseException):
            return name
    return "(another exception type)"


def _lib_dir() -> str:
    return os.path.realpath(str(core.PACKAGE_ROOT / "lib"))


def _stdlib_dirs() -> list:
    paths = sysconfig.get_paths()
    return sorted({os.path.realpath(paths[k]) for k in ("stdlib", "platstdlib") if paths.get(k)},
                  key=len, reverse=True)


def _frame_file(filename) -> str:
    """Where a frame's code lives: relative to the Asterism package, or to the Python standard library
    with a `python:` prefix. Anything else is "other", and nothing more is kept about that frame."""
    if not isinstance(filename, str) or filename.startswith("<"):
        return "other"
    real = os.path.realpath(filename)
    base = _lib_dir() + os.sep
    if real.startswith(base):
        return real[len(base):]
    for d in _stdlib_dirs():
        if real.startswith(d + os.sep):
            rel = real[len(d) + 1:]
            return "other" if rel.startswith(("site-packages", "dist-packages")) else "python:" + rel
    return "other"


def _resolve(file):
    """The source file an allowlisted frame names, or None when the name is not one this installation has."""
    if not isinstance(file, str):
        return None
    if re.fullmatch(r"asterism/[a-z_]+\.py", file):
        path = os.path.join(_lib_dir(), file)
        return path if os.path.isfile(path) else None
    if re.fullmatch(r"python:[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*\.py", file):
        for d in _stdlib_dirs():
            path = os.path.join(d, file[len("python:"):])
            if os.path.isfile(path):
                return path
    return None


_defined_cache = {}


def _defined(path: str) -> frozenset:
    """Names of the functions a source file defines."""
    if path not in _defined_cache:
        try:
            tree = ast.parse(Path(path).read_text(encoding="utf-8"))
            names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        except (OSError, SyntaxError, ValueError):
            names = set()
        _defined_cache[path] = frozenset(names) | _FUNC_SPECIAL
    return _defined_cache[path]


def _clean_frame(frame):
    """A frame as it may be shown: the file has to be a real file of Asterism or of the standard library,
    and the function has to be one that file defines."""
    try:
        file, line, func = frame
    except (TypeError, ValueError):
        return ["other", 0, "?"]
    path = _resolve(file)
    if path is None:
        return ["other", 0, "?"]
    return [file, line if type(line) is int and 0 < line < 10 ** 6 else 0,
            func if isinstance(func, str) and func in _defined(path) else "?"]


def _clean_errors(errors) -> list:
    out = []
    for e in (errors if isinstance(errors, list) else [])[:MAX_CHAIN]:
        if not isinstance(e, dict):
            continue
        name = e.get("errno")
        frames = e.get("frames")
        out.append({"type": _clean_type(e.get("type")),
                    "errno": name if isinstance(name, str) and name in errno.errorcode.values() else None,
                    "frames": [_clean_frame(f) for f in (frames if isinstance(frames, list) else [])[-MAX_FRAMES:]]})
    return out


def _clean_environment(env) -> dict:
    env = env if isinstance(env, dict) else {}
    return {"python_impl": _choice(env.get("python_impl"), _IMPLS), "python": _shape(env.get("python"), "python"),
            "claude_code": _shape(env.get("claude_code"), "claude_code"),
            "os_id": _choice(env.get("os_id"), _OS_IDS), "os_version": _shape(env.get("os_version"), "os_version"),
            "kernel": _shape(env.get("kernel"), "kernel"), "machine": _choice(env.get("machine"), _MACHINES),
            "in_orca": env.get("in_orca") if isinstance(env.get("in_orca"), bool) else None,
            "in_tmux": env.get("in_tmux") if isinstance(env.get("in_tmux"), bool) else None,
            "launcher": _choice(env.get("launcher"), _CONFIG_LAUNCHERS),
            "mcp": env.get("mcp") if isinstance(env.get("mcp"), bool) else None}


# ---- capture --------------------------------------------------------------

def _describe(exc) -> list:
    """An exception and its causes, reduced to the allowlisted fields. The message is not read."""
    out, seen = [], set()
    while exc is not None and id(exc) not in seen and len(out) < MAX_CHAIN:
        seen.add(id(exc))
        cls = type(exc)
        name = cls.__qualname__ if cls.__module__ == "builtins" else "%s.%s" % (cls.__module__, cls.__qualname__)
        frames, tb = [], exc.__traceback__
        while tb is not None:
            file = _frame_file(tb.tb_frame.f_code.co_filename)
            frames.append(["other", 0, "?"] if file == "other" else [file, tb.tb_lineno, tb.tb_frame.f_code.co_name])
            tb = tb.tb_next
        number = getattr(exc, "errno", None) if isinstance(exc, OSError) else None
        out.append({"type": name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,79}", name) else "",
                    "errno": errno.errorcode.get(number) if isinstance(number, int) else None,
                    "frames": frames[-MAX_FRAMES:]})
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return out


def _signature(rep: dict) -> str:
    key = json.dumps([core.VERSION, rep["component"], rep["kind"], rep["errors"], rep["exit_code"]], sort_keys=True)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def _path(root) -> Path:
    return core.state(root) / "issues" / "reports.json"


def _load(root) -> dict:
    data = core.read_json(_path(root), None)
    reports = data.get("reports") if isinstance(data, dict) else None
    reports = reports if isinstance(reports, dict) else {}
    return {"version": 1, "reports": {k: dict(v, id=k) for k, v in reports.items()
                                      if isinstance(k, str) and _ID_RE.fullmatch(k) and isinstance(v, dict)}}


def _update(root, fn):
    """Read, modify and write the reports under a lock. Returns whatever fn(reports) returns."""
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"          # the directory ignores itself, also in projects set up earlier
    if not ignore.exists():
        core.atomic_write(ignore, "*\n")
    with core.locked(path):
        data = _load(root)
        reports = data["reports"]
        result = fn(reports)
        rank = {"sent": 0, "recorded": 1, "drafted": 2}          # what goes first when the store is full
        while len(reports) > MAX_REPORTS:
            del reports[min(reports, key=lambda k: (rank.get(reports[k].get("state"), 0),
                                                    str(reports[k].get("last") or "")))]
        core.write_json(path, data)
    return result


def record(root, component: str, kind: str, exc=None, exit_code=None):
    """Record a problem in Asterism itself and return the report id. Repeats of the same problem are
    counted, not stored again. Never raises: a failure path must not fail a second time because of this."""
    try:
        root = core.find_root() if root is None else root
        if root is None or not core.state(root).is_dir():
            return None
        rep = {"component": _choice(component, COMPONENTS), "kind": _choice(kind, KINDS),
               "errors": _describe(exc), "exit_code": _clean_exit(exit_code)}
        rid, now = _signature(rep), core.iso()

        def fn(reports):
            cur = reports.get(rid)
            if cur is None:
                cur = reports[rid] = dict(rep, id=rid, state="recorded", count=0, first=now, asterism=core.VERSION)
            cur["count"] = _clean_count(cur.get("count", 0) + 1 if type(cur.get("count")) is int else 1)
            cur["last"] = now
            return rid
        return _update(root, fn)
    except Exception:
        return None


def mark_recorded(exc, rid=None) -> None:
    """Note on an exception that it has been recorded, so that an outer handler does not record it again."""
    try:
        exc._asterism_recorded = rid or True
    except Exception:
        pass


def _summary(rep: dict) -> dict:
    errors = _clean_errors(rep.get("errors"))
    sent = rep.get("sent") if isinstance(rep.get("sent"), dict) else {}
    last, url = rep.get("last"), sent.get("url")
    return {"id": rep["id"], "state": _choice(rep.get("state"), STATES, "recorded"),
            "component": _choice(rep.get("component"), COMPONENTS), "kind": _choice(rep.get("kind"), KINDS),
            "error": errors[0]["type"] if errors else None, "exit_code": _clean_exit(rep.get("exit_code")),
            "count": _clean_count(rep.get("count")),
            "last": last if isinstance(last, str) and _STAMP_RE.fullmatch(last) else None,
            "url": url if isinstance(url, str) and _URL_RE.fullmatch(url) else None}


def reports(root) -> list:
    """Every recorded problem, oldest first. Only allowlisted fields."""
    return sorted((_summary(r) for r in _load(root)["reports"].values()), key=lambda r: r["last"] or "")


def pending(root) -> int:
    """How many recorded problems have been neither drafted nor sent. Never raises."""
    try:
        return sum(1 for r in _load(root)["reports"].values() if r.get("state") not in ("drafted", "sent"))
    except Exception:
        return 0


def _pick(found: dict, rid, states) -> dict:
    if rid:
        rep = found.get(rid) if isinstance(rid, str) else None
        if rep is None:
            raise AsterismError("No such report. `asterism issue list` shows the ids.")
        return rep
    rows = sorted((r for r in found.values() if _choice(r.get("state"), STATES, "recorded") in states),
                  key=lambda r: str(r.get("last") or ""))
    if not rows:
        raise AsterismError("There is no such report to work on. `asterism issue list` shows what was recorded.")
    return rows[-1]


def discard(root, rid=None, everything=False) -> int:
    """Remove one report, or all of them. Returns how many were removed."""
    def fn(found):
        ids = list(found) if everything else [_pick(found, rid or "-", STATES)["id"]]
        for k in ids:
            del found[k]
        return len(ids)
    return _update(root, fn)


# ---- the environment of a report -----------------------------------------

def _os_release() -> dict:
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(path, encoding="utf-8") as f:
                rows = [line.strip().partition("=") for line in f]
        except OSError:
            continue
        return {k: v.strip().strip("\"'") for k, sep, v in rows if sep}
    return {}


def environment(root) -> dict:
    """The facts a report carries about the machine. The only command it runs is `claude --version`."""
    cfg = core.load_config(root)
    rc, out, _ = core.run_cmd([core.tool("claude"), "--version"], timeout=20, env=core.clean_env())
    version = re.match(r"\s*(\d+\.\d+\.\d+)", out or "") if rc == 0 else None
    osr = _os_release()
    kernel = re.match(r"\d+\.\d+(?:\.\d+)?(?:-\d+)?", platform.release())
    return _clean_environment({
        "python_impl": platform.python_implementation(), "python": platform.python_version(),
        "claude_code": version.group(1) if version else None,
        "os_id": osr.get("ID"), "os_version": osr.get("VERSION_ID"),
        "kernel": kernel.group(0) if kernel else None, "machine": platform.machine(),
        "in_orca": core.in_orca(),
        "in_tmux": bool(os.environ.get("TMUX")), "launcher": cfg.get("launcher"), "mcp": bool(cfg.get("mcp"))})


# ---- the redaction pass ---------------------------------------------------

_GENERIC = frozenset(("", "localhost", "localdomain", "localhost.localdomain", "fedora", "linux", "root", "user",
                      "admin", "home", "asterism"))   # names that identify nobody; "asterism" is this tool's own
_PATH_TAIL = r"(?![\w.-])(?:/[^\s\"'`<>|:,;)\]]*)?"
_TOKEN = (r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|sk-ant-[A-Za-z0-9_-]{8,}"
          r"|sk-[A-Za-z0-9_-]{20,}|glpat-[A-Za-z0-9_-]{16,}|xox[abeoprs]-[A-Za-z0-9-]{10,}"
          r"|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z0-9]{30,}"
          r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"
          r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")
_BEFORE = (                                      # (kind, pattern, group that is replaced)
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?"
                               r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S), 0),
    ("url", re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'`<>|)\]]+"), 0),      # no report has a URL in it
    ("token", re.compile(r"(?<![A-Za-z0-9])(?:%s)" % _TOKEN), 0),
    ("token", re.compile(r"(?i)\b(?:bearer|basic)\s+([A-Za-z0-9._~+/=-]{12,})"), 1),
    ("secret", re.compile(r"(?i)\b[A-Za-z0-9_]*(?:token|secret|passw(?:or)?d|api[_-]?key|access[_-]?key"
                          r"|private[_-]?key|credential)[A-Za-z0-9_]*\s*[=:]\s*[\"']?(?!\[redacted:)([^\s\"']+)"), 1),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), 0),
)
_AFTER = (
    ("path", re.compile(r"(?<![\w.-])/[\w.+-]+(?:/[^\s\"'`<>|:,;)\]]*)?"), 0),
    ("ip", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), 0),
    ("id", re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"), 0),
    ("hex", re.compile(r"\b[0-9a-fA-F]{32,}\b"), 0),
    ("secret", re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_=-]{40,}(?![A-Za-z0-9+/_=-])"), 0),
)


def _first_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def machine() -> dict:
    """The strings that identify this machine and its user, read locally: home directories, login and
    real names, host names. Nothing here asks the network (no DNS lookup)."""
    home = {os.path.expanduser("~"), os.environ.get("HOME") or ""}
    user = {os.environ.get(k) or "" for k in ("USER", "LOGNAME", "USERNAME")}
    try:
        pw = pwd.getpwuid(os.getuid())
        home.add(pw.pw_dir)
        user.update((pw.pw_name, pw.pw_gecos.split(",")[0].strip()))
    except (KeyError, OSError):
        pass
    host = set()
    for name in (socket.gethostname(), platform.node(), _first_line("/etc/hostname")):
        host.update((name, name.split(".")[0]))
    return {"home": sorted(home), "user": sorted(user), "host": sorted(host)}


def redact(text: str, root=None, facts=None):
    """The second layer: replace whatever still looks confidential in a finished text. Returns the text
    and a count of replacements per kind. The first layer is the allowlist; this pass is the net under it."""
    counts = {}

    def sub(kind, pattern, group, s):
        def repl(m):
            counts[kind] = counts.get(kind, 0) + 1
            a, b = m.span(group)
            return m.group(0)[:a - m.start()] + "[redacted:%s]" % kind + m.group(0)[b - m.start():]
        return pattern.sub(repl, s)

    for kind, pattern, group in _BEFORE:
        text = sub(kind, pattern, group, text)
    facts = machine() if facts is None else facts
    paths = [("home", p) for p in facts.get("home", ())]
    words = [("user", w) for w in facts.get("user", ())] + [("host", w) for w in facts.get("host", ())]
    if root is not None:
        for p in {str(root), os.path.realpath(str(root))}:
            paths.append(("project", p))
            words.append(("project", os.path.basename(p.rstrip("/"))))
    for kind, p in sorted(set(paths), key=lambda x: -len(x[1])):
        if p.startswith("/") and len(p.strip("/")) > 0:
            text = sub(kind, re.compile(re.escape(p.rstrip("/")) + _PATH_TAIL), 0, text)
    for kind, w in sorted(set(words), key=lambda x: -len(x[1])):
        if len(w) >= 3 and w.lower() not in _GENERIC:
            text = sub(kind, re.compile(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(w), re.I), 0, text)
    for kind, pattern, group in _AFTER:
        text = sub(kind, pattern, group, text)
    return text, counts


def _printable(text: str) -> str:
    """Printable ASCII and newlines only, so that what a terminal shows is what is sent. `@` is spelled
    out, so that a report can never notify a GitHub account."""
    return "".join(ch if ch == "\n" or " " <= ch <= "~" else "?" for ch in text).replace("@", "(at)")


# ---- rendering ------------------------------------------------------------

def render(rep: dict, root=None, facts=None):
    """The title and body of a report, exactly as they would be sent, and what the redaction pass replaced.
    Every value is validated against the allowlist here, whatever the stored record says."""
    component, kind = _choice(rep.get("component"), COMPONENTS), _choice(rep.get("kind"), KINDS)
    errors, code = _clean_errors(rep.get("errors")), _clean_exit(rep.get("exit_code"))
    env = _clean_environment(rep.get("environment"))
    rid = rep.get("id") if isinstance(rep.get("id"), str) and _ID_RE.fullmatch(rep["id"]) else "unknown"
    what = errors[0]["type"] if errors else "exit %d" % code if code is not None else None
    title = "[report] %s: %s%s" % (component, kind, " (%s)" % what.strip("()") if what else "")
    rows = [("Component", component), ("Kind", kind)]
    if errors:
        rows.append(("Error type", errors[0]["type"] + (" (%s)" % errors[0]["errno"] if errors[0]["errno"] else "")))
    if code is not None:
        rows.append(("Exit code of the external command", str(code)))
    rows += [("Occurrences", str(_clean_count(rep.get("count")))), ("Report id", "`%s`" % rid)]
    facts_rows = [
        ("Asterism", _shape(rep.get("asterism"), "asterism")),
        ("Python", "%s %s" % (env["python_impl"], env["python"])), ("Claude Code", env["claude_code"]),
        ("OS", "%s %s" % (env["os_id"], env["os_version"])), ("Kernel", "%s (%s)" % (env["kernel"], env["machine"])),
        ("Inside Orca", _yesno(env["in_orca"])), ("Inside tmux", _yesno(env["in_tmux"])),
        ("Default launcher", env["launcher"]),
        ("MCP for position sessions", {True: "on", False: "off"}.get(env["mcp"], "unknown"))]

    def table(pairs):
        return ["| Field | Value |", "| --- | --- |"] + ["| %s | %s |" % p for p in pairs]

    lines = ["Generated by `asterism issue draft` from allowlisted fields only: no mail, no task text, no paths, "
             "no names and no environment values.", "", "## Problem", ""] + table(rows)
    lines += ["", "## Environment", ""] + table(facts_rows)
    if errors:
        lines += ["", "## Traceback", "",
                  "File, line and function only, most recent call last. Exception messages are never recorded.",
                  "", "```text"]
        for i, e in enumerate(errors):
            lines.append(("caused by: " if i else "") + e["type"] + (" (%s)" % e["errno"] if e["errno"] else ""))
            outside = 0
            for file, line, func in e["frames"] + [[None, 0, None]]:     # the last one flushes the count
                if file == "other":
                    outside += 1
                    continue
                if outside:
                    lines.append("  (%d frame%s outside Asterism and the standard library)"
                                 % (outside, "" if outside == 1 else "s"))
                    outside = 0
                if file is not None:
                    lines.append("  %s:%d in %s" % (file, line, func))
        lines.append("```")
    body = "\n".join(lines) + "\n"
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n(cut at %d characters)\n" % MAX_BODY
    title, counts = redact(title, root, facts)
    body, more = redact(body, root, facts)
    for k, n in more.items():
        counts[k] = counts.get(k, 0) + n
    return _printable(title), _printable(body), counts


def target():
    """(host, owner, name) of Asterism's own repository, read from the `repository` field of the plugin
    manifest. Nothing else decides where a report goes."""
    manifest = core.read_json(core.PACKAGE_ROOT / ".claude-plugin" / "plugin.json", {}) or {}
    repo = manifest.get("repository")
    url = repo.get("url") if isinstance(repo, dict) else repo
    m = re.fullmatch(r"https://([A-Za-z0-9.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?",
                     url if isinstance(url, str) else "")
    if not m:
        raise AsterismError("The plugin manifest names no repository to report to (the `repository` field of "
                            ".claude-plugin/plugin.json must be an https URL of the form host/owner/name).")
    return m.group(1), m.group(2), m.group(3)


def send_command(root, rid: str) -> str:
    """The command the user runs to review and send a report."""
    return "ASTERISM_ROOT=%s %s issue send %s" % (
        shlex.quote(str(root)), shlex.quote(str(core.PACKAGE_ROOT / "bin" / "asterism")), rid)


def _block(rid, title, body, counts) -> list:
    lines = ["Report %s. The complete text, exactly as it would be sent:" % rid, "",
             "===== title =====", title, "===== body =====", body.rstrip("\n"), "===== end =====", ""]
    if counts:
        lines += ["The redaction pass replaced: %s."
                  % ", ".join("%d x %s" % (n, k) for k, n in sorted(counts.items())), ""]
    return lines


def review(root, rid, title, body, counts, url=None) -> str:
    """What `draft` and `show` print: the final text, and how the user sends it."""
    lines = _block(rid, title, body, counts)
    if url:
        return "\n".join(lines + ["This report was already filed: %s" % url])
    host, owner, name = target()
    return "\n".join(lines + [
        "Nothing has been sent. Filing it is the user's decision, and only the user can do it, from their own "
        "terminal:", "", "  " + send_command(root, rid), "",
        "That command shows this text again and asks for a typed confirmation before anything leaves this "
        "machine. The report would go to %s/%s/%s, where issues may be readable by anyone."
        % (host, owner, name)])


# ---- draft, show, send ----------------------------------------------------

def draft(root, rid=None, component=None, symptom=None):
    """Turn a recorded problem into a report that is ready for the user to review. With component and
    symptom, record a problem by hand first. Local only. Returns (id, title, body, redaction counts)."""
    if component or symptom:
        if rid or component not in COMPONENTS or symptom not in SYMPTOMS:
            raise AsterismError("To report something that was not recorded, give both --component and --symptom "
                                "from the lists in `asterism issue draft --help`, and no report id.")
        rid = record(root, component, symptom)
        if rid is None:
            raise AsterismError("The problem could not be recorded: no .asterism/ directory in this project.")
    env = environment(root)

    def fn(found):
        rep = _pick(found, rid, ("recorded", "drafted"))
        if rep.get("state") == "sent":
            raise AsterismError("Report %s was already filed. `asterism issue show %s` shows it; `asterism issue "
                                "discard %s` forgets it." % (rep["id"], rep["id"], rep["id"]))
        rep.update(state="drafted", environment=env, drafted_at=core.iso())
        return dict(rep)
    rep = _update(root, fn)
    title, body, counts = render(rep, root)
    return rep["id"], title, body, counts


def show(root, rid=None):
    """The final text of a drafted or filed report. Returns (id, title, body, redaction counts, url)."""
    rep = _pick(_load(root)["reports"], rid, ("drafted", "sent"))
    if _choice(rep.get("state"), STATES, "recorded") == "recorded":
        raise AsterismError("Report %s has not been drafted yet: `asterism issue draft %s`." % (rep["id"], rep["id"]))
    title, body, counts = render(rep, root)
    return rep["id"], title, body, counts, _summary(rep)["url"]


# Set in the environment of whatever Claude Code starts: the Bash tool, hooks, background sessions and the
# position sessions Asterism spawns. Measured on Claude Code 2.1.352, see docs/design.md 11.2.
AGENT_ENV = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID", "CLAUDE_JOB_DIR",
             "CLAUDE_PLUGIN_ROOT", "CLAUDE_PROJECT_DIR", "ASTERISM_SPAWN", "ASTERISM_SESSION")

REFUSAL = ("Not sent: %s.\nFiling an issue is the user's decision, so `asterism issue send` only runs for a "
           "person at an interactive terminal, outside any agent session. An agent must not work around this "
           "check: tell the user to run the command themselves.")


def agent_ancestor():
    """The Claude Code process this process descends from, or None. Read from /proc."""
    pid = os.getppid()
    for _ in range(64):
        if pid <= 1:
            return None
        try:
            with open("/proc/%d/stat" % pid) as f:
                stat = f.read()
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                argv0 = f.read().split(b"\0")[0].decode("utf-8", "replace")
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            parent = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if "claude" in (comm, os.path.basename(argv0)):
            return "pid %d" % pid
        pid = parent
    return None


def _isatty(stream) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError):
        return False


def refusal(stdin, stdout, env=None, ancestor=None):
    """Why this process may not send, or None when a person is at an interactive terminal."""
    env = os.environ if env is None else env
    found = [k for k in AGENT_ENV if env.get(k)]
    if found:
        return "this command was started from inside an agent session (set in its environment: %s)" % ", ".join(found)
    if not (_isatty(stdin) and _isatty(stdout)):
        return "standard input and standard output are not an interactive terminal"
    inside = (agent_ancestor if ancestor is None else ancestor)()
    if inside:
        return "this command descends from a Claude Code process (%s)" % inside
    return None


def send(root, rid=None, stdin=None, stdout=None, env=None, ancestor=None, code=None) -> int:
    """Show the final text to the user and, after they typed the one-time code, file it with
    `gh issue create`. Refuses unless a person is at an interactive terminal. Returns an exit code."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    why = refusal(stdin, stdout, env, ancestor)
    if why:
        raise AsterismError(REFUSAL % why)
    rep = _pick(_load(root)["reports"], rid, ("recorded", "drafted"))
    state = _choice(rep.get("state"), STATES, "recorded")
    if state == "sent":
        raise AsterismError("Report %s was already filed%s." % (rep["id"], ": %s" % _summary(rep)["url"]
                                                                  if _summary(rep)["url"] else ""))
    if state == "drafted":
        rid = rep["id"]
        title, body, counts = render(rep, root)
    else:
        rid, title, body, counts = draft(root, rep["id"])
    host, owner, name = target()
    dest = "%s/%s/%s" % (host, owner, name)
    stdout.write("\n".join(_block(rid, title, body, counts)) + "\n")
    gh = shutil.which(core.tool("gh"))
    if gh is None:
        stdout.write("`gh` (the GitHub CLI) was not found, so nothing was sent. To file the report by hand, open\n"
                     "  https://%s/issues/new/choose\nin a browser and paste the title and the body above.\n" % dest)
        return 1
    code = code or "%04d" % secrets.randbelow(10000)
    stdout.write("This would be filed as a new issue in %s, under the account `gh` is logged in to. Issues there "
                 "may be readable by anyone.\nType %s and press Enter to file it. Anything else cancels: "
                 % (dest, code))
    stdout.flush()
    try:
        answer = stdin.readline().strip()
    except KeyboardInterrupt:
        stdout.write("\nCancelled. Nothing was sent.\n")
        return 130
    if answer != code:
        stdout.write("Cancelled. Nothing was sent.\n")
        return 0
    gh_env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    gh_env.pop("GH_REPO", None)                  # the manifest decides the target, not the environment
    rc, out, err = core.run_cmd([gh, "issue", "create", "--repo", dest, "--title", title, "--body-file", "-"],
                                timeout=120, env=gh_env, input=body)
    if rc != 0:
        if rc == 4:
            stdout.write("`gh` is not logged in to %s, so nothing was filed. Run `gh auth login` yourself, then "
                         "run this command again.\n" % host)
        else:
            stdout.write("`gh issue create` failed with exit code %d. The report stays drafted.\n%s\n"
                         % (rc, (err or out or "").strip()))
        return 1
    found = _URL_RE.search(out or "")
    url = found.group(0) if found else None

    def fn(reports_):
        cur = reports_.get(rid)
        if cur is not None:
            cur.update(state="sent", sent={"url": url, "at": core.iso()})
    _update(root, fn)
    stdout.write("Filed: %s\n" % (url or "(gh printed no issue URL)"))
    return 0
