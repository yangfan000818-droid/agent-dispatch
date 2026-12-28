"""Match a detached Codex turn to a unique, live Ghostty terminal on macOS."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import NamedTuple, Optional


class Pane(NamedTuple):
    surface: str
    tty: str
    pid: int


def _state_database() -> Optional[Path]:
    home = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex")
    databases = [path for path in home.glob("state_*.sqlite") if re.fullmatch(r"state_\d+\.sqlite", path.name)]
    return databases[0] if len(databases) == 1 else None


def is_current_thread(session: Optional[str]) -> bool:
    # A shared app-server inherits its launcher's environment, not the client's.
    thread_id = os.getenv("CODEX_THREAD_ID") or os.getenv("CODEX_SESSION_ID")
    return bool(thread_id and thread_id == session)


def _thread(session: str) -> Optional[tuple[str, str]]:
    if not is_current_thread(session):
        return None
    database = _state_database()
    if database is None:
        return None
    # Read just the metadata needed to match the title. A duplicate name in
    # the same project is ambiguous even if only one of the panes is visible.
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            return db.execute("""
                SELECT cwd, name FROM threads AS t
                WHERE id = ? AND archived = 0 AND originator = 'codex-tui'
                  AND trim(name) <> '' AND NOT EXISTS (
                    SELECT 1 FROM threads
                    WHERE cwd = t.cwd AND name = t.name AND archived = 0 AND id <> t.id
                  )
            """, (session,)).fetchone()
    except sqlite3.Error:
        return None


def _panes() -> list[dict]:
    # A single properties event per pane keeps title, device and PID together.
    script = """
        const app = Application("Ghostty");
        const panes = app.running() ? app.terminals().map(t => t.properties()) : [];
        JSON.stringify(panes);
    """
    result = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
        capture_output=True, text=True, timeout=2, check=True,
    )
    panes = json.loads(result.stdout)
    return panes if isinstance(panes, list) else []


def find_pane(session: str) -> Optional[Pane]:
    thread = _thread(session)
    if not thread:
        return None
    cwd, name = thread
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not isinstance(name, str):
        return None
    expected = f"{name} | {Path(cwd).name}"
    match = None
    for pane in _panes():
        if not isinstance(pane, dict) or pane.get("workingDirectory") != cwd or pane.get("nameOverride"):
            continue
        title = pane.get("name")
        # The TUI prepends a rotating braille character while a turn runs.
        if not isinstance(title, str) or re.sub(r"^[\u2800-\u28ff] ", "", title) != expected:
            continue
        surface, tty, pid = pane.get("id"), pane.get("tty"), pane.get("pid")
        if match is not None or not isinstance(surface, str) or not surface:
            return None
        if not isinstance(tty, str) or type(pid) is not int or pid <= 1:
            return None
        match = Pane(surface, tty, pid)
    return match
