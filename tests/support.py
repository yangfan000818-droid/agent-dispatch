from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import inspect
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Optional
import unittest
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from dispatch_lib import process

def _mock_process(respond):
    params = inspect.signature(respond).parameters
    accepts_on_start = "on_start" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )

    def run(cmd, *, stdout_path, stderr_path, progress_label, **kwargs):
        if not accepts_on_start:
            kwargs.pop("on_start", None)
        code, stdout, stderr, timed_out = respond(cmd, **kwargs)
        return process.ProcessResult(
            code, timed_out, False, 0.1, stdout_path, stderr_path,
            stdout_path.write_bytes(stdout.encode()), stderr_path.write_bytes(stderr.encode()), True,
        )

    return mock.patch.object(process, "run_subprocess_managed", side_effect=run)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app").mkdir(exist_ok=True)
    (repo / "app" / "main.py").write_text("print('hello')\n", encoding="utf-8")
    (repo / "README.md").write_text("# Repo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class DispatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        session = mock.patch.dict(
            os.environ,
            AGENT_DISPATCH_SESSION_ID="",
            CODEX_THREAD_ID="",
            CODEX_SESSION_ID="",
            OPENCODE_SESSION_ID="",
            ANTIGRAVITY_ROOT_CONVERSATION_ID="",
            ANTIGRAVITY_CONVERSATION_ID="",
            AGENT_DISPATCH_DEPTH="0",
        )
        session.start()
        self.addCleanup(session.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.state_home = self.tmp_path / "state_home"
        self.state_home.mkdir()
        self._old_home = os.environ.get("AGENT_DISPATCH_HOME")
        os.environ["AGENT_DISPATCH_HOME"] = str(self.state_home)

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("AGENT_DISPATCH_HOME", None)
        else:
            os.environ["AGENT_DISPATCH_HOME"] = self._old_home
        self._tmp.cleanup()

    def _run_init(
        self,
        cwd: Path,
        *,
        task_id: str = "t1",
        scope: Optional[str] = None,
        kind: str = "code",
        worktree: bool = False,
        spec: str = "## DoD\n1. Works\n",
    ) -> dict:
        args = argparse.Namespace(
            allow_nested=True,
            cwd=str(cwd),
            title="Test Task",
            spec=spec,
            spec_file=None,
            scope=scope,
            kind=kind,
            task_id=task_id,
            worker="claude",
            reviewer="codex",
            worktree=worktree,
            base_ref="HEAD",
        )
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(
            os.environ,
            AGENT_DISPATCH_SESSION_ID="",
            CODEX_THREAD_ID="",
            CODEX_SESSION_ID="",
            OPENCODE_SESSION_ID="",
            ANTIGRAVITY_ROOT_CONVERSATION_ID="",
            ANTIGRAVITY_CONVERSATION_ID="",
        ):
            from dispatch_lib.lifecycle import cmd_init
            cmd_init(args)
        return json.loads(buf.getvalue())

