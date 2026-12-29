from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import delivery, state as store, workspace, worktree


class TestCleanupPreview(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        self.base = _init_git_repo(self.repo)

    def _init_wt(self, task_id: str = "t1") -> tuple[Path, Path]:
        info = self._run_init(self.repo, task_id=task_id, worktree=True)
        return Path(info["cwd"]), Path(info["task_dir"])

    def _apply(self, task_id: str = "t1") -> dict:
        args = argparse.Namespace(task_id=task_id, allow_nested=True, dry_run=False,
                                  allow_out_of_scope=False)
        out = io.StringIO()
        with redirect_stdout(out):
            delivery.cmd_apply(args)
        return json.loads(out.getvalue())

    def _preview(self, task_id: str = "t1", *, force: bool = False, purge: bool = False,
                 expect_exit: bool = False) -> dict:
        args = argparse.Namespace(task_id=task_id, allow_nested=True, dry_run=True,
                                  force=force, purge=purge)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            if expect_exit:
                with self.assertRaises(SystemExit) as raised:
                    delivery.cmd_cleanup(args)
                self.assertEqual(raised.exception.code, 1)
            else:
                delivery.cmd_cleanup(args)
        return json.loads(out.getvalue())

    def _state_bytes(self, task_id: str) -> bytes:
        return (store.task_dir_for(task_id) / "state.json").read_bytes()

    def _object_files(self) -> dict[str, int]:
        objects = self.repo / ".git" / "objects"
        return {str(path.relative_to(objects)): path.stat().st_mtime_ns
                for path in objects.rglob("*") if path.is_file()}

    def _forbid_remove_git(self):
        real = workspace.run_git
        calls = []

        def wrapper(repo, args, **kwargs):
            calls.append(list(args))
            if args[:2] == ["worktree", "remove"]:
                self.fail("dry-run must not call git worktree remove")
            return real(repo, args, **kwargs)

        return mock.patch.object(workspace, "run_git", side_effect=wrapper), calls

    def test_preview_cleanable_reuses_checks_without_mutations(self):
        root, tdir = self._init_wt()
        state_before = self._state_bytes("t1")
        tdir_before = sorted(path.name for path in tdir.iterdir())
        index = worktree._git_path(root, "index")
        index_before = index.read_bytes()
        objects_before = self._object_files()
        head_before = _git(root, "rev-parse", "HEAD").stdout

        patched, calls = self._forbid_remove_git()
        with patched:
            res = self._preview()

        self.assertTrue(res["dry_run"])
        self.assertEqual(res["status"], "cleanable")
        self.assertTrue(res["cleanable"])
        self.assertTrue(res["would_remove_worktree"])
        self.assertFalse(res["worktree_removed"])
        self.assertFalse(res["artifacts_purged"])
        self.assertTrue(res["had_worktree"])
        self.assertEqual(res["worktree_path"], str(tdir / "worktree"))
        self.assertTrue(res["reason"])
        self.assertTrue(root.exists())
        self.assertEqual(self._state_bytes("t1"), state_before)
        self.assertEqual(sorted(path.name for path in tdir.iterdir()), tdir_before)
        self.assertEqual(index.read_bytes(), index_before)
        self.assertEqual(self._object_files(), objects_before)
        self.assertEqual(_git(root, "rev-parse", "HEAD").stdout, head_before)
        self.assertFalse(store.load_state("t1")["worktree"]["cleaned"])
        self.assertFalse(any(call[:2] == ["worktree", "remove"] for call in calls))

    def test_preview_delivered_dirty_worktree_reports_dirty_details(self):
        root, tdir = self._init_wt("wt-dirty")
        (root / "README.md").write_text("# Updated\n", encoding="utf-8")
        (root / "new_file.py").write_text("x = 1\n", encoding="utf-8")
        applied = self._apply("wt-dirty")
        self.assertTrue(applied["applied"])
        state_before = self._state_bytes("wt-dirty")
        index = worktree._git_path(root, "index")
        index_before = index.read_bytes()
        objects_before = self._object_files()

        patched, _ = self._forbid_remove_git()
        with patched, mock.patch.object(worktree, "ignored_cleanup_details",
                                        wraps=worktree.ignored_cleanup_details) as ignored, \
                mock.patch.object(workspace, "observe_workspace", wraps=workspace.observe_workspace) as observe:
            res = self._preview("wt-dirty")
        for scan in (ignored, observe):
            scan.assert_called_once()
            self.assertTrue(root.samefile(scan.call_args.args[0]))

        self.assertEqual(res["status"], "cleanable")
        self.assertTrue(res["cleanable"])
        self.assertTrue(res["would_remove_worktree"])
        self.assertFalse(res["worktree_removed"])
        self.assertTrue(res["verified_delivered_dirty"])
        self.assertIn("README.md", res["dirty_files"])
        self.assertIn("new_file.py", res["dirty_files"])
        self.assertGreaterEqual(res["dirty_file_count"], 2)
        self.assertTrue(root.exists())
        self.assertTrue(tdir.exists())
        self.assertEqual((root / "README.md").read_text(), "# Updated\n")
        self.assertEqual(self._state_bytes("wt-dirty"), state_before)
        self.assertEqual(index.read_bytes(), index_before)
        self.assertEqual(self._object_files(), objects_before)
        self.assertFalse(store.load_state("wt-dirty")["worktree"]["cleaned"])

    def test_preview_reports_ignored_files_details(self):
        (self.repo / ".gitignore").write_text("cache/\n")
        _git(self.repo, "add", ".gitignore")
        _git(self.repo, "commit", "-m", "gitignore")
        root, _ = self._init_wt("wt-ign")
        (root / "cache").mkdir()
        (root / "cache" / "keep.bin").write_text("data")
        before = self._state_bytes("wt-ign")

        patched, _ = self._forbid_remove_git()
        with patched:
            res = self._preview("wt-ign", expect_exit=True)

        self.assertEqual(res["status"], "refused")
        self.assertFalse(res["cleanable"])
        self.assertFalse(res["would_remove_worktree"])
        self.assertFalse(res["worktree_removed"])
        self.assertIn("ignored", res["error"])
        self.assertEqual(res["reason"], res["error"])
        self.assertEqual(res["ignored_file_count"], 1)
        self.assertIn("cache/", res["ignored_files"])
        self.assertTrue(root.exists())
        self.assertEqual((root / "cache" / "keep.bin").read_text(), "data")
        self.assertEqual(self._state_bytes("wt-ign"), before)

    def test_preview_committed_delivery_is_cleanable(self):
        root, _ = self._init_wt("wt-commit")
        (root / "README.md").write_text("# Committed\n", encoding="utf-8")
        _git(root, "commit", "-am", "deliverable")
        applied = self._apply("wt-commit")
        self.assertTrue(applied["applied"])
        state_before = self._state_bytes("wt-commit")

        patched, _ = self._forbid_remove_git()
        with patched:
            res = self._preview("wt-commit")

        self.assertEqual(res["status"], "cleanable")
        self.assertTrue(res["cleanable"])
        self.assertFalse(res["worktree_removed"])
        self.assertTrue(root.exists())
        self.assertEqual(self._state_bytes("wt-commit"), state_before)

    def test_preview_refuses_legacy_dirty_missing_fingerprints(self):
        root, _ = self._init_wt("wt-legacy")
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply("wt-legacy")
        for key in ("applied_index_tree", "applied_observation_sha256"):
            state = store.load_state("wt-legacy")
            state["worktree"].pop(key, None)
            store.save_state(state)
            before = self._state_bytes("wt-legacy")
            index = worktree._git_path(root, "index")
            index_before = index.read_bytes()
            patched, _ = self._forbid_remove_git()
            with patched:
                res = self._preview("wt-legacy", expect_exit=True)
            self.assertEqual(res["status"], "refused")
            self.assertFalse(res["cleanable"])
            self.assertFalse(res["would_remove_worktree"])
            self.assertFalse(res["worktree_removed"])
            self.assertIn("missing saved delivery fingerprints", res["error"])
            self.assertEqual(res["reason"], res["error"])
            self.assertIn("README.md", res["dirty_files"])
            self.assertGreaterEqual(res["dirty_file_count"], 1)
            self.assertTrue(root.exists())
            self.assertEqual((root / "README.md").read_text(), "# Delivered\n")
            self.assertEqual(self._state_bytes("wt-legacy"), before)
            self.assertEqual(index.read_bytes(), index_before)
            self.assertFalse(store.load_state("wt-legacy")["worktree"]["cleaned"])

    def test_preview_refuses_post_delivery_changes(self):
        root, _ = self._init_wt("wt-changed")
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply("wt-changed")
        (root / "README.md").write_text("# Tampered\n", encoding="utf-8")
        state_before = self._state_bytes("wt-changed")

        patched, _ = self._forbid_remove_git()
        with patched:
            res = self._preview("wt-changed", expect_exit=True)

        self.assertEqual(res["status"], "refused")
        self.assertFalse(res["cleanable"])
        self.assertFalse(res["worktree_removed"])
        self.assertIn("changed after delivery", res["error"])
        self.assertIn("README.md", res["dirty_files"])
        self.assertTrue(root.exists())
        self.assertEqual((root / "README.md").read_text(), "# Tampered\n")
        self.assertEqual(self._state_bytes("wt-changed"), state_before)
        self.assertFalse(store.load_state("wt-changed")["worktree"]["cleaned"])

        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        _git(root, "commit", "-am", "post-delivery commit")
        res_head = self._preview("wt-changed", expect_exit=True)
        self.assertEqual(res_head["status"], "refused")
        self.assertIn("changed after delivery", res_head["error"])
        self.assertTrue(root.exists())

    def test_preview_reports_not_worktree_already_cleaned_and_missing(self):
        self._run_init(self.repo, task_id="plain")
        plain_before = self._state_bytes("plain")
        res_plain = self._preview("plain")
        self.assertEqual(res_plain["status"], "not_worktree")
        self.assertTrue(res_plain["cleanable"])
        self.assertFalse(res_plain["had_worktree"])
        self.assertFalse(res_plain["would_remove_worktree"])
        self.assertFalse(res_plain["worktree_removed"])
        self.assertEqual(self._state_bytes("plain"), plain_before)
        self.assertTrue(store.task_dir_for("plain").exists())

        root, tdir = self._init_wt("done")
        with redirect_stdout(io.StringIO()):
            delivery.cmd_cleanup(argparse.Namespace(
                task_id="done", allow_nested=True, dry_run=False, force=False, purge=False))
        done_before = self._state_bytes("done")
        patched, _ = self._forbid_remove_git()
        with patched:
            res_done = self._preview("done")
        self.assertEqual(res_done["status"], "already_cleaned")
        self.assertTrue(res_done["cleanable"])
        self.assertTrue(res_done["already_cleaned"])
        self.assertFalse(res_done["would_remove_worktree"])
        self.assertFalse(res_done["worktree_removed"])
        self.assertEqual(self._state_bytes("done"), done_before)
        self.assertTrue(tdir.exists())
        self.assertFalse(root.exists())

        root.mkdir()
        res_reused = self._preview("done", expect_exit=True)
        self.assertEqual(res_reused["status"], "refused")
        self.assertIn("reused worktree path", res_reused["error"])
        self.assertTrue(root.exists())
        shutil.rmtree(root)

        miss_root, miss_tdir = self._init_wt("missing")
        shutil.rmtree(miss_root)
        miss_before = self._state_bytes("missing")
        res_miss = self._preview("missing", expect_exit=True)
        self.assertEqual(res_miss["status"], "missing")
        self.assertFalse(res_miss["cleanable"])
        self.assertFalse(res_miss["worktree_removed"])
        self.assertIn("missing", res_miss["error"])
        self.assertTrue(res_miss["registered"])
        self.assertEqual(self._state_bytes("missing"), miss_before)
        self.assertTrue(miss_tdir.exists())
        self.assertFalse(store.load_state("missing")["worktree"]["cleaned"])

        gone_root, gone_tdir = self._init_wt("gone")
        shutil.rmtree(gone_root)
        _git(self.repo, "worktree", "prune")
        gone_before = self._state_bytes("gone")
        res_gone = self._preview("gone")
        self.assertEqual(res_gone["status"], "missing")
        self.assertTrue(res_gone["cleanable"])
        self.assertFalse(res_gone["registered"])
        self.assertFalse(res_gone["would_remove_worktree"])
        self.assertFalse(res_gone["worktree_removed"])
        self.assertEqual(self._state_bytes("gone"), gone_before)
        self.assertFalse(store.load_state("gone")["worktree"]["cleaned"])
        self.assertTrue(gone_tdir.exists())

    def test_preview_reports_locked_unregistered_and_listing_failure(self):
        root, _ = self._init_wt("locked")
        _git(self.repo, "worktree", "lock", store.load_state("locked")["worktree"]["path"])
        before = self._state_bytes("locked")
        patched, _ = self._forbid_remove_git()
        with patched:
            res = self._preview("locked", expect_exit=True)
        self.assertEqual(res["status"], "locked")
        self.assertFalse(res["cleanable"])
        self.assertFalse(res["worktree_removed"])
        self.assertIn("locked", res["error"])
        self.assertEqual(res["locked_reason"], "")
        self.assertTrue(root.exists())
        self.assertEqual(self._state_bytes("locked"), before)

        unreg_root, _ = self._init_wt("unreg")
        real = workspace.run_git

        def hide_listing(repo, args, **kwargs):
            if list(args) == ["worktree", "list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(list(args), 0, "\0", "")
            return real(repo, args, **kwargs)

        unreg_before = self._state_bytes("unreg")
        with mock.patch.object(workspace, "run_git", side_effect=hide_listing):
            res_unreg = self._preview("unreg", expect_exit=True)
        self.assertEqual(res_unreg["status"], "unregistered")
        self.assertFalse(res_unreg["cleanable"])
        self.assertFalse(res_unreg["registered"])
        self.assertIn("not registered", res_unreg["error"])
        self.assertTrue(unreg_root.exists())
        self.assertEqual(self._state_bytes("unreg"), unreg_before)

        def fail_listing(repo, args, **kwargs):
            if list(args) == ["worktree", "list", "--porcelain", "-z"]:
                return subprocess.CompletedProcess(list(args), 128, "", "fatal: bad worktree metadata")
            return real(repo, args, **kwargs)

        with mock.patch.object(workspace, "run_git", side_effect=fail_listing):
            res_fail = self._preview("unreg", expect_exit=True)
        self.assertEqual(res_fail["status"], "refused")
        self.assertFalse(res_fail["cleanable"])
        self.assertIn("bad worktree metadata", res_fail["error"])
        self.assertTrue(unreg_root.exists())

    def test_preview_rejects_force_and_purge_combinations(self):
        root, _ = self._init_wt("flags")
        before = self._state_bytes("flags")
        for force, purge in ((True, False), (False, True), (True, True)):
            args = argparse.Namespace(task_id="flags", allow_nested=True, dry_run=True,
                                      force=force, purge=purge)
            with redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as raised:
                delivery.cmd_cleanup(args)
            self.assertNotEqual(raised.exception.code, 0)
            message = str(raised.exception)
            self.assertIn("--dry-run", message)
            self.assertIn("--force", message)
            self.assertIn("--purge", message)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(self._state_bytes("flags"), before)
            self.assertTrue(root.exists())
        with self.assertRaises(SystemExit) as raised:
            delivery.cmd_cleanup(argparse.Namespace(task_id="absent", allow_nested=True,
                                                    dry_run=True, force=True, purge=False))
        self.assertNotEqual(raised.exception.code, 0)

    def test_preview_reports_task_lock_contention(self):
        root, tdir = self._init_wt("busy")
        before = self._state_bytes("busy")
        conflict = store.LockContentionError("Task busy is currently locked by another dispatch process")
        with mock.patch.object(store, "task_lock", side_effect=conflict):
            res = self._preview("busy", expect_exit=True)
        self.assertEqual(res["status"], "locked")
        self.assertFalse(res["cleanable"])
        self.assertFalse(res["would_remove_worktree"])
        self.assertFalse(res["worktree_removed"])
        self.assertFalse(res["artifacts_purged"])
        self.assertIn("locked", res["error"])
        self.assertTrue(root.exists())
        self.assertTrue(tdir.exists())
        self.assertEqual(self._state_bytes("busy"), before)

    def test_preview_refuses_running_round_and_uncertain_delivery(self):
        root, _ = self._init_wt("running")
        task = store.load_state("running")
        task["rounds"].append(dict(round=1, role="verify", status="running", outcome=None, observation={}))
        store.save_state(task)
        before = self._state_bytes("running")
        patched, _ = self._forbid_remove_git()
        with patched:
            res = self._preview("running", expect_exit=True)
        self.assertEqual(res["status"], "refused")
        self.assertFalse(res["cleanable"])
        self.assertFalse(res["worktree_removed"])
        self.assertIn("running", res["error"])
        self.assertTrue(root.exists())
        self.assertEqual(self._state_bytes("running"), before)

        root2, _ = self._init_wt("uncertain")
        task2 = store.load_state("uncertain")
        task2["worktree"]["apply_state"] = "uncertain"
        store.save_state(task2)
        before2 = self._state_bytes("uncertain")
        res2 = self._preview("uncertain", expect_exit=True)
        self.assertEqual(res2["status"], "refused")
        self.assertFalse(res2["cleanable"])
        self.assertIn("uncertain delivery", res2["error"])
        self.assertTrue(root2.exists())
        self.assertEqual(self._state_bytes("uncertain"), before2)

    def test_preview_propagates_safety_check_exception_without_mutation(self):
        root, tdir = self._init_wt("boom")
        (root / "README.md").write_text("# Delivered\n", encoding="utf-8")
        self._apply("boom")
        before = self._state_bytes("boom")
        tdir_before = sorted(path.name for path in tdir.iterdir())
        index = worktree._git_path(root, "index")
        index_before = index.read_bytes()
        patched, _ = self._forbid_remove_git()
        with patched, mock.patch.object(workspace, "observe_workspace",
                                        side_effect=OSError("snapshot failed")):
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, "snapshot failed"):
                delivery.cmd_cleanup(argparse.Namespace(
                    task_id="boom", allow_nested=True, dry_run=True, force=False, purge=False))
        self.assertTrue(root.exists())
        self.assertEqual((root / "README.md").read_text(), "# Delivered\n")
        self.assertEqual(self._state_bytes("boom"), before)
        self.assertEqual(sorted(path.name for path in tdir.iterdir()), tdir_before)
        self.assertEqual(index.read_bytes(), index_before)
        self.assertFalse(store.load_state("boom")["worktree"]["cleaned"])

    def test_cleanup_without_dry_run_attribute_keeps_legacy_behavior(self):
        root, _ = self._init_wt("legacy-namespace")
        out = io.StringIO()
        with redirect_stdout(out):
            delivery.cmd_cleanup(argparse.Namespace(
                task_id="legacy-namespace", allow_nested=True, force=False, purge=False))
        res = json.loads(out.getvalue())
        self.assertTrue(res["worktree_removed"])
        self.assertTrue(res["had_worktree"])
        self.assertFalse(root.exists())
        self.assertTrue(store.load_state("legacy-namespace")["worktree"]["cleaned"])


if __name__ == "__main__":
    import unittest
    unittest.main()
