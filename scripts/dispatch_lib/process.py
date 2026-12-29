from __future__ import annotations

from contextlib import ExitStack, suppress
from dataclasses import dataclass
import math
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
from typing import BinaryIO, Callable, Dict, Iterator, List, Optional

from . import state

MAX_LOG_BYTES_PER_STREAM = 50 * 1024 * 1024
VERIFY_PREVIEW_BYTES = 16 * 1024
DIAGNOSTIC_LOG_BYTES = 4 * 1024 * 1024
DIAGNOSTIC_LINE_BYTES = 2 * 1024 * 1024
MAX_PID = 0x7FFFFFFF
_BLOCK = 64 * 1024


@dataclass
class ProcessResult:
    exit_code: int
    timed_out: bool
    interrupted: bool
    duration_sec: float
    stdout_path: Path
    stderr_path: Path
    stdout_size: int
    stderr_size: int
    output_complete: bool


def _open_private_log_file(path: Path) -> BinaryIO:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Not a private regular log: {path}")
        os.fchmod(descriptor, 0o600)
        os.ftruncate(descriptor, 0)
        return os.fdopen(descriptor, "wb", buffering=0)
    except BaseException:
        os.close(descriptor)
        raise


def read_log_tail(path: Path, max_bytes: int, *, whole_lines: bool = False) -> bytes:
    """Read a bounded suffix without following a replaced log or blocking on a pipe."""
    if max_bytes <= 0:
        return b""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Not a private regular log: {path}")
        offset = max(0, info.st_size - max_bytes)
        data = os.pread(descriptor, max_bytes, offset)
        # A cut line may start in the middle of a secret or JSON object.
        return data.partition(b"\n")[2] if whole_lines and offset else data
    finally:
        os.close(descriptor)


def read_tail_preview(path: Path, max_bytes: int = VERIFY_PREVIEW_BYTES) -> str:
    if max_bytes <= 0:
        return ""
    data = read_log_tail(path, max_bytes + VERIFY_PREVIEW_BYTES)
    clean = state.redact_secrets(data.decode("utf-8", errors="replace")).strip()
    return clean.encode("utf-8")[-max_bytes:].decode("utf-8", errors="ignore")


def _iter_bounded_lines(block: bytes, max_line_bytes: int) -> Iterator[bytes]:
    start = 0
    size = len(block)
    while start < size:
        end = block.find(b"\n", start)
        if end < 0:
            end = size
            next_start = size
        else:
            next_start = end + 1
        if end > start and end - start <= max_line_bytes:
            yield block[start:end]
        start = next_start


def iter_log_lines(
    path: Path, *, max_bytes: int = DIAGNOSTIC_LOG_BYTES, max_line_bytes: int = DIAGNOSTIC_LINE_BYTES,
) -> Iterator[bytes]:
    """Yield complete non-empty lines from bounded head and tail windows of a regular log.

    Missing, unreadable, symlinked or non-regular paths and oversized lines are ignored without
    raising, so callers never load a full 50 MiB stream or follow an unexpected link.
    """
    if max_bytes <= 0 or max_line_bytes <= 0:
        return
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(os.fspath(path), flags)
    except (OSError, TypeError, ValueError):
        return
    try:
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                return
            size = info.st_size
            if size <= max_bytes:
                yield from _iter_bounded_lines(stream.read(max_bytes), max_line_bytes)
                return
            head_bytes = max_bytes // 2
            tail_bytes = max_bytes - head_bytes
            head = stream.read(head_bytes)
            cut = head.rfind(b"\n")
            if cut >= 0:
                yield from _iter_bounded_lines(head[:cut + 1], max_line_bytes)
            tail_start = size - tail_bytes
            stream.seek(tail_start)
            tail = stream.read(tail_bytes)
            if tail_start > 0:
                stream.seek(tail_start - 1)
                if stream.read(1) != b"\n":
                    cut = tail.find(b"\n")
                    tail = tail[cut + 1:] if cut >= 0 else b""
            yield from _iter_bounded_lines(tail, max_line_bytes)
    except (OSError, ValueError, TypeError):
        return


def pgid_lstart(pgid: int) -> Optional[str]:
    """Return the process group leader's start timestamp from ps, or None if unavailable."""
    if type(pgid) is not int or pgid <= 1 or pgid > MAX_PID:
        return None
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pgid)],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    lines = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    val = lines[0]
    if 1 <= len(val) <= 64 and all(0x20 <= ord(ch) < 0x7F for ch in val):
        return val
    return None


def _signal_group(pid: int, signum: int) -> bool:
    try:
        os.killpg(pid, signum)
        return True
    except ProcessLookupError:
        return False


def heartbeat_interval() -> float:
    try:
        interval = float(os.getenv("AGENT_DISPATCH_HEARTBEAT_SEC", "30"))
    except ValueError:
        return 30
    return max(0, interval) if math.isfinite(interval) else 0


@dataclass
class TelemetryHeartbeat:
    """Carry a single publisher through agent adapters that only forward on_heartbeat."""
    publish: Callable[[Optional[tuple]], None]

    def __call__(self, *values) -> None:
        self.publish(values or None)


def run_subprocess_managed(
    cmd: List[str], *, input_text: Optional[str], cwd: Path, env: Dict[str, str], timeout: float,
    stdout_path: Path, stderr_path: Path, progress_label: str, heartbeat_sec: Optional[float] = None,
    on_heartbeat: Optional[Callable[[], None]] = None,
    on_start: Optional[Callable[[int], None]] = None,
    on_telemetry: Optional[Callable[[float, int, int, float], None]] = None,
) -> ProcessResult:
    if on_telemetry is None and isinstance(on_heartbeat, TelemetryHeartbeat):
        on_telemetry, on_heartbeat = on_heartbeat, None
    enabled = os.getenv("AGENT_DISPATCH_PROGRESS", "1").strip().lower() not in ("0", "off", "no", "false")
    if heartbeat_sec is None:
        heartbeat_sec = heartbeat_interval()

    def progress(event: str, details: str) -> None:
        if enabled:
            print(f"[dispatch] {event} {progress_label} {details}", file=sys.stderr, flush=True)

    pending = memoryview((input_text or "").encode("utf-8"))
    sizes = {"stdout": 0, "stderr": 0}
    complete = True
    timed_out = False
    received = 0

    def interrupt(signum, frame):
        nonlocal received
        received = received or signum

    with ExitStack() as stack:
        logs = {name: stack.enter_context(_open_private_log_file(path))
                for name, path in (("stdout", stdout_path), ("stderr", stderr_path))}
        if os.path.samefile(stdout_path, stderr_path):
            raise ValueError("stdout and stderr logs must be distinct")
        selector = stack.enter_context(selectors.DefaultSelector())
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                stack.callback(signal.signal, signum, signal.signal(signum, interrupt))
        paths = f"stdout_path={stdout_path} stderr_path={stderr_path}"
        progress("start", paths)
        start = last_activity = time.monotonic()
        next_tick = start + heartbeat_sec
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, start_new_session=True, bufsize=0,
            stdin=subprocess.PIPE if pending else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            if on_start is not None:
                with suppress(Exception, SystemExit):
                    on_start(proc.pid)
            for name in ("stdout", "stderr", "stdin"):
                pipe = getattr(proc, name)
                if pipe is not None:
                    stack.enter_context(pipe)
                    os.set_blocking(pipe.fileno(), False)
                    mode = selectors.EVENT_WRITE if name == "stdin" else selectors.EVENT_READ
                    selector.register(pipe, mode, name)
            drain_until = terminate_at = kill_at = stop_at = None
            while True:
                now = time.monotonic()
                exited = proc.poll() is not None
                if exited and drain_until is None:
                    drain_until = now + 1.0
                if exited and not selector.get_map() and not _signal_group(proc.pid, 0):
                    break
                if terminate_at is not None:
                    if now >= terminate_at:
                        _signal_group(proc.pid, signal.SIGTERM)
                        terminate_at = None
                        kill_at = now + 1.0
                elif kill_at is None:
                    timed_out = not received and now - start >= timeout
                    if received or timed_out or (exited and now >= drain_until):
                        if not received and not timed_out:
                            complete = False
                        _signal_group(proc.pid, received or signal.SIGTERM)
                        if received == signal.SIGINT:
                            terminate_at = now + 0.5
                        else:
                            kill_at = now + 1.0
                elif stop_at is None and now >= kill_at:
                    _signal_group(proc.pid, signal.SIGKILL)
                    stop_at = now + 1.0
                elif stop_at is not None and now >= stop_at:
                    complete = False
                    break
                if heartbeat_sec > 0 and now >= next_tick:
                    if on_heartbeat is not None:
                        with suppress(Exception, SystemExit):
                            on_heartbeat()
                    if on_telemetry is not None:
                        with suppress(Exception, SystemExit):
                            on_telemetry(now - start, sizes["stdout"], sizes["stderr"], now - last_activity)
                    progress("heartbeat", f"elapsed_sec={now-start:.1f} stdout={sizes['stdout']}B "
                             f"stderr={sizes['stderr']}B idle_sec={now-last_activity:.1f} {paths}")
                    next_tick = now + heartbeat_sec
                for key, _ in selector.select(0.05):
                    name, pipe = key.data, key.fileobj
                    try:
                        if name == "stdin":
                            pending = pending[os.write(key.fd, pending[:_BLOCK]):]
                            if pending:
                                continue
                        else:
                            block = os.read(key.fd, _BLOCK)
                            if block:
                                last_activity = time.monotonic()
                                limit = MAX_LOG_BYTES_PER_STREAM - sizes[name]
                                if len(block) > limit:
                                    complete = False
                                if limit > 0:
                                    written = logs[name].write(block[:limit])
                                    if written != min(len(block), limit):
                                        raise OSError(f"Short write to {name} log")
                                    sizes[name] += written
                                continue
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        if name != "stdin":
                            raise
                    selector.unregister(pipe)
                    pipe.close()
            code = proc.wait(timeout=1)
        except BaseException:
            _signal_group(proc.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
            raise
    duration = round(time.monotonic() - start, 2)
    code = 128 + received if received else 124 if timed_out else code
    progress("done", f"duration_sec={duration} exit_code={code} timed_out={timed_out} interrupted={bool(received)}")
    return ProcessResult(code, timed_out, bool(received), duration, stdout_path, stderr_path,
                         sizes["stdout"], sizes["stderr"], complete)
