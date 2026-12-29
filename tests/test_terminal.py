from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
import sqlite3
import subprocess
import sys
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase
from dispatch_lib import cli, codex_terminal, native, terminal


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

    def detached_codex(self):
        self.project = self.tmp_path / "repo"
        self.project.mkdir()
        self.db = self.tmp_path / "state_5.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT, cwd TEXT, name TEXT, archived INT, originator TEXT)")
            db.executemany("INSERT INTO threads VALUES (?, ?, ?, 0, 'codex-tui')",
                           [("one", str(self.project), "甲"), ("two", str(self.project), "乙")])
        self.panes = []
        for proc, name in ((self.a, "甲"), (self.b, "乙")):
            self.processes[proc.pid] = proc._replace(command="codex")
            self.panes.append(dict(id=name, tty=proc.tty, pid=proc.pid, name=f"⠧ {name} | repo",
                                   workingDirectory=str(self.project), nameOverride=""))
        for patch in (
            mock.patch.dict(os.environ, CODEX_THREAD_ID="one", CODEX_SESSION_ID="", GHOSTTY_SURFACE_ID="stale"),
            mock.patch.object(os, "getppid", return_value=800),
            mock.patch.object(codex_terminal, "_state_database", return_value=self.db),
            mock.patch.object(codex_terminal, "_panes", return_value=self.panes),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_state_database_uses_highest_numeric_regular_file(self):
        for filename in ("state_9.sqlite", "state_10.sqlite", "state_latest.sqlite"):
            (self.tmp_path / filename).touch()
        expected = self.tmp_path / "state_10.sqlite"
        (self.tmp_path / "state_11.sqlite").symlink_to(expected)
        (self.tmp_path / "state_12.sqlite").mkdir()
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp_path)):
            self.assertEqual(codex_terminal._state_database(), expected)

    def test_thread_aliases_are_ambiguous_in_one_query(self):
        self.detached_codex()
        alias = self.project.with_name("REPO")
        if not alias.exists():
            alias.symlink_to(self.project, target_is_directory=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE threads SET name='甲', cwd=? WHERE id='two'", (str(alias),))
        queries = []
        connect = sqlite3.connect

        def trace(*args, **kwargs):
            self.assertEqual(kwargs["timeout"], 1.0)
            db = connect(*args, **kwargs)
            db.set_trace_callback(queries.append)
            return db

        with mock.patch.object(sqlite3, "connect", side_effect=trace):
            self.assertIsNone(codex_terminal._thread("one"))
        self.assertEqual(len(queries), 1)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE threads SET archived=1 WHERE id='two'")
        self.panes[0]["workingDirectory"] = str(alias)
        self.assertEqual(codex_terminal.lookup_pane("one"), ("found", codex_terminal.Pane("甲", self.a.tty, 630)))
        for invalid in (None, 42, "", "bad\x00cwd"):
            self.panes[0]["workingDirectory"] = invalid
            self.assertEqual(codex_terminal.lookup_pane("one"), ("unmatched", None))
        self.assertFalse(codex_terminal._same_dir(str(self.project), "bad\x00cwd"))

    def test_offline_ghostty_is_quiet_only_outside_ghostty(self):
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout="null")):
            self.assertIsNone(codex_terminal._panes())
        self.detached_codex()
        codex_terminal._panes.return_value = None
        self.assertEqual(codex_terminal.lookup_pane("one"), ("offline", None))
        self.assertIsNone(codex_terminal.find_pane("one"))
        for program in ("", "Ghostty"):
            with mock.patch.dict(os.environ, GHOSTTY_SURFACE_ID="", TERM_PROGRAM=program), \
                    redirect_stderr(io.StringIO()) as errors:
                terminal.register("one")
            self.assertEqual("Ghostty" in errors.getvalue(), bool(program))

    def test_detached_codex_same_project_keeps_separate_plans_and_history(self):
        self.detached_codex()
        with redirect_stderr(io.StringIO()) as errors:
            for session in ("one", "two"):
                with mock.patch.dict(os.environ, CODEX_THREAD_ID=session):
                    self.command("init", "--cwd", str(self.project), "--task-id", session,
                                 "--title", session, "--spec", "demo")
                    self.command("plan", session, "--doing", session)
            self.panes.reverse()
            self.command("plan", "one", "--done", "first")
            self.command("finish", "one")
        self.assertEqual(errors.getvalue(), "")
        first = json.loads(self.command("board", "--json", "--terminal", self.a.tty, "630", "--include-finished"))
        self.assertEqual(first["session_id"], "one")
        task, = first["tasks"]
        self.assertTrue(task["finished"])
        self.assertEqual(task["plan"], [{"status": "completed", "title": "first"}])
        other, = self.snapshot(self.b)["tasks"]
        self.assertEqual(other["task_id"], "two")

    def test_detached_codex_refuses_ambiguous_or_unverified_panes(self):
        self.detached_codex()
        pane, other = self.panes
        cases = ([], [pane, dict(other, name=pane["name"])], [dict(pane, nameOverride="甲 | repo")],
                 [dict(pane, workingDirectory="/other/repo")], [dict(pane, pid=self.b.pid)],
                 [dict(pane, name="甲的其他任务 | repo")])
        for panes in cases:
            with self.subTest(panes=panes), mock.patch.object(codex_terminal, "_panes", return_value=panes):
                with redirect_stderr(io.StringIO()) as errors:
                    terminal.register("one")
                self.assertIn("Ghostty", errors.getvalue())
        self.processes[self.a.pid] = self.a._replace(command="zsh")
        with redirect_stderr(io.StringIO()):
            terminal.register("one")
        self.assertFalse(terminal._path(self.a.tty).exists())
        self.assertFalse(terminal._path(self.b.tty).exists())

    def test_detached_codex_duplicate_name_and_query_failure_keep_task(self):
        self.detached_codex()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE threads SET name='甲' WHERE id='two'")
        with redirect_stderr(io.StringIO()) as errors:
            saved = json.loads(self.command("init", "--cwd", str(self.project), "--task-id", "demo",
                                            "--title", "demo", "--spec", "test"))
        self.assertEqual(saved["main_session_id"], "one")
        self.assertIn("任务已保存", errors.getvalue())
        codex_terminal._panes.assert_not_called()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE threads SET name='乙' WHERE id='two'")
        codex_terminal._panes.side_effect = subprocess.TimeoutExpired("osascript", 2)
        with redirect_stderr(io.StringIO()) as errors:
            updated = json.loads(self.command("plan", "demo", "--doing", "check"))
        self.assertEqual(updated["plan"][0]["title"], "check")
        self.assertIn("关联到当前分屏", errors.getvalue())
        self.assertFalse(terminal._path(self.a.tty).exists())

    def test_detached_codex_rechecks_process_and_preserves_manual_binding(self):
        self.detached_codex()
        proc = self.processes[self.a.pid]
        with mock.patch.object(terminal, "_process", side_effect=[None, proc, proc._replace(started="new")]):
            with redirect_stderr(io.StringIO()):
                terminal.register("one")
        self.assertFalse(terminal._path(self.a.tty).exists())
        self.command("bind", "--terminal", self.a.tty, "630", "--session", "manual")
        with redirect_stderr(io.StringIO()) as errors:
            terminal.register("one")
        self.assertIn("Ghostty", errors.getvalue())
        self.assertEqual(self.snapshot(self.a)["session_id"], "manual")

    def test_automatic_binding_repairs_corrupt_file_and_skips_redundant_writes(self):
        self.detached_codex()
        path = terminal._path(self.a.tty)
        path.parent.mkdir()
        for invalid in (b"{", b"\xff"):
            path.write_bytes(invalid)
            terminal.register("one")
            self.assertEqual(self.snapshot(self.a)["session_id"], "one")
        with mock.patch.object(terminal.state, "write_private_text") as write:
            terminal.register("one")
            write.assert_not_called()
        self.command("bind", "--terminal", self.a.tty, "630", "--session", "manual")
        with mock.patch.object(codex_terminal, "find_pane") as recheck:
            terminal.register("one", notify=False)
            recheck.assert_not_called()
        self.assertEqual(self.snapshot(self.a)["session_id"], "manual")

    def test_detached_codex_rejects_session_mismatch_and_pane_reuse(self):
        self.detached_codex()
        with redirect_stderr(io.StringIO()):
            terminal.register("two")
            codex_terminal._panes.assert_not_called()
            replacement = dict(self.panes[0], id="replacement")
            codex_terminal._panes.side_effect = [self.panes, [replacement]]
            terminal.register("one")
        self.assertFalse(terminal._path(self.a.tty).exists())
        self.assertFalse(terminal._path(self.b.tty).exists())

    def test_detached_bind_and_registration_without_surface_id(self):
        self.detached_codex()
        self.command("bind", "--session", "one")
        self.assertEqual(self.snapshot(self.a)["session_id"], "one")
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="two"):
            os.environ.pop("GHOSTTY_SURFACE_ID", None)
            os.environ.pop("TERM_PROGRAM", None)
            with redirect_stderr(io.StringIO()) as errors:
                terminal.register("two")
            self.assertEqual(errors.getvalue(), "")
            self.panes.clear()
            for program in ("", "Ghostty"):
                with mock.patch.dict(os.environ, TERM_PROGRAM=program), redirect_stderr(io.StringIO()) as errors:
                    terminal.register("two")
                self.assertIn("任务已保存", errors.getvalue())
        self.assertEqual(self.snapshot(self.b)["session_id"], "two")
        with self.assertRaisesRegex(SystemExit, "foreground"):
            self.command("bind", "--terminal", self.b.tty, "630", "--session", "one")

    def test_detached_thread_switch_only_replaces_same_surface_automatic_binding(self):
        self.detached_codex()
        terminal.register("one")
        pane, other = self.panes
        self.panes[:] = [dict(pane, name=other["name"], id="different")]
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="two"):
            with redirect_stderr(io.StringIO()) as errors:
                terminal.register("two")
            self.assertIn("Ghostty", errors.getvalue())
            self.assertEqual(self.snapshot(self.a)["session_id"], "one")
            self.panes[0]["id"] = pane["id"]
            terminal.register("two")
            self.assertEqual(self.snapshot(self.a)["session_id"], "two")
            self.command("bind", "--session", "two")
            terminal.register("two")
        self.panes[:] = [pane]
        with redirect_stderr(io.StringIO()) as errors:
            terminal.register("one")
        self.assertIn("Ghostty", errors.getvalue())
        self.assertEqual(self.snapshot(self.a)["session_id"], "two")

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

    def test_pipeline_foreground_group_returns_to_shell(self):
        shell = self.a._replace(foreground=750)
        self.processes[shell.pid] = shell
        with mock.patch.object(os, "getppid", return_value=shell.pid), \
                mock.patch.object(os, "getpid", return_value=751), mock.patch.object(os, "getpgrp", return_value=750):
            self.assertEqual(terminal._host(), shell)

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
