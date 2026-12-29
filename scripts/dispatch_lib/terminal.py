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

from . import codex_terminal, state


class Process(NamedTuple):
    pid: int
    parent: int
    tty: str
    foreground: int
    started: str
    command: str = ""


def _process(pid: int) -> Optional[Process]:
    if pid <= 1:
        return None
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "ppid=,tty=,tpgid=,lstart=,ucomm="],
        capture_output=True, text=True, timeout=1, env={"LC_ALL": "C", "TZ": "UTC"},
    )
    fields = result.stdout.split(None, 3)
    if result.returncode or len(fields) != 4:
        return None
    parent, tty, foreground, tail = fields
    # Keep the exact spacing of lstart so older panel builds can read the binding.
    parts = re.fullmatch(r"(.+? \d{4})\s+(.+)", tail.strip())
    if not parts:
        return None
    return Process(pid, int(parent), "/dev/" + tty, int(foreground), parts[1], parts[2])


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
        elif proc.foreground in (os.getpid(), os.getpgrp()) and proc.foreground != pid:
            # A direct shell invocation returns control to this shell on exit.
            host = proc
        pid = proc.parent
    return host


def _path(tty: str) -> Path:
    if not re.fullmatch(r"/dev/tty[a-zA-Z0-9]+", tty):
        raise ValueError("Invalid terminal device")
    return state.get_state_root() / ".terminals" / (Path(tty).name + ".json")


def _binding(path: Path, proc: Process) -> dict:
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict) or data.get("pid") != proc.pid or data.get("started") != proc.started:
        return {}
    return data


def _save(proc: Process, session: Optional[str], *, pane: Optional[codex_terminal.Pane] = None,
          manual: bool = False) -> bool:
    path = _path(proc.tty)
    state.ensure_dir_private(state.get_state_root())
    state.ensure_dir_private(path.parent)
    lock = state.get_state_root() / ".locks" / f"terminal-{path.stem}.lock"
    with state.acquire_lock(lock, "Terminal binding", wait_sec=1):
        data = {"pid": proc.pid, "started": proc.started, "session_id": session}
        previous = _binding(path, proc)
        if pane is not None:
            # Only a prior automatic match on this exact surface can follow
            # a thread switch. Manual and legacy bindings have no marker.
            if previous.get("session_id") and previous.get("codex_surface") != pane.surface:
                return previous["session_id"] == session
            # A pane may have switched threads or been reused since the first lookup.
            if not session or codex_terminal.find_pane(session) != pane:
                return False
            if _focused(proc.tty, str(proc.pid)) != proc:
                return False
            if not manual:
                data["codex_surface"] = pane.surface
        if previous != data:
            state.write_private_text(path, json.dumps(data))
        return True


def _register_detached(session: str, pane: Optional[codex_terminal.Pane], *, manual: bool = False) -> bool:
    if pane is None:
        return False
    host = _focused(pane.tty, str(pane.pid))
    if host is None or host.command != "codex":
        return False
    return _save(host, session, pane=pane, manual=manual)


def register(session: Optional[str], *, notify: bool = True) -> None:
    if sys.platform != "darwin" or os.getenv("AGENT_DISPATCH_DEPTH", "0") != "0":
        return
    ghostty = bool(os.getenv("GHOSTTY_SURFACE_ID")) or os.getenv("TERM_PROGRAM", "").lower() == "ghostty"
    if not ghostty and not codex_terminal.is_current_thread(session):
        return
    try:
        if not session and not (state.get_state_root() / ".terminals").is_dir():
            return
        host = _host()
        if host:
            # An unassigned task on the same host invalidates the old binding.
            if ghostty and (session or _path(host.tty).is_file()):
                _save(host, session)
            return
        if not session:
            return
        status, pane = codex_terminal.lookup_pane(session)
        if (status == "offline" and not ghostty) or _register_detached(session, pane):
            return
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, SystemExit):
        # A failed panel update must not turn a committed init into a failure.
        pass
    if notify and session:
        print("[dispatch] 任务已保存，但 Ghostty 分屏自动关联失败。请在目标分屏打开"
              "「全部任务」，展开任务后点「关联到当前分屏」。", file=sys.stderr)


def _focused(tty: str, pid: str) -> Optional[Process]:
    proc = _process(int(pid))
    if proc and proc.tty == tty and proc.foreground == proc.pid:
        return proc
    return None


def resolve(tty: str, pid: str) -> Optional[str]:
    try:
        path = _path(tty)
        proc = _focused(tty, pid)
        session = _binding(path, proc).get("session_id") if proc else None
        return state.main_session_id(session) if isinstance(session, str) else None
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError, SystemExit):
        return None


def cmd_bind(args: argparse.Namespace) -> None:
    state.check_recursion_guard(args.allow_nested)
    session = state.main_session_id(args.session, required=True)
    try:
        host = _focused(*args.terminal) if args.terminal else _host()
        if host is None:
            if not args.terminal and sys.platform == "darwin":
                if _register_detached(session, codex_terminal.find_pane(session), manual=True):
                    return
            raise SystemExit("No matching foreground terminal.")
        _save(host, session)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Cannot bind terminal: {exc}")
