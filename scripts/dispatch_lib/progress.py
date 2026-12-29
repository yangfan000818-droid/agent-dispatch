"""Advisory round progress, separate from the task state and audit evidence."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
import stat
from typing import Optional

from . import agents, state


VERSION = 1
MAX_BYTES = 8192
MAX_PID = 0x7FFFFFFF
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
IDENTITY = ("task_id", "round", "role", "agent", "started_at")
# Only fixed messages may reach the progress file, never prompts or Agent output.
MESSAGES = {
    "preparing": "Preparing round",
    "agent_running": "Running agent",
    "verifying": "Running verification",
    "capturing_snapshot": "Capturing workspace snapshot",
    "finished": "Round finished",
}


def _timestamp(value: str) -> datetime:
    return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=timezone.utc)


def _valid_seconds(value: object) -> bool:
    return type(value) in (int, float) and value >= 0 and (type(value) is int or math.isfinite(value))


def _valid_common(data: dict, task_id: str) -> bool:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
        return False
    if data.get("task_id") != task_id or type(data.get("round")) is not int or data["round"] <= 0:
        return False
    role = data.get("role")
    if role == "verify":
        if data.get("agent") is not None:
            return False
    elif role not in ("work", "rework", "review") or data.get("agent") not in agents.AGENT_NAMES:
        return False
    interval = data.get("heartbeat_sec")
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
        return False
    for key in ("elapsed_sec", "idle_sec"):
        if data.get(key) is not None and not _valid_seconds(data[key]):
            return False
    for key in ("stdout_bytes", "stderr_bytes"):
        value = data.get(key)
        if value is not None and (type(value) is not int or value < 0):
            return False
    child_pgid = data.get("child_pgid")
    if child_pgid is not None and (type(child_pgid) is not int or child_pgid <= 1 or child_pgid > MAX_PID):
        return False
    child_seq = data.get("child_seq")
    if child_seq is not None and (type(child_seq) is not int or child_seq < 1):
        return False
    child_lstart = data.get("child_lstart")
    if child_lstart is not None and (
        not isinstance(child_lstart, str)
        or not (1 <= len(child_lstart) <= 64)
        or not all(0x20 <= ord(ch) < 0x7F for ch in child_lstart)
    ):
        return False
    stage = data.get("stage")
    if stage not in MESSAGES:
        return False
    _timestamp(data["started_at"])
    _timestamp(data["last_heartbeat_at"])
    return (type(data.get("pid")) is int and data["pid"] > 0
            and data.get("message") == MESSAGES[stage])


def _valid(data: dict, record: dict) -> bool:
    if not _valid_common(data, record["task_id"]):
        return False
    return all(data[key] == record[key] for key in IDENTITY)


def write(
    record: dict,
    stage: str,
    heartbeat_sec: float,
    *,
    child_pgid: Optional[int] = None,
    child_seq: Optional[int] = None,
    child_lstart: Optional[str] = None,
    elapsed_sec: Optional[float] = None,
    stdout_bytes: Optional[int] = None,
    stderr_bytes: Optional[int] = None,
    idle_sec: Optional[float] = None,
) -> None:
    """Best-effort publication by the round owner while it holds both write locks."""
    try:
        path = state.task_dir_for(record["task_id"]) / "progress.json"
        if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink():
            return
        data = {key: record[key] for key in IDENTITY}
        data.update(version=VERSION, pid=os.getpid(), stage=stage, message=MESSAGES[stage],
                    last_heartbeat_at=state.utc_now(), heartbeat_sec=heartbeat_sec)
        if child_pgid is not None:
            data["child_pgid"] = child_pgid
        if child_seq is not None:
            data["child_seq"] = child_seq
        if child_lstart is not None:
            data["child_lstart"] = child_lstart
        for key, value in (("elapsed_sec", elapsed_sec), ("stdout_bytes", stdout_bytes),
                           ("stderr_bytes", stderr_bytes), ("idle_sec", idle_sec)):
            if value is not None:
                data[key] = value
        if _valid(data, record):
            state.write_private_text(path, json.dumps(data, allow_nan=False) + "\n")
    except (Exception, SystemExit):
        # A failed advisory update must never interrupt a running subprocess.
        return


def _read_file(task_id: str) -> Optional[dict]:
    path = state.task_dir_for(task_id) / "progress.json"
    if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        return None
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return None
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else None


def read_raw(task_id: str) -> Optional[dict]:
    """Read and validate progress.json without loading state.json."""
    try:
        data = _read_file(task_id)
        if data is None or not _valid_common(data, task_id):
            return None
        return data
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, SystemExit):
        return None


def read(task: dict) -> Optional[dict]:
    """Ignore partial, invalid or unrelated progress without invalidating a v2 task."""
    if not task["rounds"]:
        return None
    try:
        data = _read_file(task["task_id"])
        if data is None:
            return None
        latest = task["rounds"][-1]
        if not _valid(data, latest) or data["task_id"] != task["task_id"]:
            return None
        if latest["status"] == "running" or data["stage"] == "finished":
            return data
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None
    return None


def heartbeat(data: dict, now: datetime) -> tuple[int, bool]:
    elapsed = max(0, (now - _timestamp(data["last_heartbeat_at"])).total_seconds())
    interval = data["heartbeat_sec"]
    stale = data["stage"] != "finished" and interval > 0 and elapsed > 2 * interval
    return int(elapsed), stale


def quiet_stall(data: dict) -> Optional[int]:
    idle = data.get("idle_sec")
    if data.get("stage") not in ("agent_running", "verifying") or not _valid_seconds(idle):
        return None
    stdout = data.get("stdout_bytes")
    if idle >= 120 or (type(stdout) is int and stdout == 0 and idle >= 60):
        return int(idle)
    return None


def _byte_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    unit, divisor = ("KB", 1024) if size < 1024 ** 2 else ("MB", 1024 ** 2)
    whole, remainder = divmod(size * 10 + divisor // 2, divisor * 10)
    return f"{whole}.{remainder // divisor}{unit}"


def describe(data: Optional[dict], now: datetime) -> str:
    if data is None:
        return "unavailable"
    elapsed, stale = heartbeat(data, now)
    summary = f"{data['stage']} (updated {elapsed}s ago)"
    if data["heartbeat_sec"] == 0:
        summary += ", periodic heartbeat disabled"
    elif stale:
        summary += ", no recent heartbeat"
    if data["stage"] != "finished":
        for name in ("elapsed", "idle"):
            seconds = data.get(name + "_sec")
            if seconds is not None:
                summary += f", {name} {int(seconds)}s"
        for name in ("stdout", "stderr"):
            size = data.get(name + "_bytes")
            if size is not None:
                summary += f", {name} {_byte_size(size)}"
    return summary
