"""Optional native sub-agent status records stored beside real dispatch tasks.

Records live under ``<state_root>/.native/<task_id>.json`` and never create
dispatch task directories or state.json files.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, Optional

from . import progress, reporting, state, terminal

VERSION = 1
MAX_RECORD_BYTES = 16_384
STATUSES = ("running", "completed", "failed", "cancelled")
TERMINAL = frozenset(("completed", "failed", "cancelled"))
_STATUS_TEXT = {
    "running": "运行中",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
}
_GROUPS = {
    "running": "active",
    "completed": "passed",
    "failed": "attention",
    "cancelled": "idle",
}


def _parse_time(value: str) -> datetime:
    return datetime.strptime(value, progress.TIME_FORMAT).replace(tzinfo=timezone.utc)


def _native_dir() -> Path:
    return state.get_state_root() / ".native"


def _record_path(task_id: str) -> Path:
    return _native_dir() / f"{task_id}.json"


def _valid_record(data: Any, task_id: str) -> bool:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
        return False
    if data.get("task_id") != task_id or data.get("status") not in STATUSES:
        return False
    session = data.get("main_session_id")
    if not isinstance(session, str) or not session:
        return False
    for key in ("source_cwd", "created_at", "updated_at"):
        if not isinstance(data.get(key), str) or not data[key]:
            return False
    if not isinstance(data.get("title"), str) or not data["title"].strip():
        return False
    if not isinstance(data.get("agent"), str):
        return False
    if type(data.get("round")) is not int or data["round"] < 1:
        return False
    try:
        state.main_session_id(session, required=True)
        _parse_time(data["created_at"])
        _parse_time(data["updated_at"])
    except (ValueError, SystemExit):
        return False
    return True


def _read_record(task_id: str) -> Optional[dict]:
    root = state.get_state_root()
    folder = _native_dir()
    if root.is_symlink() or folder.is_symlink():
        raise ValueError(f"Refusing symlink native state directory: {folder}")
    path = _record_path(task_id)
    if path.is_symlink():
        raise ValueError(f"Refusing symlink native record: {path}")
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Native record is not a regular file: {path}")
        raw = stream.read(MAX_RECORD_BYTES + 1)
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError(f"Native record is too large: {path}")
    data = json.loads(raw.decode("utf-8"))
    if not _valid_record(data, task_id):
        raise ValueError(f"Invalid native record: {path}")
    return data


def _row(record: dict, now: datetime) -> dict:
    from .board import _age

    updated = max(0, int((now - _parse_time(record["updated_at"])).total_seconds()))
    project = Path(record["source_cwd"]).name or record["source_cwd"]
    return {
        "task_id": f"native:{record['task_id']}",
        "main_session_id": record["main_session_id"],
        "source_cwd": record["source_cwd"],
        "updated_at": record["updated_at"],
        "round": record["round"],
        "title": record["title"],
        "project": project,
        "group": _GROUPS[record["status"]],
        "status": _STATUS_TEXT[record["status"]],
        "step": f"{record['agent'] or '-'} / 原生",
        "verify": "-",
        "review": "-",
        "finalization": "-",
        "age": _age(updated),
    }


def rows(session_id: Optional[str], include_finished: bool = False) -> list[dict]:
    root = state.get_state_root()
    folder = _native_dir()
    if root.is_symlink() or folder.is_symlink() or not folder.is_dir():
        return []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    now = datetime.now(timezone.utc)
    result: list[dict] = []
    for entry in entries:
        if entry.is_symlink() or not entry.name.endswith(".json"):
            continue
        task_id = entry.name[:-5]
        try:
            state.validate_task_id(task_id)
            record = _read_record(task_id)
        except (OSError, ValueError, UnicodeError, RecursionError, SystemExit):
            continue
        if record is None:
            continue
        if session_id is not None:
            if record["main_session_id"] != session_id:
                continue
            if not include_finished and record["status"] in TERMINAL:
                continue
        result.append(_row(record, now))
    return result


def _update(task_id: str, session_id: str, status: str, title: str, agent: str) -> dict:
    state.validate_task_id(task_id)
    root = state.get_state_root()
    state.ensure_dir_private(root)
    lock_path = root / ".locks" / f"native-{task_id}.lock"
    with state.acquire_lock(lock_path, f"Native task {task_id}"):
        folder = _native_dir()
        state.ensure_dir_private(folder)
        path = _record_path(task_id)
        try:
            record = _read_record(task_id)
        except (OSError, ValueError, UnicodeError, RecursionError) as exc:
            raise SystemExit(f"Cannot load native record {task_id}: {exc}") from exc
        now = state.utc_now()
        if record is None:
            if status != "running":
                raise SystemExit(f"New native task {task_id} must start with --status running.")
            if not title:
                raise SystemExit(f"--title is required for new native task {task_id}.")
            try:
                source_cwd = str(Path.cwd().resolve())
            except OSError as exc:
                raise SystemExit(f"Cannot determine current directory: {exc}") from exc
            record = {
                "version": VERSION,
                "task_id": task_id,
                "main_session_id": session_id,
                "source_cwd": source_cwd,
                "title": title,
                "agent": agent,
                "round": 1,
                "status": status,
                "created_at": now,
                "updated_at": now,
            }
        else:
            if record["main_session_id"] != session_id:
                raise SystemExit(f"Native task {task_id} belongs to another main session.")
            if status == "running" and record["status"] != "running":
                record["round"] += 1
            record["status"] = status
            if title:
                record["title"] = title
            if agent:
                record["agent"] = agent
            record["updated_at"] = now
        payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
        if len(payload) > MAX_RECORD_BYTES:
            raise SystemExit("Native record is too large.")
        state.write_private_bytes(path, payload)
    return record


def cmd_native(args: argparse.Namespace) -> None:
    state.check_recursion_guard(getattr(args, "allow_nested", False))
    session = state.main_session_id(args.session, required=True)
    record = _update(args.task_id, session, args.status, (args.title or "").strip(), (args.agent or "").strip())
    if args.status == "running":
        terminal.register(session)
    reporting.emit(_row(record, datetime.now(timezone.utc)))


def cmd_hook(args: argparse.Namespace) -> None:
    # Hooks run in child CLIs too. Their sessions must never replace the parent.
    if os.getenv("AGENT_DISPATCH_DEPTH", "0") != "0":
        return
    event = json.load(sys.stdin)
    name = event.get("hook_event_name")
    sid = event.get("session_id")
    if not isinstance(sid, str) or not sid:
        return
    session = state.main_session_id(os.getenv("AGENT_DISPATCH_SESSION_ID") or sid)
    if name in ("SessionStart", "UserPromptSubmit"):
        terminal.register(session, notify=False)
    elif name in ("SubagentStart", "SubagentStop"):
        agent_id = event.get("agent_id")
        if not isinstance(agent_id, str) or not state.TASK_ID_RE.fullmatch(agent_id):
            return
        if name == "SubagentStart":
            agent = str(event.get("agent_type") or "Agent")[:80]
            _update(agent_id, session, "running", f"{agent} · {agent_id[-8:]}", agent)
        else:
            if _record_path(agent_id).is_file():
                _update(agent_id, session, "completed", "", "")
            reporting.emit({})


def add_parser(sub) -> argparse.ArgumentParser:
    parser = sub.add_parser("native", help="Record optional native sub-agent status for the board")
    parser.add_argument("task_id", metavar="ID", help="Native task ID (UUID allowed)")
    parser.add_argument("--status", required=True, choices=STATUSES, help="Current native task status")
    parser.add_argument("--title", help="Short task title (required on first registration)")
    parser.add_argument("--agent", help="Native agent name")
    parser.add_argument("--session", metavar="ID", help="Override the main session ID")
    parser.set_defaults(func=cmd_native)
    return parser
