from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .support import SKILL_DIR
else:
    from support import SKILL_DIR
from dispatch_lib import cli


class TestCommandReference(unittest.TestCase):
    def test_command_inventory_matches_parser(self):
        parser = cli.build_parser()
        commands = next(action.choices for action in parser._actions
                        if isinstance(action, argparse._SubParsersAction))
        self.assertEqual(len(commands), 27)
        reference = (SKILL_DIR / "references/advanced.md").read_text(encoding="utf-8")
        section = reference.split("## 命令与参数\n", 1)[1].split("\n## ", 1)[0]
        usage = section.split("```text\n", 1)[1].split("```", 1)[0]
        entries = re.split(r"^dispatch (\S+)", usage, flags=re.MULTILINE)
        self.assertCountEqual(entries[1::2], commands.keys())
        for name, entry in zip(entries[1::2], entries[2::2]):
            with self.subTest(command=name):
                options = {flag for action in commands[name]._actions if action.help != argparse.SUPPRESS
                           for flag in action.option_strings if flag.startswith("--") and flag != "--help"}
                self.assertEqual(set(re.findall(r"--[a-z][a-z-]*", entry)), options)


class IsolatedProcessTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "state"
        self.home.mkdir(mode=0o700)
        self.project = self.root / "project"
        self.project.mkdir()
        self.env = dict(os.environ, AGENT_DISPATCH_HOME=str(self.home),
                        AGENT_DISPATCH_SESSION_ID="panel-tests", AGENT_DISPATCH_DEPTH="0",
                        PYTHONDONTWRITEBYTECODE="1")
        for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "OPENCODE_SESSION_ID",
                    "ANTIGRAVITY_ROOT_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID",
                    "GHOSTTY_SURFACE_ID", "TERM_PROGRAM", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.env.pop(key, None)

    def invoke(self, *args, expected=0, stdout=subprocess.PIPE, timeout=30):
        result = subprocess.run(args, cwd=self.project, env=self.env, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
        self.assertEqual(result.returncode, expected, result.stderr.decode(errors="replace"))
        return result

    def dispatch(self, *args, **kwargs):
        return self.invoke(sys.executable, "-I", "-B", SKILL_DIR / "scripts/dispatch.py", *args, **kwargs)

    def init_task(self, task_id, session="panel-tests", title="Panel task"):
        self.dispatch("init", "--task-id", task_id, "--session", session, "--title", title, "--spec", "Test")


class TestCLIEntrypoint(IsolatedProcessTest):
    def test_logs_activity_and_raw_tail_are_read_only(self):
        self.init_task("activity")
        task = self.home / "activity"
        path = task / "state.json"
        record = json.loads(path.read_bytes())
        record["rounds"] = [dict(round=1, role="work", agent="claude", status="completed",
                                 outcome=None, observation={})]
        path.write_text(json.dumps(record), encoding="utf-8")
        events = [
            '{"type":"assistant","message":{"content":[{"type":"text","text":"checking files"}]}}',
            '{"type":"result","result":"checks passed"}',
        ]
        (task / "work-r1.stdout").write_text("\n".join(events) + "\n", encoding="utf-8")

        def snapshot():
            return {p.relative_to(task): p.read_bytes() for p in task.rglob("*") if p.is_file()}

        before = snapshot()
        lines = self.dispatch("logs", "activity").stdout.decode().splitlines()
        self.assertEqual(lines[0], "task_id=activity round=1 role=work agent=claude mode=events source=work-r1.stdout")
        self.assertEqual(lines[1:], ["[text] checking files", "[done] checks passed"])
        self.assertEqual(snapshot(), before)
        raw = self.dispatch("logs", "activity", "--round", "1", "--tail", "1", "--raw").stdout.decode().splitlines()
        self.assertIn("mode=raw", raw[0])
        self.assertEqual(raw[1:], events[-1:])
        self.assertEqual(snapshot(), before)

    def test_stats_text_filters_by_project(self):
        self.init_task("here")
        other = self.root / "other"
        other.mkdir()
        self.dispatch("init", "--cwd", other, "--task-id", "there", "--title", "Other", "--spec", "Test")
        text = self.dispatch("stats", "--text", "--cwd", self.project).stdout.decode()
        self.assertTrue(text.startswith("Window: "))
        self.assertIn(f"cwd: {self.project}", text)
        self.assertIn("Tasks: 1 | Rounds: 0 | Agent completion:", text)
        self.assertNotIn("{", text)

    def test_cleanup_applied_preview(self):
        for flags in ([], ["--all-sessions"]):
            with self.subTest(flags=flags):
                report = json.loads(self.dispatch("cleanup", "--applied", "--dry-run", *flags).stdout)
                self.assertEqual(report["mode"], "batch_applied")
                self.assertTrue(report["dry_run"])
                self.assertEqual(report["all_sessions"], bool(flags))
                for group in ("safe_cleanable", "legacy_applied", "needs_manual_review"):
                    self.assertEqual(report[group], [])

    def test_prune_preview_includes_unassigned_only_with_all_sessions(self):
        self.init_task("old")
        path = self.home / "old/state.json"
        record = json.loads(path.read_bytes())
        del record["main_session_id"]
        record["created_at"] = record["updated_at"] = "2000-01-01T00:00:00Z"
        path.write_text(json.dumps(record), encoding="utf-8")
        result = self.dispatch("prune", "--include-unassigned", "--dry-run", expected=1)
        self.assertIn(b"--include-unassigned requires --all-sessions", result.stderr)
        report = json.loads(self.dispatch("prune", "--all-sessions", "--include-unassigned", "--dry-run").stdout)
        self.assertTrue(report["dry_run"])
        self.assertEqual([item["task_id"] for item in report["pruned"]], ["old"])
        self.assertTrue(path.is_file())

    def test_prune_all_sessions_stays_inside_home(self):
        for session in ("first", "second", "active"):
            self.init_task(session, session)
            self.dispatch("native", session, "--session", session, "--status", "running", "--title", session)
            if session != "active":
                self.dispatch("finish", session, "--session", session)
                self.dispatch("native", session, "--session", session, "--status", "completed")
            for path in (self.home / session / "state.json", self.home / ".native" / f"{session}.json"):
                record = json.loads(path.read_bytes())
                record["created_at"] = record["updated_at"] = "2000-01-01T00:00:00Z"
                path.write_text(json.dumps(record), encoding="utf-8")
        self.init_task("recent")
        self.dispatch("finish", "recent")
        sibling = shutil.copytree(self.home, self.root / "other-state")
        (self.home / "outside").symlink_to(sibling / "first", target_is_directory=True)

        def snapshot():
            return {path: (path.stat().st_ino, path.stat().st_mtime_ns, path.stat().st_mode,
                           path.read_bytes() if path.is_file() else None)
                    for path in [sibling, *sibling.rglob("*")]}

        before = snapshot()
        self.assertEqual(json.loads(self.dispatch("prune", "--dry-run").stdout)["pruned_count"], 0)
        for dry_run in (True, False):
            flags = ["--dry-run"] if dry_run else []
            report = json.loads(self.dispatch("prune", "--all-sessions", *flags).stdout)
            self.assertEqual(report["pruned_count"], 2)
            self.assertEqual(report["pruned_native_count"], 2)
            self.assertCountEqual([item["task_id"] for item in report["pruned"]], ["first", "second"])
            self.assertIn("active", report["skipped_active_sessions"])
            self.assertTrue((self.home / "active/state.json").is_file())
            self.assertTrue((self.home / ".native/active.json").is_file())
            self.assertIn("recent", report["skipped_recent"])
            self.assertTrue((self.home / "recent/state.json").is_file())
            for task in ("first", "second"):
                self.assertEqual((self.home / task).exists(), dry_run)
                self.assertEqual((self.home / ".native" / f"{task}.json").exists(), dry_run)
            self.assertEqual(snapshot(), before)

    def test_broken_pipe_during_flush_and_write(self):
        for size in ("buffered", "large"):
            with self.subTest(size=size):
                if size == "large":
                    self.init_task("large", title="x" * 65536)
                    self.assertGreater(len(self.dispatch("list").stdout), 65536)
                else:
                    self.assertEqual(self.dispatch("list").stdout, b"[]\n")
                # Close before spawning so even a single buffered print must hit EPIPE on flush.
                reader, writer = os.pipe()
                os.close(reader)
                with os.fdopen(writer, "wb") as pipe:
                    result = self.dispatch("list", stdout=pipe, expected=141)
                self.assertEqual(result.stderr, b"")


class TestCopyResources(IsolatedProcessTest):
    def setUp(self):
        super().setUp()
        # Even unsafe destinations refer only to the disposable copy and its private parent.
        self.source = self.root / "fixture" / "Source"
        (self.source / "macos").mkdir(parents=True)
        self.installer = self.source / "macos/copy-resources.sh"
        shutil.copy2(SKILL_DIR / "macos/copy-resources.sh", self.installer)
        for name in ("scripts", "resources"):
            shutil.copytree(SKILL_DIR / name, self.source / name, ignore=shutil.ignore_patterns("__pycache__"))
        self.dest = self.source / ".tmp/Dispatch Panel.app/Contents/Resources"

    def test_copy_and_replace_stale_files(self):
        self.invoke("/bin/bash", self.installer, self.dest)
        for name in ("scripts", "resources"):
            (self.dest / name / "stale").touch()
        self.invoke("/bin/bash", self.installer, self.dest)
        for name in ("scripts", "resources"):
            self.assertFalse((self.dest / name / "stale").exists())
        for path in [self.source / "scripts/dispatch.py", self.source / "resources/review-schema.json",
                     *(self.source / "scripts/dispatch_lib").glob("*.py")]:
            self.assertEqual((self.dest / path.relative_to(self.source)).read_bytes(), path.read_bytes())
        self.assertEqual(set(self.dest.iterdir()), {self.dest / "scripts", self.dest / "resources"})

    def test_refuse_source_aliases_ancestors_and_subtrees(self):
        alias = self.source.parent / "link"
        alias.symlink_to(self.source, target_is_directory=True)
        targets = [self.source, self.source.parent, alias, alias / "macos/..", self.source / "scripts",
                   self.source / "resources", alias / "scripts/new", self.source / "resources/new"]
        case_alias = self.source.with_name("SOURCE")
        if case_alias.exists() and case_alias.samefile(self.source):
            targets.extend([case_alias, case_alias / "SCRIPTS", case_alias / "RESOURCES/new"])
        for target in targets:
            with self.subTest(target=target):
                result = self.invoke("/bin/bash", self.installer, target, expected=1)
                self.assertIn(b"Unsafe resource destination", result.stderr)
                self.assertFalse(any(target.glob(".copy-resources.*")))
        for name in ("scripts", "resources"):
            self.assertFalse((self.source / name / "new").exists())

    def test_interrupt_after_install_rename_rolls_back(self):
        # Deliver TERM immediately after the second install rename, before the shell can commit.
        wrapper = self.root / "mv"
        wrapper.write_text('''#!/bin/bash
set -e
/bin/mv "$@"
case "$1" in */.copy-resources.*/new/resources) kill -TERM "$PPID" ;; esac
''', encoding="utf-8")
        wrapper.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        for existing in (False, True):
            with self.subTest(existing=existing):
                dest = self.dest / ("existing" if existing else "empty")
                dest.mkdir(parents=True)
                if existing:
                    for name in ("scripts", "resources"):
                        (dest / name).mkdir()
                        (dest / name / "old").write_text(name, encoding="utf-8")
                self.invoke("/bin/bash", self.installer, dest, expected=143)
                if existing:
                    self.assertEqual({p.name for p in dest.iterdir()}, {"scripts", "resources"})
                    for name in ("scripts", "resources"):
                        old = dest / name / "old"
                        self.assertEqual(list(old.parent.iterdir()), [old])
                        self.assertEqual(old.read_text(encoding="utf-8"), name)
                else:
                    self.assertEqual(list(dest.iterdir()), [])
