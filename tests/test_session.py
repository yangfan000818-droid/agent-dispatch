from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _init_git_repo
else:
    from support import DispatchTestBase, _init_git_repo
from dispatch_lib import board, cli, progress, rounds, state, workspace


class TestMainSession(DispatchTestBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="thread-a",
                              CODEX_SESSION_ID="fallback")
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        self.parser = cli.build_parser()

    def command(self, *argv):
        args = self.parser.parse_args(argv)
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            args.func(args)
        return output.getvalue()

    def init(self, name, *flags):
        return self.init_in(self.repo, name, *flags)

    def init_in(self, cwd, name, *flags):
        return json.loads(self.command("init", "--cwd", str(cwd), "--task-id", name,
                                       "--title", name, "--spec", "test", *flags))

    def ids(self, *flags):
        return {row["task_id"] for row in json.loads(self.command("list", *flags))}

    def state_bytes(self, task_id):
        return (state.task_dir_for(task_id) / "state.json").read_bytes()

    def task_entries(self, task_id):
        return sorted(path.name for path in state.task_dir_for(task_id).iterdir())

    def test_same_directory_different_sessions_and_explicit_override(self):
        self.assertEqual(self.init("alpha")["main_session_id"], "thread-a")
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="thread-b"):
            self.init("beta")
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="manual"):
            self.init("gamma")
            self.init("delta", "--session", "thread-a")
            self.assertEqual(self.ids("--current-session"), {"gamma"})
        self.assertEqual(self.ids(), {"alpha", "beta", "gamma", "delta"})
        self.assertEqual(self.ids("--current-session"), {"alpha", "delta"})
        self.assertEqual(self.ids("--session", "thread-b"), {"beta"})
        self.assertEqual(self.ids("--current-session", "--active-worktrees"), set())
        self.assertIn("alpha", self.command("board"))
        self.assertNotIn("beta", self.command("board", "--details"))
        self.assertIn("beta", self.command("board", "--all"))
        self.assertNotIn("alpha", self.command("board", "--session", "thread-b"))

    def test_opencode_host_session_grouping(self):
        with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_first", CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
            self.assertEqual(self.init("alpha")["main_session_id"], "ses_first")
            self.init("beta", "--session", "ses_second")
            self.assertEqual(self.ids("--current-session"), {"alpha"})
            with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_second"):
                self.assertEqual(self.ids("--current-session"), {"beta"})

    def test_antigravity_host_session_grouping(self):
        base = dict(
            AGENT_DISPATCH_SESSION_ID="",
            CODEX_THREAD_ID="",
            CODEX_SESSION_ID="",
            OPENCODE_SESSION_ID="",
            ANTIGRAVITY_ROOT_CONVERSATION_ID="agy-root",
            ANTIGRAVITY_CONVERSATION_ID="agy-conv",
        )
        with mock.patch.dict(os.environ, base):
            self.assertEqual(state.detect_main_session(), ("agy-root", "ANTIGRAVITY_ROOT_CONVERSATION_ID"))
            self.assertEqual(self.init("alpha")["main_session_id"], "agy-root")
            self.init("beta", "--session", "agy-explicit")
            self.assertEqual(self.ids("--current-session"), {"alpha"})
            with mock.patch.dict(os.environ, OPENCODE_SESSION_ID="ses_prio"):
                self.assertEqual(state.detect_main_session(), ("ses_prio", "OPENCODE_SESSION_ID"))
            with mock.patch.dict(os.environ, CODEX_THREAD_ID="codex-prio"):
                self.assertEqual(state.detect_main_session(), ("codex-prio", "CODEX_THREAD_ID"))
            with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="manual-prio"):
                self.assertEqual(state.detect_main_session(), ("manual-prio", "AGENT_DISPATCH_SESSION_ID"))
            self.assertEqual(state.detect_main_session("arg-prio"), ("arg-prio", "--session"))
        with mock.patch.dict(os.environ, {**base, "ANTIGRAVITY_ROOT_CONVERSATION_ID": ""}):
            self.assertEqual(state.detect_main_session(), ("agy-conv", "ANTIGRAVITY_CONVERSATION_ID"))
            self.assertEqual(self.init("gamma")["main_session_id"], "agy-conv")
            self.assertEqual(self.ids("--current-session"), {"gamma"})

    def test_no_session_never_broadens_explicit_filter(self):
        with mock.patch.dict(os.environ, CODEX_THREAD_ID=""):
            self.assertEqual(self.init("fallback-task")["main_session_id"], "fallback")
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
            self.assertNotIn("main_session_id", self.init("old"))
            self.assertIn("old", self.command("board"))
            for command in ("list", "board"):
                with self.assertRaisesRegex(SystemExit, "--session"):
                    self.command(command, "--current-session")
            with self.assertRaises(SystemExit):
                self.command("attach", "old")
            with self.assertRaises(SystemExit):
                self.init("invalid", "--session", " ")
        self.assertEqual(self.ids("--current-session"), set())
        self.assertNotIn("old", self.command("board"))
        self.command("attach", "old")
        self.assertEqual(self.ids("--current-session"), {"old"})

    def test_handoff_is_explicit_and_locked(self):
        self.init("alpha")
        original = state.load_state("alpha")
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="thread-b"):
            self.command("resume", "alpha")
            self.command("status", "alpha")
            self.assertEqual(state.load_state("alpha"), original)
            with self.assertRaises(SystemExit):
                self.command("finish", "alpha")
            with state.task_lock("alpha"):
                with self.assertRaises(state.LockContentionError):
                    self.command("attach", "alpha")
            self.command("attach", "alpha")
            self.assertEqual(self.ids("--current-session"), {"alpha"})
        self.assertEqual(self.ids("--current-session"), set())
        saved = state.load_state("alpha")
        self.assertEqual(saved["baseline"], original["baseline"])
        self.assertEqual(saved["rounds"], original["rounds"])
        saved["rounds"].append(dict(round=1, role="verify", status="running", outcome=None, observation={}))
        state.save_state(saved)
        for command in ("attach", "finish"):
            with self.assertRaisesRegex(SystemExit, "running"):
                self.command(command, "alpha", "--session", "thread-b")
        self.assertEqual(state.load_state("alpha"), saved)

    def test_finish_hides_only_from_active_session_and_new_round_reopens(self):
        self.init("alpha")
        self.command("verify", "alpha", "--cmd", "true")
        self.assertEqual(self.ids("--current-session"), {"alpha"})
        self.command("finish", "alpha")
        self.assertEqual(self.ids("--current-session"), set())
        self.assertNotIn("alpha", self.command("board"))
        self.assertIn("alpha", self.command("board", "--include-finished"))
        row, = json.loads(self.command("list"))
        self.assertEqual((row["main_session_id"], row["finished"]), ("thread-a", True))
        self.assertEqual(self.ids("--current-session", "--include-finished"), {"alpha"})
        self.assertEqual(self.ids(), {"alpha"})
        self.command("verify", "alpha", "--cmd", "true")
        self.assertEqual(self.ids("--current-session"), {"alpha"})

    def test_plan_replacement_ownership_and_reopening(self):
        self.init("alpha")
        self.command("plan", "alpha", "--doing", "设计", "--next", "旧步骤")
        self.command("plan", "alpha", "--done", " 设计 ", "--doing", "开发", "--doing", "补文档",
                     "--next", "验收", "--next", "发布")
        task, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertFalse(task["finished"])
        overview, = board.json_board(None)["tasks"]
        self.assertEqual((overview["group"], overview["status"]), ("active", "进行中"))
        self.assertNotIn("plan", overview)
        self.assertEqual([s["title"] for s in task["plan"]], ["设计", "开发", "补文档", "验收", "发布"])
        self.assertEqual([s["status"] for s in task["plan"]],
                         ["completed", "in_progress", "in_progress", "pending", "pending"])
        before = state.load_state("alpha")
        for args in ((), ("--doing", "  "), ("--next", "wrong", "--session", "thread-b")):
            with self.assertRaises(SystemExit):
                self.command("plan", "alpha", *args)
        with state.task_lock("alpha"), self.assertRaises(state.LockContentionError):
            self.command("plan", "alpha", "--doing", "busy")
        self.assertEqual(state.load_state("alpha"), before)
        self.command("finish", "alpha")
        with self.assertRaises(SystemExit):
            self.command("plan", "alpha", "--doing", "late")
        self.assertEqual(board.json_board("thread-a")["tasks"], [])
        closed, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertTrue(closed["finished"])
        self.assertEqual((closed["group"], closed["status"]), ("idle", "已结束"))
        self.assertEqual([s["status"] for s in closed["plan"]], ["completed"] + ["stopped"] * 4)
        self.command("verify", "alpha", "--cmd", "true")
        reopened, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertFalse(reopened["finished"])
        self.assertEqual(
            {k: v for k, v in reopened["plan"][0].items() if k != "duration_sec"},
            {"title": "验证", "status": "completed", "round": 1, "role": "verify", "outcome": "PASS"},
        )
        self.assertIsInstance(reopened["plan"][0]["duration_sec"], int)
        self.command("finish", "alpha")
        self.assertEqual(board.json_board("thread-a", True)["tasks"][0]["plan"], reopened["plan"])

    def test_plan_falls_back_to_rounds_and_flags_failed_steps(self):
        self.init("alpha")
        task = state.load_state("alpha")
        task["plan"] = [{"title": "invalid", "status": "unknown"}]
        task["rounds"] = [
            dict(round=1, role="work", status="completed", outcome="PASS", agent="codex", observation={}),
            dict(round=2, role="verify", status="running", outcome=None, observation={}),
        ]
        state.save_state(task)
        self.assertEqual(board.json_board("thread-a", True)["tasks"][0]["plan"], [
            {"title": "执行 · Codex", "status": "completed", "round": 1, "role": "work", "outcome": "PASS"},
            {"title": "验证", "status": "in_progress", "round": 2, "role": "verify", "round_status": "running"},
        ])
        # The task header names the current CLI round. The graph shows the user's plan.
        task["plan"] = [{"title": "检查分屏", "status": "in_progress"}]
        state.save_state(task)
        running, = board.json_board("thread-a", True)["tasks"]
        self.assertEqual((running["group"], running["status"]), ("active", "验证中"))
        self.assertEqual(running["plan"], task["plan"])
        task["rounds"][-1].update(status="completed", outcome="FAIL")
        state.save_state(task)
        self.assertEqual(board.json_board("thread-a", True)["tasks"][0]["plan"][-1]["status"], "attention")
        self.command("plan", "alpha", "--done", "执行", "--doing", "验证")
        self.assertEqual(board.json_board("thread-a", True)["tasks"][0]["plan"][-1]["status"], "attention")

    def test_prune_protects_active_and_reopened_sessions_across_owners(self):
        self.init("reopened")
        self.command("finish", "reopened")
        self.command("verify", "reopened", "--cmd", "true")
        self.init("active", "--session", "thread-b")
        self.init("other-finished", "--session", "thread-b")
        self.command("finish", "other-finished", "--session", "thread-b")
        self.init("finished")
        self.command("finish", "finished")
        for flags in (("--dry-run",), ()):
            result = json.loads(self.command("prune", "--older-than-days", "0", *flags))
            self.assertEqual(result["skipped_active_sessions"], ["active", "reopened"])
            self.assertEqual(result["skipped_other_sessions"], ["other-finished"])
            self.assertEqual([item["task_id"] for item in result["pruned"]], ["finished"])
            self.assertEqual(state.task_dir_for("finished").exists(), bool(flags))
        self.assertEqual(self.ids(), {"active", "reopened", "other-finished"})

    def test_prune_all_sessions_only_removes_eligible_history(self):
        with mock.patch.object(state, "utc_now", return_value="2000-01-01T00:00:00Z"):
            with mock.patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
                self.init("unassigned")
            for name in ("active", "locked", "running", "tree", "old"):
                self.init(name, "--session", "thread-b")
                if name != "active":
                    self.command("finish", name, "--session", "thread-b")
            (state.task_dir_for("tree") / "worktree").mkdir()
            running = state.load_state("running")
            running["rounds"] = [dict(round=1, role="work", status="running", outcome=None, observation={})]
            running["session_finished_round"] = 1
            state.save_state(running)
            self.command("native", "remote", "--status", "running", "--title", "remote", "--session", "thread-b")
            self.command("native", "remote", "--status", "failed", "--session", "thread-b")
        self.init("recent")
        self.command("finish", "recent")
        with state.task_lock("locked"):
            self.assertEqual(json.loads(self.command("prune"))["pruned_native_count"], 0)
            for flags in (("--dry-run",), ()):
                report = json.loads(self.command("prune", "--all-sessions", *flags))
                self.assertEqual([row["task_id"] for row in report["pruned"]], ["old"])
                self.assertEqual(report["pruned_native_count"], 1)
                self.assertEqual(report["skipped_active_sessions"], ["active", "unassigned"])
                self.assertEqual(report["skipped_locked"], ["locked"])
                self.assertEqual(report["skipped_active_worktrees"], ["tree"])
                self.assertEqual(report["skipped_recent"], ["recent"])
                self.assertEqual((self.state_home / ".native" / "remote.json").exists(), bool(flags))
        self.assertEqual(self.ids(), {"active", "locked", "running", "tree", "recent", "unassigned"})

    def test_prune_include_unassigned_only_relaxes_the_finish_requirement(self):
        args = self.parser.parse_args(["prune"])
        args.include_unassigned = True
        with self.assertRaisesRegex(SystemExit, "--include-unassigned requires --all-sessions"):
            args.func(args)

        with mock.patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
            with mock.patch.object(state, "utc_now", return_value="2000-01-01T00:00:00Z"):
                for name in ("old", "locked", "running", "tree"):
                    self.init(name)
                (state.task_dir_for("tree") / "worktree").mkdir()
                running = state.load_state("running")
                running["rounds"] = [dict(round=1, role="work", status="running", outcome=None, observation={})]
                state.save_state(running)
                self.init("owned", "--session", "thread-b")
            self.init("recent")

        args.all_sessions = True
        with state.task_lock("locked"):
            default = json.loads(self.command("prune", "--all-sessions"))
            self.assertEqual(default["pruned"], [])
            self.assertEqual(default["skipped_active_sessions"], ["old", "owned"])
            for dry_run in (True, False):
                args.dry_run = dry_run
                with redirect_stdout(io.StringIO()) as output:
                    args.func(args)
                report = json.loads(output.getvalue())
                self.assertEqual([item["task_id"] for item in report["pruned"]], ["old"])
                self.assertEqual(report["skipped_active_sessions"], ["owned"])
                self.assertEqual(report["skipped_locked"], ["locked"])
                self.assertEqual(report["skipped_active_worktrees"], ["tree"])
                self.assertEqual(report["skipped_recent"], ["recent"])
                self.assertEqual(state.task_dir_for("old").exists(), dry_run)
        self.assertEqual(self.ids(), {"locked", "running", "tree", "owned", "recent"})

    def test_attach_reopens_finished_task_in_selected_session(self):
        self.init("alpha")
        for target in ("thread-a", "thread-b"):
            with self.subTest(target=target):
                self.command("plan", "alpha", "--next", "previous")
                self.command("finish", "alpha")
                self.assertNotIn("alpha", self.command("board"))
                with mock.patch.dict(os.environ, CODEX_THREAD_ID=target):
                    self.command("attach", "alpha")
                    self.assertNotIn("session_finished_plan", state.load_state("alpha"))
                    self.assertNotIn("session_finished_round", state.load_state("alpha"))
                    self.assertEqual(self.ids("--current-session"), {"alpha"})
                    self.assertIn("alpha", self.command("board", "--current-session"))
        self.assertEqual(self.ids("--current-session"), set())

    def test_watch_filters_before_progress_and_reloads_membership(self):
        self.init("alpha")
        self.init("beta", "--session", "thread-b")
        saved = state.load_state("alpha")
        reads = []
        cwd_lock = state.cwd_lock

        def tick(seconds):
            if reads == ["alpha", "beta"]:
                raise KeyboardInterrupt
            self.assertEqual(reads, ["alpha"])
            with mock.patch.object(state, "cwd_lock", cwd_lock):
                self.command("attach", "alpha", "--session", "thread-b")
                self.command("attach", "beta")

        with mock.patch.object(board.time, "sleep", side_effect=tick), \
                mock.patch.object(progress, "read", side_effect=lambda task: reads.append(task["task_id"])), \
                mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(state, "cwd_lock", side_effect=AssertionError):
            text = self.command("board", "--details", "--watch")
        self.assertEqual(reads, ["alpha", "beta"])
        self.assertEqual(text.count("alpha | alpha |"), 1)
        self.assertEqual(text.count("beta | beta |"), 1)
        self.assertEqual(state.load_state("alpha")["rounds"], saved["rounds"])

    def test_foreign_or_missing_session_cannot_modify_task(self):
        self.init("alpha")
        self.command("finish", "alpha")
        before = self.state_bytes("alpha")
        entries = self.task_entries("alpha")
        commands = (
            ("work", "alpha", "--extra-file", "/nonexistent/extra"),
            ("rework", "alpha", "--feedback", "fix"),
            ("review", "alpha", "--resume"),
            ("verify", "alpha", "--cmd", "touch marker", "--readonly"),
            ("apply", "alpha", "--allow-out-of-scope"),
            ("cleanup", "alpha", "--purge", "--force"),
            ("reconcile", "alpha", "--terminate-child", "--confirm-stopped"),
            ("finalize", "alpha", "--decision", "accepted", "--evidence", "ok"),
        )
        for caller in ("thread-b", ""):
            with mock.patch.dict(os.environ, CODEX_THREAD_ID=caller, CODEX_SESSION_ID=""):
                for argv in commands:
                    with self.subTest(caller=caller, argv=argv), self.assertRaisesRegex(SystemExit, "belong.*attach"):
                        self.command(*argv)
        self.assertEqual(self.state_bytes("alpha"), before)
        self.assertEqual(self.task_entries("alpha"), entries)
        self.assertFalse((self.repo / "marker").exists())

    def test_round_revalidates_owner_after_preflight(self):
        self.init("alpha")

        def handoff(runner):
            self.command("attach", "alpha", "--session", "thread-b")

        with mock.patch.object(rounds.RoundRunner, "preflight", handoff), \
                self.assertRaisesRegex(SystemExit, "belong.*attach"):
            self.command("verify", "alpha", "--cmd", "touch marker")
        self.assertFalse((self.repo / "marker").exists())
        self.assertEqual(state.load_state("alpha")["rounds"], [])
        self.command("verify", "alpha", "--session", "thread-b", "--cmd", "true")

    def test_unassigned_task_requires_handoff_from_named_session(self):
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="", CODEX_SESSION_ID=""):
            self.init("old")
            self.command("verify", "old", "--cmd", "true")
        for argv in (("verify", "old", "--cmd", "true"), ("cleanup", "old", "--purge"),
                     ("finalize", "old", "--decision", "accepted", "--evidence", "ok"),
                     ("collect", "old", "--dest", str(self.repo), "--dry-run")):
            with self.subTest(argv=argv), self.assertRaisesRegex(SystemExit, "belong.*attach"):
                self.command(*argv)
        self.command("prune", "--older-than-days", "0")
        self.command("attach", "old")
        self.command("verify", "old", "--cmd", "true")
        self.assertEqual(len(state.load_state("old")["rounds"]), 2)

    def test_only_owner_can_reconcile_running_round(self):
        self.init("rec")
        task = state.load_state("rec")
        task["rounds"].append(dict(round=1, role="verify", status="running", outcome=None, observation={}))
        state.save_state(task)
        with mock.patch("dispatch_lib.delivery.progress.read_raw", side_effect=AssertionError), \
                self.assertRaisesRegex(SystemExit, "belong.*attach"):
            self.command("reconcile", "rec", "--terminate-child", "--session", "thread-b")
        self.assertEqual(state.load_state("rec"), task)
        self.command("reconcile", "rec", "--confirm-stopped", "--session", "thread-a")
        self.assertEqual(state.load_state("rec")["rounds"][0]["status"], "interrupted")

    def test_in_place_reservation_spans_rounds_and_prevents_stale_start(self):
        self.init("alpha")
        self.command("verify", "alpha", "--readonly", "--cmd", "true")
        with mock.patch.dict(os.environ, CODEX_THREAD_ID="thread-b"):
            waiting = self.init("beta")
            self.assertTrue(waiting["workspace_pending"])
            self.assertIn("--worktree", waiting["warnings"][-1])
            self.command("plan", "beta", "--doing", "plan")
            with self.assertRaisesRegex(SystemExit, "reserved.*alpha"):
                self.command("verify", "beta", "--cmd", "touch marker")
            self.assertFalse((self.repo / "marker").exists())
            self.assertFalse(state.load_state("beta")["rounds"])
        self.assertEqual(json.loads(self.command("diff", "alpha", "--stat"))["changed_files"], [])
        self.command("verify", "alpha", "--cmd", "touch from-a")
        self.command("finish", "alpha")
        with self.assertRaisesRegex(SystemExit, "fresh baseline"):
            self.command("verify", "beta", "--session", "thread-b", "--cmd", "touch marker")
        self.assertFalse((self.repo / "marker").exists())
        self.assertFalse(state.load_state("beta")["rounds"])

    def test_waiting_session_acquires_unchanged_workspace_after_finish(self):
        self.init("alpha")
        self.init("beta", "--session", "thread-b")
        self.command("verify", "alpha", "--cmd", "true")
        self.command("finish", "alpha")
        self.command("verify", "beta", "--session", "thread-b", "--cmd", "true")
        self.assertNotIn("workspace_pending", state.load_state("beta"))
        with self.assertRaisesRegex(SystemExit, "reserved.*beta"):
            self.command("verify", "alpha", "--cmd", "true")
        self.assertTrue(state.session_finished(state.load_state("alpha")))

    def test_non_git_parent_and_child_conflict_but_siblings_do_not(self):
        child = self.repo / "one"
        sibling = self.repo / "two"
        child.mkdir()
        sibling.mkdir()
        with state.cwd_lock(child), state.cwd_lock(sibling):
            with self.assertRaises(state.LockContentionError):
                self.init("busy-parent")
        with state.cwd_lock(self.repo):
            with self.assertRaises(state.LockContentionError):
                self.init_in(child, "busy-child")
        self.init_in(child, "child")
        self.init_in(sibling, "other", "--session", "thread-b")
        self.command("verify", "other", "--cmd", "true", "--session", "thread-b")
        self.init("parent", "--session", "thread-b")
        with self.assertRaisesRegex(SystemExit, "reserved.*child"):
            self.command("verify", "parent", "--cmd", "true", "--session", "thread-b")

    def test_workspace_lock_and_reservation_follow_directory_aliases(self):
        alias = self.repo.with_name("REPO")
        if not alias.exists():
            alias.symlink_to(self.repo, target_is_directory=True)
        with state.cwd_lock(self.repo), self.assertRaises(state.LockContentionError):
            self.init_in(alias, "busy")
        self.init("alpha")
        self.assertTrue(self.init_in(alias, "beta", "--session", "thread-b")["workspace_pending"])
        with self.assertRaisesRegex(SystemExit, "reserved.*alpha"):
            self.command("verify", "beta", "--session", "thread-b", "--cmd", "true")

    def test_parallel_worktree_allowed_but_apply_waits_for_source(self):
        _init_git_repo(self.repo)
        self.init_in(self.repo / "app", "alpha")
        self.command("verify", "alpha", "--readonly", "--cmd", "true")
        wt = self.init("wt", "--worktree", "--session", "thread-b")
        cleanup = json.loads(self.command("cleanup", "wt", "--dry-run"))
        self.assertTrue(cleanup["dry_run"])
        self.assertEqual(cleanup["main_session_id"], "thread-b")
        self.command("verify", "wt", "--session", "thread-b", "--cmd", "touch from-b")
        self.assertTrue((Path(wt["cwd"]) / "from-b").exists())
        before = self.state_bytes("wt")
        self.assertIn("workspace_conflict", json.loads(self.command("apply", "wt", "--dry-run")))
        for argv in (("apply", "wt"), ("cleanup", "wt", "--force", "--purge")):
            with self.assertRaisesRegex(SystemExit, "belong.*attach"):
                self.command(*argv)
        with self.assertRaisesRegex(SystemExit, "reserved.*alpha"):
            self.command("apply", "wt", "--session", "thread-b")
        self.assertEqual(before, self.state_bytes("wt"))
        self.assertFalse((self.repo / "from-b").exists())
        self.command("finish", "alpha")
        preview = json.loads(self.command("apply", "wt", "--dry-run"))
        self.command("apply", "wt", "--session", "thread-b", "--expect", preview["preview_sha256"])
        self.assertTrue((self.repo / "from-b").exists())
        self.command("cleanup", "wt", "--session", "thread-b")
        self.assertFalse(Path(wt["cwd"]).exists())

    def test_fallback_plan_enriches_rework_cycles_and_preserves_blockers(self):
        self.init("cycles")
        task = state.load_state("cycles")
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None,
                 observation={"audit_complete": True}),
            dict(round=2, role="verify", status="completed", outcome="FAIL",
                 observation={"audit_complete": True}),
            dict(round=3, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={"audit_complete": True}),
            dict(round=4, role="rework", agent="claude", status="completed", outcome=None,
                 resumed_from_round=1, observation={"audit_complete": True}),
            dict(round=5, role="verify", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
            dict(round=6, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={"audit_complete": True}),
            dict(round=7, role="rework", agent="claude", status="completed", outcome=None,
                 resumed_from_round=4, observation={"audit_complete": True}),
            dict(round=8, role="verify", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
            dict(round=9, role="review", agent="opencode", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
        ]
        state.save_state(task)
        item, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertEqual(item["rework"], {
            "count": 2, "phase": "history", "agent": "Claude", "round": 7,
            "resumed_from_round": 4, "trigger_round": 6, "trigger_reason": "review_changes_requested",
        })
        plan = item["plan"]
        self.assertEqual(len(plan), 9)
        self.assertEqual(plan[1], {
            "title": "验证", "status": "stopped", "round": 2, "role": "verify",
            "outcome": "FAIL", "superseded": True,
        })
        self.assertEqual(plan[2], {
            "title": "复核 · OpenCode", "status": "stopped", "round": 3, "role": "review",
            "outcome": "REQUEST_CHANGES", "superseded": True,
        })
        self.assertEqual(plan[3], {
            "title": "返工 · Claude", "status": "completed", "round": 4, "role": "rework",
            "rework_index": 1, "trigger_round": 3, "trigger_reason": "review_changes_requested",
            "resumed_from_round": 1,
        })
        self.assertEqual(plan[5]["superseded"], True)
        self.assertEqual(plan[5]["status"], "stopped")
        self.assertEqual(plan[6]["rework_index"], 2)
        self.assertEqual(plan[8]["status"], "completed")

        # Delivery blockers (unexpected_edits, audit_incomplete, interrupted) are never superseded
        task["use_worktree"] = True
        task["worktree"] = dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False,
        )
        task["rounds"][1]["observation"]["unexpected_edits"] = ["a.py"]
        task["rounds"][2]["observation"]["audit_complete"] = False
        task["rounds"][5]["status"] = "interrupted"
        state.save_state(task)
        blocked, = board.json_board("thread-a", include_finished=True)["tasks"]
        for idx in (1, 2, 5):
            self.assertEqual(blocked["plan"][idx]["status"], "attention")
            self.assertNotIn("superseded", blocked["plan"][idx])

    def test_custom_plan_stays_minimal_and_finalize_changes_requested_triggers_rework(self):
        self.init("custom")
        self.command("plan", "custom", "--done", "设计", "--doing", "开发")
        task = state.load_state("custom")
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={}),
            dict(round=3, role="rework", agent="claude", status="completed", outcome=None, observation={}),
        ]
        state.save_state(task)
        item, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertEqual(item["plan"], [
            {"title": "设计", "status": "completed"},
            {"title": "开发", "status": "in_progress"},
        ])
        self.assertEqual(item["rework"]["phase"], "awaiting_check")
        self.assertEqual(item["rework"]["count"], 1)

        # finalize --decision changes_requested on fallback plan sets rework.phase == "requested"
        self.init("fin")
        fin = state.load_state("fin")
        fin["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="review", agent="opencode", status="completed", outcome="PASS", observation={}),
        ]
        state.save_state(fin)
        self.command("finalize", "fin", "--decision", "changes_requested", "--evidence", "缺少边界检查")
        fin_item, = [r for r in board.json_board("thread-a", include_finished=True)["tasks"]
                     if r["task_id"] == "fin"]
        self.assertEqual(fin_item["rework"], {
            "count": 0, "phase": "requested", "trigger_round": 2,
            "trigger_reason": "finalization_changes_requested",
        })
        self.assertEqual(fin_item["plan"][0]["round"], 1)
        self.assertEqual(fin_item["plan"][1]["role"], "review")

    def test_plan_flags_blockers_evidence_warnings_and_preserves_parallel_steps(self):
        self.init("issues")
        task = state.load_state("issues")
        task["use_worktree"] = True
        task["worktree"] = dict(
            path="/worktree", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
            apply_state="pending", cleaned=False, applied=False,
        )
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None,
                 duration_sec=12.4, observation={"audit_complete": True, "unexpected_edits": ["x.py"]}),
            dict(round=2, role="verify", status="completed", outcome="PASS", duration_sec=3.6,
                 output_complete=False, commands=[{"outcome": "PASS"}, {"outcome": "PASS"}],
                 warnings=["zero_tests: ran 0 tests"], observation={"audit_complete": True}),
            dict(round=3, role="review", agent="opencode", status="completed", outcome="PASS",
                 warnings=["verdict_inconsistency: contradiction"], observation={"audit_complete": True}),
        ]
        state.save_state(task)
        item, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertEqual(item["plan"][0]["status"], "attention")
        self.assertEqual(item["plan"][0]["issue"], "unexpected_edits")
        self.assertEqual(item["plan"][0]["duration_sec"], 12)
        self.assertEqual(item["plan"][1]["status"], "attention")
        self.assertEqual(item["plan"][1]["issue"], "output_incomplete")
        self.assertEqual(item["plan"][1]["duration_sec"], 4)
        self.assertEqual((item["plan"][1]["commands_total"], item["plan"][1]["commands_passed"]), (2, 2))
        self.assertEqual(item["plan"][2]["status"], "attention")
        self.assertEqual(item["plan"][2]["issue"], "verdict_inconsistency")

        # Clearing unexpected_edits & output_complete surfaces zero_tests & UNVERIFIED & audit_incomplete
        task["rounds"][0]["observation"]["unexpected_edits"] = []
        task["rounds"][0]["observation"]["audit_complete"] = False
        task["rounds"][1]["output_complete"] = True
        task["rounds"][2]["warnings"] = ["verdict_advisory: verdict=PASS with 1 UNVERIFIED dod_checks item(s)"]
        state.save_state(task)
        item, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertEqual(item["plan"][0]["issue"], "audit_incomplete")
        self.assertEqual(item["plan"][1]["issue"], "zero_tests")
        self.assertEqual(item["plan"][2]["issue"], "unverified")

        # Verify stale warning maps cleanly
        task["rounds"][2]["warnings"] = ["verify R2 freshness: stale"]
        state.save_state(task)
        item, = board.json_board("thread-a", include_finished=True)["tasks"]
        self.assertEqual(item["plan"][2]["issue"], "verify_stale")

        # Parallel custom plan steps keep in_progress status when task enters attention
        self.init("parallel")
        self.command("plan", "parallel", "--doing", "开发", "--doing", "补文档")
        par = state.load_state("parallel")
        par["rounds"] = [
            dict(round=1, role="verify", status="completed", outcome="FAIL", observation={}),
        ]
        state.save_state(par)
        par_item, = [r for r in board.json_board("thread-a", include_finished=True)["tasks"]
                     if r["task_id"] == "parallel"]
        self.assertEqual(par_item["group"], "attention")
        self.assertEqual([s["status"] for s in par_item["plan"]], ["in_progress", "in_progress"])

    def test_idle_placeholder_removed_running_skips_audit_issue_and_rejected_keeps_both(self):
        self.init("queued")
        queued, = [r for r in board.json_board("thread-a", include_finished=True)["tasks"]
                   if r["task_id"] == "queued"]
        self.assertEqual(queued["group"], "idle")
        self.assertEqual(queued["plan"], [])

        task = state.load_state("queued")
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="running", outcome=None,
                 observation={"audit_complete": False, "coverage": "unknown"}),
        ]
        state.save_state(task)
        running, = [r for r in board.json_board("thread-a", include_finished=True)["tasks"]
                    if r["task_id"] == "queued"]
        self.assertEqual(running["plan"][0]["status"], "in_progress")
        self.assertNotIn("issue", running["plan"][0])

        task["rounds"] = [
            dict(round=1, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={"audit_complete": False, "coverage": "partial"}),
        ]
        state.save_state(task)
        rejected, = [r for r in board.json_board("thread-a", include_finished=True)["tasks"]
                     if r["task_id"] == "queued"]
        self.assertEqual(rejected["plan"][0]["status"], "attention")
        self.assertEqual(rejected["plan"][0]["outcome"], "REQUEST_CHANGES")
        self.assertEqual(rejected["plan"][0]["issue"], "audit_incomplete")

    def test_finish_preserves_updated_at_and_supports_batch_mode(self):
        with mock.patch.object(state, "utc_now", return_value="2026-01-01T00:00:00Z"):
            self.init("single")
        result = json.loads(self.command("finish", "single"))
        self.assertEqual(result, {"task_id": "single", "main_session_id": "thread-a", "finished": True})
        self.assertEqual(state.load_state("single")["updated_at"], "2026-01-01T00:00:00Z")
        self.assertTrue(state.session_finished(state.load_state("single")))

        with mock.patch.object(state, "utc_now", return_value="2026-01-02T00:00:00Z"):
            self.init("open-a")
            self.init("open-b")
            self.init("wt-task")
            wt_task = state.load_state("wt-task")
            wt_task["use_worktree"] = True
            wt_task["worktree"] = dict(
                path="/tmp/wt", base_ref="HEAD", base_commit="a" * 40, repo_root=str(self.repo),
                apply_state="pending", cleaned=False, applied=False,
            )
            state.save_state(wt_task)
            self.init("running-t")
            rt = state.load_state("running-t")
            rt["rounds"] = [dict(round=1, role="work", agent="claude", status="running",
                                 outcome=None, observation={})]
            state.save_state(rt)
            self.init("other-t", "--session", "thread-b")
            self.init("locked-t")

        preview = json.loads(self.command("finish", "open-a", "open-a", "single", "wt-task", "--dry-run"))
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["finished"], ["open-a", "wt-task"])
        self.assertEqual(preview["finished_count"], 2)
        self.assertEqual(preview["already_finished"], ["single"])
        self.assertEqual(preview["worktree_active"], ["wt-task"])
        self.assertEqual([item["task_id"] for item in preview["released_workspaces"]], ["open-a"])
        self.assertFalse(state.session_finished(state.load_state("open-a")))
        self.assertFalse(state.session_finished(state.load_state("wt-task")))

        with state.task_lock("locked-t"):
            args = self.parser.parse_args(
                ["finish", "open-a", "open-b", "single", "wt-task", "running-t", "other-t", "locked-t"]
            )
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                args.func(args)
            self.assertEqual(ctx.exception.code, 1)
        report = json.loads(out.getvalue())
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["finished"], ["open-a", "open-b", "wt-task"])
        self.assertEqual(report["already_finished"], ["single"])
        self.assertEqual(report["worktree_active"], ["wt-task"])
        self.assertEqual(report["skipped_locked"], ["locked-t"])
        self.assertEqual([item["task_id"] for item in report["failed"]], ["running-t", "other-t"])
        self.assertTrue(state.session_finished(state.load_state("open-a")))
        self.assertTrue(state.session_finished(state.load_state("wt-task")))
        self.assertFalse(state.session_finished(state.load_state("running-t")))
        self.assertEqual(state.load_state("open-a")["updated_at"], "2026-01-02T00:00:00Z")

    def test_finish_stale_filters_safely_and_validates_flags(self):
        for bad in (
            ("finish",),
            ("finish", "--stale", "alpha"),
            ("finish", "alpha", "--older-than-days", "3"),
            ("finish", "--stale", "--older-than-days", "-1"),
        ):
            with self.subTest(argv=bad), self.assertRaises(SystemExit):
                self.command(*bad)

        old_stamp = "2000-01-01T00:00:00Z"
        with mock.patch.object(state, "utc_now", return_value=old_stamp):
            self.init("old-audit-partial")
            partial = state.load_state("old-audit-partial")
            partial["rounds"] = [
                dict(round=1, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                     observation={"audit_complete": False, "coverage": "partial"}),
            ]
            state.save_state(partial)

            self.init("old-done")
            self.command("finish", "old-done")

            self.init("old-other", "--session", "thread-b")

            self.init("old-running")
            rr = state.load_state("old-running")
            rr["rounds"] = [dict(round=1, role="work", agent="claude", status="running",
                                 outcome=None, observation={})]
            state.save_state(rr)

            self.init("old-wt")
            wt = state.load_state("old-wt")
            wt["use_worktree"] = True
            wt["worktree"] = dict(
                path="/tmp/wt2", base_ref="HEAD", base_commit="b" * 40, repo_root=str(self.repo),
                apply_state="pending", cleaned=False, applied=False,
            )
            state.save_state(wt)

            self.init("old-uncertain")
            unc = state.load_state("old-uncertain")
            unc["use_worktree"] = True
            unc["worktree"] = dict(
                path="/tmp/wt3", base_ref="HEAD", base_commit="c" * 40, repo_root=str(self.repo),
                apply_state="uncertain", cleaned=True, applied=False,
            )
            state.save_state(unc)

            self.init("old-unexpected")
            unexp = state.load_state("old-unexpected")
            unexp["rounds"] = [
                dict(round=1, role="review", agent="opencode", status="completed", outcome="PASS",
                     observation={"audit_complete": True, "unexpected_edits": ["bad.py"]}),
            ]
            state.save_state(unexp)

            self.init("old-locked")

        self.init("recent")

        with state.task_lock("old-locked"):
            dry = json.loads(self.command("finish", "--stale", "--dry-run"))
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["older_than_days"], 3)
            self.assertEqual([item["task_id"] for item in dry["finished"]], ["old-audit-partial"])
            self.assertTrue(dry["finished"][0]["releases_workspace"])
            self.assertEqual(dry["skipped_running"], ["old-running"])
            self.assertEqual(dry["skipped_active_worktrees"], ["old-wt"])
            self.assertEqual(sorted(dry["skipped_delivery_blockers"]), ["old-uncertain", "old-unexpected"])
            self.assertEqual(dry["skipped_recent"], ["recent"])
            self.assertEqual(dry["skipped_locked"], ["old-locked"])
            self.assertFalse(state.session_finished(state.load_state("old-audit-partial")))

        real = json.loads(self.command("finish", "--stale"))
        self.assertFalse(real["dry_run"])
        self.assertEqual([item["task_id"] for item in real["finished"]], ["old-audit-partial", "old-locked"])
        self.assertTrue(state.session_finished(state.load_state("old-audit-partial")))
        self.assertTrue(state.session_finished(state.load_state("old-locked")))
        self.assertEqual(state.load_state("old-audit-partial")["updated_at"], old_stamp)
        for kept in ("old-other", "old-running", "old-wt", "old-uncertain", "old-unexpected", "recent"):
            self.assertFalse(state.session_finished(state.load_state(kept)))
