"""Context usage. Retirement rule: usage reaches the threshold, or a compaction has happened."""
from __future__ import annotations

import json
import os
import time

from . import core

TAIL_BYTES = 512 * 1024
STATUSLINE_FRESH_SECONDS = 600


SETTLE_SECONDS = 1.0              # how long the Stop hook waits for the transcript to have the turn's last request
SETTLE_STEP = 0.02


def last_request(path):
    """(input tokens of the last main-conversation assistant record in the transcript, whether that record is
    the turn's last request), or (None, False) when there is none.

    Claude Code writes the transcript asynchronously, so when a hook runs it may not have the most recent
    messages yet [docs: hooks, "Common input fields"]. Measured on 2.1.352 (docs/design.md 9.5): when the
    Stop hook starts, the record of the turn's last request is not in the file, and it arrives 70 to 90
    milliseconds later; what the file ends with until then is the request before it, or the previous turn.
    A request is in the file when an assistant record follows the last user record: every request answers
    a prompt or a tool result, both of which are user records."""
    if not path:
        return None, False
    path = os.path.expanduser(str(path))
    try:
        size = os.path.getsize(path)
    except OSError:
        return None, False

    def scan(offset):
        with open(path, "rb") as f:
            f.seek(offset)
            lines = f.read().split(b"\n")
        if offset:
            lines = lines[1:]          # the first line may be cut in half
        newer = False                  # whether a user record follows the record that is looked at
        for raw in reversed(lines):
            if b'"usage"' not in raw and b'"user"' not in raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue
            if rec.get("type") == "user":
                newer = True
                continue
            if rec.get("type") != "assistant":
                continue
            usage = (rec.get("message") or {}).get("usage") or {}
            total = sum(int(usage.get(k) or 0) for k in
                        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if total:
                return total, not newer
        return None, False

    found = scan(max(0, size - TAIL_BYTES))
    if found[0] is None and size > TAIL_BYTES:
        found = scan(0)
    return found


def transcript_reading(path, settle=0.0):
    """last_request, waiting up to `settle` seconds for the turn's last request to be in the file. Returns
    (tokens, whether they are that request's). Without it after the wait, the tokens are those of the
    request before: at most one request behind."""
    tokens, whole = last_request(path)
    if not path or not os.path.exists(os.path.expanduser(str(path))):
        return tokens, whole                     # no transcript to wait for
    deadline = time.time() + float(settle or 0)
    while not whole and time.time() < deadline:  # (a first turn of one request: no assistant record at all yet)
        time.sleep(SETTLE_STEP)
        tokens, whole = last_request(path)
    return tokens, whole


def transcript_tokens(path):
    """Total input tokens of the last main-conversation assistant record in the transcript, or None."""
    return last_request(path)[0]


def limit_tokens(cfg: dict, hook_input: dict):
    """Denominator of the 80% rule: the auto-compact window. The order is in docs/design.md 2.2."""
    if cfg.get("context_limit_tokens"):
        return int(cfg["context_limit_tokens"])
    env = (os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW") or "").strip().lower()
    if env:
        try:
            mult = 1000 if env.endswith("k") else 1000000 if env.endswith("m") else 1
            return int(float(env.rstrip("km")) * mult)
        except ValueError:
            pass
    window = ((hook_input or {}).get("context_window") or {}).get("context_window_size")
    if not window:
        return None
    return 400000 if int(window) >= 1000000 else int(window)


def record_statusline(root, data: dict):
    """Optional: once the user wires `asterism statusline` into their status line, record the usage
    percentage that Claude Code computed itself."""
    sid = data.get("session_id")
    pct = (data.get("context_window") or {}).get("used_percentage")
    if sid and pct is not None:
        core.write_json(core.run_dir(root) / ("ctx-%s.json" % sid), {"pct": float(pct), "ts": core.now_ts()})
    return sid, pct


def reading(root, cfg: dict, sid: str, hook_input: dict, settle=0.0):
    """Returns (tokens, denominator, percentage, whole). Whatever cannot be computed is None. `whole` says
    whether the tokens are those of the turn's last request (transcript_reading); with settle, the Stop
    hook waits that long for the transcript to have it."""
    rec = core.read_json(core.run_dir(root) / ("ctx-%s.json" % sid))
    tokens, whole = transcript_reading((hook_input or {}).get("transcript_path"), settle)
    limit = limit_tokens(cfg, hook_input)
    if rec and core.now_ts() - float(rec.get("ts") or 0) < STATUSLINE_FRESH_SECONDS:
        return tokens, limit, float(rec["pct"]), whole
    if tokens is None or not limit:
        return tokens, limit, None, whole
    return tokens, limit, round(tokens * 100.0 / limit, 1), whole


def usage(root, cfg: dict, sid: str, hook_input: dict):
    """Returns (tokens, denominator, percentage). Whatever cannot be computed is None."""
    return reading(root, cfg, sid, hook_input)[:3]
