from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
import re
import unicodedata
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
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
                mock.patch.object(workspace, "read_snapshot", side_effect=AssertionError), \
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
                                   main_session_id=None, finished=False,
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
        self.assertIn("review=REQUEST_CHANGES (prior R2)", self.query("board", "--details"))

    def test_saved_delivery_problems_survive_later_passes(self):
        task = self.running_task()
        first, second, worker = task["rounds"]
        first.update(policy={"readonly": True}, observation={"audit_complete": True})
        second.update(observation={"audit_complete": True})
        worker.update(status="completed", observation={"audit_complete": True})
        task["rounds"].append(dict(round=4, role="review", status="completed", outcome="PASS",
                                   observation={"audit_complete": True}))
        for record in (first, second):
            record["observation"]["unexpected_edits"] = ["private-path"]
            state.save_state(task)
            text = self.query("board")
            self.assertIn("需关注 1", text)
            self.assertIn("只读改动", text)
            details = self.query("board", "--details")
            self.assertIn(f"R{record['round']} {record['role']} unexpected_edits", details)
            self.assertNotIn("private-path", details)
            record["observation"]["unexpected_edits"] = []
        for status, complete in (("interrupted", True), ("completed", False)):
            first["status"] = status
            first["observation"]["audit_complete"] = complete
            state.save_state(task)
            self.assertIn("审计不全", self.query("board"))
            self.assertIn("R1 verify audit_incomplete", self.query("board", "--details"))

    def test_apply_state_needs_attention_even_without_rounds(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        task.update(use_worktree=True, worktree=dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False))
        for phase in ("applying", "uncertain"):
            task["worktree"]["apply_state"] = phase
            state.save_state(task)
            text = self.query("board")
            self.assertIn("需关注 1", text)
            self.assertIn("回灌待查", text)
            self.assertIn(f"apply_state={phase}", self.query("board", "--details"))
            row, = self.json_query("--all")["tasks"]
            self.assertEqual(row["attention_reason"], f"apply_state={phase}")
        task["rounds"].append(dict(round=1, role="verify", status="completed", outcome="FAIL",
                                   observation={"audit_complete": True}))
        state.save_state(task)
        self.assertIn("回灌待查", self.query("board"))
        task["worktree"]["apply_state"] = "pending"
        state.save_state(task)
        self.assertIn("验证失败", self.query("board"))

    def test_only_current_checks_report_evidence_warnings(self):
        self._run_init(self.repo)
        task = state.load_state("t1")

        def append(role, *warnings, complete=True):
            task["rounds"].append(dict(round=len(task["rounds"]) + 1, role=role, status="completed",
                                       outcome="PASS", observation={"audit_complete": True},
                                       warnings=list(warnings), output_complete=complete))
            state.save_state(task)

        append("verify", "zero_tests: verify command 1 reported zero tests")
        append("review", "permission_denials: 1")
        self.assertIn("零项测试", self.query("board"))
        self.assertIn("R1 zero_tests", self.query("board", "--details"))
        append("verify", complete=False)
        self.assertIn("证据不足", self.query("board"))
        self.assertIn("R3 output_complete=false", self.query("board", "--details"))
        append("verify")
        self.assertIn("需关注 0", self.query("board"))
        for warning, status in (
            ("verify R4 freshness: unknown", "证据不足"),
            ("verify R4 freshness: stale", "证据过期"),
            ("verdict_advisory: verdict=PASS with 1 UNVERIFIED dod_checks item(s)", "证据不足"),
            ("review_evidence_missing: empty dod_checks", "证据不足"),
            ("verdict_inconsistency: verdict=PASS despite 1 FAIL dod_checks item(s)", "复核矛盾"),
        ):
            append("review", warning)
            text = self.query("board")
            self.assertIn("需关注 1", text)
            self.assertIn(status, text)
            self.assertIn(status, self.query("board", "--details"))
        append("review", "verdict_advisory: verdict=PASS with 1 medium finding(s)")
        self.assertIn("复核通过", self.query("board"))
        append("review", "verify R4 freshness: stale")
        append("verify")
        self.assertIn("验证通过", self.query("board"))
        append("review", "review_evidence_missing: empty summary")
        append("rework")
        self.assertIn("已返工", self.query("board"))
        self.assertNotIn("证据不足", self.query("board", "--details"))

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

    def json_query(self, *argv, width=300, height=24, tty=False):
        return json.loads(self.query("board", "--json", *argv, width=width, height=height, tty=tty))

    def limited_worker(self, number=1):
        return dict(round=number, role="work" if number == 1 else "rework", agent="claude",
                    status="completed", outcome=None, exit_code=0, policy={"readonly": False},
                    warnings=["permission_denials: 1", "File limit exceeded (2000)"],
                    observation=dict(audit_complete=False, coverage="partial", hash_skipped=False,
                                     pre_snapshot="pre.json", post_snapshot="post.json",
                                     touched_files=[], unexpected_edits=[], out_of_scope_files=[]))

    def test_business_check_only_adds_metadata_to_failed_task(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        record = self.limited_worker()
        record.update(status="failed", outcome="ERROR", exit_code=1)
        task.update(rounds=[record], main_session_id="s", session_finished_round=1, updated_at="2099-01-01T00:00:00Z",
                    session_finished_plan=[dict(title="实测", status="completed")])
        state.save_state(task, touch_updated_at=False)
        flags = ("--session", "s", "--include-finished")
        before, = self.json_query(*flags)["tasks"]
        overview = self.query("board", *flags)
        for result in ("confirmed", "failed"):
            args = self.parser.parse_args(["note", "t1", "--session", "s", "--subject", "internal.h5",
                                           "--source", "main_session", "--result", result,
                                           "--summary", "internal-summary", "--evidence", "internal-proof",
                                           "--ref", "ref=internal", "--idempotency-key", "internal-" + result])
            with redirect_stdout(io.StringIO()):
                args.func(args)
            row, = self.json_query(*flags)["tasks"]
            summary = row.pop("manual_note")
            self.assertEqual(set(summary), {"status", "currency", "anchor_round", "source", "active_count",
                                            "total_count", "counts", "observed_at", "created_at"})
            self.assertEqual(row, before)
            self.assertEqual(self.query("board", *flags), overview)
            for scope in ((), ("--all",), flags):
                details = self.query("board", "--details", *scope)
                self.assertIn("业务核验=", details)
                self.assertNotIn("internal", details + self.query("board", "--json", *scope))
        self.assertEqual(summary["status"], "conflicting")
        self.assertEqual(summary["counts"], {"confirmed": 1, "failed": 1})

    def test_finished_plan_and_retries_are_independent_of_acceptance(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        plan = [dict(title="检查", status="completed")]
        task.update(main_session_id="s", session_finished_plan=plan)

        def finished_row():
            task["session_finished_round"] = len(task["rounds"])
            state.save_state(task)
            row, = self.json_query("--session", "s", "--include-finished")["tasks"]
            self.assertEqual(row["plan"], plan)
            return row

        row = finished_row()
        self.assertEqual((row["group"], row["status"]), ("idle", "已结束"))
        self.assertNotIn("round_steps", row)
        first = self.limited_worker()
        task["rounds"].append(first)
        row = finished_row()
        self.assertEqual((row["group"], row["status"]), ("idle", "已执行"))
        self.assertEqual(row["audit"], dict(level="limited", reasons=["file_limit_exceeded"],
                                            affected_rounds=[1], file_limit=2000))
        self.assertEqual(row["round_steps"][0]["status"], "completed")
        self.assertNotIn("attention_reason", row)
        self.assertIn("文件审计受限", self.query("board", "--details", "--include-finished"))
        self.assertFalse(state.load_state("t1")["rounds"][0]["observation"]["audit_complete"])

        retry = self.limited_worker(2)
        retry.update(status="failed", outcome="ERROR", diagnosis={"kind": "upstream_429"}, exit_code=1)
        task["rounds"].append(retry)
        task["finalizations"] = [dict(round=2, decision="accepted", evidence=["manual"],
                                      observation_sha256="a" * 64, unverified=[])]
        row = finished_row()
        self.assertEqual((row["status"], row["attention_round"], row["attention_reason"]),
                         ("执行失败", 2, "upstream_429"))
        task["rounds"].append(self.limited_worker(3))
        row = finished_row()
        self.assertEqual((row["status"], row["audit"]["affected_rounds"]), ("已执行", [1, 2, 3]))
        self.assertEqual(row["execution"], dict(worker_rounds=3, failed_rounds=[2], exit_code=0))
        self.assertEqual(row["round_steps"][1]["diagnosis_kind"], "upstream_429")
        self.assertTrue(row["round_steps"][1]["superseded"])
        self.assertEqual(row["round_steps"][2]["status"], "completed")
        self.assertEqual(row["rework"]["count"], 2)
        self.assertNotIn("attention_reason", row)

        task["finalizations"][0]["round"] = 3
        row = finished_row()
        self.assertEqual((row["group"], row["status"]), ("passed", "终审通过"))
        task["rounds"].append(dict(round=4, role="verify", status="completed", outcome="PASS",
                                   observation={"audit_complete": True}))
        row = finished_row()
        self.assertEqual((row["group"], row["status"]), ("passed", "验证通过"))

    def test_limited_audit_requires_only_confirmed_resource_reasons(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        for reason, coverage, skipped, expected in (
            ("large_file_hash_skipped", "full", True, "limited"),
            ("hash_budget_exceeded", "partial", True, "limited"),
            ("read_failed", "partial", True, "incomplete"),
            ("unrecognized", "partial", False, "incomplete"),
        ):
            record = self.limited_worker()
            record["warnings"] = []
            record["observation"].update(coverage=coverage, hash_skipped=skipped, audit_reasons=[reason])
            task["rounds"] = [record]
            state.save_state(task)
            row, = self.json_query("--all")["tasks"]
            self.assertEqual(row["audit"]["level"], expected, reason)

        for role, readonly, change, warning in (
            ("work", False, {"hash_skipped": True}, "Some content hashes unavailable; metadata alone"),
            ("work", False, {"post_snapshot": None}, ""),
            ("work", False, {"touched_files": None}, ""),
            ("work", False, {"hash_skipped": None}, ""),
            ("work", False, {"audit_reasons": ["file_limit_exceeded", "read_failed"]}, ""),
            ("work", False, {}, "Cannot scan hidden: Permission denied"),
            ("work", False, {}, "post_snapshot_failed: hidden"),
            ("work", False, {}, "git HEAD changed during round"),
            ("work", False, {}, "unrecognized warning"),
            ("work", True, {}, ""),
            ("review", False, {}, ""),
            ("verify", True, {}, ""),
        ):
            record = self.limited_worker()
            record.update(role=role, policy={"readonly": readonly})
            record["observation"].update(change)
            if warning:
                record["warnings"].append(warning)
            task["rounds"] = [record]
            state.save_state(task)
            row, = self.json_query("--all")["tasks"]
            self.assertEqual((row["audit"]["level"], row["status"], row["attention_round"]),
                             ("incomplete", "审计不全", 1), (role, change, warning))
            self.assertNotIn("hidden", json.dumps(row))

        for settings in (dict(baseline=dict(task["baseline"], is_git=True)),
                         dict(git_isolated=dict(root=str(self.repo), dev=1, ino=1))):
            state.save_state(dict(task, rounds=[self.limited_worker()], **settings))
            row, = self.json_query("--all")["tasks"]
            self.assertEqual(row["audit"]["level"], "incomplete")

    def test_protocol_advisories_do_not_change_resource_only_audit(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        worker = self.limited_worker()
        worker.update(agent="codex", warnings=[
            "Codex emitted an intermediate error event", "Codex -o message exceeds size limit",
            "Cannot read Codex -o message", "File limit exceeded (2000)",
        ])
        retry = self.limited_worker(2)
        retry["warnings"].append("rework_resume_fallback: previous session missing; starting fresh")
        retry["observation"].update(hash_skipped=True, audit_reasons=["large_file_hash_skipped"])
        task["rounds"] = [worker, retry]
        state.save_state(task)
        row, = self.json_query("--all")["tasks"]
        self.assertEqual((row["status"], row["audit"]["level"]), ("已返工", "limited"))
        self.assertEqual(row["audit"]["reasons"], ["file_limit_exceeded", "large_file_hash_skipped"])

        worker["warnings"].append("Cannot inspect file: Permission denied")
        state.save_state(task)
        row, = self.json_query("--all")["tasks"]
        self.assertEqual((row["status"], row["attention_round"]), ("审计不全", 1))
        self.assertIn("scan_failed", row["audit"]["reasons"])

    def test_risk_and_running_are_independent_and_keep_the_blocking_round(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        task["main_session_id"] = "s"
        task["rounds"] = [
            self.limited_worker(),
            dict(round=2, role="verify", status="completed", outcome="PASS",
                 observation={"audit_complete": True, "unexpected_edits": ["private"]}),
            dict(round=3, role="rework", status="running", outcome=None, observation={"audit_complete": False}),
        ]
        state.save_state(task)
        row, = self.json_query("--session", "s", "--include-finished")["tasks"]
        self.assertEqual((row["status"], row["attention_reason"], row["attention_round"]),
                         ("只读改动", "R2 verify unexpected_edits", 2))
        self.assertTrue(row["is_running"])
        self.assertTrue(row["high_risk"])
        self.assertEqual((row["audit"]["level"], row["audit"]["affected_rounds"]), ("blocked", [1, 2]))
        self.assertEqual(row["plan"][-1]["status"], "in_progress")
        self.assertNotIn("issue", row["plan"][-1])
        self.assertIn("运行中 1    需关注 1", self.query("board"))

    def test_failed_claude_uses_saved_denials_without_tool_inputs_or_logs(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        record = self.limited_worker()
        denials = [dict(tool_name="Bash", tool_use_id=str(i), tool_input="private command") for i in range(18)]
        for denial in denials[:4]:
            denial["auto_mode_unchecked"] = "no_verdict"
        record.update(status="failed", outcome="ERROR", error_kind="process", exit_code=1,
                      permission_denials=denials, diagnosis={"kind": "process_failure", "advice": "private"})
        task.update(main_session_id="s", rounds=[record], session_finished_round=1,
                    session_finished_plan=[dict(title="实测", status="completed")])
        state.save_state(task)
        with mock.patch.object(board.diagnostics, "summarize_round_log", side_effect=AssertionError), \
                mock.patch.object(board.diagnostics, "diagnose_failure", side_effect=AssertionError):
            row, = self.json_query("--session", "s", "--include-finished")["tasks"]
        self.assertEqual((row["status"], row["attention_reason"]), ("执行失败", "auto_mode_unchecked"))
        self.assertEqual(row["execution"]["diagnosis"],
                         dict(kind="auto_mode_unchecked", blocked_tool_count=4, blocked_tools={"Bash": 4}))
        self.assertEqual(row["audit"]["level"], "limited")
        self.assertEqual(row["round_steps"][0]["exit_code"], 1)
        self.assertNotIn("private command", json.dumps(row))
        self.assertNotIn("advice", json.dumps(row))
        self.assertNotIn("permission_denials", json.dumps(row))

    def test_json_board_filters_sessions_in_same_directory(self):
        for task_id, session, stamp in (
            ("alpha", "session-a", "2026-01-01T00:00:01Z"),
            ("beta", "session-b", "2026-01-01T00:00:02Z"),
            ("unassigned", None, "2026-01-01T00:00:03Z"),
        ):
            with mock.patch.object(state, "utc_now", return_value=stamp):
                self._run_init(self.repo, task_id=task_id)
                if session is not None:
                    task = state.load_state(task_id)
                    task["main_session_id"] = session
                    state.save_state(task)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="session-a"):
            default = self.json_query()
            current = self.json_query("--current-session")
            explicit = self.json_query("--session", "session-b")
            every = self.json_query("--all")
        self.assertEqual(default["session_id"], "session-a")
        self.assertEqual(current, default)
        self.assertEqual([item["task_id"] for item in default["tasks"]], ["alpha"])
        self.assertEqual(explicit["session_id"], "session-b")
        self.assertEqual([item["task_id"] for item in explicit["tasks"]], ["beta"])
        self.assertIsNone(every["session_id"])
        self.assertEqual([item["task_id"] for item in every["tasks"]], ["unassigned", "beta", "alpha"])
        alpha = default["tasks"][0]
        self.assertEqual(alpha["main_session_id"], "session-a")
        self.assertEqual(alpha["source_cwd"], str(self.repo.resolve()))
        self.assertEqual(alpha["project"], "project")
        self.assertEqual(alpha["round"], 0)
        self.assertEqual(set(alpha), {
            "task_id", "main_session_id", "source_cwd", "updated_at", "round",
            "title", "project", "group", "status", "step", "verify", "review", "finalization", "age",
        })
        self.assertIsNone(every["tasks"][0]["main_session_id"])

    def test_json_board_finished_tasks_and_empty(self):
        self.assertEqual(board.json_board(None), {"session_id": None, "tasks": []})
        self.assertEqual(self.json_query("--session", "missing"), {"session_id": "missing", "tasks": []})
        for task_id, stamp in (("active", "2026-01-01T00:00:01Z"), ("done", "2026-01-01T00:00:02Z")):
            with mock.patch.object(state, "utc_now", return_value=stamp):
                self._run_init(self.repo, task_id=task_id)
                task = state.load_state(task_id)
                task["main_session_id"] = "session-a"
                if task_id == "done":
                    task["rounds"] = [dict(round=1, role="verify", status="completed", outcome="PASS",
                                           observation={})]
                    task["session_finished_round"] = 1
                state.save_state(task)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="session-a"):
            active = self.json_query()
            finished = self.json_query("--include-finished")
        self.assertEqual([item["task_id"] for item in active["tasks"]], ["active"])
        self.assertEqual([item["task_id"] for item in finished["tasks"]], ["done", "active"])
        done = finished["tasks"][0]
        self.assertEqual(done["round"], 1)
        self.assertEqual(done["status"], "验证通过")
        self.assertEqual(done["verify"], "通过")
        self.assertEqual(finished["session_id"], "session-a")

    def test_json_all_marks_finished_without_plans(self):
        for task_id in ("open", "done"):
            self._run_init(self.repo, task_id=task_id)
            task = state.load_state(task_id)
            task["main_session_id"] = "session-a"
            steps = [dict(title="Inspect", status="completed")]
            if task_id == "done":
                task.update(session_finished_round=0, session_finished_plan=steps)
            else:
                task["plan"] = steps
            state.save_state(task)
            board.native._update(task_id, "session-a", "running", task_id, "", cwd=self.repo)
        board.native._update("done", "session-a", "completed", "", "")

        rows = self.json_query("--all")["tasks"]
        self.assertEqual({row["task_id"]: row["finished"] for row in rows},
                         {"open": False, "done": True, "native:open": False, "native:done": True})
        for row in rows:
            self.assertNotIn("plan", row)
            self.assertNotIn("attention_reason", row)

    def test_json_attention_reason_prefers_diagnosis_and_handles_invalid_kinds(self):
        task = self.running_task()
        task["main_session_id"] = "session-a"
        latest = task["rounds"][-1]
        for status, diagnosis, error_kind, reason in (
            ("failed", {"kind": "rate_limit"}, "exit", "rate_limit"),
            ("timeout", ["invalid"], "deadline", "deadline"),
            ("interrupted", {"kind": 3}, "", "interrupted"),
            ("completed", {"kind": ""}, None, "ERROR"),
        ):
            with self.subTest(status=status):
                latest.update(status=status, outcome="ERROR", diagnosis=diagnosis, error_kind=error_kind)
                state.save_state(task)
                row, = self.json_query("--session", "session-a")["tasks"]
                self.assertEqual((row["group"], row["attention_reason"]), ("attention", reason))

    def test_json_attention_reason_tracks_current_evidence(self):
        self._run_init(self.repo)
        task = state.load_state("t1")
        for role, warnings, reason in (
            ("verify", ["zero_tests: verify command 1 reported zero tests"], "R1 verify zero_tests"),
            ("review", ["verdict_advisory: verdict=PASS with 1 UNVERIFIED dod_checks item(s)"], "R2 review UNVERIFIED"),
            ("rework", [], None),
        ):
            with self.subTest(role=role):
                task["rounds"].append(dict(round=len(task["rounds"]) + 1, role=role, status="completed",
                                           outcome="PASS", observation={}, warnings=warnings))
                state.save_state(task)
                row, = self.json_query("--all")["tasks"]
                if reason:
                    self.assertEqual(row["attention_reason"], reason)
                else:
                    self.assertNotIn("attention_reason", row)

    def test_json_board_ignores_terminal_width_and_legacy_fallback(self):
        task = self.running_task()
        narrow = self.query("board", "--json", width=16, tty=True)
        wide = self.query("board", "--json", width=300, tty=False)
        self.assertEqual(narrow, wide)
        self.assertNotIn("\x1b", narrow)
        item, = json.loads(narrow)["tasks"]
        self.assertEqual(item["task_id"], "t1")
        self.assertEqual(item["title"], task["title"])
        self.assertEqual(item["round"], 3)
        self.assertEqual(item["step"], "AGY / 返工")
        self.assertEqual(item["status"], "返工中")
        self.assertEqual(item["group"], "active")
        self.assertEqual(item["verify"], "-")
        self.assertEqual(item["review"], "-")
        self.assertIsNone(item["main_session_id"])
        self.assertEqual(item["source_cwd"], str(self.repo.resolve()))

    def test_json_board_legacy_falls_back_to_cwd(self):
        legacy = self.state_home / "legacy"
        legacy.mkdir()
        (legacy / "state.json").write_text(json.dumps({"title": "Old task", "cwd": "/tmp/only-cwd"}))
        old, = self.json_query()["tasks"]
        self.assertEqual(old["task_id"], "legacy")
        self.assertEqual(old["title"], "Old task")
        self.assertEqual(old["source_cwd"], "/tmp/only-cwd")
        self.assertEqual(old["updated_at"], "")
        self.assertEqual(old["round"], 0)
        self.assertEqual(old["status"], "旧版")
        self.assertEqual(old["group"], "idle")
        self.assertIsNone(old["main_session_id"])

    def test_json_board_rejects_watch_and_details(self):
        self.running_task()
        for argv in (("--json", "--watch"), ("--watch", "--json"),
                     ("--json", "--details"), ("--details", "--json")):
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(SystemExit, "mutually exclusive"):
                    self.query("board", *argv)

    def test_quiet_stall_requires_fresh_telemetry_and_preserves_legacy_status(self):
        record = self.running_task()["rounds"][-1]
        progress.write(record, "agent_running", 30)
        row, = self.json_query()["tasks"]
        self.assertEqual((row["group"], row["status"]), ("active", "返工中"))
        self.assertNotIn("attention_reason", row)
        self.assertNotEqual(row["age"], "暂无进度")

        progress.write(record, "agent_running", 30, stdout_bytes=0, idle_sec=60.9)
        row, = self.json_query()["tasks"]
        self.assertEqual((row["group"], row["status"], row["attention_reason"]),
                         ("attention", "较久无输出", "idle_60s"))
        self.assertIn("较久无输出", self.query("board"))

        with mock.patch.object(state, "utc_now", return_value=record["started_at"]):
            progress.write(record, "agent_running", 30, stdout_bytes=0, idle_sec=125)
        row, = self.json_query()["tasks"]
        self.assertEqual((row["group"], row["status"], row["attention_reason"]),
                         ("attention", "久无心跳", "heartbeat_stale"))

    def test_json_log_previews_recent_agent_activity_without_raw_events(self):
        self.running_task()
        log = self.state_home / "t1" / "rework-r3.stdout"
        events = [{"event": "step_update", "step_update": {"step_type": "agent_response",
                                                          "text_delta": f"step {i}"}} for i in range(9)]
        events.append({"event": "step_update", "step_update": {"tool_info": {"name": "Read"}}})
        log.write_text("\n".join(map(json.dumps, events)))
        with mock.patch.object(board.process, "read_tail_preview", side_effect=AssertionError):
            row, = self.json_query("--log", "t1")["tasks"]
        self.assertEqual(row["log"].splitlines(), [f"[text] step {i}" for i in range(2, 9)] + ["[tool] Read"])

    def test_log_preview_uses_original_tail_for_verify_and_plain_agent_logs(self):
        for role, name, text in (("verify", "verify-r1-c1.stdout", '{"type": "error", "message": "test failed"}'),
                                 ("work", "work-r1.stdout", "plain text\n\n" + "x" * 200)):
            with self.subTest(role=role):
                log = self.tmp_path / name
                log.write_text(text)
                with mock.patch.object(board.process, "read_tail_preview",
                                       wraps=board.process.read_tail_preview) as preview:
                    record = dict(round=1, role=role, agent=None if role == "verify" else "claude")
                    self.assertEqual(board._log_preview(self.tmp_path, record), state.redact_secrets(text))
                preview.assert_called_once_with(log, 1024)

    def test_json_log_requires_visible_task_and_skips_links(self):
        task = self.running_task()
        task["main_session_id"] = "one"
        state.save_state(task)
        directory = self.state_home / "t1"
        (directory / "rework-r3.stdout").write_text("current token=private-value")
        (directory / "rework-r3.stderr").symlink_to(directory / "state.json")
        self.assertNotIn("log", self.json_query("--session", "one")["tasks"][0])
        with mock.patch.object(board.process, "read_tail_preview", side_effect=AssertionError):
            self.assertEqual(self.json_query("--session", "other", "--log", "t1")["tasks"], [])
        preview = self.json_query("--session", "one", "--log", "t1")["tasks"][0]["log"]
        self.assertEqual(preview, "current token=[REDACTED]")

    def test_json_rework_omitted_without_rework_or_rejection(self):
        self._run_init(self.repo, task_id="plain")
        task = state.load_state("plain")
        task["main_session_id"] = "session-a"
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="verify", status="completed", outcome="PASS", observation={}),
        ]
        state.save_state(task)
        board.native._update("helper", "session-a", "running", "Helper", "", cwd=self.repo)
        legacy = self.state_home / "legacy"
        legacy.mkdir()
        (legacy / "state.json").write_text(json.dumps({"title": "Old task", "cwd": "/tmp/only-cwd"}))
        rows = {row["task_id"]: row for row in self.json_query("--all")["tasks"]}
        for key in ("plain", "native:helper", "legacy"):
            self.assertNotIn("rework", rows[key])

    def test_json_rework_tracks_all_phases_and_survives_plan_and_all(self):
        self._run_init(self.repo, task_id="rw")
        task = state.load_state("rw")
        task["main_session_id"] = "session-a"

        # verify FAIL -> requested
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="verify", status="completed", outcome="FAIL", observation={}),
        ]
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual(row["rework"], {
            "count": 0, "phase": "requested", "trigger_round": 2, "trigger_reason": "verify_fail",
        })

        # review REQUEST_CHANGES takes priority over verify FAIL
        task["rounds"].append(
            dict(round=3, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={}),
        )
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual(row["rework"], {
            "count": 0, "phase": "requested", "trigger_round": 3, "trigger_reason": "review_changes_requested",
        })

        # active healthy rework
        running = dict(task_id="rw", round=4, role="rework", agent="claude", started_at="2000-01-01T00:00:00Z",
                       status="running", outcome=None, resumed_from_round=1, observation={})
        task["rounds"].append(running)
        state.save_state(task)
        progress.write(running, "agent_running", 0)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual(row["rework"], {
            "count": 1, "phase": "active", "agent": "Claude", "round": 4,
            "resumed_from_round": 1, "trigger_round": 3, "trigger_reason": "review_changes_requested",
        })

        # active stalled rework keeps phase="active" while status becomes quiet stall
        progress.write(running, "agent_running", 30, stdout_bytes=0, idle_sec=75)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual((row["group"], row["status"], row["rework"]["phase"]),
                         ("attention", "较久无输出", "active"))

        # failed rework
        task["rounds"][-1].update(status="failed", outcome="ERROR")
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual((row["rework"]["count"], row["rework"]["phase"]), (1, "failed"))

        # awaiting_check with custom plan still preserves rework info even when status is rewritten
        task["rounds"][-1].update(status="completed", outcome=None)
        task["plan"] = [{"title": "实现修复", "status": "in_progress"}]
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual((row["group"], row["status"]), ("active", "进行中"))
        self.assertEqual(row["rework"]["phase"], "awaiting_check")
        self.assertEqual(row["plan"], [{"title": "实现修复", "status": "in_progress"}])

        # history during verify and after PASS, in both session and --all views
        task["rounds"].extend([
            dict(round=5, role="verify", status="completed", outcome="PASS", observation={}),
            dict(round=6, role="review", status="completed", outcome="PASS", observation={}),
        ])
        task["plan"] = [{"title": "实现修复", "status": "completed"}]
        state.save_state(task)
        for query in (("--session", "session-a"), ("--all",)):
            row, = self.json_query(*query)["tasks"]
            self.assertEqual(row["rework"]["phase"], "history")
            self.assertEqual(row["rework"]["count"], 1)

        # history preserved after finish
        task["session_finished_round"] = 6
        task["session_finished_plan"] = task.pop("plan")
        state.save_state(task)
        row, = self.json_query("--session", "session-a", "--include-finished")["tasks"]
        self.assertTrue(row["finished"])
        self.assertEqual(row["rework"]["phase"], "history")
        self.assertEqual(row["rework"]["count"], 1)

    def test_json_rework_delivery_blocker_precedence_and_terminal_unchanged(self):
        self._run_init(self.repo, task_id="blk")
        task = state.load_state("blk")
        task["main_session_id"] = "session-a"
        task["use_worktree"] = True
        task["worktree"] = dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False,
        )
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None,
                 observation={"audit_complete": True, "unexpected_edits": ["file.py"]}),
            dict(round=2, role="review", agent="opencode", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
        ]
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual(row["status"], "只读改动")
        self.assertNotIn("rework", row)

        # apply_state blocker takes precedence over REQUEST_CHANGES when count == 0
        task["rounds"][0]["observation"]["unexpected_edits"] = []
        task["rounds"][1]["outcome"] = "REQUEST_CHANGES"
        task["worktree"]["apply_state"] = "uncertain"
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual(row["status"], "回灌待查")
        self.assertNotIn("rework", row)

        # Once a rework round exists, history is still surfaced alongside the blocker
        task["rounds"].append(
            dict(round=3, role="rework", agent="claude", status="completed", outcome=None,
                 observation={"audit_complete": True}),
        )
        task["rounds"].append(
            dict(round=4, role="review", agent="opencode", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
        )
        state.save_state(task)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual((row["status"], row["rework"]["phase"], row["rework"]["count"]),
                         ("回灌待查", "history", 1))

        # Terminal overview keeps status/step unchanged without crashing or adding rework counts
        task["worktree"]["apply_state"] = "pending"
        state.save_state(task)
        text = self.query("board", width=120)
        self.assertIn("复核通过", text)
        self.assertIn("OpenCode / 复核", text)

    def test_json_rework_edge_cases_finalization_finished_and_malformed_state(self):
        # 0-round finalization changes_requested surfaces attention, attention_round, and rework
        self._run_init(self.repo, task_id="zero-fin")
        zf = state.load_state("zero-fin")
        zf["main_session_id"] = "session-a"
        zf["finalizations"] = [dict(round=0, decision="changes_requested", evidence=["gap"])]
        state.save_state(zf)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertEqual((row["group"], row["status"], row["attention_reason"], row["attention_round"]),
                         ("attention", "需修改", "finalization_changes_requested", 0))
        self.assertEqual(row["rework"], {
            "count": 0, "phase": "requested", "trigger_reason": "finalization_changes_requested",
        })

        # Post-rework finalization changes_requested beats awaiting_check
        self._run_init(self.repo, task_id="post-rw")
        pr = state.load_state("post-rw")
        pr["main_session_id"] = "session-a"
        pr["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={}),
            dict(round=3, role="rework", agent="claude", status="completed", outcome=None,
                 resumed_from_round="bad-value", observation={}),
        ]
        pr["finalizations"] = [dict(round=3, decision="changes_requested", evidence=["still missing"])]
        state.save_state(pr)
        row, = [r for r in self.json_query("--session", "session-a")["tasks"] if r["task_id"] == "post-rw"]
        self.assertEqual(row["rework"]["phase"], "requested")
        self.assertEqual((row["rework"]["trigger_round"], row["rework"]["trigger_reason"]),
                         (3, "finalization_changes_requested"))
        self.assertEqual(row["attention_round"], 3)
        self.assertNotIn("resumed_from_round", row["rework"])

        # Post-rework delivery blocker suppresses awaiting_check and keeps history
        pr["finalizations"] = "malformed-not-a-list"
        pr["rounds"][0]["observation"] = {"unexpected_edits": ["oops.py"]}
        state.save_state(pr)
        row, = [r for r in self.json_query("--session", "session-a")["tasks"] if r["task_id"] == "post-rw"]
        self.assertEqual((row["status"], row["rework"]["phase"], row["rework"]["count"]),
                         ("只读改动", "history", 1))

        # Finished task with R2 verify FAIL -> R3 rework -> R4 review REQUEST_CHANGES reports R4 & history
        self._run_init(self.repo, task_id="fin-rej")
        fr = state.load_state("fin-rej")
        fr["main_session_id"] = "session-a"
        fr["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="verify", status="completed", outcome="FAIL", observation={}),
            dict(round=3, role="rework", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=4, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={}),
        ]
        fr["session_finished_round"] = 4
        state.save_state(fr)
        row, = [r for r in self.json_query("--session", "session-a", "--include-finished")["tasks"]
                if r["task_id"] == "fin-rej"]
        self.assertTrue(row["finished"])
        self.assertEqual((row["attention_round"], row["attention_reason"]), (4, "review_changes_requested"))
        self.assertEqual(row["rework"]["phase"], "history")

        # Running round surfaces running_sec, running_stage, and per-step stalled flag without audit_incomplete
        self._run_init(self.repo, task_id="live")
        lv = state.load_state("live")
        lv["main_session_id"] = "session-a"
        running = dict(task_id="live", round=1, role="rework", agent="claude",
                       started_at="2000-01-01T00:00:00Z", status="running", outcome=None,
                       observation={"audit_complete": False})
        lv["rounds"] = [running]
        state.save_state(lv)
        progress.write(running, "agent_running", 30, stdout_bytes=0)
        healthy, = [r for r in self.json_query("--session", "session-a", "--include-finished")["tasks"]
                    if r["task_id"] == "live"]
        self.assertEqual(healthy["plan"][0]["status"], "in_progress")
        self.assertNotIn("issue", healthy["plan"][0])
        progress.write(running, "agent_running", 30, stdout_bytes=0, idle_sec=70)
        row, = [r for r in self.json_query("--session", "session-a", "--include-finished")["tasks"]
                if r["task_id"] == "live"]
        self.assertIsInstance(row["running_sec"], int)
        self.assertEqual(row["running_stage"], "agent_running")
        self.assertEqual(row["plan"][0]["stage"], "agent_running")
        self.assertTrue(row["plan"][0]["stalled"])
        self.assertNotIn("issue", row["plan"][0])

    def test_json_board_surfaces_worktree_active_only_when_uncleaned(self):
        self._run_init(self.repo, task_id="wt-open")
        wt = state.load_state("wt-open")
        wt["main_session_id"] = "session-a"
        wt["use_worktree"] = True
        wt["worktree"] = dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False,
        )
        state.save_state(wt)
        row, = self.json_query("--session", "session-a")["tasks"]
        self.assertIs(row["worktree_active"], True)

        wt["worktree"]["cleaned"] = True
        state.save_state(wt)
        cleaned, = self.json_query("--session", "session-a")["tasks"]
        self.assertNotIn("worktree_active", cleaned)
