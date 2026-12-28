"""Advisory Ghostty bindings, independent of task ownership and audit records."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple, Optional

from . import state


class Process(NamedTuple):
    pid: int
    parent: int
    tty: str
    foreground: int
    started: str


def _process(pid: int) -> Optional[Process]:
    if pid <= 1:
        return None
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "ppid=,tty=,tpgid=,lstart="],
        capture_output=True, text=True, timeout=1, env={"LC_ALL": "C", "TZ": "UTC"},
    )
    fields = result.stdout.split(None, 3)
    if result.returncode or len(fields) != 4:
        return None
    parent, tty, foreground, started = fields
    return Process(pid, int(parent), "/dev/" + tty, int(foreground), started.strip())


def _host() -> Optional[Process]:
    # Agent tools may run under a second pty or in a detached subprocess. Walk
    # outward to the interactive host. Never infer a terminal from app focus.
    pid = os.getppid()
    host = None
    while pid > 1:
        proc = _process(pid)
        if proc is None:
            break
        if pid == proc.foreground:
            host = proc
        elif pid == os.getppid() and proc.foreground == os.getpid():
            # A direct shell invocation returns control to this shell on exit.
            host = proc
        pid = proc.parent
    return host


def _path(tty: str) -> Path:
    if not re.fullmatch(r"/dev/tty[a-zA-Z0-9]+", tty):
        raise ValueError("Invalid terminal device")
    return state.get_state_root() / ".terminals" / (Path(tty).name + ".json")


def _save(proc: Process, session: Optional[str]) -> None:
    path = _path(proc.tty)
    state.ensure_dir_private(state.get_state_root())
    state.ensure_dir_private(path.parent)
    data = {"pid": proc.pid, "started": proc.started, "session_id": session}
    state.write_private_text(path, json.dumps(data))


def register(session: Optional[str]) -> None:
    if sys.platform != "darwin" or not os.getenv("GHOSTTY_SURFACE_ID"):
        return
    if os.getenv("AGENT_DISPATCH_DEPTH", "0") != "0":
        return
    try:
        if not session and not (state.get_state_root() / ".terminals").is_dir():
            return
        host = _host()
        if host and (session or _path(host.tty).is_file()):
            # An unassigned task on the same host invalidates the old binding.
            _save(host, session)
    except (OSError, ValueError, subprocess.SubprocessError, SystemExit):
        # A failed panel update must not turn a committed init into a failure.
        return


def _focused(tty: str, pid: str) -> Optional[Process]:
    proc = _process(int(pid))
    if proc and proc.tty == tty and proc.foreground == proc.pid:
        return proc
    return None


def resolve(tty: str, pid: str) -> Optional[str]:
    try:
        path = _path(tty)
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("pid") != int(pid):
            return None
        proc = _focused(tty, pid)
        session = data.get("session_id")
        if proc and data.get("started") == proc.started and isinstance(session, str):
            return state.main_session_id(session)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, SystemExit):
        return None
    return None


def cmd_bind(args: argparse.Namespace) -> None:
    state.check_recursion_guard(args.allow_nested)
    session = state.main_session_id(args.session, required=True)
    try:
        host = _focused(*args.terminal) if args.terminal else _host()
        if host is None:
            raise SystemExit("No matching foreground terminal.")
        _save(host, session)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Cannot bind terminal: {exc}")
