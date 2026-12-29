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
    databases = (path for path in home.glob("state_*.sqlite")
                 if re.fullmatch(r"state_\d+\.sqlite", path.name) and not path.is_symlink() and path.is_file())
    return max(databases, key=lambda path: int(path.stem.removeprefix("state_")), default=None)


def is_current_thread(session: Optional[str]) -> bool:
    # A shared app-server inherits its launcher's environment, not the client's.
    thread_id = os.getenv("CODEX_THREAD_ID") or os.getenv("CODEX_SESSION_ID")
    return bool(thread_id and thread_id == session)


def _same_dir(a: object, b: object) -> bool:
    if not all(isinstance(p, str) and p for p in (a, b)):
        return False
    try:
        return os.path.samefile(a, b)
    except (OSError, ValueError):
        return False


def _thread(session: str) -> Optional[tuple[str, str]]:
    if not is_current_thread(session):
        return None
    database = _state_database()
    if database is None:
        return None
    # Read just the metadata needed to match the title. A duplicate name in
    # the same project is ambiguous even if only one of the panes is visible.
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as db:
            rows = db.execute("""
                SELECT t.cwd, t.name, other.cwd FROM threads AS t
                LEFT JOIN threads AS other ON other.name = t.name AND other.archived = 0 AND other.id <> t.id
                WHERE t.id = ? AND t.archived = 0 AND t.originator = 'codex-tui' AND trim(t.name) <> ''
            """, (session,)).fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    cwd, name, _ = rows[0]
    if any(_same_dir(cwd, other) for _, _, other in rows):
        return None
    return cwd, name


def _panes() -> Optional[list[dict]]:
    # A single properties event per pane keeps title, device and PID together.
    script = """
        const app = Application("Ghostty");
        const panes = app.running() ? app.terminals().map(t => t.properties()) : null;
        JSON.stringify(panes);
    """
    result = subprocess.run(
        ["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
        capture_output=True, text=True, timeout=2, check=True,
    )
    panes = json.loads(result.stdout)
    if panes is None:
        return None
    return panes if isinstance(panes, list) else []


def lookup_pane(session: str) -> tuple[str, Optional[Pane]]:
    thread = _thread(session)
    if not thread:
        return "unmatched", None
    cwd, name = thread
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not isinstance(name, str):
        return "unmatched", None
    panes = _panes()
    if panes is None:
        return "offline", None
    expected = f"{name} | {Path(cwd).name}"
    match = None
    for pane in panes:
        if not isinstance(pane, dict) or pane.get("nameOverride"):
            continue
        work_dir = pane.get("workingDirectory")
        if not isinstance(work_dir, str) or not _same_dir(work_dir, cwd):
            continue
        title = pane.get("name")
        # The TUI prepends a rotating braille character while a turn runs.
        if not isinstance(title, str) or re.sub(r"^[\u2800-\u28ff] ", "", title) != expected:
            continue
        surface, tty, pid = pane.get("id"), pane.get("tty"), pane.get("pid")
        if match is not None or not isinstance(surface, str) or not surface:
            return "unmatched", None
        if not isinstance(tty, str) or type(pid) is not int or pid <= 1:
            return "unmatched", None
        match = Pane(surface, tty, pid)
    return ("found", match) if match else ("unmatched", None)


def find_pane(session: str) -> Optional[Pane]:
    return lookup_pane(session)[1]
