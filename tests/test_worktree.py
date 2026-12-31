from __future__ import annotations

import argparse
import hashlib
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import shutil
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest import mock

if __package__:
    from .test_acceptance import BUSINESS_CHECK_CASES, save_business_checks
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from test_acceptance import BUSINESS_CHECK_CASES, save_business_checks
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import lifecycle, reporting, state as store, workspace as git, worktree


class TestWorktreeLifecycleRegressions(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        self.base = _init_git_repo(self.repo)

    def _prune(self, expect_failure=False):
        output = io.StringIO()
        with redirect_stdout(output):
            args = argparse.Namespace(
                allow_nested=True, older_than_days=0, dry_run=False,
            )
            if expect_failure:
                with self.assertRaises(SystemExit) as raised:
                    lifecycle.cmd_prune(args)
                self.assertEqual(raised.exception.code, 1)
            else:
                lifecycle.cmd_prune(args)
        return json.loads(output.getvalue())

    def test_idempotent_cleanup_and_prune_leave_refs_untouched(self):
        refs = _git(self.repo, "show-ref").stdout
        self._run_init(self.repo, worktree=True)
        state = store.load_state("t1")
        self.assertTrue(worktree.remove_worktree_resources(state)["worktree_removed"])
        self.assertTrue(store.load_state("t1")["worktree"]["cleaned"])
        with mock.patch.object(git, "run_git") as run:
            self.assertTrue(worktree.remove_worktree_resources(state, force=True)["already_cleaned"])
            self.assertEqual(self._prune()["pruned_count"], 1)
            run.assert_not_called()
        self.assertEqual(_git(self.repo, "show-ref").stdout, refs)

    def test_cleanup_preserves_unlocked_running_tasks_even_with_force_and_purge(self):
        for task_id, detached in (("in-place", False), ("detached", True)):
            info = self._run_init(self.repo, task_id=task_id, worktree=detached)
            task = store.load_state(task_id)
            task["rounds"].append(dict(round=1, role="verify", status="running", outcome=None, observation={}))
            store.save_state(task)
            for force in (False, True):
                args = argparse.Namespace(task_id=task_id, allow_nested=True, purge=True, force=force)
                with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                    lifecycle.cmd_cleanup(args)
                result = json.loads(output.getvalue())
                self.assertIn("running", result["error"])
                self.assertFalse(result["worktree_removed"])
                self.assertFalse(result["artifacts_purged"])
                self.assertTrue(Path(info["cwd"]).exists())
                self.assertEqual(store.load_state(task_id), task)

    def test_cleanup_preserves_ignored_files_until_explicit_force(self):
        (self.repo / ".gitignore").write_text("private/\n")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-m", "ignore private files")
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        ignored = root / "private" / "result"
        ignored.parent.mkdir()
        ignored.write_text("keep")
        args = argparse.Namespace(task_id="t1", allow_nested=True, purge=True, force=False)
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            lifecycle.cmd_cleanup(args)
        result = json.loads(output.getvalue())
        self.assertIn("ignored", result["error"])
        self.assertFalse(result["artifacts_purged"])
        self.assertEqual(ignored.read_text(), "keep")
        task = store.load_state("t1")
        self.assertFalse(task["worktree"]["cleaned"])
        self.assertTrue(worktree.remove_worktree_resources(task, force=True)["worktree_removed"])

    def test_cleanup_protects_dirty_and_undelivered_detached_work(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        state = store.load_state("t1")
        (root / "README.md").write_text("local changes")
        self.assertIn("dirty", worktree.remove_worktree_resources(state)["error"])
        _git(root, "commit", "-am", "pending changes")
        self.assertIn("undelivered", worktree.remove_worktree_resources(state)["error"])
        self.assertFalse(store.load_state("t1")["worktree"]["cleaned"])
        self.assertEqual((root / "README.md").read_text(), "local changes")
        self.assertTrue(worktree.remove_worktree_resources(state, force=True)["worktree_removed"])
        self.assertFalse(root.exists())

    def test_cleanup_protects_uncertain_and_mismatched_delivery(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        state = store.load_state("t1")
        tree = state["worktree"]
        for phase in ("applying", "uncertain"):
            tree["apply_state"] = phase
            self.assertIn("error", worktree.remove_worktree_resources(state))
        tree.update(apply_state="applied", applied=True, applied_worktree_head=self.base,
                    applied_tree_fingerprint="0" * 40)
        self.assertIn("error", worktree.remove_worktree_resources(state))
        tree["applied_tree_fingerprint"] = _git(root, "rev-parse", "HEAD^{tree}").stdout.strip()
        self.assertTrue(worktree.remove_worktree_resources(state)["worktree_removed"])
        root.mkdir()
        self.assertIn("error", worktree.remove_worktree_resources(state, force=True))
        self.assertTrue(root.exists())

    def test_existing_task_is_never_replaced(self):
        self._run_init(self.repo, worktree=True)
        task = store.task_dir_for("t1")
        state = task / "state.json"
        for data in (state.read_bytes(), b"{", None):
            if data is None:
                state.unlink()
            else:
                state.write_bytes(data)
            with self.assertRaisesRegex(SystemExit, "--task-id"):
                self._run_init(self.repo)
            self.assertEqual(state.read_bytes() if state.exists() else None, data)
            self.assertTrue((task / "worktree" / ".git").exists())

    def test_cleanup_rejects_unverified_and_redirected_worktrees(self):
        self._run_init(self.repo)
        state = store.load_state("t1")
        expected = store.task_dir_for("t1") / "worktree"
        target = self.tmp_path / "foreign"
        target.mkdir()
        expected.symlink_to(target)
        for path in (target, expected):
            state["worktree"] = {"path": str(path), "repo_root": str(self.tmp_path / "missing")}
            result = worktree.remove_worktree_resources(state, force=True, persist=False)
            self.assertIn("error", result)
            self.assertTrue(target.exists())
        expected.unlink()
        expected.mkdir()
        state["worktree"]["repo_root"] = str(self.repo)
        result = worktree.remove_worktree_resources(state, force=True, persist=False)
        self.assertIn("git worktree remove failed", result["error"])
        self.assertTrue(expected.exists())

    def test_git_refusal_preserves_worktree_and_task_on_rollback_and_purge(self):
        real_git = git.run_git

        def refuse_remove(repo, args, **kwargs):
            if args[:2] == ["worktree", "remove"]:
                return subprocess.CompletedProcess(args, 1, "", "locked worktree")
            return real_git(repo, args, **kwargs)

        self._run_init(self.repo, worktree=True)
        with mock.patch.object(git, "run_git", side_effect=refuse_remove), mock.patch.object(shutil, "rmtree") as purge:
            with redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                lifecycle.cmd_cleanup(argparse.Namespace(task_id="t1", purge=True, force=True, allow_nested=True))
            self.assertIn("locked worktree", json.loads(output.getvalue())["error"])
            with mock.patch.object(git, "observe_workspace", side_effect=OSError("snapshot failed")), \
                    redirect_stderr(io.StringIO()) as err, self.assertRaisesRegex(OSError, "snapshot failed"):
                self._run_init(self.repo, task_id="rollback", worktree=True)
            self.assertIn("locked worktree", err.getvalue())
            purge.assert_not_called()
        self.assertEqual(self._prune()["pruned_count"], 0)
        for task_id in ("t1", "rollback"):
            self.assertTrue((store.task_dir_for(task_id) / "worktree" / ".git").is_file())

    def _apply(self, override=False, dry=True, failure=False, task_id="t1", expect=None,
               incomplete=False, readonly=False):
        output = io.StringIO()
        args = argparse.Namespace(task_id=task_id, allow_nested=True, dry_run=dry,
                                  allow_out_of_scope=override, expect=expect,
                                  allow_incomplete_audit=incomplete, allow_readonly_edits=readonly)
        with redirect_stdout(output):
            if failure:
                with self.assertRaises(SystemExit) as raised:
                    lifecycle.cmd_apply(args)
                self.assertEqual(raised.exception.code, 1)
            else:
                lifecycle.cmd_apply(args)
        return json.loads(output.getvalue())

    def test_apply_and_cleanup_accept_apfs_task_parent_alias(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        alias = root.parent.with_name("T1") / "worktree"
        if sys.platform != "darwin" or not alias.is_dir():
            self.skipTest("requires a case-insensitive Darwin volume")
        task = store.load_state("t1")
        task["worktree"]["path"] = str(alias)
        store.save_state(task)
        (root / "README.md").write_text("change\n")
        with store.worktree_meta_lock(self.repo):
            with self.assertRaises(store.LockContentionError):
                with store.worktree_meta_lock(self.repo.with_name("REPO"), wait_sec=0):
                    self.fail("case alias bypassed the metadata lock")
        self.assertTrue(self._apply(dry=False)["applied"])
        self.assertEqual((self.repo / "README.md").read_text(), "change\n")
        preview = worktree.remove_worktree_resources(store.load_state("t1"), dry_run=True)
        self.assertTrue(preview["cleanable"], preview)
        self.assertTrue(preview["would_remove_worktree"])
        self.assertFalse(store.is_same_child_path(root.with_name("WORKTREE"), alias.parent, "worktree"))

    def test_default_apply_rejects_same_path_edits_after_patch_check(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        before = store.load_state("t1")
        run_git = git.run_git

        def edit_after_check(cwd, args, **kwargs):
            result = run_git(cwd, args, **kwargs)
            if args[0] == "apply" and "--check" in args and not result.returncode:
                (root / "README.md").write_text("mutated\n")
            return result

        for dry in (True, False):
            (root / "README.md").write_text("incoming\n")
            with self.subTest(dry=dry), mock.patch.object(git, "run_git", side_effect=edit_after_check):
                result = self._apply(dry=dry, failure=True)
                self.assertEqual(result["reason"], "worktree_changed_during_apply")
                self.assertFalse(result["live_observation_complete"])
                self.assertNotIn("preview_sha256", result)
                self.assertEqual(store.load_state("t1"), before)
                self.assertEqual((self.repo / "README.md").read_text(), "# Repo\n")

    def test_apply_preview_requires_same_patch_and_source_contents(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "new").write_text("incoming")
        (self.repo / "other").write_text("before")
        before = store.load_state("t1")
        preview = self._apply()["preview_sha256"]
        for path in (self.repo / "other", root / "new"):
            path.write_text("changed")
            result = self._apply(dry=False, expect=preview, failure=True)
            self.assertEqual(result["reason"], "preview_mismatch")
            self.assertEqual(store.load_state("t1"), before)
            self.assertFalse((self.repo / "new").exists())
            preview = self._apply()["preview_sha256"]
        self.assertTrue(self._apply(dry=False, expect=preview)["applied"])
        self.assertEqual((self.repo / "new").read_text(), "changed")

    def test_manual_notes_do_not_affect_apply_gate_preview_or_overrides(self):
        info = self._run_init(self.repo, task_id="notes-apply", scope="app/", worktree=True)
        root = Path(info["cwd"])
        (root / "README.md").write_text("manual note draft\n", encoding="utf-8")
        task = store.load_state("notes-apply")
        observation = dict(audit_complete=False, touched_files=["README.md"], out_of_scope_files=[],
                           unexpected_edits=["README.md"], coverage="full",
                           pre_snapshot=None, post_snapshot=None)
        task["rounds"] = [dict(round=1, role="verify", status="interrupted", outcome="ERROR",
                               policy={"readonly": True}, observation=observation)]
        store.save_state(task)

        def gates():
            return {
                "audit": self._apply(task_id="notes-apply", failure=True),
                "readonly": self._apply(incomplete=True, task_id="notes-apply", failure=True),
                "scope": self._apply(incomplete=True, readonly=True, task_id="notes-apply", failure=True),
                "mismatch": self._apply(incomplete=True, readonly=True, override=True,
                                        task_id="notes-apply", expect="0" * 64, failure=True),
                "preview": self._apply(incomplete=True, readonly=True, override=True, task_id="notes-apply"),
            }

        before = gates()
        self.assertEqual(before["audit"]["reason"], "audit_incomplete")
        self.assertEqual(before["readonly"]["reason"], "readonly_unexpected_edits")
        self.assertEqual(before["scope"]["reason"], "out_of_scope_files")
        self.assertEqual(before["mismatch"]["reason"], "preview_mismatch")
        preview = before["preview"]
        self.assertTrue(preview["check_passed"])
        self.assertEqual(preview["applied_overrides"], ["incomplete_audit", "readonly_edits", "out_of_scope"])
        for warning in ("override_incomplete_audit: R1", "override_readonly_edits: README.md",
                        "out_of_scope_files: README.md"):
            self.assertIn(warning, preview["warnings"])

        for results in BUSINESS_CHECK_CASES:
            with self.subTest(results=results):
                notes = save_business_checks("notes-apply", *results)
                self.assertEqual(gates(), before)

        applied = self._apply(incomplete=True, readonly=True, override=True, dry=False, task_id="notes-apply")
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["applied_overrides"], ["incomplete_audit", "readonly_edits", "out_of_scope"])
        self.assertEqual(applied["applied_patch_sha256"], preview["patch_sha256"])
        self.assertEqual((self.repo / "README.md").read_text(), "manual note draft\n")
        self.assertEqual(store.load_state("notes-apply")["manual_notes"], notes)

    def test_stdin_binary_delivery_and_clean_committed_cleanup(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        data = bytes(range(256))
        (root / "binary").write_bytes(data)
        _git(root, "add", "binary")
        _git(root, "commit", "-m", "binary")
        run = git.run_git
        inputs = []

        def inspect(repo, args, **kwargs):
            if args[0] == "apply":
                self.assertEqual(args[-1], "-")
                inputs.append(kwargs["input_bytes"])
                self.assertFalse((root.parent / "worktree.patch").exists())
                if args == ["apply", "-"]:
                    tree = store.load_state("t1")["worktree"]
                    self.assertEqual(tree["apply_state"], "applying")
                    self.assertEqual(tree["apply_paths"], ["binary"])
                    self.assertEqual(tree["apply_repo_root"], str(self.repo.resolve()))
                    self.assertEqual(tree["apply_patch_sha256"], hashlib.sha256(inputs[0]).hexdigest())
            return run(repo, args, **kwargs)

        with mock.patch.object(git, "run_git", side_effect=inspect):
            self.assertTrue(self._apply(dry=False)["applied"])
        self.assertEqual(len(inputs), 3)
        self.assertTrue(all(item is inputs[0] for item in inputs))
        self.assertEqual((self.repo / "binary").read_bytes(), data)
        task = store.load_state("t1")
        tree = task["worktree"]
        self.assertEqual(tree["apply_state"], "applied")
        self.assertEqual(tree["applied_patch_sha256"], tree["apply_patch_sha256"])
        self.assertFalse((root.parent / "worktree.patch").exists())
        (root / "later").touch()
        self.assertIn("error", worktree.remove_worktree_resources(task))
        (root / "later").unlink()
        self.assertTrue(worktree.remove_worktree_resources(task)["worktree_removed"])

    def test_apply_preserves_significant_whitespace_and_strict_git_checks(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        payload = b"ABC   \n"
        (root / "fixed-width").write_bytes(payload)
        for mode in ("error", "error-all"):
            _git(self.repo, "config", "apply.whitespace", mode)
            for dry in (True, False):
                self.assertEqual(self._apply(dry=dry, failure=True)["reason"], "patch_check_failed")
                self.assertFalse((self.repo / "fixed-width").exists())
                self.assertEqual(store.load_state("t1")["worktree"]["apply_state"], "pending")

        for mode in ("fix", "strip"):
            _git(self.repo, "config", "apply.whitespace", mode)
            root = Path(self._run_init(self.repo, task_id=mode, worktree=True)["cwd"])
            (root / mode).write_bytes(payload)
            preview = self._apply(task_id=mode)
            self.assertFalse((self.repo / mode).exists())
            result = self._apply(dry=False, task_id=mode)
            self.assertEqual(result["applied_patch_sha256"], preview["patch_sha256"])
            self.assertEqual((self.repo / mode).read_bytes(), payload)

    def test_apply_warns_about_explicit_line_ending_conversions(self):
        _git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / "legacy.txt").write_bytes(b"old\r\n")
        _git(self.repo, "add", "legacy.txt")
        _git(self.repo, "commit", "-m", "existing CRLF file")
        (self.repo / ".gitattributes").write_text(
            "README.md text eol=crlf\n*.txt text=auto eol=lf\nraw.txt -text\n"
        )
        _git(self.repo, "add", ".gitattributes")
        _git(self.repo, "commit", "-m", "line endings")
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "README.md").write_bytes(b"edited\n")
        (root / "new\tfile.txt").write_bytes(b"new\r\n")
        (root / "mixed.txt").write_bytes(b"a\r\nb\n")
        (root / "raw.txt").write_bytes(b"raw\r\n")
        (root / "legacy.txt").write_bytes(b"legacy\r\n")
        (root / "binary.txt").write_bytes(b"\x00\r\n")
        (root / "aligned.txt").write_bytes(b"ok\n")
        (root / "app/main.py").unlink()
        preview = self._apply()
        self.assertFalse((self.repo / "new\tfile.txt").exists())
        applied = self._apply(dry=False)
        for result in (preview, applied):
            self.assertEqual([w for w in result["warnings"] if w.startswith("eol_")], [
                "eol_conversion: README.md (lf in worktree, eol=crlf)",
                "eol_conversion: mixed.txt (mixed in worktree, eol=lf)",
                "eol_conversion: new\tfile.txt (crlf in worktree, eol=lf)",
            ])
        self.assertEqual(applied["applied_patch_sha256"], preview["patch_sha256"])
        self.assertEqual((self.repo / "README.md").read_bytes(), b"edited\r\n")
        self.assertEqual((self.repo / "new\tfile.txt").read_bytes(), b"new\n")
        self.assertEqual((self.repo / "raw.txt").read_bytes(), b"raw\r\n")
        self.assertEqual((self.repo / "legacy.txt").read_bytes(), b"legacy\r\n")
        self.assertEqual((self.repo / "binary.txt").read_bytes(), b"\x00\r\n")

    def test_text_attributes_use_git_checkout_defaults(self):
        (self.repo / ".gitattributes").write_text("*.txt text\n*.md text=auto\nfixed.txt text eol=lf\n")
        _git(self.repo, "add", ".gitattributes")
        _git(self.repo, "commit", "-m", "text defaults")
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "new.txt").write_bytes(b"new\r\n")
        (root / "README.md").write_bytes(b"edited\n")
        (root / "fixed.txt").write_bytes(b"fixed\n")
        for auto, eol, expected in (
            ("false", "lf", "new.txt (crlf in worktree, eol=lf)"),
            ("false", "crlf", "README.md (lf in worktree, eol=crlf)"),
            ("true", "lf", "README.md (lf in worktree, eol=crlf)"),
            ("input", "lf", "new.txt (crlf in worktree, eol=lf)"),
        ):
            with self.subTest(auto=auto, eol=eol):
                _git(self.repo, "config", "core.eol", eol)
                _git(self.repo, "config", "core.autocrlf", auto)
                warnings = [w for w in self._apply()["warnings"] if w.startswith("eol_")]
                self.assertEqual(warnings, ["eol_conversion: " + expected])

    def test_unavailable_eol_check_is_advisory(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "README.md").write_text("updated\n")
        run = git.run_git

        def unavailable(repo, args, **kwargs):
            if args[:2] == ["ls-files", "--eol"]:
                return subprocess.CompletedProcess(args, 1, "", "unavailable")
            return run(repo, args, **kwargs)

        with mock.patch.object(git, "run_git", side_effect=unavailable):
            result = self._apply(dry=False)
        self.assertTrue(result["applied"])
        self.assertIn("eol_check_unavailable: git ls-files --eol failed", result["warnings"])

    def test_apply_failure_and_interruption_block_replay(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "new").write_text("new")
        run = git.run_git

        def fail(repo, args, **kwargs):
            if args == ["apply", "-"]:
                if interrupt:
                    raise KeyboardInterrupt
                return subprocess.CompletedProcess(args, 1, "", "failed")
            return run(repo, args, **kwargs)

        initial = store.load_state("t1")
        for interrupt, phase in ((True, "applying"), (False, "uncertain")):
            store.save_state(initial)
            with mock.patch.object(git, "run_git", side_effect=fail):
                if interrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        self._apply(dry=False)
                else:
                    self.assertEqual(self._apply(dry=False, failure=True)["reason"], "patch_apply_failed")
            self.assertEqual(store.load_state("t1")["worktree"]["apply_state"], phase)
            self.assertEqual(self._apply(override=True, failure=True)["reason"], "apply_state_blocked")
            self.assertFalse((root.parent / "worktree.patch").exists())

    def test_overlap_vs_committed_conflict(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "README.md").write_text("incoming")
        (self.repo / "README.md").write_text("target")
        for reason in ("dirty_overlap", "patch_check_failed"):
            self.assertEqual(self._apply(override=True, dry=False, failure=True)["reason"], reason)
            self.assertFalse((root.parent / "worktree.patch").exists())
            self.assertEqual(store.load_state("t1")["worktree"]["apply_state"], "pending")
            if reason == "dirty_overlap":
                _git(self.repo, "commit", "-am", "conflict")

    def test_running_interrupted_scope_and_advisory_outcomes(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "README.md").write_text("incoming")
        task = store.load_state("t1")
        audit = dict(audit_complete=True, touched_files=[])
        worker = dict(round=1, role="work", outcome=None, observation=dict(audit, out_of_scope_files=["README.md"]))
        task["rounds"] = [worker]
        for status, reason in (("running", "running_round_active"), ("interrupted", "audit_incomplete")):
            worker["status"] = status
            store.save_state(task)
            self.assertEqual(self._apply(override=True, failure=True)["reason"], reason)
        worker["status"] = "completed"
        task["rounds"].extend([
            dict(round=2, role="verify", status="completed", outcome="FAIL", observation=audit),
            dict(round=3, role="review", status="completed", outcome="REQUEST_CHANGES", observation=audit),
        ])
        store.save_state(task)
        self.assertEqual(self._apply(failure=True)["reason"], "worker_out_of_scope_files")
        result = self._apply(override=True, dry=False)
        self.assertTrue(result["applied"])
        for warning in ("worker_out_of_scope_files: README.md", "verify: FAIL", "review: REQUEST_CHANGES",
                        "verify R2 freshness: unknown", "review R3 freshness: unknown"):
            self.assertIn(warning, result["warnings"])

    def test_sensitive_preflight_before_object_write_and_second_check(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / ".env").write_text("private content for preflight")
        blob = _git(root, "hash-object", ".env").stdout.strip()
        for committed in (False, True):
            if committed:
                _git(root, "add", ".env")
                _git(root, "commit", "-m", "fixture")
            with mock.patch.object(shutil, "copyfile", side_effect=AssertionError):
                self.assertEqual(self._apply(override=True, failure=True)["reason"], "sensitive_files_in_patch")
            if not committed:
                self.assertNotEqual(git.run_git(self.repo, ["cat-file", "-e", blob]).returncode, 0)
        run = git.run_git

        def hide_committed(repo, args, **kwargs):
            if "--name-only" in args and "--cached" not in args:
                return subprocess.CompletedProcess(args, 0, "", "")
            return run(repo, args, **kwargs)

        with mock.patch.object(git, "run_git", side_effect=hide_committed), \
                mock.patch.object(worktree, "_read_patch", side_effect=AssertionError):
            self.assertEqual(self._apply(override=True, failure=True)["reason"], "sensitive_files_in_patch")

    def test_read_patch_drains_and_bounds_stderr_on_failure(self):
        popen = subprocess.Popen
        script = ("import sys; sys.stderr.buffer.write(b'bad diff: \\xff' + b'x' * 200000 + b'END'); "
                  "sys.stdout.buffer.write(b'partial patch'); sys.exit(1)")

        def failing_diff(command, **kwargs):
            return popen([sys.executable, "-c", script], **kwargs)

        with mock.patch.object(subprocess, "Popen", side_effect=failing_diff), self.assertRaises(SystemExit) as raised:
            worktree._read_patch(self.repo, self.tmp_path / "index", self.base)
        message = str(raised.exception)
        self.assertIn("git diff failed in temporary index: bad diff: \ufffd", message)
        self.assertNotIn("END", message)
        self.assertNotIn("partial patch", message)
        self.assertLessEqual(len(message.split(": ", 1)[1]), 4096)

    def test_clean_filter_check_round_trips_non_utf8_paths(self):
        filename = os.fsdecode(b"file-\xff")
        listed = subprocess.CompletedProcess([], 0, filename + "\0")
        checked = subprocess.CompletedProcess([], 0, filename + "\0filter\0unspecified\0")
        with mock.patch.object(git, "run_git", side_effect=[listed, checked]) as run:
            self.assertFalse(worktree._has_clean_filters(self.repo, [filename]))
            self.assertEqual(run.call_args.kwargs["input_bytes"], b"file-\xff\0")

    def test_oversize_stream_stops_at_limit_plus_one(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        self.assertEqual(worktree.MAX_PATCH_BYTES, 10 * 1024 * 1024)
        (root / "large").write_bytes(b"a" * (worktree.MAX_PATCH_BYTES + 1024 * 1024))
        read = worktree.os.read
        total = 0

        def count_bytes(fd, size):
            nonlocal total
            block = read(fd, size)
            total += len(block)
            return block

        with mock.patch.object(worktree.os, "read", side_effect=count_bytes):
            self.assertEqual(self._apply(override=True, failure=True)["reason"], "patch_too_large")
        self.assertGreaterEqual(total, worktree.MAX_PATCH_BYTES + 1)
        self.assertLess(total, worktree.MAX_PATCH_BYTES + 65536)
        self.assertFalse((root.parent / "worktree.patch").exists())
        self.assertFalse((self.repo / "large").exists())

    def test_actual_patch_paths_config_isolation_and_sensitive_cleanup(self):
        info = self._run_init(self.repo, worktree=True)
        workspace = Path(info["cwd"])
        patch = Path(info["task_dir"]) / "worktree.patch"
        for key, value in (("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"), ("color.diff", "always")):
            _git(workspace, "config", key, value)
        stale = reporting.observe(store.load_state("t1"))
        (workspace / "README.md").write_text("edited")
        with mock.patch.object(reporting, "observe", return_value=stale):
            self.assertEqual(self._apply(failure=True)["unreported_patch_paths"], ["README.md"])
        self.assertTrue(self._apply()["check_passed"])
        built = worktree.build_worktree_patch(workspace, self.base, Path(info["task_dir"]))
        self.assertIn(b"diff --git a/README.md b/README.md", built.data)
        self.assertFalse(patch.exists())
        (workspace / ".env").write_text("private")
        self.assertEqual(self._apply(failure=True)["reason"], "sensitive_files_in_patch")
        self.assertFalse(patch.exists())
        self.assertEqual(self._apply(override=True, failure=True)["reason"], "sensitive_files_in_patch")
        self.assertEqual(self._apply(override=True, dry=False, failure=True)["reason"], "sensitive_files_in_patch")
        self.assertFalse((self.repo / ".env").exists())
        self.assertFalse(patch.exists())

    def test_apply_incomplete_audit_and_readonly_edits_survive_later_work(self):
        info = self._run_init(self.repo, worktree=True)
        (Path(info["cwd"]) / "README.md").write_text("worker rewrite")
        state = store.load_state("t1")
        observation = dict(audit_complete=True, touched_files=["README.md"], out_of_scope_files=[],
                           unexpected_edits=[], coverage="full", pre_snapshot=None, post_snapshot=None)
        worker = dict(round=2, role="work", status="completed", outcome=None, observation=observation)
        for role, key in (("review", "reviewer_unexpected_code_edits"), ("verify", "verify_unexpected_code_edits")):
            rejected = dict(round=1, role=role, status="failed", outcome="ERROR", policy={"readonly": True},
                            observation=dict(observation, unexpected_edits=["README.md"]))
            state["rounds"] = [rejected, worker]
            store.save_state(state)
            self.assertEqual(self._apply(failure=True)[key], ["README.md"])
            self.assertEqual(self._apply(override=True, failure=True)["reason"], "readonly_unexpected_edits")
            rejected["observation"] = dict(observation, audit_complete=False)
            store.save_state(state)
            self.assertEqual(self._apply(failure=True)["reason"], "audit_incomplete")
            self.assertEqual(self._apply(override=True, failure=True)["reason"], "audit_incomplete")
        self.assertEqual((self.repo / "README.md").read_text(), "# Repo\n")

    def test_cleanup_and_prune_failures_and_workspace_locks(self):
        self._run_init(self.repo)
        with self.assertRaisesRegex(SystemExit, "non-negative"):
            lifecycle.cmd_prune(argparse.Namespace(older_than_days=-1, allow_nested=True))
        with mock.patch.object(shutil, "rmtree"):
            result = self._prune(expect_failure=True)
            self.assertEqual(result["freed_bytes"], 0)
            self.assertEqual(result["failed"][0]["task_id"], "t1")
            with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()):
                lifecycle.cmd_cleanup(argparse.Namespace(task_id="t1", purge=True, force=True, allow_nested=True))

    def test_prune_missing_worktree_preserves_metadata_until_cleanup(self):
        info = self._run_init(self.repo, worktree=True)
        workspace = Path(info["cwd"])
        _git(workspace, "commit", "--allow-empty", "-m", "keep")
        _git(self.repo, "worktree", "remove", str(workspace))
        self.assertEqual(self._prune()["skipped_active_worktrees"], ["t1"])
        self.assertTrue(worktree.remove_worktree_resources(store.load_state("t1"))["worktree_removed"])
        self.assertEqual(self._prune()["pruned_count"], 1)

    def test_patch_preserves_ignored_tracked_files_and_real_index(self):
        info = self._run_init(self.repo, worktree=True)
        workspace = Path(info["cwd"])
        (workspace / ".gitignore").write_text("*.bin\n")
        (workspace / "first.bin").write_text("committed\n")
        _git(workspace, "add", "-f", ".gitignore", "first.bin")
        _git(workspace, "commit", "-m", "ignored")
        (workspace / "first.bin").write_text("modified\n")
        (workspace / "second.bin").write_text("staged\n")
        _git(workspace, "add", "-f", "second.bin")
        index = workspace / _git(workspace, "rev-parse", "--git-path", "index").stdout.strip()
        original = index.read_bytes()
        patch = worktree.build_worktree_patch(workspace, self.base, Path(info["task_dir"]))
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(set(patch.paths), {"first.bin", "second.bin", ".gitignore"})
        self.assertIn(b"+modified", patch.data)
        self.assertIn(b"+staged", patch.data)
        with mock.patch.object(git, "run_git", return_value=subprocess.CompletedProcess([], 0, "conflict", "")):
            with self.assertRaisesRegex(SystemExit, "unmerged"):
                worktree.build_worktree_patch(workspace, self.base, Path(info["task_dir"]))

    def test_patch_preserves_index_timestamp_before_staging_same_size_edits(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        index = root / _git(root, "rev-parse", "--git-path", "index").stdout.strip()
        (root / "README.md").write_text("# Edit\n")
        (root / "proof").write_text("new")
        # Separate the index timestamp from the time of the copy without waiting for a clock tick.
        os.utime(index, (1000000000, 1000000000))
        original = index.read_bytes()
        run = git.run_git
        timestamps = []

        def inspect(repo, args, **kwargs):
            if args == ["add", "-A"]:
                timestamps.append(kwargs["index"].stat().st_mtime_ns)
            return run(repo, args, **kwargs)

        with mock.patch.object(git, "run_git", side_effect=inspect):
            patch = worktree.build_worktree_patch(root, self.base, root.parent)
        self.assertEqual(timestamps, [index.stat().st_mtime_ns])
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(patch.paths, ["README.md", "proof"])
        self.assertIn(b"+# Edit", patch.data)

    def test_partial_patch_is_rejected_before_any_delivery(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "proof").write_text("new")
        partial = worktree.build_worktree_patch(root, self.base, root.parent)
        (root / "README.md").write_text("missing edit")
        (root / "untracked").touch()
        with mock.patch.object(worktree, "build_worktree_patch", return_value=partial):
            for dry, override in ((True, False), (False, True)):
                result = self._apply(override=override, dry=dry, failure=True)
                self.assertEqual(result["reason"], "patch_missing_paths")
                self.assertEqual(result["missing_patch_paths"], ["README.md", "untracked"])
                self.assertEqual(store.load_state("t1")["worktree"]["apply_state"], "pending")
                self.assertFalse((self.repo / "proof").exists())
                self.assertEqual((self.repo / "README.md").read_text(), "# Repo\n")

    def test_apply_reports_only_net_changes_when_staged_edits_cancel_out(self):
        root = Path(self._run_init(self.repo, worktree=True)["cwd"])
        (root / "README.md").write_text("staged")
        _git(root, "add", "README.md")
        (root / "README.md").write_text("# Repo\n")
        _git(root, "rm", "--cached", "app/main.py")
        (root / "proof").write_text("new")
        self.assertEqual(self._apply()["changed_files"], ["proof"])
        self.assertEqual(self._apply(dry=False)["changed_files"], ["proof"])
        self.assertEqual(store.load_state("t1")["worktree"]["applied_changed_files"], ["proof"])
        self.assertEqual(_git(root, "show", ":README.md").stdout, "staged")
        self.assertEqual(_git(root, "ls-files", "--", "app/main.py").stdout, "")
        # H1: divergent staged changes must block automatic non-force cleanup
        cleanup_res = worktree.remove_worktree_resources(store.load_state("t1"))
        self.assertIn("staged changes diverging", cleanup_res["error"])
        self.assertIn("README.md", cleanup_res["staged_divergent_files"])
        self.assertTrue((root / "proof").exists())

    def test_empty_patch_never_cleans_changed_workspace(self):
        info = self._run_init(self.repo, worktree=True)
        workspace = Path(info["cwd"])
        (workspace / "README.md").write_text("changed")
        output = io.StringIO()
        with mock.patch.object(worktree, "build_worktree_patch", return_value=worktree.Patch(b"", [], "")), \
                redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            lifecycle.cmd_apply(argparse.Namespace(task_id="t1", allow_nested=True, dry_run=False,
                                                  allow_out_of_scope=False))
        self.assertEqual(raised.exception.code, 1)
        self.assertEqual(json.loads(output.getvalue())["reason"], "patch_empty_despite_changes")
        self.assertTrue(workspace.is_dir())

    def test_subdirectory_escape_rolls_back_and_runtime_rechecks(self):
        sub = self.repo / "sub"
        sub.symlink_to(self.tmp_path, target_is_directory=True)
        _git(self.repo, "add", "sub")
        _git(self.repo, "commit", "-m", "link")
        sub.unlink()
        sub.mkdir()
        with self.assertRaisesRegex(SystemExit, "outside worktree"):
            self._run_init(sub, worktree=True)
        self.assertFalse(store.task_dir_for("t1").exists())
        info = self._run_init(self.repo, worktree=True)
        info["cwd"] = str(Path(info["cwd"]) / "sub")
        with self.assertRaisesRegex(SystemExit, "escapes"):
            store.ensure_cwd_exists(info)

    def test_cleanup_preserves_commits_after_apply(self) -> None:
        info = self._run_init(self.repo, task_id="wt-keep", scope="app/", worktree=True)
        wt_path = Path(info["cwd"])
        (wt_path / "app" / "main.py").write_text("print('applied')\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            lifecycle.cmd_apply(argparse.Namespace(
                allow_nested=True, task_id="wt-keep", dry_run=False,
                allow_out_of_scope=False,
            ))
        self.assertEqual((self.repo / "app" / "main.py").read_text(), "print('applied')\n")
        (wt_path / "app" / "main.py").write_text("print('new commit')\n", encoding="utf-8")
        _git(wt_path, "commit", "-am", "unapplied followup")
        new_head = git.get_git_head(wt_path)
        clean_err = io.StringIO()
        with redirect_stdout(clean_err), self.assertRaises(SystemExit) as ctx:
            lifecycle.cmd_cleanup(argparse.Namespace(allow_nested=True, task_id="wt-keep", force=False, purge=False))
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("error", json.loads(clean_err.getvalue()))
        self.assertEqual(git.get_git_head(wt_path), new_head)
        with redirect_stdout(io.StringIO()):
            lifecycle.cmd_cleanup(argparse.Namespace(allow_nested=True, task_id="wt-keep", force=True, purge=False))
        self.assertFalse(wt_path.exists())

    def test_patch_and_apply_git_timeouts(self) -> None:
        info = self._run_init(self.repo, task_id="wt-to", scope="app/", worktree=True)
        wt_path = Path(info["cwd"])
        tdir = Path(info["task_dir"])
        base_commit = info["worktree"]["base_commit"]
        real_run = subprocess.run

        def timeout_add(cmd, *args, **kwargs):
            if "add" in cmd:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 120))
            return real_run(cmd, *args, **kwargs)

        before = set(tdir.iterdir())
        with mock.patch.object(worktree.subprocess, "run", side_effect=timeout_add):
            with self.assertRaisesRegex(SystemExit, "timed out"):
                worktree.build_worktree_patch(wt_path, base_commit, tdir)
        self.assertEqual(set(tdir.iterdir()), before)

    def test_cleanup_without_force_succeeds_for_verified_delivered_dirty_worktree(self) -> None:
        root = Path(self._run_init(self.repo, task_id="wt-clean-dirty", worktree=True)["cwd"])
        (root / "README.md").write_text("# Updated\n", encoding="utf-8")
        (root / "new_file.py").write_text("x = 1\n", encoding="utf-8")
        applied = self._apply(dry=False, task_id="wt-clean-dirty")
        self.assertTrue(applied["applied"])
        self.assertTrue(store.load_state("wt-clean-dirty")["worktree"].get("applied_index_tree"))
        with redirect_stdout(io.StringIO()) as out:
            lifecycle.cmd_cleanup(argparse.Namespace(
                allow_nested=True, task_id="wt-clean-dirty", force=False, purge=True,
            ))
        result = json.loads(out.getvalue())
        self.assertTrue(result["worktree_removed"])
        self.assertTrue(result["artifacts_purged"])
        self.assertFalse(root.exists())
        self.assertFalse(store.task_dir_for("wt-clean-dirty").exists())
        self.assertFalse(store.task_lock_path("wt-clean-dirty").exists())

    def test_cleanup_rejects_post_apply_edits_index_change_and_sensitive_file_without_object_write(self) -> None:
        root = Path(self._run_init(self.repo, task_id="wt-post-edit", worktree=True)["cwd"])
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply(dry=False, task_id="wt-post-edit")
        # 1. File edit after apply
        (root / "README.md").write_text("# Tampered\n", encoding="utf-8")
        res = worktree.remove_worktree_resources(store.load_state("wt-post-edit"))
        self.assertIn("changed after delivery", res["error"])
        self.assertIn("README.md", res["dirty_files"])
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        # 2. Index change after apply while working tree matches delivered content
        _git(root, "add", "README.md")
        res_idx = worktree.remove_worktree_resources(store.load_state("wt-post-edit"))
        self.assertIn("index changed after delivery", res_idx["error"])
        self.assertIn("README.md", res_idx["dirty_files"])
        _git(root, "restore", "--staged", "README.md")
        # 3. Sensitive file created after apply: never hashed into repo object store
        (root / ".env").write_text("SECRET_NEVER_HASH=1\n", encoding="utf-8")
        env_blob = _git(root, "hash-object", ".env").stdout.strip()
        res_sens = worktree.remove_worktree_resources(store.load_state("wt-post-edit"))
        self.assertIn("sensitive", res_sens["error"])
        self.assertIn(".env", res_sens["dirty_files"])
        self.assertNotEqual(git.run_git(self.repo, ["cat-file", "-e", env_blob]).returncode, 0)
        (root / ".env").unlink()
        # Now matches delivered state again -> cleans without --force
        self.assertTrue(worktree.remove_worktree_resources(store.load_state("wt-post-edit"))["worktree_removed"])

    def test_cleanup_ignored_files_reports_details_and_prune_unlinks_lock(self) -> None:
        (self.repo / ".gitignore").write_text("cache/\n")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-m", "gitignore")
        root = Path(self._run_init(self.repo, task_id="wt-ign", worktree=True)["cwd"])
        (root / "cache").mkdir()
        (root / "cache" / "keep.bin").write_text("data")
        res = worktree.remove_worktree_resources(store.load_state("wt-ign"))
        self.assertIn("ignored", res["error"])
        self.assertEqual(res["ignored_file_count"], 1)
        self.assertIn("cache/", res["ignored_files"])
        self.assertTrue(worktree.remove_worktree_resources(store.load_state("wt-ign"), force=True)["worktree_removed"])
        self.assertTrue(store.task_lock_path("wt-ign").exists())
        self.assertEqual(self._prune()["pruned_count"], 1)
        self.assertFalse(store.task_lock_path("wt-ign").exists())

    def test_apply_granular_audit_overrides_and_hard_guards(self) -> None:
        root = Path(self._run_init(self.repo, task_id="wt-ovr", worktree=True)["cwd"])
        (root / "README.md").write_text("fixed\n")
        state = store.load_state("wt-ovr")
        obs = dict(audit_complete=True, touched_files=["README.md"], out_of_scope_files=[],
                   unexpected_edits=[], coverage="full", pre_snapshot=None, post_snapshot=None)
        state["rounds"] = [
            dict(round=1, role="verify", status="interrupted", outcome="ERROR", policy={"readonly": True},
                 observation=dict(obs, audit_complete=False, unexpected_edits=["README.md"])),
            dict(round=2, role="work", status="completed", outcome=None, observation=obs),
        ]
        store.save_state(state)

        def call_apply(dry=True, inc=False, ro=False, scope=False, failure=False):
            args = argparse.Namespace(
                task_id="wt-ovr", allow_nested=True, dry_run=dry,
                allow_out_of_scope=scope, allow_incomplete_audit=inc, allow_readonly_edits=ro,
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                if failure:
                    with self.assertRaises(SystemExit):
                        lifecycle.cmd_apply(args)
                else:
                    lifecycle.cmd_apply(args)
            return json.loads(buf.getvalue())

        # Default and scope-only still block
        self.assertEqual(call_apply(scope=True, failure=True)["reason"], "audit_incomplete")
        # Incomplete audit override alone still blocks readonly edits
        self.assertEqual(call_apply(inc=True, failure=True)["reason"], "readonly_unexpected_edits")
        # Partial live observation blocks even with both flags
        partial_snap = {**state["baseline"], "coverage": "partial"}
        with mock.patch.object(git, "observe_workspace", return_value=partial_snap):
            self.assertEqual(call_apply(inc=True, ro=True, failure=True)["reason"], "audit_incomplete")
        # Both flags with full live observation succeed and record overrides
        applied = call_apply(dry=False, inc=True, ro=True)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["applied_overrides"], ["incomplete_audit", "readonly_edits"])
        self.assertTrue(any(w.startswith("override_incomplete_audit: R1") for w in applied["warnings"]))
        self.assertTrue(any(w.startswith("override_readonly_edits: README.md") for w in applied["warnings"]))
        self.assertEqual(
            store.load_state("wt-ovr")["worktree"]["applied_overrides"],
            ["incomplete_audit", "readonly_edits"],
        )

    def test_cleanup_legacy_dirty_missing_fingerprints_refused(self) -> None:
        root = Path(self._run_init(self.repo, task_id="wt-legacy-fp", worktree=True)["cwd"])
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply(dry=False, task_id="wt-legacy-fp")
        for key in ("applied_index_tree", "applied_observation_sha256"):
            state = store.load_state("wt-legacy-fp")
            state["worktree"].pop(key, None)
            store.save_state(state)
            res = worktree.remove_worktree_resources(store.load_state("wt-legacy-fp"))
            self.assertIn("missing saved delivery fingerprints", res["error"])
            self.assertTrue(root.exists())

    def test_cleanup_refuses_submodule_hidden_flags_and_clean_filter(self) -> None:
        # 1. assume-unchanged index flag
        root = Path(self._run_init(self.repo, task_id="wt-flags", worktree=True)["cwd"])
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply(dry=False, task_id="wt-flags")
        _git(root, "update-index", "--assume-unchanged", "app/main.py")
        res_flag = worktree.remove_worktree_resources(store.load_state("wt-flags"))
        self.assertIn("assume-unchanged", res_flag["error"])
        _git(root, "update-index", "--no-assume-unchanged", "app/main.py")
        # 2. Raw observation digest catches direct post-delivery byte mismatch
        (root / "README.md").write_text("# Changed raw bytes\n", encoding="utf-8")
        res_obs = worktree.remove_worktree_resources(store.load_state("wt-flags"))
        self.assertIn("changed after delivery", res_obs["error"])
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        # 3. Clean filter attribute blocks automatic cleanup
        (root / ".gitattributes").write_text("*.py filter=strip\n")
        res_flt = worktree.remove_worktree_resources(store.load_state("wt-flags"))
        self.assertIn("Git-filtered", res_flt["error"])
        (root / ".gitattributes").unlink()
        self.assertTrue(worktree.remove_worktree_resources(store.load_state("wt-flags"))["worktree_removed"])
        # 4. Initialized submodule gitlink (160000) blocks automatic dirty cleanup
        sub = self.tmp_path / "subrepo"
        sub.mkdir()
        sub_head = _init_git_repo(sub)
        repo_sub = self.tmp_path / "repo_sub"
        repo_sub.mkdir()
        _init_git_repo(repo_sub)
        _git(repo_sub, "update-index", "--add", "--cacheinfo", f"160000,{sub_head},vendor")
        (repo_sub / "vendor").mkdir()
        _git(repo_sub, "commit", "-m", "add gitlink")
        wt_sub = Path(self._run_init(repo_sub, task_id="wt-sub", worktree=True)["cwd"])
        (wt_sub / "README.md").write_text("# Parent edit\n", encoding="utf-8")
        self._apply(dry=False, task_id="wt-sub")
        res_sub = worktree.remove_worktree_resources(store.load_state("wt-sub"))
        self.assertIn("submodule", res_sub["error"])
        self.assertTrue(wt_sub.exists())

    def test_worktree_repo_path_with_colon_applies_and_cleans_up(self) -> None:
        colon_repo = self.tmp_path / "repo:demo"
        colon_repo.mkdir()
        _init_git_repo(colon_repo)
        root = Path(self._run_init(colon_repo, task_id="wt-colon", worktree=True)["cwd"])
        (root / "README.md").write_text("# Colon path\n", encoding="utf-8")
        applied = self._apply(dry=False, task_id="wt-colon")
        self.assertTrue(applied["applied"])
        res = worktree.remove_worktree_resources(store.load_state("wt-colon"))
        self.assertTrue(res["worktree_removed"])
        self.assertFalse(root.exists())

    def test_apply_combined_overrides_block_unobserved_and_drifted_paths(self) -> None:
        root = Path(self._run_init(self.repo, task_id="wt-h8", worktree=True)["cwd"])
        (root / "README.md").write_text("initial\n")
        state = store.load_state("wt-h8")
        obs = dict(audit_complete=True, touched_files=["README.md"], out_of_scope_files=[],
                   unexpected_edits=[], coverage="full", pre_snapshot=None, post_snapshot=None)
        state["rounds"] = [
            dict(round=1, role="work", status="interrupted", outcome="ERROR",
                 observation=dict(obs, audit_complete=False)),
        ]
        store.save_state(state)
        stale_obs = reporting.observe(state)
        # 1. New file appears between observation and patch construction
        (root / "sneaky.txt").write_text("unobserved\n")
        args = argparse.Namespace(
            task_id="wt-h8", allow_nested=True, dry_run=True,
            allow_out_of_scope=True, allow_incomplete_audit=True, allow_readonly_edits=False,
        )
        with mock.patch.object(reporting, "observe", return_value=stale_obs):
            buf = io.StringIO()
            with redirect_stdout(buf), self.assertRaises(SystemExit):
                lifecycle.cmd_apply(args)
            res = json.loads(buf.getvalue())
        self.assertEqual(res["reason"], "audit_incomplete")
        self.assertEqual(res["unreported_patch_paths"], ["sneaky.txt"])
        # Without allow_incomplete_audit (on a complete audit), allow_out_of_scope still blocks unobserved_patch_paths
        state_ok = store.load_state("wt-h8")
        state_ok["rounds"][0]["status"] = "completed"
        state_ok["rounds"][0]["observation"]["audit_complete"] = True
        store.save_state(state_ok)
        args_scope = argparse.Namespace(
            task_id="wt-h8", allow_nested=True, dry_run=True,
            allow_out_of_scope=True, allow_incomplete_audit=False, allow_readonly_edits=False,
        )
        with mock.patch.object(reporting, "observe", return_value=stale_obs):
            buf = io.StringIO()
            with redirect_stdout(buf), self.assertRaises(SystemExit):
                lifecycle.cmd_apply(args_scope)
            res_scope = json.loads(buf.getvalue())
        self.assertEqual(res_scope["reason"], "unobserved_patch_paths")
        self.assertEqual(res_scope["unreported_patch_paths"], ["sneaky.txt"])
        store.save_state(state)
        (root / "sneaky.txt").unlink()
        # 2. Same-path edit between observation and recheck under allow_incomplete_audit
        real_build = worktree.build_worktree_patch

        def mutate_during_build(*bargs, **bkwargs):
            patch = real_build(*bargs, **bkwargs)
            (root / "README.md").write_text("mutated-after-observe\n")
            return patch

        with mock.patch.object(worktree, "build_worktree_patch", side_effect=mutate_during_build):
            buf = io.StringIO()
            with redirect_stdout(buf), self.assertRaises(SystemExit):
                lifecycle.cmd_apply(args)
            res_drift = json.loads(buf.getvalue())
        self.assertEqual(res_drift["reason"], "audit_incomplete")
        self.assertFalse(res_drift["live_observation_complete"])



class TestWorktreeAndApply(DispatchTestBase):
    def test_apply_scope_guard_dry_run_preserves_index_and_cleanup(self) -> None:
        repo = self.tmp_path / "repo_apply"
        repo.mkdir()
        _init_git_repo(repo)

        init_info = self._run_init(
            repo, task_id="wt-apply", scope="app/", worktree=True
        )
        wt_path = Path(init_info["cwd"])
        (wt_path / "app" / "main.py").write_text("print('from wt')\n", encoding="utf-8")
        (wt_path / "README.md").write_text("# Out of scope\n", encoding="utf-8")

        apply_args = argparse.Namespace(
            allow_nested=True,
            task_id="wt-apply",
            dry_run=True,
            allow_out_of_scope=False,
        )
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            with redirect_stdout(buf):
                lifecycle.cmd_apply(apply_args)
        self.assertEqual(ctx.exception.code, 1)
        err_obj = json.loads(buf.getvalue())
        self.assertEqual(err_obj["reason"], "out_of_scope_files")

        (wt_path / "README.md").write_text("# Repo\n", encoding="utf-8")
        (repo / "README.md").write_text("# Repo\nmoved head\n", encoding="utf-8")
        _git(repo, "commit", "-am", "move head")
        (repo / "staged_unrelated.txt").write_text("keep staged\n", encoding="utf-8")
        _git(repo, "add", "staged_unrelated.txt")

        buf = io.StringIO()
        dry_args = argparse.Namespace(
            allow_nested=True,
            task_id="wt-apply",
            dry_run=True,
            allow_out_of_scope=False,
        )
        with redirect_stdout(buf):
            lifecycle.cmd_apply(dry_args)
        dry_obj = json.loads(buf.getvalue())
        self.assertTrue(dry_obj["check_passed"])
        self.assertTrue(dry_obj["head_drifted"])
        self.assertTrue(any(warning.startswith("source_dirty: 1 ") for warning in dry_obj["warnings"]))
        self.assertEqual(dry_obj["changed_files"], ["app/main.py"])
        self.assertIn("main.py", dry_obj["patch_stat"])

        buf = io.StringIO()
        real_args = argparse.Namespace(
            allow_nested=True,
            task_id="wt-apply",
            dry_run=False,
            allow_out_of_scope=False,
        )
        with redirect_stdout(buf):
            lifecycle.cmd_apply(real_args)
        app_obj = json.loads(buf.getvalue())
        self.assertTrue(app_obj["applied"])
        self.assertTrue(wt_path.is_dir())
        with redirect_stdout(io.StringIO()):
            lifecycle.cmd_cleanup(argparse.Namespace(allow_nested=True, task_id="wt-apply", force=True, purge=False))
        self.assertEqual((repo / "app" / "main.py").read_text(), "print('from wt')\n")

        staged = _git(repo, "diff", "--cached", "--name-only").stdout.splitlines()
        self.assertEqual(staged, ["staged_unrelated.txt"])

        buf_st = io.StringIO()
        with redirect_stdout(buf_st):
            lifecycle.cmd_status(argparse.Namespace(task_id="wt-apply"))
        st_obj = json.loads(buf_st.getvalue())
        self.assertTrue(st_obj["workspace_missing"])
        self.assertEqual(st_obj["current_changed_files"], ["app/main.py"])

        buf_rp = io.StringIO()
        with redirect_stdout(buf_rp):
            lifecycle.cmd_report(argparse.Namespace(task_id="wt-apply"))
        self.assertIn("`app/main.py`", buf_rp.getvalue())

        with self.assertRaises(SystemExit):
            lifecycle.cmd_apply(dry_args)

    def test_cleanup_handles_deleted_source_repo_and_prune_lifecycle(self) -> None:
        repo = self.tmp_path / "repo_gone"
        repo.mkdir()
        _init_git_repo(repo)
        self._run_init(repo, task_id="wt-gone", worktree=True)
        shutil.rmtree(repo)

        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            lifecycle.cmd_cleanup(argparse.Namespace(allow_nested=True, task_id="wt-gone", force=True, purge=True))
        self.assertTrue((store.task_dir_for("wt-gone") / "worktree").is_dir())

        repo2 = self.tmp_path / "repo_prune"
        repo2.mkdir()
        _init_git_repo(repo2)
        self._run_init(repo2, task_id="recent-task")
        self._run_init(repo2, task_id="old-task")
        self._run_init(repo2, task_id="old-active-wt", worktree=True)

        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for tid in ("old-task", "old-active-wt"):
            sp = store.task_dir_for(tid) / "state.json"
            data = json.loads(sp.read_text(encoding="utf-8"))
            data["updated_at"] = old_ts
            sp.write_text(json.dumps(data), encoding="utf-8")

        buf_dry = io.StringIO()
        with redirect_stdout(buf_dry):
            lifecycle.cmd_prune(argparse.Namespace(allow_nested=True, older_than_days=7, dry_run=True))
        dry_res = json.loads(buf_dry.getvalue())
        self.assertEqual([p["task_id"] for p in dry_res["pruned"]], ["old-task"])
        self.assertIn("old-active-wt", dry_res["skipped_active_worktrees"])
        self.assertIn("recent-task", dry_res["skipped_recent"])
        self.assertTrue(store.task_dir_for("old-task").exists())

        buf_real = io.StringIO()
        with redirect_stdout(buf_real):
            lifecycle.cmd_prune(argparse.Namespace(allow_nested=True, older_than_days=7, dry_run=False))
        real_res = json.loads(buf_real.getvalue())
        self.assertEqual(real_res["pruned_count"], 1)
        self.assertFalse(store.task_dir_for("old-task").exists())
        self.assertTrue(store.task_dir_for("old-active-wt").exists())
        self.assertTrue(store.task_dir_for("recent-task").exists())

    def test_worktree_lock_decoupled_and_wait_retry(self) -> None:
        import threading

        repo = self.tmp_path / "repo_wt_lock"
        repo.mkdir()
        _init_git_repo(repo)

        with store.cwd_lock(repo, shared=False):
            wt_init = self._run_init(repo, task_id="wt-free", scope="app/", worktree=True)
            self.assertTrue(wt_init["use_worktree"])
            with redirect_stdout(io.StringIO()):
                lifecycle.cmd_cleanup(
                    argparse.Namespace(allow_nested=True, task_id="wt-free", force=True, purge=False)
                )

        lock_file = self.state_home / ".locks" / "retry-test.lock"
        ready = threading.Event()

        def _holder() -> None:
            with store.acquire_lock(lock_file, "retry-test"):
                ready.set()
                time.sleep(0.15)

        holder = threading.Thread(target=_holder)
        holder.start()
        ready.wait(timeout=2.0)
        with store.acquire_lock(lock_file, "retry-test", wait_sec=2.0):
            acquired = True
        holder.join(timeout=2.0)
        self.assertTrue(acquired)
