from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import os
import io
import json
from pathlib import Path
import subprocess
from unittest import mock

from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import lifecycle, state as store, workspace as git, process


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
