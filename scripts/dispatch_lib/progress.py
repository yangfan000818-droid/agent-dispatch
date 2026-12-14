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


def _valid(data: dict, record: dict) -> bool:
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
        return False
    if type(data["round"]) is not int or any(data[key] != record[key] for key in IDENTITY):
        return False
    if data["role"] == "verify":
        if data["agent"] is not None:
            return False
    elif data["role"] not in ("work", "rework", "review") or data["agent"] not in agents.AGENT_NAMES:
        return False
    interval = data["heartbeat_sec"]
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval < 0:
        return False
    _timestamp(data["started_at"])
    _timestamp(data["last_heartbeat_at"])
    return (type(data["pid"]) is int and data["pid"] > 0
            and data["message"] == MESSAGES[data["stage"]])


def write(record: dict, stage: str, heartbeat_sec: float) -> None:
    """Best-effort publication by the round owner while it holds both write locks."""
    try:
        path = state.task_dir_for(record["task_id"]) / "progress.json"
        if path.parent.parent.is_symlink() or path.parent.is_symlink() or path.is_symlink():
            return
        data = {key: record[key] for key in IDENTITY}
        data.update(version=VERSION, pid=os.getpid(), stage=stage, message=MESSAGES[stage],
                    last_heartbeat_at=state.utc_now(), heartbeat_sec=heartbeat_sec)
        if _valid(data, record):
            state.write_private_text(path, json.dumps(data, allow_nan=False) + "\n")
    except (Exception, SystemExit):
        # A failed advisory update must never interrupt a running subprocess.
        return


def read(task: dict) -> Optional[dict]:
    """Ignore partial, invalid or unrelated progress without invalidating a v2 task."""
    if not task["rounds"]:
        return None
    try:
        path = state.task_dir_for(task["task_id"]) / "progress.json"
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


def describe(data: Optional[dict], now: datetime) -> str:
    if data is None:
        return "unavailable"
    elapsed, stale = heartbeat(data, now)
    summary = f"{data['stage']} (updated {elapsed}s ago)"
    if data["heartbeat_sec"] == 0:
        return summary + ", periodic heartbeat disabled"
    if stale:
        return summary + ", no recent heartbeat"
    return summary
