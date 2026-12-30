"""Automated tests for Asterism. claude, orca and tmux are all stubs from tests/stubs/; no real session starts."""
import contextlib
import io
import json
import os
import shutil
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

from asterism import (assistant, cli, core, courier, hooks, hr, launchers, lifecycle,  # noqa: E402
                      mailbox, mcp_server, registry, table)

STUBS = HERE / "stubs"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="asterism-test-"))
        self.root = self.tmp / "proj"
        self.root.mkdir()
        self.log = self.tmp / "stub.log"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CLAUDE", "ORCA_", "ASTERISM_", "TMUX", "STUB_"))}
        env.update(ASTERISM_ROOT=str(self.root), STUB_LOG=str(self.log), ASTERISM_SYNC_CLOSE="1",
                   ASTERISM_CLAUDE_BIN=str(STUBS / "claude"), ASTERISM_ORCA_BIN=str(STUBS / "orca"),
                   ASTERISM_TMUX_BIN=str(STUBS / "tmux"), CLAUDE_PID=str(os.getpid()))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.assertEqual(self.run_cli("init", "--root", str(self.root))[0], 0)

    # ---- helpers ----
    def run_cli(self, *argv, sid=None, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        env = {"CLAUDE_CODE_SESSION_ID": sid} if sid else {}
        with mock.patch.dict(os.environ, env), mock.patch("sys.stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def hook(self, event, sid, position=None, **data):
        data.setdefault("session_id", sid)
        data.setdefault("cwd", str(self.root))
        out, err = io.StringIO(), io.StringIO()
        env = {"CLAUDE_CODE_SESSION_ID": sid}
        if position:
            env["ASTERISM_POSITION"] = position
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = hooks.main(event, io.StringIO(json.dumps(data)))
        return rc, out.getvalue(), err.getvalue()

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

    def boot(self, position):
        """Let a freshly spawned position session "start": simulate its SessionStart."""
        s = self.only_session(position, states=("starting",))
        rc, out, _ = self.hook("session-start", s["id"], position, source="startup")
        self.assertEqual(rc, 0)
        return s["id"], out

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
        self.assertEqual(call[call.index("--session-id") + 1], m["id"])
        self.assertEqual(call[call.index("--plugin-dir") + 1], str(REPO))
        self.assertIn(mid, call[-1])
        settings = json.loads(Path(call[call.index("--settings") + 1]).read_text(encoding="utf-8"))
        self.assertEqual(settings["env"], {"ASTERISM_ROOT": str(self.root), "ASTERISM_POSITION": "manager",
                                           "ASTERISM_SESSION": m["id"]})
        self.assertEqual(settings["permissions"]["allow"], ["Bash(asterism *)"])
        self.assertNotIn("--permission-mode", call)
        self.assertEqual(m["handle"], m["id"].replace("-", "")[:8])
        mail, box = mailbox.find(self.root, mid)
        self.assertEqual((box, mail["claimed_by"], mail["state"]), ("cur", m["id"], "delivered"))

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
        self.send(a, "manager", "a second thing")
        resumes = [c["argv"] for c in self.calls("claude") if "--resume" in c["argv"]]
        self.assertEqual(len(resumes), 1)
        self.assertEqual(resumes[0][resumes[0].index("--resume") + 1], m)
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
        self.assertEqual(mailbox.find(self.root, mid)[1], "new")
        self.assertEqual(registry.sessions(self.root, position="manager")[0]["state"], "retired")
        self.run_cli("monitor", "once")
        self.assertEqual(mailbox.find(self.root, mid)[1], "cur")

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
        self.hook("stop", m)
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
        rc, out, _ = self.run_cli("assistant", "background", sid=sid)
        self.assertIn("/bg", out)

    def test_brief_tells_interactive_assistant_how_to_background(self):
        sid = str(uuid.uuid4())
        _, out, _ = self.hook("session-start", sid, source="startup")
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Position of this session: assistant", ctx)
        self.assertIn("/bg", ctx)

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

    def test_start_launches_background_assistant_and_attaches(self):
        seen = []
        sid, handle, _ = assistant.start(self.root, runner=lambda prog, argv: seen.append(argv))
        call = [c["argv"] for c in self.calls("claude") if "--bg" in c["argv"]][0]
        self.assertEqual(call[call.index("--session-id") + 1], sid)
        self.assertEqual(seen, [[str(STUBS / "claude"), "attach", handle]])
        self.assertEqual(registry.get(self.root, sid)["position"], "assistant")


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
        agents.write_text(json.dumps([{"sessionId": blocked, "kind": "background", "id": "bb", "pid": os.getpid(),
                                       "state": "blocked", "waitingFor": "permission prompt"}]), encoding="utf-8")
        with mock.patch.dict(os.environ, {"STUB_AGENTS": str(agents)}):
            hr.sync(self.root)
            hr.sync(self.root)
        self.assertEqual(registry.get(self.root, dead)["state"], "closed")
        notices = [m for m in mailbox.listing(self.root, "manager", "new") if "permission prompt" in m["body"]]
        self.assertEqual(len(notices), 1)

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
        self.assertEqual(len(entries), 7)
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
        self.assertEqual(ran, ["session-start", "wait-mail", "prompt-submit", "stop", "wait-mail",
                               "pre-compact", "session-end"])
        rec = registry.get(self.root, sid)
        self.assertEqual((rec["position"], rec["state"]), ("assistant", "closed"))


if __name__ == "__main__":
    unittest.main()
