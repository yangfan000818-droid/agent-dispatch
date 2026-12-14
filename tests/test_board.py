from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
import re
import unicodedata
from unittest import mock

from support import DispatchTestBase
from dispatch_lib import board, cli, progress, state, workspace


class TestBoard(DispatchTestBase):
    def setUp(self):
        env = mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="", CODEX_SESSION_ID="")
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.repo = self.tmp_path / "project"
        self.repo.mkdir()
        self.parser = cli.build_parser()

    def query(self, *argv, width=300, height=24, tty=False):
        args = self.parser.parse_args(argv)
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.object(output, "isatty", return_value=tty), \
                mock.patch.dict(os.environ, TERM="xterm"), \
                mock.patch.object(board.shutil, "get_terminal_size", return_value=os.terminal_size((width, height))), \
                mock.patch.object(state, "acquire_lock", side_effect=AssertionError), \
                mock.patch.object(state, "save_state", side_effect=AssertionError), \
                mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(workspace, "run_git", side_effect=AssertionError):
            args.func(args)
        return output.getvalue()

    def running_task(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        task["rounds"] = [
            dict(round=1, role="verify", status="completed", outcome="FAIL", observation={}),
            dict(round=2, role="review", status="completed", outcome="REQUEST_CHANGES", observation={}),
            dict(task_id="t1", round=3, role="rework", agent="agy", started_at="2000-01-01T00:00:00Z",
                 status="running", outcome=None, observation={}),
        ]
        state.save_state(task)
        return task

    def test_saved_rows_do_not_acquire_locks_or_scan(self):
        task = self.running_task()
        latest = task["rounds"][-1]
        with mock.patch.object(state, "utc_now", return_value=latest["started_at"]):
            progress.write(latest, "agent_running", 30)
        self._run_init(self.repo, task_id="idle")
        legacy = self.state_home / "legacy"
        legacy.mkdir()
        (legacy / "state.json").write_text('{"title":"Old task","source_cwd":"/tmp/old-project"}')
        bad = self.state_home / "broken"
        bad.mkdir()
        (bad / "state.json").write_text("{")
        invalid = self.state_home / "a..b"
        invalid.mkdir()
        (invalid / "state.json").write_text(json.dumps(dict(task, task_id=invalid.name)))
        with state.task_lock("t1"), state.cwd_lock(self.repo):
            summary = self.query("board")
            text = self.query("board", "--details")
        self.assertIn("久无心跳", summary)
        self.assertIn("旧版", summary)
        self.assertIn("old-project", summary)
        self.assertNotIn("a..b", summary)
        for field in ("not_checked", "dispatch resume TASK_ID", "dispatch status TASK_ID --refresh",
                      "legacy", "Old task", "[legacy v1 - unsupported]", "idle", "Test Task", str(self.repo.resolve())):
            self.assertIn(field, text)
        row, = [line for line in text.splitlines() if line.startswith("t1 | ")]
        for field in ("R3 rework", "agy", "running", "agent_running", "no recent heartbeat",
                      "verify=FAIL", "review=REQUEST_CHANGES", "monitor"):
            self.assertIn(field, row)
        self.assertNotIn("broken", text)
        self.assertNotIn("a..b", text)
        self.assertEqual(state.load_state("t1"), task)

    def test_list_keeps_json_and_source_while_board_shows_workspace(self):
        task = self.running_task()
        task.update(use_worktree=True, cwd="/worktree/sub", worktree=dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False))
        state.save_state(task)
        self._run_init(self.repo, task_id="idle")
        with mock.patch.object(progress, "read", side_effect=AssertionError):
            item, = json.loads(self.query("list", "--active-worktrees"))
        self.assertEqual(item, dict(task_id="t1", state_version=2, title="Test Task", kind="code",
                                   cwd=task["source_cwd"], use_worktree=True, worktree_active=True,
                                   worktree_applied=False, apply_state="pending", worktree_path="/worktree",
                                   updated_at=task["updated_at"], worker_rounds=1, verify_rounds=1,
                                   review_rounds=1, latest_verdict="REQUEST_CHANGES", latest_verify_status="FAIL"))
        self.assertIn("/worktree/sub", self.query("board", "--details"))

    def test_watch_reloads_progress_and_exits_on_interrupt(self):
        task = self.running_task()
        record = task["rounds"][-1]
        for tty in (False, True):
            progress.write(record, "preparing", 0)

            def tick(seconds):
                self.assertEqual(seconds, 2)
                if sleep.call_count == 2:
                    raise KeyboardInterrupt
                progress.write(record, "agent_running", 0)

            with mock.patch.object(board.time, "sleep", side_effect=tick) as sleep:
                text = self.query("board", "--watch", "--details", tty=tty)
            self.assertLess(text.index("preparing"), text.index("agent_running"))
            self.assertEqual(text.count("periodic heartbeat disabled"), 2)
            self.assertEqual("\x1b[" in text, tty)

    def test_watch_keeps_newest_tasks_visible(self):
        for index in range(6):
            self._run_init(self.repo, task_id=f"task-{index}")
            task = state.load_state(f"task-{index}")
            task["title"] = f"测试任务 {index}"
            state.save_state(task)
        with mock.patch.object(board.time, "sleep", side_effect=KeyboardInterrupt):
            text = self.query("board", "--watch", height=6, tty=True)
        self.assertIn("测试任务 5", text)
        self.assertIn("测试任务 4", text)
        self.assertIn("另有 4 项", text)
        self.assertNotIn("测试任务 0", text)
        self.assertIn("测试任务 0", self.query("board", height=6, tty=True))

    def test_rework_supersedes_prior_findings_in_overview(self):
        task = self.running_task()
        task["rounds"][-1].update(status="completed", outcome="FAIL")
        state.save_state(task)
        self.assertIn("执行失败", self.query("board"))
        task["rounds"][-1].update(outcome=None)
        state.save_state(task)
        self.assertIn("已返工", self.query("board"))
        task["rounds"].append(dict(round=4, role="verify", status="completed", outcome="PASS", observation={}))
        state.save_state(task)
        text = self.query("board")
        self.assertIn("验证通过", text)
        self.assertIn("需关注 0", text)
        self.assertNotIn("需修改", text)
        self.assertIn("review=REQUEST_CHANGES", self.query("board", "--details"))

    def test_empty_and_narrow_board(self):
        self.assertIn("暂无任务", self.query("board"))
        task = self.running_task()
        task["title"] = "中文任务" * 10 + "\n\x1b[2J"
        state.save_state(task)
        for width in (36, 60, 80, 120):
            with self.subTest(width=width), mock.patch.dict(os.environ, NO_COLOR="1"):
                text = self.query("board", width=width, tty=True)
                self.assertNotIn("\x1b", text)
                self.assertEqual(sum("中文任务" in line for line in text.splitlines()), 1)
                for line in text.splitlines():
                    self.assertLessEqual(sum(2 if unicodedata.east_asian_width(char) in "WF" else 1
                                             for char in line), width)

    def test_overview_prioritizes_running_and_review_problems(self):
        task = self.running_task()
        task["title"] = "修正排版"
        state.save_state(task)
        progress.write(task["rounds"][-1], "agent_running", 0)
        for task_id, title, verdict in (("blocked", "模型部署", "BLOCKED"),
                                        ("changes", "修改说明", "REQUEST_CHANGES"),
                                        ("passed", "验收文档", "PASS")):
            self._run_init(self.repo, task_id=task_id)
            saved = state.load_state(task_id)
            saved.update(title=title, rounds=[dict(round=1, role="review", agent="claude", status="completed",
                                                  outcome=verdict, observation={})])
            state.save_state(saved)
        text = self.query("board")
        self.assertNotIn("\x1b", text)
        self.assertNotIn(str(self.repo.resolve()), text)
        self.assertNotIn("REQUEST_CHANGES", text)
        self.assertIn("运行中 1", text)
        self.assertIn("需关注 2", text)
        self.assertIn("--details", text)
        self.assertIn("心跳关闭", text)
        self.assertRegex(text, "返工中 +修正排版")
        for status, title in (("复核受阻", "模型部署"), ("需修改", "修改说明")):
            self.assertRegex(text, f"{status} +{title}")
            self.assertLess(text.index("修正排版"), text.index(title))
            self.assertLess(text.index(title), text.index("验收文档"))
        with mock.patch.dict(os.environ, NO_COLOR=""):
            colored = self.query("board", width=120, tty=True)
        self.assertIn("\x1b[", colored)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", colored), self.query("board", width=120))
