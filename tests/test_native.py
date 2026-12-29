from __future__ import annotations

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase
from dispatch_lib import board, lifecycle, native, progress, state

ROW_KEYS = {
    "task_id", "main_session_id", "source_cwd", "updated_at", "round", "title",
    "project", "group", "status", "step", "verify", "review", "finalization", "age",
}


class NativeTestBase(DispatchTestBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="sess-a",
                              CODEX_THREAD_ID="", CODEX_SESSION_ID="")
        env.start()
        self.addCleanup(env.stop)
        self.cwd = self.tmp_path / "work" / "demo"
        self.cwd.mkdir(parents=True)
        self.other_cwd = self.tmp_path / "work" / "other"
        self.other_cwd.mkdir(parents=True)
        self.parser = argparse.ArgumentParser(prog="dispatch")
        sub = self.parser.add_subparsers(dest="command", required=True)
        native.add_parser(sub)

    @contextmanager
    def _chdir(self, path):
        previous = os.getcwd()
        os.chdir(path)
        try:
            yield
        finally:
            os.chdir(previous)

    def run_native(self, *argv, cwd=None, env=None, expect=None):
        args = self.parser.parse_args(["native", *argv])
        errors = io.StringIO()
        with mock.patch.dict(os.environ, env or {}), self._chdir(cwd or self.cwd):
            if expect is not None:
                with redirect_stderr(errors), redirect_stdout(io.StringIO()), \
                        self.assertRaisesRegex(SystemExit, expect):
                    args.func(args)
                return None
            output = io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                args.func(args)
        return json.loads(output.getvalue())


class TestNativeRegistration(NativeTestBase):
    def test_first_running_registration_emits_row_and_private_file(self):
        uuid = "550e8400-e29b-41d4-a716-446655440000"
        record = self.run_native(uuid, "--status", "running", "--title", "子 Agent 任务", "--agent", "claude")
        self.assertEqual(set(record), ROW_KEYS)
        self.assertEqual(record["task_id"], f"native:{uuid}")
        self.assertEqual(record["main_session_id"], "sess-a")
        self.assertEqual(record["source_cwd"], str(self.cwd.resolve()))
        self.assertEqual(record["project"], "demo")
        self.assertEqual(record["round"], 1)
        self.assertEqual(record["title"], "子 Agent 任务")
        self.assertEqual(record["group"], "active")
        self.assertEqual(record["status"], "运行中")
        self.assertIn("claude", record["step"])
        self.assertIn("原生", record["step"])
        for key in ("verify", "review", "finalization"):
            self.assertEqual(record[key], "-")
        self.assertRegex(record["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertTrue(record["age"].endswith("秒前"))

        path = self.state_home / ".native" / f"{uuid}.json"
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.state_home / uuid).exists())
        self.assertTrue((self.state_home / ".locks" / f"native-{uuid}.lock").exists())
        stored = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(stored["task_id"], uuid)

        listed = native.rows("sess-a")
        self.assertEqual(len(listed), 1)
        self.assertEqual({key: listed[0][key] for key in ROW_KEYS - {"age"}},
                         {key: record[key] for key in ROW_KEYS - {"age"}})
        self.assertEqual(native.rows("other-session"), [])

    def test_explicit_cwd_must_be_a_directory(self):
        row = self.run_native("job", "--status", "running", "--title", "demo", "--cwd", str(self.other_cwd))
        self.assertEqual(row["source_cwd"], str(self.other_cwd.resolve()))
        self.assertEqual(row["project"], "other")
        file = self.cwd / "file"
        file.touch()
        for path in (file, self.cwd / "missing"):
            self.run_native("bad", "--status", "running", "--title", "demo", "--cwd", str(path),
                            expect="Working directory")
        self.assertIsNone(native._read_record("bad"))

    def test_new_record_requires_running_and_nonempty_title(self):
        self.run_native("abc", "--status", "running", expect="--title")
        self.run_native("abc", "--status", "running", "--title", "   ", expect="--title")
        self.run_native("abc", "--status", "completed", "--title", "done", expect="running")
        self.assertFalse((self.state_home / ".native" / "abc.json").exists())

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["native", "abc", "--status", "bogus"])

        self.run_native("abc", "--status", "running", "--title", "x",
                        env={"AGENT_DISPATCH_SESSION_ID": ""}, expect="--session")
        record = self.run_native("abc", "--status", "running", "--title", "x", "--session", "sess-b",
                                 env={"AGENT_DISPATCH_SESSION_ID": ""})
        self.assertEqual(record["main_session_id"], "sess-b")

    def test_invalid_and_traversal_task_ids_rejected_before_writing(self):
        for raw in ("../evil", "a/b", "a\\b", "..", "x" * 65, "", ".hidden", "中文任务", "native:foo"):
            with self.subTest(raw=raw):
                self.run_native(raw, "--status", "running", "--title", "x", expect="Invalid task_id")
        self.assertFalse((self.tmp_path / "work" / "evil.json").exists())
        self.assertFalse((self.state_home / "evil.json").exists())
        self.assertFalse((self.state_home / ".native").exists())

    def test_rows_empty_without_state_dir(self):
        self.assertEqual(native.rows("sess-a"), [])
        self.assertEqual(native.rows(None, True), [])
        self.assertFalse((self.state_home / ".native").exists())


class TestNativeUpdates(NativeTestBase):
    def test_repeated_updates_are_idempotent_and_terminal_can_reopen(self):
        first = self.run_native("job", "--status", "running", "--title", "First", "--agent", "claude")
        repeated = self.run_native("job", "--status", "running")
        self.assertEqual((repeated["round"], repeated["title"]), (1, "First"))
        self.assertIn("claude", repeated["step"])

        updated = self.run_native("job", "--status", "running", "--title", "Second", "--agent", "codex",
                                  cwd=self.other_cwd)
        self.assertEqual((updated["round"], updated["title"]), (1, "Second"))
        self.assertEqual(updated["source_cwd"], str(self.cwd.resolve()))
        self.assertEqual(updated["project"], "demo")
        self.assertIn("codex", updated["step"])
        files = sorted(path.name for path in (self.state_home / ".native").iterdir() if path.is_file())
        self.assertEqual(files, ["job.json"])

        done = self.run_native("job", "--status", "completed")
        self.assertEqual((done["round"], done["group"], done["status"]), (1, "passed", "已完成"))
        self.assertEqual(native.rows("sess-a"), [])
        self.assertEqual(len(native.rows("sess-a", include_finished=True)), 1)
        self.assertEqual(len(native.rows(None)), 1)
        self.assertEqual(self.run_native("job", "--status", "completed")["round"], 1)

        reopened = self.run_native("job", "--status", "running")
        self.assertEqual((reopened["round"], reopened["group"], reopened["status"]), (2, "active", "运行中"))
        self.assertIn("codex", reopened["step"])
        self.assertEqual(len(native.rows("sess-a")), 1)

        failed = self.run_native("job", "--status", "failed")
        self.assertEqual((failed["group"], failed["status"], failed["round"]), ("attention", "执行失败", 2))
        cancelled = self.run_native("job", "--status", "cancelled")
        self.assertEqual((cancelled["group"], cancelled["status"], cancelled["round"]), ("idle", "已取消", 2))

        again = self.run_native("job", "--status", "running", "--title", "")
        self.assertEqual((again["round"], again["title"]), (3, "Second"))
        self.assertEqual(first["round"], 1)

    def test_stale_running_row_needs_attention_but_is_not_finished(self):
        with mock.patch.object(state, "utc_now", return_value="2000-01-01T00:00:00Z"):
            row = self.run_native("job", "--status", "running", "--title", "stale")
        self.assertEqual(set(row), ROW_KEYS)
        self.assertEqual((row["group"], row["status"]), ("attention", "久未更新"))
        item, = board.json_board("sess-a", include_finished=True)["tasks"]
        self.assertFalse(item["finished"])
        self.assertEqual(native.prune_records(0, all_sessions=True), 0)
        self.run_native("job", "--status", "failed")
        item, = board.json_board("sess-a", include_finished=True)["tasks"]
        self.assertTrue(item["finished"])

    def test_session_filter_isolation_and_finished_visibility(self):
        self.run_native("a1", "--status", "running", "--title", "A active")
        self.run_native("a2", "--status", "running", "--title", "A done")
        self.run_native("a2", "--status", "completed")
        self.run_native("b1", "--status", "running", "--title", "B active", "--session", "sess-b")
        self.run_native("b2", "--status", "running", "--title", "B failed", "--session", "sess-b")
        self.run_native("b2", "--status", "failed", "--session", "sess-b")

        self.assertEqual({row["task_id"] for row in native.rows("sess-a")}, {"native:a1"})
        self.assertEqual({row["task_id"] for row in native.rows("sess-a", True)}, {"native:a1", "native:a2"})
        self.assertEqual({row["task_id"] for row in native.rows("sess-b")}, {"native:b1"})
        self.assertEqual({row["task_id"] for row in native.rows("sess-b", True)}, {"native:b1", "native:b2"})
        expected_all = {"native:a1", "native:a2", "native:b1", "native:b2"}
        self.assertEqual({row["task_id"] for row in native.rows(None)}, expected_all)
        self.assertEqual({row["task_id"] for row in native.rows(None, False)}, expected_all)
        self.assertEqual(native.rows("missing-session"), [])
        self.assertEqual(native.rows("missing-session", True), [])

        path = self.state_home / ".native" / "a2.json"
        before = path.read_bytes()
        self.run_native("a2", "--status", "running", "--session", "sess-b", expect="another main session")
        self.assertEqual(path.read_bytes(), before)
        done_ids = {row["task_id"] for row in native.rows("sess-a", include_finished=True)}
        self.assertEqual(done_ids, {"native:a1", "native:a2"})


class TestNativeHooks(NativeTestBase):
    def hook(self, name, task_id="job", session="sess-a", **extra):
        event = dict(hook_event_name=name, session_id=session, agent_id=task_id, **extra)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID=""), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(event))), redirect_stdout(io.StringIO()) as output:
            native.cmd_hook(argparse.Namespace())
        if name == "SubagentStop":
            self.assertEqual(json.loads(output.getvalue()), {})

    def test_start_registers_session_and_records_resolved_cwd(self):
        with mock.patch.object(native.terminal, "register") as register:
            self.hook("SubagentStart", session="sess-b", cwd=str(self.cwd / ".." / "other"))
            register.assert_called_once_with("sess-b", notify=False)
            self.assertEqual(native._read_record("job")["source_cwd"], str(self.other_cwd.resolve()))
            self.hook("SubagentStop", session="sess-b")
            register.assert_called_once_with("sess-b", notify=False)

    def test_invalid_cwd_is_ignored_without_losing_the_record(self):
        file = self.cwd / "file"
        file.touch()
        loop = self.cwd / "loop"
        loop.symlink_to(loop)
        invalid = (None, 42, "", "bad\x00path", str(file), str(self.cwd / "missing"), str(loop))
        with self._chdir(self.cwd), redirect_stderr(io.StringIO()) as errors:
            for index, raw in enumerate(invalid):
                with self.subTest(cwd=raw):
                    task_id = f"job-{index}"
                    self.hook("SubagentStart", task_id, cwd=raw)
                    self.assertEqual(native._read_record(task_id)["source_cwd"], str(self.cwd.resolve()))
        self.assertEqual(errors.getvalue(), "")

    def test_hook_title_uses_first_nonempty_line_in_priority_order(self):
        fields = {"title": "  \n First\t  line \nignored", "description": "Second",
                  "task": " \n  Check   " + "文" * 80 + "\nignored", "prompt": "private prompt"}
        for key, expected in (("title", "First line"), ("description", "Second"),
                              ("task", "Check " + "文" * 74)):
            with self.subTest(key=key):
                self.hook("SubagentStart", key, **fields)
                self.assertEqual(native._read_record(key)["title"], expected)
                fields[key] = " \n\t"
        self.hook("SubagentStart", "job-12345678", agent_type="Worker", title=42, description=" \n", task=[],
                  prompt="private prompt")
        self.assertEqual(native._read_record("job-12345678")["title"], "Worker · 12345678")

    def test_stop_before_start_and_repeated_start_cannot_reopen(self):
        for first in ("SubagentStop", "SubagentStart"):
            with self.subTest(first=first):
                if first == "SubagentStart":
                    self.hook(first, first, agent_type="Worker")
                self.hook("SubagentStop", first)
                closed = native._read_record(first)
                self.assertTrue(closed["hook_closed"])
                self.assertEqual(closed["status"], "completed")
                self.hook("SubagentStart", first, agent_type="Worker")
                enriched = native._read_record(first)
                self.assertEqual(enriched["agent"], "Worker")
                self.assertEqual(enriched["title"], f"Worker · {first[-8:]}")
                self.assertTrue(enriched["hook_closed"])
                self.assertEqual((enriched["status"], enriched["round"]), ("completed", 1))
                self.hook("SubagentStart", first)
                self.hook("SubagentStart", first, agent_type="Worker")
                self.hook("SubagentStop", first)
                self.assertEqual(native._read_record(first), enriched)
                reopened = self.run_native(first, "--status", "running")
                self.assertEqual((reopened["round"], reopened["status"]), (2, "运行中"))
                self.assertNotIn("hook_closed", native._read_record(first))

    def test_bad_input_and_invalid_ids_do_not_write(self):
        for raw in ("", "{", "null", "[]", '"text"', "0"):
            with self.subTest(raw=raw), mock.patch("sys.stdin", io.StringIO(raw)):
                native.cmd_hook(argparse.Namespace())
        for task_id in (None, 42, "bad..id", "..", "bad\n", "a" * 65):
            for name in ("SubagentStart", "SubagentStop"):
                self.hook(name, task_id)
        self.hook("SubagentStop", session="invalid id")
        self.assertFalse((self.state_home / ".native").exists())
        session = "t:" + "s" * 126
        self.hook("SubagentStart", session=session)
        record = native._read_record("job")
        self.assertEqual(record["main_session_id"], session)
        self.hook("SubagentStop", session="foreign")
        self.assertEqual(native._read_record("job"), record)
        self.hook("SubagentStop", session=session)
        self.assertTrue(native._read_record("job")["hook_closed"])

    def test_busy_hook_is_advisory_and_stop_still_replies(self):
        with mock.patch.object(state, "acquire_lock", side_effect=state.LockContentionError("busy")) as lock:
            self.hook("SubagentStop")
            self.assertEqual(lock.call_args.kwargs["wait_sec"], 1.0)
        self.assertIsNone(native._read_record("job"))
        self.run_native("job", "--status", "running", "--title", "Specific title")
        self.hook("SubagentStop")
        self.hook("SubagentStart", agent_type="Worker")
        record = native._read_record("job")
        self.assertEqual((record["title"], record["agent"], record["status"]), ("Specific title", "Worker", "completed"))

    def test_zero_day_prune_keeps_recent_stop_marker(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for age in (0, 59, 60):
            stamp = (now - timedelta(seconds=age)).strftime(progress.TIME_FORMAT)
            with mock.patch.object(state, "utc_now", return_value=stamp):
                self.hook("SubagentStop", f"job-{age}")
        with mock.patch.object(native, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            self.assertEqual(native.prune_records(0, "sess-a"), 1)
        self.assertIsNone(native._read_record("job-60"))
        for age in (0, 59):
            self.assertTrue(native._read_record(f"job-{age}")["hook_closed"])


class TestNativeIsolation(NativeTestBase):
    def test_prune_records_checks_owner_age_lock_and_filenames(self):
        with mock.patch.object(state, "utc_now", return_value="2000-01-01T00:00:00Z"):
            for task, session in (("ours", "sess-a"), ("other", "sess-b"), ("busy", "sess-a")):
                self.run_native(task, "--status", "running", "--title", task, "--session", session)
                self.run_native(task, "--status", "cancelled", "--session", session)
        self.run_native("new", "--status", "running", "--title", "recent")
        self.run_native("new", "--status", "completed")
        folder = self.state_home / ".native"
        for bad in ("bad..id", "bad\n"):
            (folder / f"{bad}.json").write_text(json.dumps(dict(native._read_record("ours"), task_id=bad)))
        (folder / "broken.json").write_text("{")
        (folder / "link.json").symlink_to(folder / "ours.json")
        locks = self.state_home / ".locks"
        with state.acquire_lock(locks / "native-busy.lock", "holder"):
            self.assertEqual(native.prune_records(1), 0)
            self.assertEqual(native.prune_records(1, "sess-a", dry_run=True), 1)
            self.assertIsNotNone(native._read_record("ours"))
            self.assertTrue((locks / "native-ours.lock").is_file())
            self.assertEqual(native.prune_records(1, "sess-a"), 1)
            self.assertFalse((locks / "native-ours.lock").exists())
            self.assertIsNotNone(native._read_record("other"))
            self.assertTrue((locks / "native-other.lock").is_file())
            self.assertEqual(native.prune_records(1, all_sessions=True), 1)
        self.assertEqual({p.name for p in folder.iterdir()},
                         {"busy.json", "new.json", "bad..id.json", "bad\n.json", "broken.json", "link.json"})
        self.assertFalse((locks / "native-other.lock").exists())
        self.assertTrue((locks / "native-busy.lock").is_file())
        self.assertFalse(any(locks.glob("native-bad*")))

    def test_corrupt_symlink_and_unexpected_files_are_ignored(self):
        self.run_native("good", "--status", "running", "--title", "Good")
        folder = self.state_home / ".native"
        (folder / "broken.json").write_text("{", encoding="utf-8")
        (folder / "invalid.json").write_text(json.dumps({"version": 99, "task_id": "invalid"}), encoding="utf-8")
        (folder / "directory.json").mkdir()
        (folder / "ignored.txt").write_text("not a record", encoding="utf-8")
        outside = self.tmp_path / "outside.json"
        outside.write_text(json.dumps({
            "version": 1, "task_id": "linked", "main_session_id": "sess-a",
            "source_cwd": str(self.cwd), "title": "Linked", "agent": "",
            "round": 1, "status": "running",
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
        }), encoding="utf-8")
        (folder / "linked.json").symlink_to(outside)
        before = outside.read_bytes()

        self.run_native("broken", "--status", "running", "--title", "x", expect="Cannot load native record")
        self.run_native("invalid", "--status", "running", "--title", "x", expect="Cannot load native record")
        self.run_native("linked", "--status", "running", "--title", "x", expect="symlink")
        self.assertEqual(outside.read_bytes(), before)
        self.assertEqual((folder / "broken.json").read_text(encoding="utf-8"), "{")

        rows = native.rows("sess-a")
        self.assertEqual([row["task_id"] for row in rows], ["native:good"])
        self.assertEqual([row["task_id"] for row in native.rows("sess-a", True)], ["native:good"])

    def test_symlink_state_locations_rejected(self):
        real = self.tmp_path / "real_native"
        real.mkdir()
        home = self.tmp_path / "home_with_native_symlink"
        home.mkdir()
        (home / ".native").symlink_to(real)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_HOME=str(home)):
            self.run_native("abc", "--status", "running", "--title", "x", expect="symlink")
            self.assertEqual(native.rows("sess-a"), [])
            self.assertEqual(native.prune_records(0, all_sessions=True), 0)
            self.assertEqual(list(real.iterdir()), [])

        real_home = self.tmp_path / "real_home"
        real_home.mkdir()
        link_home = self.tmp_path / "link_home"
        link_home.symlink_to(real_home)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_HOME=str(link_home)):
            self.run_native("abc", "--status", "running", "--title", "x", expect="symlink")
            self.assertEqual(native.rows("sess-a"), [])

    def test_lock_contention_and_real_task_audit_isolation(self):
        repo = self.tmp_path / "repo"
        repo.mkdir()
        self._run_init(repo, task_id="shared")
        task_state = self.state_home / "shared" / "state.json"
        before = task_state.read_bytes()

        lock_path = self.state_home / ".locks" / "native-shared.lock"
        with state.acquire_lock(lock_path, "test holder"):
            self.run_native("shared", "--status", "running", "--title", "native", expect="locked")
        self.assertFalse((self.state_home / ".native" / "shared.json").exists())

        record = self.run_native("shared", "--status", "running", "--title", "原生任务", cwd=repo)
        self.assertEqual(record["task_id"], "native:shared")
        self.assertEqual(task_state.read_bytes(), before)
        saved = list(lifecycle.saved_tasks(None, include_finished=True))
        self.assertEqual([entry.name for entry, _, _ in saved], ["shared"])
        self.assertEqual(saved[0][1]["title"], "Test Task")
        self.assertEqual(native.rows(None)[0]["title"], "原生任务")
