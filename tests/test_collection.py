from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from unittest import mock

if __package__:
    from .test_acceptance import BUSINESS_CHECK_CASES, save_business_checks
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from test_acceptance import BUSINESS_CHECK_CASES, save_business_checks
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import agents, cli, collection, state


class TestCollection(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()
        self.dest = self.tmp_path / "target"
        self.dest.mkdir()
        env = mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="drafts", AGENT_DISPATCH_DEPTH="0")
        env.start()
        self.addCleanup(env.stop)

    def command(self, *argv):
        opts = self.parser.parse_args(argv)
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()):
            opts.func(opts)
        return json.loads(output.getvalue())

    def group(self, task_id, *names, review=True):
        root = self.tmp_path / task_id
        root.mkdir(mode=0o700)
        self.command("init", "--cwd", str(root), "--task-id", task_id, "--title", task_id,
                     "--kind", "docs", "--git-isolated", "--scope", ",".join(names), "--spec", "New docs")
        for name in names:
            (root / name).write_text(f"{task_id} {name}", encoding="utf-8")
        if review:
            self.review(task_id)
        return root

    def review(self, task_id, check="PASS", *, after_work=False):
        payload = {
            "summary": "reviewed", "verdict": "PASS", "findings": [],
            "dod_checks": [{"criterion": "docs", "status": check, "evidence": "read the drafts"}],
            "verification": {"commands_run": [], "notes": "checked"},
        }
        reply = dict(session_id="fixture", models_used=[], exit_code=0, timed_out=False, interrupted=False,
                     output_complete=True, is_error=False, warnings=[], errors=[], usage={}, permission_denials=[],
                     cost_usd=0, structured_output=payload, result_text=json.dumps(payload))
        with mock.patch.object(state, "resolve_bin", return_value="fake"), \
                mock.patch.object(agents, "invoke_codex", return_value=reply):
            if after_work:
                self.command("work", task_id, "--agent", "codex")
            self.command("review", task_id, "--agent", "codex")

    def collect(self, *ids, digest=None):
        flags = ["--dry-run"] if digest is None else ["--expect", digest]
        return self.command("collect", *ids, "--dest", str(self.dest), *flags)

    def test_collect_multiple_groups_after_preview(self):
        source = self.group("a", "one.md", "two.md")
        self.group("b", "三.md")
        preview = self.collect("b", "a")
        self.assertFalse(list(self.dest.iterdir()))
        self.assertFalse(preview["delivered"])
        digest = preview["manifest_sha256"]
        result = self.collect("a", "b", digest=digest)
        self.assertEqual(result["manifest_sha256"], digest)
        self.assertEqual(result["delivered"], ["one.md", "two.md", "三.md"])
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), result["delivered"])
        (source / "one.md").write_text("edited later")
        self.assertEqual((self.dest / "one.md").read_text(), "a one.md")
        with self.assertRaisesRegex(SystemExit, "already exists"):
            self.collect("b")

    def test_collision_blocks_whole_batch_and_preserves_drafts(self):
        self.group("a", "one.md")
        b = self.group("b", "two.md")
        digest = self.collect("a", "b")["manifest_sha256"]
        conflict = self.dest / "two.md"
        conflict.write_text("original")
        with self.assertRaisesRegex(SystemExit, "already exists"):
            self.collect("a", "b", digest=digest)
        self.assertEqual(list(self.dest.iterdir()), [conflict])
        self.assertEqual(conflict.read_text(), "original")
        self.assertEqual((b / "two.md").read_text(), "b two.md")

    def test_refuse_duplicate_or_aliased_names_and_undeclared_entries(self):
        a = self.group("a", "guide.md")
        self.group("b", "GUIDE.md")
        with self.assertRaisesRegex(SystemExit, "Duplicate draft"):
            self.collect("a", "b")
        with self.assertRaisesRegex(SystemExit, "Duplicate task"):
            self.collect("a", "a")
        (a / "build").mkdir()
        with self.assertRaisesRegex(SystemExit, "exactly match"):
            self.collect("a")

    def test_strict_scope_and_file_type(self):
        for i, name in enumerate(("*.md", ".env", "credentials.json", "abc.key")):
            with self.subTest(name=name), self.assertRaisesRegex(SystemExit, "literal filenames"):
                self.group(f"bad{i}", name, review=False)
                self.collect(f"bad{i}")
        external = self.tmp_path / "external"
        external.write_text("unrelated")
        a = self.group("a", "one.md", review=False)
        (a / "one.md").unlink()
        (a / "one.md").symlink_to(external)
        with self.assertRaisesRegex(SystemExit, "regular file"):
            self.collect("a")
        (a / "one.md").unlink()
        os.link(external, a / "one.md")
        with self.assertRaisesRegex(SystemExit, "single link"):
            self.collect("a")

    def test_review_must_be_current_and_intact(self):
        root = self.group("a", "one.md", review=False)
        with self.assertRaisesRegex(SystemExit, "passing review"):
            self.collect("a")
        self.review("a")
        digest = self.collect("a")["manifest_sha256"]
        (root / "one.md").write_text("new version")
        with self.assertRaisesRegex(SystemExit, "passing review"):
            self.collect("a", digest=digest)
        self.review("a")
        with self.assertRaisesRegex(SystemExit, "Manifest differs"):
            self.collect("a", digest=digest)
        (state.task_dir_for("a") / "review-r2.json").write_text("{}")
        with self.assertRaisesRegex(SystemExit, "review artifact"):
            self.collect("a")
        self.assertFalse(list(self.dest.iterdir()))

    def test_unverified_needs_resolution_and_failed_checks_block(self):
        self.group("a", "one.md", review=False)
        self.review("a", check="UNVERIFIED")
        with self.assertRaisesRegex(SystemExit, "unresolved"):
            self.collect("a")
        self.command("finalize", "a", "--decision", "accepted", "--resolve", "1", "--evidence", "checked")
        self.assertTrue(self.collect("a")["dry_run"])
        self.group("b", "two.md", review=False)
        self.review("b", check="FAIL")
        with self.assertRaisesRegex(SystemExit, "inconsistent"):
            self.collect("b")

    def test_manual_notes_do_not_unlock_or_alter_collect_gate_preview(self):
        self.group("a", "one.md", review=False)
        self.review("a", check="UNVERIFIED")

        def collect_error(digest=None):
            with self.assertRaises(SystemExit) as raised:
                self.collect("a", digest=digest)
            return str(raised.exception)

        unresolved = collect_error()
        self.assertIn("unresolved", unresolved)
        confirmed = save_business_checks("a", "confirmed")
        self.assertEqual(collect_error(), unresolved)
        self.command("finalize", "a", "--decision", "accepted", "--resolve", "1", "--evidence", "checked")
        self.assertEqual(state.load_state("a")["manual_notes"], confirmed)
        save_business_checks("a")
        self.assertNotIn("manual_notes", state.load_state("a"))
        preview = self.collect("a")
        mismatch = collect_error("0" * 64)
        self.assertIn("Manifest differs", mismatch)

        for results in BUSINESS_CHECK_CASES:
            with self.subTest(results=results):
                notes = save_business_checks("a", *results)
                self.assertEqual(self.collect("a"), preview)
                self.assertEqual(collect_error("0" * 64), mismatch)
        delivered = self.collect("a", digest=preview["manifest_sha256"])
        self.assertEqual(delivered["manifest_sha256"], preview["manifest_sha256"])
        self.assertEqual((self.dest / "one.md").read_text(), "a one.md")
        self.assertEqual(state.load_state("a")["manual_notes"], notes)

    def test_verify_must_pass_without_evidence_gaps(self):
        self.group("a", "one.md")
        with self.assertRaises(SystemExit):
            self.command("verify", "a", "--readonly", "--cmd", "exit 1")
        with self.assertRaisesRegex(SystemExit, "passing verify"):
            self.collect("a")
        self.command("verify", "a", "--readonly", "--cmd", "echo Ran 0 tests")
        with self.assertRaisesRegex(SystemExit, "zero_tests"):
            self.collect("a")
        self.command("verify", "a", "--readonly", "--cmd", "test -s one.md")
        self.assertTrue(self.collect("a")["dry_run"])
        task = state.load_state("a")
        task["rounds"][-1]["output_complete"] = False
        state.save_state(task)
        with self.assertRaisesRegex(SystemExit, "verify_output_incomplete"):
            self.collect("a")

    def test_verification_before_last_work_cannot_be_silently_skipped(self):
        self.group("a", "one.md", review=False)
        self.command("verify", "a", "--readonly", "--cmd", "test -s one.md")
        self.review("a", after_work=True)
        with self.assertRaisesRegex(SystemExit, "passing verify"):
            self.collect("a")
        self.command("verify", "a", "--readonly", "--cmd", "test -s one.md")
        self.assertTrue(self.collect("a")["dry_run"])

    def test_ignored_directory_at_init_is_not_an_empty_workspace(self):
        root = self.tmp_path / "used"
        root.mkdir(mode=0o700)
        (root / "build").mkdir()
        self.command("init", "--cwd", str(root), "--task-id", "used", "--title", "used",
                     "--kind", "docs", "--git-isolated", "--scope", "one.md", "--spec", "New docs")
        (root / "build").rmdir()
        (root / "one.md").write_text("one")
        self.review("used")
        with self.assertRaisesRegex(SystemExit, "empty baseline"):
            self.collect("used")

    def test_physical_aliases_of_state_root_are_not_valid_destinations(self):
        alias = self.tmp_path / "STATE_HOME"
        if not alias.exists():
            alias.symlink_to(self.state_home, target_is_directory=True)
        self.assertTrue(collection._overlap(alias, self.state_home))
        self.group("a", "one.md")
        self.dest = alias / "a"
        self.assertTrue(collection._overlap(self.dest, self.state_home))
        self.assertTrue(collection._overlap(self.state_home, self.dest))
        with self.assertRaisesRegex(SystemExit, "overlap"):
            self.collect("a")

    def test_destination_identity_and_git_boundary(self):
        root = self.group("a", "one.md")
        digest = self.collect("a")["manifest_sha256"]
        old = self.tmp_path / "old"
        self.dest.rename(old)
        self.dest.mkdir()
        with self.assertRaisesRegex(SystemExit, "Manifest differs"):
            self.collect("a", digest=digest)
        _init_git_repo(self.dest)
        with self.assertRaisesRegex(SystemExit, "non-Git"):
            self.collect("a")
        self.dest = root
        with self.assertRaisesRegex(SystemExit, "disjoint"):
            self.collect("a")
        self.dest = self.state_home
        with self.assertRaisesRegex(SystemExit, "overlap"):
            self.collect("a")

    def test_isolation_session_and_locks(self):
        root = self.group("a", "one.md")
        self.command("init", "--cwd", str(self.dest), "--task-id", "plain",
                     "--title", "plain", "--kind", "docs", "--spec", "New docs")
        with self.assertRaisesRegex(SystemExit, "git-isolated"):
            self.collect("plain")
        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="other"), \
                self.assertRaisesRegex(SystemExit, "main session"):
            self.collect("a")
        with mock.patch.dict(os.environ, AGENT_DISPATCH_DEPTH="1"), \
                self.assertRaisesRegex(SystemExit, "nested"):
            self.collect("a")
        for lock in (state.task_lock("a"), state.cwd_lock(root), state.cwd_lock(self.dest)):
            with lock, self.assertRaises(state.LockContentionError):
                self.collect("a")

    def test_collection_rechecks_destination_owner_after_preview(self):
        self.group("a", "one.md")
        digest = self.collect("a")["manifest_sha256"]
        self.command("init", "--cwd", str(self.dest), "--task-id", "other",
                     "--title", "other", "--spec", "Other work", "--session", "other")
        with self.assertRaisesRegex(SystemExit, "reserved.*other"):
            self.collect("a", digest=digest)
        self.assertFalse(list(self.dest.iterdir()))
        self.command("finish", "other", "--session", "other")
        self.assertEqual(self.collect("a", digest=digest)["delivered"], ["one.md"])

    def test_staging_tampering_does_not_deliver_or_delete_a_replacement(self):
        self.group("a", "one.md", "two.md")
        digest = self.collect("a")["manifest_sha256"]
        stage = collection._stage
        external = self.tmp_path / "other"
        external.write_text("preserve")

        def replace_first(stack, src, staging, draft):
            info = stage(stack, src, staging, draft)
            if draft["name"] == "two.md":
                os.unlink("one.md", dir_fd=staging)
                os.symlink(external, "one.md", dir_fd=staging)
            return info

        with mock.patch.object(collection, "_stage", side_effect=replace_first), self.assertRaises(SystemExit):
            self.collect("a", digest=digest)
        self.assertFalse((self.dest / "one.md").exists())
        self.assertFalse((self.dest / "two.md").exists())
        self.assertTrue(next(self.dest.glob(".dispatch-*/one.md")).is_symlink())
        self.assertEqual(external.read_text(), "preserve")

    def test_cleanup_preserves_symlink_when_inode_is_reused(self):
        path = self.dest / "draft.md"
        path.write_text("draft")
        original = path.stat()
        path.unlink()
        path.symlink_to("replacement")
        parent = os.open(self.dest, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, parent)
        # Simulate immediate inode reuse even on filesystems that delay it.
        with mock.patch.object(os.path, "samestat", return_value=True), \
                self.assertRaisesRegex(OSError, "Preserved replaced staging entry"):
            collection._remove_owned(parent, path.name, original)
        self.assertTrue(path.is_symlink())

    def partial_delivery(self, on_link):
        digest = self.collect("a")["manifest_sha256"]
        args = self.parser.parse_args(["collect", "a", "--dest", str(self.dest), "--expect", digest])
        with mock.patch.object(os, "link", side_effect=on_link), \
                redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            args.func(args)
        result = json.loads(output.getvalue())
        self.assertEqual(result["delivered"], ["one.md"])
        return result["error"]

    def test_ancestor_becomes_git_repo_after_first_file_stops_delivery(self):
        source = self.group("a", "one.md", "two.md")
        parent = self.dest
        self.dest = parent / "manuals"
        self.dest.mkdir()
        link = os.link

        def init_ancestor(src, dst, **kwargs):
            link(src, dst, **kwargs)
            if dst == "one.md":
                _git(parent, "init")

        self.assertIn("non-Git", self.partial_delivery(init_ancestor))
        self.assertEqual(list(self.dest.iterdir()), [self.dest / "one.md"])
        self.assertEqual((source / "one.md").read_text(), "a one.md")
        self.assertEqual((source / "two.md").read_text(), "a two.md")

    def test_destination_replaced_after_first_file_stops_delivery(self):
        self.group("a", "one.md", "two.md")
        old = self.tmp_path / "old"
        link = os.link

        def replace_directory(src, dst, **kwargs):
            link(src, dst, **kwargs)
            if dst == "one.md":
                self.dest.rename(old)
                self.dest.mkdir()

        self.assertIn("Destination changed", self.partial_delivery(replace_directory))
        self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(list(old.iterdir()), [old / "one.md"])

    def test_late_collision_never_overwrites_and_reports_partial_delivery(self):
        self.group("a", "one.md", "two.md")
        link = os.link

        def concurrent_create(src, dst, **kwargs):
            if dst == "two.md":
                (self.dest / dst).write_text("other writer")
            link(src, dst, **kwargs)

        self.partial_delivery(concurrent_create)
        self.assertEqual((self.dest / "two.md").read_text(), "other writer")
        self.assertEqual(sorted(f.name for f in self.dest.iterdir()), ["one.md", "two.md"])
