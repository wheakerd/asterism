"""The position table: a Markdown table in the project root, the single source of position definitions."""
from __future__ import annotations

import re
from pathlib import Path

from . import core
from .core import AsterismError

COLUMNS = ["Position", "Kind", "Reports to", "Duties", "Max sessions", "After task", "Reuse", "Launcher",
           "Permission mode", "Model"]
KINDS = {"built-in", "added", "system"}
AFTER = {"close", "keep"}
REUSE = {"resume", "new"}
LAUNCHERS = {"auto", "claude-bg", "orca-tab", "tmux", "current", "script"}
MODES = {"default", "acceptEdits", "plan", "auto", "dontAsk", "bypassPermissions", "manual"}
_NAME_RE = re.compile(r"^[^\s|/\\]+$")


class Position:
    def __init__(self, row: dict):
        self.name = row["Position"]
        self.kind = row.get("Kind") or "added"
        self.parent = row.get("Reports to")
        self.duty = row.get("Duties") or ""
        cap = row.get("Max sessions")
        self.cap = int(cap) if cap not in (None, "") else None  # None means unlimited
        self.after = row.get("After task") or "close"
        self.reuse = row.get("Reuse") or "resume"
        self.launcher = row.get("Launcher") or "auto"
        self.mode = row.get("Permission mode")
        self.model = row.get("Model")

    @property
    def is_system(self) -> bool:
        return self.kind == "system"

    def to_dict(self) -> dict:
        return {"position": self.name, "kind": self.kind, "reports_to": self.parent, "duties": self.duty,
                "max_sessions": self.cap, "after_task": self.after, "reuse": self.reuse,
                "launcher": self.launcher, "permission_mode": self.mode, "model": self.model}


def _cells(line: str):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_sep(line: str) -> bool:
    return bool(re.match(r"^\s*\|?\s*:?-{3,}", line))


class Table:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.positions = {}
        self._last_row_line = None
        self._load()

    def _load(self):
        if not self.path.exists():
            raise AsterismError("The position table does not exist: %s" % self.path)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        header = None
        for i, line in enumerate(lines):
            if header is None:
                if line.lstrip().startswith("|") and "Position" in _cells(line):
                    header = _cells(line)
                continue
            if _is_sep(line):
                continue
            if not line.lstrip().startswith("|"):
                if self.positions:
                    break
                continue
            cells = _cells(line)
            row = {}
            for k, v in zip(header, cells):
                row[k] = None if v in ("", "-") else v
            if not row.get("Position"):
                continue
            if row["Position"] in self.positions:
                raise AsterismError("Duplicate position in the position table: %s" % row["Position"])
            try:
                self.positions[row["Position"]] = Position(row)
            except ValueError:
                raise AsterismError("Max sessions of position %s is not an integer" % row["Position"])
            self._last_row_line = i
        if header is None:
            raise AsterismError('No table with a "Position" header column found in %s' % self.path)
        self._header = header

    def get(self, name: str) -> Position:
        if name not in self.positions:
            raise AsterismError("No such position in the position table: %s (known: %s)"
                                % (name, ", ".join(self.positions)))
        return self.positions[name]

    def children(self, name: str):
        return [p for p in self.positions.values() if p.parent == name]

    def related(self, a: str, b: str) -> bool:
        """Whether a and b are direct superior and subordinate."""
        pa, pb = self.positions.get(a), self.positions.get(b)
        return bool(pa and pb and (pa.parent == b or pb.parent == a))

    def problems(self):
        out = []
        for p in self.positions.values():
            if not _NAME_RE.match(p.name):
                out.append("A position name cannot contain whitespace, a pipe or a slash: %r" % p.name)
            if p.kind not in KINDS:
                out.append("%s: Kind must be one of %s" % (p.name, ", ".join(sorted(KINDS))))
            if p.parent and p.parent != core.USER and p.parent not in self.positions:
                out.append("%s: superior %s is not in the table" % (p.name, p.parent))
            if p.after not in AFTER:
                out.append("%s: After task must be close or keep" % p.name)
            if p.reuse not in REUSE:
                out.append("%s: Reuse must be resume or new" % p.name)
            if p.launcher not in LAUNCHERS:
                out.append("%s: Launcher must be one of %s" % (p.name, ", ".join(sorted(LAUNCHERS))))
            if p.mode and p.mode not in MODES:
                out.append("%s: unknown permission mode %s" % (p.name, p.mode))
            if p.cap is not None and p.cap < 0:
                out.append("%s: Max sessions cannot be negative" % p.name)
        for name in (core.ASSISTANT, core.HR):
            if name not in self.positions:
                out.append("Missing built-in position: %s" % name)
        return out

    def add(self, name, parent, duty, cap=1, after="close", reuse="resume", launcher="auto",
            mode=None, model=None) -> Position:
        """Add a position: validate it, then append a row to the end of the table."""
        if name in self.positions:
            raise AsterismError("The position already exists: %s" % name)
        row = {"Position": name, "Kind": "added", "Reports to": parent, "Duties": duty,
               "Max sessions": None if cap is None else str(cap), "After task": after, "Reuse": reuse,
               "Launcher": launcher, "Permission mode": mode, "Model": model}
        pos = Position(row)
        self.positions[name] = pos
        probs = self.problems()
        if probs:
            del self.positions[name]
            raise AsterismError("The new position was rejected: " + "; ".join(probs))
        line = "| " + " | ".join((row.get(c) or "-") for c in self._header) + " |"
        with core.locked(self.path):
            lines = self.path.read_text(encoding="utf-8").splitlines()
            lines.insert(self._last_row_line + 1, line)
            core.atomic_write(self.path, "\n".join(lines) + "\n")
        self._last_row_line += 1
        return pos


def load(root) -> Table:
    return Table(Path(root) / core.table_name())
