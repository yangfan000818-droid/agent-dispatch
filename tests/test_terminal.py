from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
import sys
from unittest import mock

from support import DispatchTestBase
from dispatch_lib import cli, native, terminal


class TestTerminal(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()
        self.a = terminal.Process(630, 12, "/dev/ttys001", 630, "first")
        self.b = terminal.Process(640, 13, "/dev/ttys002", 640, "second")
        self.processes = {630: self.a, 640: self.b}
        for patch in (
            mock.patch.object(terminal, "_process", side_effect=self.processes.get),
            mock.patch.dict(os.environ, GHOSTTY_SURFACE_ID="0x1234", AGENT_DISPATCH_SESSION_ID="",
                            CODEX_THREAD_ID="outside", AGENT_DISPATCH_DEPTH="0"),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def command(self, *argv):
        args = self.parser.parse_args(argv)
        with redirect_stdout(io.StringIO()) as output:
            args.func(args)
        return output.getvalue()

    def snapshot(self, proc):
        return json.loads(self.command("board", "--json", "--terminal", proc.tty, str(proc.pid)))

    def test_focus_filters_same_project_and_missing_binding_fails_closed(self):
        project = self.tmp_path / "repo"
        project.mkdir()
        for host, session in ((self.a, "one"), (self.b, "two")):
            with mock.patch.object(terminal, "_host", return_value=host):
                self.command("init", "--cwd", str(project), "--task-id", session,
                             "--title", session, "--spec", "test", "--session", session)
        for host, session in ((self.a, "one"), (self.b, "two"), (self.a, "one")):
            snapshot = self.snapshot(host)
            self.assertEqual(snapshot["session_id"], session)
            self.assertEqual([task["task_id"] for task in snapshot["tasks"]], [session])
        with mock.patch.object(terminal, "_host", return_value=self.a):
            self.command("attach", "one", "--session", "new")
        self.assertEqual(self.snapshot(self.a)["session_id"], "new")
        self.command("finish", "one", "--session", "new")
        self.assertEqual(self.snapshot(self.a), {"session_id": "new", "tasks": []})
        with mock.patch("dispatch_lib.board.json_board", side_effect=AssertionError):
            self.assertEqual(self.snapshot(self.a._replace(tty="/dev/ttys009")), {"session_id": None, "tasks": []})
            self.assertIsNone(self.snapshot(self.a._replace(pid=123))["session_id"])
            self.processes[630] = self.a._replace(started="reused")
            self.assertIsNone(self.snapshot(self.a)["session_id"])
            self.processes[630] = self.a._replace(foreground=880)
            self.assertIsNone(self.snapshot(self.a)["session_id"])

    def test_bind_checks_foreground_and_ignores_damaged_files(self):
        with self.assertRaisesRegex(SystemExit, "foreground"):
            self.command("bind", "--terminal", self.b.tty, str(self.a.pid))
        self.command("bind", "--terminal", self.a.tty, str(self.a.pid), "--session", "new")
        self.assertEqual(self.snapshot(self.a)["session_id"], "new")
        path = terminal._path(self.a.tty)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for bad in ("{", "[]", '{"pid":630,"started":"first","session_id":""}'):
            path.write_text(bad)
            self.assertIsNone(self.snapshot(self.a)["session_id"])
        self.assertIsNone(terminal.resolve("../../elsewhere", "630"))
        with self.assertRaisesRegex(SystemExit, "requires --json"):
            self.command("board", "--terminal", self.a.tty, "630")

    def test_unassigned_task_clears_prior_session_in_same_terminal(self):
        project = self.tmp_path / "empty"
        project.mkdir()
        with mock.patch.object(terminal, "_host", return_value=self.a):
            terminal.register("old")
            self.assertEqual(self.snapshot(self.a)["session_id"], "old")
            with mock.patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
                self.command("init", "--cwd", str(project), "--title", "unassigned", "--spec", "test")
            self.assertEqual(self.snapshot(self.a), {"session_id": None, "tasks": []})

    def test_terminal_plan_history_is_limited_to_bound_session(self):
        project = self.tmp_path / "repo"
        project.mkdir()
        for host, session in ((self.a, "one"), (self.b, "two")):
            with mock.patch.object(terminal, "_host", return_value=host):
                self.command("init", "--cwd", str(project), "--task-id", session, "--session", session,
                             "--title", session, "--spec", "test")
                self.command("plan", session, "--session", session, "--done", session)
                self.command("finish", session, "--session", session)
                self.command("native", session, "--session", session, "--status", "running", "--title", session)
                self.command("native", session, "--session", session, "--status", "cancelled")
        for host, session in ((self.b, "two"), (self.a, "one")):
            snapshot = json.loads(self.command("board", "--json", "--terminal", host.tty, str(host.pid),
                                               "--include-finished"))
            tasks = {row["task_id"]: row for row in snapshot["tasks"]}
            self.assertEqual(set(tasks), {session, "native:" + session})
            self.assertTrue(all(t["finished"] for t in tasks.values()))
            self.assertEqual(tasks[session]["plan"], [{"title": session, "status": "completed"}])
            self.assertEqual(tasks["native:" + session]["status"], "已取消")

    def test_rebinding_during_snapshot_discards_old_rows(self):
        self.command("bind", "--terminal", self.a.tty, "630", "--session", "one")

        def switch_session(session, **kwargs):
            self.command("bind", "--terminal", self.a.tty, "630", "--session", "two")
            return {"session_id": session, "tasks": [{"title": "stale"}]}

        with mock.patch("dispatch_lib.board.json_board", side_effect=switch_session):
            self.assertEqual(self.snapshot(self.a), {"session_id": None, "tasks": []})
        self.assertEqual(self.snapshot(self.a)["session_id"], "two")

    def test_outer_foreground_host_wins_over_subprocess_pty(self):
        self.processes[99] = terminal.Process(99, 630, "/dev/ttys004", 99, "inner")
        with mock.patch.object(os, "getppid", return_value=99):
            self.assertEqual(terminal._host(), self.a)
        with mock.patch.object(os, "getppid", return_value=800):
            self.assertIsNone(terminal._host())

    def test_hook_turnover_native_isolation_and_nested_guard(self):
        def hook(name, session):
            event = dict(hook_event_name=name, session_id=session, agent_id="native-id",
                         agent_type="Worker", prompt="private prompt")
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(event))):
                return self.command("panel-hook")

        with mock.patch.object(terminal, "_host", return_value=self.a):
            hook("SessionStart", "one")
            hook("SubagentStart", "one")
            result = self.snapshot(self.a)
            self.assertEqual([row["task_id"] for row in result["tasks"]], ["native:native-id"])
            self.assertNotIn("private prompt", json.dumps(result))
            with mock.patch.dict(os.environ, AGENT_DISPATCH_DEPTH="1"):
                hook("SessionStart", "nested")
            self.assertEqual(self.snapshot(self.a)["session_id"], "one")
            hook("UserPromptSubmit", "two")
            self.assertEqual(self.snapshot(self.a), {"session_id": "two", "tasks": []})
            self.assertEqual(json.loads(hook("SubagentStop", "one")), {})
            self.assertEqual(native.rows("one"), [])
            self.assertEqual(self.snapshot(self.a)["session_id"], "two")
