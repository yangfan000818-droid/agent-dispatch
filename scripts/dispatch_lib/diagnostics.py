"""Failure diagnostics for agent rounds from bounded structured log scans."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import stat
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from . import agents, parsing, process, state


SUMMARY_BYTES = 256 * 1024
MAX_SCAN_BYTES = process.DIAGNOSTIC_LOG_BYTES
MAX_LINE_BYTES = process.DIAGNOSTIC_LINE_BYTES

_STATUS_RE = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?(?:\s+status)?|status(?:[\s_-]?code)?|error[\s_-]?status|response)\b"
    r"[\s:=#\"'(]{0,12}(429|5\d\d)\b"
    r"|(?<!\d)(429|5\d\d)\s+(?:too many requests|internal server error|bad gateway|service unavailable|"
    r"gateway time-?out|overloaded)\b"
    r"|\b(?P<rate>too many requests|rate[\s_-]?limit(?:ed|ing|s|_error|_exceeded)?|"
    r"throttl(?:ed|ing)|resource[\s_-]?exhausted)\b"
    r"|\b(?P<server>overloaded(?:[\s_-]?error)?|internal[\s_-]?server[\s_-]?error|server[\s_-]?error|"
    r"service[\s_-]?unavailable|bad[\s_-]?gateway|gateway[\s_-]?time-?out|temporarily[\s_-]?unavailable)\b",
    re.IGNORECASE)
_API_ERROR = re.compile(
    r"(?im)^[ \t]*(?:\[[^\]\r\n]{1,80}\][ \t]*)?(?:Error:[ \t]*)?API[ \t]+Error:[ \t]*(.*)$")
_STATUS_KEYS = ("error_status", "status", "status_code", "http_status", "http_status_code", "code",
                "statusCode", "httpStatusCode",
                "message", "error", "errors", "errorMessage", "error_message", "finalError", "final_error", "response")
_CODEX_ACTIONS = ("command_execution", "file_change", "mcp_tool_call", "web_search",
                  "todo_list", "local_shell_call", "plan", "tool_call")
_CODEX_FIELDS = ("command", "changes", "name", "tool", "arguments", "input", "status", "output",
                 "aggregated_output", "summary")
_AGY_KEYS = ("text_delta", "text", "response", "message", "delta", "output", "content",
             "thinking", "tool_name", "name", "arguments", "input", "args", "tool_info")


def _lower(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _any_nonempty(mapping: Any, keys) -> bool:
    if not isinstance(mapping, dict):
        return False
    return any(
        mapping.get(key) not in (None, "", [], {}) and
        (not isinstance(mapping.get(key), str) or bool(mapping[key].strip()))
        for key in keys)


def _sample(text: str) -> str:
    return text if len(text) <= 16384 else text[:8192] + "\n" + text[-8192:]


def _plain_status(text: str) -> Optional[str]:
    match = _STATUS_RE.search(_sample(text))
    if not match:
        return None
    if match.group("rate"):
        return "429"
    if match.group("server"):
        return "5xx"
    code = next(group for group in match.groups()[:2] if group)
    return "429" if code == "429" else "5xx"


def _api_status(text: Any) -> Optional[str]:
    if not isinstance(text, str):
        return None
    found = None
    for match in _API_ERROR.finditer(_sample(text)):
        rest = match.group(1)
        lead = re.match(r"\s*\[?(429|5\d\d)\b", rest)
        if lead:
            found = "429" if lead.group(1) == "429" else "5xx"
        else:
            found = _plain_status(rest) or found
    return found


def _value_status(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value == 429:
            return "429"
        return "5xx" if 500 <= value <= 599 else None
    if isinstance(value, str):
        sample = value.strip()
        if sample.isdecimal() and len(sample) <= 4:
            return _value_status(int(sample))
        return _api_status(sample) or _plain_status(sample)
    return None


def _status_of(mapping: Any) -> Optional[str]:
    if not isinstance(mapping, dict):
        return None
    inner = mapping.get("error")
    targets = [mapping]
    if isinstance(inner, dict):
        targets.append(inner)
        if isinstance(inner.get("data"), dict):
            targets.append(inner["data"])
    for index, target in enumerate(targets):
        for key in _STATUS_KEYS + (("msg", "detail", "details", "type", "reason") if index else ()):
            value = target.get(key)
            entries = value[:50] if key == "errors" and isinstance(value, list) else [value]
            for entry in entries:
                status = _value_status(entry)
                if status:
                    return status
    return None


def _log_lines(path: Any, decode: bool = False) -> Iterator[Any]:
    try:
        for raw in process.iter_log_lines(path, max_bytes=MAX_SCAN_BYTES, max_line_bytes=MAX_LINE_BYTES):
            yield raw.decode("utf-8", errors="replace") if decode else raw
    except (OSError, TypeError, ValueError):
        return


def _iter_events(lines: Iterable[bytes]) -> Iterator[Dict[str, Any]]:
    for raw in lines:
        try:
            event = json.loads(raw.decode("utf-8").strip(), parse_constant=parsing._invalid_constant)
        except (UnicodeError, ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            yield event


class _Scan:
    def __init__(self) -> None:
        self.seq = self.events = self.progress_seq = self.success_seq = 0
        self.signal, self.signal_seq, self.saw_result = "", 0, False
        self.claude_codes: List[str] = []
        self.claude_denials: Any = None

    def record(self, outcome: Optional[str]) -> None:
        if outcome == "progress":
            self.progress_seq = self.seq
        elif outcome == "success":
            self.success_seq = self.seq
        elif outcome in ("429", "5xx"):
            self.signal, self.signal_seq = outcome, self.seq

    def upstream(self) -> str:
        if self.signal and self.signal_seq > max(self.progress_seq, self.success_seq):
            return self.signal
        return ""


def _content_progress(content: Any) -> bool:
    if _text(content):
        return True
    blocks = content[:100] if isinstance(content, list) else []
    return any(isinstance(block, dict) and (
        "tool" in _lower(block.get("type")) or _text(block.get("text")) or _text(block.get("thinking")))
        for block in blocks)


def _agy_failed(value: Any) -> bool:
    return isinstance(value, dict) and (
        bool(value.get("error") or value.get("is_error"))
        or (value.get("status") is not None and str(value.get("status")).strip().upper() not in ("", "SUCCESS")))


def _scan_event(agent: str, event: Dict[str, Any]) -> Optional[str]:
    kind = event.get("type") or event.get("event")
    if agent == "claude":
        if kind == "result":
            if agents.claude_result_is_error(event):
                return _status_of(event) or _api_status(event.get("result"))
            return "success"
        if kind == "system" and event.get("subtype") == "api_retry":
            return _status_of(event)
        if kind in ("assistant", "user"):
            message = event.get("message")
            return "progress" if isinstance(message, dict) and _content_progress(message.get("content")) else None
        if kind == "stream_event":
            stream = event.get("event")
            if isinstance(stream, dict) and stream.get("type") in ("content_block_start", "content_block_delta"):
                return "progress"
        return None
    if agent == "codex":
        if kind in ("turn.completed", "error", "turn.failed"):
            return "success" if kind == "turn.completed" else _status_of(event)
        item = event.get("item")
        if kind in ("item.started", "item.updated", "item.completed") and isinstance(item, dict):
            itype = _lower(item.get("type"))
            if itype in ("agent_message", "reasoning"):
                return "progress" if any(_text(item.get(k)) for k in ("text", "summary", "content", "delta")) else None
            if itype in _CODEX_ACTIONS and (kind == "item.started" or _any_nonempty(item, _CODEX_FIELDS)):
                return "progress"
        return None
    if agent == "agy":
        if kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict) and not any(
                    word in _lower(step.get("step_type")) for word in ("heartbeat", "ping", "keepalive", "init")):
                return "progress" if _any_nonempty(step, _AGY_KEYS) else None
            return None
        if kind == "error":
            return _status_of(event)
        if kind == "result":
            payload = event.get("result") if isinstance(event.get("result"), dict) else event
            if _agy_failed(event) or _agy_failed(payload):
                return _status_of(event) or _status_of(payload)
            return "success"
        return None
    if agent == "opencode":
        if kind in ("error", "retry"):
            return _status_of(event) or _status_of(event.get("part"))
        part = event.get("part")
        if not isinstance(part, dict):
            return None
        if kind == "step_finish" and part.get("reason") == "stop":
            return "success"
        if kind in ("text", "reasoning") and _text(part.get("text")):
            return "progress"
        if kind == "tool_use" and _text(part.get("tool")):
            return "progress"
        return None
    if agent == "pi":
        if kind == "agent_settled":
            return "success" if event.get("aborted") is False else None
        if kind in ("message_start", "message_update", "message_end"):
            message = event.get("message")
            assistant = message if isinstance(message, dict) and message.get("role") == "assistant" else {}
            if kind == "message_end" and _lower(assistant.get("stopReason")) == "error":
                return _status_of(assistant)
            if _content_progress(assistant.get("content")) or _lower(assistant.get("stopReason")) in ("tooluse", "tool_use"):
                return "progress"
            return "progress" if kind == "message_update" and (
                _text(event.get("delta")) or isinstance(event.get("delta"), dict)) else None
        if kind in ("tool_execution_start", "tool_execution_update", "tool_execution_end"):
            keys = ("toolName", "toolCallId", "toolCall", "args", "result", "partialResult")
            return "progress" if _any_nonempty(event, keys) else None
        if kind in ("auto_retry_start", "error"):
            return _status_of(event)
        if kind == "auto_retry_end":
            return "success" if event.get("success") is True else _status_of(event)
    return None


def _scan_stream(agent: str, path: Any, scan: _Scan) -> None:
    for event in _iter_events(_log_lines(path)):
        scan.events += 1
        scan.seq += 1
        if agent == "claude" and event.get("type") == "result":
            scan.saw_result = True
            if agents.claude_result_is_error(event):
                scan.claude_codes = agents.claude_result_error_codes(event)
                scan.claude_denials = event.get("permission_denials")
            else:
                scan.claude_codes = []
                scan.claude_denials = None
        scan.record(_scan_event(agent, event))


def _scan_claude_fallbacks(record: dict, artifacts: dict, scan: _Scan) -> None:
    if scan.saw_result or scan.signal_seq:
        return
    found = None
    for line in _log_lines(artifacts.get("stderr"), decode=True):
        found = _api_status(line) or found
    if not found and isinstance(record.get("stderr_preview"), str):
        found = _api_status(record["stderr_preview"])
    if not found and not scan.events and isinstance(record.get("result_preview"), str):
        found = _api_status(record["result_preview"])
    if found:
        scan.seq += 1
        scan.record(found)


def _auto_mode_allowed(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    if _lower(record.get("agent")) != "claude" or _lower(record.get("status")) != "failed":
        return False
    if record.get("timed_out") is True or record.get("interrupted") is True:
        return False
    error_kind = _lower(record.get("error_kind"))
    if error_kind not in ("", "process"):
        return False
    existing = record.get("diagnosis")
    if isinstance(existing, dict):
        kind = _lower(existing.get("kind"))
        if kind not in ("", "process_failure", "auto_mode_unchecked"):
            return False
    return True


def _claude_denial_tool(item: dict) -> str:
    for key in ("tool_name", "tool"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return agents.safe_claude_tool_name(value)
    return agents.CLAUDE_ANONYMOUS_TOOL


def _claude_denial_counts(value: Any) -> Tuple[int, Dict[str, int]]:
    if not isinstance(value, list):
        return 0, {}
    seen = set()
    counts: Dict[str, int] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        marker = item.get("auto_mode_unchecked")
        if not (isinstance(marker, str) and marker == agents.AUTO_MODE_UNCHECKED):
            continue
        tool_use_id = item.get("tool_use_id")
        if not (isinstance(tool_use_id, str) and tool_use_id.strip()) or tool_use_id in seen:
            continue
        seen.add(tool_use_id)
        tool = _claude_denial_tool(item)
        counts[tool] = counts.get(tool, 0) + 1
    return sum(counts.values()), dict(sorted(counts.items()))


def _claude_auto_mode_marker(record: dict) -> bool:
    return any(
        isinstance(values, list) and agents.AUTO_MODE_UNCHECKED_CODE in values
        for values in (record.get("warnings"), record.get("errors"))
    )


def auto_mode_diagnosis(record: dict) -> Optional[dict]:
    """Pure metadata diagnosis for Claude auto-mode blocked tool calls; never reads logs."""
    if not _auto_mode_allowed(record):
        return None
    total, tools = _claude_denial_counts(record.get("permission_denials"))
    diagnosis: Dict[str, Any] = {"kind": "auto_mode_unchecked"}
    if total:
        diagnosis["blocked_tool_count"] = total
        diagnosis["blocked_tools"] = tools
        return diagnosis
    existing = record.get("diagnosis")
    existing_kind = _lower(existing.get("kind")) if isinstance(existing, dict) else ""
    if existing_kind == "auto_mode_unchecked" or _claude_auto_mode_marker(record):
        return diagnosis
    return None


def _auto_mode_failure(record: dict, scan: _Scan) -> Optional[dict]:
    if not _auto_mode_allowed(record):
        return None
    diagnosis = auto_mode_diagnosis(record)
    if diagnosis is not None:
        if "blocked_tool_count" not in diagnosis:
            total, tools = _claude_denial_counts(scan.claude_denials)
            if total:
                diagnosis = dict(diagnosis, blocked_tool_count=total, blocked_tools=tools)
        return diagnosis
    if agents.AUTO_MODE_UNCHECKED_CODE not in scan.claude_codes:
        return None
    diagnosis = {"kind": "auto_mode_unchecked"}
    total, tools = _claude_denial_counts(scan.claude_denials)
    if total:
        diagnosis["blocked_tool_count"] = total
        diagnosis["blocked_tools"] = tools
    return diagnosis


_ADVICE = {
    "upstream_429": (
        "Rate limited (429). Retry with backoff, lower concurrency or switch --agent. "
        "Check prior write operations first."
    ),
    "upstream_5xx": (
        "Upstream error (5xx). Retry with backoff or switch --agent. Check prior write operations first."
    ),
    "timeout_progress": (
        "Timed out after visible progress. Inspect partial changes, narrow the task or increase --timeout{label}. "
        "Use rework --fresh for remaining work."
    ),
    "timeout_progress_review": (
        "Timed out after visible progress. Narrow the review scope with --focus or increase --timeout{label}."
    ),
    "timeout_no_progress": (
        "Timed out with no visible progress. Check whether the process is stuck and inspect logs. "
        "Reassess --timeout{label}, use rework --fresh or switch --agent."
    ),
    "timeout_no_progress_review": (
        "Timed out with no visible progress. Check whether the process is stuck, reassess --timeout{label} "
        "and start a fresh review or switch --agent."
    ),
    "interrupted": "Round interrupted. Check for active processes and partial changes before retrying.",
    "protocol_failure": (
        "Invalid output. Inspect stderr and check write operations before starting rework --fresh."
    ),
    "protocol_failure_review": "Invalid review output. Inspect stderr and narrow the review scope or switch --agent.",
    "process_failure": "Agent process error. Inspect stderr and partial changes. Use rework --fresh or switch --agent.",
    "process_failure_review": "Review process error. Inspect stderr and check the CLI before retrying or switching --agent.",
    "auto_mode_unchecked": (
        "Claude auto mode returned no verdict for tool calls, so they were not executed. "
        "Inspect tool logs and partial changes before retrying with rework --fresh or switching --agent."
    ),
}


def diagnose_failure(record: dict, timeout: int) -> dict:
    """Classify failed rounds using only protocol events and redacted previews."""
    agent, role = _lower(record.get("agent")), _lower(record.get("role"))
    status, error_kind = _lower(record.get("status")), _lower(record.get("error_kind"))
    if error_kind == "interrupted" or status == "interrupted":
        kind = "interrupted"
    else:
        is_timeout = (error_kind == "timeout" or status in ("timeout", "timed_out", "timedout")
                      or record.get("timed_out") is True)
        artifacts = record.get("artifacts") if isinstance(record.get("artifacts"), dict) else {}
        scan = _Scan()
        if agent in agents.AGENT_NAMES:
            _scan_stream(agent, artifacts.get("stdout"), scan)
            if agent == "claude":
                _scan_claude_fallbacks(record, artifacts, scan)
        upstream = scan.upstream()
        if upstream:
            kind = f"upstream_{upstream}"
        elif is_timeout:
            preview = record.get("result_preview")
            progress = bool(scan.progress_seq) or (isinstance(preview, str) and bool(preview[:65536].strip()))
            kind = "timeout_progress" if progress else "timeout_no_progress"
        elif error_kind in ("protocol", "schema"):
            kind = "protocol_failure"
        else:
            auto = _auto_mode_failure(record, scan)
            if auto is not None:
                auto["advice"] = _ADVICE["auto_mode_unchecked"]
                return auto
            kind = "process_failure"
    key = f"{kind}_review" if role == "review" and f"{kind}_review" in _ADVICE else kind
    label = f" (currently {timeout}s)" if type(timeout) is int and timeout > 0 else ""
    return {"kind": kind, "advice": _ADVICE[key].format(label=label)}


def latest_round_log(task_dir: Path, record: dict) -> Optional[Path]:
    """Use the round's local log names, never artifact paths from saved state."""
    role, number = record.get("role"), record.get("round")
    if role not in ("work", "rework", "review", "verify") or type(number) is not int or number < 1:
        return None
    pattern = f"{role}-r{number}" + ("-c*.*" if role == "verify" else ".*")
    latest = None
    try:
        if task_dir.is_symlink() or task_dir.parent.is_symlink():
            return None
        for path in task_dir.glob(pattern):
            if path.suffix not in (".stdout", ".stderr"):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
                continue
            candidate = (info.st_mtime_ns, path)
            if latest is None or candidate > latest:
                latest = candidate
    except OSError:
        return None
    return latest[1] if latest else None


def _field(obj: dict, *keys: str) -> str:
    return next((obj[key] for key in keys if _text(obj.get(key))), "")


def _error_detail(event: dict) -> str:
    for obj in (event, agents._object(event.get("part"))):
        error = agents._object(obj.get("error"))
        for source in (obj, error, agents._object(error.get("data"))):
            detail = _field(source, "message", "errorMessage", "finalError", "error", "result")
            if detail:
                return detail
            for key in ("error_status", "status_code", "statusCode", "httpStatusCode", "status"):
                value = source.get(key)
                if type(value) is int or _text(value):
                    return str(value)
    return ""


def _content_lines(content: Any) -> Iterator[str]:
    if _text(content):
        yield f"[text] {content}"
    for block in state.as_list(content):
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("tool_use", "toolCall", "tool_call"):
            yield "[tool] " + (_field(block, "name", "tool") or "tool call")
        elif block.get("type") in ("text", "text_delta") and _text(block.get("text")):
            yield "[text] " + block["text"]


def _activity_lines(agent: str, event: dict) -> Iterator[str]:
    """Select visible activity, not whole messages, tool inputs or tool results."""
    kind = event.get("type") or event.get("event")
    if kind in ("error", "turn.failed") or (kind == "auto_retry_end" and event.get("success") is False):
        yield "[error] " + (_error_detail(event) or "request failed")
    elif kind in ("retry", "auto_retry_start") or (kind == "system" and event.get("subtype") == "api_retry"):
        yield "[retry] " + (_error_detail(event) or "retrying request")
    elif agent == "claude":
        if kind == "assistant":
            yield from _content_lines(agents._object(event.get("message")).get("content"))
        elif kind == "stream_event":
            stream = agents._object(event.get("event"))
            yield from _content_lines([stream.get("content_block"), stream.get("delta")])
        elif kind == "result":
            if agents.claude_result_is_error(event):
                if agents.AUTO_MODE_UNCHECKED_CODE in agents.claude_result_error_codes(event):
                    yield "[error] " + agents.AUTO_MODE_UNCHECKED_CODE
                else:
                    yield "[error] " + (_error_detail(event) or "request failed")
            else:
                yield "[done] " + (_field(event, "result", "subtype") or "completed")
    elif agent == "codex":
        if kind == "turn.completed":
            yield "[done] turn completed"
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = agents._object(event.get("item"))
            action = item.get("type")
            if action == "agent_message":
                yield from _content_lines(item.get("text") or item.get("content"))
            elif action in _CODEX_ACTIONS:
                yield "[tool] " + (_field(item, "command", "tool", "name") or action)
    elif agent == "agy":
        if kind == "step_update":
            step = agents._object(event.get("step_update"))
            tool = _field(agents._object(step.get("tool_info")), "name") or _field(step, "tool_name")
            if tool:
                yield "[tool] " + tool
            elif _scan_event(agent, event) == "progress":
                yield from _content_lines(_field(step, "text_delta", "text", "response", "message", "delta"))
        elif kind == "result":
            result = agents._object(event.get("result")) or event
            if _agy_failed(event) or _agy_failed(result):
                yield "[error] " + (_error_detail(result) or _error_detail(event) or "request failed")
            else:
                yield "[done] " + (_field(result, "response", "result") or "completed")
    elif agent == "opencode":
        part = agents._object(event.get("part"))
        if kind == "tool_use" and _text(part.get("tool")):
            yield "[tool] " + part["tool"]
        elif kind == "text":
            yield from _content_lines(part.get("text"))
        elif kind == "step_finish" and part.get("reason") == "stop":
            yield "[done] step finished"
    elif agent == "pi":
        message = agents._object(event.get("message"))
        if kind == "message_end" and message.get("role") == "assistant":
            if message.get("stopReason") == "error":
                yield "[error] " + (_error_detail(message) or "request failed")
            else:
                yield from _content_lines(message.get("content"))
        elif kind == "message_update":
            change = agents._object(event.get("assistantMessageEvent"))
            if change.get("type") == "text_delta":
                yield from _content_lines(change.get("delta"))
            elif not change:
                yield from _content_lines(event.get("delta"))
        elif kind in ("tool_execution_start", "tool_execution_update", "tool_execution_end"):
            yield "[tool] " + (_field(event, "toolName") or "tool execution")
        elif kind == "agent_settled":
            yield "[error] aborted" if event.get("aborted") else "[done] agent settled"


def _summary_line(text: str, *, collapse: bool) -> str:
    text = state.redact_secrets(text)
    text = " ".join(text.split()) if collapse else text.strip()
    return "".join(char if char.isprintable() else " " for char in text[:160])


def summarize_round_log(task_dir: Path, record: dict, *, tail: int = 20, raw: bool = False) -> Dict[str, Any]:
    path = latest_round_log(task_dir, record)
    empty = {"path": None, "mode": "empty", "lines": []}
    if path is None:
        return empty
    try:
        lines = process.read_log_tail(path, SUMMARY_BYTES, whole_lines=True).splitlines()
    except OSError:
        return empty
    agent = _lower(record.get("agent"))
    if not raw and record.get("role") != "verify" and agent in agents.AGENT_NAMES:
        events = [line for event in _iter_events(lines) for line in _activity_lines(agent, event)]
        if events:
            return {"path": str(path), "mode": "events",
                    "lines": [_summary_line(line, collapse=True) for line in events[-tail:]] if tail > 0 else []}
    text = [line.decode("utf-8", errors="replace") for line in lines if line.strip()]
    return {"path": str(path), "mode": "raw",
            "lines": [_summary_line(line, collapse=False) for line in text[-tail:]] if tail > 0 else []}


def cmd_logs(args: argparse.Namespace) -> None:
    task_id = state.validate_task_id(args.task_id)
    records = state.load_state(task_id)["rounds"]
    number = getattr(args, "round", None)
    if number is not None and not 1 <= number <= len(records):
        raise SystemExit(f"Round {number} not found for {task_id}.")
    tail = getattr(args, "tail", 20)
    if tail < 1:
        raise SystemExit("--tail must be positive")
    record = records[(number or len(records)) - 1] if records else {}
    result = summarize_round_log(state.task_dir_for(task_id), record, tail=tail, raw=getattr(args, "raw", False))
    source = state.redact_secrets(Path(result["path"]).name) if result["path"] else "-"
    agent = record.get("agent") if record.get("agent") in agents.AGENT_NAMES else "-"
    print(f"task_id={task_id} round={record.get('round', '-')} role={record.get('role', '-')} "
          f"agent={agent} mode={result['mode']} source={source}")
    if not result["lines"]:
        print("No logs found.")
    for line in result["lines"]:
        print(line)
