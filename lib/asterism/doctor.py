"""asterism doctor: read-only checks that answer one question: can Asterism's expected behavior run here?

Every check ends as ready, missing or warning, with what was observed and, when it is not ready, how to
fix it. A check is required or optional. The result is "ready" when no required check is missing; a
warning never changes the result. See docs/design.md, section 12.

Nothing is changed: no file is written, nothing is installed, no service and no session is started, and
nothing is asked of the network. One external command is run, `claude --version`. Everything else is
answered by finding a command on PATH or by reading a file. The Orca CLI in particular is never executed:
on Linux the name `orca` is also GNOME's screen reader, which starts speaking when it is run.

One file outside the project is read: Claude Code's own configuration file, for the one fact whether the
project's workspace was trusted. Nothing else from it is reported, it is never written, and no trust prompt
is ever accepted here. What cannot be established by reading is reported as a warning that says so, never
as ready (docs/design.md 12.7).
"""
from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import stat
import sys
from pathlib import Path

from . import core, issue, launchers, mailbox, table as table_mod
from .core import AsterismError

READY, MISSING, WARNING = "ready", "missing", "warning"
MIN_PYTHON = (3, 9)
MIN_CLAUDE = (2, 1, 345)                 # the Requirements section of the README states the same version
ORCA_IDE = "orca-ide"                    # the name of the Orca CLI on Linux
ORCA_VARS = ("ASTERISM_ORCA_BIN", "ORCA_CLI_COMMAND")
GROUPS = (("environment", "Environment"), ("optional", "Optional components"), ("project", "Project"))

_RPM_IDS = frozenset(("fedora", "rhel", "centos", "rocky", "almalinux", "ol", "amzn", "opensuse-leap",
                      "opensuse-tumbleweed", "sles", "mageia", "openmandriva"))
_RPM_LIKE = frozenset(("fedora", "rhel", "centos", "suse", "opensuse", "mandriva"))
_CONFIG_LAUNCHERS = ("auto",) + launchers.NAMES


def _item(group, cid, name, status, observed, required=True, note=None, fix=None) -> dict:
    return {"id": cid, "group": group, "name": name, "status": status, "required": bool(required),
            "observed": observed, "note": note, "fix": None if status == READY else fix}


# ---- facts, kept in small functions so that the tests can replace them ----

def _platform() -> dict:
    return {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
            "python": tuple(sys.version_info[:3]), "executable": sys.executable}


def _os_release() -> dict:
    return issue._os_release()


def _which(cmd):
    """Absolute path of a command, looked up on PATH unless it already names a file. Nothing is run."""
    return shutil.which(str(cmd)) if cmd else None


def _dotted(version) -> str:
    return ".".join(str(n) for n in version)


def _read_json(path):
    """(value, None), or (None, why the file could not be read). core.read_json hides a broken file."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "does not exist"
    except json.JSONDecodeError as e:
        return None, "is not valid JSON (line %d, column %d)" % (e.lineno, e.colno)
    except (OSError, UnicodeDecodeError) as e:
        return None, "cannot be read (%s)" % type(e).__name__


def _is_screen_reader(path) -> bool:
    """Whether the file is GNOME Orca, the screen reader, judged by reading it. Nothing is executed."""
    try:
        with open(os.path.realpath(path), "rb") as f:
            head = f.read(16384)
    except OSError:
        return False
    first = head.split(b"\n", 1)[0]
    return (first.startswith(b"#!") and b"python" in first
            and (b"The Orca Team" in head or re.search(rb"(?m)^\s*(?:from|import)\s+orca\b", head) is not None))


def in_orca() -> bool:
    return core.in_orca()


def repository_root(path):
    """The root of the git repository a directory is in, found by reading: the nearest folder upward that
    holds `.git`. For a linked worktree it is the main checkout's root, which is what Claude Code keys trust
    on [docs: permissions]. A repository nested in another one (a submodule, a clone) is its own. None
    outside a repository. git itself is never run."""
    start = Path(os.path.realpath(str(path)))
    for d in [start, *start.parents]:
        dot = d / ".git"
        if dot.is_dir():
            return d
        if dot.is_file():
            try:
                first = dot.read_text(encoding="utf-8", errors="replace").splitlines()[0]
            except (OSError, IndexError):
                return d
            if first.startswith("gitdir:"):
                gitdir = Path(os.path.normpath(os.path.join(str(d), first[len("gitdir:"):].strip())))
                # <main checkout>/.git/worktrees/<name> is a linked worktree; .git/modules/<name> a submodule
                if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                    return gitdir.parent.parent.parent
            return d
    return None


def trust_record(root):
    """Whether Claude Code has a trust record that covers the workspace at root. Returns (state, where):

      "own"      the folder trust is keyed on has `hasTrustDialogAccepted: true`      where: that folder
                 (the repository root for a project in a repository, the project otherwise)
      "above"    outside a repository: a folder above the project has the record      where: that folder
      "below"    in a repository whose root has none: the project folder has one      where: the project
      "outside"  in a repository whose root has none: a folder above the root has one where: that folder
      "home"     the folder trust is keyed on is the home directory                   where: the path
      "none"     the file was read and holds no record that could cover the project   where: None
      "unknown"  the file could not be read                                           where: why

    The rule is the documented one [docs: permissions, "Project allow rules and workspace trust"]: in a
    repository trust is keyed on the repository root and covers the whole repository except repositories
    nested in it; outside a repository it is keyed on the folder Claude Code was started in and covers its
    subfolders except nested repositories; trust for the home directory is never saved.

    Only that one key is looked at. The file is opened for reading and nothing else in it is returned."""
    value, why = _read_json(core.claude_config_path())
    if why or not isinstance(value, dict):
        return "unknown", why or "is not a JSON object"
    projects = value.get("projects") if isinstance(value.get("projects"), dict) else {}

    def accepted(path) -> bool:
        entry = projects.get(str(path))
        return isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True

    given, real = Path(os.path.abspath(str(root))), Path(os.path.realpath(str(root)))
    home = os.path.realpath(os.path.expanduser("~"))
    repo = repository_root(real)
    if repo is not None:
        if accepted(repo):
            return "own", str(repo)
        if str(repo) == home:
            return "home", str(repo)
        for path in (real, given):
            if path != repo and accepted(path):
                return "below", str(path)
        for path in repo.parents:
            if accepted(path):
                return "outside", str(path)
        return "none", None
    for path in (real, given):
        if accepted(path):
            return "own", str(path)
    if str(real) == home:
        return "home", str(real)
    for path in list(real.parents) + list(given.parents):
        if accepted(path):
            return "above", str(path)
    return "none", None


# ---- environment ----------------------------------------------------------

def _distribution() -> dict:
    osr = _os_release()
    os_id = (osr.get("ID") or "").lower()
    label = ("%s %s" % (os_id, osr.get("VERSION_ID") or "")).strip() or "unknown (no os-release file)"
    if os_id in _RPM_IDS or _RPM_LIKE.intersection((osr.get("ID_LIKE") or "").lower().split()):
        return _item("environment", "distribution", "Distribution", READY, "%s (RPM family)" % label,
                     required=False)
    return _item("environment", "distribution", "Distribution", WARNING, "%s (not RPM family)" % label,
                 required=False, note="Asterism is developed on Fedora and was not run on this distribution.",
                 fix="Nothing to install. Run `scripts/run-tests.sh` here before relying on it.")


def _python(facts) -> dict:
    version, exe = tuple(facts["python"]), facts["executable"] or "unknown path"
    seen = "%s (%s)" % (_dotted(version), exe)
    name = "Python %s+" % _dotted(MIN_PYTHON)
    hooks = "`bin/asterism`, which the hooks start, runs `python3` from PATH."
    if version < MIN_PYTHON:
        return _item("environment", "python", name, MISSING, "%s is older than %s" % (seen, _dotted(MIN_PYTHON)),
                     fix="Put Python %s or later on PATH as `python3`. %s" % (_dotted(MIN_PYTHON), hooks))
    on_path = _which("python3")
    if on_path is None:
        return _item("environment", "python", name, MISSING, "%s, but there is no `python3` on PATH" % seen,
                     fix="Put Python %s or later on PATH as `python3`. %s" % (_dotted(MIN_PYTHON), hooks))
    if facts["executable"] and os.path.realpath(on_path) != os.path.realpath(facts["executable"]):
        return _item("environment", "python", name, WARNING,
                     "%s; `python3` on PATH is another interpreter, %s" % (seen, on_path),
                     note="%s Its version was not checked." % hooks,
                     fix="Run this check through `bin/asterism doctor`, which uses the same interpreter as the hooks.")
    return _item("environment", "python", name, READY, seen)


def _claude() -> dict:
    need = _dotted(MIN_CLAUDE)
    name = "Claude Code %s+" % need
    cmd = core.tool("claude")
    path = _which(cmd)
    if path is None:
        return _item("environment", "claude", name, MISSING, "`%s` was not found" % cmd,
                     fix="Install Claude Code %s or later and make sure `claude` is on PATH." % need)
    rc, out, _ = core.run_cmd([path, "--version"], timeout=20, env=core.clean_env())
    found = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", out or "") if rc == 0 else None
    if found is None:
        return _item("environment", "claude", name, MISSING,
                     "%s: `--version` printed no version (exit code %d)" % (path, rc),
                     fix="Repair or reinstall Claude Code: `claude --version` has to print its version.")
    version = tuple(int(n) for n in found.groups())
    if version < MIN_CLAUDE:
        return _item("environment", "claude", name, MISSING,
                     "%s (%s) is older than %s" % (_dotted(version), path, need),
                     fix="Update Claude Code to %s or later, for example with `claude update`." % need)
    return _item("environment", "claude", name, READY, "%s (%s)" % (_dotted(version), path))


def _plugin() -> dict:
    root, problems = core.PACKAGE_ROOT, []
    entry = root / "bin" / "asterism"
    if not entry.is_file():
        problems.append("bin/asterism is missing")
    elif not os.access(entry, os.X_OK):
        problems.append("bin/asterism is not executable")
    for rel in ("hooks/hooks.json", ".claude-plugin/plugin.json"):
        value, why = _read_json(root / rel)
        if why or not isinstance(value, dict):
            problems.append("%s %s" % (rel, why or "is not a JSON object"))
    for rel in (core.TABLE_NAME, "config.json", "claude-settings.json"):
        if not (root / "templates" / rel).is_file():
            problems.append("templates/%s is missing" % rel)
    if problems:
        return _item("environment", "plugin", "Asterism plugin files", MISSING,
                     "%s: %s" % (root, "; ".join(problems)),
                     fix="Install Asterism again or restore these files from its repository. `bin/asterism` has "
                         "to be executable, because the hooks start it without a shell.")
    return _item("environment", "plugin", "Asterism plugin files", READY, "%s at %s" % (core.VERSION, root))


def environment() -> list:
    facts = _platform()
    out = [
        _item("environment", "linux", "Linux", READY if facts["system"] == "Linux" else MISSING,
              ("%s %s" % (facts["system"] or "unknown system", facts["release"] or "")).strip(),
              fix="Asterism runs on Linux only. Use a Linux machine."),
        _item("environment", "x86_64", "x86_64", READY if facts["machine"] == "x86_64" else MISSING,
              facts["machine"] or "unknown machine",
              fix="Asterism supports x86_64 only for now. Use an x86_64 machine."),
        _distribution(),
        _python(facts),
    ]
    bash = _which("bash")
    out.append(_item("environment", "bash", "bash", READY if bash else MISSING, bash or "not found",
                     fix="Install bash. `bin/asterism` and the scripts under `scripts/` are bash scripts."))
    out.append(_claude())
    git = _which("git")
    out.append(_item("environment", "git", "git", READY if git else WARNING, git or "not found", required=False,
                     note=None if git else "Asterism itself never calls git. Background sessions (`claude --bg`) "
                                           "move into a git worktree of the project before they change files.",
                     fix="Install git with the system's package manager, for example `sudo dnf install git`."))
    out.append(_plugin())
    return out


# ---- optional components, judged against what the project uses ------------

def _orca(uses) -> dict:
    """The Orca CLI: whatever ASTERISM_ORCA_BIN or ORCA_CLI_COMMAND names, otherwise `orca-ide` on PATH.
    The bare name `orca` is never taken as the Orca CLI, and no candidate is executed."""
    reasons = []
    if uses is not None:
        if uses.get("orca-tab"):
            reasons.append("the orca-tab launcher opens %s" % ", ".join(uses["orca-tab"]))
    required = bool(reasons)
    if uses is None:
        note = "Only the orca-tab launcher needs it."
    elif required:
        note = "Needed here: %s." % "; ".join(reasons)
    else:
        note = "Not needed here: no position opens in an Orca tab from this environment."

    def item(status, observed, fix=None):
        return _item("optional", "orca", "Orca CLI", status, observed, required=required, note=note, fix=fix)

    other = " Or choose another launcher (`launcher` in .asterism/config.json: claude-bg or tmux)." if required else ""
    var = next((v for v in ORCA_VARS if os.environ.get(v)), None)
    if var:
        cmd = os.environ[var]
        path = _which(cmd)
        if path is None:
            return item(MISSING, "`%s` (from %s) is not an executable file" % (cmd, var),
                        "Point %s at the Orca CLI, for example `export ORCA_CLI_COMMAND=%s`.%s"
                        % (var, ORCA_IDE, other))
        if _is_screen_reader(path):
            return item(MISSING if required else WARNING,
                        "%s (from %s) is the GNOME Orca screen reader, not the Orca CLI; it was not run" % (path, var),
                        "Point %s at the Orca CLI, for example `export ORCA_CLI_COMMAND=%s`. Running the screen "
                        "reader starts speech on the desktop.%s" % (var, ORCA_IDE, other))
        return item(READY, "%s (from %s)" % (path, var))
    path = _which(ORCA_IDE)
    used = core.tool("orca")                     # what the launchers would run; never executed here
    if used == ORCA_IDE:
        if path is None:
            return item(MISSING, "`%s` was not found, and ORCA_CLI_COMMAND is not set" % ORCA_IDE,
                        "Install Orca, or set ORCA_CLI_COMMAND to its CLI.%s" % other)
        if _is_screen_reader(path):
            return item(MISSING if required else WARNING,
                        "%s is the GNOME Orca screen reader, not the Orca CLI; it was not run" % path,
                        "Set ORCA_CLI_COMMAND to the Orca CLI.%s" % other)
        return item(READY, "%s (`%s` on PATH)" % (path, ORCA_IDE))
    # Defensive: core.tool falls back to `orca-ide`; if it ever returned another bare name, say what that is.
    used_path = _which(used)
    if used_path is None:
        reach = "which is not on PATH"
    elif _is_screen_reader(used_path):
        reach = "which is %s here: the GNOME Orca screen reader, not the Orca CLI" % used_path
    else:
        reach = "which is %s here; it was not run, so what it is is not known" % used_path
    observed = ("ORCA_CLI_COMMAND is not set, so the launchers would run the bare name `%s`, %s. %s"
                % (used, reach, "The Orca CLI is at %s." % path if path else "`%s` is not on PATH either." % ORCA_IDE))
    if path:
        fix = ("Run `export ORCA_CLI_COMMAND=%s` in the shell that starts the sessions.%s" % (path, other))
    else:
        fix = "Install Orca and set ORCA_CLI_COMMAND to its CLI.%s" % other
    if required or (path is None and used_path is None):
        return item(MISSING, observed, fix)
    return item(WARNING, observed, fix)


def _tmux(uses) -> dict:
    users = (uses or {}).get("tmux") or []
    if uses is None:
        note = "Only the tmux launcher needs it."
    elif users:
        note = "Needed here: the tmux launcher opens %s." % ", ".join(users)
    else:
        note = "Not needed here: no position uses the tmux launcher."
    path = _which(core.tool("tmux"))
    return _item("optional", "tmux", "tmux", READY if path else MISSING, path or "not found",
                 required=bool(users), note=note,
                 fix="Install tmux, for example `sudo dnf install tmux`%s."
                     % (", or choose another launcher for these positions" if users else ""))


def _gh() -> dict:
    path = _which(core.tool("gh"))
    note = "Only `asterism issue send` uses it; without it a report is filed by hand in the browser."
    if path:
        note += " Whether it is logged in was not checked, because that asks GitHub."
    return _item("optional", "gh", "GitHub CLI (gh)", READY if path else MISSING, path or "not found",
                 required=False, note=note,
                 fix="Install the GitHub CLI, for example `sudo dnf install gh`, and log in yourself with "
                     "`gh auth login`.")


def _systemd() -> dict:
    note = ("Only the optional monitor unit (systemd/asterism-monitor@.service) needs it; `asterism monitor "
            "start` works without it.")
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()
    sock = os.path.join(runtime, "systemd", "private")
    try:
        live = stat.S_ISSOCK(os.stat(sock).st_mode)
    except OSError:
        live = False
    if _which("systemctl") is None:
        seen = "no `systemctl` on PATH"
    elif not live:
        seen = "no user manager socket at %s" % sock
    else:
        return _item("optional", "systemd", "systemd user session", READY, "user manager socket at %s" % sock,
                     required=False, note=note)
    return _item("optional", "systemd", "systemd user session", MISSING, seen, required=False, note=note,
                 fix="Use a login session that has a systemd user manager, or start the monitor with "
                     "`asterism monitor start` instead.")


def components(uses=None) -> list:
    """uses: None when no project is checked, otherwise {launcher: [positions it opens]}."""
    return [_orca(uses), _tmux(uses), _gh(), _systemd()]


# ---- project --------------------------------------------------------------

def _waiter_timeout():
    """The shortest timeout of the mail waiter hooks in hooks/hooks.json, or None when it cannot be read."""
    value, _ = _read_json(core.PACKAGE_ROOT / "hooks" / "hooks.json")
    try:
        found = [h["timeout"] for groups in value["hooks"].values() for g in groups for h in g["hooks"]
                 if h.get("asyncRewake")]
    except (AttributeError, KeyError, TypeError):
        return None
    found = [t for t in found if isinstance(t, (int, float)) and not isinstance(t, bool)]
    return min(found) if found else None


def config_problems(cfg: dict):
    """(problems, unknown keys) of the content of config.json. Only keys that are present are judged."""
    def number(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    def whole(v):
        return isinstance(v, int) and not isinstance(v, bool)

    def positive(v):
        return number(v) and v > 0

    rules = {
        "retire_pct": (lambda v: number(v) and 0 < v <= 100, "a number above 0 and at most 100"),
        "context_limit_tokens": (lambda v: v is None or (whole(v) and v >= 0), "empty (null) or a whole number"),
        "launcher": (lambda v: isinstance(v, str) and v in _CONFIG_LAUNCHERS,
                     "one of %s" % ", ".join(_CONFIG_LAUNCHERS)),
        "ack_timeout_seconds": (positive, "a positive number"),
        "max_attempts": (lambda v: whole(v) and v >= 1, "a whole number, 1 or more"),
        "wait_poll_seconds": (positive, "a positive number"),
        "wait_max_seconds": (positive, "a positive number"),
        "monitor_interval_seconds": (positive, "a positive number"),
        "close_delay_seconds": (lambda v: number(v) and v >= 0, "a number, 0 or more"),
        "spawn_retry_seconds": (positive, "a positive number"),
        "spawn_max_attempts": (lambda v: whole(v) and v >= 1, "a whole number, 1 or more"),
        "launcher_fallback": (lambda v: isinstance(v, str) and v in core.LAUNCHER_FALLBACKS,
                              "one of %s" % ", ".join(core.LAUNCHER_FALLBACKS)),
        "unattended_prompts": (lambda v: isinstance(v, str) and v in core.UNATTENDED_PROMPTS,
                               "one of %s" % ", ".join(core.UNATTENDED_PROMPTS)),
        "monitor_autostart": (lambda v: isinstance(v, bool), "true or false"),
        "monitor_idle_seconds": (positive, "a positive number"),
        "assistant_continue": (lambda v: isinstance(v, str) and v in core.ASSISTANT_CONTINUE,
                               "one of %s" % ", ".join(core.ASSISTANT_CONTINUE)),
        "assistant_view": (lambda v: isinstance(v, str) and v in core.ASSISTANT_VIEWS,
                           "one of %s" % ", ".join(core.ASSISTANT_VIEWS)),
        "handover_wait_seconds": (positive, "a positive number"),
        "mcp": (lambda v: isinstance(v, bool), "true or false"),
    }
    problems = ["`%s` must be %s, not %s" % (key, want, json.dumps(cfg[key], ensure_ascii=True)[:40])
                for key, (ok, want) in rules.items() if key in cfg and not ok(cfg[key])]
    limit = _waiter_timeout()
    if limit is not None and positive(cfg.get("wait_max_seconds")) and cfg["wait_max_seconds"] >= limit:
        problems.append("`wait_max_seconds` must stay below the %s seconds the mail waiter hook is given in "
                        "hooks/hooks.json" % limit)
    return problems, sorted(k for k in cfg if k not in core.DEFAULT_CONFIG)


def _table(root, init_fix):
    """(check, table or None)."""
    path = root / core.table_name()
    name = "Position table"
    repair = "Correct %s, then run `asterism table check`." % core.table_name()
    if not path.is_file():
        return _item("project", "table", name, MISSING, "%s does not exist" % path, fix=init_fix), None
    try:
        tbl = table_mod.load(root)
    except AsterismError as e:
        return _item("project", "table", name, MISSING, str(e), fix=repair), None
    except (OSError, UnicodeDecodeError) as e:
        return _item("project", "table", name, MISSING, "%s cannot be read (%s)" % (path, type(e).__name__),
                     fix=repair), None
    problems = tbl.problems()
    if problems:
        return _item("project", "table", name, MISSING,
                     "%d problem(s) in %s: %s" % (len(problems), path, "; ".join(problems)), fix=repair), tbl
    return _item("project", "table", name, READY,
                 "%s, %d positions: %s" % (path, len(tbl.positions), ", ".join(tbl.positions))), tbl


def _config(st, init_fix) -> dict:
    path = st / "config.json"
    name = "config.json"
    value, why = _read_json(path)
    if why == "does not exist":
        return _item("project", "config", name, MISSING, "%s does not exist" % path, fix=init_fix)
    if why or not isinstance(value, dict):
        return _item("project", "config", name, MISSING, "%s %s" % (path, why or "is not a JSON object"),
                     note="Asterism reads a file it cannot parse as if it were empty and uses its defaults.",
                     fix="Correct the file, or delete it and run `asterism init` to get the default again.")
    problems, unknown = config_problems(value)
    if problems:
        return _item("project", "config", name, MISSING, "; ".join(problems), fix="Correct these keys in %s." % path)
    cfg = dict(core.DEFAULT_CONFIG, **value)
    seen = "launcher %s, retire at %s%%, MCP %s" % (cfg["launcher"], cfg["retire_pct"], "on" if cfg["mcp"] else "off")
    if unknown:
        return _item("project", "config", name, WARNING, "%s; unknown key(s): %s" % (seen, ", ".join(unknown)),
                     note="An unknown key is ignored; it may be a misspelled one.",
                     fix="Remove or correct these keys in %s." % path)
    return _item("project", "config", name, READY, seen)


def _settings(st, init_fix) -> dict:
    path = st / "claude-settings.json"
    name = "claude-settings.json"
    value, why = _read_json(path)
    if why == "does not exist":
        return _item("project", "claude-settings", name, MISSING, "%s does not exist" % path, fix=init_fix)
    if why or not isinstance(value, dict):
        return _item("project", "claude-settings", name, MISSING,
                     "%s %s" % (path, why or "is not a JSON object"),
                     fix="Correct the file, or delete it and run `asterism init` to get the default again.")
    perms = value.get("permissions")
    problems = []
    if "env" in value and not isinstance(value["env"], dict):
        problems.append("`env` must be an object")
    if "permissions" in value and not isinstance(perms, dict):
        problems.append("`permissions` must be an object")
    allow = perms.get("allow") if isinstance(perms, dict) else None
    if allow is not None and not isinstance(allow, list):
        problems.append("`permissions.allow` must be a list")
    if isinstance(perms, dict) and "denyInsteadOfPrompting" in perms \
            and not isinstance(perms["denyInsteadOfPrompting"], bool):
        problems.append("`permissions.denyInsteadOfPrompting` must be true or false")
    if problems:
        return _item("project", "claude-settings", name, MISSING, "; ".join(problems),
                     fix="Correct these keys in %s." % path)
    if not any(isinstance(rule, str) and rule.startswith("Bash(asterism") for rule in allow or []):
        return _item("project", "claude-settings", name, WARNING, "valid, but `Bash(asterism *)` is not allowed",
                     note="Every position session gets this file through `--settings`. Without the rule a "
                          "session asks before each `asterism` command, unless its permission mode allows it, "
                          "and an unattended session stops there.",
                     fix='Add "Bash(asterism *)" to `permissions.allow` in %s, or make sure the permission mode '
                         "covers it." % path)
    return _item("project", "claude-settings", name, READY, "valid; allows `Bash(asterism *)`")


def _ignored(st, init_fix) -> dict:
    path = st / ".gitignore"
    name = "Runtime state ignored"
    # issues/ is left out: .asterism/issues/ ignores itself with its own .gitignore (design notes, 11.4)
    need = [line for line in core.STATE_GITIGNORE.splitlines()
            if line and not line.startswith("#") and line != "issues/"]
    try:
        have = set(line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    except FileNotFoundError:
        return _item("project", "gitignore", name, MISSING, "%s does not exist" % path, fix=init_fix)
    except (OSError, UnicodeDecodeError) as e:
        return _item("project", "gitignore", name, MISSING, "%s cannot be read (%s)" % (path, type(e).__name__),
                     fix="Make the file readable.")
    lacking = [line for line in need if line not in have]
    if lacking:
        return _item("project", "gitignore", name, MISSING, "%s does not ignore: %s" % (path, ", ".join(lacking)),
                     fix="Add these lines to %s (`asterism init` never rewrites an existing file): %s"
                         % (path, " ".join(lacking)))
    return _item("project", "gitignore", name, READY, "%s ignores %s" % (path, ", ".join(need)))


def _trust(root) -> dict:
    """Whether the project's workspace was trusted. Sessions that scripts start cannot answer the trust
    prompt: `claude --bg` refuses an untrusted workspace, and an interactive session waits at the prompt.
    Decided by the documented rule, see trust_record."""
    name, config = "Workspace trust", core.claude_config_path()
    repo = repository_root(root)
    keyed = repo if repo is not None else Path(os.path.realpath(str(root)))
    where = shlex.quote(str(root))
    once = ("Run `claude` in %s once, accept the trust prompt and exit. `doctor` never accepts it and never "
            "writes %s." % (where, config))
    refuses = ("`claude --bg` refuses to start a session in a workspace that was never trusted (measured on "
               "Claude Code 2.1.352), and an interactive session waits at the trust prompt, which a session "
               "started by a script cannot answer.")
    in_repo = ("Inside a git repository Claude Code keys trust on the repository root, here %s, and that "
               "covers the whole repository except repositories nested in it." % keyed)
    state, found = trust_record(root)
    if state == "own":
        if repo is not None and str(repo) != os.path.realpath(str(root)):
            return _item("project", "workspace-trust", name, READY,
                         "Claude Code has a trust record for %s, the root of the git repository the project is "
                         "in (in %s)" % (found, config), note=in_repo)
        return _item("project", "workspace-trust", name, READY, "Claude Code has a trust record for %s (in %s)"
                     % (found, config))
    if state == "above":
        return _item("project", "workspace-trust", name, READY,
                     "Claude Code has a trust record for %s, a folder above the project (in %s)" % (found, config),
                     note="The project is not inside a git repository. There the trust of a folder covers its "
                          "subfolders, except git repositories nested in it.")
    if state == "below":
        return _item("project", "workspace-trust", name, WARNING,
                     "no trust record for the repository root %s; the project folder %s has one" % (keyed, found),
                     note="%s Whether a record for a folder below the root is honored could not be established "
                          "by reading." % in_repo,
                     fix="To be sure, run `claude` in %s once: when it shows no trust prompt, the workspace is "
                         "trusted; when it does, accept it." % where)
    if state == "home":
        return _item("project", "workspace-trust", name, MISSING,
                     "%s is the home directory, and Claude Code never saves trust for it" % found,
                     note="`claude --bg` refuses to start a session in a workspace that is not trusted.",
                     fix="Use a project directory below the home directory as the project root.")
    if state == "outside":
        return _item("project", "workspace-trust", name, MISSING,
                     "no trust record for the repository root %s in %s; the one for %s, a folder above the "
                     "repository, does not cover it" % (keyed, config, found),
                     note="%s %s" % (in_repo, refuses), fix=once)
    if state == "none":
        if repo is not None:
            return _item("project", "workspace-trust", name, MISSING,
                         "no trust record for the repository root %s in %s" % (keyed, config),
                         note="%s %s" % (in_repo, refuses), fix=once)
        return _item("project", "workspace-trust", name, MISSING,
                     "no trust record for %s or a folder above it in %s" % (root, config), note=refuses, fix=once)
    return _item("project", "workspace-trust", name, WARNING,
                 "could not be established: %s %s" % (config, found),
                 note="Claude Code records there which workspaces were trusted. `claude --bg` refuses to start "
                      "a session in a workspace that was never trusted.",
                 fix="If the project was never opened in Claude Code: %s%s" % (once[0].lower(), once[1:]))


def _fallback(root, uses, cfg) -> dict:
    """What starts a position's sessions when its own launcher cannot here (docs/design.md 3.7)."""
    name = "Launcher fallback"
    others = sorted(n for n in (uses or {}) if n != "claude-bg")
    causes = ("Orca knows no workspace that is the project or contains it, or Orca or tmux is missing or not "
              "running. An untrusted workspace has no fallback: only you can accept the trust prompt.")
    if cfg.get("launcher_fallback") == "none":
        if not others:
            return _item("project", "launcher-fallback", name, READY,
                         "off (`launcher_fallback` is `none`); every position starts with claude-bg anyway",
                         required=False)
        return _item("project", "launcher-fallback", name, WARNING,
                     "off (`launcher_fallback` is `none`): when %s cannot start a session, the mail waits until "
                     "it can" % " or ".join(others), required=False,
                     note="Without a fallback somebody has to fix the launcher before the position's work goes on.",
                     fix="Set `launcher_fallback` to `claude-bg` in %s, or leave the key out."
                         % (core.state(root) / "config.json"))
    if not others:
        return _item("project", "launcher-fallback", name, READY,
                     "not needed: every position starts with claude-bg", required=False)
    return _item("project", "launcher-fallback", name, READY,
                 "; ".join("%s falls back to claude-bg (%s)" % (n, ", ".join(uses[n])) for n in others),
                 required=False,
                 note="Used when the launcher cannot start a session for a reason claude-bg does not share: %s "
                      "The assistant is told once, and the launcher is tried again at every start." % causes)


def _unattended(root, cfg) -> dict:
    """What a position session does where a permission prompt would appear (docs/design.md 6)."""
    name = "Unattended prompts"
    how = launchers.unattended(root, cfg)
    said = ("`permissions.denyInsteadOfPrompting` in %s" % (core.state(root) / "claude-settings.json")
            if how["source"] == "claude-settings.json" else "`unattended_prompts` in %s"
            % (core.state(root) / "config.json"))
    if how["mode"] == "deny":
        return _item("project", "unattended-prompts", name, READY,
                     "refused, not asked (%s): a position session never waits at a permission prompt" % said,
                     required=False,
                     note="A call that would prompt is refused, and the session is told to go on without it or "
                          "to tell its superior by mail what it needs; when it does neither, its superior is "
                          "told for it. Nothing is granted by this. The assistant and every session you open "
                          "yourself keep their prompts. Measured with real background sessions on Claude Code "
                          "2.1.352 (docs/design.md 9.4).")
    return _item("project", "unattended-prompts", name, WARNING,
                 "asked (%s): a position session waits at a permission prompt until somebody answers" % said,
                 required=False,
                 note="Nobody watches a position session, so the chain stops there. `asterism hr sync` tells the "
                      "session's superior when `claude agents` lists it as waiting.",
                 fix="Set `unattended_prompts` to `deny` in %s (or leave it out), and remove "
                     "`permissions.denyInsteadOfPrompting: false` from claude-settings.json if it is there. "
                     "Or allow what the sessions need in claude-settings.json." % (core.state(root) / "config.json"))


def _orca_workspace(root, uses):
    """The orca-tab launcher opens its tab in a workspace Orca knows: the project itself, or the workspace
    that contains it. Only the Orca CLI can tell whether there is one, and doctor never executes it, so this
    is a warning that says so, never ready. None when no position opens in an Orca tab."""
    users = (uses or {}).get("orca-tab")
    if not users:
        return None
    return _item("project", "orca-workspace", "Orca workspace", WARNING,
                 "not checked: whether Orca knows a workspace that is %s or contains it" % root, required=False,
                 note="The orca-tab launcher opens %s in an Orca tab: in the project when Orca knows it as a "
                      "workspace, otherwise in the workspace that contains it, with the session started in the "
                      "project folder. Orca answers `selector_not_found` when there is neither, and the session "
                      "then starts with the fallback launcher. Only the Orca CLI can tell which it is, and "
                      "`doctor` never executes it; the launcher asks it when it opens a tab." % ", ".join(users),
                 fix="To see for yourself, run `%s worktree current` in the project folder: it names the "
                     "workspace that contains it, or says that none does. Then add the project, or a folder "
                     "above it, to Orca. Or choose another launcher: claude-bg or tmux." % ORCA_IDE)


def _uses(root, tbl):
    """({launcher: [positions]}, whether any of them came from `auto`) for the positions scripts spawn,
    as resolved in the environment of this command."""
    cfg = core.load_config(root)
    uses, auto = {}, False
    for pos in tbl.positions.values():
        if pos.is_system or pos.launcher in ("script", "current"):
            continue
        uses.setdefault(launchers.choose(root, pos, cfg), []).append(pos.name)
        auto = auto or (pos.launcher not in launchers.NAMES and cfg.get("launcher") not in launchers.NAMES)
    return uses, auto


def project(root):
    """(checks, {launcher: [positions]}) for the project at root."""
    root = Path(root)
    st = core.state(root)
    init_fix = "Run `asterism init --root %s`; it creates what is missing and overwrites nothing." % shlex.quote(str(root))
    out = []
    check, tbl = _table(root, init_fix)
    out.append(check)
    if not st.is_dir():
        out.append(_item("project", "state-dir", "State directory", MISSING, "%s does not exist" % st, fix=init_fix))
    elif not os.access(st, os.W_OK | os.X_OK):
        out.append(_item("project", "state-dir", "State directory", MISSING, "%s is not writable" % st,
                         fix="Give this user write access to %s." % st))
    else:
        out.append(_item("project", "state-dir", "State directory", READY, str(st)))
    out.append(_config(st, init_fix))
    out.append(_settings(st, init_fix))
    if tbl is None:
        out.append(_item("project", "mailboxes", "Mailboxes", MISSING,
                         "not checked: the position table could not be read",
                         fix="Correct the position table first, then run `asterism init`."))
        uses, auto = {}, False
    else:
        without = [name for name in tbl.positions
                   if not all((st / "mail" / name / b).is_dir() for b in mailbox.BOXES)]
        if without:
            out.append(_item("project", "mailboxes", "Mailboxes", MISSING,
                             "no complete mailbox for: %s" % ", ".join(without), fix=init_fix))
        else:
            out.append(_item("project", "mailboxes", "Mailboxes", READY,
                             "one for each of the %d positions, under %s" % (len(tbl.positions), st / "mail")))
        uses, auto = _uses(root, tbl)
    out.append(_ignored(st, init_fix))
    if tbl is not None:
        seen = "; ".join("%s: %s" % (name, ", ".join(uses[name])) for name in sorted(uses))
        note = None
        if auto:
            here = ("a background session, where inherited Orca markers do not count, so claude-bg"
                    if os.environ.get("CLAUDE_JOB_DIR") else
                    "inside Orca, so orca-tab" if in_orca() else "not inside Orca, so claude-bg")
            note = ("`auto` was resolved for the environment of this command, which is %s. A session started "
                    "elsewhere resolves it for its own environment." % here)
        out.append(_item("project", "launchers", "Launchers in use", READY,
                         seen or "no position is spawned by scripts", required=False, note=note))
        cfg = core.load_config(root)
        out.append(_fallback(root, uses, cfg))
        out.append(_unattended(root, cfg))
    out.append(_trust(root))
    workspace = _orca_workspace(root, uses)
    if workspace:
        out.append(workspace)
    repo = repository_root(root)
    if repo is not None:
        out.append(_item("project", "git-repository", "Git repository", READY, str(repo), required=False))
    else:
        out.append(_item("project", "git-repository", "Git repository", WARNING,
                         "%s is not inside a git repository" % root, required=False,
                         note="Background sessions (`claude --bg`) move into a git worktree of the project "
                              "before they change files; what they do outside a repository was not verified.",
                         fix="If position sessions are to change files, put the project under git (`git init`)."))
    return out, uses


# ---- the whole run --------------------------------------------------------

def locate(root=None):
    """(project root or None, where it came from): --root, then ASTERISM_ROOT, then the nearest position
    table from the current directory upward. A root that was named is checked even when it holds nothing."""
    if root:
        return Path(os.path.abspath(root)), "--root"
    if os.environ.get("ASTERISM_ROOT"):
        return Path(os.path.abspath(os.environ["ASTERISM_ROOT"])), "ASTERISM_ROOT"
    found = core.find_root()
    return (Path(found), "the current directory") if found is not None else (None, None)


def run(root=None) -> dict:
    """Run every check and return the report. Read-only."""
    proj, source = locate(root)
    checks = environment()
    rows, uses = project(proj) if proj is not None else ([], None)
    checks += components(uses) + rows
    return {
        "asterism": core.VERSION,
        "ready": not any(c["required"] and c["status"] == MISSING for c in checks),
        "project": str(proj) if proj is not None else None,
        "project_source": source,
        "missing": [c["id"] for c in checks if c["required"] and c["status"] == MISSING],
        "warnings": [c["id"] for c in checks if c["status"] == WARNING],
        "optional_missing": [c["id"] for c in checks if not c["required"] and c["status"] == MISSING],
        "checks": checks,
    }


def _lines(check: dict) -> list:
    head = "  %-8s %-9s %-22s " % (check["status"], "required" if check["required"] else "optional", check["name"])
    out = [head + check["observed"]]
    pad = " " * len(head)
    if check["note"]:
        out.append(pad + check["note"])
    if check["fix"]:
        out.append(pad + "fix: " + check["fix"])
    return out


def verdict(report: dict) -> str:
    names = {c["id"]: c["name"] for c in report["checks"]}
    if not report["ready"]:
        return "NOT READY. Required and missing: %s." % ", ".join(names[i] for i in report["missing"])
    scope = ("this machine and the project at %s" % report["project"] if report["project"]
             else "this machine; no project was checked")
    return ("ready (%s). No required check is missing: %d checks, %d warning(s), %d optional and missing."
            % (scope, len(report["checks"]), len(report["warnings"]), len(report["optional_missing"])))


def render(report: dict) -> str:
    """The full report as text."""
    lines = ["Asterism %s doctor: can Asterism's expected behavior run here?" % report["asterism"], ""]
    for group, title in GROUPS:
        rows = [c for c in report["checks"] if c["group"] == group]
        if group == "project" and report["project"]:
            title = "Project %s (from %s)" % (report["project"], report["project_source"])
        lines.append(title)
        if group == "project" and not report["project"]:
            lines.append("  not checked: no %s was found from the current directory upward. Run `asterism doctor` "
                         "in a project root, or with --root, to check a project as well." % core.table_name())
        for check in rows:
            lines += _lines(check)
        lines.append("")
    lines.append("Result: " + verdict(report))
    return "\n".join(lines)


def brief(report: dict) -> str:
    """The summary `asterism init` prints: the result, and every check that needs attention."""
    lines = ["Doctor: " + verdict(report)]
    for check in report["checks"]:
        if check["status"] == WARNING or (check["status"] == MISSING and check["required"]):
            lines += _lines(check)
    lines.append("`asterism doctor` lists every check; its exit code is 0 only when the result is ready.")
    return "\n".join(lines)
