from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import cli, lifecycle, state as storage, workspace


class TestDetachedInit(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp_path / "repo"
        self.repo.mkdir()
        self.base = _init_git_repo(self.repo)
        self.directory = self.state_home / "t1"
        self.tree = self.directory / "worktree"

    def test_detached_state(self):
        refs = _git(self.repo, "show-ref").stdout
        info = self._run_init(self.repo / "app", worktree=True)
        self.assertEqual(_git(self.repo, "show-ref").stdout, refs)
        self.assertEqual(_git(self.tree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "HEAD")
        self.assertEqual(Path(info["cwd"]), self.tree.resolve() / "app")
        task = storage.load_state("t1")
        tree = task["worktree"]
        self.assertEqual(tree["base_commit"], self.base)
        self.assertEqual(tree["apply_state"], "pending")
        self.assertNotIn("branch", tree)
        for invalid in (None, "unknown", True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                storage.validate_state(dict(task, worktree=dict(tree, apply_state=invalid)), "t1")

    def test_removed_options(self):
        parser = cli.build_parser()
        for command in ("init --title demo --worktree --branch tmp", "work t1 --sandbox read-only",
                        "rework t1 --sandbox workspace-write"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(command.split())

    def test_before_add_only_removes_empty_directory(self):
        run = workspace.run_git

        def interrupt(repo, args, **kwargs):
            if args[0] == "cat-file":
                self.assertTrue(self.directory.is_dir())
                raise KeyboardInterrupt
            self.assertNotEqual(args[0], "worktree")
            return run(repo, args, **kwargs)

        with mock.patch.object(workspace, "run_git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self._run_init(self.repo / "app", worktree=True)
        self.assertFalse(self.directory.exists())

    def test_failed_add_preserves_site(self):
        run = workspace.run_git

        def fail_add(repo, args, **kwargs):
            if args[0] == "worktree":
                self.assertEqual(args, ["worktree", "add", "--detach", str(self.tree), self.base])
                return subprocess.CompletedProcess(args, 1, "", "add failed")
            return run(repo, args, **kwargs)

        with mock.patch.object(workspace, "run_git", side_effect=fail_add), redirect_stderr(io.StringIO()) as err:
            with self.assertRaisesRegex(SystemExit, "add failed"):
                self._run_init(self.repo, worktree=True)
        self.assertTrue(self.directory.is_dir())
        self.assertIn("git worktree list", err.getvalue())

    def test_failures_after_add_remove_once(self):
        for module, name, error in ((storage, "write_private_text", OSError()),
                                    (workspace, "observe_workspace", KeyboardInterrupt()),
                                    (storage, "save_state", SystemExit())):
            with self.subTest(name=name), mock.patch.object(module, name, side_effect=error), \
                    mock.patch.object(workspace, "run_git", wraps=workspace.run_git) as run:
                with self.assertRaises(type(error)) as raised:
                    self._run_init(self.repo, worktree=True)
                self.assertIs(raised.exception, error)
                operations = [call.args[1] for call in run.call_args_list if call.args[1][0] == "worktree"]
                self.assertEqual(operations[1:], [["worktree", "remove", str(self.tree)]])
                self.assertFalse(self.directory.exists())

    def test_save_interrupted_keeps_unknown_files(self):
        save = storage.save_state
        unknown = self.directory / "keep"

        def interrupt(task):
            save(task)
            unknown.write_text("user data")
            raise KeyboardInterrupt

        with mock.patch.object(storage, "save_state", side_effect=interrupt), redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                self._run_init(self.repo, worktree=True)
        self.assertEqual(list(self.directory.iterdir()), [unknown])

    def test_dirty_rollback_preserves_site_and_original_error(self):
        error = OSError("save failed")

        def fail_save(task):
            (self.tree / "keep").write_text("user data")
            raise error

        with mock.patch.object(storage, "save_state", side_effect=fail_save), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(OSError) as raised:
                self._run_init(self.repo, worktree=True)
        self.assertIs(raised.exception, error)
        self.assertIn(str(self.tree), err.getvalue())
        self.assertIn("git worktree list", err.getvalue())
        self.assertTrue((self.directory / "spec.md").is_file())
        self.assertEqual((self.tree / "keep").read_text(), "user data")

    def test_rollback_preserves_ignored_files(self):
        (self.repo / ".git" / "info" / "exclude").write_text("*.local\n")
        ignored = self.tree / "artifact.local"

        def fail_save(task):
            ignored.write_text("keep")
            raise OSError("save failed")

        with mock.patch.object(storage, "save_state", side_effect=fail_save), redirect_stderr(io.StringIO()) as err:
            with self.assertRaisesRegex(OSError, "save failed"):
                self._run_init(self.repo, worktree=True)
        self.assertIn("ignored", err.getvalue())
        self.assertEqual(ignored.read_text(), "keep")


class TestStateDirAndLocks(DispatchTestBase):
    def test_task_id_rejects_trailing_line_breaks(self):
        for suffix in ("\n", "\r", "\r\n"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(SystemExit, "Invalid task_id"):
                storage.validate_task_id("valid-id" + suffix)

    def test_workspace_conflict_prefilters_ineligible_tasks_before_validation(self):
        target = self.tmp_path / "project"
        target.mkdir()
        self._run_init(target)
        task = storage.load_state("t1")
        task["main_session_id"] = "other"
        for name, changes in (
            ("broken", dict(rounds=None, session_finished_round=0)),
            ("finished", dict(session_finished_round=0)),
            ("pending", dict(workspace_pending=True)),
            ("detached", dict(use_worktree=True)),
            ("same", dict(main_session_id="current")),
        ):
            directory = storage.task_dir_for(name)
            directory.mkdir()
            (directory / "state.json").write_text(json.dumps(dict(task, task_id=name, **changes)))
        storage.save_state(task)
        with mock.patch.object(storage, "validate_state", wraps=storage.validate_state) as validate:
            self.assertIsNone(storage.workspace_conflict(target, "current", task_id="t1"))
            validate.assert_not_called()
            conflict = storage.workspace_conflict(target, "current")
            self.assertIn("task t1", conflict)
            self.assertIn("session=other", conflict)
            self.assertIn(f"updated_at={task['updated_at']}", conflict)
            self.assertIn("dispatch status t1", conflict)
            validate.assert_called_once_with(task, "t1")

    def test_atomic_failure_preserves_state_and_private_modes(self):
        repo = self.tmp_path / "repo"
        repo.mkdir()
        self._run_init(repo)
        directory = self.state_home / "t1"
        path = directory / "state.json"
        original = path.read_bytes()
        task = storage.load_state("t1")
        self.assertEqual(task["state_version"], 2)
        self.assertEqual(task["rounds"], [])
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        task["title"] = "not saved"
        with mock.patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            storage.save_state(task)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(directory.glob("*.tmp")))

    def test_legacy_display_and_manual_exit(self):
        directory = self.state_home / "legacy"
        directory.mkdir()
        path = directory / "state.json"
        path.write_text(json.dumps({"worktree": {"path": "/old/tree"}}))
        with redirect_stdout(io.StringIO()) as output:
            lifecycle.cmd_list(argparse.Namespace())
        item, = json.loads(output.getvalue())
        self.assertEqual(item["status"], "[legacy v1 - unsupported]")
        self.assertEqual(item["worktree_path"], "/old/tree")
        for command in (lifecycle.cmd_status, lifecycle.cmd_cleanup, lifecycle.cmd_apply,
                        lifecycle.cmd_report, lifecycle.cmd_diff, lifecycle.cmd_resume):
            with self.subTest(command=command), self.assertRaises(SystemExit) as raised:
                command(argparse.Namespace(task_id="legacy"))
            self.assertIn(str(directory), str(raised.exception))
            self.assertIn("/old/tree", str(raised.exception))
            self.assertIn("unsupported", str(raised.exception))

    def test_prune_requires_positive_proof(self):
        repo = self.tmp_path / "repo"
        repo.mkdir()
        self._run_init(repo, task_id="recent")
        task = storage.load_state("recent")
        task["updated_at"] = "2000-01-01T00:00:00Z"
        tree = dict(path="/missing", cleaned=False, base_ref="HEAD", apply_state="pending", applied=False,
                    repo_root=str(repo), base_commit="a" * 40)
        variants = {
            "safe": {}, "legacy": {"state_version": 1}, "unsupported": {"state_version": 99},
            "invalid": {"rounds": {}}, "damaged": {}, "physical": {}, "missing": {},
            "active": dict(use_worktree=True, worktree=tree),
            "uncertain": dict(use_worktree=True, worktree=dict(tree, cleaned=1)),
            "cleaned": dict(use_worktree=True, worktree=dict(tree, cleaned=True)),
            "badtime": {"updated_at": "yesterday"}, "mismatch": {"task_id": "safe"},
        }
        for name, changes in variants.items():
            directory = self.state_home / name
            directory.mkdir()
            data = {**task, "task_id": name, **changes}
            if name == "missing":
                del data["state_version"]
            if name == "physical":
                (directory / "worktree").mkdir()
            (directory / "state.json").write_text("{" if name == "damaged" else json.dumps(data))
        with redirect_stdout(io.StringIO()):
            lifecycle.cmd_prune(argparse.Namespace(older_than_days=7, dry_run=False))
        self.assertTrue((self.state_home / "recent").exists())
        removed = {name for name in variants if not (self.state_home / name).exists()}
        self.assertEqual(removed, {"safe", "cleaned"})

    def test_ensure_dir_private_rejects_symlink(self) -> None:
        real_dir = self.tmp_path / "real"
        real_dir.mkdir()
        link_dir = self.tmp_path / "link_state"
        link_dir.symlink_to(real_dir)
        with self.assertRaises(SystemExit) as ctx:
            storage.ensure_dir_private(link_dir)
        self.assertIn("symlink", str(ctx.exception))

    def test_symlink_agent_dispatch_home_is_rejected(self) -> None:
        real_dir = self.tmp_path / "real_home"
        real_dir.mkdir()
        link_home = self.tmp_path / "link_home"
        link_home.symlink_to(real_dir)
        os.environ["AGENT_DISPATCH_HOME"] = str(link_home)
        repo = self.tmp_path / "repo_sym_home"
        repo.mkdir()
        _init_git_repo(repo)
        with self.assertRaises(SystemExit) as ctx:
            self._run_init(repo, task_id="sym-home")
        self.assertIn("symlink", str(ctx.exception))

    def test_acquire_lock_blocks_concurrent_holder_and_shared_allows_readers(self) -> None:
        lock_file = self.tmp_path / "locks" / "t.lock"
        with storage.acquire_lock(lock_file, "Task t", shared=False):
            with self.assertRaises(SystemExit) as ctx:
                with storage.acquire_lock(lock_file, "Task t", shared=False):
                    pass
            self.assertIn("locked", str(ctx.exception))

        # Multiple shared readers succeed concurrently, while exclusive writer is blocked
        with storage.acquire_lock(lock_file, "Workspace", shared=True):
            with storage.acquire_lock(lock_file, "Workspace", shared=True):
                with self.assertRaises(SystemExit) as ctx:
                    with storage.acquire_lock(lock_file, "Workspace", shared=False):
                        pass
                self.assertIn("locked", str(ctx.exception))

    def test_task_lock_lives_outside_task_dir_and_cwd_lock_unifies_repo_root(self) -> None:
        repo = self.tmp_path / "repo_lock"
        repo.mkdir()
        _init_git_repo(repo)
        self._run_init(repo / "app", task_id="sub-lock")

        expected_task_lock = self.state_home / ".locks" / "task-sub-lock.lock"
        with storage.task_lock("sub-lock"):
            self.assertTrue(expected_task_lock.exists())
            self.assertFalse((self.state_home / "sub-lock" / ".task.lock").exists())

        state = storage.load_state("sub-lock")
        # Locking repo root blocks _workspace_write_guards on a subdir task
        with storage.cwd_lock(repo, shared=False):
            with self.assertRaises(SystemExit):
                with storage._workspace_write_guards(state, Path(state["cwd"])):
                    pass

    def test_init_cleans_up_empty_tdir_on_failure_and_rejects_invalid_task_id(self) -> None:
        non_git = self.tmp_path / "not_git"
        non_git.mkdir()
        with self.assertRaises(SystemExit):
            self._run_init(non_git, task_id="fail-wt", worktree=True)
        self.assertFalse((self.state_home / "fail-wt").exists())

        with self.assertRaises(SystemExit) as ctx:
            self._run_init(non_git, task_id="中文任务")
        self.assertIn("Invalid task_id", str(ctx.exception))

    def test_recursion_guard_blocks_apply_cleanup_and_prune(self) -> None:
        old_depth = os.environ.get("AGENT_DISPATCH_DEPTH")
        os.environ["AGENT_DISPATCH_DEPTH"] = "1"
        try:
            for fn, ns in (
                (lifecycle.cmd_apply, argparse.Namespace(task_id="t1")),
                (lifecycle.cmd_cleanup, argparse.Namespace(task_id="t1")),
                (lifecycle.cmd_prune, argparse.Namespace(older_than_days=7, dry_run=True)),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    fn(ns)
                self.assertIn("nested dispatch", str(ctx.exception))
        finally:
            if old_depth is None:
                os.environ.pop("AGENT_DISPATCH_DEPTH", None)
            else:
                os.environ["AGENT_DISPATCH_DEPTH"] = old_depth


    def test_negative_depth_and_relative_home(self):
        link = self.tmp_path / "link"
        link.symlink_to(self.state_home)
        with mock.patch.dict(os.environ, AGENT_DISPATCH_DEPTH="-1", AGENT_DISPATCH_HOME=os.path.relpath(link)):
            with self.assertRaises(SystemExit):
                storage.check_recursion_guard(False)
            self.assertEqual(storage.make_child_env("worker", "t1")["AGENT_DISPATCH_DEPTH"], "1")
            root = storage.get_state_root()
            self.assertTrue(root.is_absolute() and root.is_symlink())
            with self.assertRaises(SystemExit):
                storage.ensure_dir_private(root)

    def test_lock_retries_replaced_inode(self):
        lock = self.state_home / "task-example.lock"
        original = storage.fcntl.flock

        def replace_once(fd, mode):
            original(fd, mode)
            if not moved.exists():
                lock.rename(moved)
                lock.touch()

        moved = self.state_home / "old"
        with mock.patch.object(storage.fcntl, "flock", side_effect=replace_once):
            with storage.acquire_lock(lock, "example", wait_sec=0):
                with self.assertRaises(storage.LockContentionError):
                    with storage.acquire_lock(lock, "example"):
                        self.fail("replacement inode not locked")

    def test_lock_bounds_immediate_retries_after_unlink(self):
        lock = self.state_home / "task-example.lock"
        original = storage.fcntl.flock

        def unlink_after_lock(fd, mode):
            original(fd, mode)
            if mode != storage.fcntl.LOCK_UN:
                lock.unlink()

        with mock.patch.object(storage.fcntl, "flock", side_effect=unlink_after_lock) as flock:
            with self.assertRaises(storage.LockContentionError):
                with storage.acquire_lock(lock, "example", wait_sec=0):
                    self.fail("unlinked lock accepted")
            self.assertEqual(flock.call_count, 4)  # Initial attempt plus three immediate retries.

    def test_canonical_path_recovers_existing_ancestor_and_rejects_escape(self):
        parent = self.tmp_path.resolve() / "Project"
        parent.mkdir()
        alias = parent.with_name("PROJECT")
        missing = alias / "New" / "file"
        with mock.patch.object(storage.sys, "platform", "darwin"), \
                mock.patch.object(storage.fcntl, "F_GETPATH", 50, create=True), \
                mock.patch.object(storage.fcntl, "fcntl") as getpath:
            getpath.return_value = os.fsencode(parent) + b"\0"
            # Use an existing parent on case-sensitive filesystems too.
            if not alias.exists():
                alias.mkdir()
            self.assertEqual(storage.canonical_path(missing), parent / "New" / "file")
            getpath.side_effect = OSError("unsupported")
            self.assertEqual(storage.canonical_path(missing), missing.resolve())
        (parent / "link").symlink_to(self.state_home)
        self.assertFalse(storage.is_within_dir(parent / "link" / "file", parent))
        self.assertFalse(storage.paths_overlap(parent, self.state_home))
        self.assertTrue(storage.paths_overlap(parent / "new", parent))

    def test_secret_families_and_controls(self):
        for raw in ("Bearer private", "Basic private", "Authorization: private other", "Authorization: Basic private",
                    "https://user:private@example.org/", "sk-private", "ghp_private", "gho_private", "github_pat_private",
                    "xoxb-private", "AKIAprivate", 'API_KEY="private value"', "MY_TOKEN=private", "DB_PASSWORD=private",
                    "AUTH_SECRET=private"):
            result = storage.redact_secrets(raw + "\x1b\n")
            self.assertNotIn("private", result)
            self.assertNotRegex(result, r"[\x00-\x1f]")

