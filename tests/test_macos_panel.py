from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

if __package__:
    from .support import SKILL_DIR
    from .test_cli_entrypoint import IsolatedProcessTest
else:
    from support import SKILL_DIR
    from test_cli_entrypoint import IsolatedProcessTest


class TestMacOSPanel(IsolatedProcessTest):
    def setUp(self):
        super().setUp()
        self.env["CLANG_MODULE_CACHE_PATH"] = str(self.root / "modules")
        cache = Path(tempfile.gettempdir()) / f"agent-dispatch-clang-modules-{os.getuid()}"
        try:
            cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            info = cache.lstat()
        except OSError:
            return
        # lstat rejects symlinks via S_ISDIR; never share a cache writable by other users.
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022:
            self.env["CLANG_MODULE_CACHE_PATH"] = str(cache)

    def swiftc(self, *args):
        self.invoke("xcrun", "swiftc", *args, timeout=180)

    @unittest.skipUnless(sys.platform == "darwin", "macOS Swift and AppKit required")
    def test_typecheck_panel(self):
        self.swiftc("-typecheck", "-parse-as-library", "-target", f"{os.uname().machine}-apple-macosx13.0",
                    *sorted((SKILL_DIR / "macos").glob("*.swift")))

    @unittest.skipUnless(sys.platform == "darwin", "macOS Swift and AppKit required")
    def test_panel_behavior(self):
        self.init_task("panel-task")
        self.dispatch("plan", "panel-task", "--done", "Inspect", "--doing", "Test", "--next", "Deliver")
        self.dispatch("note", "panel-task", "--source", "main_session", "--subject", "environment",
                      "--result", "confirmed", "--summary", "Environment ready", "--evidence", "Checked configuration")
        self.dispatch("native", "helper", "--status", "running", "--title", "Helper", "--cwd", self.project)
        snapshot = self.root / "board.json"
        snapshot.write_bytes(self.dispatch("board", "--json", "--current-session", "--include-finished").stdout)

        self.init_task("rework-task", title="Rework task")
        state_path = self.home / "rework-task" / "state.json"
        record = json.loads(state_path.read_text(encoding="utf-8"))
        record["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None,
                 observation={"audit_complete": True}),
            dict(round=2, role="review", agent="opencode", status="completed", outcome="REQUEST_CHANGES",
                 observation={"audit_complete": True}),
            dict(round=3, role="rework", agent="claude", status="completed", outcome=None,
                 resumed_from_round=1, observation={"audit_complete": True}),
            dict(round=4, role="review", agent="opencode", status="completed", outcome="PASS",
                 observation={"audit_complete": True}),
        ]
        state_path.write_text(json.dumps(record), encoding="utf-8")
        rework_snapshot = self.root / "rework.json"
        rework_snapshot.write_bytes(
            self.dispatch("board", "--json", "--current-session", "--include-finished").stdout
        )

        binary = self.root / "panel-tests"
        self.swiftc("-parse-as-library", "-target", f"{os.uname().machine}-apple-macosx13.0",
                    SKILL_DIR / "macos/Board.swift", SKILL_DIR / "tests/macos_panel_tests.swift", "-o", binary)
        self.invoke(binary, snapshot, rework_snapshot, timeout=45)
