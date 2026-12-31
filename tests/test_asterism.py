"""Automated tests for Asterism. claude, orca, tmux and gh are all stubs from tests/stubs/; no real session
starts, no issue is filed and nothing reaches the network."""
import contextlib
import io
import json
import os
import pty
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "lib"))

from asterism import (assistant, cli, core, courier, doctor, hooks, hr, issue, launchers,  # noqa: E402
                      lifecycle, mailbox, mcp_server, registry, table)

STUBS = HERE / "stubs"
ARTIFACTS = os.environ.get("ASTERISM_TEST_ARTIFACTS")   # optional directory: the QuickIssue tests leave examples there


class Base(unittest.TestCase):
    PROJECT = "proj"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asterism-test-"))
        self.root = self.tmp / self.PROJECT
        self.root.mkdir()
        self.log = self.tmp / "stub.log"
        self.state = self.tmp / "claude-sessions.json"      # the sessions the claude stub "runs"
        self.claude_config = self.tmp / "claude.json"       # stands in for Claude Code's own ~/.claude.json
        self.envs = {}                                      # session ID -> the environment its hooks run in
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CLAUDE", "ORCA_", "ASTERISM_", "TMUX", "STUB_"))}
        env.update(ASTERISM_ROOT=str(self.root), STUB_LOG=str(self.log), ASTERISM_SYNC_CLOSE="1",
                   ASTERISM_CLAUDE_BIN=str(STUBS / "claude"), ASTERISM_ORCA_BIN=str(STUBS / "orca"),
                   ASTERISM_TMUX_BIN=str(STUBS / "tmux"), ASTERISM_GH_BIN=str(STUBS / "gh"),
                   CLAUDE_PID=str(os.getpid()), STUB_STATE=str(self.state),
                   ASTERISM_CLAUDE_CONFIG=str(self.claude_config),
                   ASTERISM_CLAUDE_JOBS=str(self.tmp / "jobs"),       # stands in for Claude Code's own ~/.claude/jobs
                   ASTERISM_NO_MONITOR="1")               # no test leaves a monitor behind; MonitorAutostart lifts it
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.trust(self.root)                     # the user opened the project once and accepted the trust prompt
        self.assertEqual(self.run_cli("init", "--root", str(self.root))[0], 0)
        if self.log.exists():                     # init ends with the doctor checks, which run `claude --version`;
            self.log.unlink()                     # what the setup called is not part of any test

    # ---- helpers ----
    def run_cli(self, *argv, sid=None, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        env = dict(self.envs.get(sid, {}), CLAUDE_CODE_SESSION_ID=sid) if sid else {}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def trust(self, *paths, value=True, other=None):
        """Record in the stand-in for ~/.claude.json that these workspaces were trusted (or not)."""
        data = core.read_json(self.claude_config, None) or {"projects": {}, "oauthAccount": {"secret": "PLANTED"}}
        for p in paths:
            data["projects"][str(p)] = {"hasTrustDialogAccepted": value, "history": ["PLANTED"]}
        data.update(other or {})
        core.write_json(self.claude_config, data)

    def stub_sessions(self):
        """The background sessions the claude stub has started, as it keeps them."""
        return core.read_json(self.state, None) or []

    def hook(self, event, sid, position=None, env=None, **data):
        data.setdefault("session_id", sid)
        data.setdefault("cwd", str(self.root))
        out, err = io.StringIO(), io.StringIO()
        env = dict(self.envs.get(sid, {}), **(env or {}), CLAUDE_CODE_SESSION_ID=sid)
        if position:
            env["ASTERISM_POSITION"] = position
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = hooks.main(event, io.StringIO(json.dumps(data)))
        return rc, out.getvalue(), err.getvalue()

    def ends_turn(self, sid, **data):
        """The turn of a session ends for good. A position session that holds a task and has nothing on its
        way is kept going once by the Stop hook, to be told so; this is its turn ending again."""
        rc, out, err = self.hook("stop", sid, **data)
        if "nothing is on its way to this session" in out:
            rc, out, err = self.hook("stop", sid, **data)
        return rc, out, err

    def journal(self, event=None):
        """The lines of the project's journal, optionally those of one event."""
        path = self.root / ".asterism/journal.jsonl"
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [r for r in rows if event is None or r["event"] == event]

    def run_files(self, pattern="*"):
        """What is in .asterism/run/, by name."""
        return sorted(f.name for f in (self.root / ".asterism/run").glob(pattern))

    def calls(self, tool=None):
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        return [r for r in rows if tool is None or r["tool"] == tool]

    def assistant(self):
        sid = str(uuid.uuid4())
        self.hook("session-start", sid, source="startup")
        return sid

    def send(self, sid, to, subject="do one thing", body="body text", extra=()):
        rc, out, err = self.run_cli("mail", "send", "--to", to, "--subject", subject, "--body", body, *extra, sid=sid)
        self.assertEqual(rc, 0, err)
        return out.split()[1]                     # "Sent <id> -> ..."

    def only_session(self, position, states=("starting", "live")):
        rows = registry.sessions(self.root, position=position, states=states)
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def session_env(self, rec):
        """The environment a spawned session's hooks and Bash tool run in: the `env` block of the settings
        file it was started with and, in a background session only, CLAUDE_JOB_DIR."""
        env = dict(json.loads(Path(rec["settings"]).read_text(encoding="utf-8"))["env"])
        if rec.get("launcher") == "claude-bg":
            env["CLAUDE_JOB_DIR"] = "/home/someone/.claude/jobs/%s" % rec["handle"]
        return env

    def real_id(self, rec):
        """The session ID Claude Code gave a spawned session. An interactive session keeps the one it was
        told; the ID of a background session is the stub's own choice."""
        if rec.get("launcher") != "claude-bg":
            return rec["id"]
        name = launchers.session_name(rec["position"], rec["spawn"])
        return [s["sessionId"] for s in self.stub_sessions() if s["name"] == name and s.get("running")][-1]

    def first_prompt(self, sid):
        """The prompt the claude stub was given for a session it started or continued, or None."""
        rows = [s for s in self.stub_sessions() if s["sessionId"] == sid]
        return rows[-1].get("prompt") if rows else None

    def prompted(self, sid):
        """What Claude Code does right after a session's SessionStart (measured, docs/design.md 9.5): the
        prompt the session was started with goes through UserPromptSubmit, like one a user types. No hook
        of Asterism's may refuse it: version 0.7.0 refused the first prompt of an assistant that was
        continued in place, and the suite did not see it, because nothing sent that prompt to the hook."""
        prompt = self.first_prompt(sid)
        if prompt:
            out = self.hook("prompt-submit", sid, prompt=prompt)[1]
            self.assertNotIn('"decision": "block"', out, "the session's own first prompt was refused")

    def boot(self, position):
        """Let a freshly spawned position session "start": simulate its SessionStart, under the session ID
        and in the environment a real one would have, and the first prompt that follows it."""
        s = self.only_session(position, states=("starting",))
        sid = self.real_id(s)
        self.envs[sid] = self.session_env(s)
        rc, out, _ = self.hook("session-start", sid, source="startup")
        self.assertEqual(rc, 0)
        self.prompted(sid)
        return sid, out

    def bg_assistant(self, boot=True):
        """The assistant as a background session, the way `asterism assistant start --no-attach` starts it.
        Returns its session ID. With boot, its SessionStart has arrived as well."""
        self.assertEqual(assistant.start(self.root, attach=False, say=lambda text: None, terminal=False), 0)
        rec = assistant.holder(self.root)
        self.envs[rec["id"]] = self.session_env(rec)
        if boot:
            self.hook("session-start", rec["id"], source="startup")
        return rec["id"]

    def transcript(self, tokens):
        p = self.tmp / ("t-%s.jsonl" % uuid.uuid4().hex)
        rows = [{"type": "user", "message": {"content": "hi"}},
                {"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 999999}}},
                {"type": "assistant", "message": {"usage": {
                    "input_tokens": 10, "cache_creation_input_tokens": 90, "cache_read_input_tokens": tokens - 100}}}]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return str(p)


class InitAndTable(Base):
    def test_init_places_table_and_state_without_overwriting(self):
        tbl = self.root / core.TABLE_NAME
        self.assertTrue(tbl.exists())
        for name in (".gitignore", "config.json", "claude-settings.json"):
            self.assertTrue((self.root / ".asterism" / name).exists(), name)
        self.assertTrue((self.root / ".asterism/mail/manager/new").is_dir())
        tbl.write_text(tbl.read_text(encoding="utf-8") + "\na line the user added\n", encoding="utf-8")
        self.run_cli("init", "--root", str(self.root))
        self.assertIn("a line the user added", tbl.read_text(encoding="utf-8"))

    def test_default_table_has_six_valid_positions(self):
        t = table.load(self.root)
        self.assertEqual(list(t.positions), ["assistant", "hr", "manager", "supervisor", "lead", "staff"])
        self.assertEqual(t.problems(), [])
        self.assertEqual(t.get("staff").reuse, "new")
        self.assertEqual(t.get("manager").after, "close")
        self.assertTrue(t.get("hr").is_system)
        self.assertEqual([p.name for p in t.children("manager")], ["supervisor"])

    def test_add_position_is_written_to_the_table(self):
        rc, _, err = self.run_cli("hr", "add-position", "supervisor-frontend", "--parent", "manager",
                                  "--duty", "frontend features", "--cap", "2")
        self.assertEqual(rc, 0, err)
        t = table.load(self.root)
        self.assertEqual(t.get("supervisor-frontend").parent, "manager")
        self.assertEqual(t.get("supervisor-frontend").kind, "added")
        self.assertTrue((self.root / ".asterism/mail/supervisor-frontend/new").is_dir())
        self.assertEqual(
            self.run_cli("hr", "add-position", "supervisor-frontend", "--parent", "manager", "--duty", "x")[0], 1)
        self.assertEqual(self.run_cli("hr", "add-position", "orphan", "--parent", "nobody", "--duty", "x")[0], 1)
        self.assertNotIn("orphan", (self.root / core.TABLE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(self.run_cli("table", "check")[0], 0)

    def test_hooks_do_nothing_without_a_table(self):
        other = self.tmp / "plain"
        other.mkdir()
        with mock.patch.dict(os.environ):
            os.environ.pop("ASTERISM_ROOT")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = hooks.main("session-start", io.StringIO(json.dumps({"session_id": "x", "cwd": str(other)})))
        self.assertEqual((rc, out.getvalue()), (0, ""))


class MailAndRouting(Base):
    def test_only_direct_superior_and_subordinate_may_mail(self):
        a = self.assistant()
        rc, _, err = self.run_cli("mail", "send", "--to", "staff", "--subject", "s", "--body", "b", sid=a)
        self.assertEqual(rc, 1)
        self.assertIn("not direct superior and subordinate", err)
        self.assertEqual(self.calls("claude"), [])

    def test_user_session_registers_as_assistant(self):
        a = self.assistant()
        s = registry.get(self.root, a)
        self.assertEqual((s["position"], s["state"], s["launcher"], s["kind"]),
                         ("assistant", "live", "current", "interactive"))

    def test_task_spawns_background_session_with_identity(self):
        a = self.assistant()
        mid = self.send(a, "manager")
        m = self.only_session("manager", states=("starting",))
        call = [c for c in self.calls("claude") if "--bg" in c["argv"]][-1]["argv"]
        # `claude --bg` ignores --session-id, so none is passed: the session is spawned under a spawn token,
        # which names it for people and travels in the settings file
        self.assertNotIn("--session-id", call)
        token = m["spawn"]
        self.assertEqual(call[call.index("--name") + 1], "manager-%s" % token[:8])
        self.assertEqual(call[call.index("--plugin-dir") + 1], str(REPO))
        self.assertIn(mid, call[-1])
        self.assertEqual(call[call.index("--settings") + 1], m["settings"])
        settings = json.loads(Path(m["settings"]).read_text(encoding="utf-8"))
        self.assertEqual(settings["env"], {"ASTERISM_ROOT": str(self.root), "ASTERISM_POSITION": "manager",
                                           "ASTERISM_SPAWN": token, "CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF": "1"})
        self.assertEqual(settings["permissions"]["allow"], ["Bash(asterism *)"])
        self.assertNotIn("--permission-mode", call)
        # registered, and its mail claimed, under the ID Claude Code assigned (`claude agents --json`)
        (stub,) = self.stub_sessions()
        self.assertNotEqual(stub["sessionId"], token)
        self.assertEqual((m["id"], m["handle"], m["launcher"], m["pending"]),
                         (stub["sessionId"], stub["id"], "claude-bg", False))
        self.assertIsNone(registry.get(self.root, token))
        self.assertEqual(registry.current(self.root, token)["id"], stub["sessionId"])
        mail, box = mailbox.find(self.root, mid)
        self.assertEqual((box, mail["claimed_by"], mail["state"]), ("cur", stub["sessionId"], "delivered"))
        self.assertEqual([c["argv"][:2] for c in self.calls("claude")], [["--bg", "--name"], ["agents", "--json"]])

    def test_full_chain_reply_goes_back_to_originating_session(self):
        a = self.assistant()
        t1 = self.send(a, "manager", "build the login feature")
        m, brief = self.boot("manager")
        self.assertIn("Position of this session: manager", brief)
        self.assertIn(t1, brief)
        t2 = self.send(m, "supervisor", "login feature, backend")
        s, _ = self.boot("supervisor")
        # the manager's turn ends: its task has no reply yet, so the session stays open
        self.assertEqual(self.hook("stop", m)[0], 0)
        self.assertEqual(registry.get(self.root, m)["state"], "live")
        # the supervisor replies while the manager is busy: the reply is only assigned, and Stop hands it over
        # when the manager's turn ends
        self.hook("prompt-submit", m)
        rc, _, err = self.run_cli("mail", "reply", t2, "--body", "the backend is done", sid=s)
        self.assertEqual(rc, 0, err)
        self.assertEqual(mailbox.find(self.root, t2)[1], "done")
        pending = mailbox.listing(self.root, "manager", "new")
        self.assertEqual([p["to"]["session"] for p in pending], [m])
        rc, out, _ = self.hook("stop", m)
        decision = json.loads(out)
        self.assertEqual(decision["decision"], "block")
        self.assertIn("the backend is done", decision["reason"])
        self.assertEqual(mailbox.listing(self.root, "manager", "new"), [])
        # the supervisor has replied and its turn ends: the task is over, so it is closed but not retired
        self.hook("stop", s)
        self.assertEqual(registry.get(self.root, s)["state"], "closed")
        self.assertIn(["stop", registry.get(self.root, s)["handle"]], [c["argv"] for c in self.calls("claude")])
        # the manager replies to the assistant: that is the user's session, so scripts do not wake it; the reply
        # is injected the next time the user speaks
        self.run_cli("mail", "reply", t1, "--body", "the login feature is finished", sid=m)
        rc, out, _ = self.hook("prompt-submit", a)
        self.assertIn("the login feature is finished", json.loads(out)["hookSpecificOutput"]["additionalContext"])
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "closed")

    def test_continue_policy_resumes_closed_session(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        t2 = self.send(a, "manager", "a second thing")
        resumes = [c["argv"] for c in self.calls("claude") if "--resume" in c["argv"]]
        # a background session is resumed without any flag: with flags Claude Code starts a copy under a new ID
        self.assertEqual(resumes, [["--bg", "--resume", m, mailbox.render(mailbox.find(self.root, t2)[0])]])
        self.assertEqual([s["sessionId"] for s in self.stub_sessions()], [m])      # the same session, no copy
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 1)
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)
        self.assertEqual(registry.get(self.root, m)["state"], "starting")
        self.hook("session-start", m, source="resume")                             # it comes back under its own ID
        self.assertEqual(self.run_cli("mail", "ack", t2, sid=m)[0], 0)
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 1)

    def test_fresh_policy_starts_a_new_session_per_task(self):
        lead = str(uuid.uuid4())
        registry.register(self.root, lead, "lead", state="live", launcher="claude-bg")
        t1 = self.send(lead, "staff", "task one")
        t2 = self.send(lead, "staff", "task two")
        workers = registry.sessions(self.root, position="staff")
        self.assertEqual(len(workers), 2)
        w1 = mailbox.find(self.root, t1)[0]["claimed_by"]
        self.assertNotEqual(w1, mailbox.find(self.root, t2)[0]["claimed_by"])
        self.hook("session-start", w1, "staff", source="startup")
        self.run_cli("mail", "reply", t1, "--body", "finished", sid=w1)
        self.hook("stop", w1)
        self.assertEqual(registry.get(self.root, w1)["state"], "closed")
        self.send(lead, "staff", "task three")
        self.assertEqual(len(registry.sessions(self.root, position="staff")), 3)
        resumed = [c["argv"][c["argv"].index("--resume") + 1] for c in self.calls("claude") if "--resume" in c["argv"]]
        self.assertNotIn(w1, resumed)                 # staff is "new": an old session never takes a new task

    def test_cap_reached_mail_waits_then_goes_to_idle_session(self):
        a = self.assistant()
        self.send(a, "manager", "the first thing")
        m, _ = self.boot("manager")
        self.hook("prompt-submit", m)
        t2 = self.send(a, "manager", "the second thing")
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 1)
        self.assertEqual(mailbox.find(self.root, t2)[1], "new")
        rc, out, _ = self.hook("stop", m)
        self.assertIn("the second thing", json.loads(out)["reason"])

    def test_launch_failure_leaves_mail_queued(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):
            mid = self.send(a, "manager")
        mail, box = mailbox.find(self.root, mid)
        self.assertEqual((box, mail["claimed_by"], mail["to"]["session"]), ("new", None, None))
        self.assertEqual(registry.sessions(self.root, position="manager"), [])     # a failed spawn leaves no entry
        self.assertEqual(registry.load(self.root)["spawns"], {})
        self.run_cli("monitor", "once")                 # at once: not tried again on every pass
        self.assertEqual(mailbox.find(self.root, mid)[1], "new")
        self.assertEqual(len([c for c in self.calls("claude") if "--bg" in c["argv"]]), 1)
        with mock.patch.object(core, "now_ts", return_value=time.time() + 61):
            self.run_cli("monitor", "once")             # when the wait is over
        self.assertEqual(mailbox.find(self.root, mid)[1], "cur")
        # the launcher said "backgrounded", which does not show yet that a session starts: the count stays
        self.assertEqual(registry.hold(self.root, "manager")["failures"], 1)
        self.boot("manager")                            # its SessionStart does
        self.assertIsNone(registry.hold(self.root, "manager"))

    def test_ack_timeout_requeues_then_gives_up(self):
        a = self.assistant()
        mid = self.send(a, "manager")
        m = self.only_session("manager", states=("starting",))["id"]
        registry.set_fields(self.root, m, state="closed")
        mail = mailbox.find(self.root, mid)[0]
        clean = {k: v for k, v in mail.items() if not k.startswith("_")}
        clean["delivered_ts"] = time.time() - 9999
        core.write_json(mail["_path"], clean)
        self.assertEqual(courier.sweep_acks(self.root)[0]["action"], "requeued")
        self.assertEqual(mailbox.find(self.root, mid)[1], "new")
        claimed = mailbox.claim(self.root, mailbox.find(self.root, mid)[0], m)
        clean = {k: v for k, v in claimed.items() if not k.startswith("_")}
        clean.update(delivered_ts=time.time() - 9999, attempts=3)
        core.write_json(claimed["_path"], clean)
        self.assertEqual(courier.sweep_acks(self.root)[0]["action"], "gave up")
        self.assertEqual(mailbox.find(self.root, mid)[0]["state"], "stuck")
        notices = mailbox.listing(self.root, "assistant", "new")
        self.assertTrue([x for x in notices if "delivery failed" in x["subject"]])


class Lifecycle(Base):
    def test_limit_is_the_auto_compact_window(self):
        self.assertEqual(lifecycle.limit_tokens({}, {"context_window": {"context_window_size": 1000000}}), 400000)
        self.assertEqual(lifecycle.limit_tokens({}, {"context_window": {"context_window_size": 200000}}), 200000)
        self.assertEqual(lifecycle.limit_tokens({"context_limit_tokens": 123}, {}), 123)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "500k"}):
            self.assertEqual(lifecycle.limit_tokens({}, {}), 500000)
        self.assertIsNone(lifecycle.limit_tokens({}, {}))
        self.assertEqual(lifecycle.transcript_tokens(self.transcript(150000)), 150000)

    def test_session_over_threshold_retires_after_its_task_and_is_not_reused(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        win = {"context_window_size": 1000000}
        self.hook("stop", m, transcript_path=self.transcript(330000), context_window=win)
        s = registry.get(self.root, m)
        self.assertEqual((s["state"], s["retiring"], s["ctx_pct"]), ("live", True, 82.5))
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m, transcript_path=self.transcript(330000), context_window=win)
        self.assertEqual(registry.get(self.root, m)["state"], "retired")
        self.assertIn(["stop", s["handle"]], [c["argv"] for c in self.calls("claude")])
        self.send(a, "manager", "the next thing")
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 2)
        self.assertFalse([c for c in self.calls("claude") if "--resume" in c["argv"]])

    def test_below_threshold_is_not_retiring(self):
        a = self.assistant()
        self.send(a, "manager")
        m, _ = self.boot("manager")
        self.hook("stop", m, transcript_path=self.transcript(100000), context_window={"context_window_size": 1000000})
        s = registry.get(self.root, m)
        self.assertEqual((s["retiring"], s["ctx_pct"]), (False, 25.0))

    def test_compaction_marks_worker_retiring_but_not_assistant(self):
        a = self.assistant()
        self.send(a, "manager")
        m, _ = self.boot("manager")
        rc, out, _ = self.hook("pre-compact", m, trigger="auto")
        self.assertIn("manager", out)
        self.assertTrue(registry.get(self.root, m)["retiring"])
        self.hook("pre-compact", a, trigger="auto")
        self.assertFalse(registry.get(self.root, a)["retiring"])

    def test_stationed_position_stays_open_but_still_retires(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.assertEqual(self.run_cli("hr", "station", "manager", "--by", "assistant")[0], 0)
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "live")
        self.assertFalse([c for c in self.calls("claude") if c["argv"][:1] == ["stop"]])
        t2 = self.send(a, "manager", "the second thing")   # an idle stationed session has no waiter: stop and resume
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)
        self.run_cli("mail", "reply", t2, "--body", "done", sid=m)
        self.hook("stop", m, transcript_path=self.transcript(390000), context_window={"context_window_size": 1000000})
        self.assertEqual(registry.get(self.root, m)["state"], "retired")
        self.send(a, "manager", "the third thing")         # stationing is on the position: the new session inherits it
        new = self.only_session("manager", states=("starting",))
        self.assertTrue(registry.is_stationed(self.root, new))

    def test_keep_policy_keeps_session_open(self):
        p = self.root / core.TABLE_NAME
        p.write_text(p.read_text(encoding="utf-8").replace("| 1 | close | resume |", "| 1 | keep | resume |"),
                     encoding="utf-8")
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "live")

    def test_wait_mail_wakes_with_exit_code_2_and_is_single_instance(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 3})
        a = self.assistant()
        self.send(a, "manager")
        m, _ = self.boot("manager")
        self.ends_turn(m)
        result = {}

        def waiter():
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": m}):
                rc = hooks.wait_mail(self.root, {"session_id": m})
            result["rc"] = rc
        real_stderr = sys.stderr
        buf = io.StringIO()
        sys.stderr = buf
        try:
            th = threading.Thread(target=waiter)
            th.start()
            time.sleep(0.3)
            self.assertTrue(courier.waiter_alive(self.root, m))
            marker = self.root / ".asterism/run" / ("wait-%s.json" % m)
            core.write_json(marker, {"pid": os.getppid()})          # pretend another mail waiter is still alive
            self.assertEqual(hooks.wait_mail(self.root, {"session_id": m}), 0)
            core.write_json(marker, {"pid": os.getpid()})
            t2 = self.send(a, "manager", "the second thing")
            th.join(5)
        finally:
            sys.stderr = real_stderr
        self.assertEqual(result["rc"], 2)
        self.assertIn("the second thing", buf.getvalue())
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)
        self.assertFalse([c for c in self.calls("claude") if "--resume" in c["argv"]])

    def test_wait_mail_times_out_quietly(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 0.2})
        a = self.assistant()
        self.assertEqual(self.hook("wait-mail", a)[0], 0)
        self.assertFalse(courier.waiter_alive(self.root, a))


class Launchers(Base):
    def test_inside_orca_opens_a_new_tab_and_closes_it(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            t1 = self.send(a, "manager")
        create = [c["argv"] for c in self.calls("orca") if c["argv"][:2] == ["terminal", "create"]][0]
        self.assertEqual(create[create.index("--worktree") + 1], "path:%s" % self.root)
        command = create[create.index("--command") + 1]
        self.assertIn("--session-id", command)
        self.assertIn("--plugin-dir", command)
        self.assertFalse([c for c in self.calls("claude") if "--bg" in c["argv"]])
        m = self.only_session("manager", states=("starting",))
        self.assertEqual(m["launcher"], "orca-tab")
        self.assertTrue(m["handle"].startswith("term_stub_"))
        self.hook("session-start", m["id"], "manager", source="startup")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m["id"])
        self.hook("stop", m["id"])
        self.assertIn(["terminal", "close", "--terminal", m["handle"]], [c["argv"] for c in self.calls("orca")])

    def test_idle_orca_session_is_woken_with_orchestration_send(self):
        a = self.assistant()
        self.run_cli("hr", "station", "manager")
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            t1 = self.send(a, "manager")
            m, _ = self.boot("manager")
            self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
            self.hook("stop", m)
            t2 = self.send(a, "manager", "the second thing")
        send = [c["argv"] for c in self.calls("orca") if c["argv"][:2] == ["orchestration", "send"]][0]
        self.assertEqual(send[send.index("--to") + 1], registry.get(self.root, m)["handle"])
        self.assertIn("the second thing", send[send.index("--body") + 1])
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)

    def test_no_keystroke_injection_anywhere(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me", "TMUX": "x"}):
            self.send(a, "manager")
            self.run_cli("assistant", "background", sid=a)
        for c in self.calls():
            self.assertNotEqual(c["argv"][:2], ["terminal", "send"], c)
            self.assertNotIn("send-keys", c["argv"], c)

    def test_tmux_launcher_and_permission_mode_column(self):
        p = self.root / core.TABLE_NAME
        p.write_text(p.read_text(encoding="utf-8").replace("| 2 | close | resume | auto | - |",
                                                           "| 2 | close | resume | tmux | acceptEdits |"),
                     encoding="utf-8")
        boss = str(uuid.uuid4())
        registry.register(self.root, boss, "manager", state="live", launcher="claude-bg")
        self.send(boss, "supervisor")
        new = [c["argv"] for c in self.calls("tmux") if c["argv"][:1] == ["new-session"]][0]
        self.assertIn("--permission-mode acceptEdits", new[-1])
        s = self.only_session("supervisor", states=("starting",))
        self.assertEqual(s["launcher"], "tmux")
        ok, _ = launchers.do_close(self.root, s["id"])
        self.assertTrue(ok)
        self.assertIn(["kill-session", "-t", s["handle"]], [c["argv"] for c in self.calls("tmux")])

    def test_session_spawn_and_close_commands(self):
        rc, out, err = self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")
        self.assertEqual(rc, 0, err)
        sid = json.loads(out)["session"]
        self.assertEqual(self.run_cli("session", "close", sid)[0], 0)
        self.assertEqual(registry.get(self.root, sid)["state"], "closed")
        self.assertEqual(self.run_cli("session", "spawn", "hr")[0], 1)


class BackgroundIdentity(Base):
    """A background session's identity (docs/design.md 9.1, D1 to D5): Claude Code assigns its ID, it takes
    its environment from the background daemon, and it is resumed without flags."""

    LAG = {"STUB_AGENTS_LAG": "1"}               # `claude agents --json` does not list the new session yet

    def pending(self, position):
        s = self.only_session(position, states=("starting",))
        self.assertTrue(s["pending"])
        return s

    def test_session_start_gives_a_background_session_its_real_id(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, dict(self.LAG, STUB_SHORT_DIFFERS="1")):
            mid = self.send(a, "manager")
        p = self.pending("manager")
        token = p["spawn"]
        (stub,) = self.stub_sessions()
        real = stub["sessionId"]
        # registered under its spawn token until the real ID is known; its mail is held there, not lost
        self.assertEqual((p["id"], p["handle"], p["launcher"]), (token, stub["id"], "claude-bg"))
        self.assertEqual(mailbox.find(self.root, mid)[0]["claimed_by"], token)
        self.assertNotEqual(stub["id"], real[:8])               # the short ID is not derived from the session ID
        self.assertIn("(no session ID yet)", self.run_cli("hr", "list")[1])
        # The session starts. Its hooks see the real ID, the token from its settings file, and the Orca markers
        # of an unrelated terminal, inherited from Claude Code's background daemon.
        self.envs[real] = dict(self.session_env(p), ORCA_TERMINAL_HANDLE="term_someone_else",
                               ORCA_WORKTREE_ID="other::/somewhere/else")
        _, out, _ = self.hook("session-start", real, source="startup")
        self.assertIn("Position of this session: manager", out)
        self.assertIn(mid, out)
        m = registry.get(self.root, real)
        self.assertEqual((m["position"], m["launcher"], m["handle"], m["kind"], m["state"], m["pending"], m["spawn"]),
                         ("manager", "claude-bg", stub["id"], "background", "live", False, token))
        self.assertIsNone(registry.get(self.root, token))
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 1)
        self.assertNotIn("term_someone_else", json.dumps(registry.load(self.root)))   # D2: not another's terminal
        mail = mailbox.find(self.root, mid)[0]
        self.assertEqual((mail["claimed_by"], mail["to"]["session"]), (real, real))
        # the real session can acknowledge its task, and `whoami` knows it
        self.assertEqual(self.run_cli("mail", "ack", mid, sid=real)[0], 0)
        me = json.loads(self.run_cli("whoami", sid=real)[1])
        self.assertEqual((me["session"], me["position"], me["open_tasks"]), (real, "manager", [mid]))
        # D5: `auto` inside this session is claude-bg, whatever Orca markers it inherited
        self.send(real, "supervisor", "the backend part")
        self.assertEqual(self.calls("orca"), [])
        self.assertEqual(self.only_session("supervisor", states=("starting",))["launcher"], "claude-bg")
        # D3: it answers, its turn ends, and the script closes it with the short ID `claude stop` takes
        self.assertEqual(self.run_cli("mail", "reply", mid, "--body", "done", sid=real)[0], 0)
        self.hook("stop", real)
        self.assertIn(["stop", stub["id"]], [c["argv"] for c in self.calls("claude")])
        self.assertEqual(registry.get(self.root, real)["state"], "closed")
        self.assertFalse([s for s in self.stub_sessions() if s["sessionId"] == real][0]["running"])
        closes = [json.loads(x) for x in (self.root / ".asterism/journal.jsonl").read_text(encoding="utf-8").splitlines()
                  if '"event": "close"' in x]
        self.assertEqual([(c["session"], c["ok"]) for c in closes], [(real, True)])
        self.assertEqual(issue.reports(self.root), [])

    def test_commands_work_before_the_session_is_registered_under_its_real_id(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, self.LAG):
            mid = self.send(a, "manager")
        p = self.pending("manager")
        real = self.real_id(p)
        self.envs[real] = self.session_env(p)
        # the Bash tool has the real ID and the token; the registry only knows the token so far
        self.assertEqual(json.loads(self.run_cli("whoami", sid=real)[1])["position"], "manager")
        self.assertEqual(self.run_cli("mail", "ack", mid, sid=real)[0], 0)
        t2 = self.send(real, "supervisor", "sent before the manager had its ID")
        self.assertEqual(mailbox.find(self.root, t2)[0]["from"]["session"], p["id"])     # the token, for now
        self.hook("session-start", real, source="startup")
        self.assertEqual(mailbox.find(self.root, mid)[0]["claimed_by"], real)
        # the reply to that mail finds the session under the ID it has now
        s, _ = self.boot("supervisor")
        self.hook("prompt-submit", real)
        self.assertEqual(self.run_cli("mail", "reply", t2, "--body", "the answer", sid=s)[0], 0)
        self.assertEqual([x["to"]["session"] for x in mailbox.listing(self.root, "manager", "new")], [real])
        self.assertIn("the answer", json.loads(self.hook("stop", real)[1])["reason"])
        # by hand, with the listing behind: there is no session ID to print yet, and nothing to resume
        with mock.patch.dict(os.environ, self.LAG):
            out = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])
        self.assertEqual((out["session"], out["handle"]), (None, self.stub_sessions()[-1]["id"]))
        rc, _, err = self.run_cli("session", "resume", out["spawn"])
        self.assertEqual(rc, 1)
        self.assertIn("has not become a session yet", err)

    def test_sync_gives_a_pending_spawn_its_id_or_drops_one_that_never_started(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, self.LAG):
            mid = self.send(a, "manager")
        token = self.pending("manager")["id"]
        self.assertEqual(hr.sync(self.root)[0]["change"], "bound to its session ID")     # the listing shows it now
        (stub,) = self.stub_sessions()
        m = registry.get(self.root, stub["sessionId"])
        self.assertEqual((m["pending"], m["handle"], m["spawn"]), (False, stub["id"], token))
        self.assertEqual(mailbox.find(self.root, mid)[0]["claimed_by"], stub["sessionId"])
        # a spawn whose session never shows up: the launcher said "backgrounded", and nothing came of it
        lead = str(uuid.uuid4())
        registry.register(self.root, lead, "lead", state="live", launcher="claude-bg", pid=os.getpid())
        with mock.patch.dict(os.environ, self.LAG):
            t = self.send(lead, "staff")
        ghost = self.pending("staff")
        core.write_json(self.state, [s for s in self.stub_sessions() if s["id"] != ghost["handle"]])
        self.assertEqual([c for c in hr.sync(self.root) if c["session"] == ghost["id"]], [])   # give it a moment
        with mock.patch.object(core, "now_ts", return_value=time.time() + 1000):
            changes = hr.sync(self.root)
        self.assertEqual([c["change"] for c in changes if c["session"] == ghost["id"]],
                         ["never started; dropped, its mail requeued"])
        self.assertEqual(registry.sessions(self.root, position="staff"), [])      # no entry left to "resume"
        self.assertNotIn(ghost["id"], registry.load(self.root)["spawns"])
        mail, box = mailbox.find(self.root, t)
        self.assertEqual((box, mail["claimed_by"], mail["to"]["session"]), ("new", None, None))
        hold = registry.hold(self.root, "staff")
        self.assertEqual((hold["failures"], hold["cause"]), (1, "never-started"))
        self.assertEqual([(r["component"], r["kind"]) for r in issue.reports(self.root)],
                         [("launcher:claude-bg", "session-never-started")])
        self.assertFalse([c for c in self.calls("claude") if "--resume" in c["argv"]])

    def test_the_mail_waiter_waits_for_session_start_to_register_the_session(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 5})
        a = self.assistant()
        with mock.patch.dict(os.environ, self.LAG):
            self.send(a, "manager")
        p = self.pending("manager")
        real = self.real_id(p)
        self.envs[real] = self.session_env(p)
        result, buf, real_stderr = {}, io.StringIO(), sys.stderr
        sys.stderr = buf
        try:
            # SessionStart runs both hooks side by side: the waiter is there before the session is registered
            th = threading.Thread(target=lambda: result.update(rc=hooks.wait_mail(self.root, {"session_id": real})))
            th.start()
            time.sleep(0.4)
            self.assertFalse(courier.waiter_alive(self.root, real))
            self.hook("session-start", real, source="startup")
            self.ends_turn(real)                 # its first turn ends; the task is not answered, so it stays open
            deadline = time.time() + 5
            while time.time() < deadline and not courier.waiter_alive(self.root, real):
                time.sleep(0.05)
            self.assertTrue(courier.waiter_alive(self.root, real))
            t2 = self.send(a, "manager", "the second thing")
            th.join(5)
        finally:
            sys.stderr = real_stderr
        self.assertEqual(result["rc"], 2)
        self.assertIn("the second thing", buf.getvalue())
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], real)
        with mock.patch.object(hooks, "REGISTRATION_WAIT_SECONDS", 0.3):          # nobody registers this one
            self.assertEqual(hooks.wait_mail(self.root, {"session_id": str(uuid.uuid4())}), 0)

    def test_a_copy_claude_code_starts_on_resume_takes_the_place(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        token = registry.get(self.root, m)["spawn"]
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "closed")

        def still_running(sid):                  # Claude Code still has the session running: a resume makes a copy
            core.write_json(self.state, [dict(s, running=True) if s["sessionId"] == sid else s
                                         for s in self.stub_sessions()])
        still_running(m)
        t2 = self.send(a, "manager", "a second thing")
        c1 = self.stub_sessions()[-1]
        self.assertEqual(c1["derivedFrom"], m)
        cur, old = registry.current(self.root, m), registry.get(self.root, m)
        self.assertEqual((cur["id"], cur["handle"], cur["successor_of"], cur["launcher"], cur["position"]),
                         (c1["sessionId"], c1["id"], m, "claude-bg", "manager"))
        self.assertEqual((old["state"], old["successor"]), ("retired", c1["sessionId"]))
        self.assertEqual(registry.load(self.root)["spawns"][token], c1["sessionId"])
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], c1["sessionId"])   # not left on the old ID
        self.envs[c1["sessionId"]] = self.session_env(cur)
        self.hook("session-start", c1["sessionId"], source="fork")
        self.assertEqual(self.run_cli("mail", "reply", t2, "--body", "done", sid=c1["sessionId"])[0], 0)
        self.hook("stop", c1["sessionId"])
        self.assertIn(["stop", c1["id"]], [c["argv"] for c in self.calls("claude")])
        # the same when the listing does not show the copy yet: its own SessionStart takes the place
        still_running(c1["sessionId"])
        with mock.patch.dict(os.environ, self.LAG):
            t3 = self.send(a, "manager", "a third thing")
        c2 = self.stub_sessions()[-1]
        self.assertEqual(mailbox.find(self.root, t3)[0]["claimed_by"], c1["sessionId"])
        self.envs[c2["sessionId"]] = dict(self.envs[c1["sessionId"]], CLAUDE_JOB_DIR="/home/someone/.claude/jobs/" + c2["id"])
        self.hook("session-start", c2["sessionId"], source="fork")
        cur = registry.current(self.root, m)
        self.assertEqual((cur["id"], cur["handle"], cur["state"]), (c2["sessionId"], c2["id"], "live"))
        self.assertEqual(mailbox.find(self.root, t3)[0]["claimed_by"], c2["sessionId"])
        self.assertEqual(self.run_cli("mail", "ack", t3, sid=c2["sessionId"])[0], 0)
        self.assertEqual([s["state"] for s in registry.sessions(self.root, position="manager")],
                         ["retired", "retired", "live"])
        self.assertEqual(issue.reports(self.root), [])

    def test_a_session_that_only_inherited_the_token_does_not_take_the_place(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        before = registry.load(self.root)["sessions"]
        # `claude -p` run from the session's Bash tool: another session, another process, the same environment
        nested = str(uuid.uuid4())
        rc, out, _ = self.hook("session-start", nested, env=dict(self.envs[m], CLAUDE_PID=str(os.getppid())),
                               source="startup")
        self.assertEqual((rc, out), (0, ""))
        self.assertEqual(registry.load(self.root)["sessions"], before)
        self.assertEqual(mailbox.find(self.root, t1)[0]["claimed_by"], m)
        # /clear in the session itself is the same process: the new session takes the place and the tasks
        self.hook("session-end", m, reason="clear")
        cleared = str(uuid.uuid4())
        self.hook("session-start", cleared, env=self.envs[m], source="clear")
        new, old = registry.get(self.root, cleared), registry.get(self.root, m)
        self.assertEqual((new["position"], new["launcher"], new["handle"], new["successor_of"], new["state"]),
                         ("manager", "claude-bg", old["handle"], m, "live"))
        self.assertEqual((old["state"], old["successor"], old["retire_reason"]), ("retired", cleared, "cleared by /clear"))
        self.assertEqual(mailbox.find(self.root, t1)[0]["claimed_by"], cleared)

    def test_a_background_session_never_registers_as_one_the_user_opened(self):
        # a background session that carries a position and that the registry does not know (dropped as never
        # started, or spawned before the registry was reset): still a session scripts spawned
        late = str(uuid.uuid4())
        env = {"ASTERISM_SPAWN": str(uuid.uuid4()), "CLAUDE_JOB_DIR": "/home/someone/.claude/jobs/ab12cd34",
               "ORCA_TERMINAL_HANDLE": "term_someone_else"}
        self.hook("session-start", late, "manager", env=env, source="startup")
        rec = registry.get(self.root, late)
        self.assertEqual((rec["position"], rec["launcher"], rec["handle"], rec["kind"]),
                         ("manager", "claude-bg", "ab12cd34", "background"))
        # one spawned by 0.3.0 and resumed now carries ASTERISM_POSITION and no token
        old = str(uuid.uuid4())
        self.hook("session-start", old, "staff", env={"CLAUDE_JOB_DIR": "/j/ef56ab78", "ASTERISM_SESSION": "x"})
        self.assertEqual((registry.get(self.root, old)["launcher"], registry.get(self.root, old)["handle"]),
                         ("claude-bg", "ef56ab78"))
        # a background session the user started in the project is theirs, and gets no terminal handle either
        mine = str(uuid.uuid4())
        self.hook("session-start", mine, env={"CLAUDE_JOB_DIR": "/j/0011aabb", "ORCA_TERMINAL_HANDLE": "term_x"})
        rec = registry.get(self.root, mine)
        self.assertEqual((rec["position"], rec["launcher"], rec["handle"], rec["kind"]),
                         ("assistant", "current", None, "background"))

    def test_auto_is_never_orca_tab_inside_a_background_session(self):
        pos = table.load(self.root).get("manager")
        orca = {"ORCA_TERMINAL_HANDLE": "term_x", "ORCA_WORKTREE_ID": "repo::/somewhere"}
        self.assertEqual(launchers.choose(self.root, pos, env=orca), "orca-tab")
        self.assertEqual(launchers.choose(self.root, pos, env={"ORCA_WORKTREE_ID": "repo::/somewhere"}), "orca-tab")
        self.assertEqual(launchers.choose(self.root, pos, env=dict(orca, CLAUDE_JOB_DIR="/j/ab12cd34")), "claude-bg")
        self.assertEqual(launchers.choose(self.root, pos, env={}), "claude-bg")
        self.assertFalse(assistant.status(dict(orca, CLAUDE_JOB_DIR="/j/ab12cd34"))["in_orca"])
        self.assertTrue(assistant.status(orca)["in_orca"])

    def test_waking_never_reaches_a_terminal_the_orca_tab_launcher_did_not_create(self):
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_the_users_own", "ORCA_WORKTREE_ID": "w"}):
            a = self.assistant()                 # the user's own session, opened in an Orca terminal
            self.assertEqual((registry.get(self.root, a)["launcher"], registry.get(self.root, a)["handle"]),
                             ("current", None))
            mailbox.send(self.root, "manager", None, "assistant", "for the user", "text", type="notice")
            acts = courier.route_all(self.root)  # idle, no waiter: the mail waits for the user's next prompt
        self.assertEqual(acts[-1]["action"], "assigned, waiting for the session to claim it")
        self.assertEqual(self.calls("orca"), [])
        self.assertIn("for the user", self.hook("prompt-submit", a)[1])
        # a registry written by 0.3.0 can hold a terminal handle on a session the user opened: never used
        legacy = str(uuid.uuid4())
        registry.register(self.root, legacy, "manager", state="live", launcher="current", handle="term_someone_else",
                          pid=os.getpid())
        pos = table.load(self.root).get("manager")
        self.assertEqual(launchers.wake(self.root, pos, registry.get(self.root, legacy), "text"), (False, None))
        self.assertEqual(launchers.close(self.root, registry.get(self.root, legacy)),
                         (False, "a session the user opened is not closed by scripts"))
        # nor is an orca-tab session without a handle from `orca terminal create`
        self.assertEqual(launchers.wake(self.root, pos, {"id": "x", "launcher": "orca-tab", "handle": None}, "text"),
                         (False, None))
        self.assertEqual(self.calls("orca"), [])
        # and the Stop hook does not call such a session closed: scripts cannot close it
        self.hook("stop", legacy)
        self.assertEqual(registry.get(self.root, legacy)["state"], "live")
        self.assertEqual(self.calls("claude"), [])

    def test_a_close_that_did_not_happen_is_not_recorded_as_closed(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        registry.set_fields(self.root, m, handle="00000000")     # a short ID Claude Code does not know
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)                     # marks it closed, then the close fails and the process is alive
        self.assertEqual(registry.get(self.root, m)["state"], "live")
        self.assertEqual(self.run_cli("session", "close", m)[0], 1)
        self.assertEqual(registry.get(self.root, m)["state"], "live")
        registry.set_fields(self.root, m, pid=2 ** 22 + 12345)   # the process is gone: closed after all
        self.run_cli("session", "close", m)
        self.assertEqual(registry.get(self.root, m)["state"], "closed")

    def test_an_interactive_session_keeps_its_id_and_is_resumed_with_its_flags(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            t1 = self.send(a, "manager")
            s = self.only_session("manager", states=("starting",))
            self.assertEqual((s["id"], s["pending"], s["launcher"]), (s["spawn"], True, "orca-tab"))
            m, _ = self.boot("manager")
            self.assertEqual(m, s["id"])         # `claude --session-id` is honored without --bg
            self.assertFalse(registry.get(self.root, m)["pending"])
            tab = registry.get(self.root, m)["handle"]
            self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
            self.hook("stop", m)
            self.send(a, "manager", "a second thing")
        creates = [c["argv"] for c in self.calls("orca") if c["argv"][:2] == ["terminal", "create"]]
        first, again = (c[c.index("--command") + 1] for c in creates)
        self.assertIn("--session-id %s" % m, first)
        self.assertIn("--resume %s" % m, again)
        self.assertNotIn("--session-id", again)
        for flag in ("--plugin-dir", "--settings"):              # an interactive session has no saved options
            self.assertIn(flag, again)
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["handle"]), ("starting", "term_stub_%d" % len(self.calls())))
        self.assertNotEqual(rec["handle"], tab)                  # the tab the resume opened, not the closed one
        self.assertEqual(self.stub_sessions(), [])               # no background session anywhere


class FailedStarts(Base):
    """A start that fails (docs/design.md 9.1, D8 and D9): whose problem it is, who is told, how often it
    is tried again, and what it leaves behind."""

    def bg(self):
        return [c for c in self.calls("claude") if "--bg" in c["argv"]]

    def notices(self):
        return [m for box in ("new", "cur", "done") for m in mailbox.listing(self.root, "assistant", box)
                if m["subject"].startswith(("Sessions of", "A session of"))]

    def test_untrusted_workspace_is_the_users_to_fix_and_not_a_problem_in_asterism(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_UNTRUSTED": "1"}):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
            mid = out.split()[1]
            self.assertIn("Delivery: spawn failed", out)
            self.assertIn("Claude Code refuses to start a background session in a workspace that was never trusted",
                          out)
            self.assertIn("Run `claude` in %s once, accept the trust prompt and exit." % self.root, out)
            self.assertIn("asterism session retry manager", out)
            self.assertIn("The launcher said: Workspace not trusted.", out)
            self.assertEqual(issue.reports(self.root), [])          # the environment, not Asterism itself
            self.assertEqual(registry.sessions(self.root, position="manager"), [])
            (notice,) = self.notices()                              # whoever faces the user is told
            self.assertEqual((notice["subject"], notice["from"]["position"], notice["to"]["session"]),
                             ("Sessions of manager cannot be started", "hr", a))
            self.assertIn("accept the trust prompt", notice["body"])
            self.assertIn("accept the trust prompt", self.hook("prompt-submit", a)[1])
            rc, _, err = self.run_cli("session", "spawn", "manager")    # by hand: the same words, tried at once
            self.assertEqual(rc, 1)
            self.assertIn("accept the trust prompt", err)
            self.assertIn("Workspace not trusted", err)
        hold = registry.hold(self.root, "manager")
        # the start by hand was the caller's to read: it is not counted against the position (N4)
        self.assertEqual((hold["failures"], hold["cause"], hold["launcher"]), (1, "workspace-not-trusted", "claude-bg"))
        self.assertNotIn("stopped", hold)                           # the courier never stops trying
        self.assertEqual(len(self.notices()), 1)                    # told once, not at every failure
        self.assertIn("The courier keeps trying for as long as mail waits", self.notices()[0]["body"])
        self.assertEqual(issue.reports(self.root), [])
        self.assertEqual(self.run_files("settings-*"), [])          # N3: a failed spawn leaves no file either
        # the user accepted the trust prompt
        rc, out, _ = self.run_cli("session", "retry", "manager")
        self.assertIn("Forgot 1 failed start(s) of manager.", out)
        self.assertIn("Delivery of %s: spawned" % mid, out)
        self.assertEqual(mailbox.find(self.root, mid)[1], "cur")
        self.assertIsNone(registry.hold(self.root, "manager"))
        self.assertIn("No failed start of manager was on record.", self.run_cli("session", "retry", "manager")[1])

    def test_unknown_orca_workspace_and_a_missing_command_are_the_environment_too(self):
        core.write_json(self.root / ".asterism/config.json", {"launcher_fallback": "none"})   # wait for the launcher
        a = self.assistant()
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me", "STUB_ORCA_UNKNOWN_WORKSPACE": "1"}):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
            self.assertIn("Orca knows no workspace that is the project or contains it", out)
            self.assertIn("Add the project, or a folder above it, to Orca as a workspace", out)
            self.assertIn("claude-bg or tmux", out)
            rc, _, err = self.run_cli("session", "spawn", "supervisor", "--launcher", "orca-tab")
            self.assertEqual(rc, 1)
            self.assertIn("selector_not_found", err)
        self.assertEqual(registry.hold(self.root, "manager")["cause"], "orca-workspace-unknown")
        with mock.patch.dict(os.environ, {"ASTERISM_TMUX_BIN": str(self.tmp / "no-such-tmux")}):
            rc, _, err = self.run_cli("session", "spawn", "lead", "--launcher", "tmux")
        self.assertIn("the launcher's command was not found", err.lower())
        self.assertIn("asterism doctor", err)
        # N4: a start by hand with a launcher of the caller's choosing says nothing about the position's own
        # launcher. It puts no position on hold and sends no notice; whoever ran it has read the error.
        self.assertIsNone(registry.hold(self.root, "supervisor"))
        self.assertIsNone(registry.hold(self.root, "lead"))
        self.assertEqual(issue.reports(self.root), [])
        self.assertEqual([s["position"] for s in registry.sessions(self.root)], ["assistant"])
        self.assertEqual([m["subject"] for m in self.notices()], ["Sessions of manager cannot be started"])
        self.assertEqual(self.run_files("settings-*"), [])
        self.assertEqual(launchers.classify("claude-bg", 1, "something else"), "other")
        self.assertEqual(launchers.classify("orca-tab", 1, "Workspace not trusted"), "other")
        # read in the Orca CLI's files and known of tmux, neither triggered for real
        self.assertEqual(launchers.classify("orca-tab", 1, '{"error": {"code": "runtime_unavailable"}}'),
                         "launcher-not-running")
        self.assertEqual(launchers.classify("tmux", 1, "no server running on /tmp/tmux-1000/default"),
                         "launcher-not-running")
        self.assertEqual(launchers.classify("claude-bg", 1, "runtime_unavailable"), "other")

    def test_failed_starts_are_retried_for_as_long_as_mail_waits_and_leave_nothing_behind(self):
        core.write_json(self.root / ".asterism/config.json", {"spawn_retry_seconds": 10, "spawn_max_attempts": 3})
        a = self.assistant()
        now = time.time()
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):
            mid = self.send(a, "manager")
            self.assertEqual(self.notices(), [])                    # not the environment: nobody is told yet
            waits = []
            for step in range(1, 41):                               # forty delivery passes over ten minutes
                with mock.patch.object(core, "now_ts", return_value=now + step * 15):
                    acts = courier.route_all(self.root)
                    waits += [x["reason"] for x in acts if x["action"] == "wait"]
            # At once, 10 s later, 20 s after that, and from the third failure on every 40 s: the wait stops
            # growing at `spawn_max_attempts`, and the courier never stops. Nobody ran `session retry`.
            self.assertEqual(len(self.bg()), 15)
            self.assertEqual(len(waits), 26)
            self.assertIn("the courier tries again in", waits[0])
            self.assertIn("asterism session retry manager", waits[-1])
            hold = registry.hold(self.root, "manager")
            self.assertEqual((hold["failures"], hold["cause"], hold["exit_code"], hold["wait"]), (15, "other", 3, 40))
            self.assertNotIn("stopped", hold)
            self.assertEqual([launchers.retry_wait(core.load_config(self.root), n) for n in (1, 2, 3, 4, 50)],
                             [10, 20, 40, 40, 40])
            self.assertEqual(launchers.retry_wait(dict(core.DEFAULT_CONFIG, spawn_max_attempts=30), 30), 3600)
            # N2: the journal gets a wait when it starts and when its reason changes (here: one more failure),
            # not at every pass
            lines = [j for j in self.journal("deliver") if j["action"] == "wait"]
            self.assertEqual(len(lines), 14)
            self.assertEqual(len({j["why"] for j in lines}), 14)
            self.assertEqual([s["position"] for s in registry.sessions(self.root)], ["assistant"])   # nothing piled up
            self.assertEqual(registry.load(self.root)["spawns"], {})
            self.assertEqual(self.run_files("settings-*"), [])      # N3: fifteen failed spawns, no file
            self.assertEqual(mailbox.find(self.root, mid)[1], "new")
            (notice,) = self.notices()                              # told once, at the third failure in a row
            self.assertIn("The courier keeps trying for as long as mail waits, every 40 seconds at most", notice["body"])
            self.assertIn("(3 so far)", notice["body"])
            self.assertEqual([(r["component"], r["kind"], r["exit_code"], r["count"]) for r in issue.reports(self.root)],
                             [("launcher:claude-bg", "spawn-failed", 3, 15)])
            self.assertIn("on hold: the last start of a manager session failed", self.run_cli("hr", "list")[1])
            self.assertEqual(json.loads(self.run_cli("hr", "list", "--json")[1])["holds"]["manager"]["failures"], 15)
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "more", "--body", "b", sid=a)
            self.assertIn("Delivery: wait", out)
            self.assertIn("the courier tries again in", out)
            self.assertEqual(len(self.bg()), 15)
        # the cause is gone: the next try works, with no command from anybody
        with mock.patch.object(core, "now_ts", return_value=now + 41 * 15 + 40):
            courier.route_all(self.root)
        self.assertEqual(mailbox.find(self.root, mid)[1], "cur")
        self.boot("manager")
        self.assertIsNone(registry.hold(self.root, "manager"))
        # a hold written by 0.4.0 after it had stopped trying is tried again at the next pass
        registry.hold_failed(self.root, "supervisor", cause="other", stopped=True, next_ts=None)
        self.assertIsNone(launchers.held(self.root, "supervisor"))

    def test_session_retry_is_a_shortcut_to_the_next_try(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):
            mid = self.send(a, "manager")
        self.assertEqual([x["action"] for x in courier.route_all(self.root)], ["wait"])
        rc, out, _ = self.run_cli("session", "retry", "manager")
        self.assertIn("Forgot 1 failed start(s) of manager.", out)
        self.assertIn("Delivery of %s: spawned" % mid, out)
        self.assertIsNone(registry.hold(self.root, "manager"))

    def test_a_launcher_that_cannot_start_here_is_stood_in_for_by_claude_bg(self):
        a = self.assistant()

        def said():
            return [m for box in ("new", "cur", "done") for m in mailbox.listing(self.root, "assistant", box)
                    if m["subject"].startswith("Sessions start with")]
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me", "STUB_ORCA_UNKNOWN_WORKSPACE": "1"}):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
            mid = out.split()[1]
            self.assertIn("Delivery: spawned", out)                 # nobody had to do anything
            m = self.only_session("manager", states=("starting",))
            self.assertEqual(m["launcher"], "claude-bg")
            self.assertEqual(mailbox.find(self.root, mid)[0]["claimed_by"], m["id"])
            self.assertIsNone(registry.hold(self.root, "manager"))  # not a failed start
            self.assertEqual(self.notices(), [])
            self.assertEqual(issue.reports(self.root), [])
            spawned = [j for j in self.journal("deliver") if j["action"] == "spawned"]
            self.assertEqual([(j["launcher"], j["fallback_from"]) for j in spawned], [("claude-bg", "orca-tab")])
            # the next session falls back the same way, and it is said once: one journal line, one notice
            out = json.loads(self.run_cli("session", "spawn", "supervisor")[1])
            self.assertEqual((out["launcher"], out["fallback_from"]), ("claude-bg", "orca-tab"))
            self.assertEqual([(j["launcher"], j["used"], j["cause"], j["position"])
                              for j in self.journal("launcher-fallback")],
                             [("orca-tab", "claude-bg", "orca-workspace-unknown", "manager")])
            (notice,) = said()
            self.assertEqual(notice["subject"], "Sessions start with claude-bg instead of orca-tab")
            for words in ("Orca knows no workspace that is the project or contains it", "Nothing has to be done",
                          "`launcher_fallback` to `none`", "Add the project, or a folder above it, to Orca"):
                self.assertIn(words, notice["body"])
            self.assertEqual(registry.fallback(self.root, "orca-tab")["positions"], ["manager", "supervisor"])
            self.assertIn("fallback: sessions of the orca-tab launcher start with claude-bg (Orca knows no "
                          "workspace that is the project or contains it).", self.run_cli("hr", "list")[1])
            self.assertEqual(len(self.run_files("settings-*")), 2)  # the two that started; the failed tries left none
            self.assertEqual(len(registry.sessions(self.root)), 3)
        # Orca knows the workspace by now: its launcher is tried at every start, and the fallback ends by itself
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            out = json.loads(self.run_cli("session", "spawn", "lead")[1])
        self.assertEqual(out["launcher"], "orca-tab")
        self.assertNotIn("fallback_from", out)
        self.assertEqual(registry.load(self.root)["fallbacks"], {})
        self.assertEqual(len(self.journal("launcher-fallback-ended")), 1)
        self.assertEqual(len(said()), 1)

    def test_what_has_a_fallback_and_what_has_none(self):
        a = self.assistant()
        config = self.root / ".asterism/config.json"
        inside = {"ORCA_TERMINAL_HANDLE": "term_me"}
        # Orca is not running, the Orca CLI is missing, tmux is missing: claude-bg shares none of these
        for env, cfg, was in ((dict(inside, STUB_ORCA_NOT_RUNNING="1"), {}, "orca-tab"),
                              (dict(inside, ASTERISM_ORCA_BIN=str(self.tmp / "no-such-orca")), {}, "orca-tab"),
                              ({"ASTERISM_TMUX_BIN": str(self.tmp / "no-such-tmux")}, {"launcher": "tmux"}, "tmux")):
            core.write_json(config, cfg)
            with mock.patch.dict(os.environ, env):
                out = json.loads(self.run_cli("session", "spawn", "staff")[1])
            self.assertEqual((out["launcher"], out["fallback_from"]), ("claude-bg", was), env)
        self.assertEqual([(j["launcher"], j["cause"]) for j in self.journal("launcher-fallback")],
                         [("orca-tab", "launcher-not-running"), ("orca-tab", "command-not-found"),
                          ("tmux", "command-not-found")])           # another cause is news; the same one is not
        self.assertEqual(self.notices(), [])
        core.write_json(config, {})
        # a launcher somebody named is their choice: no fallback, and nothing is held (N4)
        with mock.patch.dict(os.environ, {"STUB_ORCA_UNKNOWN_WORKSPACE": "1"}):
            rc, _, err = self.run_cli("session", "spawn", "staff", "--launcher", "orca-tab")
        self.assertEqual(rc, 1)
        self.assertIn("selector_not_found", err)
        self.assertEqual(registry.load(self.root)["holds"], {})
        # ... and nothing tries a start by hand again, so its error does not say that the courier does
        self.assertIn("Add the project, or a folder above it, to Orca as a workspace", err)
        self.assertNotIn("The courier tries again by itself", err)
        self.assertNotIn("asterism session retry", err)
        # An untrusted workspace has no fallback: only the user can accept that. Here the stand-in meets it.
        with mock.patch.dict(os.environ, dict(inside, STUB_ORCA_UNKNOWN_WORKSPACE="1", STUB_CLAUDE_UNTRUSTED="1")):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
        self.assertIn("Delivery: spawn failed", out)
        self.assertIn("accept the trust prompt", out)
        self.assertIn("The courier tries again by itself; `asterism session retry manager`", out)
        self.assertIn("Before that the orca-tab launcher, the one chosen for the position, could not start it "
                      "either: Orca knows no workspace that is the project or contains it.", out)
        hold = registry.hold(self.root, "manager")
        self.assertEqual((hold["failures"], hold["cause"], hold["launcher"]), (1, "workspace-not-trusted", "claude-bg"))
        (notice,) = self.notices()
        self.assertIn("The claude-bg launcher was tried because orca-tab", notice["body"])
        self.assertEqual(registry.sessions(self.root, position="manager"), [])
        for cause in ("workspace-not-trusted", "never-started", "other"):
            self.assertIsNone(launchers.fallback_for({}, "orca-tab", cause))
        self.assertEqual(launchers.fallback_for({}, "tmux", "launcher-not-running"), "claude-bg")
        self.assertIsNone(launchers.fallback_for({}, "claude-bg", "command-not-found"))
        self.assertIsNone(launchers.fallback_for({"launcher_fallback": "none"}, "orca-tab", "command-not-found"))

    def gone(self):
        """A manager session that took a task, never answered it, and went away; Claude Code no longer has its
        conversation. Returns (assistant, manager session, the task)."""
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.assertEqual(self.run_cli("mail", "ack", t1, sid=m)[0], 0)
        self.hook("session-end", m, reason="other")
        core.write_json(self.state, [])
        return a, m, t1

    def test_a_session_that_cannot_be_resumed_is_given_up_on_and_a_new_one_takes_its_mail(self):
        core.write_json(self.root / ".asterism/config.json", {"spawn_retry_seconds": 10, "spawn_max_attempts": 2,
                                                              "max_attempts": 2, "ack_timeout_seconds": 0})
        a, m, t1 = self.gone()
        rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "a second thing", "--body", "b", sid=a)
        t2 = out.split()[1]
        # `claude --bg --resume` exits 0 for a conversation that is gone (measured): the launcher reporting
        # success shows nothing, and the failures the session has on record are not forgotten for it
        self.assertIn("Delivery: resumed", out)
        rec = registry.get(self.root, m)
        (copied,) = self.journal("resume-copied")
        self.assertEqual((rec["state"], rec["resume_failures"], rec["resume_copy"]), ("starting", 0, copied["copy"]))
        self.assertIn("started a copy as %s" % copied["copy"], copied["detail"])
        # `hr sync` reads the listing: Claude Code lists the job as failed, and says why
        self.assertEqual([c["change"] for c in hr.sync(self.root)], ["did not come back (job-failed)"])
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["resume_failures"]), ("closed", 1))
        (j,) = self.journal("did-not-start")
        self.assertEqual((j["session"], j["cause"], j["detail"]), (m, "job-failed", "source session %s not found" % m))
        # the mail went back without counting as a delivery, and the next try is not put off
        mail, box = mailbox.find(self.root, t2)
        self.assertEqual((box, mail["attempts"], mail["claimed_by"]), ("new", 0, None))
        self.assertIsNone(launchers.held(self.root, "manager"))
        self.assertEqual(self.notices(), [])
        courier.route_all(self.root)                            # the second try, at the next pass ...
        hr.sync(self.root)                                      # ... fails the same way: nobody has to retire it
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["retire_reason"]), ("retired", "could not be resumed (job-failed)"))
        self.assertEqual([(j["session"], j["cause"], j["failures"], j["requeued"]) for j in self.journal("resume-gave-up")],
                         [(m, "job-failed", 2, 1)])
        mail, box = mailbox.find(self.root, t1)
        self.assertEqual((box, mail["claimed_by"]), ("new", None))  # the task it held is back in the queue
        self.assertIsNone(registry.hold(self.root, "manager"))      # the failures were that session's
        # one notice, worded for what happened: no trust prompt, no tab, nothing to do
        (notice,) = self.notices()
        self.assertEqual(notice["subject"], "A session of manager could not be resumed and was retired")
        for words in ("Session %s of position manager could not be resumed with the claude-bg launcher, 2 time(s) "
                      "in a row: Claude Code started the job and lists it as failed (source session %s not found)"
                      % (m, m), "the conversation is no longer on disk", "without counting as a delivery",
                      "Nothing has to be done."):
            self.assertIn(words, notice["body"])
        for words in ("trust prompt", "Orca tab", "tmux window", "asterism issue"):
            self.assertNotIn(words, notice["body"])
        self.assertEqual(issue.reports(self.root), [])              # Claude Code's verdict, not a problem in Asterism
        self.assertEqual(self.run_files("settings-*"), [])          # it never comes back: its file is gone
        courier.route_all(self.root)                                # the next pass starts a new session
        new = self.only_session("manager", states=("starting",))
        self.assertNotEqual(new["id"], m)
        self.assertEqual(mailbox.find(self.root, t1)[0]["claimed_by"], new["id"])
        self.assertEqual(mailbox.find(self.root, t2)[1], "new")     # one session at a time: it follows
        self.assertEqual(len([c for c in self.calls("claude") if "--resume" in c["argv"]]), 2)
        # the failed tries cost the mail nothing: it is not given up on when it is delivered at last
        self.assertEqual(mailbox.find(self.root, t2)[0]["attempts"], 0)
        self.assertEqual([x for x in courier.sweep_acks(self.root) if x["action"] == "gave up"], [])

    def test_a_copy_that_fails_later_counts_against_the_session_it_was_to_continue(self):
        # What F1 saw: the copy is listed as `working` at first and is taken for the session's successor; it
        # fails eleven seconds later, and resuming the failed job is accepted with exit code 0 as well. The
        # count goes on along that chain, and only a SessionStart resets it.
        core.write_json(self.root / ".asterism/config.json", {"spawn_max_attempts": 2})
        a, m, t1 = self.gone()
        with mock.patch.dict(os.environ, {"STUB_GONE_LINGERS": "1"}):
            t2 = self.send(a, "manager", "a second thing")
        c = self.only_session("manager", states=("starting",))
        self.assertEqual((c["successor_of"], c["resuming"], registry.get(self.root, m)["state"]), (m, True, "retired"))
        self.assertEqual(hr.sync(self.root), [])                    # listed as working: nothing is known yet

        def fails():
            rows = self.stub_sessions()
            for r in rows:
                if r["sessionId"] == c["id"]:
                    r.update(running=False, state="failed", detail="source session %s not found" % m)
            core.write_json(self.state, rows)
        fails()
        self.assertEqual([x["change"] for x in hr.sync(self.root)], ["did not come back (job-failed)"])
        self.assertEqual(registry.get(self.root, c["id"])["resume_failures"], 1)
        courier.route_all(self.root)                                # resumed again: exit code 0 again
        rec = registry.get(self.root, c["id"])
        self.assertEqual((rec["state"], rec["failed_before"], rec["resume_failures"]), ("starting", True, 1))
        # it was listed as failed before this try, so that listing counts only once the try has had its time
        self.assertEqual(hr.sync(self.root), [])
        with mock.patch.object(core, "now_ts", return_value=time.time() + launchers.FAILED_SETTLE_SECONDS + 1):
            hr.sync(self.root)
        self.assertEqual(registry.get(self.root, c["id"])["state"], "retired")
        self.assertEqual([(j["session"], j["failures"]) for j in self.journal("resume-gave-up")], [(c["id"], 2)])
        self.assertEqual(issue.reports(self.root), [])
        courier.route_all(self.root)
        new = self.only_session("manager", states=("starting",))
        self.assertNotIn(new["id"], (m, c["id"]))
        # the new session arrives: that, and nothing a launcher says, is what resets a count
        registry.set_fields(self.root, new["id"], resume_failures=1)
        sid, _ = self.boot("manager")
        self.assertEqual(registry.get(self.root, sid)["resume_failures"], 0)

    def test_a_session_that_runs_without_ever_sending_its_session_start_is_stopped(self):
        # A copy that Claude Code starts without the saved options of the session it was to continue has no
        # plugin, no settings file and the default model. It must not be left running.
        a = self.assistant()
        mid = self.send(a, "manager")
        p = self.only_session("manager", states=("starting",))
        self.assertEqual(hr.sync(self.root), [])                    # it has a process; give it a moment
        late = time.time() + launchers.UNHOOKED_SECONDS + 1
        with mock.patch.object(core, "now_ts", return_value=late):
            (change,) = hr.sync(self.root)
        self.assertEqual(change["change"], "did not start (no-hooks); dropped, its mail requeued")
        self.assertEqual([c["argv"] for c in self.calls("claude") if c["argv"][:1] == ["stop"]], [["stop", p["handle"]]])
        self.assertFalse([s for s in self.stub_sessions() if s.get("running")])
        self.assertEqual((registry.sessions(self.root, position="manager"), self.run_files("settings-*")), ([], []))
        mail, box = mailbox.find(self.root, mid)
        self.assertEqual((box, mail["attempts"]), ("new", 0))
        hold = registry.hold(self.root, "manager")
        self.assertEqual((hold["cause"], hold["failures"]), ("no-hooks", 1))
        self.assertEqual(issue.reports(self.root), [])
        # an interactive session that has not started may be at the trust prompt in its tab: it is left alone
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            out = json.loads(self.run_cli("session", "spawn", "lead", "--launcher", "orca-tab")[1])
        rows = self.tmp / "agents.json"
        rows.write_text(json.dumps([{"sessionId": out["session"], "kind": "interactive", "pid": os.getpid(),
                                     "status": "idle"}]), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(rows)}), mock.patch.object(core, "now_ts", return_value=late):
            self.assertEqual(hr.sync(self.root), [])
        self.assertEqual(registry.get(self.root, out["session"])["state"], "starting")

    def test_a_failed_resume_is_limited_too_and_keeps_the_session_closed(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        with mock.patch.dict(os.environ, {"STUB_RESUME_RC": "1"}):  # the launcher's command itself fails
            t2 = self.send(a, "manager", "a second thing")
            self.assertEqual(mailbox.find(self.root, t2)[1], "new")
            rec = registry.get(self.root, m)
            self.assertEqual((rec["state"], rec["activity"], rec["resume_failures"]), ("closed", "idle", 1))
            self.assertEqual([(r["component"], r["kind"], r["exit_code"]) for r in issue.reports(self.root)],
                             [("launcher:claude-bg", "resume-failed", 1)])
            hold = registry.hold(self.root, "manager")
            self.assertEqual((hold["failures"], hold["resume"]), (1, True))
            self.assertEqual([x["action"] for x in courier.route_all(self.root) if x["mail"] == t2], ["wait"])
            self.assertEqual(len([c for c in self.calls("claude") if "--resume" in c["argv"]]), 1)
            rc, _, err = self.run_cli("session", "resume", m)
            self.assertEqual(rc, 1)
            self.assertIn("Resume failed.", err)
            self.assertNotIn("The courier tries again by itself", err)   # nothing tries a resume by hand again
        # an idle session with no waiter is not stopped to be woken while a resume would not be tried
        self.run_cli("hr", "retire", m)
        self.run_cli("session", "retry", "manager")
        m2, _ = self.boot("manager")
        self.run_cli("hr", "station", "manager")
        self.run_cli("mail", "reply", t2, "--body", "done", sid=m2)
        self.hook("stop", m2)
        registry.hold_failed(self.root, "manager", cause="other", next_ts=time.time() + 600)
        stops = len([c for c in self.calls("claude") if c["argv"][:1] == ["stop"]])
        t3 = self.send(a, "manager", "a third thing")
        self.assertEqual(len([c for c in self.calls("claude") if c["argv"][:1] == ["stop"]]), stops)
        self.assertEqual(registry.get(self.root, m2)["state"], "live")
        self.assertEqual(mailbox.find(self.root, t3)[0]["to"]["session"], m2)      # it claims it at its next turn


class ClosingWindow(Base):
    """The time between the end of a turn and the close (docs/design.md 9.2, N1). The session is `closing`:
    nothing resumes it, the close stops it only if it is still closing, and mail that arrives meanwhile
    reaches a session without anybody acting."""

    def setUp(self):
        super().setUp()
        self.scheduled = []                      # the closes the Stop hook scheduled; a test runs them when it wants
        patcher = mock.patch.object(launchers, "schedule_close",
                                    lambda root, sid, close_id=None, delay=None: self.scheduled.append((sid, close_id)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_close(self, i=-1):
        sid, close_id = self.scheduled[i]
        return launchers.do_close(self.root, sid, expect=close_id)

    def finished(self):
        """A manager session whose task is over and whose turn has ended: closing, its close not run yet."""
        a = self.assistant()
        t = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "closing")
        return a, m

    def claude(self, what):
        return [c["argv"] for c in self.calls("claude")
                if (what == "resume" and "--resume" in c["argv"]) or c["argv"][:1] == [what]]

    def test_mail_for_a_closing_session_waits_and_the_close_delivers_it(self):
        a, m = self.finished()
        rec = registry.get(self.root, m)
        self.assertEqual((rec["closed_reason"], rec["activity"]), ("task finished", "idle"))
        self.assertEqual(self.scheduled, [(m, rec["close_id"])])
        self.assertTrue(self.stub_sessions()[0]["running"])                  # the process is still there
        rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "next", "--body", "b", sid=a)
        t2 = out.split()[1]
        self.assertIn("Delivery: wait (session %s)" % m, out)
        self.assertIn("is being closed; the mail is delivered right after the close", out)
        for _ in range(3):                                                   # the monitor's passes meanwhile
            courier.route_all(self.root)
        mail, box = mailbox.find(self.root, t2)
        self.assertEqual((box, mail["claimed_by"], mail["to"]["session"]), ("new", None, None))
        self.assertEqual(self.claude("resume") + self.claude("stop"), [])    # no resume of a running session
        self.assertEqual(len(registry.sessions(self.root, position="manager")), 1)     # and no second session
        self.assertEqual(len([j for j in self.journal("deliver") if j["mail"] == t2]), 1)   # N2: said once
        # the mail waiter of the closing session leaves it alone as well
        self.assertEqual(self.hook("wait-mail", m)[0], 0)
        self.assertEqual(mailbox.find(self.root, t2)[1], "new")
        ok, _ = self.run_close()
        self.assertTrue(ok)
        argvs = [c["argv"] for c in self.calls("claude")]
        self.assertLess(argvs.index(["stop", rec["handle"]]),
                        next(i for i, x in enumerate(argvs) if "--resume" in x))   # stopped first, then resumed
        self.assertEqual([s["sessionId"] for s in self.stub_sessions()], [m])      # the same session, no copy
        mail = mailbox.find(self.root, t2)[0]
        self.assertEqual((mail["claimed_by"], mail["state"]), (m, "delivered"))    # by the pass the close ends with
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["close_id"]), ("starting", None, None))
        self.assertEqual([(j["session"], j["ok"]) for j in self.journal("close")], [(m, True)])
        self.assertNotIn(t2, core.read_json(self.root / ".asterism/run/waits.json", {}))    # it waits no more

    def test_a_reply_for_a_closing_session_waits_for_that_session(self):
        a, m = self.finished()
        other = str(uuid.uuid4())                # a second manager session that is free
        registry.register(self.root, other, "manager", state="live", launcher="claude-bg", pid=os.getpid())
        reply = mailbox.send(self.root, "supervisor", None, "manager", "Re: part", "the answer", type="reply",
                             affinity=m)
        acts = [x for x in courier.route_all(self.root) if x["mail"] == reply["id"]]
        self.assertEqual([(x["action"], x["session"]) for x in acts], [("wait", m)])   # it has the context
        self.run_close()
        self.assertEqual(mailbox.find(self.root, reply["id"])[0]["claimed_by"], m)
        self.assertEqual(len(self.claude("resume")), 1)

    def test_a_session_that_is_taken_up_again_is_not_stopped(self):
        a, m = self.finished()
        self.hook("prompt-submit", m)            # a prompt reached it in the window, say the user typed into its tab
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["activity"], rec["closed_reason"]), ("live", "busy", None))
        ok, detail = self.run_close()
        self.assertFalse(ok)
        self.assertIn("the session is live, no longer waiting for this close", detail)
        self.assertEqual(self.claude("stop"), [])
        self.assertTrue(self.stub_sessions()[0]["running"])
        self.assertEqual([(j["session"], j["state"]) for j in self.journal("close-skipped")], [(m, "live")])
        self.assertEqual(self.journal("close"), [])
        # Its turn ends again and a new close is scheduled. The one from before stays void, also through the
        # command the detached process runs.
        self.hook("stop", m)
        self.assertEqual(len(self.scheduled), 2)
        self.assertNotEqual(self.scheduled[0][1], self.scheduled[1][1])
        rc, out, _ = self.run_cli("session", "close", m, "--expect", self.scheduled[0][1])
        self.assertEqual((rc, registry.get(self.root, m)["state"]), (1, "closing"))
        self.assertEqual(self.claude("stop"), [])
        rc, out, _ = self.run_cli("session", "close", m, "--expect", self.scheduled[1][1])
        self.assertEqual((rc, registry.get(self.root, m)["state"]), (0, "closed"))
        self.assertEqual(len(self.claude("stop")), 1)
        # a close that was scheduled for a session that is closed by now does nothing either
        self.assertEqual(self.run_close(0)[0], False)
        self.assertEqual(len(self.claude("stop")), 1)

    def test_mail_assigned_just_before_the_decision_is_claimed_and_keeps_the_session_open(self):
        a = self.assistant()
        t = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t, "--body", "done", sid=m)
        real = courier.route_all

        def late(root, self_sid=None):
            out = real(root, self_sid=self_sid)
            # another process's delivery pass, right after the Stop hook's own, gives this idle session mail
            mail = mailbox.send(self.root, "assistant", a, "manager", "late", "it arrived late")
            mailbox.assign(self.root, mailbox.find(self.root, mail["id"])[0], m)
            return out
        with mock.patch.object(courier, "route_all", late):
            _, out, _ = self.hook("stop", m)
        self.assertIn("it arrived late", json.loads(out)["reason"])
        self.assertEqual((registry.get(self.root, m)["state"], self.scheduled), ("live", []))

        def woken(root, self_sid=None):
            out = real(root, self_sid=self_sid)
            # its mail waiter, which runs beside the Stop hook, claims a notice and marks the session busy
            note = mailbox.send(self.root, "assistant", a, "manager", "fyi", "a notice", type="notice")
            mailbox.claim(self.root, mailbox.find(self.root, note["id"])[0], m)
            registry.set_fields(self.root, m, activity="busy")
            return out
        late_task = [x for x in mailbox.listing(self.root, "manager", "cur") if x["subject"] == "late"][0]
        self.run_cli("mail", "reply", late_task["id"], "--body", "done", sid=m)
        with mock.patch.object(courier, "route_all", woken):
            _, out, _ = self.hook("stop", m)
        self.assertEqual((out, registry.get(self.root, m)["state"], self.scheduled), ("", "live", []))

    def test_a_position_that_takes_new_sessions_does_not_wait_but_the_limit_counts_the_closing_one(self):
        lead = str(uuid.uuid4())
        registry.register(self.root, lead, "lead", state="live", launcher="claude-bg")
        t1 = self.send(lead, "staff", "task one")
        w1, _ = self.boot("staff")
        self.run_cli("mail", "reply", t1, "--body", "finished", sid=w1)
        self.hook("stop", w1)
        self.assertEqual(registry.get(self.root, w1)["state"], "closing")
        t2 = self.send(lead, "staff", "task two")        # staff is "new": a new session, at once
        w2 = mailbox.find(self.root, t2)[0]["claimed_by"]
        self.assertNotIn(w2, (None, w1))

        def resumed():
            return [x[x.index("--resume") + 1] for x in self.claude("resume")]
        self.assertNotIn(w1, resumed())
        # at the session limit the closing session still counts, because its process still runs
        p = self.root / core.TABLE_NAME
        p.write_text(p.read_text(encoding="utf-8").replace("| 6 | close | new |", "| 2 | close | new |"),
                     encoding="utf-8")
        rc, out, _ = self.run_cli("mail", "send", "--to", "staff", "--subject", "task three", "--body", "b", sid=lead)
        t3 = out.split()[1]
        self.assertIn("Delivery: wait", out)
        self.assertIn("session limit", out)
        self.run_close(0)                                 # w1 is closed: the pass that follows spawns for task three
        w3 = mailbox.find(self.root, t3)[0]["claimed_by"]
        self.assertNotIn(w3, (None, w1, w2))
        self.assertNotIn(w1, resumed())

    def test_a_session_that_still_runs_is_never_resumed(self):
        a = self.assistant()
        t = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t, "--body", "done", sid=m)
        # The registry calls it closed while Claude Code still runs it: its SessionEnd hook has run and the
        # process has not exited yet. `claude agents --json` lists it with a live process.
        self.hook("session-end", m, reason="other")
        self.assertEqual(registry.get(self.root, m)["state"], "closed")
        self.assertTrue(self.stub_sessions()[0]["running"])
        rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "next", "--body", "b", sid=a)
        t2 = out.split()[1]
        self.assertIn("Delivery: wait (session %s)" % m, out)
        self.assertIn("has not stopped yet; it is resumed with the mail as soon as it has", out)
        for _ in range(2):
            courier.route_all(self.root)
        self.assertEqual(self.claude("resume"), [])
        self.assertEqual(len(self.stub_sessions()), 1)                       # no copy
        self.assertIsNone(registry.hold(self.root, "manager"))               # and it is not a failed start
        self.assertEqual(issue.reports(self.root), [])
        self.assertEqual(len([j for j in self.journal("deliver") if j["mail"] == t2]), 1)
        rc, _, err = self.run_cli("session", "resume", m)                    # by hand: refused the same way
        self.assertEqual(rc, 1)
        self.assertIn("still running", err)
        core.write_json(self.state, [dict(s, running=False, pid=None) for s in self.stub_sessions()])   # it exits
        self.assertEqual([x["action"] for x in courier.route_all(self.root) if x["mail"] == t2], ["resumed"])
        self.assertEqual([s["sessionId"] for s in self.stub_sessions()], [m])

    def test_waking_never_resumes_a_session_that_did_not_stop(self):
        a = self.assistant()
        self.run_cli("hr", "station", "manager")
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)                     # stationed: live and idle, with no mail waiter
        self.assertEqual((registry.get(self.root, m)["state"], self.scheduled), ("live", []))
        with mock.patch.dict(os.environ, {"STUB_STOP_RC": "1"}):             # `claude stop` fails
            t2 = self.send(a, "manager", "the second thing")
        self.assertEqual(self.claude("resume"), [])
        # `claude stop` reports success and Claude Code still lists the session with a process
        with mock.patch.object(launchers, "close", return_value=(True, "said it stopped")), \
                mock.patch.object(launchers, "STOP_WAIT_SECONDS", 0.2):
            acts = [x for x in courier.route_all(self.root) if x["mail"] == t2]
        self.assertEqual([x["action"] for x in acts], ["assigned, waiting for the session to claim it"])
        self.assertEqual(self.claude("resume"), [])
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], len(self.stub_sessions())), ("live", 1))
        self.assertEqual(mailbox.find(self.root, t2)[0]["to"]["session"], m)
        self.assertEqual([x["action"] for x in courier.route_all(self.root) if x["mail"] == t2],
                         ["woken"])                                          # the stop works now
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)
        self.assertEqual([s["sessionId"] for s in self.stub_sessions()], [m])

    def test_a_close_that_never_ran_is_done_by_sync(self):
        a, m = self.finished()                   # the process that was to close it died before it did
        t2 = self.send(a, "manager", "next")
        self.assertEqual(hr.sync(self.root), [])                             # not overdue yet
        self.assertEqual(registry.get(self.root, m)["state"], "closing")
        with mock.patch.object(core, "now_ts", return_value=time.time() + 600):
            changes = hr.sync(self.root)
        self.assertEqual(changes, [{"session": m, "change": "its scheduled close was overdue; closed now"}])
        self.assertEqual(registry.get(self.root, m)["state"], "closed")
        self.assertEqual(len(self.claude("stop")), 1)
        self.run_cli("monitor", "once")                                      # the monitor's next pass delivers
        self.assertEqual(mailbox.find(self.root, t2)[0]["claimed_by"], m)

    def test_unacknowledged_mail_does_not_stay_with_a_session_that_was_closed(self):
        a = self.assistant()
        self.run_cli("hr", "station", "manager")
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        note = mailbox.send(self.root, "assistant", a, "manager", "fyi", "a notice", type="notice")
        mailbox.claim(self.root, mailbox.find(self.root, note["id"])[0], m)      # delivered, not acknowledged
        late = mailbox.send(self.root, "assistant", a, "manager", "later", "assigned only")
        mailbox.assign(self.root, mailbox.find(self.root, late["id"])[0], m)
        self.assertEqual(self.run_cli("mail", "ack", t1, sid=m)[0], 0)
        self.assertEqual(self.run_cli("session", "close", m)[0], 0)              # closed by hand in the middle
        mail, box = mailbox.find(self.root, note["id"])
        self.assertEqual((box, mail["claimed_by"], mail["state"]), ("new", None, "new"))
        self.assertIsNone(mailbox.find(self.root, late["id"])[0]["to"]["session"])
        self.assertEqual(mailbox.find(self.root, t1)[0]["claimed_by"], m)        # the task it took stays its own


class Leftovers(Base):
    """What a session leaves behind (docs/design.md 9.2, N3 and N5), and what the journal says about mail
    that waits (N2)."""

    def test_a_spawn_that_fails_or_never_starts_leaves_no_file(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_UNTRUSTED": "1"}):
            self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
        with mock.patch.dict(os.environ, {"STUB_ORCA_UNKNOWN_WORKSPACE": "1"}):
            self.assertEqual(self.run_cli("session", "spawn", "lead", "--launcher", "orca-tab")[0], 1)
        with mock.patch.dict(os.environ, {"ASTERISM_TMUX_BIN": str(self.tmp / "no-such-tmux")}):
            self.assertEqual(self.run_cli("session", "spawn", "lead", "--launcher", "tmux")[0], 1)
        self.assertEqual(self.run_files("settings-*"), [])
        self.assertEqual([s["position"] for s in registry.sessions(self.root)], ["assistant"])
        # the launcher said "backgrounded" and no session ever showed up: dropped, and its file with it
        with mock.patch.dict(os.environ, {"STUB_AGENTS_LAG": "1"}):
            out = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])
        self.assertEqual(self.run_files("settings-*"), ["settings-%s.json" % out["spawn"]])
        core.write_json(self.state, [])
        with mock.patch.object(core, "now_ts", return_value=time.time() + 1000):
            hr.sync(self.root)
        self.assertEqual(self.run_files("settings-*"), [])
        self.assertEqual(registry.sessions(self.root, position="staff"), [])
        # should it show up after all, it is registered again and gets its settings file back for a resume
        env = {"ASTERISM_SPAWN": out["spawn"], "CLAUDE_JOB_DIR": "/home/someone/.claude/jobs/" + out["handle"]}
        late = str(uuid.uuid4())
        self.hook("session-start", late, "staff", env=env, source="startup")
        self.assertEqual(self.run_files("settings-*"), ["settings-%s.json" % out["spawn"]])
        self.assertEqual(registry.get(self.root, late)["launcher"], "claude-bg")

    def test_closed_reason_keeps_the_reason_the_session_was_closed_for(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["pid"]), ("closed", "task finished", None))
        self.hook("session-end", m, reason="other")      # what Claude Code says when the process ends
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["end_reason"]), ("closed", "task finished", "other"))
        self.send(a, "manager", "a second thing")        # resumed: it is not closed, so there is no reason
        self.assertIsNone(registry.get(self.root, m)["closed_reason"])
        self.hook("session-start", m, source="resume")
        self.hook("session-end", m, reason="prompt_input_exit")      # it ended by itself this time
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["end_reason"]),
                         ("closed", "prompt_input_exit", "prompt_input_exit"))
        # closed by hand, and retired
        w = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])["session"]
        self.run_cli("session", "close", w)
        self.hook("session-end", w, reason="other")
        self.assertEqual(registry.get(self.root, w)["closed_reason"], "closed by script")
        self.run_cli("hr", "retire", w)
        self.hook("session-end", w, reason="other")
        self.assertEqual((registry.get(self.root, w)["state"], registry.get(self.root, w)["closed_reason"]),
                         ("retired", "closed by script"))

    def test_run_files_of_sessions_that_are_gone_are_removed(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        run = self.root / ".asterism/run"
        gone = 2 ** 22 + 12345                           # a process ID nothing has
        # its mail waiter was killed with it and could not clean up; the status line helper recorded its usage
        core.write_json(run / ("wait-%s.json" % m), {"pid": gone})
        (run / ("wait-%s.json.lock" % m)).write_text("", encoding="utf-8")
        lifecycle.record_statusline(self.root, {"session_id": m, "context_window": {"used_percentage": 10}})
        settings = Path(registry.get(self.root, m)["settings"])
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(self.run_files("wait-*") + self.run_files("ctx-*"), [])
        self.assertTrue(settings.exists())               # closed, not gone for good: a resume reads it again
        t2 = self.send(a, "manager", "a second thing")
        self.hook("session-start", m, source="resume")
        self.run_cli("mail", "reply", t2, "--body", "done", sid=m)
        self.hook("stop", m, transcript_path=self.transcript(390000), context_window={"context_window_size": 1000000})
        self.assertEqual(registry.get(self.root, m)["state"], "retired")
        self.assertFalse(settings.exists())              # retired: never brought back
        # whatever else is lying about: a failed spawn of an earlier version, a waiter that was killed
        stale = str(uuid.uuid4())
        core.write_json(run / ("settings-%s.json" % stale), {"env": {}})
        core.write_json(run / ("wait-%s.json" % stale), {"pid": gone})
        (run / ("wait-%s.json.lock" % stale)).write_text("", encoding="utf-8")
        core.write_json(run / ("ctx-%s.json" % stale), {"pct": 1, "ts": 0})
        os.utime(run / ("ctx-%s.json" % stale), (1, 1))
        live = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])["session"]
        core.write_json(run / ("wait-%s.json" % live), {"pid": os.getpid()})         # a waiter that is alive
        keep = Path(registry.get(self.root, live)["settings"])
        hr.sync(self.root)
        self.assertEqual(self.run_files("*%s*" % stale), [])
        self.assertTrue(keep.exists())
        self.assertEqual(self.run_files("wait-*"), ["wait-%s.json" % live])
        self.assertEqual(self.run_files("settings-*"), [keep.name])

    def test_a_mail_waiter_that_is_stopped_with_its_session_removes_its_marker(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 30})
        a = self.assistant()
        marker = self.root / ".asterism/run" / ("wait-%s.json" % a)
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=a)
        p = subprocess.Popen([str(REPO / "bin/asterism"), "hook", "wait-mail"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        p.stdin.write(json.dumps({"session_id": a, "cwd": str(self.root)}))
        p.stdin.close()
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not courier.waiter_alive(self.root, a):
                time.sleep(0.05)
            self.assertTrue(courier.waiter_alive(self.root, a))
            p.terminate()                        # what stopping the session does to its waiter
            self.assertEqual(p.wait(10), 0)
        finally:
            if p.poll() is None:
                p.kill()
            p.stdout.close()
            p.stderr.close()
        self.assertFalse(marker.exists())
        # the handler is the waiter's own: a process that only called the hook keeps the one it had
        import signal
        before = signal.getsignal(signal.SIGTERM)
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 0.1})
        self.assertEqual(self.hook("wait-mail", a)[0], 0)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_a_stop_by_scripts_keeps_its_reason_when_session_end_reports_it(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.run_cli("hr", "station", "manager")
        self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "live")      # stationed: it stays
        real, seen = launchers._stop, []

        def stop_and_end(session):
            """Claude Code runs the session's SessionEnd hook while it stops it: that report comes first."""
            seen.append(registry.get(self.root, session["id"])["state"])
            out = real(session)
            self.hook("session-end", session["id"], reason="other")
            return out
        # the stop inside a wake: the session has no mail waiter, so it is stopped and resumed with the mail
        reasons = []
        resume = launchers.resume

        def resumes(root, pos, session, prompt, **kw):
            reasons.append(registry.get(self.root, session["id"])["closed_reason"])
            return resume(root, pos, session, prompt, **kw)
        with mock.patch.object(launchers, "_stop", stop_and_end), mock.patch.object(launchers, "resume", resumes):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "again", "--body", "b", sid=a)
        self.assertIn("Delivery: woken", out)
        self.assertEqual(reasons, ["stopped to be woken"])     # in version 0.6.0: `other`
        self.hook("session-start", m, source="resume")
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["stopping"]), ("live", None, None))
        # a close by hand: the reason is on record before the stop, and the session is `closing` meanwhile
        with mock.patch.object(launchers, "_stop", stop_and_end):
            self.assertEqual(self.run_cli("session", "close", m)[0], 0)
        self.assertEqual(seen, ["live", "closing"])
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["end_reason"]), ("closed", "closed by script", "other"))
        # a session that ends by itself still gets Claude Code's own reason
        t3 = self.send(a, "manager", "a third")
        self.hook("session-start", m, source="resume")
        self.hook("session-end", m, reason="other")
        self.assertEqual(registry.get(self.root, m)["closed_reason"], "other")

    def test_a_session_spawned_with_a_prompt_is_busy_from_the_start(self):
        a = self.assistant()
        self.send(a, "manager")
        self.assertEqual(self.only_session("manager", states=("starting",))["activity"], "busy")
        m, _ = self.boot("manager")
        self.assertEqual((registry.get(self.root, m)["state"], registry.get(self.root, m)["activity"]),
                         ("live", "busy"))               # its first prompt is the task: never idle in between
        self.ends_turn(m)
        self.assertEqual(registry.get(self.root, m)["activity"], "idle")
        self.hook("prompt-submit", m)
        self.hook("session-start", m, source="compact")  # a compaction in the middle of a turn does not end it
        self.assertEqual(registry.get(self.root, m)["activity"], "busy")
        # one that was started without a prompt has nothing to do yet
        sid = self.bg_assistant()
        self.assertEqual(registry.get(self.root, sid)["activity"], "idle")
        # and one that is opened again after it had ended is idle until its next prompt
        self.hook("session-end", m, reason="other")
        self.hook("session-start", m, source="resume")
        self.assertEqual(registry.get(self.root, m)["activity"], "idle")

    def test_waiting_mail_is_journaled_once_per_reason_and_the_assistants_wait_has_its_real_reason(self):
        mailbox.send(self.root, "manager", None, "assistant", "for the user", "text", type="notice")
        for _ in range(5):
            acts = courier.route_all(self.root)
        self.assertEqual(acts[-1]["action"], "wait")
        self.assertIn("no session of position assistant is open. Its sessions are opened by the user",
                      acts[-1]["reason"])
        self.assertNotIn("session limit", acts[-1]["reason"])
        lines = self.journal("deliver")
        self.assertEqual([(j["action"], j["why"]) for j in lines], [("wait", "no-session")])
        self.assertTrue((self.root / ".asterism/run/waits.json").exists())
        a = self.assistant()                             # its SessionStart delivers
        self.assertEqual(mailbox.listing(self.root, "assistant", "new"), [])
        self.assertFalse((self.root / ".asterism/run/waits.json").exists())
        # a session limit, then a hold: one line for each reason, however many passes there are
        self.send(a, "manager", "the first thing")
        m, _ = self.boot("manager")
        t2 = self.send(a, "manager", "the second thing")
        for _ in range(4):
            courier.route_all(self.root)
        mine = [j for j in self.journal("deliver") if j["mail"] == t2]
        self.assertEqual([(j["action"], j["why"]) for j in mine], [("wait", "limit")])
        # an idle session the scripts may not wake: parked once, not at every pass
        mailbox.send(self.root, "manager", None, "assistant", "again", "text", type="notice")
        for _ in range(4):
            courier.route_all(self.root)
        parked = [j for j in self.journal("deliver") if j["action"].startswith("assigned, waiting")]
        self.assertEqual(len(parked), 1)


class Unattended(Base):
    """A position session nobody watches (docs/design.md 6): what would be a permission prompt is refused
    and the session is told how to go on. Nothing is granted, and the user's own sessions keep their prompts."""

    RM = {"tool_name": "Bash", "tool_input": {"command": "rm -rf build", "description": "Remove build"}}

    def settings_of(self, sid):
        return json.loads(Path(registry.current(self.root, sid)["settings"]).read_text(encoding="utf-8"))

    def ask(self, sid, env=None, **data):
        """Run the PermissionRequest hook of a session. Returns its answer, or None when it gave none, which
        leaves the decision to Claude Code's own prompt."""
        data = dict(self.RM, **data) if "tool_name" not in data else data
        rc, out, err = self.hook("permission-request", sid, env=env, hook_event_name="PermissionRequest",
                                 permission_mode="default", **data)
        self.assertEqual((rc, err), (0, ""))
        return json.loads(out)["hookSpecificOutput"] if out else None

    def test_a_spawned_session_refuses_what_would_be_a_prompt(self):
        a = self.assistant()
        self.send(a, "manager")
        m, brief = self.boot("manager")
        perms = self.settings_of(m)["permissions"]
        # Documented: `permissions.denyInsteadOfPrompting` is honored from --settings and makes Claude Code
        # refuse a call that would wait at a prompt. Nothing is allowed that was not, and the mode is untouched.
        self.assertEqual(perms, {"allow": ["Bash(asterism *)"], "denyInsteadOfPrompting": True})
        self.assertIn("This session runs unattended", brief)
        self.assertIn("tell the superior position (assistant) by mail exactly what is needed", brief)
        answer = self.ask(m)
        self.assertEqual(answer["hookEventName"], "PermissionRequest")
        decision = answer["decision"]
        self.assertEqual(sorted(decision), ["behavior", "message"])     # no `interrupt`: the session goes on
        self.assertEqual(decision["behavior"], "deny")
        for words in ('this session of the Asterism position "manager" runs unattended', "this use of Bash",
                      "Do not wait for an approval", "Go on without it if the task can be done another way",
                      "tell your superior by mail exactly what you need", "asterism mail send --to assistant"):
            self.assertIn(words, decision["message"])
        self.assertEqual([(j["session"], j["position"], j["tool"], j["what"]) for j in self.journal("permission-refused")],
                         [(m, "manager", "Bash", "rm -rf build")])
        # every kind of tool, and never an approval, whatever is asked
        for data in ({"tool_name": "Write", "tool_input": {"file_path": "/etc/hosts", "content": "x"}},
                     {"tool_name": "AskUserQuestion", "tool_input": {"questions": []}},
                     {"tool_name": "ExitPlanMode", "tool_input": {}},
                     {"tool_name": "Bash", "tool_input": {"command": "asterism mail open"},
                      "permission_suggestions": [{"type": "setMode", "mode": "bypassPermissions"}]}):
            answer = self.ask(m, **data)
            self.assertEqual(answer["decision"]["behavior"], "deny", data)
            self.assertNotIn("updatedPermissions", answer["decision"])
        # before its SessionStart has registered it under its real ID, the spawn token is enough
        with mock.patch.dict(os.environ, {"STUB_AGENTS_LAG": "1"}):
            self.send(m, "supervisor", "a part")
        p = self.only_session("supervisor", states=("starting",))
        real = self.real_id(p)
        self.envs[real] = self.session_env(p)
        self.assertIn("asterism mail send --to manager", self.ask(real)["decision"]["message"])
        # and so is the position its settings file names, when the registry does not know the token at all
        env = {"ASTERISM_SPAWN": str(uuid.uuid4()), "ASTERISM_POSITION": "staff", "CLAUDE_JOB_DIR": "/j/ab12cd34"}
        self.assertIn("asterism mail send --to lead", self.ask(str(uuid.uuid4()), env=env)["decision"]["message"])

    def test_the_users_own_sessions_keep_their_prompts(self):
        a = self.assistant()
        self.assertIsNone(self.ask(a))                   # no answer: Claude Code prompts as it always does
        self.assertNotIn("runs unattended", self.hook("session-start", a, source="resume")[1])
        # the assistant as a background session that scripts started is still the session the user talks to
        sid = self.bg_assistant()
        self.assertEqual(self.settings_of(sid)["permissions"], {"allow": ["Bash(asterism *)"]})
        self.assertIsNone(self.ask(sid))
        # a session the user opened and named a position for
        mine = str(uuid.uuid4())
        _, brief, _ = self.hook("session-start", mine, "manager", source="startup")
        self.assertEqual(registry.get(self.root, mine)["launcher"], "current")
        self.assertNotIn("runs unattended", brief)
        self.assertIsNone(self.ask(mine))
        self.assertIsNone(self.ask(str(uuid.uuid4())))   # a session Asterism has never seen
        self.assertEqual(self.journal("permission-refused"), [])
        # the plugin's hook is the same for every session: what differs is the answer
        hooks_cfg = json.loads((REPO / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertEqual([h["args"] for g in hooks_cfg["PermissionRequest"] for h in g["hooks"]],
                         [["hook", "permission-request"]])
        self.assertNotIn("matcher", hooks_cfg["PermissionRequest"][0])

    def test_prompting_can_be_turned_back_on_and_an_explicit_choice_is_kept(self):
        a = self.assistant()
        config, project = self.root / ".asterism/config.json", self.root / ".asterism/claude-settings.json"
        self.assertEqual(launchers.unattended(self.root), {"mode": "deny", "source": "config.json"})
        core.write_json(config, {"unattended_prompts": "ask"})
        self.send(a, "manager")
        m, brief = self.boot("manager")
        self.assertEqual(self.settings_of(m)["permissions"], {"allow": ["Bash(asterism *)"]})
        self.assertNotIn("runs unattended", brief)
        self.assertIsNone(self.ask(m))
        self.assertEqual(launchers.unattended(self.root), {"mode": "ask", "source": "config.json"})
        # the project's own settings file decides before the config, in either direction
        core.write_json(project, {"permissions": {"allow": ["Bash(asterism *)"], "denyInsteadOfPrompting": True}})
        self.assertEqual(launchers.unattended(self.root), {"mode": "deny", "source": "claude-settings.json"})
        self.assertEqual(self.ask(m)["decision"]["behavior"], "deny")
        core.write_json(config, {})
        mine = {"allow": ["Bash(asterism *)", "Bash(git status *)"], "deny": ["Read(./.env)"],
                "denyInsteadOfPrompting": False, "defaultMode": "acceptEdits"}
        core.write_json(project, {"permissions": mine, "model": "claude-haiku-5-5"})
        self.assertIsNone(self.ask(m))
        w = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])["session"]
        built = self.settings_of(w)
        self.assertEqual((built["permissions"], built["model"]), (mine, "claude-haiku-5-5"))   # written over nothing
        # the Permission mode column is passed on as it is, and the refusal stands beside it
        core.write_json(project, {"permissions": {"allow": ["Bash(asterism *)"]}})
        p = self.root / core.TABLE_NAME
        p.write_text(p.read_text(encoding="utf-8").replace("| 2 | close | resume | auto | - |",
                                                           "| 2 | close | resume | tmux | acceptEdits |"),
                     encoding="utf-8")
        s = json.loads(self.run_cli("session", "spawn", "supervisor")[1])["session"]
        new = [c["argv"] for c in self.calls("tmux") if c["argv"][:1] == ["new-session"]][0]
        self.assertIn("--permission-mode acceptEdits", new[-1])
        self.assertEqual(self.settings_of(s)["permissions"], {"allow": ["Bash(asterism *)"],
                                                              "denyInsteadOfPrompting": True})
        self.assertEqual(self.ask(s)["decision"]["behavior"], "deny")
        # a broken or empty project file changes nothing about the default
        project.write_text("{ not json", encoding="utf-8")
        self.assertEqual(launchers.unattended(self.root)["mode"], "deny")
        core.write_json(config, {"unattended_prompts": "sometimes"})
        self.assertEqual(launchers.unattended(self.root)["mode"], "deny")

    def test_an_orca_tab_session_may_run_the_check_orca_asks_for(self):
        a = self.assistant()
        self.run_cli("hr", "station", "manager")
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            t1 = self.send(a, "manager")
            m, _ = self.boot("manager")
            # the one command Orca asks a woken session to run, and nothing else of the Orca CLI
            self.assertEqual(self.settings_of(m)["permissions"],
                             {"allow": ["Bash(asterism *)", "Bash(orca-ide orchestration check *)"],
                              "denyInsteadOfPrompting": True})
            self.run_cli("mail", "reply", t1, "--body", "done", sid=m)
            self.hook("stop", m)
            self.send(a, "manager", "the second thing")              # woken with `orca orchestration send`
        self.assertTrue([c for c in self.calls("orca") if c["argv"][:2] == ["orchestration", "send"]])
        # a rule the project already has is not doubled, and a background session gets none
        core.write_json(self.root / ".asterism/claude-settings.json",
                        {"permissions": {"allow": ["Bash(orca-ide orchestration check *)"]}})
        s = json.loads(self.run_cli("session", "spawn", "supervisor", "--launcher", "orca-tab")[1])["session"]
        self.assertEqual(self.settings_of(s)["permissions"]["allow"], ["Bash(orca-ide orchestration check *)"])
        core.write_json(self.root / ".asterism/claude-settings.json", {"permissions": {"allow": ["Bash(asterism *)"]}})
        w = json.loads(self.run_cli("session", "spawn", "staff", "--launcher", "claude-bg")[1])["session"]
        self.assertEqual(self.settings_of(w)["permissions"]["allow"], ["Bash(asterism *)"])
        for rule in (launchers.ORCA_CHECK_RULE,):
            self.assertNotIn("(orca ", rule)             # never the bare name: outside Orca that is the screen reader


class MonitorAutostart(Base):
    """The monitor runs without being started by hand (docs/design.md 3.8): it is started when there is
    time-based work, there is one per project, it leaves when the work is done, and the user's `asterism
    monitor stop` is respected."""

    def setUp(self):
        super().setUp()
        os.environ.pop("ASTERISM_NO_MONITOR")    # in the patched environment; the patcher puts everything back
        core.write_json(self.root / ".asterism/config.json",
                        {"monitor_interval_seconds": 0.1, "monitor_idle_seconds": 0.5, "spawn_retry_seconds": 0.3})
        self.addCleanup(self.stop_monitor)

    def stop_monitor(self):
        pid = (core.read_json(self.root / ".asterism/run/monitor.json") or {}).get("pid")
        courier.monitor_stop(self.root)
        deadline = time.time() + 10
        while pid and core.pid_alive(pid) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(courier.monitor_status(self.root)["running"])       # no test leaves a monitor behind

    def running(self):
        return courier.monitor_status(self.root)["running"]

    def wait_for(self, fn, seconds=10):
        deadline = time.time() + seconds
        while time.time() < deadline and not fn():
            time.sleep(0.05)
        return fn()

    def start(self):
        """Start a monitor the way the automatic start does. It is detached on purpose and outlives the handle
        Python has for it, which is all the warning about a subprocess that still runs would say."""
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            return courier.start_monitor(self.root, auto=True)

    def test_started_when_there_is_work_one_per_project_and_gone_when_the_work_is_done(self):
        a = self.assistant()                     # a session of the user's and nothing to do: no monitor
        time.sleep(0.3)
        self.assertFalse(self.running())
        self.assertEqual(self.journal("monitor-started"), [])
        t = self.send(a, "manager")              # a position session is starting: somebody has to watch the clock
        self.assertTrue(self.wait_for(self.running))
        st = courier.monitor_status(self.root)
        self.assertEqual((st["auto"], st["autostart"], st["work"]), (True, "on", True))
        pid = st["pid"]
        for _ in range(5):                       # asked for again and again: there is one
            self.assertFalse(courier.ensure_monitor(self.root))
            courier.route_all(self.root)
        self.assertEqual(len(self.journal("monitor-started")), 1)
        env = dict(os.environ, ASTERISM_ROOT=str(self.root))
        r = subprocess.run([str(REPO / "bin/asterism"), "monitor", "run"], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("The monitor is already running (pid %d)." % pid, r.stderr)
        r = subprocess.run([str(REPO / "bin/asterism"), "monitor", "run", "--auto"], capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))                  # a second automatic start leaves quietly
        self.assertEqual(courier.monitor_status(self.root)["pid"], pid)
        # the work ends: the session answers and is closed, the assistant reads the reply
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", t, "--body", "done", sid=m)
        self.hook("stop", m)
        self.hook("prompt-submit", a)
        self.hook("stop", a)
        self.assertFalse(courier.has_work(self.root))
        self.assertTrue(self.wait_for(lambda: not self.running()))           # it left by itself
        # the lock goes first and the process a moment later: wait for it instead of racing its shutdown
        self.assertTrue(self.wait_for(lambda: not core.pid_alive(pid)))
        self.assertEqual([j["reason"] for j in self.journal("monitor-exit")], ["no work"])
        self.assertEqual(self.run_files("monitor.json"), [])

    def test_two_starts_at_the_same_moment_leave_one_monitor_and_one_line(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, {"ASTERISM_NO_MONITOR": "1"}):
            self.send(a, "manager")                             # work for a monitor, and none started yet
        # what `asterism mail send` and a session's SessionStart hook did at the same moment in the real runs
        first, second = self.start(), self.start()
        self.assertTrue(self.wait_for(self.running))
        # the one that did not get the lock leaves quietly: wait for it, do not race its shutdown
        self.assertTrue(self.wait_for(lambda: sum(core.pid_alive(x) for x in (first, second)) == 1))
        started = self.journal("monitor-started")
        self.assertEqual([(j["pid"], j["auto"]) for j in started], [(courier.monitor_status(self.root)["pid"], True)])
        self.assertIn(started[0]["pid"], (first, second))
        # it is not part of the session that started it: it carries none of that session's marks
        marks = {"CLAUDE_JOB_DIR": "/home/someone/.claude/jobs/ab12cd34", "CLAUDE_CODE_SESSION_ID": "s-1"}
        self.stop_monitor()
        with mock.patch.dict(os.environ, marks):
            pid = self.start()
        self.assertTrue(self.wait_for(self.running))
        self.assertFalse(set(marks) & set(core.PROCS.env(pid) or marks))
        self.assertEqual(launchers.leftovers({"id": "s-1", "kind": "background", "job_dir": marks["CLAUDE_JOB_DIR"]}), [])

    def test_the_time_based_work_gets_done_with_nobody_starting_anything(self):
        with mock.patch.dict(os.environ, {"ASTERISM_NO_MONITOR": "1", "STUB_CLAUDE_RC": "3"}):
            a = self.assistant()
            mid = self.send(a, "manager")        # the start fails; the next try is due after the wait
        self.assertEqual(mailbox.find(self.root, mid)[1], "new")
        self.assertFalse(self.running())
        self.hook("session-start", a, source="resume")       # any session start brings the monitor up
        self.assertTrue(self.wait_for(self.running))
        # nobody runs `asterism session retry` or `asterism monitor once`: the monitor tries again
        self.assertTrue(self.wait_for(lambda: mailbox.find(self.root, mid)[1] == "cur"))
        self.assertEqual(len(self.only_session("manager", states=("starting",))["id"]), 36)

    def test_the_users_stop_is_respected_until_they_start_it_again(self):
        a = self.assistant()
        self.send(a, "manager")
        self.assertTrue(self.wait_for(self.running))
        rc, out, _ = self.run_cli("monitor", "stop")
        self.assertEqual(rc, 0)
        self.assertIn("Monitor stopped. It is not started automatically in this project again until `asterism "
                      "monitor start`.", out)
        self.assertFalse(self.running())
        self.assertTrue(courier.has_work(self.root))                         # there is work, and still:
        self.assertFalse(courier.ensure_monitor(self.root))
        courier.route_all(self.root)
        self.hook("session-start", a, source="resume")
        time.sleep(0.4)
        self.assertFalse(self.running())
        st = json.loads(self.run_cli("monitor", "status")[1])
        self.assertEqual((st["running"], st["autostart"]),
                         (False, "off: `asterism monitor stop` was run; `asterism monitor start` turns it on again"))
        self.assertEqual(len(self.journal("monitor-started")), 1)
        rc, out, _ = self.run_cli("monitor", "start")
        self.assertIn("Monitor started, pid", out)
        self.assertTrue(self.wait_for(self.running))
        st = courier.monitor_status(self.root)
        self.assertEqual((st["auto"], st["autostart"]), (False, "on"))       # theirs: it stays until they stop it
        self.assertIn("already running", self.run_cli("monitor", "start")[1])

    def test_off_in_the_config_and_what_counts_as_work(self):
        core.write_json(self.root / ".asterism/config.json", {"monitor_autostart": False})
        self.assertFalse(courier.has_work(self.root))                        # a fresh project
        mailbox.send(self.root, "manager", None, "assistant", "for the user", "text", type="notice")
        courier.route_all(self.root)
        self.assertFalse(courier.has_work(self.root))    # only the user opening a session moves that mail on
        a = self.assistant()
        self.assertTrue(courier.has_work(self.root))     # delivered to it and not acknowledged yet
        self.hook("stop", a)
        self.assertFalse(courier.has_work(self.root))    # the user's own session is not watched by the clock
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):
            mid = self.send(a, "manager")
        self.assertTrue(courier.has_work(self.root))     # mail that waits for the next try
        self.assertFalse(courier.ensure_monitor(self.root))
        self.assertTrue(courier.monitor_status(self.root)["autostart"].startswith("off: `monitor_autostart` is false"))
        self.run_cli("session", "retry", "manager")
        self.assertTrue(courier.has_work(self.root))     # a position session that is starting
        m, _ = self.boot("manager")
        self.run_cli("mail", "reply", mid, "--body", "done", sid=m)
        self.hook("stop", m)
        self.hook("prompt-submit", a)
        self.hook("stop", a)
        self.assertFalse(courier.has_work(self.root))
        time.sleep(0.3)
        self.assertFalse(self.running())
        self.assertEqual(self.journal("monitor-started"), [])


class Assistant(Base):
    def test_background_detection(self):
        self.assertFalse(assistant.status({"CLAUDE_CODE_SESSION_ID": "x"})["background"])
        self.assertTrue(assistant.status({"CLAUDE_JOB_DIR": "/j"})["background"])
        sid = str(uuid.uuid4())
        agents = self.tmp / "agents.json"
        agents.write_text(json.dumps([{"sessionId": sid, "kind": "background", "id": "ab12cd34"}]), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(agents), "CLAUDE_CODE_SESSION_ID": sid}):
            st = assistant.status_checked()
        self.assertEqual((st["background"], st["short_id"]), (True, "ab12cd34"))
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(agents)}):
            rc, out, _ = self.run_cli("assistant", "background", sid=sid)
        self.assertEqual((rc, out.strip()), (0, "This session is already a background session. Nothing to do."))
        rc, out, _ = self.run_cli("assistant", "status", sid=sid)
        self.assertEqual((json.loads(out)["background"], json.loads(out)["holder"]), (False, None))
        # a session the registry does not know as the assistant cannot ask to be turned into one
        rc, _, err = self.run_cli("assistant", "background", sid=str(uuid.uuid4()))
        self.assertEqual(rc, 1)
        self.assertIn("not a registered session of the assistant", err)

    def test_brief_tells_an_interactive_assistant_that_nobody_has_to_type_anything(self):
        sid = str(uuid.uuid4())
        _, out, _ = self.hook("session-start", sid, source="startup")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Position of this session: assistant", ctx)
        self.assertIn("This session is interactive", ctx)
        self.assertIn("`asterism assistant background` turns it into a background session now, with nobody "
                      "typing `/bg`", ctx)
        self.assertNotIn("the user types", ctx)

    def test_clear_hands_over_to_the_new_session(self):
        a = self.assistant()
        boss_task = mailbox.send(self.root, "manager", None, "assistant", "please confirm", "content", type="task")
        mailbox.claim(self.root, mailbox.find(self.root, boss_task["id"])[0], a)
        self.run_cli("assistant", "handoff", "write", "--body",
                     "The user wants a login feature; passed to the manager, waiting for the reply.", sid=a)
        self.hook("session-end", a, reason="clear")
        b = str(uuid.uuid4())
        _, out, _ = self.hook("session-start", b, source="clear")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("The user wants a login feature", ctx)
        self.assertIn(boss_task["id"], ctx)
        new, old = registry.get(self.root, b), registry.get(self.root, a)
        self.assertEqual((new["position"], new["successor_of"]), ("assistant", a))
        self.assertEqual((old["state"], old["successor"]), ("retired", b))
        self.assertEqual(mailbox.find(self.root, boss_task["id"])[0]["claimed_by"], b)

    def test_reply_follows_successor_after_clear(self):
        a = self.assistant()
        t1 = self.send(a, "manager")
        m, _ = self.boot("manager")
        self.hook("session-end", a, reason="clear")
        b = str(uuid.uuid4())
        self.hook("session-start", b, source="clear")
        self.run_cli("mail", "reply", t1, "--body", "all finished", sid=m)
        _, out, _ = self.hook("prompt-submit", b)
        self.assertIn("all finished", out)

    def test_threshold_prompts_for_handoff_once_and_never_retires_assistant(self):
        a = self.assistant()
        kw = dict(transcript_path=self.transcript(340000), context_window={"context_window_size": 1000000})
        _, out, _ = self.hook("stop", a, **kw)
        self.assertIn("asterism assistant handoff write", json.loads(out)["reason"])
        self.assertEqual(self.hook("stop", a, **kw)[1], "")
        s = registry.get(self.root, a)
        self.assertEqual((s["state"], s["retiring"]), ("live", False))
        self.assertFalse([c for c in self.calls("claude") if c["argv"][:1] == ["stop"]])

    def test_compaction_reinjects_handoff(self):
        a = self.assistant()
        self.run_cli("assistant", "handoff", "write", "--body", "handoff point A", sid=a)
        _, out, _ = self.hook("pre-compact", a, trigger="auto")
        self.assertIn("handoff point A", out)
        _, out, _ = self.hook("session-start", a, source="compact")
        self.assertIn("handoff point A", out)

    def test_a_background_assistant_is_the_session_scripts_spawned_and_the_user_talks_to(self):
        sid = self.bg_assistant(boot=False)
        call = [c["argv"] for c in self.calls("claude") if "--bg" in c["argv"]][0]
        self.assertNotIn("--session-id", call)                  # `claude --bg` assigns the ID itself
        (stub,) = self.stub_sessions()
        rec = registry.get(self.root, sid)
        self.assertEqual((sid, rec["handle"]), (stub["sessionId"], stub["id"]))
        self.assertEqual((rec["position"], rec["launcher"]), ("assistant", "claude-bg"))
        _, out, _ = self.hook("session-start", sid, source="startup")
        self.assertIn("This session is a background session", out)
        self.assertIn("a new session then takes the position over by itself", out)
        rec = registry.get(self.root, sid)                      # still the session scripts spawned, not `current`
        self.assertEqual((rec["launcher"], rec["kind"], rec["state"]), ("claude-bg", "background", "live"))
        self.assertEqual(len(registry.sessions(self.root, position="assistant")), 1)
        # when the listing does not show the session yet, it is registered under its spawn token for the moment
        self.hook("session-end", sid, reason="other")
        registry.retire(self.root, sid, "test")
        with mock.patch.dict(os.environ, {"STUB_AGENTS_LAG": "1"}):
            self.assertEqual(assistant.start(self.root, attach=False, say=lambda text: None, terminal=False), 0)
        held = assistant.holder(self.root)
        self.assertEqual((held["pending"], held["handle"]), (True, self.stub_sessions()[-1]["id"]))
        registry.retire(self.root, held["id"], "test")
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_UNTRUSTED": "1"}), self.assertRaises(core.AsterismError) as e:
            assistant.start(self.root, attach=False, say=lambda text: None, terminal=False)
        self.assertIn("accept the trust prompt", str(e.exception))
        self.assertEqual(len(registry.sessions(self.root, position="assistant")), 2)   # the failed one left nothing


class FakeProcs:
    """Stands in for core.PROCS: what /proc would say about a few processes."""

    def __init__(self, table):
        self.table = table

    def stat(self, pid):
        row = self.table.get(pid)
        return {k: row[k] for k in ("comm", "ppid", "sid", "tty")} if row else None

    def env(self, pid):
        row = self.table.get(pid)
        return None if row is None or row.get("env") is None else dict(row["env"])


class AssistantLifecycle(Base):
    """The assistant without `/bg` and `/clear` (docs/design.md 5 and 9.3): a background session from the
    start that `asterism assistant start` follows, a handover at the context limit, an assistant the user
    opened that becomes a background session or goes on as one, and mail that wakes it. The claude stub
    behaves as Claude Code was measured to on 2026-12-31."""

    def setUp(self):
        super().setUp()
        self.said, self.briefs = [], {}
        patcher = mock.patch.object(assistant, "CARRY_WAIT_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---- helpers ----
    def open(self, runner=None, terminal=True, **kw):
        """`asterism assistant start`, with a stand-in for `claude attach` in the user's terminal."""
        return assistant.start(self.root, runner=runner or (lambda argv: 0), say=self.said.append,
                               terminal=terminal, **kw)

    def background(self):
        """The assistant as a background session that has started: (session ID, short ID)."""
        sid = self.bg_assistant()
        return sid, registry.get(self.root, sid)["handle"]

    def interactive(self, env=None):
        """An assistant the user opened with plain `claude`; the claude stub knows its conversation."""
        sid = str(uuid.uuid4())
        rows = self.stub_sessions()
        rows.append({"id": None, "sessionId": sid, "name": "chat", "kind": "interactive", "cwd": str(self.root),
                     "pid": os.getpid(), "state": None, "status": "idle", "running": True, "options": []})
        core.write_json(self.state, rows)
        self.hook("session-start", sid, source="startup", env=env)
        return sid

    def ends(self, sid, reason="other"):
        """The process of a session ends (its terminal was closed), and its SessionEnd hook runs."""
        rows = self.stub_sessions()
        for r in rows:
            if r["sessionId"] == sid:
                r.update(running=False, pid=None, status=None)
        core.write_json(self.state, rows)
        return self.hook("session-end", sid, reason=reason)

    def boot_spawn(self, token, source="startup", short=None):
        """The SessionStart of the session the claude stub started for a spawn token."""
        name = launchers.session_name("assistant", token)
        row = [s for s in self.stub_sessions() if s.get("running") and (s["id"] == short if short
                                                                         else s.get("name") == name)][-1]
        env = dict(json.loads(launchers.settings_path(self.root, token).read_text(encoding="utf-8"))["env"],
                   CLAUDE_JOB_DIR="/home/someone/.claude/jobs/%s" % row["id"])
        self.envs[row["sessionId"]] = env
        self.briefs[row["sessionId"]] = self.hook("session-start", row["sessionId"], source=source)[1]
        self.prompted(row["sessionId"])          # the prompt it was started with, as Claude Code sends it
        return row["sessionId"]

    @contextlib.contextmanager
    def successor(self, starts=True, source="startup", during=None):
        """While a handover runs: the session that takes over starts, which its SessionStart shows, or it
        never does. `during` is called first, in the moment the position is moving."""
        real, booted = assistant._await_start, []

        def fake(root, sid, token, run, seconds):
            if during:
                during()
            if starts:
                booted.append(self.boot_spawn(token, source, run.get("copy")))
            return real(root, sid, token, run, seconds if starts else 0.0)
        with mock.patch.object(assistant, "_await_start", fake):
            yield booted

    def usage(self, tokens):
        return dict(transcript_path=self.transcript(tokens), context_window={"context_window_size": 1000000})

    def at_the_limit(self, sid):
        """A background assistant whose context usage reached the threshold and that wrote its handoff note."""
        self.hook("stop", sid, **self.usage(60000))            # its first turn: what the brief alone takes
        _, out, _ = self.hook("stop", sid, **self.usage(340000))
        self.run_cli("assistant", "handoff", "write", "--body", "The user wants a login feature.", sid=sid)
        return json.loads(out)["reason"]

    def claude(self, *what):
        return [c["argv"] for c in self.calls("claude")
                if ("--bg" in c["argv"] if what == ("--bg",) else c["argv"][:len(what)] == list(what))]

    def task_for(self, sid):
        """A task the assistant session has taken and not answered."""
        task = mailbox.send(self.root, "manager", None, "assistant", "please confirm", "content", type="task")
        mailbox.claim(self.root, mailbox.find(self.root, task["id"])[0], sid)
        return task["id"]

    def notice(self, text="for the user"):
        return mailbox.send(self.root, "manager", None, "assistant", text, "text of %s" % text, type="notice")["id"]

    # ---- asterism assistant start ----
    def test_start_opens_the_assistant_in_the_background_and_ends_when_the_user_leaves(self):
        seen = []

        def attach(argv):                        # attached to at once; its SessionStart arrives meanwhile
            seen.append(argv)
            held = assistant.holder(self.root)
            self.assertEqual(held["state"], "starting")
            self.envs[held["id"]] = self.session_env(held)
            self.hook("session-start", held["id"], source="startup")
            return 0
        self.assertEqual(self.open(runner=attach), 0)
        (stub,) = self.stub_sessions()
        self.assertNotIn("--session-id", self.claude("--bg")[0])
        self.assertEqual(seen, [[str(STUBS / "claude"), "attach", stub["id"]]])
        rec = registry.get(self.root, stub["sessionId"])
        self.assertEqual((rec["position"], rec["launcher"], rec["handle"]), ("assistant", "claude-bg", stub["id"]))
        self.assertIn("Started the assistant as background session %s." % stub["id"], self.said)
        # `claude attach` returned 0 and the session runs: the user left, and is told how to come back
        self.assertIn("it keeps running in the background as session %s" % stub["id"], self.said[-1])
        # opening it again finds it; nothing else is started
        self.said.clear()
        del seen[:]
        self.open(runner=lambda argv: seen.append(argv) or 0)
        self.assertEqual((len(self.stub_sessions()), len(seen)), (1, 1))
        self.assertEqual(self.said[0], "The assistant is background session %s." % stub["id"])
        self.assertEqual(self.open(attach=False, runner=lambda argv: self.fail("attached")), 0)
        rc, out, _ = self.run_cli("assistant", "status")
        self.assertEqual(json.loads(out)["holder"], {"session": rec["id"], "short_id": stub["id"], "state": "live"})

    def test_start_ends_when_somebody_stopped_the_session_and_opens_a_stopped_one_again(self):
        sid, short = self.background()

        def stopped(argv):                       # while attached: `claude stop`, Ctrl+X in agent view, or a crash
            core.run_cmd([core.tool("claude"), "stop", short])
            self.hook("session-end", sid, reason="other")
            return 0
        self.assertEqual(self.open(runner=stopped), 0)
        self.assertIn("is stopped; its conversation is kept", self.said[-1])
        self.assertEqual(registry.get(self.root, sid)["state"], "closed")
        # the next start attaches to it all the same: `claude attach` restarts a stopped session under its ID
        self.said.clear()
        with mock.patch.object(assistant, "_attach", lambda argv: core.run_cmd(argv)[0]):
            self.assertEqual(assistant.start(self.root, say=self.said.append, terminal=True), 0)
        self.assertIn("which is stopped; opening it resumes it", self.said[0])
        self.assertEqual(self.claude("attach"), [["attach", short]])
        (stub,) = self.stub_sessions()
        self.assertEqual((stub["sessionId"], stub["running"], len(self.claude("--bg"))), (sid, True, 1))

    def test_start_attaches_again_when_the_session_was_restarted_to_be_given_mail(self):
        sid, short = self.background()
        self.hook("stop", sid)                                 # idle, and no mail waiter
        attached = []

        def woken(argv):
            attached.append(argv)
            if len(attached) == 1:               # while the user is attached, mail arrives and the courier wakes it
                mail = self.notice()
                self.assertEqual(courier.route_all(self.root)[-1]["action"], "woken")
                rec = registry.get(self.root, sid)
                self.assertEqual((rec["wakes"], rec["state"], bool(rec["waking"])), (1, "starting", True))
                self.hook("session-start", sid, source="resume")
                self.assertEqual(mailbox.find(self.root, mail)[0]["claimed_by"], sid)
            return 0
        self.assertEqual(self.open(runner=woken), 0)
        self.assertEqual(attached, [[str(STUBS / "claude"), "attach", short]] * 2)   # carried over, same session
        self.assertEqual(self.said[1:], ["The assistant session was restarted to be given mail. Attaching to it again.",
                                         assistant.DETACHED % short])
        self.assertEqual(self.claude("stop"), [["stop", short]])
        resume = [c for c in self.claude("--bg") if "--resume" in c][0]
        self.assertEqual(resume[:3], ["--bg", "--resume", sid])                 # no flag: the same session, no copy
        self.assertEqual((len(resume), len(self.stub_sessions())), (4, 1))
        # While the restart is under way, `claude attach` having returned does not mean the user left: the wrapper
        # waits for the session's SessionStart instead of attaching beside the resume
        registry.set_fields(self.root, sid, waking=core.now_ts(), wakes=2)
        waited = []

        def back(seconds):
            waited.append(seconds)
            self.hook("session-start", sid, source="resume")
        nxt, told = assistant.after_attach(self.root, registry.get(self.root, sid), 1, sleep=back)
        self.assertEqual((nxt["id"], len(waited)), (sid, 1))
        self.assertIn("restarted to be given mail", told)
        # a mark that nothing clears goes stale instead of holding the terminal for ever
        registry.set_fields(self.root, sid, waking=core.now_ts() - 3600)
        self.assertEqual(assistant.after_attach(self.root, registry.get(self.root, sid), 2,
                                                sleep=lambda s: self.fail("waited"))[0], None)

    def test_start_lets_claude_code_show_its_trust_dialog_and_accepts_nothing_itself(self):
        real_call = subprocess.call

        def at_a_terminal(argv, **kw):           # the command gets the user's terminal: Claude Code can show a dialog
            env = kw.pop("env")                  # what the product hands to `claude`: no session marks
            self.assertFalse(set(core.SESSION_MARKS) & set(env))
            return real_call(argv, env=dict(env, STUB_TERMINAL="1"), stdout=subprocess.DEVNULL, **kw)
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_UNTRUSTED": "1"}), \
                mock.patch.object(subprocess, "call", at_a_terminal):
            with self.assertRaises(core.AsterismError) as e:   # the user declines, or leaves the dialog
                self.open(runner=lambda argv: self.fail("attached"))
            self.assertIn("was not trusted in Claude Code's dialog", str(e.exception))
            self.assertIn("Its own dialog follows; the choice is yours.", self.said[-1])
            self.assertEqual(len(self.claude("--bg")), 2)      # once with pipes, once with the terminal
            self.assertEqual((registry.sessions(self.root), self.stub_sessions(), self.run_files("settings-*")),
                             ([], [], []))
            self.assertEqual(issue.reports(self.root), [])     # the user's choice is not a problem in Asterism
            self.assertEqual(registry.load(self.root)["holds"], {})
            with self.assertRaises(core.AsterismError) as e:   # no terminal: no dialog can appear
                self.open(terminal=False)
            self.assertIn("accept the trust prompt", str(e.exception))
            self.assertEqual(len(self.claude("--bg")), 3)
            seen = []

            def attach(argv):
                seen.append(argv)
                held = assistant.holder(self.root)
                self.envs[held["id"]] = self.session_env(held)
                self.hook("session-start", held["id"], source="startup")
                return 0
            with mock.patch.dict(os.environ, {"STUB_TRUST_DIALOG": "accept"}):
                self.assertEqual(self.open(runner=attach), 0)
        (stub,) = self.stub_sessions()                         # found by its name: nothing could be read
        self.assertEqual(seen, [[str(STUBS / "claude"), "attach", stub["id"]]])
        self.assertEqual(assistant.holder(self.root)["id"], stub["sessionId"])
        text = (REPO / "lib/asterism/assistant.py").read_text(encoding="utf-8") + \
            (REPO / "lib/asterism/launchers.py").read_text(encoding="utf-8")
        self.assertNotIn("hasTrustDialogAccepted", text)       # nothing here writes or reads the trust record

    # ---- the mail waiter of a session that comes back (a defect of 0.5.0) ----
    def test_a_session_that_comes_back_without_a_prompt_has_a_mail_waiter(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 5})
        sid, short = self.background()
        self.hook("session-end", sid, reason="other")          # stopped: `claude stop`, or the daemon after an idle hour
        self.assertEqual(registry.get(self.root, sid)["state"], "closed")
        result, buf, real_stderr = {}, io.StringIO(), sys.stderr
        sys.stderr = buf
        try:
            # `claude attach` restarts it, with no prompt. SessionStart runs both hooks side by side, and the
            # waiter is there before the registry says that the session runs again. In 0.5.0 it left at once.
            th = threading.Thread(target=lambda: result.update(rc=hooks.wait_mail(self.root, {"session_id": sid})))
            th.start()
            time.sleep(0.4)
            self.assertTrue(th.is_alive())
            self.assertFalse(courier.waiter_alive(self.root, sid))
            self.hook("session-start", sid, source="resume")
            deadline = time.time() + 5
            while time.time() < deadline and not courier.waiter_alive(self.root, sid):
                time.sleep(0.05)
            self.assertTrue(courier.waiter_alive(self.root, sid))
            mail = self.notice("after the restart")
            self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned")
            th.join(5)
        finally:
            sys.stderr = real_stderr
        self.assertEqual(result["rc"], 2)
        self.assertIn("after the restart", buf.getvalue())
        self.assertEqual(mailbox.find(self.root, mail)[0]["claimed_by"], sid)
        self.assertEqual(self.claude("stop"), [])              # woken by its waiter: nothing was stopped for it

    # ---- the handover at the context limit ----
    def test_at_the_limit_a_new_session_takes_the_position_over(self):
        sid, short = self.background()
        task = self.task_for(sid)
        asked = self.at_the_limit(sid)
        self.assertIn("a new session takes over the assistant position with a fresh context", asked)
        self.assertIn("asterism assistant handoff write --body-file", asked)
        self.assertEqual(len(self.claude("--bg")), 1)          # the note comes first: nothing is started yet
        with self.successor() as booted:
            self.assertEqual(self.hook("stop", sid, **self.usage(341000))[1], "")
        (new,) = booted
        old, rec = registry.get(self.root, sid), registry.get(self.root, new)
        self.assertEqual((old["state"], old["successor"], old["retire_reason"], old["closed_reason"], old["handover"]),
                         ("retired", new, "handed over at the context limit", "handed over", None))
        self.assertEqual((rec["state"], rec["launcher"], rec["successor_of"], rec["position"], rec["pending"]),
                         ("live", "claude-bg", sid, "assistant", False))
        call = self.claude("--bg")[-1]                         # a new session with a fresh context, not a resume
        self.assertNotIn("--resume", call)
        self.assertIn("takes over the Asterism assistant position from session %s" % sid, call[-1])
        self.assertEqual(self.claude("stop"), [["stop", short]])                 # the predecessor, by its short ID
        # its open task moved, and the successor's brief had it together with the handoff note
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], new)
        self.assertIn("The user wants a login feature.", self.briefs[new])
        self.assertIn(task, self.briefs[new])
        self.assertEqual(registry.current(self.root, sid)["id"], new)            # replies to its mail follow
        self.assertEqual([(j["kind"], j["session"], j["successor_of"]) for j in self.journal("handover")],
                         [("limit", new, sid)])
        self.assertEqual(assistant.holder(self.root)["id"], new)
        # the settings file of the predecessor goes with it; the successor's stays
        self.assertEqual(self.run_files("settings-*"), ["settings-%s.json" % rec["spawn"]])
        # A threshold below what the brief alone takes is not answered with a chain of handovers: the successor is
        # over it from its first turn on, and hands over only when its context has grown
        self.assertEqual(self.hook("stop", new, **self.usage(340000))[1], "")
        self.assertEqual(self.hook("stop", new, **self.usage(350000))[1], "")
        self.assertEqual((len(self.claude("--bg")), registry.get(self.root, new).get("handoff_prompted")), (2, None))
        self.assertIn("handoff write", self.hook("stop", new, **self.usage(430000))[1])

    def test_a_handover_that_cannot_start_its_session_leaves_the_position_where_it_was(self):
        sid, short = self.background()
        task = self.task_for(sid)
        self.at_the_limit(sid)
        own = self.run_files("settings-*")
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):               # `claude --bg` fails
            self.hook("stop", sid, **self.usage(341000))
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["state"], rec["handover"], rec["successor"], rec["handover_failed"]["failures"]),
                         ("live", None, None, 1))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], sid)    # the mail came back
        self.assertEqual((len(registry.sessions(self.root)), self.run_files("settings-*")), (1, own))
        self.assertEqual(registry.current(self.root, sid)["id"], sid)
        notices = [m for m in mailbox.listing(self.root, "assistant", "new") if m["from"]["position"] == "hr"]
        self.assertEqual(len(notices), 1)
        self.assertIn("could not hand over to a new session at the context limit", notices[0]["body"])
        self.assertIn("Claude Code compacts on its own near the limit", notices[0]["body"])
        self.hook("prompt-submit", sid)                        # it reads the notice, and its next turn ends
        self.hook("stop", sid, **self.usage(342000))           # not tried again at once
        self.assertEqual(len(self.claude("--bg")), 2)
        # later: the session starts and never shows up (its hooks do not run). It is stopped again and forgotten.
        registry.set_fields(self.root, sid, handover_failed=dict(rec["handover_failed"], ts=0))

        def typed():                             # and the user types into it in that very moment
            self.assertIn("It is kept", self.hook("prompt-submit", sid, prompt="remember PINEAPPLE")[1])
        with self.successor(starts=False, during=typed):
            self.hook("stop", sid, **self.usage(343000))
        lost = self.stub_sessions()[-1]
        self.assertEqual((lost["running"], self.claude("stop")), (False, [["stop", lost["id"]]]))
        # the prompt it refused is not lost with the handover: it gets it back as mail to show to the user
        (kept,) = [m for m in mailbox.listing(self.root, "assistant", "new") if m["from"]["position"] == "user"]
        self.assertEqual(kept["to"]["session"], sid)
        self.assertIn("remember PINEAPPLE", kept["body"])
        self.assertIn("which it then did not do", kept["body"])
        self.assertEqual(self.run_files("carry-*"), [])
        self.assertIn("remember PINEAPPLE", self.hook("prompt-submit", sid)[1])
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["state"], rec["handover"], rec["handover_failed"]["failures"],
                          rec["handover_failed"]["cause"]), ("live", None, 2, "never-started"))
        self.assertEqual((len(registry.sessions(self.root)), self.run_files("settings-*")), (1, own))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], sid)
        self.assertEqual(len([m for box in ("new", "cur", "done") for m in mailbox.listing(self.root, "assistant", box)
                              if m["from"]["position"] == "hr"]), 1)                 # told once
        # neither failure is explained by the environment: both are recorded as problems in Asterism itself
        self.assertEqual(sorted((r["component"], r["kind"]) for r in issue.reports(self.root)),
                         [("assistant", "session-never-started"), ("assistant", "spawn-failed")])
        # and then it works
        registry.set_fields(self.root, sid, handover_failed=dict(rec["handover_failed"], ts=0))
        with self.successor() as booted:
            self.hook("stop", sid, **self.usage(344000))
        self.assertEqual((registry.get(self.root, sid)["state"], mailbox.find(self.root, task)[0]["claimed_by"]),
                         ("retired", booted[0]))

    def test_a_prompt_before_or_during_the_handover_is_never_lost(self):
        sid, short = self.background()
        self.at_the_limit(sid)
        planned = []
        with mock.patch.object(assistant, "handover_schedule",
                               lambda root, s, hid, delay=None: planned.append((s, hid))):
            self.hook("stop", sid, **self.usage(341000))
            # Planned, not begun (the two seconds after the turn ended): a prompt calls it off and is processed
            self.assertEqual(self.hook("prompt-submit", sid, prompt="one more thing")[1], "")
            self.assertFalse(assistant.handover_run(self.root, *planned[0]))     # the process finds nothing to do
            rec = registry.get(self.root, sid)
            self.assertEqual((rec["handover"], rec["handoff_prompted"], rec["activity"]), (None, False, "busy"))
            self.assertEqual(len(self.claude("--bg")), 1)
            # what it did since is not in the note: the note is asked for again, and then the handover is planned anew
            self.assertIn("handoff write", self.hook("stop", sid, **self.usage(342000))[1])
            self.hook("stop", sid, **self.usage(343000))
            self.assertEqual(len(planned), 2)
            # a turn the mail waiter started counts the same: a session that is busy again does not hand over
            registry.set_fields(self.root, sid, activity="busy")
            self.assertFalse(assistant.handover_run(self.root, *planned[1]))
            self.hook("stop", sid, **self.usage(343500))
            self.assertEqual(len(planned), 3)
        self.assertEqual([j["why"] for j in self.journal("handover-cancelled")], ["a prompt reached the session"])
        self.assertEqual(len(self.journal("handover-skipped")), 2)
        # Begun: the session that takes over is starting. This one must not take the prompt, or the two would part
        # ways. The prompt is refused, kept, and the user is told.
        shown = []

        def typed():
            shown.append(json.loads(self.hook("prompt-submit", sid, prompt="remember PINEAPPLE")[1]))
        with self.successor(during=typed) as booted:
            self.assertTrue(assistant.handover_run(self.root, *planned[2]))
        (new,) = booted
        self.assertEqual(shown[0]["decision"], "block")
        self.assertIn("this session did not take the prompt. It is kept", shown[0]["reason"])
        self.assertEqual(registry.get(self.root, sid)["activity"], "idle")       # it did not start a turn with it
        # Nobody was attached through `asterism assistant start`, so the new session gets it as mail, which asks it
        # to show the text to the user: a session does not take hook output for the user's own prompt (measured)
        (mail,) = mailbox.listing(self.root, "assistant", "new")
        self.assertEqual((mail["to"]["session"], mail["from"]["position"], mail["type"]), (new, "user", "notice"))
        self.assertIn("remember PINEAPPLE", mail["body"])
        self.assertIn("Show it to the user as it is", mail["body"])
        self.assertEqual(self.run_files("carry-*"), [])
        self.assertIn("remember PINEAPPLE", self.hook("stop", new)[1])           # it reaches the new session
        # afterwards the old session is not the assistant: whoever types there is told where the assistant is
        out = json.loads(self.hook("prompt-submit", sid, prompt="hello")[1])
        self.assertEqual(out["decision"], "block")
        self.assertIn("no longer holds the assistant position, and the prompt was not processed", out["reason"])
        self.assertIn("background session %s now" % registry.get(self.root, new)["handle"], out["reason"])
        self.assertIn("no longer holds the assistant position", self.hook("session-start", sid, source="resume")[1])
        self.assertEqual(registry.get(self.root, sid)["state"], "retired")       # reopened, it stays retired

    def test_start_follows_the_handover_and_carries_a_prompt_typed_meanwhile(self):
        sid, short = self.background()
        self.at_the_limit(sid)
        attached = []

        def typed():
            self.hook("prompt-submit", sid, prompt="remember PINEAPPLE")

        def attach(argv):
            attached.append(argv)
            if len(attached) == 1:
                # while the user is attached, the turn ends at the limit and the position moves; the process that
                # moves it is still waiting for somebody to pick the prompt up
                with self.successor(during=typed), mock.patch.object(assistant, "carried_to_mail", lambda *a, **k: 0):
                    self.hook("stop", sid, **self.usage(341000))
            return 0
        self.assertEqual(self.open(runner=attach), 0)
        new = registry.current(self.root, sid)
        claude = str(STUBS / "claude")
        # carried over without the user typing anything, and the prompt with them, as a prompt of their own
        self.assertEqual(attached, [[claude, "attach", short], [claude, "--resume", new["id"], "remember PINEAPPLE"]])
        self.assertEqual(self.said[1:], [
            "The assistant position moved to session %s (handed over at the context limit). Attaching to it."
            % new["handle"], "Passing on what you typed while the assistant was moving.", assistant.DETACHED % new["handle"]])
        self.assertEqual(self.run_files("carry-*"), [])
        self.assertEqual(assistant.carried_to_mail(self.root, sid, new["id"]), 0)         # not delivered twice
        self.assertEqual(mailbox.listing(self.root, "assistant", "new"), [])
        self.assertEqual([(j["session"], j["to"], j["prompts"]) for j in self.journal("prompt-carried")],
                         [(sid, new["id"], 1)])
        # without a terminal the prompt cannot be sent that way: plain attach, and the mail route delivers it
        assistant.carry_prompt(self.root, sid, "again")
        self.assertEqual(assistant.attach_argv(self.root, new, False, self.said.append), [claude, "attach", new["handle"]])
        self.assertEqual(assistant.carried_to_mail(self.root, sid, new["id"]), 1)

    def test_a_handover_whose_process_is_gone_is_settled_by_sync(self):
        sid, short = self.background()
        task = self.task_for(sid)
        self.at_the_limit(sid)
        with mock.patch.object(assistant, "handover_schedule", lambda *a, **k: None):    # the process never ran
            self.hook("stop", sid, **self.usage(341000))
        self.assertEqual(registry.get(self.root, sid)["handover"]["stage"], "scheduled")
        self.assertTrue(courier.has_work(self.root))           # so the monitor runs, and `hr sync` with it
        self.assertEqual(hr.sync(self.root), [])               # not overdue yet
        registry.change(self.root, sid, lambda s: s["handover"].update(ts=0))
        with self.successor() as booted:
            self.assertEqual([c["change"] for c in hr.sync(self.root)], ["its handover was overdue; done"])
        new = booted[0]
        self.assertEqual((registry.get(self.root, sid)["state"], mailbox.find(self.root, task)[0]["claimed_by"]),
                         ("retired", new))
        # one that began and whose process died before the end: finished when the successor did start ...
        self.at_the_limit(new)
        registry.set_fields(self.root, new, ctx_first=1)

        class Died(Exception):
            pass

        def dies(*a, **k):
            raise Died()
        with self.successor() as booted, mock.patch.object(assistant, "_finish", dies), self.assertRaises(Died):
            self.hook("stop", new, **self.usage(345000))
        third = booted[0]
        self.assertEqual(registry.get(self.root, new)["handover"]["stage"], "switching")
        self.assertEqual(hr.sync(self.root), [])
        registry.change(self.root, new, lambda s: s["handover"].update(switching_ts=0))
        self.assertEqual([c["change"] for c in hr.sync(self.root)], ["its handover was finished"])
        self.assertEqual((registry.get(self.root, new)["state"], registry.get(self.root, new)["successor"],
                          mailbox.find(self.root, task)[0]["claimed_by"]), ("retired", third, third))
        # ... and undone when it never did: the position and the mail stay where they were
        self.at_the_limit(third)
        registry.set_fields(self.root, third, ctx_first=1)
        with self.successor(starts=False), mock.patch.object(assistant, "_undo", dies), self.assertRaises(Died):
            self.hook("stop", third, **self.usage(346000))
        registry.change(self.root, third, lambda s: s["handover"].update(switching_ts=0))
        self.assertEqual([c["change"] for c in hr.sync(self.root)], ["its handover was undone"])
        rec = registry.get(self.root, third)
        self.assertEqual((rec["state"], rec["handover"], rec["successor"], mailbox.find(self.root, task)[0]["claimed_by"]),
                         ("live", None, None, third))
        self.assertEqual(len([s for s in registry.sessions(self.root) if s["state"] != "retired"]), 1)

    # ---- an assistant the user opened with plain `claude` ----
    def test_an_interactive_assistant_turns_itself_into_a_background_session(self):
        a = self.interactive()
        task = self.task_for(a)
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1000/default,1,0"}):
            rc, out, _ = self.run_cli("assistant", "background", sid=a)
        self.assertEqual(rc, 0)
        self.assertIn("When this turn ends, the assistant becomes a background session", out)
        self.assertIn("Nobody has to type anything", out)
        # the view is opened now, and the session is told what was opened: it says only what happened
        self.assertIn("A tmux window named `assistant` was opened for it just now.", out)
        self.assertEqual(registry.get(self.root, a)["view"]["how"], "tmux")
        self.assertEqual(self.claude("--bg"), [])              # the position does not move before the turn ends
        with self.successor(source="fork") as booted:
            self.assertEqual(self.hook("stop", a)[1], "")
        (new,) = booted
        (call,) = self.claude("--bg")
        # a copy of the conversation, asked for as one, with the flags a session the user opened has no saved copy of
        self.assertEqual(call[:4], ["--bg", "--resume", a, "--fork-session"])
        for flag in ("--name", "--plugin-dir", "--settings"):
            self.assertIn(flag, call)
        self.assertIn("continues the conversation of session %s" % a, call[-1])
        old, rec = registry.get(self.root, a), registry.get(self.root, new)
        self.assertEqual((old["state"], old["successor"], old["retire_reason"]),
                         ("retired", new, "became a background session at the user's request"))
        self.assertEqual((rec["state"], rec["launcher"], rec["kind"], rec["successor_of"]),
                         ("live", "claude-bg", "background", a))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], new)
        self.assertIn(task, self.briefs[new])
        # Nothing touches the user's terminal: the original is neither stopped nor closed, and nothing is typed
        self.assertEqual((self.claude("stop"), self.calls("orca")), ([], []))
        self.assertTrue([s for s in self.stub_sessions() if s["sessionId"] == a][0]["running"])
        # the new view is opened beside it, in a window of its own that does not take the focus
        (window,) = [c["argv"] for c in self.calls("tmux")]
        self.assertEqual(window[:6], ["new-window", "-d", "-P", "-F", "#{window_id}", "-n"])
        self.assertEqual(window[6], "assistant")
        # it waits for the session that takes over from this one, and starts none of its own
        self.assertTrue(window[-1].endswith("bin/asterism assistant start --await %s" % a))
        self.assertEqual([j["view"] for j in self.journal("handover")], ["tmux"])
        self.assertNotIn("send-keys", json.dumps(self.calls("tmux")))
        # whoever types into the original is told where the assistant is, and the prompt is not processed
        out = json.loads(self.hook("prompt-submit", a, prompt="hi")[1])
        self.assertEqual(out["decision"], "block")
        self.assertIn("The assistant is background session %s now" % rec["handle"], out["reason"])
        self.assertIn("a tmux window named `assistant` was opened for it", out["reason"])
        self.assertEqual(registry.get(self.root, a)["activity"], "idle")
        rc, out, _ = self.run_cli("assistant", "background", sid=a)
        self.assertIn("This session no longer holds the assistant position", out)
        self.assertEqual(len(self.claude("--bg")), 1)
        # `asterism assistant start` opens the background session, wherever it is run
        seen = []
        self.open(runner=lambda argv: seen.append(argv) or 0)
        self.assertEqual(seen, [[str(STUBS / "claude"), "attach", rec["handle"]]])

    def test_where_the_new_view_is_opened(self):
        cmd_end = "bin/asterism assistant start"
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_x", "ORCA_WORKTREE_ID": "w"}):
            how, where, handle = assistant.open_view(self.root)    # inside Orca: a tab of its own
        self.assertEqual((where, handle[:10]), (str(self.root), "term_stub_"))
        (tab,) = [c["argv"] for c in self.calls("orca")]
        self.assertEqual((how, tab[:4], tab[4:6]), ("orca-tab", ["terminal", "create", "--worktree", "path:%s" % self.root],
                                                    ["--title", "assistant"]))
        self.assertTrue(tab[tab.index("--command") + 1].endswith(cmd_end))
        self.assertNotIn("--focus", tab)
        # a background session carries Orca markers that are not its own (item 18): nothing is opened from them
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_x", "CLAUDE_JOB_DIR": "/j/ab12"}):
            self.assertEqual(assistant.open_view(self.root)[0], None)
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_x", "STUB_ORCA_UNKNOWN_WORKSPACE": "1"}):
            how, why, _ = assistant.open_view(self.root)       # no workspace Orca knows is or contains the project
        self.assertEqual((how, why), (None, "Orca knows no workspace that is the project or contains it"))
        how, why, _ = assistant.open_view(self.root)           # a plain terminal: the user is told
        self.assertEqual((how, why), (None, "this session runs neither inside tmux nor inside Orca"))
        core.write_json(self.root / ".asterism/config.json", {"assistant_view": "none"})
        with mock.patch.dict(os.environ, {"TMUX": "/tmp/tmux-1000/default,1,0"}):
            self.assertEqual(assistant.open_view(self.root)[0], None)
        self.assertEqual((len(self.calls("orca")), self.calls("tmux")), (3, []))
        core.write_json(self.root / ".asterism/config.json", {})
        a = self.interactive()                                 # and then the session says how to open it
        rc, out, _ = self.run_cli("assistant", "background", sid=a)
        command = "env ASTERISM_ROOT=%s %s assistant start" % (self.root, REPO / "bin/asterism")
        self.assertIn("No tab or window was opened for it (this session runs neither inside tmux nor inside Orca). "
                      "The one command that opens the assistant, in any terminal: `%s`." % command, out)
        self.assertNotIn("was opened for it just now", out)
        with self.successor(source="fork"):
            self.hook("stop", a)
        told = json.loads(self.hook("prompt-submit", a, prompt="hi")[1])["reason"]
        self.assertIn("`asterism assistant start` opens it in a terminal.", told)
        self.assertNotIn("was opened for it", told)

    def test_the_view_opens_in_the_orca_workspace_that_contains_the_project(self):
        # F2 2.9: the project is a subfolder of a workspace Orca knows. Version 0.6.0 asked for a tab in the
        # project itself, got `selector_not_found`, opened nothing and had already said that a tab would open.
        inside = {"ORCA_TERMINAL_HANDLE": "term_x", "ORCA_WORKTREE_ID": "w", "STUB_ORCA_WORKSPACES": str(self.tmp)}
        a = self.interactive()
        with mock.patch.dict(os.environ, inside):
            rc, out, _ = self.run_cli("assistant", "background", sid=a)
        first, lookup, second = [c for c in self.calls("orca")]
        self.assertEqual(first["argv"][:4], ["terminal", "create", "--worktree", "path:%s" % self.root])
        self.assertEqual((lookup["argv"], lookup["cwd"]), (["worktree", "current", "--json"], str(self.root)))
        where = os.path.realpath(str(self.tmp))
        self.assertEqual(second["argv"][:6], ["terminal", "create", "--worktree", "path:%s" % where,
                                              "--title", "assistant"])
        # the tab is the workspace's, and the command is started in the project folder, whatever shell it is
        command = second["argv"][second["argv"].index("--command") + 1]
        self.assertEqual(command, "env -C %s env ASTERISM_ROOT=%s %s assistant start --await %s"
                         % (self.root, self.root, REPO / "bin/asterism", a))
        self.assertIn("An Orca tab named `assistant` was opened for it just now, in the Orca workspace at %s."
                      % where, out)
        view = registry.get(self.root, a)["view"]
        self.assertEqual((view["how"], view["detail"], view["handle"][:10]), ("orca-tab", where, "term_stub_"))
        self.assertEqual([(j["how"], j["handle"]) for j in self.journal("view")], [("orca-tab", view["handle"])])
        with self.successor(source="fork") as booted:
            self.hook("stop", a)
        self.assertEqual(len(self.calls("orca")), 3)           # nothing is opened a second time
        told = json.loads(self.hook("prompt-submit", a, prompt="hi")[1])["reason"]
        self.assertIn("an Orca tab named `assistant` was opened for it", told)
        # the view waits for the move and then shows the session that took over; it starts none itself
        seen, said = [], []
        rc = assistant.start(self.root, runner=lambda argv: seen.append(argv) or 0, say=said.append, terminal=True,
                             moving=a)
        self.assertEqual((rc, seen), (0, [[str(STUBS / "claude"), "attach", registry.get(self.root, booted[0])["handle"]]]))
        self.assertEqual(len(self.claude("--bg")), 1)

    def test_a_view_whose_move_never_comes_says_so_and_starts_nothing(self):
        a = self.interactive()
        said = []
        with mock.patch.object(assistant, "MOVE_WAIT_SECONDS", 0.5):
            rc = assistant.start(self.root, runner=lambda argv: self.fail("nothing to attach to"), say=said.append,
                                 terminal=True, moving=a)
        self.assertEqual(rc, 1)
        self.assertIn("The assistant did not move to the background", said[-1])
        self.assertEqual((self.claude("--bg"), len(registry.sessions(self.root))), ([], 1))
        # while it is asked for, the view waits; when the request is gone and nothing took over, it gives up
        registry.set_fields(self.root, a, convert_requested=core.iso())
        ticks = []

        def sleep(seconds):
            ticks.append(seconds)
            if len(ticks) == 3:
                registry.set_fields(self.root, a, convert_requested=None)
            time.sleep(0.75)
        self.assertIsNone(assistant.await_move(self.root, a, sleep=sleep))
        self.assertGreaterEqual(len(ticks), 5)

    def test_an_assistant_whose_terminal_closes_with_work_pending_goes_on_in_the_background(self):
        a = self.interactive()
        t = self.send(a, "manager")                            # a task it sent that is not answered yet
        self.assertEqual(assistant.pending_work(self.root, a), [t])
        with self.successor(source="resume") as booted:
            self.ends(a, reason="other")                       # the reason Claude Code gives when a terminal closes
        self.assertEqual(booted, [a])                          # continued in place: the same session ID
        call = [c for c in self.claude("--bg") if "--resume" in c][-1]
        self.assertEqual(call[:3], ["--bg", "--resume", a])
        self.assertNotIn("--fork-session", call)
        for flag in ("--name", "--plugin-dir", "--settings"):  # an interactive session has no saved options
            self.assertIn(flag, call)
        rec = registry.get(self.root, a)
        self.assertEqual((rec["state"], rec["launcher"], rec["kind"], rec["handle"], rec["handover"], rec["successor"]),
                         ("live", "claude-bg", "background", a[:8], None, None))
        self.assertEqual(len(registry.sessions(self.root, position="assistant")), 1)
        self.assertEqual(registry.current(self.root, rec["spawn"])["id"], a)
        self.assertEqual(self.journal("handover")[-1]["in_place"], True)
        self.assertEqual(self.journal("became-background")[-1]["session"], a)
        # the reply to its task reaches it, with nobody there: it is a background session that mail wakes
        m, _ = self.boot("manager")
        self.hook("stop", a)
        self.run_cli("mail", "reply", t, "--body", "all finished", sid=m)
        woken = [c for c in self.claude("--bg") if "--resume" in c][-1]
        self.assertEqual((woken[:3], len(woken)), (["--bg", "--resume", a], 4))  # no flag now: it has saved options
        self.assertIn("all finished", woken[3])
        self.assertEqual(self.claude("stop"), [["stop", a[:8]]])
        self.hook("session-start", a, source="resume")
        self.hook("stop", a)
        self.assertEqual((assistant.holder(self.root)["id"], assistant.pending_work(self.root, a)), (a, []))
        self.assertEqual(len(self.stub_sessions()), 2)         # the assistant and the manager: no copy anywhere

    def test_when_an_ended_assistant_is_not_continued(self):
        def n():
            return len([c for c in self.claude("--bg") if "--resume" in c])
        b = self.interactive()
        self.ends(b)                                           # nothing pending: nothing is lost by its end
        self.assertEqual((n(), registry.get(self.root, b)["state"]), (0, "closed"))
        for reason in ("clear", "resume", "logout"):           # the process goes on, or nobody is logged in
            c = self.interactive()
            self.task_for(c)
            self.ends(c, reason=reason)
            self.assertEqual((n(), registry.get(self.root, c).get("handover")), (0, None), reason)
        core.write_json(self.root / ".asterism/config.json", {"assistant_continue": "never"})
        d = self.interactive()
        task = self.task_for(d)
        self.ends(d)
        self.assertEqual((n(), registry.get(self.root, d)["state"]), (0, "closed"))
        core.write_json(self.root / ".asterism/config.json", {})
        # a session the user opened for another position is not the assistant
        e = str(uuid.uuid4())
        self.hook("session-start", e, "manager", source="startup")
        self.hook("session-end", e, reason="other")
        self.assertEqual(n(), 0)
        # its process is still there after all (the registry was wrong, or it runs somewhere else): nothing is
        # started beside it, and no failure is recorded
        f = self.interactive()
        self.task_for(f)
        with mock.patch.object(launchers, "STOP_WAIT_SECONDS", 0.2):
            self.hook("session-end", f, reason="other")        # the stub still lists it with a process
        rec = registry.get(self.root, f)
        self.assertEqual((n(), rec["handover"], rec.get("handover_failed"), rec["successor"]), (0, None, None, None))
        self.assertEqual(self.journal("handover-failed")[-1]["cause"], "still-running")
        self.assertEqual(len(registry.sessions(self.root, position="assistant")), 6)       # no entry was left
        # by hand, for one that ended earlier: the same continuation
        with self.successor(source="resume") as booted:
            rc, out, _ = self.run_cli("assistant", "resume-bg", d)
        self.assertEqual((rc, booted, n()), (0, [d], 1))
        self.assertIn("goes on as background session %s" % d[:8], out)
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], d)
        self.assertEqual(self.run_cli("assistant", "resume-bg", d)[0], 1)        # it is a background session now

    def test_a_process_that_was_killed_is_noticed_by_sync_and_a_copy_takes_the_place(self):
        a = self.interactive()
        task = self.task_for(a)
        rows = self.stub_sessions()
        # killed before any hook ran; and here Claude Code does not continue it in place but starts a copy (it
        # does for a session that has saved options): the copy takes the place, as it does for any spawn
        rows[0].update(running=False, pid=None, kind="background", id=a[:8])
        core.write_json(self.state, rows)
        registry.set_fields(self.root, a, pid=4194000)         # no such process
        with self.successor(source="resume") as booted:
            changes = hr.sync(self.root)
        self.assertEqual([c["change"] for c in changes], ["closed; it goes on as a background session"])
        (new,) = booted
        self.assertNotEqual(new, a)
        old, rec = registry.get(self.root, a), registry.get(self.root, new)
        self.assertEqual((old["state"], old["successor"], old["retire_reason"]),
                         ("retired", new, "continued as a background session after its process ended"))
        self.assertEqual((rec["state"], rec["launcher"], rec["successor_of"]), ("live", "claude-bg", a))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], new)
        self.assertEqual(self.journal("resume-copied"), [])    # not a resume the courier ran

    def test_bg_typed_by_the_user_moves_the_position_to_the_session_claude_code_goes_on_in(self):
        a = self.interactive()
        task = self.task_for(a)
        planned = []
        with mock.patch.object(assistant, "handover_schedule", lambda root, s, hid, delay=None: planned.append((s, hid))):
            self.ends(a, reason="prompt_input_exit")           # what `/bg` does to the session it is typed into
        self.assertEqual(len(planned), 1)                      # it ended with work pending
        # Claude Code goes on in a new background session under a new ID, and records where it came from
        b, job = str(uuid.uuid4()), self.tmp / "jobs" / "ad7eabb4"
        job.mkdir(parents=True)
        core.write_json(job / "state.json", {"sessionId": b, "movedFromSessionId": a, "interactiveLineage": True})
        self.envs[b] = {"CLAUDE_JOB_DIR": str(job)}
        _, brief, _ = self.hook("session-start", b, source="fork")
        old, rec = registry.get(self.root, a), registry.get(self.root, b)
        self.assertEqual((old["state"], old["successor"], old["retire_reason"]),
                         ("retired", b, "moved to the background with /bg"))
        self.assertEqual((rec["launcher"], rec["handle"], rec["kind"], rec["successor_of"]),
                         ("claude-bg", "ad7eabb4", "background", a))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], b)
        self.assertIn(task, brief)
        self.assertFalse(assistant.handover_run(self.root, *planned[0]))         # the position has moved already
        self.assertEqual((self.claude("--bg"), assistant.holder(self.root)["id"]), ([], b))
        # Without that record (the files of a job are not a stable interface) the new session is a session of its
        # own, and one the user dispatched stays the user's: scripts neither stop it nor hand its position over
        c, job = str(uuid.uuid4()), self.tmp / "jobs" / "c0ffee11"
        job.mkdir(parents=True)
        self.envs[c] = {"CLAUDE_JOB_DIR": str(job)}
        self.hook("session-start", c, source="fork")
        self.hook("stop", c, **self.usage(60000))
        self.hook("stop", c, **self.usage(340000))
        self.hook("stop", c, **self.usage(350000))
        rec = registry.get(self.root, c)
        self.assertEqual((rec["launcher"], rec["handle"], rec["kind"], rec.get("handover")),
                         ("current", None, "background", None))
        self.notice()
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned, waiting for the session to claim it")
        self.assertEqual((self.claude("--bg"), self.claude("stop"), assistant.holder(self.root)["id"]), ([], [], b))

    # ---- mail reaches an idle assistant without the user ----
    def test_mail_wakes_an_idle_background_assistant_and_resumes_a_stopped_one(self):
        sid, short = self.background()
        self.hook("stop", sid)                                 # idle; the stub starts no mail waiter
        first = self.notice("the first")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "woken")
        self.assertEqual(self.claude("stop"), [["stop", short]])
        resume = [c for c in self.claude("--bg") if "--resume" in c]
        self.assertEqual((len(resume), resume[0][:3], len(resume[0])), (1, ["--bg", "--resume", sid], 4))
        self.assertIn("the first", resume[0][3])               # the mail is the prompt, and there is no flag
        self.hook("session-start", sid, source="resume")
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["wakes"], rec["waking"], rec["state"], rec["activity"]), (1, None, "live", "busy"))
        self.assertEqual((mailbox.find(self.root, first)[0]["claimed_by"], len(self.stub_sessions())), (sid, 1))
        # only while it is idle: in a turn, the end of the turn delivers
        second = self.notice("the second")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned")
        self.assertIn("the second", self.hook("stop", sid)[1])
        # with a waiter it is the waiter that wakes it
        self.hook("stop", sid)
        marker = self.root / ".asterism/run" / ("wait-%s.json" % sid)
        core.write_json(marker, {"pid": os.getpid()})
        third = self.notice("the third")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned")
        self.assertEqual(mailbox.find(self.root, third)[0]["to"]["session"], sid)
        marker.unlink()
        # a stop that fails stops nothing, resumes nothing and leaves no mark behind
        with mock.patch.dict(os.environ, {"STUB_STOP_RC": "1"}):
            self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned, waiting for the session to claim it")
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["wakes"], rec["waking"], rec["state"], len(self.claude("stop"))), (1, None, "live", 2))
        self.assertEqual(len([c for c in self.claude("--bg") if "--resume" in c]), 1)
        # a session that is giving the position away is left alone
        registry.set_fields(self.root, sid, handover={"id": "x", "kind": "limit", "stage": "switching",
                                                      "switching_ts": core.now_ts()})
        pos = table.load(self.root).get("assistant")
        self.assertEqual(launchers.wake(self.root, pos, registry.get(self.root, sid), "text"), (False, None))
        registry.set_fields(self.root, sid, handover=None)
        self.assertEqual((len(self.claude("stop")), self.calls("orca"), self.calls("tmux")), (2, [], []))
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "woken")    # the stop works again
        self.hook("session-start", sid, source="resume")
        self.hook("stop", sid)
        # its process is gone (the user stopped it, or the daemon did after an idle hour): mail resumes it
        core.run_cmd([core.tool("claude"), "stop", short])
        self.hook("session-end", sid, reason="other")
        self.assertEqual(registry.get(self.root, sid)["state"], "closed")
        self.assertFalse(courier.has_work(self.root))
        fourth = self.notice("the fourth")
        self.assertTrue(courier.has_work(self.root))           # so that a failed resume is tried again
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "resumed")
        last = [c for c in self.claude("--bg") if "--resume" in c][-1]
        self.assertEqual((last[:3], len(last)), (["--bg", "--resume", sid], 4))
        self.assertIn("the fourth", last[3])
        self.assertEqual((mailbox.find(self.root, fourth)[0]["claimed_by"], len(self.stub_sessions())), (sid, 1))

    def test_mail_starts_no_assistant_and_waits_for_one_the_user_opened_in_a_plain_terminal(self):
        mail = self.notice()
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "wait")     # nobody holds the position
        self.assertEqual(self.calls("claude"), [])
        a = self.interactive()                                 # its SessionStart delivers
        self.assertEqual(mailbox.find(self.root, mail)[0]["claimed_by"], a)
        self.hook("stop", a)
        again = self.notice("again")                           # idle, no waiter, a plain terminal: the next prompt
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned, waiting for the session to claim it")
        self.assertEqual((self.claude("stop"), self.claude("--bg"), self.calls("orca")), ([], [], []))
        self.assertIn("again", self.hook("prompt-submit", a)[1])
        self.hook("stop", a)
        self.ends(a)                                           # ended with nothing pending: it is not brought back
        self.notice("later")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "wait")
        self.assertEqual((self.claude("--bg"), courier.has_work(self.root)), ([], False))

    def test_the_monitor_watches_the_assistant_only_while_something_is_under_way(self):
        sid = self.bg_assistant(boot=False)
        self.assertTrue(courier.has_work(self.root))           # starting: a spawn that never starts has to be noticed
        self.hook("session-start", sid, source="startup")
        self.hook("stop", sid)
        self.assertFalse(courier.has_work(self.root))          # idle for hours: nothing to watch
        registry.set_fields(self.root, sid, waking=core.now_ts())
        self.assertTrue(courier.has_work(self.root))
        registry.set_fields(self.root, sid, waking=None)
        self.send(sid, "manager")
        self.assertTrue(courier.has_work(self.root))           # a position session it started is watched as before

    # ---- the Orca terminal of an assistant the user opened ----
    HANDLE = "term_5cc18f78"

    def tree(self, **claude):
        """What /proc says about a session started in an Orca terminal (measured): `claude` and the shell above
        it sit on the terminal and carry its handle; the terminal host that started the shell does not."""
        me, env = os.getpid(), {"ORCA_TERMINAL_HANDLE": self.HANDLE}
        return {me: dict({"comm": "claude", "ppid": 500, "sid": 500, "tty": 34835, "env": dict(env)}, **claude),
                500: {"comm": "bash", "ppid": 82994, "sid": 500, "tty": 34835, "env": dict(env)},
                82994: {"comm": "orca-terminal-h", "ppid": 1, "sid": 82994, "tty": 0, "env": {}}}

    def test_a_terminal_handle_is_taken_only_when_it_is_certainly_the_sessions_own(self):
        env = {"ORCA_TERMINAL_HANDLE": self.HANDLE, "ORCA_WORKTREE_ID": "w"}
        me = os.getpid()

        def own(tree, **more):
            with mock.patch.object(core, "PROCS", FakeProcs(tree)):
                return core.own_orca_terminal(dict(env, **more), me)
        self.assertEqual(own(self.tree()), (self.HANDLE, 34835))
        nested = self.tree(ppid=400)                           # a shell started from the terminal's shell: still its own
        nested[400] = dict(nested[500], ppid=500, sid=500)
        self.assertEqual(own(nested), (self.HANDLE, 34835))
        self.assertIsNone(own(self.tree(), CLAUDE_JOB_DIR="/home/u/.claude/jobs/ab12cd34"))   # a background session
        self.assertIsNone(core.own_orca_terminal({"ORCA_WORKTREE_ID": "w"}, me))               # no handle at all
        self.assertIsNone(own(self.tree(tty=0)))               # no terminal of its own
        tmux = self.tree(tty=34900)                            # a tmux pane: the server that started its shell
        tmux[500].update(tty=34900, ppid=777)                  # inherited the handle from the terminal it was started in
        tmux[777] = {"comm": "tmux: server", "ppid": 1, "sid": 777, "tty": 0, "env": dict(env)}
        self.assertIsNone(own(tmux))
        unreadable = self.tree()
        unreadable[82994]["env"] = None                        # what started the shell cannot be read: not certain
        self.assertIsNone(own(unreadable))
        other = self.tree()
        other[500]["env"] = {"ORCA_TERMINAL_HANDLE": "term_another"}             # the shell is another terminal's
        self.assertIsNone(own(other))
        self.assertIsNone(own({}))                             # the process is gone
        # the real /proc of this test process proves nothing about a made-up handle
        self.assertIsNone(core.own_orca_terminal(env, me))

    def test_an_interactive_assistant_is_woken_through_its_own_orca_terminal_and_no_other(self):
        terminals = self.tmp / "terminals.json"
        core.write_json(terminals, {self.HANDLE: {}})
        env = {"ORCA_TERMINAL_HANDLE": self.HANDLE, "ORCA_WORKTREE_ID": "w", "STUB_ORCA_TERMINALS": str(terminals)}

        def sends():
            return [c["argv"] for c in self.calls("orca") if c["argv"][:2] == ["orchestration", "send"]]
        with mock.patch.dict(os.environ, env), mock.patch.object(core, "PROCS", FakeProcs(self.tree())):
            a = self.interactive()
            rec = registry.get(self.root, a)
            self.assertEqual((rec["launcher"], rec["handle"], rec["orca_handle"], rec["orca_tty"]),
                             ("current", None, self.HANDLE, 34835))
            self.hook("stop", a)
            mail = self.notice()
            self.assertEqual(courier.route_all(self.root)[-1]["action"], "woken")
            calls = [c["argv"] for c in self.calls("orca")]
            self.assertEqual(calls[0], ["terminal", "show", "--terminal", self.HANDLE, "--json"])   # checked first
            self.assertEqual(calls[1][:4], ["orchestration", "send", "--to", self.HANDLE])
            self.assertEqual((len(calls), mailbox.find(self.root, mail)[0]["claimed_by"]), (2, a))
            self.assertNotIn("terminal send", json.dumps(calls))                 # nothing is typed by Asterism
            self.hook("stop", a)
            # whatever makes the handle doubtful right before sending: nothing is sent, and the handle is dropped
            doubts = (("Orca does not list the terminal as connected", {self.HANDLE: {"connected": False}}, {}),
                      ("Orca does not list the terminal as connected", {}, {}),                      # closed since
                      ("Orca does not list the terminal as connected", {self.HANDLE: {"orphaned": True}}, {}),
                      ("Orca does not see a Claude session in the terminal", {self.HANDLE: {"agentIdentity": None}}, {}),
                      ("the process on record is no longer that session in that terminal", None, {"comm": "bash"}),
                      ("the process on record is no longer that session in that terminal", None, {"tty": 34999}),
                      ("the process on record is no longer that session in that terminal", None,
                       {"env": {"ORCA_TERMINAL_HANDLE": "term_another"}}),
                      ("the process on record is no longer that session in that terminal", None,
                       {"env": {"ORCA_TERMINAL_HANDLE": self.HANDLE, "CLAUDE_JOB_DIR": "/j/ab12"}}))
            for why, known, claude in doubts:
                self.hook("session-start", a, source="resume")                   # it has the handle again
                self.hook("stop", a)
                self.assertEqual(registry.get(self.root, a)["orca_handle"], self.HANDLE)
                core.write_json(terminals, {self.HANDLE: {}} if known is None else known)
                self.notice()
                with mock.patch.object(core, "PROCS", FakeProcs(self.tree(**claude))):
                    acts = courier.route_all(self.root)
                self.assertEqual(acts[-1]["action"], "assigned, waiting for the session to claim it", why)
                self.assertEqual((len(sends()), registry.get(self.root, a)["orca_handle"]), (1, None), why)
                self.assertEqual(self.journal("terminal-dropped")[-1]["why"], why)
                self.assertEqual(len(courier.route_all(self.root)), len(acts))   # and it is not looked at again
                self.hook("prompt-submit", a)                                    # the next prompt delivers
            core.write_json(terminals, {self.HANDLE: {}})
            n = len(self.calls("orca"))
            # the session becomes a background session: the terminal is no longer its own
            self.hook("session-start", a, source="resume")
            self.task_for(a)
            with self.successor(source="resume"):
                self.ends(a)
            rec = registry.get(self.root, a)
            self.assertEqual((rec["launcher"], rec["orca_handle"], rec["orca_tty"]), ("claude-bg", None, None))
            self.hook("stop", a)
            self.notice()
            self.assertEqual(courier.route_all(self.root)[-1]["action"], "woken")        # by a stop and a resume
            self.assertEqual(len(self.calls("orca")), n)
        # a session in a tmux pane that merely inherited a handle never records one, and is never sent to
        tmux = self.tree(tty=34900)
        tmux[500].update(tty=34900, ppid=777)
        tmux[777] = {"comm": "tmux: server", "ppid": 1, "sid": 777, "tty": 0, "env": {"ORCA_TERMINAL_HANDLE": self.HANDLE}}
        with mock.patch.dict(os.environ, env), mock.patch.object(core, "PROCS", FakeProcs(tmux)):
            b = self.interactive()
            self.assertEqual(registry.get(self.root, b)["orca_handle"], None)
            self.hook("stop", b)
            self.notice()
            courier.route_all(self.root)
        self.assertEqual((len(self.calls("orca")), len(sends())), (n, 1))

    # ---- what the real-session verification found on the assistant's own side (docs/design.md 9.5) ----
    def dead_pid(self):
        """The ID of a process that has ended."""
        p = subprocess.Popen(["true"])
        p.wait(10)
        return p.pid

    def killed(self, sid):
        """The process of a session is gone and no hook ran: the registry still calls it live."""
        rows = self.stub_sessions()
        for r in rows:
            if r["sessionId"] == sid:                          # (a background session stays listed, without a process)
                r.update(running=False, pid=None, status=None, crashed=r.get("kind") == "background")
        core.write_json(self.state, rows)
        registry.set_fields(self.root, sid, pid=self.dead_pid(), pid_start=1)

    def bg_job(self, origin):
        """What `/bg`, typed into session `origin`, leaves before the new session reports: a background session
        under a new ID, and a job whose state.json names the session it came from. Returns its session ID."""
        b = str(uuid.uuid4())
        job = self.tmp / "jobs" / b[:8]
        job.mkdir(parents=True)
        core.write_json(job / "state.json", {"sessionId": b, "movedFromSessionId": origin, "interactiveLineage": True})
        rows = self.stub_sessions()
        rows.append({"id": b[:8], "sessionId": b, "name": "chat", "kind": "background", "cwd": str(self.root),
                     "pid": os.getpid(), "state": "done", "status": "idle", "running": True, "options": []})
        core.write_json(self.state, rows)
        self.envs[b] = {"CLAUDE_JOB_DIR": str(job)}
        return b

    def running(self):
        """The session IDs the claude stub runs right now."""
        return sorted(s["sessionId"] for s in self.stub_sessions() if s.get("running"))

    def holds(self, sid, task):
        """Session `sid` and no other holds the assistant position and the open task."""
        self.assertEqual(assistant.holder(self.root)["id"], sid)
        self.assertEqual([s["id"] for s in registry.sessions(self.root, position="assistant")
                          if s["state"] != "retired" and not s.get("pending")], [sid])
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], sid)

    def test_a_session_continued_in_place_takes_its_first_prompt_and_the_mail_injected_at_its_start(self):
        a = self.interactive()
        task = self.task_for(a)
        self.hook("stop", a)
        waiting = self.notice("while nobody looked")           # a plain terminal and no waiter: the next prompt
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned, waiting for the session to claim it")
        # The terminal is closed. The claude stub does what Claude Code does for the session it continues: its
        # SessionStart, and then UserPromptSubmit for the prompt it was started with (STUB_HOOKS).
        with mock.patch.dict(os.environ, {"STUB_HOOKS": "1"}):
            self.ends(a)
        (row,) = [s for s in self.stub_sessions() if s["sessionId"] == a]
        self.assertTrue(row["prompt"].startswith("The process of this session ended while work was still pending"))
        self.assertNotIn("blocked", row)                       # version 0.7.0: refused by Asterism's own hook
        rec = registry.get(self.root, a)
        self.assertEqual((rec["state"], rec["activity"], rec["launcher"], rec["kind"], rec["handover"], rec["successor"]),
                         ("live", "busy", "claude-bg", "background", None, None))
        self.assertEqual((self.journal("prompt-kept"), self.run_files("carry-*")), ([], []))
        self.assertEqual([(j["how"], j["session"]) for j in self.journal("adopt")][-1], ("in place", a))
        self.assertEqual(self.journal("handover")[-1]["in_place"], True)
        # the mail that waited was injected at its start, and the turn its first prompt started handles it
        self.assertEqual([(j["mail"], j["how"]) for j in self.journal("claim") if j["session"] == a][-1],
                         (waiting, "start"))
        self.assertEqual(mailbox.find(self.root, waiting)[0]["state"], "delivered")
        self.envs[a] = dict(json.loads(Path(rec["settings"]).read_text(encoding="utf-8"))["env"],
                            CLAUDE_JOB_DIR=rec["job_dir"])
        self.hook("stop", a)
        self.assertEqual((mailbox.find(self.root, waiting)[1], mailbox.find(self.root, task)[0]["claimed_by"]),
                         ("done", a))
        self.assertEqual(len(registry.sessions(self.root, position="assistant")), 1)
        # Should its SessionStart not have taken the spawn's entry in, the hook of that first prompt does: the
        # prompt reaches the session the position is moving to, not one that is giving it away
        b = self.interactive()
        self.task_for(b)
        seen = []

        def first_prompt():
            token = registry.get(self.root, b)["handover"]["successor"]
            env = {"ASTERISM_SPAWN": token, "CLAUDE_JOB_DIR": str(self.tmp / "jobs" / b[:8])}
            seen.append(self.hook("prompt-submit", b, env=env, prompt=self.first_prompt(b))[1])
        with self.successor(starts=False, during=first_prompt):
            self.ends(b)
        rec = registry.get(self.root, b)
        self.assertEqual((seen, rec["state"], rec["activity"], rec["launcher"], rec["handover"]),
                         ([""], "live", "busy", "claude-bg", None))
        self.assertEqual((self.journal("prompt-kept"), self.run_files("carry-*"), self.journal("handover-failed")),
                         ([], [], []))
        # A first prompt of Asterism's own that version 0.7.0 kept is never shown to anybody as the user's,
        # and a kept prompt that nobody passed on reaches the session that holds the position
        assistant.carry_prompt(self.root, a, assistant._first_prompt("continue", a))
        assistant.carry_prompt(self.root, a, "remember PINEAPPLE")
        stale = time.time() - 3600
        os.utime(str(self.root / ".asterism/run" / ("carry-%s.json" % a)), (stale, stale))
        self.assertIn({"session": a, "change": "1 prompt(s) kept during a handover were passed on as mail"},
                      hr.sync(self.root))
        (kept,) = [m for m in mailbox.listing(self.root, "assistant", "new") if m["from"]["position"] == "user"]
        self.assertIn("remember PINEAPPLE", kept["body"])
        self.assertEqual((kept["to"]["session"], self.run_files("carry-*")), (a, []))

    def test_bg_and_the_continuation_meet_in_either_order_and_one_session_holds_the_position(self):
        # `/bg` ends the session it is typed into with the reason `/exit` gives too, so a session with work
        # pending plans its continuation; and Claude Code goes on in a background session of its own.
        # (The session `/bg` starts reporting first is test_bg_typed_by_the_user_... above.)
        # 1. The continuation is faster and runs already, in place, when that session reports
        a = self.interactive()
        task = self.task_for(a)
        with self.successor(source="resume") as booted:
            self.ends(a, reason="prompt_input_exit")
        self.assertEqual((booted, self.running()), ([a], [a]))
        b = self.bg_job(a)
        self.hook("session-start", b, source="fork")
        old, rec = registry.get(self.root, a), registry.get(self.root, b)
        self.assertEqual((old["state"], old["successor"], old["retire_reason"], old["closed_reason"]),
                         ("retired", b, "moved to the background with /bg", "its continuation was not needed"))
        self.assertEqual((rec["launcher"], rec["handle"], rec["successor_of"]), ("claude-bg", b[:8], a))
        self.holds(b, task)
        self.assertEqual((self.running(), self.claude("stop")), ([b], [["stop", a[:8]]]))    # nothing beside it
        self.assertEqual([(j["session"], j["heir"], j["sessions"]) for j in self.journal("continuation-dropped")],
                         [(a, b, [a])])
        self.assertEqual([(j["session"], j["handle"], j["ok"]) for j in self.journal("stray-stopped")],
                         [(a, a[:8], True)])
        self.assertEqual(registry.current(self.root, a)["id"], b)              # replies to its mail follow
        # The mark of a continuation that was dropped keeps the monitor looking, and goes after a while
        self.assertTrue(courier.has_work(self.root))
        registry.set_fields(self.root, a, stray=dict(old["stray"], ts=0))
        hr.sync(self.root)
        self.assertEqual(([s["id"] for s in registry.sessions(self.root) if s.get("stray")], self.running()), ([], [b]))
        # A session that gave its place away gives nothing to a second `/bg` of it: that one is a session of
        # its own, which scripts neither stop nor hand over
        g = self.bg_job(a)
        self.hook("session-start", g, source="fork")
        rec = registry.get(self.root, g)
        self.assertEqual((rec["launcher"], rec.get("successor_of"), assistant.holder(self.root)["id"]),
                         ("current", None, b))

    def test_the_session_bg_started_reports_while_the_continuation_is_being_started(self):
        c = self.interactive()
        task = self.task_for(c)
        heirs = []

        def reports():
            heirs.append(self.bg_job(c))
            self.hook("session-start", heirs[0], source="fork")
        with self.successor(starts=False, during=reports):
            self.ends(c, reason="prompt_input_exit")
        (d,) = heirs
        self.holds(d, task)
        self.assertEqual(self.running(), [d])                  # what `claude --bg --resume` had started is stopped
        self.assertEqual((registry.get(self.root, c)["state"], registry.get(self.root, c)["successor"]), ("retired", d))
        self.assertEqual([(j["session"], j["heir"], j["handle"]) for j in self.journal("handover-void")],
                         [(c, d, c[:8])])
        # nothing failed: nothing is counted, recorded or told, and nothing of the attempt is left
        self.assertEqual((self.journal("handover-failed"), issue.reports(self.root)), ([], []))
        self.assertEqual([m for box in ("new", "cur") for m in mailbox.listing(self.root, "assistant", box)
                          if m["from"]["position"] == "hr"], [])
        self.assertEqual(([s for s in registry.sessions(self.root) if s.get("pending")], self.run_files("settings-*")),
                         ([], []))

    def test_the_session_bg_started_takes_the_place_of_a_copy_that_continued_first(self):
        # Claude Code continued the ended session as a copy, and then the session `/bg` started reports
        e = self.interactive()
        task = self.task_for(e)
        rows = self.stub_sessions()
        for r in rows:
            if r["sessionId"] == e:                            # (a session with saved options is copied on resume)
                r.update(kind="background", id=e[:8])
        core.write_json(self.state, rows)
        with self.successor(source="resume") as booted:
            self.ends(e, reason="prompt_input_exit")
        (copy,) = booted
        self.assertNotEqual(copy, e)
        self.holds(copy, task)
        f = self.bg_job(e)
        self.hook("session-start", f, source="fork")
        self.holds(f, task)
        self.assertEqual((self.running(), registry.current(self.root, e)["id"]), ([f], f))
        self.assertEqual([(j["session"], j["ok"]) for j in self.journal("stray-stopped")], [(copy, True)])
        # a copy that has held the position for a while is not a continuation that is racing a `/bg` any more
        registry.set_fields(self.root, f, takeover="continue", created=core.iso(time.time() - 3600))
        registry.set_fields(self.root, copy, retire_reason=assistant.REASONS["continue"])
        self.assertIsNone(assistant.moved_place(self.root, registry.get(self.root, copy)))

    def test_a_continuation_waits_for_the_session_bg_started_and_goes_ahead_after_exit(self):
        a = self.interactive()
        task = self.task_for(a)
        planned = []
        with mock.patch.object(assistant, "handover_schedule", lambda root, s, hid, delay=None: planned.append((s, hid))):
            self.ends(a, reason="prompt_input_exit")
        b = self.bg_job(a)                                     # `/bg`: the job is there, the session has not reported
        self.assertEqual(assistant.moved_to(a), b[:8])
        real, ticks = assistant._await_bg, []

        def sleep(seconds):
            ticks.append(seconds)
            if len(ticks) == 2:
                self.hook("session-start", b, source="fork")
        with mock.patch.object(assistant, "_await_bg", lambda root, sid, expect, cfg: real(root, sid, expect, cfg, sleep)):
            self.assertFalse(assistant.handover_run(self.root, *planned[0]))
        self.assertEqual((len(ticks), self.claude("--bg")), (2, []))             # nothing was started beside it
        self.assertEqual([j["job"] for j in self.journal("handover-deferred")], [b[:8]])
        self.assertEqual(self.journal("handover-skipped")[-1]["state"], "retired")
        self.holds(b, task)
        # `/exit` gives the same reason and leaves no such job: the continuation goes ahead
        c = self.interactive()
        task = self.task_for(c)
        with self.successor(source="resume") as booted:
            self.ends(c, reason="prompt_input_exit")
        self.assertEqual((booted, len(self.journal("handover-deferred"))), ([c], 1))
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], c)
        # a job that is older than the end of the session is not read, and neither is one of another session
        d = str(uuid.uuid4())
        e = self.bg_job(d)
        self.assertEqual((assistant.moved_to(d, time.time() - 60), assistant.moved_to(str(uuid.uuid4()))), (e[:8], None))
        self.assertIsNone(assistant.moved_to(d, time.time() + 60))
        # and a session that never reports does not hold the continuation back for ever
        f = self.interactive()
        self.task_for(f)
        self.bg_job(f)
        core.write_json(self.root / ".asterism/config.json", {"handover_wait_seconds": 0.3})
        with self.successor(source="resume") as booted:
            self.ends(f, reason="prompt_input_exit")
        self.assertEqual((booted, len(self.journal("handover-deferred"))), ([f], 2))

    def test_a_killed_interactive_assistant_is_noticed_without_mail_and_goes_on(self):
        a = self.interactive()
        self.hook("stop", a)
        self.assertFalse(courier.has_work(self.root))          # nothing pending: nothing to go on with, no monitor
        task = self.task_for(a)
        self.hook("stop", a)                                   # it has read the task and holds it
        self.assertTrue(courier.has_work(self.root))           # work pending: every pass looks at its process
        core.write_json(self.root / ".asterism/config.json", {"assistant_continue": "never"})
        self.assertFalse(courier.has_work(self.root))
        core.write_json(self.root / ".asterism/config.json", {})
        self.assertEqual((hr.look(self.root), self.calls("claude")), ([], []))   # alive: read from /proc alone
        self.killed(a)                                         # kill -9: no SessionEnd, the registry says live
        with self.successor(source="resume") as booted:
            courier.route_all(self.root)                       # one pass of the monitor; no mail was sent
        self.assertEqual(booted, [a])
        rec = registry.get(self.root, a)
        self.assertEqual((rec["state"], rec["launcher"], rec["kind"], rec["closed_reason"]),
                         ("live", "claude-bg", "background", None))
        self.assertEqual(self.journal("handover-scheduled")[-1]["reason"],
                         "its process is gone with 1 piece(s) of mail pending")
        self.assertEqual(mailbox.find(self.root, task)[0]["claimed_by"], a)
        self.assertEqual([j for j in self.journal("deliver") if j["action"] == "resume failed"], [])

    def test_mail_for_a_killed_assistant_is_not_assigned_to_it_and_reaches_its_continuation(self):
        # Mail that arrives before any pass of the monitor finds the process gone as well: nothing is assigned
        # to a dead session (version 0.7.0 did, because its orphaned mail waiter still ran), and nothing tries
        # to resume a session the user opened
        b = self.interactive()
        self.task_for(b)
        self.hook("stop", b)
        marker = self.root / ".asterism/run" / ("wait-%s.json" % b)
        core.write_json(marker, {"pid": os.getpid(), "of": os.getpid()})        # its mail waiter
        self.assertTrue(courier.waiter_alive(self.root, b))
        self.killed(b)
        core.write_json(marker, {"pid": os.getpid(), "of": registry.get(self.root, b)["pid"]})   # orphaned
        self.assertFalse(courier.waiter_alive(self.root, b))
        n = self.notice("after the kill")
        planned = []
        with mock.patch.object(assistant, "handover_schedule", lambda root, s, hid, delay=None: planned.append((s, hid))):
            acts = courier.route_all(self.root)                # the pass that delivers finds the process gone
        self.assertEqual([(x["action"], x.get("session")) for x in acts if x["mail"] == n], [("wait", None)])
        self.assertIn("has ended and goes on as a background session", acts[-1]["reason"])
        self.assertEqual(mailbox.find(self.root, n)[0]["claimed_by"], None)
        marker.unlink()
        with self.successor(source="resume") as booted:
            self.assertTrue(assistant.handover_run(self.root, *planned[0]))
        self.assertEqual(booted, [b])
        self.assertIn("after the kill", self.briefs[b])        # its start delivers
        self.assertEqual(mailbox.find(self.root, n)[0]["claimed_by"], b)
        self.assertEqual([j for j in self.journal("deliver") if j["action"] == "resume failed"], [])

    def test_a_session_the_user_opened_that_has_ended_is_never_resumed_by_the_courier(self):
        # ended and not continued: its mail waits for the next session of the position
        core.write_json(self.root / ".asterism/config.json", {"assistant_continue": "never"})
        c = self.interactive()
        t = self.send(c, "manager")
        m, _ = self.boot("manager")
        self.hook("stop", c)
        direct = self.notice("for a session that is gone")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "assigned, waiting for the session to claim it")
        resumes = len([x for x in self.claude("--bg") if "--resume" in x])
        self.ends(c)
        self.run_cli("mail", "reply", t, "--body", "all finished", sid=m)        # a reply for that very session
        acts = [x for x in courier.route_all(self.root) if x["position"] == "assistant"]
        self.assertEqual([x["action"] for x in acts], ["wait", "wait"])
        self.assertEqual(mailbox.find(self.root, direct)[0]["to"]["session"], None)
        self.assertEqual(len([x for x in self.claude("--bg") if "--resume" in x]), resumes)
        self.assertEqual([j for j in self.journal("deliver") if j["action"] == "resume failed"], [])

    def test_a_mail_waiter_whose_session_was_killed_ends_by_itself(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 30})
        a = self.interactive()
        self.hook("stop", a)
        session = subprocess.Popen(["sleep", "60"])            # stands in for the session's `claude` process
        self.addCleanup(lambda: (session.poll() is None and session.kill(), session.wait(10)))
        result = {}
        with mock.patch.dict(os.environ, {"CLAUDE_PID": str(session.pid)}):
            th = threading.Thread(target=lambda: result.update(rc=hooks.wait_mail(self.root, {"session_id": a})))
            th.start()
            deadline = time.time() + 5
            while time.time() < deadline and not courier.waiter_alive(self.root, a):
                time.sleep(0.02)
        self.assertTrue(courier.waiter_alive(self.root, a))
        self.assertEqual(core.read_json(self.root / ".asterism/run" / ("wait-%s.json" % a))["of"], session.pid)
        session.kill()                                         # kill -9: the waiter is orphaned, not stopped
        session.wait(10)
        th.join(5)
        self.assertEqual((th.is_alive(), result.get("rc"), self.run_files("wait-*.json")), (False, 0, []))

    def test_the_stop_hook_records_the_usage_of_the_turns_last_request(self):
        # Measured (9.5): when the Stop hook starts, the transcript ends with the request before the turn's last
        # one, and the record of the last one arrives 70 to 90 milliseconds later. Version 0.7.0 read at once.
        sid = self.bg_assistant()
        path = self.tmp / "session.jsonl"

        def add(kind, tokens=None, side=False):
            row = {"type": kind, "isSidechain": side, "message": {"content": "x"}}
            if tokens:
                row["message"]["usage"] = {"input_tokens": 2, "cache_creation_input_tokens": tokens - 2}
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")

        def ends_turn(last, **kw):
            timer = threading.Timer(0.15, add, ("assistant", last))
            timer.start()
            try:
                return self.hook("stop", sid, transcript_path=str(path),
                                 context_window={"context_window_size": 1000000}, **kw)
            finally:
                timer.join()
        add("user")
        add("assistant", 49072)                                # the first request: a tool call
        add("user")                                            # its result
        self.assertEqual(lifecycle.last_request(path), (49072, False))
        ends_turn(63648)
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["ctx_tokens"], rec["ctx_first"], rec["ctx_pct"]), (63648, 63648, 15.9))
        self.assertEqual(lifecycle.last_request(path), (63648, True))
        add("user")                                            # the second turn: one request
        self.assertEqual(lifecycle.last_request(path), (63648, False))
        ends_turn(64757)
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["ctx_tokens"], rec["ctx_first"]), (64757, 63648))
        add("assistant", 999999, side=True)                    # a subagent's record is never the conversation's
        add("user", side=True)
        self.assertEqual(lifecycle.transcript_reading(path, 0.5), (64757, True))
        # a first turn of one request: when the hook starts, the file has no assistant record at all yet
        c = self.bg_assistant_beside(sid)
        path = self.tmp / "short.jsonl"
        add("user")
        self.assertEqual(lifecycle.last_request(path), (None, False))
        timer = threading.Timer(0.15, add, ("assistant", 48000))
        timer.start()
        self.hook("stop", c, transcript_path=str(path), context_window={"context_window_size": 1000000})
        timer.join()
        rec = registry.get(self.root, c)
        self.assertEqual((rec["ctx_tokens"], rec["ctx_first"]), (48000, 48000))
        self.assertEqual(lifecycle.transcript_reading(str(self.tmp / "no-such-file.jsonl"), 5), (None, False))
        # A transcript that does not get there in time is read one request behind, and what the first turn took
        # is then taken at the end of the next turn, by which the first turn is in the file whole
        b = self.bg_assistant_beside(sid)
        other = self.tmp / "other.jsonl"
        path = other
        add("user")
        add("assistant", 50000)
        add("user")
        with mock.patch.object(lifecycle, "SETTLE_SECONDS", 0.1):
            t0 = time.time()
            self.hook("stop", b, transcript_path=str(other), context_window={"context_window_size": 1000000})
            self.assertLess(time.time() - t0, 2.0)
            rec = registry.get(self.root, b)
            self.assertEqual((rec["ctx_tokens"], rec.get("ctx_first"), rec["ctx_seen"]), (50000, None, True))
            # the rule "grown by a quarter since its first turn" waits for that number instead of guessing
            self.assertFalse(assistant.due({"retire_pct": 10}, rec, 50000, 12.5))
            add("assistant", 66000)
            add("user")
            self.hook("stop", b, transcript_path=str(other), context_window={"context_window_size": 1000000})
        rec = registry.get(self.root, b)
        self.assertEqual((rec["ctx_tokens"], rec["ctx_first"]), (66000, 66000))
        self.assertFalse(assistant.due({"retire_pct": 10}, rec, 80000, 20.0))
        self.assertTrue(assistant.due({"retire_pct": 10}, rec, 82500, 20.6))
        self.assertTrue(assistant.due({"retire_pct": 10}, rec, None, 20.6))      # only the status line's number

    def bg_assistant_beside(self, sid):
        """One more session of the assistant, for a second transcript: registered like the first."""
        b = str(uuid.uuid4())
        self.envs[b] = dict(self.envs[sid])
        registry.register(self.root, b, "assistant", state="live", launcher="current", kind="interactive",
                          pid=os.getpid())
        return b

    def test_an_assistant_whose_process_is_gone_without_a_session_end_is_not_called_running(self):
        sid, short = self.background()
        self.hook("stop", sid)
        # Claude Code stops an idle background session by itself after about an hour, and no SessionEnd runs
        # (measured, 9.4). Until version 0.7.0 the registry went on calling it live.
        self.killed(sid)
        self.assertEqual(registry.get(self.root, sid)["state"], "live")
        self.assertFalse(courier.has_work(self.root))          # no monitor is kept alive for an idle assistant
        rc, out, _ = self.run_cli("hr", "list")                # whoever reads the registry is told the truth
        (line,) = [x for x in out.splitlines() if sid in x]
        self.assertEqual(line.split()[:3], ["assistant", "closed", "idle"])
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["pid"]), ("closed", "process gone", None))
        self.assertEqual([j["result"] for j in self.journal("sync")], ["process gone, marked closed"])
        self.assertEqual(json.loads(self.run_cli("assistant", "status")[1])["holder"]["state"], "closed")
        self.assertEqual(self.open(attach=False), 0)
        self.assertEqual(self.said[0], "The assistant is background session %s, which is stopped; opening it "
                                       "resumes it." % short)
        mail = self.notice("after the idle hour")
        acts = courier.route_all(self.root)                    # resumed, which is what happens; not "woken"
        self.assertEqual([(x["action"], x["session"]) for x in acts], [("resumed", sid)])
        # Stopped first, then resumed. Claude Code counts a session whose process was killed as one that runs,
        # and answers a resume with a copy that has neither the plugin nor the settings (measured, 9.5); the
        # stop is what makes it count the session as stopped, and it continues under its ID.
        calls = [c for c in self.claude() if c[:1] == ["stop"] or "--resume" in c]
        self.assertEqual([c[:3] for c in calls[-2:]], [["stop", short], ["--bg", "--resume", sid]])
        self.assertEqual((len(self.stub_sessions()), self.journal("resume-copied")), (1, []))
        self.assertEqual(mailbox.find(self.root, mail)[0]["claimed_by"], sid)
        self.hook("session-start", sid, source="resume")
        self.hook("stop", sid)
        # Found at the delivery itself as well, when nobody read the registry in between
        self.killed(sid)
        second = self.notice("the second")
        self.assertEqual([x["action"] for x in courier.route_all(self.root)], ["resumed"])
        self.assertEqual((len(self.stub_sessions()), len(self.journal("sync"))), (1, 2))
        self.hook("session-start", sid, source="resume")
        self.hook("stop", sid)
        self.assertEqual(mailbox.find(self.root, second)[1], "done")
        # A process ID on record that is gone is not enough when Claude Code lists the session with another
        # one: it restarted and has not reported yet. Nothing is closed, and the new process is on record
        registry.set_fields(self.root, sid, pid=self.dead_pid(), pid_start=1)
        self.assertEqual(hr.look(self.root), [])
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["state"], rec["pid"]), ("live", os.getpid()))
        # a process ID that another process got meanwhile is not taken for the session
        registry.set_fields(self.root, sid, pid=os.getpid(), pid_start=1)
        self.assertEqual(launchers.process_alive(registry.get(self.root, sid)), False)
        # and a session scripts are restarting right now is left alone
        self.killed(sid)
        registry.set_fields(self.root, sid, waking=core.now_ts())
        self.assertEqual((hr.look(self.root), registry.get(self.root, sid)["state"]), ([], "live"))

    def test_an_assistant_that_comes_back_from_a_resume_without_the_plugin_is_not_left_running(self):
        # What a resume inside those seconds made of the assistant in the real run (9.5): a copy that held the
        # position as `starting` for good, with no hook of the plugin in it. A session the courier resumed is
        # watched until its SessionStart arrives, the assistant's too.
        sid, short = self.background()
        self.hook("stop", sid)
        rows = self.stub_sessions()
        rows[0].update(running=False, pid=None, status=None, crashed=True)     # killed
        core.write_json(self.state, rows)
        self.hook("session-end", sid, reason="other")          # (closed by a hook: no stop comes before the resume)
        self.notice("into the gap")
        self.assertEqual(courier.route_all(self.root)[-1]["action"], "resumed")
        (copy,) = [j["copy"] for j in self.journal("resume-copied")]
        held = assistant.holder(self.root)
        self.assertEqual((held["handle"], held["state"], held["resuming"]), (copy, "starting", True))
        self.assertTrue(courier.has_work(self.root))
        self.assertEqual(hr.sync(self.root), [])               # it has a process; give it a moment
        with mock.patch.object(core, "now_ts", return_value=time.time() + launchers.UNHOOKED_SECONDS + 1):
            (change,) = hr.sync(self.root)
        self.assertEqual(change["change"], "did not come back (no-hooks)")
        self.assertEqual((self.claude("stop")[-1], self.running(), self.journal("reaped")), (["stop", copy], [], []))
        self.assertEqual(registry.get(self.root, held["id"])["state"], "closed")

    def test_the_notice_for_a_failed_handover_says_what_applies_to_a_background_session(self):
        sid, short = self.background()
        self.at_the_limit(sid)
        with self.successor(starts=False):
            self.hook("stop", sid, **self.usage(341000))
        (notice,) = [m for m in mailbox.listing(self.root, "assistant", "new") if m["from"]["position"] == "hr"]
        lost, body = self.stub_sessions()[-1]["id"], notice["body"]
        self.assertEqual(notice["subject"], "The assistant could not hand over to a new session at the context limit")
        # Version 0.6.0 pointed at Orca tabs, tmux windows and the trust prompt, which a session of the
        # assistant passed on to the user as the likely cause (9.4). None of them exists for `claude --bg`.
        for word in ("tab", "window", "trust", "launcher", "Orca", "tmux"):
            self.assertNotIn(word, body)
        self.assertIn("`claude --bg` reported that it had started the session (short ID %s), and the session's "
                      "SessionStart did not arrive within 120 seconds" % lost, body)
        self.assertIn("It was stopped again.", body)
        self.assertIn("This session keeps the assistant position, with its mail and open tasks", body)
        self.assertIn("Nothing has to be done: the handover is tried again at the end of a later turn, not before "
                      "60 seconds have passed", body)
        self.assertIn("`claude agents --json --all` lists the job %s with its state, and `claude logs %s` shows what "
                      "it printed" % (lost, lost), body)
        self.assertIn("recorded as a problem in Asterism itself", body)
        cfg = core.load_config(self.root)
        failed = {"ok": False, "rc": 3, "detail": "stub: launch failed", "handle": None, "copy": None}
        subject, body = assistant._failed_notice(self.root, "continue", "other", failed, 1, cfg)
        self.assertEqual(subject, "The assistant could not go on as a background session after its process ended")
        self.assertIn("`claude --bg` failed with exit code 3: stub: launch failed.", body)
        self.assertIn("`asterism assistant start` opens one, and `asterism assistant resume-bg <session ID>` tries "
                      "this continuation again", body)
        _, body = assistant._failed_notice(self.root, "convert", "workspace-not-trusted", dict(failed, rc=1), 2, cfg)
        self.assertIn("accept the trust prompt", body)         # where it is the cause, it is named
        self.assertIn("`asterism assistant background` tries again.", body)

    def test_a_successor_is_told_what_its_predecessor_left_running_and_nothing_is_ended(self):
        sid, short = self.background()
        job = registry.get(self.root, sid)["job_dir"]
        # a background command the predecessor started: after a handover to another session ID no session owns it
        left = subprocess.Popen(["sleep", "61"], env={"PATH": os.environ["PATH"], "CLAUDE_JOB_DIR": job})
        self.addCleanup(lambda: (left.poll() is None and left.kill(), left.wait(10)))
        other = subprocess.Popen(["sleep", "62"], env={"PATH": os.environ["PATH"], "CLAUDE_JOB_DIR": job + "x"})
        self.addCleanup(lambda: (other.poll() is None and other.kill(), other.wait(10)))
        self.at_the_limit(sid)
        with mock.patch.object(launchers, "REAP_GRACE_SECONDS", 0.1), self.successor() as booted:
            self.hook("stop", sid, **self.usage(341000))
        (new,) = booted
        self.assertEqual((left.poll(), other.poll()), (None, None))              # nothing is ended, by anybody
        self.assertEqual((self.journal("reaped"), len(self.claude("stop"))), ([], 1))
        (mail,) = [m for m in mailbox.listing(self.root, "assistant", "new") if m["from"]["position"] == "hr"]
        self.assertEqual((mail["to"]["session"], mail["subject"]),
                         (new, "Processes the previous session of the assistant left running"))
        self.assertIn("  - pid %d: `sleep 61`" % left.pid, mail["body"])
        self.assertNotIn("sleep 62", mail["body"])
        self.assertIn("End one only when the user says so, with `kill <pid>`", mail["body"])
        (kept,) = registry.get(self.root, sid)["left_behind"]
        self.assertEqual((kept["pid"], kept["comm"], kept["cmd"]), (left.pid, "sleep", "sleep 61"))
        self.assertEqual([(j["session"], j["heir"], j["processes"]) for j in self.journal("left-running")],
                         [(sid, new, [{"pid": left.pid, "comm": "sleep"}])])
        # it reaches the successor when its turn ends, and the brief names it at every later start while it runs
        self.assertIn("pid %d: `sleep 61`" % left.pid, self.hook("stop", new)[1])
        brief = self.hook("session-start", new, source="compact")[1]
        self.assertIn("scripts end none of them", brief)
        self.assertIn("  - pid %d: `sleep 61`" % left.pid, brief)
        left.kill()
        left.wait(10)
        self.assertNotIn("sleep 61", self.hook("session-start", new, source="resume")[1])
        self.assertEqual(assistant.still_running(self.root), [])


class Unstuck(Base):
    """A task never stays open silently, and no session waits for mail inside a command (docs/design.md 3.3,
    3.9, 6.2). What the real-session runs of 0.6.0 found (9.4): a refused session wrote its reply into a file,
    was refused that too, and ended its turn without a word to its superior; three of four position sessions
    waited for a reply in shell loops, for nine minutes after it had arrived."""

    LOOP = ("for i in $(seq 1 55); do if asterism mail open 2>/dev/null | grep -q '\"from\": \"staff\"'; then "
            "echo arrived; break; fi; sleep 10; done; asterism mail inbox")
    WATCHER = "for i in $(seq 1 240); do n=$(asterism mail inbox | grep -c reply); sleep 15; done"

    def manager(self):
        a = self.assistant()
        task = self.send(a, "manager")
        m, brief = self.boot("manager")
        return a, m, task, json.loads(brief)["hookSpecificOutput"]["additionalContext"]

    def refuse(self, sid, command="touch probe-1.txt"):
        out = self.hook("permission-request", sid, tool_name="Bash", tool_input={"command": command})[1]
        return json.loads(out)["hookSpecificOutput"]["decision"]

    def told(self, position="assistant"):
        return [m for box in ("new", "cur", "done") for m in mailbox.listing(self.root, position, box)
                if m["subject"].startswith("A task is open")]

    def pre_tool(self, sid, command, **more):
        out = self.hook("pre-tool", sid, tool_name="Bash", tool_input=dict(more, command=command))[1]
        return json.loads(out)["hookSpecificOutput"] if out else None

    # ---- a refused session gets its need to its superior ----
    def test_every_instruction_names_a_way_that_cannot_be_refused_itself(self):
        a, m, task, brief = self.manager()
        # the position brief
        for words in ('Reply to the superior: `asterism mail reply <mail id> --body "<text>"`.',
                      "The text goes into the command itself", "That mail is never refused",
                      "This session has no user.", "Writing that mail is not a retry of the refused call",
                      mailbox.AFTER_SENDING, hooks.ENDS_WITH_IT):
            self.assertIn(words, brief)
        # what a session that is closed after its task has to know about what it starts (design 3.5)
        self.assertIn("A background command this session starts ends with the session", hooks.ENDS_WITH_IT)
        self.assertIn("`nohup setsid <command> >/dev/null 2>&1 &`, and named in the reply", hooks.ENDS_WITH_IT)
        self.assertNotIn(hooks.ENDS_WITH_IT, hooks.brief(self.root, "assistant", a, "startup"))
        # the end of every task, which is also the first prompt of a session that is started for one
        text = self.run_cli("mail", "show", task)[1]
        for words in ('reply to the superior with `asterism mail reply %s --body "<text>"`' % task,
                      "so no file has to be written first", mailbox.AFTER_SENDING):
            self.assertIn(words, text)
        # the refusal itself: the one open task is named, so the command can be run as it is
        d = self.refuse(m)
        self.assertEqual(d["behavior"], "deny")
        for words in ('`asterism mail reply %s --body "<text>"`' % task,
                      '`asterism mail send --to assistant --subject <subject> --body "<text>"`',
                      "That mail is not refused: `asterism` commands are allowed in this session.",
                      "writing a file for it first would need an approval too",
                      "Telling the superior is not a retry of the refused call.", "This session has no user"):
            self.assertIn(words, d["message"])
        for text in (brief, d["message"]):
            self.assertNotIn("--body-file <file>`, or in the reply", text)
        # the skills a position session may or may not have loaded say the same
        roles = (REPO / "skills/asterism-roles/SKILL.md").read_text(encoding="utf-8")
        reply = (REPO / "skills/asterism-reply/SKILL.md").read_text(encoding="utf-8")
        for text in (roles, reply):
            self.assertIn('asterism mail reply <task id> --body "<text>"', text)
        self.assertIn("is not a retry", roles)
        self.assertIn("has no user", roles)

    def test_a_refused_session_that_says_nothing_is_reported_to_its_superior(self):
        a, m, task, _ = self.manager()
        self.refuse(m, "touch probe-1.txt")
        self.hook("permission-request", m, tool_name="Write", tool_input={"file_path": "/x/reply.md"})
        self.assertEqual([(r["tool"], r["what"], r["how"]) for r in registry.get(self.root, m)["refusals"]],
                         [("Bash", "touch probe-1.txt", "refused instead of a permission prompt"),
                          ("Write", "/x/reply.md", "refused instead of a permission prompt")])
        # Its turn ends with the task open and nothing said to anybody. Once, the turn is kept going, and the
        # session is given the exact command.
        out = self.hook("stop", m, last_assistant_message="Reply not sent. A refusal is a stop.")[1]
        block = json.loads(out)
        self.assertEqual(block["decision"], "block")
        for words in ('task %s ("do one thing", from assistant) is still open' % task,
                      "nothing is on its way to this session", "is read by nobody",
                      "  - Bash: touch probe-1.txt (refused instead of a permission prompt)",
                      '`asterism mail reply %s --body "<text>"`' % task,
                      "writing it is not a retry of anything that was refused",
                      "assistant is told by a notice what this session was refused and what it said last"):
            self.assertIn(words, block["reason"])
        self.assertEqual((registry.get(self.root, m)["activity"], self.told()), ("busy", []))
        self.assertEqual([(j["task"], j["refusals"]) for j in self.journal("nudge")], [(task, 2)])
        # It ends its turn again without writing: its superior learns by script what it was refused and for
        # which task, and what it said last. Nothing depends on the model for that.
        self.assertEqual(self.hook("stop", m, last_assistant_message="To finish I need Bash to run\n`touch "
                                   "probe-1.txt` in the project root. The task stays open.")[1], "")
        (notice,) = self.told()
        self.assertEqual((notice["type"], notice["from"]["position"], notice["to"]["session"]), ("notice", "hr", a))
        self.assertEqual(notice["subject"], "A task is open and its session waits for nothing: manager")
        for words in ("Session %s of position manager ended its turn twice without answering task %s" % (m, task),
                      "  - Bash: touch probe-1.txt (refused instead of a permission prompt)",
                      "  - Write: /x/reply.md (refused instead of a permission prompt)",
                      "To finish I need Bash to run `touch probe-1.txt` in the project root. The task stays open.",
                      "`asterism mail send --to manager --session %s --type notice" % m,
                      "that is the user's decision", "Nothing was granted by this notice."):
            self.assertIn(words, notice["body"])
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["activity"], rec["refusals"]), ("live", "idle", []))
        self.assertEqual(mailbox.find(self.root, task)[1], "cur")                 # still open, and not silently
        self.assertEqual([(j["session"], j["task"], j["to"], j["mail"], j["refusals"])
                          for j in self.journal("stuck-reported")], [(m, task, "assistant", notice["id"], 2)])
        self.assertEqual(self.hook("stop", m)[1], "")                             # said once
        self.assertEqual(len(self.told()), 1)
        # The superior answers that very session, by a notice. With it the session has something to go on
        # with, and should it end the same way again, all of this starts over.
        rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--session", m, "--type", "notice",
                                  "--subject", "go on", "--body", "leave the file out", sid=a)
        self.assertIn("(session %s)" % m, out)
        self.hook("session-start", m, source="resume")         # it had no waiter here: stopped and resumed with it
        self.assertIsNone(registry.get(self.root, m)["nudge"])
        self.assertEqual(json.loads(self.hook("stop", m)[1])["decision"], "block")
        self.assertEqual(len(self.journal("nudge")), 2)

    def test_a_session_that_answers_on_its_second_chance_is_not_reported(self):
        a, m, task, _ = self.manager()
        self.refuse(m)
        self.assertEqual(json.loads(self.hook("stop", m)[1])["decision"], "block")
        rc, out, _ = self.run_cli("mail", "reply", task, "--body", "I need Bash: touch probe-1.txt", sid=m)
        self.assertEqual(rc, 0)
        self.assertEqual(self.hook("stop", m)[1], "")
        rec = registry.get(self.root, m)
        self.assertEqual((rec["state"], rec["closed_reason"], rec["refusals"]), ("closed", "task finished", []))
        self.assertEqual((self.told(), self.journal("stuck-reported")), ([], []))
        # mail to the superior that is not the reply counts as telling too: no notice is sent in its place
        task2 = self.send(a, "manager", "another thing")
        m2 = registry.sessions(self.root, position="manager", states=("starting",))[0]["id"]
        self.hook("session-start", m2, source="resume")
        self.refuse(m2)
        self.hook("stop", m2)
        self.run_cli("mail", "send", "--to", "assistant", "--type", "notice", "--subject", "need", "--body",
                     "I need Bash: touch probe-1.txt", sid=m2)
        self.assertEqual(self.hook("stop", m2)[1], "")
        rec = registry.get(self.root, m2)
        self.assertEqual((rec["nudge"]["told"], rec["refusals"], self.told()), ("by itself", [], []))
        self.assertEqual(mailbox.find(self.root, task2)[1], "cur")

    def test_a_session_that_waits_for_something_is_left_alone(self):
        a, m, task, _ = self.manager()
        # a background command of its own is running: Claude Code wakes the session when it ends
        tasks = [{"id": "b1", "type": "shell", "status": "running", "command": "make all"}]
        self.assertEqual(self.hook("stop", m, background_tasks=tasks, session_crons=[])[1], "")
        self.assertEqual(self.hook("stop", m, session_crons=[{"id": "c1", "schedule": "* * * * *"}])[1], "")
        # a task is out with a subordinate: the reply wakes it
        self.send(m, "supervisor")
        self.assertEqual(self.hook("stop", m)[1], "")
        self.assertEqual((self.journal("nudge"), self.told()), ([], []))
        self.assertEqual(registry.get(self.root, m)["activity"], "idle")
        # the assistant is the user's session, and so is a session the user opened for a position: never
        task_up = self.send(m, "assistant", "for the user", extra=("--type", "task"))
        self.hook("prompt-submit", a)
        self.assertEqual(self.hook("stop", a)[1], "")
        own = str(uuid.uuid4())
        self.hook("session-start", own, position="lead", source="startup")
        t = self.run_cli("mail", "send", "--as", "supervisor", "--to", "lead", "--subject", "s", "--body", "b")[1].split()[1]
        self.hook("prompt-submit", own, position="lead")
        self.assertEqual(mailbox.find(self.root, t)[0]["claimed_by"], own)
        self.assertEqual(self.hook("stop", own, position="lead")[1], "")
        self.assertEqual((self.journal("nudge"), mailbox.find(self.root, task_up)[1]), ([], "cur"))

    def test_what_auto_mode_denied_is_kept_for_the_superior_too(self):
        a, m, task, _ = self.manager()
        rc, out, _ = self.hook("permission-denied", m, tool_name="Bash", tool_input={"command": "rm -rf build"},
                               reason="[Irreversible Local Destruction]")
        self.assertEqual((rc, out), (0, ""))                   # the denial stands; nothing is decided here
        (r,) = registry.get(self.root, m)["refusals"]
        self.assertEqual((r["tool"], r["what"], r["how"]),
                         ("Bash", "rm -rf build", "denied by auto mode: [Irreversible Local Destruction]"))
        (j,) = self.journal("permission-denied")
        self.assertEqual((j["session"], j["position"], j["reason"]), (m, "manager", "[Irreversible Local Destruction]"))
        self.hook("stop", m)
        self.hook("stop", m)
        self.assertIn("  - Bash: rm -rf build (denied by auto mode: [Irreversible Local Destruction])",
                      self.told()[0]["body"])
        self.hook("permission-denied", a, tool_name="Bash", tool_input={"command": "rm -rf build"}, reason="x")
        self.assertIsNone(registry.get(self.root, a).get("refusals"))        # the user's session: left alone
        many = [self.refuse(m, "cmd %d" % i) for i in range(hooks.REFUSALS_KEPT + 3)]
        self.assertEqual(len(registry.get(self.root, m)["refusals"]), hooks.REFUSALS_KEPT)
        self.assertEqual(len(many), hooks.REFUSALS_KEPT + 3)

    # ---- a session ends its turn after sending mail ----
    def test_sending_mail_says_to_end_the_turn(self):
        a, m, task, _ = self.manager()
        rc, out, _ = self.run_cli("mail", "send", "--to", "supervisor", "--subject", "s", "--body", "b", sid=m)
        lines = out.splitlines()
        self.assertTrue(lines[1].startswith("Delivery: spawned"))
        self.assertEqual(lines[-1], "The reply is delivered into this session by itself. End the turn now; a "
                         "command that waits or polls for it does not bring it sooner and is refused.")
        # a notice expects no reply, and somebody at a shell has no turn to end
        for argv in (("mail", "send", "--to", "supervisor", "--type", "notice", "--subject", "s", "--body", "b"),):
            self.assertNotIn("End the turn now", self.run_cli(*argv, sid=m)[1])
        self.assertNotIn("End the turn now", self.run_cli("mail", "send", "--as", "manager", "--to", "supervisor",
                                                          "--subject", "s", "--body", "b")[1])

    def test_a_command_that_waits_for_mail_is_refused(self):
        a, m, task, _ = self.manager()
        d = self.pre_tool(m, self.LOOP)
        self.assertEqual((d["hookEventName"], d["permissionDecision"]), ("PreToolUse", "deny"))
        for words in ("Not run: this command waits for Asterism mail (it pauses or loops around the mailbox)",
                      "waiting inside a command cannot work", "end the turn now",
                      "The reply is delivered into this session by itself and wakes it.",
                      "`asterism mail inbox` shows what has arrived so far"):
            self.assertIn(words, d["permissionDecisionReason"])
        # a watcher left in the background is the same wait, and it would outlive the session
        self.assertEqual(self.pre_tool(m, self.WATCHER, run_in_background=True)["permissionDecision"], "deny")
        self.assertEqual([(j["session"], j["position"], j["background"]) for j in self.journal("wait-refused")],
                         [(m, "manager", False), (m, "manager", True)])
        # a command that only sleeps is a wait while a task is out with another position, and only then
        self.assertIsNone(self.pre_tool(m, "sleep 30"))
        self.send(m, "supervisor")
        d = self.pre_tool(m, "sleep 30")
        self.assertIn("it only sleeps while a task is out with another position", d["permissionDecisionReason"])
        # everything else is none of this hook's business: no output is no decision
        for command in ("asterism mail inbox", "npm start & sleep 3; curl localhost:3000", "sleep 2",
                        'asterism mail reply %s --body "it slept; while I waited, until then, nothing"' % task,
                        "for id in a b; do asterism mail show $id; done", "tail -f .asterism/journal.jsonl"):
            self.assertIsNone(self.pre_tool(m, command), command)
        self.assertEqual(self.hook("pre-tool", m, tool_name="Read", tool_input={"file_path": self.LOOP})[1], "")
        self.assertIsNone(self.pre_tool(str(uuid.uuid4()), self.LOOP))        # not a session of this project
        # the assistant gets its mail the same way, so it is refused the same wait
        self.assertEqual(self.pre_tool(a, self.WATCHER)["permissionDecision"], "deny")

    def test_what_counts_as_a_wait_for_mail(self):
        waits = [(self.LOOP, False), (self.WATCHER, False),
                 ('for i in $(seq 1 55); do n=$(asterism mail list 2>/dev/null | grep -c "from.*lead" ); sleep 10; done', False),
                 ('for i in 1 2 3; do n="$(asterism mail inbox)"; sleep 15; done', False),
                 ("sleep 60 && asterism mail inbox", False),
                 ("until asterism mail inbox | grep -q reply; do :; done", False),
                 ("while true\ndo\n  asterism whoami\ndone", False),
                 ('until [ -n "$(ls .asterism/mail/lead/new)" ]; do sleep 5; done', False),
                 ("watch -n 5 asterism mail inbox", False), ("tail -f .asterism/mail/lead/new/a.json", False),
                 ("sleep 30", True), ("sleep 20; echo done", True), ("sleep 1m", True), ("sleep 3 && sleep 3", True),
                 ("while read id; do asterism mail show $id; sleep 5; done < ids.txt", False)]
        for command, awaiting in waits:
            self.assertTrue(hooks.waits_for_mail(command, awaiting), command)
        not_waits = [("sleep 30", False), ("sleep 2", True), ("asterism mail inbox", True),
                     ("for id in m-1 m-2; do asterism mail show $id; done", True),
                     ("npm start & sleep 3; curl localhost:3000", True), ("sleep 30; make test", True),
                     ('asterism mail send --to staff --subject x --body "sleep until done; while you do it, wait"', True),
                     ("asterism mail reply m-1 --body 'I will sleep; until then do nothing'", True),
                     ("asterism mail reply m-1 --body-file - <<'EOF'\nwhile the build ran; do not sleep\nEOF", True),
                     ("tail -f .asterism/journal.jsonl", False), ("", True),
                     # going through a list of mail is no wait, whichever loop does it
                     ('while read id; do asterism mail show "$id"; done < ids.txt', True),
                     ("cat ids.txt | while IFS= read -r id; do asterism mail show $id; done", True)]
        for command, awaiting in not_waits:
            self.assertIsNone(hooks.waits_for_mail(command, awaiting), command)

    def test_mail_that_arrives_during_a_turn_is_handed_over_at_the_next_tool_call(self):
        a, m, task, _ = self.manager()
        down = self.send(m, "supervisor")
        s, _ = self.boot("supervisor")
        self.assertEqual(self.hook("tool-batch", m, tool_calls=[])[1], "")       # nothing has arrived
        self.run_cli("mail", "reply", down, "--body", "the answer is 391", sid=s)   # while the manager's turn runs
        (reply,) = mailbox.listing(self.root, "manager", "new")
        self.assertEqual((reply["to"]["session"], reply["claimed_by"]), (m, None))
        # a session that looks does find it: its own commands show it at once
        inbox = json.loads(self.run_cli("mail", "inbox", sid=m)[1])
        self.assertIn(("new", reply["id"], "reply"), [(r["box"], r["id"], r["type"]) for r in inbox])
        # and it does not have to look: the next tool call brings it, not the end of the turn
        ctx = json.loads(self.hook("tool-batch", m, tool_calls=[])[1])["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "PostToolBatch")
        self.assertTrue(ctx["additionalContext"].startswith("New Asterism mail arrived while this turn was running:"))
        self.assertIn("the answer is 391", ctx["additionalContext"])
        mail, box = mailbox.find(self.root, reply["id"])
        self.assertEqual((box, mail["claimed_by"], mail["state"]), ("cur", m, "delivered"))
        self.assertEqual([(j["mail"], j["how"]) for j in self.journal("claim") if j["session"] == m][-1],
                         (reply["id"], "tool-batch"))
        self.assertEqual(self.hook("tool-batch", m, tool_calls=[])[1], "")       # handed over once
        # a session whose close is scheduled gets nothing this way either: the mail waits for the close
        self.run_cli("mail", "reply", task, "--body", "391", sid=m)
        with mock.patch.object(launchers, "schedule_close"):   # the close is scheduled, and has not run yet
            self.hook("stop", m)
        self.assertEqual(registry.get(self.root, m)["state"], "closing")
        late = self.send(a, "manager", "one more")
        self.assertEqual(self.hook("tool-batch", m, tool_calls=[])[1], "")
        self.assertEqual(mailbox.find(self.root, late)[1], "new")

    def test_the_mail_waiter_leaves_a_running_turn_alone(self):
        core.write_json(self.root / ".asterism/config.json", {"wait_poll_seconds": 0.05, "wait_max_seconds": 0.6})
        a, m, task, _ = self.manager()                         # its first turn is running
        t2 = self.send(a, "manager", "the second thing", extra=("--session", m))
        self.assertEqual(mailbox.find(self.root, t2)[0]["to"]["session"], m)
        rc, _, err = self.hook("wait-mail", m)
        self.assertEqual((rc, err), (0, ""))                   # not claimed: the turn would not see it until its end
        self.assertEqual(mailbox.find(self.root, t2)[1], "new")
        # The registry learns the end of a turn from the Stop hook, which an interrupted turn and an API error
        # do not run. When mail has waited a while for a busy session, the listing is asked.
        rows = self.tmp / "agents.json"
        rows.write_text(json.dumps([{"sessionId": m, "kind": "background", "id": m[:8], "pid": os.getpid(),
                                     "state": "done", "status": "idle"}]), encoding="utf-8")
        with mock.patch.object(hooks, "BUSY_PROBE_SECONDS", 0.2), mock.patch.dict(os.environ, {"STUB_AGENTS": str(rows)}):
            rc, _, err = self.hook("wait-mail", m)
        self.assertEqual(rc, 2)
        self.assertIn("the second thing", err)
        self.assertEqual([(j["mail"], j["how"]) for j in self.journal("claim")][-1], (t2, "waiter"))
        self.assertEqual(registry.get(self.root, m)["activity"], "busy")


class Outlives(Base):
    """What closing a session ends (docs/design.md 3.5). `claude stop` leaves a session's background shell
    commands running unless the session was started with CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF, and a process
    that detached itself outlives `claude rm` as well (measured, 9.4). The close ends what was part of the
    session's own process tree when it began and is still there, found by the tree and by the session's
    marks together. What detached itself is left running and journaled: a server that is meant to stay, or a
    daemon that serves others by now, is exactly what detaches itself."""

    def carrier(self, argv=("sleep", "60"), **env):
        """A process below this one, which stands in for the session's own process in these tests."""
        p = subprocess.Popen(list(argv), env=dict({"PATH": os.environ["PATH"]}, **env), stdout=subprocess.PIPE)

        def end():
            if p.poll() is None:
                p.kill()
            p.wait(10)
            p.stdout.close()
        self.addCleanup(end)
        return p

    def detached(self, **env):
        """A process that detached itself, the way `nohup setsid <command> &` does: the shell that started it
        is gone, so it is nobody's child here any more. Returns its process ID."""
        import signal
        out = subprocess.run(["sh", "-c", "nohup setsid sleep 60 >/dev/null 2>&1 & echo $!"], capture_output=True,
                             text=True, env=dict({"PATH": os.environ["PATH"]}, **env), timeout=30).stdout
        pid = int(out.strip())
        self.addCleanup(lambda: core.pid_alive(pid) and os.kill(pid, signal.SIGKILL))
        deadline = time.time() + 5               # until the shell has gone and the process was handed on
        while time.time() < deadline and (core.PROCS.stat(pid) or {}).get("ppid") == os.getpid():
            time.sleep(0.05)
        return pid

    def manager(self):
        a = self.assistant()
        task = self.send(a, "manager")
        m, _ = self.boot("manager")
        return a, m, task

    def test_closing_a_session_ends_what_is_left_of_its_own_tree_and_nothing_else(self):
        import signal
        a, m, task = self.manager()
        rec = registry.get(self.root, m)
        job = rec["job_dir"]
        self.assertEqual(job, "/home/someone/.claude/jobs/%s" % rec["handle"])  # as its own SessionStart named it
        self.assertEqual(rec["pid"], os.getpid())              # the session's own process, in these tests
        shell = self.carrier(CLAUDE_JOB_DIR=job, CLAUDE_CODE_SESSION_ID=m)       # a background command it left
        own_session = self.carrier(("setsid", "sleep", "60"), CLAUDE_JOB_DIR=job)   # another session, still its child
        unmarked = self.carrier()                              # in its tree, and without its mark: not its own
        other_job = self.carrier(CLAUDE_JOB_DIR=job + "x", CLAUDE_CODE_SESSION_ID=m)
        gone = self.detached(CLAUDE_JOB_DIR=job, CLAUDE_CODE_SESSION_ID=m)       # detached before the close
        self.assertEqual(sorted(launchers.snapshot(rec)), sorted([shell.pid, own_session.pid]))
        self.assertEqual(launchers.leftovers(rec), sorted([shell.pid, own_session.pid, gone]))
        self.run_cli("mail", "reply", task, "--body", "done", sid=m)
        self.hook("stop", m)                                   # its task is over: it is closed
        self.assertEqual(registry.get(self.root, m)["state"], "closed")
        self.assertEqual((shell.wait(10), own_session.wait(10)), (-signal.SIGTERM, -signal.SIGTERM))
        # what was in the tree without the mark, what carries another mark, and what detached itself: left
        self.assertEqual((unmarked.poll(), other_job.poll(), core.pid_alive(gone)), (None, None, True))
        (j,) = self.journal("reaped")
        self.assertEqual((j["session"], j["position"], j["own"], j["stopped"], j["processes"], j["what"]),
                         (m, "manager", 2, 0, 2, ["sleep"]))
        # ... and what detached itself is on record, once, with its process ID and command name
        (left,) = self.journal("left-running")
        self.assertEqual((left["session"], left["position"], left["processes"]),
                         (m, "manager", [{"pid": gone, "comm": "sleep"}]))
        self.send(a, "manager", "again")                       # the session is resumed and closed once more
        self.hook("session-start", m, source="resume")
        self.run_cli("mail", "reply", mailbox.open_tasks(self.root, "manager", m)[0]["id"], "--body", "done", sid=m)
        self.hook("stop", m)
        self.assertEqual((len(self.journal("left-running")), core.pid_alive(gone)), (1, True))
        self.assertEqual(len(self.journal("reaped")), 1)       # nothing of its own was there this time

    def test_what_the_stop_itself_ended_is_counted_and_not_signalled(self):
        a, m, task = self.manager()
        rec = registry.get(self.root, m)
        shell = self.carrier(CLAUDE_JOB_DIR=rec["job_dir"])
        before = launchers.snapshot(rec)
        self.assertEqual(list(before), [shell.pid])
        shell.kill()                                           # what `claude stop` does with the setting on
        shell.wait(10)
        signalled = []
        with mock.patch.object(core.PROCS, "kill", lambda pid, sig: signalled.append(pid)):
            self.assertEqual(launchers.reap(self.root, rec, before), [])
        self.assertEqual(signalled, [])
        (j,) = self.journal("reaped")
        self.assertEqual((j["own"], j["stopped"], j["processes"], j["what"]), (1, 1, 0, []))
        # a process ID that was given out anew is not the process the snapshot saw
        other = self.carrier(CLAUDE_JOB_DIR=rec["job_dir"])
        stale = {other.pid: (core.PROCS.stat(other.pid) or {})["start"] - 1}
        self.assertEqual(launchers.reap(self.root, rec, stale), [])
        self.assertIsNone(other.poll())

    def test_what_ignores_sigterm_is_killed_and_the_reaper_never_ends_itself(self):
        import signal
        a, m, task = self.manager()
        # the session's own process is the one above this one here, so this very process is in its tree
        rec = dict(registry.get(self.root, m), pid=os.getppid())
        stubborn = self.carrier((sys.executable, "-c", "import signal, time\nsignal.signal(signal.SIGTERM, "
                                 "signal.SIG_IGN)\nprint('ready', flush=True)\ntime.sleep(60)"),
                                CLAUDE_JOB_DIR=rec["job_dir"])
        self.assertEqual(stubborn.stdout.readline().strip(), b"ready")
        # this process, and whatever is above it, is left out even when it carries the marks: a session that
        # closes itself with `asterism session close` does not end the command that closes it
        real = core.PROCS.env
        with mock.patch.object(core.PROCS, "env", lambda pid: dict(real(pid) or {}, CLAUDE_JOB_DIR=rec["job_dir"])
                               if pid == os.getpid() else real(pid)), \
                mock.patch.object(launchers, "REAP_WAIT_SECONDS", 0.3):
            before = launchers.snapshot(rec)
            self.assertEqual(list(before), [stubborn.pid])
            self.assertEqual(launchers.leftovers(rec), [stubborn.pid])
            self.assertEqual(launchers.reap(self.root, rec, before), [stubborn.pid])
        self.assertEqual(stubborn.wait(10), -signal.SIGKILL)

    def test_without_marks_on_record_nothing_is_looked_for(self):
        # A background session whose SessionStart never said where its job directory is: nothing is derived,
        # and nothing is ended on a guess.
        p = self.carrier(CLAUDE_JOB_DIR="/home/someone/.claude/jobs/ab12cd34", CLAUDE_CODE_SESSION_ID="s-1")
        nameless = {"id": "s-1", "kind": "background", "handle": "ab12cd34", "pid": os.getpid()}
        self.assertEqual((launchers.leftovers(nameless), launchers.snapshot(nameless)), ([], {}))
        self.assertEqual((launchers.leftovers({}), launchers.snapshot({})), ([], {}))
        # an interactive session (an Orca tab, a tmux window) has no job directory: the session ID that Claude
        # Code sets for whatever the session starts is its mark
        tab = {"id": "s-1", "kind": "interactive", "pid": os.getpid()}
        self.assertEqual((launchers.leftovers(tab), list(launchers.snapshot(tab))), ([p.pid], [p.pid]))
        self.assertEqual(launchers.leftovers({"id": "s-2", "kind": "interactive"}), [])
        # no process on record, no tree: nothing is ended, whatever carries the mark
        self.assertEqual(launchers.snapshot({"id": "s-1", "kind": "interactive"}), {})
        self.assertEqual(launchers.reap(self.root, dict(tab, pid=None), {}), [])
        self.assertIsNone(p.poll())
        (left,) = self.journal("left-running")
        self.assertEqual(left["processes"], [{"pid": p.pid, "comm": "sleep"}])

    def test_the_assistants_predecessor_is_stopped_and_nothing_of_it_is_ended(self):
        # The assistant is the session the user talks to, and what it started may be the user's: at a
        # handover its predecessor is stopped, as before, and no more.
        seen = []
        real = launchers.close
        with mock.patch.object(launchers, "close", lambda root, session, **kw: seen.append(kw) or real(root, session, **kw)):
            old = self.bg_assistant()
            rec = registry.get(self.root, old)
            token = str(uuid.uuid4())
            registry.register(self.root, token, "assistant", state="live", launcher="claude-bg", handle="cafe0001",
                              spawn=token, pending=False)
            assistant._finish(self.root, rec, registry.get(self.root, token), "limit", core.load_config(self.root))
        self.assertEqual(seen, [{}])
        self.assertEqual((self.journal("reaped"), self.journal("left-running")), ([], []))
        self.assertEqual(registry.get(self.root, old)["state"], "retired")

    def test_asterisms_own_claude_commands_hand_no_session_marks_on(self):
        # A mark in the environment is inherited by whatever a command starts, the Claude Code daemon included,
        # whose environment every background session takes its own from.
        marks = {"CLAUDE_JOB_DIR": "/home/someone/.claude/jobs/ab12cd34", "CLAUDE_CODE_SESSION_ID": "s-1"}
        real, seen = core.run_cmd, []

        def run_cmd(argv, **kw):
            seen.append(([str(x) for x in argv], kw.get("env")))
            return real(argv, **kw)
        a = self.assistant()
        with mock.patch.object(core, "run_cmd", run_cmd), mock.patch.dict(os.environ, marks):
            task = self.send(a, "manager")                     # claude --bg, claude agents --json
            m, _ = self.boot("manager")
            self.run_cli("mail", "reply", task, "--body", "done", sid=m)
            self.hook("stop", m)                               # claude stop
            self.send(a, "manager", "again")                   # claude agents --json, claude --bg --resume
            self.run_cli("doctor", "--root", str(self.root))   # claude --version
            issue.environment(self.root)
        ran = [argv[1:3] for argv, env in seen if argv[0] == str(STUBS / "claude")]
        for what in (["--bg", "--name"], ["agents", "--json"], ["stop", m[:8]], ["--bg", "--resume"], ["--version"]):
            self.assertIn(what, ran)
        for argv, env in seen:
            self.assertIsNotNone(env, argv)
            self.assertFalse(set(marks) & set(env), argv)

    def test_a_position_session_ends_its_own_background_commands_when_it_is_stopped(self):
        # Claude Code carries a session's background shell commands over to its next process unless this is
        # set [docs: env-vars]; measured: with it, `claude stop` ends them (design 9.4)
        a, m, task = self.manager()
        env = json.loads(Path(registry.get(self.root, m)["settings"]).read_text(encoding="utf-8"))["env"]
        self.assertEqual(env["CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF"], "1")
        # the assistant is the session the user talks to: Claude Code's default stays
        b = self.bg_assistant()
        env = json.loads(Path(registry.get(self.root, b)["settings"]).read_text(encoding="utf-8"))["env"]
        self.assertNotIn("CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF", env)
        # a value the project's own file sets is kept
        base = self.root / ".asterism/claude-settings.json"
        core.write_json(base, dict(core.read_json(base), env={"CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF": "0"}))
        path = launchers.build_settings(self.root, "staff", "tok")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["env"]["CLAUDE_CODE_DISABLE_BG_EXIT_HANDOFF"], "0")

    def test_asterisms_own_helpers_are_not_part_of_the_session_that_starts_them(self):
        inherited = {"CLAUDE_JOB_DIR": "/j/ab12", "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_PID": "5", "PATH": "/bin",
                     "ASTERISM_SPAWN": "tok", "ASTERISM_POSITION": "manager", "ORCA_TERMINAL_HANDLE": "term_x",
                     "ORCA_WORKTREE_ID": "w", "ORCA_CLI_COMMAND": "/x/orca-ide"}
        clean = core.clean_env(inherited)
        self.assertEqual(clean, {"PATH": "/bin", "ORCA_CLI_COMMAND": "/x/orca-ide"})
        # A background session's Orca markers are some other terminal's (item 18), told apart by the job
        # directory, which goes: so they go with it, and what it starts is still not "inside Orca"
        self.assertFalse(core.in_orca(clean))
        own = core.clean_env({"ORCA_TERMINAL_HANDLE": "term_x", "CLAUDE_CODE_SESSION_ID": "s", "PATH": "/bin"})
        self.assertEqual(own, {"ORCA_TERMINAL_HANDLE": "term_x", "PATH": "/bin"})   # a real Orca terminal stays one
        a, m, task = self.manager()
        marks = {"CLAUDE_JOB_DIR": registry.get(self.root, m)["job_dir"], "CLAUDE_CODE_SESSION_ID": m}
        with mock.patch.dict(os.environ, dict(marks, ASTERISM_SYNC_CLOSE="0")), mock.patch("subprocess.Popen") as popen:
            launchers.schedule_close(self.root, m, "c1")       # the detached close of that very session
            assistant.handover_schedule(self.root, m, "h1")    # and a detached handover
            self.assertEqual(popen.call_count, 2)
            for call in popen.call_args_list:
                self.assertFalse(set(marks) & set(call.kwargs["env"]), call.kwargs["env"])
                self.assertEqual(call.kwargs["env"]["ASTERISM_ROOT"], str(self.root))


class OrcaWorkspace(Base):
    """The orca-tab launcher opens its tab in the Orca workspace that is the project or contains it, and starts
    the session in the project folder (docs/design.md 4.1). Version 0.6.0 asked for the project itself only,
    so a project in a subfolder of a workspace always fell back to a background session (9.4)."""

    INSIDE = {"ORCA_TERMINAL_HANDLE": "term_me", "ORCA_WORKTREE_ID": "w"}

    def test_a_project_inside_a_workspace_gets_its_tab_in_that_workspace(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, dict(self.INSIDE, STUB_ORCA_WORKSPACES=str(self.tmp))):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
        self.assertIn("Delivery: spawned", out)
        m = self.only_session("manager", states=("starting",))
        self.assertEqual(m["launcher"], "orca-tab")            # its own launcher: nothing stands in for it
        self.assertEqual((self.journal("launcher-fallback"), self.calls("claude")), ([], []))
        first, lookup, second = self.calls("orca")
        self.assertEqual(first["argv"][:4], ["terminal", "create", "--worktree", "path:%s" % self.root])
        self.assertEqual((lookup["argv"], lookup["cwd"]), (["worktree", "current", "--json"], str(self.root)))
        where = os.path.realpath(str(self.tmp))
        self.assertEqual(second["argv"][:6], ["terminal", "create", "--worktree", "path:%s" % where,
                                              "--title", "manager-%s" % m["id"][:8]])
        command = second["argv"][second["argv"].index("--command") + 1]
        self.assertTrue(command.startswith("env -C %s %s --session-id %s " % (self.root, STUBS / "claude", m["id"])),
                        command)
        self.assertTrue(m["handle"].startswith("term_stub_"))  # the handle of the tab that was opened
        # the settings file of a session in a tab allows the one command Orca asks it to run when it is woken
        settings = json.loads(Path(m["settings"]).read_text(encoding="utf-8"))
        self.assertIn(launchers.ORCA_CHECK_RULE, settings["permissions"]["allow"])
        # a project that is a workspace itself needs no lookup
        with mock.patch.dict(os.environ, dict(self.INSIDE, STUB_ORCA_WORKSPACES=str(self.root))):
            out = json.loads(self.run_cli("session", "spawn", "lead")[1])
        self.assertEqual((out["launcher"], len(self.calls("orca"))), ("orca-tab", 4))
        last = self.calls("orca")[-1]["argv"]
        self.assertFalse(last[last.index("--command") + 1].startswith("env -C"))

    def test_a_project_no_workspace_contains_falls_back_as_before(self):
        a = self.assistant()
        with mock.patch.dict(os.environ, dict(self.INSIDE, STUB_ORCA_WORKSPACES=str(self.tmp / "elsewhere"))):
            rc, out, _ = self.run_cli("mail", "send", "--to", "manager", "--subject", "s", "--body", "b", sid=a)
        self.assertIn("Delivery: spawned", out)
        self.assertEqual(self.only_session("manager", states=("starting",))["launcher"], "claude-bg")
        self.assertEqual([(j["launcher"], j["used"], j["cause"]) for j in self.journal("launcher-fallback")],
                         [("orca-tab", "claude-bg", "orca-workspace-unknown")])
        self.assertEqual([c["argv"][:2] for c in self.calls("orca")], [["terminal", "create"], ["worktree", "current"]])
        (notice,) = [n for n in mailbox.listing(self.root, "assistant", "new") if n["subject"].startswith("Sessions start")]
        self.assertIn("Add the project, or a folder above it, to Orca as a workspace", notice["body"])

    def test_the_answer_of_the_lookup_is_checked_before_it_is_used(self):
        real = core.run_cmd
        answers = {"path": str(self.tmp / "elsewhere")}

        def run_cmd(argv, **kw):
            if [str(x) for x in argv][1:3] == ["worktree", "current"]:
                return 0, json.dumps({"ok": True, "result": {"worktree": {"path": answers["path"]}}}), ""
            return real(argv, **kw)
        with mock.patch.object(core, "run_cmd", run_cmd):
            self.assertIsNone(launchers.orca_workspace(self.root))         # a folder that does not contain it
            for bad in ("relative/path", "", None, 7, str(self.root) + "-other"):
                answers["path"] = bad
                self.assertIsNone(launchers.orca_workspace(self.root), bad)
            answers["path"] = str(self.tmp)
            self.assertEqual(launchers.orca_workspace(self.root), str(self.tmp))
            answers["path"] = str(self.root)
            self.assertEqual(launchers.orca_workspace(self.root), str(self.root))
        with mock.patch.dict(os.environ, {"STUB_ORCA_NOT_RUNNING": "1"}):
            self.assertIsNone(launchers.orca_workspace(self.root))
        # Orca is asked by the folder, never by the markers in the environment: a background session carries
        # those of an unrelated terminal, and they do not reach the Orca CLI
        seen = []

        def spy(argv, **kw):
            seen.append(kw.get("env"))
            return real(argv, **kw)
        with mock.patch.object(core, "run_cmd", spy), mock.patch.dict(os.environ, {
                "CLAUDE_JOB_DIR": "/j/ab12", "ORCA_TERMINAL_HANDLE": "term_other", "ORCA_WORKTREE_ID": "w-other"}):
            launchers.orca_workspace(self.root)
            launchers.orca_tab(self.root, "t", ["true"])
        self.assertTrue(seen)
        for env in seen:
            self.assertFalse({"CLAUDE_JOB_DIR", "ORCA_TERMINAL_HANDLE", "ORCA_WORKTREE_ID"} & set(env))


class HumanResources(Base):
    def test_hr_mailbox_executes_json_requests_and_replies(self):
        a = self.assistant()
        self.send(a, "hr", "please station", json.dumps({"action": "station", "position": "manager"}))
        self.assertIn("manager", registry.load(self.root)["stations"])
        reply = mailbox.listing(self.root, "assistant", "new")[0]
        self.assertEqual((reply["type"], reply["to"]["session"]), ("reply", a))
        self.assertIn("Stationed", reply["body"])
        self.send(a, "hr", "just chatting", "not JSON")
        self.assertIn("only handles requests whose body is JSON",
                      mailbox.listing(self.root, "assistant", "new")[-1]["body"])
        self.assertEqual(registry.sessions(self.root, position="hr"), [])
        self.assertEqual(self.calls("claude"), [])

    def test_sync_closes_dead_sessions_and_reports_blocked_ones(self):
        dead, blocked = str(uuid.uuid4()), str(uuid.uuid4())
        registry.register(self.root, dead, "supervisor", state="live", pid=2 ** 22 + 12345, launcher="claude-bg")
        registry.register(self.root, blocked, "supervisor", state="live", pid=os.getpid(), launcher="claude-bg")
        agents = self.tmp / "agents.json"
        silent, fine = str(uuid.uuid4()), str(uuid.uuid4())
        for sid in (silent, fine):
            registry.register(self.root, sid, "supervisor", state="live", pid=os.getpid(), launcher="claude-bg")
        rows = [{"sessionId": blocked, "kind": "background", "id": "bb", "pid": os.getpid(),
                 "state": "blocked", "status": "waiting", "waitingFor": "permission prompt"},
                # `blocked` alone: a session that ended its turn saying it could not go on is listed like this
                {"sessionId": silent, "kind": "background", "id": "cc", "pid": os.getpid(),
                 "state": "blocked", "status": "idle"},
                {"sessionId": fine, "kind": "background", "id": "dd", "pid": os.getpid(),
                 "state": "done", "status": "idle"}]
        agents.write_text(json.dumps(rows), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(agents)}):
            hr.sync(self.root)
            hr.sync(self.root)
        self.assertEqual(registry.get(self.root, dead)["state"], "closed")
        notices = {m["body"].split(" ")[1]: m for m in mailbox.listing(self.root, "manager", "new")}
        # One, for the session at a prompt. `blocked` alone says nothing a person can act on: a session with no
        # turn yet, or one whose turn a hook kept going, is listed the same way (measured, design 9.4)
        self.assertEqual(sorted(notices), [blocked])
        self.assertIsNone(hr.waiting({"state": "blocked", "status": "idle"}))
        self.assertIn("lists it with status `waiting` and does not say what it waits for",
                      hr.waiting({"status": "waiting"}))
        self.assertEqual({m["subject"] for m in notices.values()}, {"A session is not moving on: supervisor"})
        self.assertIn("`claude agents` lists it as waiting for: permission prompt (state `blocked` and status "
                      "`waiting`).", notices[blocked]["body"])
        self.assertIn("`claude attach bb`", notices[blocked]["body"])
        self.assertEqual(registry.get(self.root, silent)["handle"], "cc")          # the short ID `claude stop` takes
        self.assertIsNone(hr.waiting({"state": "working", "status": "busy"}))
        self.assertIsNone(hr.waiting({"state": "done", "status": "idle", "waitingFor": None}))
        self.assertIn("waiting for: a b", hr.waiting({"waitingFor": " a\n b "}))
        # the documented values of `waitingFor` are explained; anything else is only quoted
        self.assertIn("That is: it waits at a permission prompt for an approval.", notices[blocked]["body"])
        for what in ("permission prompt", "input needed", "sandbox request", "worker request", "dialog open"):
            self.assertIn(" That is: it ", hr.waiting({"state": "blocked", "status": "waiting", "waitingFor": what}))
        self.assertNotIn("That is", hr.waiting({"status": "waiting", "waitingFor": "something new"}))
        self.assertEqual(sorted(hr.WAITING_FOR), ["dialog open", "input needed", "permission prompt",
                                                  "sandbox request", "worker request"])
        self.assertTrue(registry.get(self.root, blocked)["blocked_notified"])
        agents.write_text(json.dumps([dict(rows[0], state="working", status="busy", waitingFor=None)]),
                          encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(agents)}):
            hr.sync(self.root)                                                    # moving again: told anew next time
        self.assertFalse(registry.get(self.root, blocked)["blocked_notified"])

    def test_list_and_retire_commands(self):
        sid = str(uuid.uuid4())
        self.run_cli("hr", "register", sid, "staff", "--launcher", "claude-bg")
        self.assertEqual(self.run_cli("hr", "retire", sid, "--reason", "test")[0], 0)
        rc, out, _ = self.run_cli("hr", "list", "--json")
        self.assertEqual(json.loads(out)["sessions"][0]["state"], "retired")
        self.assertIn(sid, self.run_cli("hr", "list")[1])
        self.assertEqual(self.run_cli("session", "resume", sid)[0], 1)
        events = [json.loads(x)["event"] for x in (self.root / ".asterism/journal.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertIn("register", events)
        self.assertIn("retire", events)


class McpAndCli(Base):
    def test_mcp_server_speaks_json_rpc(self):
        boss = str(uuid.uuid4())
        registry.register(self.root, boss, "manager", state="live", launcher="claude-bg")
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "mail_send", "arguments": {"to": "supervisor", "subject": "s", "body": "b"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                 "params": {"name": "mail_send", "arguments": {"to": "staff", "subject": "s", "body": "b"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "nope"}]
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"ASTERISM_SESSION": boss}):
            mcp_server.serve(io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"), out)
        resp = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in resp], [1, 2, 3, 4, 5])
        self.assertEqual(resp[0]["result"]["serverInfo"]["name"], "asterism")
        self.assertIn("mail_reply", [t["name"] for t in resp[1]["result"]["tools"]])
        self.assertFalse(resp[2]["result"]["isError"])
        self.assertTrue(resp[3]["result"]["isError"])
        self.assertEqual(resp[4]["error"]["code"], -32601)
        self.assertEqual(len(mailbox.listing(self.root, "supervisor", "cur")), 1)
        # The server keeps the environment it was started with. After /clear its session ID is the old one; the
        # spawn token, and the succession chain, lead to the session that holds the place now.
        token, old, new = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        registry.register(self.root, token, "lead", state="starting", launcher="claude-bg", pending=True, spawn=token)
        registry.adopt(self.root, token, old, state="live")
        registry.adopt(self.root, token, new, state="live", reason="cleared by /clear")
        for env in ({"ASTERISM_SPAWN": token, "CLAUDE_CODE_SESSION_ID": old}, {"CLAUDE_CODE_SESSION_ID": old}):
            with mock.patch.dict(os.environ, env):
                self.assertEqual(mcp_server._me(self.root, {}), ("lead", new))
        self.assertEqual(registry.caller(self.root, {"CLAUDE_CODE_SESSION_ID": old})[0], old)   # the command line
        self.assertEqual(registry.caller(self.root, {"CLAUDE_CODE_SESSION_ID": "unknown"}), ("unknown", None))

    def test_entry_script_and_statusline(self):
        env = dict(os.environ)
        r = subprocess.run([str(REPO / "bin/asterism"), "--help"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertIn("mail", r.stdout)
        sid = str(uuid.uuid4())
        r = subprocess.run([str(REPO / "bin/asterism"), "statusline"], capture_output=True, text=True, env=env,
                           input=json.dumps({"session_id": sid, "cwd": str(self.root),
                                             "context_window": {"used_percentage": 85.2}}))
        self.assertEqual(r.stdout.strip(), "context 85%")
        self.assertEqual(lifecycle.usage(self.root, {}, sid, {})[2], 85.2)
        r = subprocess.run([str(REPO / "scripts/init-project.sh"), str(self.tmp / "p2")], capture_output=True, text=True,
                           env={k: v for k, v in env.items() if k != "ASTERISM_ROOT"})
        self.assertNotEqual(r.returncode, 0)        # a missing directory is an error, not silently created

    def test_monitor_background_process_starts_and_stops(self):
        core.write_json(self.root / ".asterism/config.json", {"monitor_interval_seconds": 0.1})
        self.addCleanup(courier.monitor_stop, self.root)
        self.assertEqual(self.run_cli("monitor", "start")[0], 0)
        deadline = time.time() + 5
        while time.time() < deadline and not courier.monitor_status(self.root)["running"]:
            time.sleep(0.05)
        st = courier.monitor_status(self.root)
        self.assertTrue(st["running"])
        a = self.assistant()
        mid = mailbox.send(self.root, "assistant", a, "manager", "delivered by the monitor", "body text")["id"]
        deadline = time.time() + 5
        while time.time() < deadline and mailbox.find(self.root, mid)[1] != "cur":
            time.sleep(0.05)
        self.assertEqual(mailbox.find(self.root, mid)[1], "cur")
        self.assertIn("stopped", self.run_cli("monitor", "stop")[1])
        self.assertFalse(core.pid_alive(st["pid"]))

    def test_plugin_files_are_well_formed(self):
        manifest = json.loads((REPO / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "asterism")
        self.assertEqual(manifest["author"]["name"], "wheakerd")
        self.assertNotIn("email", manifest["author"])
        hooks_cfg = json.loads((REPO / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        entries = [h for groups in hooks_cfg.values() for g in groups for h in g["hooks"]]
        self.assertEqual(len(entries), 11)
        self.assertEqual(hooks_cfg["PreToolUse"][0]["matcher"], "Bash")     # only the Bash tool can wait for mail
        for h in entries:
            # exec form: command is just the executable and every argument is in args; no shell is involved,
            # so a path with spaces is not split
            self.assertEqual(h["command"], "${CLAUDE_PLUGIN_ROOT}/bin/asterism")
            self.assertEqual(h["args"][0], "hook")
            self.assertIn(h["args"][1], hooks.HANDLERS)
            self.assertEqual(len(h["args"]), 2)
        self.assertTrue(os.access(REPO / "bin/asterism", os.X_OK))    # exec form has no shell fallback
        waiters = [h for g in hooks_cfg["Stop"] + hooks_cfg["SessionStart"] for h in g["hooks"] if h.get("asyncRewake")]
        self.assertEqual(len(waiters), 2)
        self.assertGreater(waiters[0]["timeout"], core.DEFAULT_CONFIG["wait_max_seconds"])
        skills = sorted(p.parent.name for p in (REPO / "skills").glob("*/SKILL.md"))
        self.assertGreaterEqual(len(skills), 8, skills)
        for p in (REPO / "skills").glob("*/SKILL.md"):
            text = p.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\nname: %s\ndescription: " % p.parent.name), p)

    def test_hooks_run_from_a_plugin_path_with_spaces(self):
        """Run every hook from a plugin path with spaces, the way exec form does: no shell, one argument each."""
        plugin = self.tmp / "plugin dir with spaces"
        shutil.copytree(REPO, plugin, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "tests", "docs"))
        core.write_json(self.root / ".asterism/config.json", {"wait_max_seconds": 0.2, "wait_poll_seconds": 0.05})
        hooks_cfg = json.loads((plugin / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        sid = str(uuid.uuid4())
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=sid, CLAUDE_PLUGIN_ROOT=str(plugin))
        env.pop("PYTHONPATH", None)                # only the entry script sets it, which proves the spaced path works
        payload = json.dumps({"session_id": sid, "cwd": str(self.root), "source": "startup", "reason": "other"})
        ran = []
        for groups in hooks_cfg.values():
            for g in groups:
                for h in g["hooks"]:
                    argv = [x.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)) for x in [h["command"]] + h["args"]]
                    r = subprocess.run(argv, input=payload, capture_output=True, text=True, env=env, timeout=60)
                    self.assertEqual(r.returncode, 0, (argv, r.stderr))
                    ran.append(h["args"][1])
                    if h["args"][1] == "session-start":
                        self.assertIn("assistant", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(ran, ["session-start", "wait-mail", "prompt-submit", "stop", "wait-mail", "pre-tool",
                               "tool-batch", "permission-request", "permission-denied", "pre-compact",
                               "session-end"])
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["position"], rec["state"]), ("assistant", "closed"))


# Planted secrets. Each one is assembled from pieces, so that no secret scanner mistakes this file for a leak.
PLANTED = {
    "home": "/home/plantedlogin",
    "user": "plantedlogin",
    "real name": "Planted Realname",
    "host": "planted-host.corp.example",
    "email": "planted.person" + "@" + "corp.example",
    "github token": "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "anthropic key": "sk-" + "ant-api03-" + "PLANTEDplantedPLANTEDplanted-0123456789abcdef",
    "private key": "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAAB"
                   "AAAAMwAAAAtzc2gt\nZWQyNTUxOQAAACBplantedPLANTEDplantedPLANTED\n-----END OPENSSH " + "PRIVATE KEY-----",
}
FACTS = {"home": [PLANTED["home"]], "user": [PLANTED["user"], PLANTED["real name"]],
         "host": [PLANTED["host"], PLANTED["host"].split(".")[0]]}
# Every line of a report body has to be one of these: fixed text, or a field whose value is on the allowlist.
BODY_LINES = [re.compile(x) for x in (
    r"Generated by `asterism issue draft` from allowlisted fields only: no mail, no task text, no paths, "
    r"no names and no environment values\.",
    r"", r"## (Problem|Environment|Traceback)", r"\| Field \| Value \|", r"\| --- \| --- \|",
    r"\| Component \| (%s) \|" % "|".join(re.escape(c) for c in sorted(issue.COMPONENTS)),
    r"\| Kind \| (%s) \|" % "|".join(re.escape(k) for k in sorted(issue.KINDS)),
    r"\| Error type \| ([A-Za-z_.]+|\(another exception type\))( \(E[A-Z0-9]+\))? \|",
    r"\| Exit code of the external command \| -?\d{1,3} \|", r"\| Occurrences \| \d+ \|",
    r"\| Report id \| `[0-9a-f]{10}` \|", r"\| Asterism \| (\d+(\.\d+)+|unknown) \|",
    r"\| Python \| (CPython|PyPy|other) ([0-9a-z.+]+|unknown) \|", r"\| Claude Code \| (\d+\.\d+\.\d+|unknown) \|",
    r"\| OS \| [a-z-]+ ([0-9.]+|unknown) \|", r"\| Kernel \| ([0-9.-]+|unknown) \([a-z0-9_]+\) \|",
    r"\| Inside (Orca|tmux) \| (yes|no|unknown) \|",
    r"\| Default launcher \| (auto|claude-bg|orca-tab|tmux|other) \|",
    r"\| MCP for position sessions \| (on|off|unknown) \|",
    r"File, line and function only, most recent call last\. Exception messages are never recorded\.",
    r"```text", r"```", r"(caused by: )?([A-Za-z_.]+|\(another exception type\))( \(E[A-Z0-9]+\))?",
    r"  (asterism/[a-z_]+\.py|python:[A-Za-z0-9_/]+\.py):\d+ in (\?|[A-Za-z_<][A-Za-z0-9_<>]*)",
    r"  \(\d+ frames? outside Asterism and the standard library\)")]


class QuickIssue(Base):
    """Reporting a problem in Asterism itself: what is recorded, what a report may contain, who may send."""
    PROJECT = "zebra-billing"                    # the target project's name is confidential too

    # ---- helpers ----
    def planted(self):
        """Free text that carries every planted secret, plus this test project's own path."""
        return "could not read %s/work/notes.txt of %s (%s) on %s, mail %s, %s %s\n%s\nin project %s" % (
            PLANTED["home"], PLANTED["user"], PLANTED["real name"], PLANTED["host"], PLANTED["email"],
            PLANTED["github token"], PLANTED["anthropic key"], PLANTED["private key"], self.root)

    def secrets(self):
        return list(PLANTED.values()) + [str(self.root), self.root.name, "notes.txt", "PLANTED", "planted"]

    def assert_clean(self, text):
        for s in self.secrets():
            self.assertNotIn(s, text)

    def failing_hook(self, sid):
        """Make the Stop hook fail with an exception whose message is full of secrets, the way Claude Code would
        run it: through the command line."""
        with mock.patch.object(lifecycle, "reading", side_effect=ValueError(self.planted())):
            return self.run_cli("hook", "stop", sid=sid, stdin=json.dumps({"session_id": sid, "cwd": str(self.root)}))

    def parts(self, out):
        """(title, body) from what `asterism issue draft` or `show` printed."""
        m = re.search(r"===== title =====\n(.*)\n===== body =====\n(.*)\n===== end =====", out, re.S)
        self.assertTrue(m, out)
        return m.group(1), m.group(2)

    def assert_allowlisted(self, body):
        for line in body.splitlines():
            self.assertTrue(any(p.fullmatch(line) for p in BODY_LINES), "not on the allowlist: %r" % line)

    def store(self):
        return self.root / ".asterism/issues/reports.json"

    def keep(self, name, text):
        if ARTIFACTS:
            Path(ARTIFACTS, name).write_text(text, encoding="utf-8")

    @contextlib.contextmanager
    def terminal(self, typed=None):
        """A pseudo-terminal with a "user" at it, who reads what is shown and then types `typed`, or the code
        that was asked for. Yields (stdin, stdout, chunks shown)."""
        master, slave = pty.openpty()
        tin, tout, shown = os.fdopen(os.dup(slave), "r"), os.fdopen(slave, "w"), []

        def user():
            answered = False
            while True:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    return
                if not chunk:
                    return
                shown.append(chunk)
                asked = re.search(rb"Type (\d{4}) and press Enter", b"".join(shown))
                if asked and not answered:
                    answered = True
                    os.write(master, (asked.group(1) if typed is None else typed.encode()) + b"\n")
        th = threading.Thread(target=user, daemon=True)
        th.start()
        try:
            yield tin, tout, shown
        finally:
            tout.flush()
            time.sleep(0.1)                       # let the "user" read the last lines before the terminal goes
            tin.close()
            tout.close()
            th.join(5)
            os.close(master)

    def text(self, shown):
        return b"".join(shown).decode("utf-8", "replace").replace("\r\n", "\n")

    # ---- the redaction layer ----
    def test_redaction_layer_replaces_planted_secrets(self):
        raw = self.planted() + "\nexport API_TOKEN=hunter2hunter2\nsee /srv/quagga/plans.md, 10.20.30.40 and " \
            "https://bob:pa55w0rd" + "@" + "git.corp.example/x.git\nAuthorization: Bearer abcdefghijklmnop.qrstuv"
        out, counts = issue.redact(raw, self.root, FACTS)
        self.assert_clean(out)
        for leaked in ("hunter2", "quagga", "10.20.30.40", "pa55w0rd", "abcdefghijklmnop", "git.corp.example"):
            self.assertNotIn(leaked, out)
        for kind in ("home", "user", "host", "email", "token", "private-key", "project", "secret", "path", "ip",
                     "url"):
            self.assertIn("[redacted:%s]" % kind, out)
            self.assertGreaterEqual(counts[kind], 1)
        self.assertGreaterEqual(counts["token"], 3)              # the GitHub token, the Anthropic key, the bearer
        self.assertEqual(issue.redact(out, self.root, FACTS)[0], out)       # running it again changes nothing
        self.assertEqual(issue.redact("mail of " + PLANTED["user"].upper(), None, FACTS)[0], "mail of [redacted:user]")
        self.assertEqual(issue._printable("caf\u00e9 \x1b[2Jx " + "@" + "octocat\ty"), "caf? ?[2Jx (at)octocat?y")
        self.keep("redaction-example.txt", "----- before -----\n%s\n----- after -----\n%s\n----- replaced -----\n%s\n"
                  % (raw, out, json.dumps(counts, sort_keys=True)))

    def test_machine_facts_are_read_from_this_machine_without_the_network(self):
        with mock.patch("socket.socket", side_effect=AssertionError("network")), \
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS")):
            facts = issue.machine()
        home = os.path.expanduser("~")
        self.assertIn(home, facts["home"])
        self.assertIn(socket.gethostname(), facts["host"])
        out, _ = issue.redact("a file under %s/somewhere/else.txt" % home, None)
        self.assertEqual(out, "a file under [redacted:home]")
        self.assertEqual(issue.redact("the tool is called asterism", None,
                                      {"user": ["asterism", "ab"], "host": ["localhost", "fedora"]})[0],
                         "the tool is called asterism")           # generic names and the tool's own are left alone

    # ---- what a report contains ----
    def test_hook_failure_is_recorded_and_drafted_from_allowlisted_fields_only(self):
        a = self.assistant()
        rc, _, err = self.failing_hook(a)
        self.assertEqual(rc, 1)
        self.assertIn(PLANTED["github token"], err)             # the local traceback is as it always was
        rows = issue.reports(self.root)
        self.assertEqual([(r["component"], r["kind"], r["error"], r["count"], r["state"]) for r in rows],
                         [("hook:stop", "unhandled-exception", "ValueError", 1, "recorded")])
        rid = rows[0]["id"]
        self.assertIn("recorded as %s" % rid, err)
        self.failing_hook(a)
        self.assertEqual([r["count"] for r in issue.reports(self.root)], [2])     # the same problem is counted
        self.assert_clean(self.store().read_text(encoding="utf-8"))               # capture kept no free text
        self.assertEqual((self.store().parent / ".gitignore").read_text(encoding="utf-8"), "*\n")
        with mock.patch.object(issue, "machine", return_value=FACTS):
            rc, out, err = self.run_cli("issue", "draft", rid)
        self.assertEqual(rc, 0, err)
        title, body = self.parts(out)
        self.assertEqual(title, "[report] hook:stop: unhandled-exception (ValueError)")
        self.assert_clean(title + body)
        self.assert_allowlisted(body)
        for expected in ("| Occurrences | 2 |", "| Claude Code | 9.8.7 |", "| Asterism | %s |" % core.VERSION,
                         " in stop", "asterism/hooks.py:", "```text\nValueError\n"):
            self.assertIn(expected, body)
        self.assertNotIn("redaction pass replaced", out)          # the allowlist left the second layer nothing
        self.assertIn("ASTERISM_ROOT=%s %s issue send %s" % (self.root, REPO / "bin/asterism", rid), out)
        self.assertIn("Nothing has been sent", out)
        self.assertEqual(self.parts(self.run_cli("issue", "show", rid)[1]), (title, body))
        self.assertEqual(issue.reports(self.root)[0]["state"], "drafted")
        self.keep("draft-example.txt", out)

    def test_edited_record_and_odd_environment_cannot_carry_text_into_a_report(self):
        self.failing_hook(self.assistant())
        rid = issue.reports(self.root)[0]["id"]
        self.run_cli("issue", "draft", rid)
        data = json.loads(self.store().read_text(encoding="utf-8"))
        bad = self.planted()
        data["reports"][rid].update(
            component=bad, kind=bad, exit_code=bad, count=bad, asterism=bad, note=bad, last=bad,
            errors=[{"type": bad, "errno": bad, "frames": [[bad, bad, bad], ["asterism/hooks.py", 1, "planted_function"],
                                                           ["asterism/../../etc/passwd", 1, "main"],
                                                           ["python:planted/secret.py", 1, "main"], bad]},
                    {"type": "PlantedProjectError", "errno": None, "frames": bad}, bad],
            environment={k: bad for k in ("python_impl", "python", "claude_code", "os_id", "os_version", "kernel",
                                          "machine", "in_orca", "in_tmux", "launcher", "mcp")},
            sent={"url": "https://example.test/" + bad})
        data["reports"]["not-an-id " + bad] = {"component": bad}
        self.store().write_text(json.dumps(data), encoding="utf-8")
        rc, out, err = self.run_cli("issue", "show", rid)
        self.assertEqual(rc, 0, err)
        title, body = self.parts(out)
        self.assert_clean(out.replace(str(self.root), "", 1))    # the root appears once, in the command to run
        self.assert_allowlisted(body)
        self.assertEqual(title, "[report] other: other (another exception type)")
        self.assertIn("  asterism/hooks.py:1 in ?", body)       # a real file, but no such function in it
        self.assertNotIn("passwd", body)
        self.assertIn("| OS | other unknown |", body)
        rc, listing, _ = self.run_cli("issue", "list")
        self.assert_clean(listing)
        # the same holds for what the machine reports about itself
        with mock.patch.object(issue, "_os_release", return_value={"ID": "plantedlinux", "VERSION_ID": bad}), \
                mock.patch("platform.release", return_value="6.1.0-7.%s" % PLANTED["user"]), \
                mock.patch("platform.machine", return_value=PLANTED["host"]), \
                mock.patch.dict(os.environ, {"STUB_CLAUDE_VERSION": PLANTED["github token"]}):
            env = issue.environment(self.root)
        self.assertEqual((env["os_id"], env["os_version"], env["kernel"], env["machine"], env["claude_code"]),
                         ("other", "unknown", "6.1.0-7", "other", "unknown"))

    def test_report_something_that_was_not_recorded(self):
        rc, out, err = self.run_cli("issue", "draft", "--component", "courier", "--symptom", "mail-not-delivered")
        self.assertEqual(rc, 0, err)
        title, body = self.parts(out)
        self.assertEqual(title, "[report] courier: mail-not-delivered")
        self.assert_allowlisted(body)
        self.assertNotIn("## Traceback", body)
        self.assertEqual(self.run_cli("issue", "draft", "--component", "courier")[0], 1)       # both or neither
        with self.assertRaises(SystemExit):                      # free text is not a symptom
            self.run_cli("issue", "draft", "--component", "courier", "--symptom", "the " + PLANTED["user"] + " thing")
        self.assertEqual(self.run_cli("issue", "discard")[0], 1)
        self.assertEqual(self.run_cli("issue", "discard", "--all")[0], 0)
        self.assertEqual(issue.reports(self.root), [])
        self.assertIn("No problem", self.run_cli("issue", "list")[1])

    def test_drafting_never_runs_gh_and_never_touches_the_network(self):
        boss = str(uuid.uuid4())
        registry.register(self.root, boss, "manager", state="live", launcher="claude-bg")
        self.failing_hook(self.assistant())
        reqs = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "issue_list", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "issue_draft", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "issue_draft", "arguments": {"component": "mcp", "symptom": "free text"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "issue_send", "arguments": {}}}]
        out = io.StringIO()
        with mock.patch("socket.socket", side_effect=AssertionError("network")), \
                mock.patch("socket.create_connection", side_effect=AssertionError("network")), \
                mock.patch("socket.getaddrinfo", side_effect=AssertionError("DNS")):
            for argv in (["issue", "list"], ["issue", "list", "--json"], ["issue", "draft"], ["issue", "show"]):
                self.assertEqual(self.run_cli(*argv)[0], 0, argv)
            mcp_server.serve(io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n"), out)   # no position needed
        resp = [json.loads(x) for x in out.getvalue().splitlines()]
        names = [t["name"] for t in resp[0]["result"]["tools"]]
        self.assertEqual(sorted(n for n in names if "issue" in n), ["issue_draft", "issue_list"])    # none sends
        self.assertEqual(json.loads(resp[1]["result"]["content"][0]["text"])[0]["component"], "hook:stop")
        self.assertFalse(resp[2]["result"]["isError"])
        drafted = resp[2]["result"]["content"][0]["text"]
        self.assert_allowlisted(self.parts(drafted)[1])
        self.assertIn("Nothing has been sent", drafted)
        self.assertTrue(resp[3]["result"]["isError"])
        self.assertTrue(resp[4]["result"]["isError"])
        self.assertEqual(self.calls("gh"), [])
        self.assertEqual({(c["tool"], tuple(c["argv"])) for c in self.calls()}, {("claude", ("--version",))})
        for path in (REPO / "lib/asterism").glob("*.py"):        # no code path to a browser or to an HTTP client
            source = path.read_text(encoding="utf-8")
            for word in ("webbrowser", "urllib", "http.client", "xdg-open", "--web", "issues/new?"):
                self.assertNotIn(word, source, path.name)

    # ---- who may send ----
    def test_send_refuses_without_the_user_at_an_interactive_terminal(self):
        self.failing_hook(self.assistant())
        rid = issue.reports(self.root)[0]["id"]
        self.run_cli("issue", "draft", rid)
        rc, out, err = self.run_cli("issue", "send", rid, stdin="0000\n")          # in-process, as a hook or MCP would
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("Not sent", err)
        self.assertIn("must not work around", err)
        with self.assertRaises(SystemExit):                      # there is no flag that skips the confirmation
            self.run_cli("issue", "send", rid, "--yes")
        nobody = dict(ancestor=lambda: None)
        self.assertIn("not an interactive terminal", issue.refusal(io.StringIO("0000\n"), io.StringIO(), {}, **nobody))
        with self.terminal() as (tin, tout, _):
            self.assertIsNone(issue.refusal(tin, tout, {}, **nobody))                 # a person at a terminal
            self.assertIn("not an interactive terminal", issue.refusal(tin, io.StringIO(), {}, **nobody))
            self.assertIn("not an interactive terminal", issue.refusal(io.StringIO(), tout, {}, **nobody))
            for marker in issue.AGENT_ENV:                       # a terminal alone is not enough
                self.assertIn(marker, issue.refusal(tin, tout, {marker: "1"}, **nobody))
            self.assertIn("descends from a Claude Code process", issue.refusal(tin, tout, {}, ancestor=lambda: "pid 1"))
            with self.assertRaises(core.AsterismError):
                issue.send(self.root, rid, stdin=tin, stdout=tout, env={"CLAUDECODE": "1"}, **nobody)
        self.assertIn(issue.agent_ancestor() is None, (True, False))               # reads /proc without failing
        # the real command line: piped input, then a real terminal inside an agent's environment
        clean = {k: v for k, v in os.environ.items() if k not in issue.AGENT_ENV}
        cmd = [str(REPO / "bin/asterism"), "issue", "send", rid]
        r = subprocess.run(cmd, input="0000\n", capture_output=True, text=True, env=clean, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not an interactive terminal", r.stderr)
        master, slave = pty.openpty()
        try:
            r = subprocess.run(cmd, stdin=slave, stdout=slave, stderr=subprocess.PIPE, text=True,
                               env=dict(clean, CLAUDECODE="1"), timeout=60)
        finally:
            os.close(master)
            os.close(slave)
        self.assertEqual(r.returncode, 1)
        self.assertIn("CLAUDECODE", r.stderr)
        self.assertEqual(self.calls("gh"), [])
        self.assertEqual(issue.reports(self.root)[0]["state"], "drafted")

    def test_send_files_the_issue_only_after_the_user_types_the_code(self):
        self.failing_hook(self.assistant())
        rid = issue.reports(self.root)[0]["id"]                  # only recorded: send drafts it for the user
        host, owner, name = issue.target()
        manifest = json.loads((REPO / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual("https://%s/%s/%s" % (host, owner, name), manifest["repository"])
        me = dict(env={}, ancestor=lambda: None)
        with self.terminal(typed="yes") as (tin, tout, shown):   # anything but the code cancels
            self.assertEqual(issue.send(self.root, rid, stdin=tin, stdout=tout, **me), 0)
        self.assertIn("Cancelled. Nothing was sent.", self.text(shown))
        self.assertEqual(self.calls("gh"), [])
        _, title, body, _, _ = issue.show(self.root, rid)
        with mock.patch.dict(os.environ, {"GH_REPO": "somebody/else"}), self.terminal() as (tin, tout, shown):
            self.assertEqual(issue.send(self.root, rid, stdin=tin, stdout=tout, **me), 0)
        seen = self.text(shown)
        self.assertLess(seen.index(body), seen.index("Type "))   # the whole text is on screen before the question
        self.assertIn("%s/%s/%s" % (host, owner, name), seen)
        self.assertIn("Filed: https://%s/%s/%s/issues/42" % (host, owner, name), seen)
        (call,) = self.calls("gh")
        self.assertEqual(call["argv"], ["issue", "create", "--repo", "%s/%s/%s" % (host, owner, name),
                                        "--title", title, "--body-file", "-"])
        self.assertEqual(call["stdin"], body)                    # exactly what was shown, nothing else
        self.assertEqual(call["env"], {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_REPO": None})
        self.assert_clean(json.dumps(call))
        row = issue.reports(self.root)[0]
        self.assertEqual((row["state"], row["url"]), ("sent", "https://%s/%s/%s/issues/42" % (host, owner, name)))
        self.assertEqual(issue.pending(self.root), 0)
        with self.terminal() as (tin, tout, _), self.assertRaises(core.AsterismError):       # not filed twice
            issue.send(self.root, rid, stdin=tin, stdout=tout, **me)
        self.assertEqual(self.run_cli("issue", "draft", rid)[0], 1)
        self.assertIn("already filed", self.run_cli("issue", "show", rid)[1])
        self.assertEqual(len(self.calls("gh")), 1)

    def test_send_without_gh_or_without_a_login_sends_nothing(self):
        rid = issue.record(self.root, "courier", "mail-not-delivered")
        me = dict(env={}, ancestor=lambda: None)
        with mock.patch.dict(os.environ, {"ASTERISM_GH_BIN": str(self.tmp / "no-such-gh")}), \
                self.terminal() as (tin, tout, shown):
            self.assertEqual(issue.send(self.root, rid, stdin=tin, stdout=tout, **me), 1)
        seen = self.text(shown)
        self.assertIn("https://%s/%s/%s/issues/new/choose" % issue.target(), seen)
        self.assertNotIn("?", seen.split("issues/new/choose")[1].splitlines()[0])   # the address carries no data
        self.assertNotIn("Type ", seen)
        with mock.patch.dict(os.environ, {"STUB_GH_RC": "4"}), self.terminal() as (tin, tout, shown):
            self.assertEqual(issue.send(self.root, rid, stdin=tin, stdout=tout, **me), 1)
        self.assertIn("gh auth login", self.text(shown))
        self.assertEqual(issue.reports(self.root)[0]["state"], "drafted")

    def test_target_repository_comes_from_the_plugin_manifest(self):
        fake = self.tmp / "plugin"
        (fake / ".claude-plugin").mkdir(parents=True)
        for repository, expected in (("https://git.example.test/acme/fork.git", ("git.example.test", "acme", "fork")),
                                     ({"url": "https://github.com/acme/fork/"}, ("github.com", "acme", "fork"))):
            core.write_json(fake / ".claude-plugin/plugin.json", {"name": "asterism", "repository": repository})
            with mock.patch.object(core, "PACKAGE_ROOT", fake):
                self.assertEqual(issue.target(), expected)
        for repository in (None, "git" + "@" + "github.com:acme/fork.git", "https://github.com/acme", "http://x/a/b"):
            core.write_json(fake / ".claude-plugin/plugin.json", {"name": "asterism", "repository": repository})
            with mock.patch.object(core, "PACKAGE_ROOT", fake), self.assertRaises(core.AsterismError):
                issue.target()

    # ---- where problems are captured ----
    def test_error_paths_record_problems_and_user_errors_do_not(self):
        a = self.assistant()
        self.assertEqual(self.run_cli("mail", "show", "no-such-mail", sid=a)[0], 1)   # a user error, not a problem
        self.assertEqual(issue.reports(self.root), [])
        with mock.patch.dict(os.environ, {"STUB_CLAUDE_RC": "3"}):
            self.send(a, "manager")                             # the launcher fails to spawn the session
        with mock.patch.dict(hooks.HANDLERS, {"stop": mock.Mock(side_effect=core.AsterismError(self.planted()))}):
            self.assertEqual(self.hook("stop", a)[0], 0)        # a hook error the hook itself swallowed
        stuck = str(uuid.uuid4())                               # spawned, but its SessionStart never came
        registry.register(self.root, stuck, "lead", state="starting", launcher="orca-tab")
        with mock.patch.object(core, "now_ts", return_value=time.time() + 1000):
            hr.sync(self.root)
        with mock.patch.dict(os.environ, {"STUB_ORCA_SEND_RC": "5"}):
            launchers.wake(self.root, table.load(self.root).get("lead"),
                           {"id": stuck, "launcher": "orca-tab", "handle": "term_x"}, "text")
        with mock.patch.object(courier, "route_all", side_effect=core.AsterismError(self.planted())):
            courier.monitor_loop(self.root, once=True)
        found = {(r["component"], r["kind"], r["error"], r["exit_code"]) for r in issue.reports(self.root)}
        self.assertEqual(found, {("launcher:claude-bg", "spawn-failed", None, 3),
                                 ("hook:stop", "error", "asterism.core.AsterismError", None),
                                 ("launcher:orca-tab", "session-never-started", None, None),
                                 ("launcher:orca-tab", "wake-failed", None, 5),
                                 ("monitor", "error", "asterism.core.AsterismError", None)})
        self.assert_clean(self.store().read_text(encoding="utf-8"))
        b = str(uuid.uuid4())                                    # the next assistant session is told about them
        ctx = json.loads(self.hook("session-start", b, source="startup")[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("recorded 5 problem(s) in itself", ctx)
        self.assertIn("only the user can send", ctx)
        self.assertIsNone(issue.record(self.tmp / "no-project", "courier", "error"))      # never raises, never creates
        self.assertFalse((self.tmp / "no-project").exists())

    def test_gave_up_delivery_is_recorded_and_the_store_stays_bounded(self):
        a = self.assistant()
        mid = self.send(a, "manager")
        m = self.only_session("manager", states=("starting",))["id"]
        registry.set_fields(self.root, m, state="closed")
        mail = mailbox.find(self.root, mid)[0]
        clean = {k: v for k, v in mail.items() if not k.startswith("_")}
        clean.update(delivered_ts=time.time() - 9999, attempts=3)
        core.write_json(mail["_path"], clean)
        self.assertEqual(courier.sweep_acks(self.root)[0]["action"], "gave up")
        self.assertEqual([(r["component"], r["kind"]) for r in issue.reports(self.root)],
                         [("courier", "delivery-gave-up")])
        drafted = issue.draft(self.root)[0]
        for code in range(1, 60):
            issue.record(self.root, "launcher:tmux", "spawn-failed", exit_code=code)
        rows = issue.reports(self.root)
        self.assertEqual(len(rows), issue.MAX_REPORTS)
        self.assertIn(drafted, [r["id"] for r in rows])          # a draft outlives problems nobody looked at
        self.assertLess(self.store().stat().st_size, 64 * 1024)

    def test_allowlists_match_the_code_and_the_plugin_files(self):
        self.assertEqual(set(issue.HOOK_EVENTS), set(hooks.HANDLERS))
        self.assertLessEqual(set(launchers.NAMES), set(issue.LAUNCHERS))
        sub = next(a for a in cli.build_parser()._actions if a.dest == "cmd")
        self.assertEqual(set(issue.CLI_COMMANDS), set(sub.choices) - {"hook"})
        self.assertEqual(sorted(sub.choices["issue"]._actions[-1].choices), ["discard", "draft", "list", "send", "show"])
        self.assertIn("issues/", cli.GITIGNORE.splitlines())
        manifest = json.loads((REPO / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["network"]["hosts"], ["api.github.com"])
        form = (REPO / ".github/ISSUE_TEMPLATE/problem-report.yml").read_text(encoding="utf-8")
        for key in ("name:", "description:", "body:", "type: textarea", "type: checkboxes"):
            self.assertIn(key, form)
        skill = (REPO / "skills/asterism-issue/SKILL.md").read_text(encoding="utf-8")
        for words in ("asterism issue draft", "asterism issue send", "Never"):
            self.assertIn(words, skill)


# The start of GNOME Orca's launcher, the screen reader that owns the name `orca` on a Linux desktop. The copy
# the tests plant leaves a marker file behind if anything ever runs it.
SCREEN_READER = ("#!/usr/bin/python3\n#\n# Orca\n#\n# Copyright 2010-2012 The Orca Team\n#\n"
                 "open(%r, 'w').close()\n")


class Doctor(Base):
    """asterism doctor: read-only checks of the machine and of a project, and what "ready" means."""

    def doctor(self, *argv, facts=None, unset=(), **env):
        """Run `asterism doctor --json`. Returns (exit code, report, checks by id). The platform facts are
        fixed to a supported machine unless a test replaces them."""
        base = dict(doctor._platform(), system="Linux", machine="x86_64")
        with mock.patch.dict(os.environ, env), mock.patch.object(doctor, "_platform", return_value=facts or base):
            for name in unset:
                os.environ.pop(name, None)
            rc, out, err = self.run_cli("doctor", "--json", *argv)
        self.assertEqual(err, "")
        report = json.loads(out)
        return rc, report, {c["id"]: c for c in report["checks"]}

    def tools(self, **files):
        """A directory of fake commands for PATH: name -> text of the script."""
        d = Path(tempfile.mkdtemp(prefix="bin-", dir=str(self.tmp)))
        for name, text in files.items():
            (d / name).write_text(text, encoding="utf-8")
            (d / name).chmod(0o755)
        return d

    def bare_path(self, *real):
        """A PATH directory that holds python3 (the stubs need it) and the named real commands only."""
        d = self.tools()
        for name in ("python3",) + real:
            os.symlink(shutil.which(name), d / name)
        return d

    def snapshot(self):
        out = {}
        for p in sorted(self.root.rglob("*")):
            st = p.lstat()
            out[str(p)] = (st.st_mode, st.st_mtime_ns, p.read_bytes() if p.is_file() else None)
        return out

    @contextlib.contextmanager
    def changed(self, rel, text):
        """Rewrite a file of the project (None deletes it) and put it back afterwards."""
        path = self.root / rel
        before = path.read_bytes()
        if text is None:
            path.unlink()
        else:
            path.write_text(text, encoding="utf-8")
        try:
            yield
        finally:
            path.write_bytes(before)

    def test_ready_project_and_the_run_changes_nothing(self):
        before = self.snapshot()
        rc, report, checks = self.doctor()
        self.assertEqual((rc, report["ready"], report["missing"]), (0, True, []), report)
        self.assertEqual((report["project"], report["project_source"]), (str(self.root), "ASTERISM_ROOT"))
        self.assertEqual(report["asterism"], core.VERSION)
        for cid in ("linux", "x86_64", "python", "bash", "claude", "plugin", "table", "state-dir", "config",
                    "claude-settings", "mailboxes", "gitignore", "workspace-trust"):
            self.assertEqual((checks[cid]["status"], checks[cid]["required"]), ("ready", True), checks[cid])
        self.assertEqual([c["id"] for c in report["checks"] if c["group"] == "optional"],
                         ["orca", "tmux", "gh", "systemd"])
        for c in report["checks"]:
            self.assertEqual(sorted(c), ["fix", "group", "id", "name", "note", "observed", "required", "status"])
            self.assertIn(c["status"], ("ready", "missing", "warning"))
            self.assertTrue(c["observed"], c)
            self.assertEqual(c["fix"] is None, c["status"] == "ready", c)   # how to fix it, whenever it is not ready
        self.assertIn("9.8.7", checks["claude"]["observed"])
        self.assertEqual(checks["launchers"]["observed"], "claude-bg: manager, supervisor, lead, staff")
        self.assertEqual(self.snapshot(), before)                          # nothing written, nothing created
        self.assertEqual([(c["tool"], c["argv"]) for c in self.calls()], [("claude", ["--version"])])
        with mock.patch.object(doctor, "_platform", return_value=dict(doctor._platform(), system="Linux",
                                                                      machine="x86_64")):
            rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 0)
        self.assertIn("Result: ready (this machine and the project at %s)" % self.root, out)
        self.assertRegex(out, r"(?m)^  ready    required  Claude Code 2\.1\.345\+ +9\.8\.7 ")
        # through the entry script, with the real facts of this machine and the project named by --root
        env = {k: v for k, v in os.environ.items() if k != "ASTERISM_ROOT"}
        r = subprocess.run([str(REPO / "bin/asterism"), "doctor", "--json", "--root", str(self.root)],
                           capture_output=True, text=True, env=env, cwd=str(self.tmp))
        real = json.loads(r.stdout)
        self.assertEqual((real["project"], real["project_source"]), (str(self.root), "--root"))
        self.assertEqual(r.returncode, 0 if real["ready"] else 1)
        if (doctor._platform()["system"], doctor._platform()["machine"]) == ("Linux", "x86_64"):
            self.assertEqual(real["missing"], [])
        self.assertEqual(self.snapshot(), before)

    def test_each_missing_requirement_of_the_environment_makes_it_not_ready(self):
        base = dict(doctor._platform(), system="Linux", machine="x86_64")
        for cid, facts in (("linux", dict(base, system="Darwin")), ("x86_64", dict(base, machine="aarch64")),
                           ("python", dict(base, python=(3, 8, 18)))):
            rc, report, checks = self.doctor(facts=facts)
            self.assertEqual((rc, report["ready"], report["missing"]), (1, False, [cid]))
            self.assertEqual(checks[cid]["status"], "missing")
            self.assertTrue(checks[cid]["fix"])
        for env, words in (({"ASTERISM_CLAUDE_BIN": str(self.tmp / "no-such-claude")}, "was not found"),
                           ({"STUB_CLAUDE_VERSION": "2.1.344 (Claude Code)"}, "is older than 2.1.345"),
                           ({"STUB_CLAUDE_VERSION": "no version in here"}, "printed no version")):
            rc, report, checks = self.doctor(**env)
            self.assertEqual((rc, report["missing"]), (1, ["claude"]), env)
            self.assertIn(words, checks["claude"]["observed"])
            self.assertIn("Claude Code", checks["claude"]["fix"])
        self.assertEqual(self.doctor(STUB_CLAUDE_VERSION="2.1.345 (Claude Code)")[0], 0)   # the minimum itself
        # no bash on PATH; git is absent too, which is a warning and not a failure
        rc, report, checks = self.doctor(PATH=str(self.bare_path()))
        self.assertEqual((rc, report["missing"]), (1, ["bash"]))
        self.assertEqual((checks["git"]["status"], checks["git"]["required"]), ("warning", False))
        rc, report, checks = self.doctor(PATH=str(self.bare_path("bash")))
        self.assertEqual((rc, report["missing"]), (0, []))
        self.assertIn("git", report["warnings"])
        # bin/asterism runs `python3` from PATH: none there is missing, another one is a warning
        rc, report, checks = self.doctor(PATH=str(self.tools()))
        self.assertIn("python", report["missing"])
        self.assertIn("no `python3` on PATH", checks["python"]["observed"])
        other = self.tools(python3="#!/bin/sh\nexec %s \"$@\"\n" % shutil.which("python3"))
        rc, report, checks = self.doctor(PATH="%s%s%s" % (other, os.pathsep, os.environ["PATH"]))
        self.assertEqual((rc, checks["python"]["status"]), (0, "warning"))
        # the plugin's own files
        with mock.patch.object(core, "PACKAGE_ROOT", self.tmp / "no-plugin-here"):
            rc, report, checks = self.doctor()
        self.assertEqual((rc, report["missing"]), (1, ["plugin"]))
        self.assertIn("bin/asterism is missing", checks["plugin"]["observed"])

    def test_a_distribution_outside_the_rpm_family_is_a_warning_not_a_failure(self):
        for osr, status in (({"ID": "ubuntu", "ID_LIKE": "debian", "VERSION_ID": "24.04"}, "warning"),
                            ({}, "warning"),
                            ({"ID": "fedora", "VERSION_ID": "45"}, "ready"),
                            ({"ID": "nobara", "ID_LIKE": "fedora", "VERSION_ID": "42"}, "ready"),
                            ({"ID": "sled", "ID_LIKE": "suse opensuse"}, "ready")):
            with mock.patch.object(doctor, "_os_release", return_value=osr):
                rc, report, checks = self.doctor()
            self.assertEqual((rc, report["ready"], checks["distribution"]["status"]), (0, True, status), osr)
            self.assertFalse(checks["distribution"]["required"])
            self.assertEqual("distribution" in report["warnings"], status == "warning")
        with mock.patch.object(doctor, "_os_release", return_value={"ID": "ubuntu", "VERSION_ID": "24.04"}):
            self.assertIn("ubuntu 24.04 (not RPM family)", self.doctor()[2]["distribution"]["observed"])

    def test_project_checks_and_init_repairs_what_is_missing(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(elsewhere)                      # no position table from here upward, and no ASTERISM_ROOT
        rc, report, checks = self.doctor(unset=("ASTERISM_ROOT",))
        self.assertEqual((rc, report["ready"], report["project"]), (0, True, None))
        self.assertFalse([c for c in report["checks"] if c["group"] == "project"])
        self.assertFalse([c for c in report["checks"] if c["group"] == "optional" and c["required"]])
        with mock.patch.dict(os.environ):
            del os.environ["ASTERISM_ROOT"]
            out = self.run_cli("doctor")[1]
        self.assertIn("no project was checked", out)
        self.assertIn("not checked: no POSITIONS.md was found", out)
        os.chdir(self.root / ".asterism")        # found from a directory below the project root
        rc, report, _ = self.doctor(unset=("ASTERISM_ROOT",))
        self.assertEqual((rc, report["project"], report["project_source"]),
                         (0, str(self.root), "the current directory"))
        os.chdir(cwd)
        # a root that was named and holds nothing: everything init sets up is missing, and nothing is created.
        # Nobody ever opened it in Claude Code either, and that is not something init can do.
        rc, report, checks = self.doctor("--root", str(elsewhere))
        self.assertEqual((rc, report["missing"]), (1, ["table", "state-dir", "config", "claude-settings",
                                                       "mailboxes", "gitignore", "workspace-trust"]))
        self.assertIn("asterism init --root %s" % elsewhere, checks["table"]["fix"])
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertEqual(self.run_cli("init", "--root", str(elsewhere))[0], 0)
        rc, report, _ = self.doctor("--root", str(elsewhere))
        self.assertEqual((rc, report["missing"]), (1, ["workspace-trust"]))
        self.trust(elsewhere)                    # the user ran `claude` there once and accepted the trust prompt
        self.assertEqual(self.doctor("--root", str(elsewhere))[0], 0)

        tbl = (self.root / core.TABLE_NAME).read_text(encoding="utf-8")
        staff = next(line for line in tbl.splitlines() if line.startswith("| staff |"))
        cases = (
            # file, new content (None deletes), exit code, checks that are missing, warnings, words observed
            (core.TABLE_NAME, None, 1, ["table", "mailboxes"], [], "does not exist"),
            (core.TABLE_NAME, tbl.replace("| staff | built-in | lead |", "| staff | built-in | nobody |"),
             1, ["table"], [], "superior nobody is not in the table"),
            (core.TABLE_NAME, tbl.replace(staff, staff + "\n" + staff), 1, ["table", "mailboxes"], [],
             "Duplicate position"),
            (".asterism/config.json", None, 1, ["config"], [], "does not exist"),
            (".asterism/config.json", "{ not json", 1, ["config"], [], "is not valid JSON (line 1, column 3)"),
            (".asterism/config.json", "[]", 1, ["config"], [], "is not a JSON object"),
            (".asterism/config.json", '{"launcher": "orca", "max_attempts": 0, "mcp": "yes"}', 1, ["config"], [],
             '`launcher` must be one of auto, claude-bg, orca-tab, tmux, not "orca"; `max_attempts` must be a '
             'whole number, 1 or more, not 0; `mcp` must be true or false, not "yes"'),
            (".asterism/config.json", '{"wait_max_seconds": 86400}', 1, ["config"], [],
             "`wait_max_seconds` must stay below the 86400 seconds"),
            (".asterism/config.json", '{"assistant_continue": "always"}', 1, ["config"], [],
             "`assistant_continue` must be one of pending, never"),
            (".asterism/config.json", '{"assistant_view": "tab", "handover_wait_seconds": 0}', 1, ["config"], [],
             "`assistant_view` must be one of auto, none"),
            (".asterism/config.json", '{"assistant_continue": "never", "assistant_view": "none", '
                                      '"handover_wait_seconds": 30}', 0, [], [], "launcher auto"),
            (".asterism/config.json", '{"spawn_retry_seconds": 0, "spawn_max_attempts": 0}', 1, ["config"], [],
             "`spawn_retry_seconds` must be a positive number, not 0; `spawn_max_attempts` must be a whole "
             "number, 1 or more, not 0"),
            (".asterism/config.json", '{"spawn_retry_seconds": 30, "spawn_max_attempts": 2}', 0, [], [],
             "launcher auto"),
            (".asterism/config.json", '{"retire_pct": 70, "retire_pc": 60}', 0, [], ["config"],
             "retire at 70%, MCP off; unknown key(s): retire_pc"),
            (".asterism/config.json", '{"wait_poll_seconds": 0.05, "wait_max_seconds": 0.2}', 0, [], [],
             "launcher auto"),
            (".asterism/claude-settings.json", None, 1, ["claude-settings"], [], "does not exist"),
            (".asterism/claude-settings.json", "{", 1, ["claude-settings"], [], "is not valid JSON"),
            (".asterism/claude-settings.json", '{"env": [], "permissions": {"allow": "x"}}', 1,
             ["claude-settings"], [], "`env` must be an object; `permissions.allow` must be a list"),
            (".asterism/claude-settings.json", '{"permissions": {"allow": []}}', 0, [], ["claude-settings"],
             "`Bash(asterism *)` is not allowed"),
            (".asterism/.gitignore", None, 1, ["gitignore"], [], "does not exist"),
            (".asterism/.gitignore", "mail/\nissues/\n*.lock\n", 1, ["gitignore"], [],
             "does not ignore: run/, handoff/, registry.json, journal.jsonl"),
            (".asterism/.gitignore", "mail/\nrun/\nhandoff/\nregistry.json\njournal.jsonl\n*.lock\n", 0, [], [],
             "ignores mail/"),            # a project set up before issues/ was added: that directory ignores itself
        )
        for rel, text, want_rc, missing, warnings, words in cases:
            with self.changed(rel, text):
                rc, report, checks = self.doctor()
            self.assertEqual((rc, report["missing"]), (want_rc, missing), (rel, text))
            for cid in warnings:
                self.assertIn(cid, report["warnings"])
            cid = (missing or warnings or [{core.TABLE_NAME: "table", ".asterism/config.json": "config",
                                            ".asterism/.gitignore": "gitignore"}[rel]])[0]
            self.assertIn(words, checks[cid]["observed"], (rel, text))
        shutil.rmtree(self.root / ".asterism/mail/staff/new")
        rc, report, checks = self.doctor()
        self.assertEqual((rc, report["missing"]), (1, ["mailboxes"]))
        self.assertEqual(checks["mailboxes"]["observed"], "no complete mailbox for: staff")
        shutil.rmtree(self.root / ".asterism")
        rc, report, checks = self.doctor()
        self.assertEqual((rc, report["missing"]),
                         (1, ["state-dir", "config", "claude-settings", "mailboxes", "gitignore"]))
        self.assertFalse((self.root / ".asterism").exists())                # doctor reports, it does not repair
        self.assertEqual(self.run_cli("init", "--root", str(self.root))[0], 0)   # the fix every one of them names
        self.assertEqual(self.doctor()[0], 0)
        self.assertEqual((self.root / core.TABLE_NAME).read_text(encoding="utf-8"), tbl)
        self.assertFalse([c for c in self.calls() if c["argv"] != ["--version"]])

    def test_workspace_trust_is_read_from_claude_codes_own_file_which_is_never_written(self):
        def unchanged(fn):
            """Run fn and check that Claude Code's file is exactly as it was."""
            before = (self.claude_config.read_bytes(), self.claude_config.stat().st_mtime_ns)
            out = fn()
            self.assertEqual((self.claude_config.read_bytes(), self.claude_config.stat().st_mtime_ns), before)
            return out

        rc, report, checks = unchanged(self.doctor)
        t = checks["workspace-trust"]
        self.assertEqual((rc, t["status"], t["required"], t["group"]), (0, "ready", True, "project"))
        self.assertEqual(t["observed"], "Claude Code has a trust record for %s (in %s)" % (self.root, self.claude_config))
        # opened once, and the prompt was not accepted; and never opened at all
        self.trust(self.root, value=False)
        for _ in range(2):
            rc, report, checks = unchanged(self.doctor)
            t = checks["workspace-trust"]
            self.assertEqual((rc, report["missing"], t["status"]), (1, ["workspace-trust"], "missing"))
            self.assertIn("no trust record for %s or a folder above it" % self.root, t["observed"])
            self.assertIn("`claude --bg` refuses", t["note"])
            self.assertIn("Run `claude` in %s once, accept the trust prompt and exit." % self.root, t["fix"])
            self.assertIn("never writes %s" % self.claude_config, t["fix"])
            core.write_json(self.claude_config, {"projects": {}, "numStartups": 7})
        self.assertIn("NOT READY. Required and missing: Workspace trust.", unchanged(lambda: self.run_cli("doctor"))[1])
        # A folder above was trusted. The project is not inside a git repository, and there the trust of a
        # folder covers its subfolders [docs: permissions].
        self.trust(self.tmp)
        rc, report, checks = unchanged(self.doctor)
        t = checks["workspace-trust"]
        self.assertEqual((rc, t["status"], "workspace-trust" in report["warnings"]), (0, "ready", False))
        self.assertEqual(t["observed"], "Claude Code has a trust record for %s, a folder above the project (in %s)"
                         % (self.tmp, self.claude_config))
        self.assertIn("not inside a git repository", t["note"])
        # a record for the path the project really is at counts when the project is named through a link
        link = self.tmp / "link-to-project"
        os.symlink(self.root, link)
        self.trust(self.root)
        rc, report, checks = unchanged(lambda: self.doctor("--root", str(link)))
        self.assertEqual((rc, checks["workspace-trust"]["status"]), (0, "ready"))
        # the home directory: Claude Code never saves trust for it
        core.write_json(self.claude_config, {"projects": {str(self.root): {"hasTrustDialogAccepted": False}}})
        rc, report, checks = unchanged(lambda: self.doctor(HOME=str(self.root)))
        self.assertEqual((rc, report["missing"]), (1, ["workspace-trust"]))
        self.assertIn("is the home directory", checks["workspace-trust"]["observed"])
        # what cannot be read is not ready and not missing: it could not be established
        for text, words in (("{ not json", "is not valid JSON"), ("[]", "is not a JSON object")):
            self.claude_config.write_text(text, encoding="utf-8")
            rc, report, checks = unchanged(self.doctor)
            t = checks["workspace-trust"]
            self.assertEqual((rc, t["status"]), (0, "warning"))
            self.assertIn("could not be established: %s %s" % (self.claude_config, words), t["observed"])
        self.claude_config.unlink()
        rc, report, checks = self.doctor()
        self.assertEqual((rc, checks["workspace-trust"]["status"]), (0, "warning"))
        self.assertIn("does not exist", checks["workspace-trust"]["observed"])
        self.assertFalse(self.claude_config.exists())                       # and it was not created
        # where the file is: ~/.claude.json, or .claude.json in CLAUDE_CONFIG_DIR
        home, moved = self.tmp / "home", self.tmp / "moved"
        for d in (home, moved):
            d.mkdir()
        core.write_json(home / ".claude.json", {"projects": {str(self.root): {"hasTrustDialogAccepted": True}}})
        core.write_json(moved / ".claude.json", {"projects": {}})
        rc, report, checks = self.doctor(unset=("ASTERISM_CLAUDE_CONFIG",), HOME=str(home))
        self.assertEqual((rc, checks["workspace-trust"]["status"]), (0, "ready"))
        self.assertIn(str(home / ".claude.json"), checks["workspace-trust"]["observed"])
        rc, report, checks = self.doctor(unset=("ASTERISM_CLAUDE_CONFIG",), HOME=str(home), CLAUDE_CONFIG_DIR=str(moved))
        self.assertEqual((rc, report["missing"]), (1, ["workspace-trust"]))
        self.assertIn(str(moved / ".claude.json"), checks["workspace-trust"]["observed"])
        # nothing else from that file is ever printed
        self.trust(self.root, self.tmp / "another-project", other={"oauthAccount": {"emailAddress": "PLANTED"}})
        rc, out, err = self.run_cli("doctor", "--json")
        self.assertNotIn("PLANTED", out + err)
        self.assertNotIn("another-project", out + err)
        self.assertEqual(self.calls("claude"), [c for c in self.calls("claude") if c["argv"] == ["--version"]])

    def test_workspace_trust_follows_the_git_repository_root(self):
        """The documented rule: inside a repository trust is keyed on the repository root."""
        repo = (self.tmp / "repo").resolve()
        project = repo / "tools" / "flow"
        project.mkdir(parents=True)
        (repo / ".git").mkdir()
        self.assertEqual(self.run_cli("init", "--root", str(project))[0], 0)

        def trust_of(*trusted):
            core.write_json(self.claude_config, {"projects": {}})
            self.trust(*trusted)
            before = self.claude_config.read_bytes()
            rc, report, checks = self.doctor("--root", str(project))
            self.assertEqual(self.claude_config.read_bytes(), before)
            return rc, checks["workspace-trust"], checks
        rc, t, _ = trust_of()
        self.assertEqual((rc, t["status"]), (1, "missing"))
        self.assertIn("no trust record for the repository root %s" % repo, t["observed"])
        self.assertIn("keys trust on the repository root, here %s" % repo, t["note"])
        # a record for a folder above the repository root does not count
        rc, t, _ = trust_of(self.tmp.resolve())
        self.assertEqual((rc, t["status"]), (1, "missing"))
        self.assertIn("the one for %s, a folder above the repository, does not cover it" % self.tmp.resolve(),
                      t["observed"])
        self.assertIn("accept the trust prompt", t["fix"])
        # a record for the project folder, below the root, is not what the rule keys on: not established
        rc, t, _ = trust_of(project)
        self.assertEqual((rc, t["status"]), (0, "warning"))
        self.assertIn("no trust record for the repository root %s; the project folder %s has one" % (repo, project),
                      t["observed"])
        # the repository root is trusted: a project in a subfolder is covered
        rc, t, checks = trust_of(repo)
        self.assertEqual((rc, t["status"]), (0, "ready"))
        self.assertEqual(t["observed"], "Claude Code has a trust record for %s, the root of the git repository the "
                         "project is in (in %s)" % (repo, self.claude_config))
        self.assertEqual(checks["git-repository"]["observed"], str(repo))
        # ... but a repository nested in it is not (a submodule: `.git` is a file there)
        nested = repo / "vendor" / "lib"
        nested.mkdir(parents=True)
        (nested / ".git").write_text("gitdir: ../../.git/modules/lib\n", encoding="utf-8")
        self.assertEqual(doctor.repository_root(nested / "src"), nested)
        self.assertEqual(doctor.trust_record(nested), ("outside", str(repo)))
        # a linked worktree is keyed on the main checkout's root
        worktree = self.tmp.resolve() / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: %s/.git/worktrees/wt\n" % repo, encoding="utf-8")
        self.assertEqual(doctor.repository_root(worktree), repo)
        self.assertEqual(doctor.trust_record(worktree), ("own", str(repo)))
        self.assertIsNone(doctor.repository_root(self.tmp))
        # the project is the repository root itself: as before
        (self.root / ".git").mkdir()
        core.write_json(self.claude_config, {"projects": {}})
        self.trust(self.root)
        rc, report, checks = self.doctor()
        self.assertEqual((rc, checks["workspace-trust"]["observed"]),
                         (0, "Claude Code has a trust record for %s (in %s)" % (self.root, self.claude_config)))
        self.assertEqual(self.calls("claude"), [c for c in self.calls("claude") if c["argv"] == ["--version"]])

    def test_launcher_fallback_and_unattended_prompts_are_reported(self):
        rc, report, checks = self.doctor()
        f, u = checks["launcher-fallback"], checks["unattended-prompts"]
        self.assertEqual((f["status"], f["required"], f["observed"]),
                         ("ready", False, "not needed: every position starts with claude-bg"))
        self.assertEqual((u["status"], u["required"]), ("ready", False))
        self.assertIn("refused, not asked (`unattended_prompts` in %s)" % (self.root / ".asterism/config.json"),
                      u["observed"])
        self.assertIn("Nothing is granted by this.", u["note"])
        self.assertIn("Measured with real background sessions", u["note"])
        self.assertIn("its superior is told for it", u["note"])
        inside = {"ORCA_TERMINAL_HANDLE": "term_me"}
        rc, report, checks = self.doctor(**inside)
        self.assertEqual(checks["launcher-fallback"]["observed"],
                         "orca-tab falls back to claude-bg (manager, supervisor, lead, staff)")
        self.assertIn("An untrusted workspace has no fallback", checks["launcher-fallback"]["note"])
        with self.changed(".asterism/config.json", '{"launcher_fallback": "none", "unattended_prompts": "ask"}'):
            rc, report, checks = self.doctor(**inside)
            f, u = checks["launcher-fallback"], checks["unattended-prompts"]
            self.assertEqual((rc, f["status"], u["status"]), (0, "warning", "warning"))    # warnings, still ready
            self.assertIn("when orca-tab cannot start a session, the mail waits until it can", f["observed"])
            self.assertIn("asked (`unattended_prompts` in", u["observed"])
            self.assertIn("waits at a permission prompt until somebody answers", u["observed"])
            for cid in ("launcher-fallback", "unattended-prompts"):
                self.assertIn(cid, report["warnings"])
            self.assertEqual(self.doctor()[2]["launcher-fallback"]["observed"],
                             "off (`launcher_fallback` is `none`); every position starts with claude-bg anyway")
        # an explicit choice in the project's settings file decides before the config
        with self.changed(".asterism/claude-settings.json",
                          '{"permissions": {"allow": ["Bash(asterism *)"], "denyInsteadOfPrompting": false}}'):
            u = self.doctor()[2]["unattended-prompts"]
            self.assertEqual(u["status"], "warning")
            self.assertIn("asked (`permissions.denyInsteadOfPrompting` in", u["observed"])
        with self.changed(".asterism/claude-settings.json",
                          '{"permissions": {"allow": ["Bash(asterism *)"], "denyInsteadOfPrompting": "yes"}}'):
            rc, report, checks = self.doctor()
            self.assertEqual((rc, report["missing"]), (1, ["claude-settings"]))
            self.assertIn("`permissions.denyInsteadOfPrompting` must be true or false",
                          checks["claude-settings"]["observed"])
        with self.changed(".asterism/config.json", '{"launcher_fallback": "tmux", "unattended_prompts": "maybe", '
                                                   '"monitor_autostart": 1, "monitor_idle_seconds": 0}'):
            rc, report, checks = self.doctor()
            self.assertEqual((rc, report["missing"]), (1, ["config"]))
            self.assertEqual(checks["config"]["observed"],
                             '`launcher_fallback` must be one of claude-bg, none, not "tmux"; `unattended_prompts` '
                             'must be one of deny, ask, not "maybe"; `monitor_autostart` must be true or false, '
                             'not 1; `monitor_idle_seconds` must be a positive number, not 0')
        self.assertEqual({tuple(c["argv"]) for c in self.calls()}, {("--version",)})

    def test_git_repository_is_a_warning_only(self):
        rc, report, checks = self.doctor()
        self.assertEqual((rc, checks["git-repository"]["status"], checks["git-repository"]["required"]),
                         (0, "warning", False))
        (self.root / ".git").mkdir()
        rc, report, checks = self.doctor()
        self.assertEqual((checks["git-repository"]["status"], checks["git-repository"]["observed"]),
                         ("ready", str(self.root.resolve())))

    def test_orca_is_required_only_when_a_launcher_reaches_it_and_is_never_executed(self):
        marker = self.tmp / "the-screen-reader-ran"
        fake = self.tools(orca=SCREEN_READER % str(marker), **{"orca-ide": "#!/bin/sh\nexit 0\n"})
        path = "%s%s%s" % (fake, os.pathsep, os.environ["PATH"])
        inside = {"ORCA_TERMINAL_HANDLE": "term_me"}
        self.assertTrue(doctor._is_screen_reader(fake / "orca"))
        self.assertFalse(doctor._is_screen_reader(fake / "orca-ide"))
        self.assertFalse(doctor._is_screen_reader(STUBS / "orca"))
        # outside Orca with `auto`: every position is a background session and Orca is optional
        rc, report, checks = self.doctor()
        self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "ready", False))
        self.assertIn("Not needed here", checks["orca"]["note"])
        # inside Orca `auto` opens tabs, so the Orca CLI is required; the variable names it
        rc, report, checks = self.doctor(**inside)
        self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "ready", True))
        self.assertEqual(checks["launchers"]["observed"], "orca-tab: manager, supervisor, lead, staff")
        self.assertIn("the orca-tab launcher opens manager, supervisor, lead, staff", checks["orca"]["note"])
        self.assertIn("(from ASTERISM_ORCA_BIN)", checks["orca"]["observed"])
        # The CLI being there does not say that Orca knows this project as a workspace, which the orca-tab
        # launcher needs. Only the Orca CLI can tell and doctor never runs it: a warning that says so, not ready.
        w = checks["orca-workspace"]
        self.assertEqual((w["status"], "orca-workspace" in report["warnings"]), ("warning", True))
        self.assertIn("not checked: whether Orca knows a workspace that is %s or contains it" % self.root,
                      w["observed"])
        self.assertIn("otherwise in the workspace that contains it", w["note"])
        self.assertIn("selector_not_found", w["note"])
        self.assertIn("`doctor` never executes it", w["note"])
        self.assertIn("`orca-ide worktree current` in the project folder", w["fix"])
        self.assertNotIn("orca-workspace", self.doctor()[2])               # no position opens a tab: not listed
        # in a background session the inherited Orca markers do not count: `auto` is claude-bg there
        rc, report, checks = self.doctor(CLAUDE_JOB_DIR="/home/someone/.claude/jobs/ab12cd34", **inside)
        self.assertEqual((checks["launchers"]["observed"], checks["orca"]["required"]),
                         ("claude-bg: manager, supervisor, lead, staff", False))
        self.assertIn("a background session, where inherited Orca markers do not count", checks["launchers"]["note"])
        self.assertNotIn("orca-workspace", checks)
        rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), ORCA_CLI_COMMAND=str(fake / "orca-ide"),
                                         **inside)
        self.assertEqual((rc, checks["orca"]["observed"]), (0, "%s (from ORCA_CLI_COMMAND)" % (fake / "orca-ide")))
        # No variable: the launchers run `orca-ide`, the Orca CLI on this PATH. The bare name `orca`, the
        # screen reader here, is never taken.
        rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=path, **inside)
        self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "ready", True))
        self.assertEqual(checks["orca"]["observed"], "%s (`orca-ide` on PATH)" % (fake / "orca-ide"))
        rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=path)       # the same, outside Orca
        self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "ready", False))
        # a variable that names the screen reader, by path or by the bare name, is not the Orca CLI either
        for named in (str(fake / "orca"), "orca"):
            rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=path, ORCA_CLI_COMMAND=named,
                                             **inside)
            self.assertEqual((rc, report["missing"]), (1, ["orca"]), named)
            self.assertIn("is the GNOME Orca screen reader, not the Orca CLI", checks["orca"]["observed"])
        # the orca-tab launcher set in the configuration needs it outside Orca as well
        with self.changed(".asterism/config.json", '{"launcher": "orca-tab"}'):
            self.assertEqual(self.doctor()[2]["orca"]["required"], True)
            rc, report, checks = self.doctor(ASTERISM_ORCA_BIN=str(self.tmp / "no-such-orca"))
            self.assertEqual((rc, report["missing"]), (1, ["orca"]))
            self.assertIn("is not an executable file", checks["orca"]["observed"])
            self.assertIn("claude-bg or tmux", checks["orca"]["fix"])
        # no Orca on the machine at all: optional and missing, and the result is still ready
        rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=str(self.bare_path("bash")))
        self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "missing", False))
        self.assertIn("orca", report["optional_missing"])
        self.assertIn("`orca-ide` was not found, and ORCA_CLI_COMMAND is not set", checks["orca"]["observed"])
        rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=str(self.bare_path("bash")), **inside)
        self.assertEqual((rc, report["missing"]), (1, ["orca"]))
        # should the launchers ever resolve to the bare name `orca` again, doctor says what that name is here
        real_tool = core.tool
        with mock.patch.object(core, "tool", lambda name: "orca" if name == "orca" else real_tool(name)):
            rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=path, **inside)
            self.assertEqual((rc, report["missing"]), (1, ["orca"]))
            self.assertIn("would run the bare name `orca`, which is %s here: the GNOME Orca screen reader"
                          % (fake / "orca"), checks["orca"]["observed"])
            self.assertIn("The Orca CLI is at %s." % (fake / "orca-ide"), checks["orca"]["observed"])
            self.assertIn("export ORCA_CLI_COMMAND=%s" % (fake / "orca-ide"), checks["orca"]["fix"])
            rc, report, checks = self.doctor(unset=("ASTERISM_ORCA_BIN",), PATH=path)
            self.assertEqual((rc, checks["orca"]["status"], checks["orca"]["required"]), (0, "warning", False))
        self.assertFalse(marker.exists())                                   # the planted screen reader never ran
        self.assertEqual(self.calls("orca"), [])                            # and neither did the stub of the Orca CLI
        self.assertEqual({tuple(c["argv"]) for c in self.calls()}, {("--version",)})

    def test_core_tool_never_falls_back_to_the_bare_orca(self):
        # On Linux the bare name `orca` is GNOME's screen reader; the launchers must never run it.
        with mock.patch.dict(os.environ):
            for var in ("ASTERISM_ORCA_BIN", "ORCA_CLI_COMMAND"):
                os.environ.pop(var, None)
            self.assertEqual(core.tool("orca"), "orca-ide")
            os.environ["ORCA_CLI_COMMAND"] = "/opt/example/orca-cli"
            self.assertEqual(core.tool("orca"), "/opt/example/orca-cli")
            os.environ["ASTERISM_ORCA_BIN"] = "/opt/example/stub"
            self.assertEqual(core.tool("orca"), "/opt/example/stub")

    def test_tmux_gh_and_systemd_are_judged_against_the_project(self):
        gone = str(self.tmp / "no-such-tool")
        rc, report, checks = self.doctor(ASTERISM_TMUX_BIN=gone, ASTERISM_GH_BIN=gone)
        self.assertEqual(rc, 0)                                             # optional and missing: still ready
        for cid in ("tmux", "gh"):
            self.assertEqual((checks[cid]["status"], checks[cid]["required"]), ("missing", False))
            self.assertIn(cid, report["optional_missing"])
            self.assertTrue(checks[cid]["fix"])
        self.assertIn("Not needed here", checks["tmux"]["note"])
        with self.changed(".asterism/config.json", '{"launcher": "tmux"}'):
            rc, report, checks = self.doctor()
            self.assertEqual((rc, checks["tmux"]["status"], checks["tmux"]["required"]), (0, "ready", True))
            self.assertEqual(checks["launchers"]["observed"], "tmux: manager, supervisor, lead, staff")
            rc, report, checks = self.doctor(ASTERISM_TMUX_BIN=gone)
            self.assertEqual((rc, report["missing"]), (1, ["tmux"]))
        tbl = (self.root / core.TABLE_NAME).read_text(encoding="utf-8")       # one position, in the table
        with self.changed(core.TABLE_NAME, tbl.replace("| 2 | close | resume | auto | - |",
                                                       "| 2 | close | resume | tmux | - |")):
            rc, report, checks = self.doctor(ASTERISM_TMUX_BIN=gone)
            self.assertEqual((rc, report["missing"]), (1, ["tmux"]))
            self.assertEqual(checks["tmux"]["note"], "Needed here: the tmux launcher opens supervisor.")
            self.assertEqual(checks["launchers"]["observed"], "claude-bg: manager, lead, staff; tmux: supervisor")
        # gh is never required, and its login is not asked about: that would contact GitHub
        self.assertIn("was not checked", self.doctor()[2]["gh"]["note"])
        # the systemd user session: `systemctl` on PATH and the user manager's socket
        path = "%s%s%s" % (self.tools(systemctl="#!/bin/sh\nexit 0\n"), os.pathsep, os.environ["PATH"])
        runtime = self.tmp / "rt"
        (runtime / "systemd").mkdir(parents=True)
        rc, report, checks = self.doctor(PATH=path, XDG_RUNTIME_DIR=str(runtime))
        self.assertEqual((rc, checks["systemd"]["status"], checks["systemd"]["required"]), (0, "missing", False))
        self.assertIn("no user manager socket", checks["systemd"]["observed"])
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(runtime / "systemd" / "private"))
        rc, report, checks = self.doctor(PATH=path, XDG_RUNTIME_DIR=str(runtime))
        self.assertEqual((rc, checks["systemd"]["status"]), (0, "ready"))
        rc, report, checks = self.doctor(PATH=str(self.bare_path("bash")), XDG_RUNTIME_DIR=str(runtime))
        self.assertIn("no `systemctl` on PATH", checks["systemd"]["observed"])
        self.assertEqual({(c["tool"], tuple(c["argv"])) for c in self.calls()}, {("claude", ("--version",))})

    def test_init_prints_the_summary_and_keeps_its_own_exit_code(self):
        facts = dict(doctor._platform(), system="Linux", machine="x86_64")
        fresh = self.tmp / "fresh"
        fresh.mkdir()
        self.trust(fresh)
        with mock.patch.object(doctor, "_platform", return_value=facts):
            rc, out, _ = self.run_cli("init", "--root", str(fresh))
            self.assertEqual(rc, 0)
            self.assertLess(out.index("Created: "), out.index("Doctor: "))
            self.assertIn("Doctor: ready (this machine and the project at %s)" % fresh, out)
            self.assertIn("`asterism doctor` lists every check", out)
            with mock.patch.dict(os.environ, {"ASTERISM_CLAUDE_BIN": str(self.tmp / "no-such-claude")}):
                rc, out, _ = self.run_cli("init", "--root", str(fresh))
        self.assertEqual(rc, 0)                                             # init did its own work
        self.assertIn("Created: nothing", out)
        self.assertIn("Doctor: NOT READY. Required and missing: Claude Code 2.1.345+.", out)
        self.assertRegex(out, r"(?m)^  missing  required  Claude Code 2\.1\.345\+ +`.*` was not found$")
        self.assertIn("fix: Install Claude Code 2.1.345 or later", out)
        self.assertNotIn("GitHub CLI", out)                                 # the summary lists what needs attention only

    def test_documents_name_the_same_requirements(self):
        need = doctor._dotted(doctor.MIN_CLAUDE)
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn("Claude Code %s or later" % need, readme)
        self.assertIn("3.%d" % doctor.MIN_PYTHON[1], readme)
        for path in ("README.md", "README.zh-CN.md", "docs/design.md", "docs/design.zh-CN.md",
                     "skills/asterism-doctor/SKILL.md"):
            self.assertTrue("asterism doctor" in (REPO / path).read_text(encoding="utf-8"), path)
        sub = next(a for a in cli.build_parser()._actions if a.dest == "cmd")
        self.assertIn("doctor", sub.choices)


if __name__ == "__main__":
    unittest.main()
