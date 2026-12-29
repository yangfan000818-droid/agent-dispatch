from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import os
import io
import json
from pathlib import Path
import subprocess
import sys
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import cli, lifecycle, state as store, workspace as git, process


class TestLifecycle(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        self.base = _init_git_repo(self.repo)

    def test_query_global_rounds_evidence_and_diff(self):
        info = self._run_init(self.repo)
        state = store.load_state("t1")
        task = Path(info["task_dir"])
        snapshot = task / "snapshot.json"
        snapshot.write_text(json.dumps(state["baseline"]))
        review = task / "review.json"
        review.write_text(json.dumps({"summary": "checked", "dod_checks": [
            {"status": "PASS", "criterion": "Works", "evidence": "README.md"}]}))
        observation = dict(pre_snapshot=str(snapshot), post_snapshot=str(snapshot), coverage="full",
                           audit_complete=True, touched_files=[], out_of_scope_files=[], unexpected_edits=[])
        state["rounds"] = [
            dict(round=1, role="verify", status="completed", outcome="PASS", observation=observation),
            dict(round=2, role="review", status="completed", outcome="PASS", observation=observation,
                 schema_valid=True, artifacts={"review": str(review)}),
        ]
        store.save_state(state)

        def query(command, **flags):
            with redirect_stdout(io.StringIO()) as output:
                command(argparse.Namespace(task_id="t1", **flags))
            return output.getvalue()

        original = (task / "state.json").read_bytes()
        read_text = Path.read_text

        def state_only(path, *args, **kwargs):
            self.assertEqual(path, task / "state.json")
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", state_only), \
                mock.patch.object(git, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(git, "run_git", side_effect=AssertionError), \
                mock.patch.object(os.path, "lexists", side_effect=AssertionError):
            listing = json.loads(query(lifecycle.cmd_list))[0]
            status = json.loads(query(lifecycle.cmd_status))
            report = query(lifecycle.cmd_report)
        self.assertEqual(listing["latest_verdict"], "PASS")
        self.assertEqual(status["evidence_summary"]["verify"]["freshness"], "not_checked")
        self.assertIn("not_checked", report)
        self.assertIn(status["last_observed_at"], report)
        self.assertNotIn("DoD [PASS] Works", report)
        status = json.loads(query(lifecycle.cmd_status, refresh=True))
        self.assertEqual(status["evidence_summary"]["verify"]["freshness"], "fresh")
        self.assertEqual(status["latest_review"]["round"], 2)
        (self.repo / "README.md").write_text("manual revision\n")
        self.assertEqual(json.loads(query(lifecycle.cmd_diff, stat=True))["changed_files"], ["README.md"])
        self.assertIn("+manual revision", query(lifecycle.cmd_diff, stat=False))
        report = query(lifecycle.cmd_report, refresh=True)
        self.assertIn("DoD [PASS] Works", report)
        self.assertIn("stale", report)
        snapshot.unlink()
        status = json.loads(query(lifecycle.cmd_status, refresh=True))
        self.assertEqual(status["evidence_summary"]["review"]["freshness"], "unknown")
        self.repo.rename(self.tmp_path / "moved")
        status = json.loads(query(lifecycle.cmd_status, refresh=True))
        self.assertTrue(status["workspace_missing"])
        self.assertEqual(status["evidence_summary"]["verify"]["freshness"], "unknown")
        self.assertEqual((task / "state.json").read_bytes(), original)

    def test_doctor_bounds_cache_scan(self):
        self._run_init(self.repo)
        with mock.patch.object(lifecycle, "_DOCTOR_SIZE_ENTRY_LIMIT", 1):
            stats = lifecycle._collect_cache_stats(self.state_home)
        self.assertTrue(stats["size_truncated"])

    def test_environment_private_files_and_empty_scope(self):
        for scope in ("", "  ", ","):
            with self.assertRaisesRegex(SystemExit, "scope"):
                self._run_init(self.repo, scope=scope)
        with self.assertRaisesRegex(SystemExit, "overlap"):
            self._run_init(self.tmp_path)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_HOME="", XDG_CACHE_HOME=str(self.tmp_path)):
            self.assertEqual(store.get_state_root(), Path.home() / ".cache/agent-dispatch")
        with mock.patch.dict(os.environ, GIT_DIR="invalid", GIT_INDEX_FILE="wrong", GIT_COMMON_DIR="wrong"):
            self.assertEqual(git.get_git_head(self.repo), self.base)
            self.assertNotIn("GIT_INDEX_FILE", store.make_child_env("worker", "t1"))
            self.assertEqual(store.clean_git_env(keep_index=True)["GIT_INDEX_FILE"], "wrong")
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            with self.assertRaisesRegex(SystemExit, "timed out"):
                git.run_git(self.repo, ["status"], timeout=1)
        target = self.repo / "README.md"
        link = self.state_home / "link"
        link.symlink_to(target)
        with self.assertRaises(OSError):
            process._open_private_log_file(link)
        with self.assertRaises(OSError), store.acquire_lock(link, "lock"):
            self.fail("followed symlink")
        store.write_private_text(link, "safe")
        self.assertEqual(link.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.read_text(), "# Repo\n")

    def test_doctor_rejects_incomplete_schema(self):
        schema = self.tmp_path / "bad.json"
        schema.write_text('{"type":"object","properties":{}}')
        output = io.StringIO()
        with mock.patch.object(store, "REVIEW_SCHEMA_PATH", schema), \
                mock.patch.object(store, "resolve_bin", return_value=None), redirect_stdout(output):
            lifecycle.cmd_doctor(argparse.Namespace())
        self.assertFalse(json.loads(output.getvalue())["schemas"]["review"]["valid"])

    def test_doctor_project_high_permission_warning(self):
        config = self.tmp_path / ".claude/settings.local.json"
        config.parent.mkdir()
        config.write_text('{"permissions":{"defaultMode":"bypassPermissions"}}')
        args = argparse.Namespace(cwd=self.tmp_path)
        output = io.StringIO()
        with mock.patch.object(store, "resolve_bin", return_value=None), redirect_stdout(output):
            lifecycle.cmd_doctor(args)
        report = json.loads(output.getvalue())
        self.assertEqual(report["claude_default_permission_mode"], "bypassPermissions")
        self.assertTrue(any("bypassPermissions" in warning for warning in report["warnings"]))

    def test_fail_fast_validation_and_init_cwd_lock(self) -> None:
        repo = self.tmp_path / "repo_val"
        repo.mkdir()
        _init_git_repo(repo)

        with self.assertRaises(SystemExit):
            self._run_init(repo, task_id="bad-scope", scope="docs/[z-a].md")
        self.assertFalse((self.state_home / "bad-scope").exists())

        with self.assertRaises(SystemExit) as ctx_ref:
            args = argparse.Namespace(
                allow_nested=True, cwd=str(repo), title="t", spec="s", spec_file=None,
                scope=None, kind="code", task_id="bad-ref", worker="claude",
                reviewer="codex", worktree=True, base_ref="-evil",
            )
            lifecycle.cmd_init(args)
        self.assertIn("Invalid --base-ref", str(ctx_ref.exception))

        with store.cwd_lock(repo, shared=False):
            with self.assertRaises(SystemExit) as ctx_lock:
                self._run_init(repo, task_id="lock-blocked")
            self.assertIn("locked", str(ctx_lock.exception))

    def test_doctor_neutral_session_and_overlap_check(self) -> None:
        args = argparse.Namespace(cwd=str(self.tmp_path))
        output = io.StringIO()
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="sess-123"), \
                mock.patch.object(store, "resolve_bin", return_value=None), redirect_stdout(output):
            lifecycle.cmd_doctor(args)
        report = json.loads(output.getvalue())
        self.assertNotIn("magpie", report["tools"])
        self.assertFalse(report["state_root_is_default"])
        self.assertTrue(report["state_root_overlaps_workspace"])
        self.assertEqual(report["session"], {
            "detected": True, "source": "AGENT_DISPATCH_SESSION_ID", "session_id": "sess-123",
        })
        self.assertTrue(any("state_root_overlaps_workspace" in w for w in report["warnings"]))

    def test_alias_cache_overlap_and_worktree_subdirectory(self):
        alias = self.repo.with_name("REPO")
        if not alias.exists():
            alias.symlink_to(self.repo, target_is_directory=True)
        cache = alias / "new" / "cache"
        with mock.patch.dict(os.environ, AGENT_DISPATCH_HOME=str(cache)), \
                mock.patch.object(store, "resolve_bin", return_value=None), redirect_stdout(io.StringIO()) as output:
            lifecycle.cmd_doctor(argparse.Namespace(cwd=str(self.repo / "app")))
            self.assertTrue(json.loads(output.getvalue())["state_root_overlaps_workspace"])
            with self.assertRaisesRegex(SystemExit, "overlap"):
                self._run_init(self.repo / "app", worktree=True)
            self.assertFalse(cache.exists())
        cache_alias = self.state_home.with_name("STATE_HOME")
        if not cache_alias.exists():
            cache_alias.symlink_to(self.state_home, target_is_directory=True)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_HOME=str(cache_alias / "nested")):
            result = self._run_init(alias / "app", worktree=True)
        self.assertTrue(Path(result["cwd"]).samefile(Path(result["worktree"]["path"]) / "app"))

    def test_report_includes_evidence_warnings_and_totals(self) -> None:
        info = self._run_init(self.repo)
        task = store.load_state("t1")
        snap = Path(info["task_dir"]) / "snap.json"
        snap.write_text(json.dumps(task["baseline"]))
        obs = dict(pre_snapshot=str(snap), post_snapshot=str(snap), coverage="full",
                   audit_complete=True, touched_files=[], out_of_scope_files=[], unexpected_edits=[])
        task["rounds"] = [
            dict(round=1, role="verify", status="completed", outcome="PASS", duration_sec=1.5,
                 warnings=["zero_tests: verify command 1 reported zero tests"], observation=obs),
            dict(round=2, role="review", status="completed", outcome="PASS", duration_sec=2.25,
                 cost_usd=0.05, models_used=["test-model"], schema_valid=True,
                 warnings=["verdict_inconsistency: verdict=PASS despite 1 FAIL dod_checks item(s)"],
                 observation=obs),
        ]
        store.save_state(task)
        output = io.StringIO()
        with redirect_stdout(output):
            lifecycle.cmd_report(argparse.Namespace(task_id="t1", refresh=False))
        text = output.getvalue()
        self.assertIn("**Totals**: rounds=2, duration=3.75s, cost=$0.05, models=test-model", text)
        header = text.split("## Verify Rounds", 1)[0]
        self.assertIn("zero_tests: verify command 1 reported zero tests", header)
        self.assertIn("verdict_inconsistency: verdict=PASS despite 1 FAIL dod_checks item(s)", header)
        # L2: partial cost and duration counts labeled clearly
        task["rounds"].append(
            dict(round=3, role="work", status="interrupted", outcome="ERROR", duration_sec=None,
                 cost_usd=None, observation=obs),
        )
        store.save_state(task)
        out2 = io.StringIO()
        with redirect_stdout(out2):
            lifecycle.cmd_report(argparse.Namespace(task_id="t1", refresh=False))
        text2 = out2.getvalue()
        self.assertIn("duration=3.75s (2/3 rounds)", text2)
        self.assertIn("cost=$0.05 (1/2 agent rounds)", text2)

    def test_reconcile_dead_live_and_unknown_child_pgid(self) -> None:
        import signal
        import sys
        from dispatch_lib import process, progress

        self._run_init(self.repo, task_id="rec")
        task = store.load_state("rec")
        pre = Path(store.task_dir_for("rec")) / "work-r1-pre.json"
        pre.write_text(json.dumps(task["baseline"]))
        record = dict(
            task_id="rec", round=1, role="work", agent="codex", status="running", outcome=None,
            started_at="2026-12-14T08:00:00Z", child_seq=1,
            observation={"pre_snapshot": str(pre), "audit_complete": False},
            warnings=[],
        )
        task["rounds"] = [record]
        store.save_state(task)

        def call_reconcile(*, terminate=False, confirm=False, failure=False):
            buf = io.StringIO()
            ns = argparse.Namespace(
                task_id="rec", allow_nested=True, terminate_child=terminate, confirm_stopped=confirm,
            )
            with redirect_stdout(buf):
                if failure:
                    with self.assertRaises(SystemExit):
                        lifecycle.cmd_reconcile(ns)
                else:
                    lifecycle.cmd_reconcile(ns)
            return json.loads(buf.getvalue())

        # Busy lock rejects reconcile
        with store.task_lock("rec"):
            with self.assertRaises(store.LockContentionError):
                call_reconcile(confirm=True)

        # Missing child_pgid requires --confirm-stopped
        self.assertEqual(call_reconcile(failure=True)["reason"], "child_status_unknown")

        # Live orphaned child_pgid (reparented when launcher exits, matching real SIGKILL)
        launcher = (
            "import subprocess, sys; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
            "start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "print(p.pid, flush=True)"
        )
        orphan_pid = int(subprocess.check_output([sys.executable, "-c", launcher], text=True).strip())
        try:
            lstart = process.pgid_lstart(orphan_pid)
            self.assertTrue(lstart)
            # H6: mismatched lstart refuses to terminate (PGID reuse protection)
            progress.write(record, "agent_running", 30, child_pgid=orphan_pid, child_seq=1, child_lstart="BAD LSTART")
            self.assertEqual(call_reconcile(terminate=True, failure=True)["reason"], "child_identity_mismatch")
            # M1: two running rounds with --confirm-stopped still refuse when matched child_pgid is alive
            task_multi = store.load_state("rec")
            task_multi["rounds"].append(dict(
                task_id="rec", round=2, role="verify", agent=None, status="running", outcome=None,
                started_at="2026-12-14T08:30:00Z", observation={"audit_complete": False}, warnings=[],
            ))
            store.save_state(task_multi)
            progress.write(record, "agent_running", 30, child_pgid=orphan_pid, child_seq=1, child_lstart=lstart)
            self.assertEqual(call_reconcile(confirm=True, failure=True)["reason"], "child_group_still_alive")
            # Restore single running round and terminate cleanly
            store.save_state(task)
            self.assertEqual(call_reconcile(failure=True)["reason"], "child_group_still_alive")
            (self.repo / "partial.txt").write_text("left behind")
            res = call_reconcile(terminate=True)
            self.assertTrue(res["reconciled"])
            self.assertEqual(res["reconciled_rounds"], [1])
            self.assertEqual(res["terminated_child_pgid"], orphan_pid)
        finally:
            try:
                os.killpg(orphan_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        updated = store.load_state("rec")
        r1 = updated["rounds"][0]
        self.assertEqual(r1["status"], "interrupted")
        self.assertEqual(r1["error_kind"], "reconciled")
        self.assertFalse(r1["observation"]["audit_complete"])
        self.assertEqual(r1["observation"]["touched_files"], ["partial.txt"])
        self.assertEqual(progress.read(updated)["stage"], "finished")

        # Dead child_pgid with matching child_seq reconciles automatically without flags
        task2 = store.load_state("rec")
        dead_rec = dict(record, round=2, started_at="2026-12-14T09:00:00Z", status="running", child_seq=1,
                        observation={"pre_snapshot": str(pre), "audit_complete": False}, warnings=[])
        task2["rounds"].append(dead_rec)
        store.save_state(task2)
        progress.write(dead_rec, "agent_running", 30, child_pgid=orphan_pid, child_seq=1)
        res2 = call_reconcile()
        self.assertTrue(res2["reconciled"])
        self.assertEqual(res2["reconciled_rounds"], [2])
        self.assertIsNone(res2["terminated_child_pgid"])

        # H7: stale child_seq in progress.json refuses automatic reconcile until --confirm-stopped
        task3 = store.load_state("rec")
        stale_seq_rec = dict(record, round=3, started_at="2026-12-14T10:00:00Z", status="running", child_seq=2,
                             observation={"pre_snapshot": str(pre), "audit_complete": False}, warnings=[])
        task3["rounds"].append(stale_seq_rec)
        store.save_state(task3)
        progress.write(stale_seq_rec, "agent_running", 30, child_pgid=orphan_pid, child_seq=1)
        self.assertEqual(call_reconcile(failure=True)["reason"], "child_status_unknown")
        self.assertTrue(call_reconcile(confirm=True)["reconciled"])

    def test_doctor_handles_missing_git_gracefully(self) -> None:
        args = argparse.Namespace(cwd=str(self.repo))
        output = io.StringIO()
        with mock.patch.object(git, "is_git_repo", side_effect=FileNotFoundError("git missing")), \
                mock.patch.object(store, "resolve_bin", return_value=None), redirect_stdout(output):
            lifecycle.cmd_doctor(args)
        report = json.loads(output.getvalue())
        self.assertFalse(report["state_root_overlaps_workspace"])
        self.assertTrue(any("git_repo_check_unavailable" in w for w in report["warnings"]))


class TestCLI(DispatchTestBase):
    def test_round_timeouts_must_be_positive(self):
        parser = cli.build_parser()
        for command in ("work", "review", "rework", "verify"):
            args = [command, "task"] + (["--cmd", "true"] if command == "verify" else [])
            for value in ("0", "-1"):
                with self.subTest(command=command, value=value), redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit):
                    parser.parse_args([*args, "--timeout", value])
            self.assertEqual(parser.parse_args([*args, "--timeout", "1"]).timeout, 1)

    def test_closed_stdout_and_interrupt_exit_codes(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        with os.fdopen(write_fd, "wb") as writer:
            result = subprocess.run([sys.executable, str(store.SKILL_DIR / "scripts" / "dispatch.py"), "list"],
                                    stdout=writer, stderr=subprocess.PIPE)
        self.assertEqual((result.returncode, result.stderr), (141, b""))
        with mock.patch.object(sys, "argv", ["dispatch", "list"]), \
                mock.patch.object(cli, "cmd_list", side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as exc:
            cli.main()
        self.assertEqual(exc.exception.code, 130)
