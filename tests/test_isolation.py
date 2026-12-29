from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _git, _init_git_repo
else:
    from support import DispatchTestBase, _git, _init_git_repo
from dispatch_lib import agents, cli, lifecycle, process, state as store


class TestGitIsolation(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.parser = cli.build_parser()
        self.fixture = self._private_dir(self.tmp_path / "fixture")

    def _private_dir(self, path: Path) -> Path:
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
        return path

    def _init_args(self, cwd, **overrides):
        data = dict(
            allow_nested=True,
            cwd=str(cwd) if cwd is not None else None,
            title="Isolated",
            spec="## DoD\n1. Works\n",
            spec_file=None,
            scope=None,
            kind="code",
            task_id="iso",
            worker="claude",
            reviewer="codex",
            worktree=False,
            base_ref="HEAD",
            git_isolated=True,
        )
        data.update(overrides)
        return argparse.Namespace(**data)

    def _init(self, args=None, cwd=None, **overrides):
        if args is None:
            args = self._init_args(cwd if cwd is not None else self.fixture, **overrides)
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.dict(
            os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="", CODEX_SESSION_ID=""
        ):
            lifecycle.cmd_init(args)
        return json.loads(output.getvalue())

    def _round_args(self, role, *flags, task_id="iso"):
        return self.parser.parse_args([role, task_id, *flags])

    def _run_round(self, role, *flags, task_id="iso", code=0):
        args = self._round_args(role, *flags, task_id=task_id)
        with redirect_stderr(io.StringIO()) as logs, redirect_stdout(io.StringIO()) as output:
            if code:
                with self.assertRaises(SystemExit) as raised:
                    args.func(args)
                self.assertEqual(raised.exception.code, code)
            else:
                args.func(args)
        self.logs = logs.getvalue()
        return json.loads(output.getvalue())

    def _success_result(self, **overrides):
        data = {
            "session_id": "sample-session", "models_used": [], "exit_code": 0,
            "timed_out": False, "interrupted": False, "output_complete": True, "is_error": False,
            "warnings": [], "errors": [], "usage": {}, "permission_denials": [], "cost_usd": 0,
            "structured_output": None, "result_text": "done",
        }
        data.update(overrides)
        return data

    def _capture_agent_env(self, agent, root, *, isolated=True):
        captured = {}

        def run(cmd, *, stdout_path, stderr_path, progress_label, **kwargs):
            captured["env"] = dict(kwargs["env"])
            stdout_path.write_bytes(b"")
            stderr_path.write_bytes(b"")
            return process.ProcessResult(
                0, False, False, 0.1, stdout_path, stderr_path, 0, 0, True,
            )

        stdout = self.tmp_path / f"stdout-{agent}-{isolated}"
        stderr = self.tmp_path / f"stderr-{agent}-{isolated}"
        options = {"out_last_msg": self.tmp_path / f"last-{agent}"} if agent == "codex" else {}
        extra = {"git_isolated_root": root} if isolated else {}
        with mock.patch.object(store, "resolve_bin", return_value="fake"), \
                mock.patch.object(agents, "detect_configured_model", return_value=None), \
                mock.patch.object(process, "run_subprocess_managed", side_effect=run):
            getattr(agents, f"invoke_{agent}")(
                "prompt", root, "worker", "iso",
                stdout_path=stdout, stderr_path=stderr, progress_label="test",
                **options, **extra,
            )
        return captured["env"]

    def test_init_requires_explicit_cwd_and_is_mutually_exclusive(self):
        with self.assertRaisesRegex(SystemExit, "explicit --cwd"):
            self._init(args=self._init_args(None))
        with self.assertRaisesRegex(SystemExit, "explicit --cwd"):
            self._init(args=self._init_args(""))
        with self.assertRaisesRegex(SystemExit, "mutually exclusive"):
            self._init(args=self._init_args(self.fixture, worktree=True))
        self.assertFalse((self.state_home / "iso").exists())

    def test_init_rejects_insecure_or_git_roots(self):
        public = self.tmp_path / "public"
        public.mkdir()
        os.chmod(public, 0o755)
        with self.assertRaisesRegex(SystemExit, "private"):
            self._init(cwd=public)

        repo = self._private_dir(self.tmp_path / "repo")
        _init_git_repo(repo)
        with self.assertRaisesRegex(SystemExit, "Git"):
            self._init(cwd=repo)

        child = self._private_dir(repo / "child")
        with self.assertRaisesRegex(SystemExit, "Git"):
            self._init(cwd=child)

        with mock.patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(repo)):
            with self.assertRaisesRegex(SystemExit, "Git"):
                self._init(args=self._init_args(child, task_id="ceiling"))

        bare = self._private_dir(self.tmp_path / "bare.git")
        _git(bare, "init", "--bare")
        with self.assertRaisesRegex(SystemExit, "bare"):
            self._init(cwd=bare)

        target = self._private_dir(self.tmp_path / "target")
        link = self.tmp_path / "link"
        link.symlink_to(target)
        with self.assertRaisesRegex(SystemExit, "symlink"):
            self._init(cwd=link)
        self.assertFalse((self.state_home / "iso").exists())

    def test_init_persists_identity_and_verify_env(self):
        marker = self.fixture / "reviewed.sh"
        marker.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(marker, 0o700)
        before_env = {k: v for k, v in os.environ.items() if k.startswith(("GIT_", "GCM_"))}

        info = self._init()
        stat = self.fixture.resolve().lstat()
        identity = {
            "root": str(self.fixture.resolve()), "dev": stat.st_dev, "ino": stat.st_ino,
        }
        self.assertEqual(info["git_isolated"], identity)
        task = store.load_state("iso")
        self.assertEqual(task["git_isolated"], identity)
        self.assertFalse(task["use_worktree"])
        self.assertFalse(task["baseline"]["is_git"])
        self.assertEqual(task["cwd"], str(self.fixture.resolve()))
        with self.assertRaisesRegex(SystemExit, "cwd"):
            store.validate_git_isolation(dict(task, cwd=str(self.fixture.resolve() / "sub")))
        self.assertEqual(
            before_env, {k: v for k, v in os.environ.items() if k.startswith(("GIT_", "GCM_"))}
        )

        result = self._run_round(
            "verify", "--cmd",
            'printf "%s\\n%s\\n%s\\n%s\\n%s\\n%s\\n%s\\n" "$GIT_ALLOW_PROTOCOL" '
            '"$GIT_CONFIG_NOSYSTEM" "$GIT_CONFIG_GLOBAL" "$GIT_CONFIG_SYSTEM" '
            '"$GIT_TERMINAL_PROMPT" "$GIT_CEILING_DIRECTORIES" "$GIT_DISCOVERY_ACROSS_FILESYSTEM"',
        )
        self.assertEqual((result["status"], result["outcome"]), ("completed", "PASS"))
        root = self.fixture.resolve()
        self.assertEqual(result["commands"][0]["output_preview"].split(), [
            "file", "1", os.devnull, os.devnull, "0", str(root.parent), "0",
        ])
        self.assertEqual(
            before_env, {k: v for k, v in os.environ.items() if k.startswith(("GIT_", "GCM_"))}
        )

    def test_all_agents_receive_isolated_env_and_normal_unchanged(self):
        root = self.fixture.resolve()
        isolated = {
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "never",
            "GIT_CEILING_DIRECTORIES": str(root.parent),
            "GIT_DISCOVERY_ACROSS_FILESYSTEM": "0",
        }
        before = dict(os.environ)
        for agent in agents.AGENT_NAMES:
            with self.subTest(agent=agent):
                env = self._capture_agent_env(agent, root)
                for key, value in isolated.items():
                    self.assertEqual(env.get(key), value)
                normal = self._capture_agent_env(agent, root, isolated=False)
                self.assertEqual(normal, store.make_child_env("worker", "iso"))
        self.assertEqual(before, dict(os.environ))

    def test_rounds_pass_isolation_to_agents_and_prompt(self):
        self._init()
        captured = []

        def respond(agent):
            def inner(**options):
                captured.append((agent, options))
                return self._success_result()
            return inner

        for agent in agents.AGENT_NAMES:
            with self.subTest(agent=agent), \
                    mock.patch.object(store, "resolve_bin", return_value="fake"), \
                    mock.patch.object(agents, f"invoke_{agent}", side_effect=respond(agent)):
                result = self._run_round("work", "--agent", agent)
                self.assertEqual(result["status"], "completed")
                called_agent, options = captured[-1]
                self.assertEqual(called_agent, agent)
                self.assertEqual(options["git_isolated_root"], self.fixture.resolve())
                self.assertIn(str(self.fixture.resolve()), options["prompt"])
                self.assertIn("Git-Isolated Fixture", options["prompt"])
                self.assertIn("only inside this fixture", options["prompt"].lower())

        payload = {
            "verdict": "PASS", "summary": "reviewed", "dod_checks": [], "findings": [],
            "verification": {"commands_run": [], "notes": "checked"},
        }

        def respond_review(**options):
            captured.append(("codex", options))
            return self._success_result(result_text=json.dumps(payload))

        with mock.patch.object(store, "resolve_bin", return_value="fake"), \
                mock.patch.object(agents, "invoke_codex", side_effect=respond_review):
            result = self._run_round("review")
        self.assertEqual(result["outcome"], "PASS")
        self.assertIn(str(self.fixture.resolve()), captured[-1][1]["prompt"])
        self.assertIn("Git-Isolated Fixture", captured[-1][1]["prompt"])

    def test_local_git_works_and_network_protocols_blocked(self):
        self._init()
        root = self.fixture.resolve()
        env = store.make_child_env("verifier", "iso", git_isolated_root=root)
        env["LC_ALL"] = "C"

        def git_run(*args, cwd=root):
            return subprocess.run(
                ["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=20,
            )

        repo = root / "repo"
        remote = root / "remote.git"
        self.assertEqual(git_run("init", "-q", str(repo)).returncode, 0)
        self.assertEqual(git_run("init", "-q", "--bare", str(remote)).returncode, 0)
        (repo / "file.txt").write_text("data\n", encoding="utf-8")
        add = git_run("-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                      "add", "-A")
        self.assertEqual(add.returncode, 0, add.stderr)
        commit = git_run("-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                         "commit", "-q", "-m", "initial")
        self.assertEqual(commit.returncode, 0, commit.stderr)
        push = git_run("-C", str(repo), "push", "--porcelain", str(remote), "HEAD:refs/heads/main")
        self.assertEqual(push.returncode, 0, push.stderr)
        head = git_run("-C", str(repo), "rev-parse", "HEAD").stdout.strip()
        ls_remote = git_run("ls-remote", f"file://{remote}")
        self.assertEqual(ls_remote.returncode, 0, ls_remote.stderr)
        self.assertIn(head, ls_remote.stdout)

        verify = self._run_round("verify", "--cmd",
                                 "git -C repo rev-parse --is-inside-work-tree")
        self.assertEqual((verify["status"], verify["outcome"]), ("completed", "PASS"))
        self.assertIn("true", verify["commands"][0]["output_preview"])

        for url in (
            "https://127.0.0.1:9/repo.git",
            "http://127.0.0.1:9/repo.git",
            "ssh://127.0.0.1:9/repo.git",
            "git://127.0.0.1:9/repo.git",
        ):
            with self.subTest(url=url):
                res = git_run("ls-remote", url)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("not allowed", res.stderr.lower())
        blocked_ext = git_run("ls-remote", "ext::false")
        self.assertNotEqual(blocked_ext.returncode, 0)
        self.assertNotIn("true", blocked_ext.stdout.lower())

        fake_home = self._private_dir(self.tmp_path / "fake_home")
        (fake_home / ".gitconfig").write_text(
            '[protocol "https"]\n\tallow = always\n', encoding="utf-8",
        )
        fake_env = {**env, "HOME": str(fake_home)}
        configured = subprocess.run(
            ["git", "config", "--get", "protocol.https.allow"], cwd=str(root), env=fake_env,
            capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(configured.returncode, 0)
        self.assertNotIn("always", configured.stdout)

    def test_git_probe_is_single_call_strict_and_env_clean(self):
        with mock.patch.object(
            store.subprocess, "run",
            return_value=subprocess.CompletedProcess(["git"], 0, "true\n", ""),
        ):
            with self.assertRaisesRegex(SystemExit, "bare"):
                store.validate_git_isolated_root(self.fixture)
        with mock.patch.object(
            store.subprocess, "run",
            return_value=subprocess.CompletedProcess(["git"], 0, "false\n", ""),
        ):
            with self.assertRaisesRegex(SystemExit, "Git"):
                store.validate_git_isolated_root(self.fixture)
        for error in (
            "fatal: cannot change to '/x': Permission denied\n",
            "fatal: not a git repository: '/bad'\n",
            "fatal: invalid gitfile format: .git\n",
        ):
            with self.subTest(error=error), mock.patch.object(
                store.subprocess, "run",
                return_value=subprocess.CompletedProcess(["git"], 128, "", error),
            ), self.assertRaisesRegex(SystemExit, "Cannot validate"):
                store.validate_git_isolated_root(self.fixture)

        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = dict(kwargs["env"])
            return subprocess.CompletedProcess(
                cmd, 128, "",
                "fatal: not a git repository (or any of the parent directories): .git\n",
            )

        with mock.patch.object(store.subprocess, "run", side_effect=fake_run) as run, \
                mock.patch.dict(os.environ, GIT_CEILING_DIRECTORIES="/parent", GIT_DIR="/repo/.git",
                                GIT_DISCOVERY_ACROSS_FILESYSTEM="0", GIT_ALLOW_PROTOCOL="http"):
            identity = store.validate_git_isolated_root(self.fixture)
        self.assertEqual(identity["root"], str(self.fixture.resolve()))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(seen["cmd"], [
            "git", "-C", str(self.fixture.resolve()), "rev-parse", "--is-bare-repository",
        ])
        for key in ("GIT_CEILING_DIRECTORIES", "GIT_DIR", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
                    "GIT_ALLOW_PROTOCOL"):
            self.assertNotIn(key, seen["env"])
        self.assertEqual(seen["env"]["GIT_CONFIG_NOSYSTEM"], "1")

    def test_verify_rechecks_root_between_commands(self):
        root = self._private_dir(self.tmp_path / "multi_root")
        self._init(cwd=root, task_id="multi-iso")
        canonical = root.resolve()
        moved = canonical.with_name("multi_root_moved")
        sentinel = self.tmp_path / "second-command-ran"
        replace = (
            f"cd / && mv {shlex.quote(str(canonical))} {shlex.quote(str(moved))} && "
            f"mkdir {shlex.quote(str(canonical))} && chmod 700 {shlex.quote(str(canonical))}"
        )
        second = f"touch {shlex.quote(str(sentinel))}"
        result = self._run_round("verify", "--cmd", replace, "--cmd", second,
                                 task_id="multi-iso", code=1)
        self.assertEqual((result["status"], result["outcome"]), ("failed", "ERROR"))
        self.assertEqual(len(result["commands"]), 1)
        self.assertFalse(sentinel.exists())
        self.assertFalse(result["observation"]["audit_complete"])
        self.assertIsNone(result["observation"]["post_snapshot"])
        with self.assertRaisesRegex(SystemExit, "replaced"):
            store.ensure_cwd_exists(store.load_state("multi-iso"))
        self.assertTrue(any("git-isolated root was replaced" in w for w in result["warnings"]))

        root_ok = self._private_dir(self.tmp_path / "multi_ok")
        self._init(cwd=root_ok, task_id="multi-ok")
        ok = self._run_round("verify", "--cmd", "touch first.txt", "--cmd", "test -f first.txt",
                             task_id="multi-ok")
        self.assertEqual((ok["status"], ok["outcome"]), ("completed", "PASS"))
        self.assertEqual(len(ok["commands"]), 2)

    def test_child_env_blocks_upward_repo_discovery(self):
        container = self._private_dir(self.tmp_path / "container")
        root = self._private_dir(container / "root")
        self._init(cwd=root)
        _git(container, "init")
        env = store.make_child_env("verifier", "iso", git_isolated_root=root)
        res = subprocess.run(
            ["git", "rev-parse", "--git-dir"], cwd=str(root), env=env,
            capture_output=True, text=True, timeout=20,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not a git repository", res.stderr.lower())

        args = self._round_args("verify", "--cmd", "true")
        with mock.patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(container)):
            with self.assertRaisesRegex(SystemExit, "Git"):
                args.func(args)

    def test_round_rejects_replaced_or_invalidated_root(self):
        root_one = self._private_dir(self.tmp_path / "root_one")
        self._init(cwd=root_one)
        root_one.rename(self.tmp_path / "moved_one")
        self._private_dir(root_one)
        args = self._round_args("verify", "--cmd", "true")
        with self.assertRaisesRegex(SystemExit, "replaced"):
            args.func(args)
        self.assertEqual(store.load_state("iso")["rounds"], [])

        root_two = self._private_dir(self.tmp_path / "root_two")
        self._init(cwd=root_two, task_id="iso2")
        _git(root_two, "init")
        args2 = self._round_args("work", "--agent", "claude", task_id="iso2")
        with mock.patch.object(agents, "effective_policy", side_effect=AssertionError("validated first")), \
                mock.patch.object(agents, "invoke_claude", side_effect=AssertionError):
            with self.assertRaisesRegex(SystemExit, "Git"):
                args2.func(args2)
        self.assertEqual(store.load_state("iso2")["rounds"], [])

        root_three = self._private_dir(self.tmp_path / "root_three")
        self._init(cwd=root_three, task_id="iso3")
        target = self._private_dir(self.tmp_path / "repo_target")
        _git(target, "init")
        root_three.rename(self.tmp_path / "moved_three")
        root_three.symlink_to(target, target_is_directory=True)
        args3 = self._round_args("verify", "--cmd", "true", task_id="iso3")
        with self.assertRaisesRegex(SystemExit, "symlink|replaced|Git"):
            args3.func(args3)
        self.assertEqual(store.load_state("iso3")["rounds"], [])

        root_four = self._private_dir(self.tmp_path / "root_four")
        self._init(cwd=root_four, task_id="iso4")
        os.chmod(root_four, 0o755)
        args4 = self._round_args("verify", "--cmd", "true", task_id="iso4")
        with self.assertRaisesRegex(SystemExit, "private"):
            args4.func(args4)
        os.chmod(root_four, 0o700)
        self.assertEqual(store.load_state("iso4")["rounds"], [])

    def test_v2_state_namespace_and_normal_task_compatibility(self):
        normal = self.tmp_path / "normal"
        normal.mkdir()
        info = self._run_init(normal, task_id="plain")
        self.assertEqual(info["cwd"], str(normal.resolve()))
        task = store.load_state("plain")
        self.assertNotIn("git_isolated", task)
        legacy = {key: value for key, value in task.items() if key != "git_isolated"}
        store.validate_state(legacy, "plain")
        for bad in (
            {}, {"root": str(normal)}, True,
            {"root": "relative", "dev": 1, "ino": 1},
            {"root": str(normal.resolve()), "dev": True, "ino": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                store.validate_state({**task, "git_isolated": bad}, "plain")

        captured = []

        def run(cmd, *, stdout_path, stderr_path, progress_label, **kwargs):
            captured.append(dict(kwargs["env"]))
            stdout_path.write_bytes(b"")
            stderr_path.write_bytes(b"")
            return process.ProcessResult(
                0, False, False, 0.1, stdout_path, stderr_path, 0, 0, True,
            )

        with mock.patch.object(process, "run_subprocess_managed", side_effect=run):
            result = self._run_round("verify", "--cmd", "true", task_id="plain")
        self.assertEqual(result["outcome"], "PASS")
        self.assertEqual(captured[0], store.make_child_env("verifier", "plain"))

        calls = []

        def respond(**options):
            calls.append(options)
            return self._success_result()

        with mock.patch.object(store, "resolve_bin", return_value="fake"), \
                mock.patch.object(agents, "invoke_claude", side_effect=respond):
            self._run_round("work", "--agent", "claude", task_id="plain")
        self.assertNotIn("Git-Isolated Fixture", calls[-1]["prompt"])
        self.assertNotIn("git_isolated_root", calls[-1])

        normal2 = self.tmp_path / "normal2"
        normal2.mkdir()
        args = argparse.Namespace(
            allow_nested=True, cwd=str(normal2), title="Plain", spec="s", spec_file=None,
            scope=None, kind="code", task_id="plain2", worker="claude", reviewer="codex",
            worktree=False, base_ref="HEAD",
        )
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.dict(
            os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="", CODEX_SESSION_ID=""
        ):
            lifecycle.cmd_init(args)
        self.assertNotIn("git_isolated", store.load_state("plain2"))
