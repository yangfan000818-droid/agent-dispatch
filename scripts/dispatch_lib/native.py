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
from typing import Any, ContextManager, Iterator, Optional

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
TERMINAL_STATUS_TEXT = frozenset(_STATUS_TEXT[s] for s in TERMINAL)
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

    elapsed = (now - _parse_time(record["updated_at"])).total_seconds()
    stale = record["status"] == "running" and elapsed > 24 * 3600
    project = Path(record["source_cwd"]).name or record["source_cwd"]
    return {
        "task_id": f"native:{record['task_id']}",
        "main_session_id": record["main_session_id"],
        "source_cwd": record["source_cwd"],
        "updated_at": record["updated_at"],
        "round": record["round"],
        "title": record["title"],
        "project": project,
        "group": "attention" if stale else _GROUPS[record["status"]],
        "status": "久未更新" if stale else _STATUS_TEXT[record["status"]],
        "step": f"{record['agent'] or '-'} / 原生",
        "verify": "-",
        "review": "-",
        "finalization": "-",
        "age": _age(max(0, int(elapsed))),
    }


def _record_ids() -> Iterator[str]:
    root = state.get_state_root()
    folder = _native_dir()
    if root.is_symlink() or folder.is_symlink() or not folder.is_dir():
        return
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink() or not entry.name.endswith(".json"):
            continue
        task_id = entry.name[:-5]
        if not state.TASK_ID_RE.fullmatch(task_id):
            continue
        try:
            state.validate_task_id(task_id)
        except SystemExit:
            continue
        yield task_id


def rows(session_id: Optional[str], include_finished: bool = False) -> list[dict]:
    now = datetime.now(timezone.utc)
    result: list[dict] = []
    for task_id in _record_ids():
        try:
            record = _read_record(task_id)
        except (OSError, ValueError, UnicodeError, RecursionError):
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


def _record_lock(task_id: str, wait_sec: float) -> ContextManager[None]:
    lock_path = state.get_state_root() / ".locks" / f"native-{task_id}.lock"
    return state.acquire_lock(lock_path, f"Native task {task_id}", wait_sec=wait_sec)


def prune_records(older_than_days: int, session_id: Optional[str] = None, *,
                  all_sessions: bool = False, dry_run: bool = False) -> int:
    now = datetime.now(timezone.utc)
    count = 0
    for task_id in _record_ids():
        try:
            with _record_lock(task_id, wait_sec=0.0):
                record = _read_record(task_id)
                if record is None or record["status"] not in TERMINAL:
                    continue
                if not all_sessions and record["main_session_id"] != session_id:
                    continue
                age = (now - _parse_time(record["updated_at"])).total_seconds()
                # A late SubagentStart still needs the Stop marker, even for a zero-day prune.
                if age < older_than_days * 86400 or (record.get("hook_closed") and age < 60):
                    continue
                if not dry_run:
                    _record_path(task_id).unlink()
                    try:
                        (state.get_state_root() / ".locks" / f"native-{task_id}.lock").unlink(missing_ok=True)
                    except OSError:
                        pass  # The record was already pruned.
                count += 1
        except (state.LockContentionError, OSError, ValueError, RecursionError):
            continue
    return count


def _update(task_id: str, session_id: str, status: str, title: str, agent: str, *,
            cwd: Optional[Path] = None, hook: bool = False) -> dict:
    state.validate_task_id(task_id)
    state.ensure_dir_private(state.get_state_root())
    with _record_lock(task_id, wait_sec=1.0 if hook else 0.0):
        folder = _native_dir()
        state.ensure_dir_private(folder)
        path = _record_path(task_id)
        try:
            record = _read_record(task_id)
        except (OSError, ValueError, UnicodeError, RecursionError) as exc:
            raise SystemExit(f"Cannot load native record {task_id}: {exc}") from exc
        now = state.utc_now()
        if record is None:
            if status != "running" and not hook:
                raise SystemExit(f"New native task {task_id} must start with --status running.")
            if not title:
                raise SystemExit(f"--title is required for new native task {task_id}.")
            try:
                source_cwd = str(cwd or Path.cwd().resolve())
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
            if hook and record.get("hook_closed") is True and record["status"] == "completed":
                # Stop can arrive first. Only enrich a placeholder on a later Start.
                if status != "running" or agent == "Agent" or record["agent"] not in ("", "Agent"):
                    return record
                status = "completed"
                if record["title"] != f"Agent · {task_id[-8:]}":
                    title = ""
            elif hook and status == "completed":
                title = agent = ""
            if status == "running" and record["status"] != "running":
                record["round"] += 1
            record["status"] = status
            if title:
                record["title"] = title
            if agent:
                record["agent"] = agent
            record["updated_at"] = now
        if hook and status == "completed":
            record["hook_closed"] = True
        elif status == "running":
            record.pop("hook_closed", None)
        payload = json.dumps(record, ensure_ascii=False).encode("utf-8")
        if len(payload) > MAX_RECORD_BYTES:
            raise SystemExit("Native record is too large.")
        state.write_private_bytes(path, payload)
    return record


def cmd_native(args: argparse.Namespace) -> None:
    state.check_recursion_guard(getattr(args, "allow_nested", False))
    session = state.main_session_id(args.session, required=True)
    cwd = None
    if getattr(args, "cwd", None) is not None:
        cwd = Path(args.cwd).resolve()
        if not cwd.is_dir():
            raise SystemExit(f"Working directory does not exist: {cwd}")
    record = _update(args.task_id, session, args.status, (args.title or "").strip(), (args.agent or "").strip(),
                     cwd=cwd)
    if args.status == "running":
        terminal.register(session)
    reporting.emit(_row(record, datetime.now(timezone.utc)))


def _hook_title(event: dict, agent: str, agent_id: str) -> str:
    for key in ("title", "description", "task"):
        value = event.get(key)
        if not isinstance(value, str):
            continue
        for line in value.splitlines():
            title = " ".join(line.split())
            if title:
                return title[:80]
    return f"{agent} · {agent_id[-8:]}"


def _hook_cwd(raw_cwd: Any) -> Optional[Path]:
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return None
    try:
        cwd = Path(raw_cwd).resolve()
        return cwd if cwd.is_dir() else None
    except (OSError, ValueError, RuntimeError):
        return None


def cmd_hook(args: argparse.Namespace) -> None:
    try:
        event = json.load(sys.stdin)
    except (OSError, ValueError, RecursionError):
        return
    if not isinstance(event, dict):
        return
    name = event.get("hook_event_name")
    try:
        # Hooks run in child CLIs too. Their sessions must never replace the parent.
        if os.getenv("AGENT_DISPATCH_DEPTH", "0") != "0":
            return
        sid = event.get("session_id")
        if not isinstance(sid, str) or not sid:
            return
        session = state.main_session_id(os.getenv("AGENT_DISPATCH_SESSION_ID") or sid, required=True)
        if name in ("SessionStart", "UserPromptSubmit"):
            terminal.register(session, notify=False)
        elif name in ("SubagentStart", "SubagentStop"):
            agent_id = event.get("agent_id")
            if not isinstance(agent_id, str) or not state.TASK_ID_RE.fullmatch(agent_id):
                return
            state.validate_task_id(agent_id)
            agent = event.get("agent_type")
            agent = (agent.strip()[:80] if isinstance(agent, str) else "") or "Agent"
            status = "running" if name == "SubagentStart" else "completed"
            _update(agent_id, session, status, _hook_title(event, agent, agent_id), agent,
                    cwd=_hook_cwd(event.get("cwd")), hook=True)
            if name == "SubagentStart":
                terminal.register(session, notify=False)
    except (OSError, ValueError, RecursionError, SystemExit):
        # Invalid IDs, stale ownership or a busy record must not block the host.
        return
    finally:
        if name == "SubagentStop":
            reporting.emit({})


def add_parser(sub) -> argparse.ArgumentParser:
    parser = sub.add_parser("native", help="Record optional native sub-agent status for the board")
    parser.add_argument("task_id", metavar="ID", help="Native task ID (UUID allowed)")
    parser.add_argument("--status", required=True, choices=STATUSES, help="Current native task status")
    parser.add_argument("--title", help="Short task title (required on first registration)")
    parser.add_argument("--agent", help="Native agent name")
    parser.add_argument("--cwd", help="Project directory for a new native task (default: current directory)")
    parser.add_argument("--session", metavar="ID", help="Override the main session ID")
    parser.set_defaults(func=cmd_native)
    return parser
