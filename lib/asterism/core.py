"""Shared basics: paths, config, JSON I/O, file locks, external commands. Standard library only."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

VERSION = "0.8.0"
TABLE_NAME = "POSITIONS.md"
STATE_DIR = ".asterism"
ASSISTANT = "assistant"
HR = "hr"
USER = "user"

PACKAGE_ROOT = Path(__file__).resolve().parents[2]  # root of the asterism/ repo, which is also the plugin root

DEFAULT_CONFIG = {
    "retire_pct": 80,               # mark a session for retirement at this context usage percentage
    "context_limit_tokens": None,   # denominator of the 80% rule; when empty it is inferred, see docs/design.md 2.2
    "launcher": "auto",             # auto | claude-bg | orca-tab | tmux
    "ack_timeout_seconds": 300,     # how long delivered mail may stay unacknowledged before redelivery
    "max_attempts": 3,              # how many times one piece of mail is delivered at most
    "wait_poll_seconds": 1.0,       # polling interval of the mail waiter
    "wait_max_seconds": 86100,      # lifetime of the mail waiter; must stay below the timeout in hooks.json (a day)
    "monitor_interval_seconds": 2.0,
    "close_delay_seconds": 2.0,     # delay between the Stop hook returning and the session being closed
    "spawn_retry_seconds": 60,      # wait after a failed spawn or resume of a position; doubles with every failure in a row
    "spawn_max_attempts": 5,        # failures in a row after which the wait stops growing and the assistant is told
    "launcher_fallback": "claude-bg",   # claude-bg | none: what starts a session when the chosen launcher cannot
    "unattended_prompts": "deny",   # deny | ask: what a position session does where a permission prompt would appear
    "monitor_autostart": True,      # start the monitor when there is time-based work and none is running
    "monitor_idle_seconds": 60,     # a monitor that was started automatically exits after this long without work
    "assistant_continue": "pending",    # pending | never: an interactive assistant whose process ended while work
                                        # was pending goes on as a background session
    "assistant_view": "auto",       # auto | none: after an interactive assistant became a background session,
                                    # open `asterism assistant start` in a new Orca tab or tmux window
    "handover_wait_seconds": 120,   # how long the session that takes the assistant position over may take to start
    "mcp": False,                   # whether spawned position sessions also get the MCP server
}
LAUNCHER_FALLBACKS = ("claude-bg", "none")
UNATTENDED_PROMPTS = ("deny", "ask")
ASSISTANT_CONTINUE = ("pending", "never")
ASSISTANT_VIEWS = ("auto", "none")


# .asterism/.gitignore as `asterism init` writes it; `asterism doctor` checks a project against it
STATE_GITIGNORE = ("# runtime state stays out of version control; config.json and claude-settings.json may be committed\n"
                   "mail/\nrun/\nhandoff/\nissues/\nregistry.json\njournal.jsonl\n*.lock\n")


class AsterismError(Exception):
    """An error meant for the user. The CLI prints it and exits non-zero."""


def table_name() -> str:
    return os.environ.get("ASTERISM_TABLE", TABLE_NAME)


def find_root(start=None):
    """Find the project root: ASTERISM_ROOT first, then walk up from the current directory looking for
    the position table. Returns None when there is none."""
    env = os.environ.get("ASTERISM_ROOT")
    if env:
        p = Path(env)
        return p if (p / table_name()).exists() or (p / STATE_DIR).is_dir() else None
    cur = Path(start or os.getcwd()).resolve()
    for d in [cur, *cur.parents]:
        if (d / table_name()).exists():
            return d
    return None


def require_root(start=None) -> Path:
    root = find_root(start)
    if root is None:
        raise AsterismError(
            "No position table found. Run `asterism init` in the project root, or set ASTERISM_ROOT.")
    return root


def state(root) -> Path:
    return Path(root) / STATE_DIR


def run_dir(root) -> Path:
    d = state(root) / "run"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_config(root) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(read_json(state(root) / "config.json", {}) or {})
    return cfg


def now_ts() -> float:
    return time.time()


def iso(ts=None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts() if ts is None else ts))


def ts_of(iso_text) -> float:
    """The time of a stamp iso() wrote, in seconds since the epoch; 0.0 for anything else."""
    import calendar
    try:
        return float(calendar.timegm(time.strptime(iso_text, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return 0.0


def new_id(prefix: str) -> str:
    ns = time.time_ns()                       # microsecond precision, so file name order is time order
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(ns // 10 ** 9)) + "%06d" % (ns // 1000 % 10 ** 6)
    return "%s-%s-%s" % (prefix, stamp, secrets.token_hex(2))


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def atomic_write(path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_json(path, obj) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


@contextlib.contextmanager
def locked(path):
    """Take an exclusive lock on the .lock file next to path."""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def try_lock(path):
    """Take an exclusive lock on the .lock file next to path without waiting. Returns the open file, which
    holds the lock until it is closed or the process ends, or None when another process holds it."""
    lock = Path(str(path) + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def unlink(path) -> bool:
    """Remove a file. Returns whether it was there."""
    try:
        os.unlink(str(path))
        return True
    except OSError:
        return False


def tool(name: str) -> str:
    """Path of an external command. Tests point these at stubs through environment variables."""
    env = {"claude": "ASTERISM_CLAUDE_BIN", "orca": "ASTERISM_ORCA_BIN", "tmux": "ASTERISM_TMUX_BIN",
           "gh": "ASTERISM_GH_BIN"}[name]
    if os.environ.get(env):
        return os.environ[env]
    if name == "orca":
        # The Orca CLI is `orca-ide` on Linux. Never fall back to the bare name `orca`: outside an Orca
        # terminal that is GNOME's screen reader, which starts speaking when it is run (docs/design.md 12.4).
        return os.environ.get("ORCA_CLI_COMMAND") or "orca-ide"
    return name


def in_orca(env=None) -> bool:
    """Whether this process runs in an Orca terminal. A background session never does: its processes take
    their environment from Claude Code's background daemon, Orca markers of some unrelated terminal included
    (docs/design.md 9, item 18), so the markers count only where CLAUDE_JOB_DIR is absent."""
    env = os.environ if env is None else env
    if env.get("CLAUDE_JOB_DIR"):
        return False
    return bool(env.get("ORCA_TERMINAL_HANDLE") or env.get("ORCA_WORKTREE_ID"))


# What marks a process as part of one Claude Code session: the session's own job directory, which a
# background session's processes carry, and the session ID that Claude Code sets for what a session starts.
SESSION_MARKS = ("CLAUDE_JOB_DIR", "CLAUDE_CODE_SESSION_ID")


def clean_env(env=None) -> dict:
    """The environment for a process that is not part of the session it is started from: the monitor, a
    scheduled close or handover, a launcher's command, and every `claude` command Asterism runs. It carries
    none of that session's marks. A mark in the environment is inherited by everything that is ever started
    from a process, a Claude Code daemon born from a `claude` command included, and what carries a session's
    mark is taken for that session's (launchers.reap, launchers.leftovers).

    A background session's environment also holds the Orca markers of an unrelated terminal (docs/design.md
    4.1). They are told apart by CLAUDE_JOB_DIR, which goes here, so they go with it: what is started from
    a background session is never inside Orca."""
    env = dict(os.environ if env is None else env)
    background = bool(env.get("CLAUDE_JOB_DIR"))
    for name in SESSION_MARKS + ("CLAUDE_PID", "ASTERISM_SPAWN", "ASTERISM_POSITION"):
        env.pop(name, None)
    if background:
        for name in ("ORCA_TERMINAL_HANDLE", "ORCA_WORKTREE_ID"):
            env.pop(name, None)
    return env


class Procs:
    """What /proc says about a process. The tests replace core.PROCS with a table of their own."""

    def all(self):
        """The IDs of this user's processes."""
        me, out = os.getuid(), []
        try:
            names = os.listdir("/proc")
        except OSError:
            return out
        for name in names:
            if name.isdigit():
                try:
                    if os.stat("/proc/" + name).st_uid == me:
                        out.append(int(name))
                except OSError:
                    pass
        return out

    def kill(self, pid, sig) -> bool:
        """Send a signal. Returns whether the process was there."""
        try:
            os.kill(int(pid), sig)
            return True
        except (OSError, ValueError, TypeError):
            return False

    def stat(self, pid):
        """{"comm", "ppid", "sid", "tty", "start"} of a process, or None when it is gone. `sid` is the ID of
        its session, whose leader is the shell a terminal started; `tty` is its controlling terminal, 0 for
        none; `start` is when it started, in clock ticks since boot, which tells a process from a later one
        that got its process ID."""
        try:
            with open("/proc/%d/stat" % int(pid)) as f:
                text = f.read()
            comm = text[text.index("(") + 1:text.rindex(")")]
            rest = text.rsplit(")", 1)[1].split()
            return {"comm": comm, "ppid": int(rest[1]), "sid": int(rest[3]), "tty": int(rest[4]),
                    "start": int(rest[19])}
        except (OSError, ValueError, IndexError, TypeError):
            return None

    def cmdline(self, pid) -> str:
        """The command line of a process as one text, empty when it cannot be read."""
        try:
            with open("/proc/%d/cmdline" % int(pid), "rb") as f:
                raw = f.read()
        except (OSError, ValueError, TypeError):
            return ""
        return " ".join(x.decode("utf-8", "replace") for x in raw.split(b"\0") if x)

    def env(self, pid):
        """The environment a process was started with, or None when it cannot be read."""
        try:
            with open("/proc/%d/environ" % int(pid), "rb") as f:
                raw = f.read()
        except (OSError, ValueError, TypeError):
            return None
        out = {}
        for item in raw.split(b"\0"):
            name, sep, value = item.partition(b"=")
            if sep:
                out[name.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
        return out


PROCS = Procs()


def own_orca_terminal(env=None, pid=None):
    """(handle, tty) of the Orca terminal a session runs in, when that is certain; otherwise None.

    `ORCA_TERMINAL_HANDLE` alone proves nothing: every process started from an Orca terminal inherits it, a
    tmux server and Claude Code's background daemon included (docs/design.md 9, items 18 and 29). The handle
    is the session's own only when all of this holds:

      - the session is not a background session (in_orca);
      - its process has a controlling terminal, and from it up to the shell that terminal started (the leader
        of its process session) every process is on that same terminal and carries that same handle;
      - the process that started this shell can be read and does not carry the handle. Orca's terminal host
        sets the variable for the shell it starts and does not have it itself, whereas a tmux pane's shell
        was started by a tmux server that inherited it."""
    env = os.environ if env is None else env
    handle = env.get("ORCA_TERMINAL_HANDLE")
    if not handle or not in_orca(env):
        return None
    try:
        pid = int(pid or env.get("CLAUDE_PID") or os.getppid())
    except ValueError:
        return None
    first = PROCS.stat(pid)
    if not first or not first["tty"]:
        return None
    cur = pid
    for _ in range(64):
        st = PROCS.stat(cur)
        if not st or st["tty"] != first["tty"] or (PROCS.env(cur) or {}).get("ORCA_TERMINAL_HANDLE") != handle:
            return None
        if st["sid"] == cur:                      # the shell the terminal started
            above = PROCS.env(st["ppid"])
            if above is None or above.get("ORCA_TERMINAL_HANDLE") == handle:
                return None
            return handle, first["tty"]
        cur = st["ppid"]
        if cur <= 1:
            return None
    return None


def claude_config_path(env=None) -> Path:
    """The file in which Claude Code records which workspaces were trusted (docs/design.md 12.7). Only
    `asterism doctor` reads it, and nothing ever writes it. ASTERISM_CLAUDE_CONFIG is for the tests."""
    env = os.environ if env is None else env
    if env.get("ASTERISM_CLAUDE_CONFIG"):
        return Path(env["ASTERISM_CLAUDE_CONFIG"])
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    return Path(os.path.expanduser("~")) / ".claude.json"


def jobs_dir(env=None) -> Path:
    """The folder in which Claude Code keeps one directory per background session (`CLAUDE_JOB_DIR` is one
    of them). Its files are not a stable interface [docs: agent-view]: what is read there is a hint, and
    nothing may depend on it alone. ASTERISM_CLAUDE_JOBS is for the tests."""
    env = os.environ if env is None else env
    if env.get("ASTERISM_CLAUDE_JOBS"):
        return Path(env["ASTERISM_CLAUDE_JOBS"])
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]) / "jobs"
    return Path(os.path.expanduser("~")) / ".claude" / "jobs"


def run_cmd(argv, cwd=None, timeout=60, env=None, input=None):
    """Run an external command and return (exit code, stdout, stderr). A missing command gives 127.
    input, when given, is the text written to the command's standard input."""
    try:
        p = subprocess.run([str(a) for a in argv], cwd=str(cwd) if cwd else None, env=env, input=input,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                      # a zombie (exited, not yet reaped by its parent) is not alive
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def read_text_arg(body=None, body_file=None, stdin=None) -> str:
    """Read the body from --body or --body-file (- means standard input)."""
    import sys
    if body is not None:
        return body
    if body_file == "-" or (body_file is None and stdin):
        return (stdin or sys.stdin).read()
    if body_file:
        return Path(body_file).read_text(encoding="utf-8")
    raise AsterismError("Give --body or --body-file (- reads standard input).")
