from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase
from dispatch_lib import cli, progress, state


class TestProgress(DispatchTestBase):
    def setUp(self):
        super().setUp()
        repo = self.tmp_path / "project"
        repo.mkdir()
        self._run_init(repo)
        self.path = state.task_dir_for("t1") / "progress.json"
        self.task = state.load_state("t1")
        self.record = dict(task_id="t1", round=1, role="work", agent="codex", status="running",
                           outcome=None, observation={}, started_at="2026-12-14T08:00:00Z")
        self.task["rounds"].append(self.record)
        state.save_state(self.task)

    def test_atomic_private_replace_and_failure_isolation(self):
        record = dict(self.record, prompt="private", result_preview="private", session_id="private")
        progress.write(record, "preparing", 30)
        saved = progress.read(self.task)
        self.assertEqual(saved["pid"], os.getpid())
        self.assertNotIn("private", self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        before = set(self.path.parent.iterdir())
        with mock.patch.object(os, "replace", side_effect=OSError("full")):
            progress.write(self.record, "agent_running", 30)
        self.assertEqual(set(self.path.parent.iterdir()), before)
        self.assertEqual(progress.read(self.task), saved)
        with self.path.open() as old:
            progress.write(self.record, "finished", 30)
            self.assertEqual(json.load(old), saved)
        self.assertEqual(progress.read(self.task)["stage"], "finished")
        self.assertEqual(state.load_state("t1"), self.task)

    def test_symlink_and_unreadable_fallback(self):
        progress.write(self.record, "preparing", 30)
        target = self.tmp_path / "target"
        self.path.rename(target)
        original = target.read_bytes()
        self.path.symlink_to(target)
        self.assertIsNone(progress.read(self.task))
        progress.write(self.record, "finished", 30)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(target.read_bytes(), original)
        self.path.unlink()
        target.rename(self.path)
        with mock.patch.object(os, "open", side_effect=PermissionError):
            self.assertIsNone(progress.read(self.task))
            progress.write(self.record, "finished", 30)
        self.assertEqual(self.path.read_bytes(), original)

    def test_symlinked_task_or_state_directory(self):
        progress.write(self.record, "preparing", 30)
        original = self.path.read_bytes()
        for directory in (self.path.parent, self.state_home):
            with self.subTest(directory=directory):
                target = directory.with_suffix(".real")
                directory.rename(target)
                directory.symlink_to(target, target_is_directory=True)
                self.assertIsNone(progress.read(self.task))
                progress.write(self.record, "finished", 30)
                self.assertEqual(self.path.read_bytes(), original)
                directory.unlink()
                target.rename(directory)

    def test_unavailable_or_mismatched_progress(self):
        self.assertIsNone(progress.read(self.task))
        progress.write(self.record, "agent_running", 30)
        saved = progress.read(self.task)
        for data in (b"{", b"[]", b"{}", b"\xff", b" " * 9000 + self.path.read_bytes()):
            self.path.write_bytes(data)
            self.assertIsNone(progress.read(self.task))
        for key, value in (("version", 2), ("version", True), ("round", 2), ("task_id", "other"),
                           ("agent", "agy"), ("role", "review"), ("stage", "unknown"), ("pid", 0),
                           ("heartbeat_sec", -1), ("heartbeat_sec", float("nan")), ("started_at", "bad"),
                           ("last_heartbeat_at", "bad"), ("message", "x" * 1000)):
            with self.subTest(key=key, value=value):
                self.path.write_text(json.dumps({**saved, key: value}))
                self.assertIsNone(progress.read(self.task))
        self.assertEqual(state.load_state("t1"), self.task)

    def test_heartbeat_age_disabled_and_finished(self):
        now = datetime(2026, 12, 14, 8, 1, 1, tzinfo=timezone.utc)
        for interval, stage, expected in ((30.5, "agent_running", "61s ago"),
                                          (30, "agent_running", "no recent heartbeat"),
                                          (0, "agent_running", "disabled"), (30, "finished", "finished")):
            with self.subTest(interval=interval, stage=stage), mock.patch.object(
                    state, "utc_now", return_value=self.record["started_at"]):
                progress.write(self.record, stage, interval)
                text = progress.describe(progress.read(self.task), now)
                self.assertIn(expected, text)
                if expected != "no recent heartbeat":
                    self.assertNotIn("no recent heartbeat", text)

    def test_verify_progress_and_corrupt_resume_fallback(self):
        self.record.update(role="verify", agent=None)
        state.save_state(self.task)
        progress.write(self.record, "verifying", 0.5)
        self.assertEqual(progress.read(self.task)["heartbeat_sec"], 0.5)
        self.path.write_text("{")
        args = cli.build_parser().parse_args(["resume", "t1"])
        with redirect_stdout(io.StringIO()) as output:
            args.func(args)
        self.assertIn("Runtime progress: unavailable", output.getvalue())
        self.assertIn("R1 verify running", output.getvalue())
        self.assertEqual(self.path.read_text(), "{")

    def test_resume_reads_progress_under_shared_lock(self):
        progress.write(self.record, "agent_running", 0)
        read = progress.read

        def locked_read(task):
            with self.assertRaises(state.LockContentionError), state.task_lock("t1"):
                self.fail("exclusive lock overlapped progress read")
            return read(task)

        args = cli.build_parser().parse_args(["resume", "t1"])
        with redirect_stdout(io.StringIO()) as output, mock.patch.object(progress, "read", side_effect=locked_read):
            args.func(args)
        self.assertIn("agent_running", output.getvalue())
        self.assertIn("disabled", output.getvalue())
        self.assertIn("blocked", output.getvalue())
        self.assertEqual(state.load_state("t1"), self.task)
