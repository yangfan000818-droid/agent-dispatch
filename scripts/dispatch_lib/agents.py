from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Dict, Iterator, List, Optional

from . import state, parsing, process


MAX_FINAL_MESSAGE_BYTES = 2 * 1024 * 1024
EFFORT_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
AGENT_NAMES = ("claude", "codex", "agy", "pi")
PI_REVIEW_TOOLS = "read,grep,find,ls"
PI_SESSION_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
AGY_MODES = ("accept-edits", "auto", "plan")
CLAUDE_PERMISSION_MODES = (
    "acceptEdits",
    "auto",
    "bypassPermissions",
    "manual",
    "dontAsk",
    "plan",
)
CLAUDE_READONLY_DISALLOWED_TOOLS = ["Edit", "Write", "NotebookEdit", "MultiEdit"]


def validate_effort(effort: Optional[str], agent: Optional[str] = None) -> Optional[str]:
    if not effort:
        return None
    val = effort.strip()
    if not val:
        return None
    if not EFFORT_RE.match(val):
        raise SystemExit(f"Invalid --effort value: {effort!r}")
    if agent in ("claude", "agy", "pi"):
        allowed = ("low", "medium", "high", "xhigh", "max")
        if agent == "agy":
            allowed = ("none",) + allowed
        elif agent == "pi":
            allowed = ("off", "minimal") + allowed
        if val not in allowed:
            raise SystemExit(f"Invalid --effort for {agent}: choose from {', '.join(allowed)}")
    return val


def effective_policy(agent: str, cwd: Path, *, review: bool, mode: Optional[str],
                     effort: Optional[str]) -> dict:
    validate_permission_mode(agent, mode)
    validate_effort(effort, agent)
    if agent not in AGENT_NAMES or not state.resolve_bin(agent):
        raise SystemExit(f"`{agent}` CLI not found in PATH.")
    return policy_settings(agent, cwd, review=review, mode=mode)


def policy_settings(agent: str, cwd: Path, *, review: bool, mode: Optional[str]) -> dict:
    sandbox = None
    if agent == "codex":
        sandbox = "read-only" if review else "workspace-write"
    elif agent == "agy":
        mode = "plan" if review else mode or "auto"
        sandbox = review
    elif agent == "claude":
        if review:
            mode = "plan"
        elif mode is None:
            mode = detect_claude_default_permission_mode(cwd)
            if mode in (None, "default", "manual", "plan"):
                mode = "acceptEdits"
            validate_permission_mode(agent, mode)
    policy = {"readonly": review, "permission_mode": mode, "sandbox": sandbox}
    if agent == "pi" and review:
        policy["tools"] = PI_REVIEW_TOOLS
    return policy


def detect_configured_model(agent: str) -> Optional[str]:
    """Read-only lookup of the configured default model from agent settings."""
    try:
        if agent == "pi":
            agent_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
            directory = Path(agent_dir).expanduser() if agent_dir else Path.home() / ".pi" / "agent"
            data = json.loads((directory / "settings.json").read_text(encoding="utf-8"))
            model = _text(data.get("defaultModel")).strip()
            provider = _text(data.get("defaultProvider")).strip()
            if model:
                return f"{provider}/{model}" if provider else model
        if agent == "claude":
            cfg = Path.home() / ".claude" / "settings.json"
            if not cfg.is_file():
                return None
            data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                env = data.get("env") if isinstance(data.get("env"), dict) else {}
                for val in (
                    data.get("model"), env.get("ANTHROPIC_MODEL"),
                    env.get("ANTHROPIC_DEFAULT_SONNET_MODEL"),
                    env.get("ANTHROPIC_DEFAULT_OPUS_MODEL"),
                    env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
                ):
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        elif agent == "codex":
            codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
            codex_home = Path(codex_home_raw).expanduser() if codex_home_raw else (Path.home() / ".codex")
            cfg = codex_home / "config.toml"
            if not cfg.is_file():
                return None
            config = cfg.read_text(encoding="utf-8", errors="replace")
            try:
                import tomllib
            except ImportError:
                pass
            else:
                val = tomllib.loads(config).get("model")
                return val.strip() if isinstance(val, str) and val.strip() else None
            for raw_line in config.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    break
                match = re.match(r"""^model\s*=\s*(?:"([^"]+)"|'([^']+)')""", line)
                if match:
                    return (match.group(1) or match.group(2) or "").strip() or None
        elif agent == "agy":
            cfg = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
            if not cfg.is_file():
                return None
            data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                for key in ("model", "selectedModel", "defaultModel"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    except Exception:
        return None
    return None


def detect_claude_default_permission_mode(cwd: Optional[Path] = None) -> Optional[str]:
    """Read-only lookup of Claude Code's permissions.defaultMode across local/project/user settings."""
    candidates: List[Path] = []
    if cwd is not None:
        cwd_resolved = cwd.resolve()
        candidates.extend([
            cwd_resolved / ".claude" / "settings.local.json",
            cwd_resolved / ".claude" / "settings.json",
        ])
        root = next((parent for parent in (cwd_resolved, *cwd_resolved.parents) if (parent / ".git").exists()), None)
        if root is not None and root != cwd_resolved:
            candidates.extend([
                root / ".claude" / "settings.local.json",
                root / ".claude" / "settings.json",
            ])
    home_claude = Path.home() / ".claude"
    candidates.extend([
        home_claude / "settings.local.json",
        home_claude / "settings.json",
    ])
    seen: set = set()
    for cfg in candidates:
        if cfg in seen:
            continue
        seen.add(cfg)
        try:
            if not cfg.is_file():
                continue
            data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                perms = data.get("permissions")
                if isinstance(perms, dict):
                    mode = perms.get("defaultMode")
                    if isinstance(mode, str) and mode.strip():
                        return mode.strip()
        except Exception:
            continue
    return None


def validate_permission_mode(agent: str, permission_mode: Optional[str]) -> None:
    if permission_mode is None:
        return
    if agent in ("codex", "pi"):
        raise SystemExit(f"--permission-mode is not supported with --agent {agent}.")
    if agent == "agy" and permission_mode not in AGY_MODES:
        raise SystemExit(
            f"Unsupported agy mode: {permission_mode!r} (allowed: {', '.join(AGY_MODES)})"
        )
    if agent == "claude" and permission_mode not in CLAUDE_PERMISSION_MODES:
        raise SystemExit(
            f"Unsupported claude permission mode: {permission_mode!r} (allowed: {', '.join(CLAUDE_PERMISSION_MODES)})"
        )


def _text(value: Any) -> str:
    return value if isinstance(value, str) and value.strip() else ""


def _object(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _has_payload(text: str, structured: Any) -> bool:
    return bool(text) or (isinstance(structured, (dict, list)) and bool(structured))


def _events(path: Path, key: str, errors: List[str]) -> Iterator[Dict[str, Any]]:
    try:
        for event in parsing.iter_ndjson(path):
            if not _text(event.get(key)):
                raise ValueError(f"missing NDJSON event field {key}")
            yield event
    except (OSError, ValueError) as exc:
        errors.append(f"protocol error: {exc}")


def parse_claude_output(stdout_path: Path) -> Dict[str, Any]:
    session_id = None
    result: Dict[str, Any] = {}
    partial = ""
    errors: List[str] = []
    for event in _events(stdout_path, "type", errors):
        session_id = _text(event.get("session_id")) or session_id
        if event["type"] == "assistant":
            for block in state.as_list(_object(event.get("message")).get("content")):
                if _object(block).get("type") == "text":
                    partial = _text(block.get("text")) or partial
        elif event["type"] == "result":
            result = event
            if not errors and (result.get("is_error") or _text(result.get("subtype")).lower().startswith("error")):
                errors.append("Claude reported an error result")
    text = _text(result.get("result"))
    structured = result.get("structured_output")
    if not result or not session_id or not _has_payload(text, structured):
        errors.append("Claude protocol error: missing result, session_id or payload")
    return {
        "session_id": session_id,
        "result_text": text if result else partial,
        "structured_output": structured,
        "parsed_is_error": bool(errors),
        "errors": errors,
        "cost_usd": result.get("total_cost_usd"),
        "usage": result.get("usage"),
        "models_used": list(_object(result.get("modelUsage"))),
        "permission_denials": state.as_list(result.get("permission_denials")),
    }


def _codex_final_message(path: Path, warnings: List[str]) -> str:
    try:
        if path.is_file():
            with path.open("rb") as stream:
                message = stream.read(MAX_FINAL_MESSAGE_BYTES + 1)
            if len(message) <= MAX_FINAL_MESSAGE_BYTES:
                return message.decode("utf-8").strip()
            warnings.append("Codex -o message exceeds size limit")
    except (OSError, UnicodeError):
        warnings.append("Cannot read Codex -o message")
    return ""


def parse_codex_jsonl(stdout_path: Path, out_last_msg: Optional[Path] = None) -> Dict[str, Any]:
    thread_id = detected_model = usage = None
    completed = False
    message = ""
    errors: List[str] = []
    warnings: List[str] = []
    for event in _events(stdout_path, "type", errors):
        detected_model = _text(event.get("model")) or detected_model
        kind = event["type"]
        if kind == "thread.started":
            thread_id = _text(event.get("thread_id")) or thread_id
        elif kind == "turn.completed":
            completed = True
            usage = event.get("usage")
        elif kind == "item.completed":
            item = _object(event.get("item"))
            if item.get("type") == "agent_message" and item.get("phase") != "commentary":
                message = _text(item.get("text"))
        elif kind == "turn.failed" and not errors:
            errors.append("Codex turn.failed")
        elif kind == "error" and not warnings:
            warnings.append("Codex emitted an intermediate error event")
    if out_last_msg is not None:
        message = _codex_final_message(out_last_msg, warnings) or message
    if not completed or not message:
        errors.append("Codex protocol error: missing turn.completed or final agent message")
    return {
        "session_id": thread_id,
        "detected_model": detected_model,
        "usage": usage,
        "result_text": message,
        "parsed_is_error": bool(errors),
        "errors": errors,
        "warnings": warnings,
    }


def parse_agy_stream_json(stdout_path: Path, *, expect_schema: bool = False) -> Dict[str, Any]:
    session_id = detected_model = None
    result: Dict[str, Any] = {}
    denials: List[Any] = []
    errors: List[str] = []
    for event in _events(stdout_path, "event", errors):
        session_id = _text(event.get("conversation_id")) or session_id
        kind = event["event"]
        if kind == "init":
            detected_model = _text(_object(event.get("init")).get("model")) or None
        elif kind == "step_update":
            step = _object(event.get("step_update"))
            session_id = _text(step.get("conversation_id")) or session_id
            tool = _object(step.get("tool_info"))
            error = _object(tool.get("error"))
            message = _text(error.get("message"))
            if "permission" in (_text(error.get("type")) + message).lower() or "denied" in message.lower():
                if len(denials) < 100:
                    name = _text(tool.get("name")) or _text(step.get("tool_name"))
                    denials.append({"tool": name[:128], "message": message[:512]})
        elif kind == "error" and not errors:
            errors.append("agy reported an error event")
        elif kind == "result":
            result = event["result"] if isinstance(event.get("result"), dict) else event
            session_id = _text(result.get("conversation_id")) or session_id
            if not errors and any(
                obj.get("error") or obj.get("is_error") or state.as_str(obj.get("status")).upper() not in ("", "SUCCESS")
                for obj in (event, result)
            ):
                errors.append("agy reported an unsuccessful result")
    structured = result.get("structured_output")
    response = result.get("response") if result.get("response") is not None else result.get("result")
    text = _text(response)
    if isinstance(response, (dict, list)) and response:
        text = json.dumps(response, ensure_ascii=False)
        if expect_schema and structured is None:
            structured = response
    if not result or not _has_payload(text, structured):
        errors.append("agy protocol error: missing result or payload")
    return {
        "session_id": session_id,
        "detected_model": detected_model,
        "usage": result.get("usage"),
        "structured_output": structured,
        "permission_denials": denials + state.as_list(result.get("permission_denials")),
        "result_text": text or _text(result.get("error")),
        "parsed_is_error": bool(errors),
        "errors": errors,
    }


def parse_pi_jsonl(stdout_path: Path, resume_session: Optional[str] = None) -> Dict[str, Any]:
    session_id = None
    final: Dict[str, Any] = {}
    errors: List[str] = []
    settled = False
    for event in _events(stdout_path, "type", errors):
        kind = event["type"]
        if kind == "session":
            if session_id is not None:
                errors.append("Pi protocol error: multiple session headers")
            session_id = _text(event.get("id"))
        elif kind == "agent_start":
            final = {}
            settled = False
        elif kind == "message_end":
            message = _object(event.get("message"))
            if message.get("role") == "assistant":
                final = message
                settled = False
        elif kind == "agent_settled":
            settled = event.get("aborted") is False
        elif kind == "auto_retry_end" and event.get("success") is False:
            errors.append("Pi exhausted automatic retries")
        elif kind == "error":
            errors.append("Pi reported an error event")

    if not session_id or not PI_SESSION_ID.fullmatch(session_id):
        errors.append("Pi protocol error: missing or invalid session ID")
        session_id = None
    elif resume_session and session_id != resume_session:
        errors.append("Pi resumed a different session")
    if not settled:
        errors.append("Pi protocol error: missing or aborted agent_settled")
    text = "".join(
        block["text"] for block in state.as_list(final.get("content"))
        if _object(block).get("type") == "text" and isinstance(block.get("text"), str)
    )
    if final.get("stopReason") != "stop":
        reason = _text(final.get("stopReason")) or "missing stopReason"
        detail = _text(final.get("errorMessage"))
        errors.append(f"Pi incomplete response ({reason}) {detail}".rstrip())
    elif not text.strip():
        errors.append("Pi protocol error: missing final assistant text")
    model = _text(final.get("model"))
    provider = _text(final.get("provider"))
    if provider and model:
        model = f"{provider}/{model}"
    return {
        "session_id": session_id,
        "models_used": [model] if model else [],
        "usage": final.get("usage"),
        "result_text": text,
        "parsed_is_error": bool(errors),
        "errors": errors,
    }


def _agent_result(agent: str, run: process.ProcessResult, parsed: Dict[str, Any], model: Optional[str]) -> Dict[str, Any]:
    models = parsed.get("models_used")
    errors = list(parsed["errors"])
    if not run.output_complete:
        errors.append("Incomplete process output; cannot verify agent response")
    if not models:
        resolved = model or parsed.get("detected_model") or detect_configured_model(agent)
        models = [resolved] if resolved else []
    return {
        "agent": agent,
        "exit_code": run.exit_code,
        "timed_out": run.timed_out,
        "interrupted": run.interrupted,
        "output_complete": run.output_complete,
        "is_error": (run.exit_code != 0 or run.timed_out or run.interrupted
                     or not run.output_complete or parsed["parsed_is_error"]),
        "duration_sec": run.duration_sec,
        "session_id": parsed["session_id"],
        "models_used": models,
        "cost_usd": parsed.get("cost_usd"),
        "usage": parsed.get("usage"),
        "permission_denials": parsed.get("permission_denials", []),
        "result_text": parsed["result_text"],
        "structured_output": parsed.get("structured_output"),
        "warnings": parsed.get("warnings", []),
        "errors": errors,
    }


def invoke_claude(
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    resume_session: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    permission_mode: Optional[str] = None,
    disallowed_tools: Optional[List[str]] = None,
    json_schema_path: Optional[Path] = None,
    timeout: int = 900,
    *,
    stdout_path: Path,
    stderr_path: Path,
    progress_label: str,
    on_heartbeat: Optional[Callable[[], None]] = None,
    on_start: Optional[Callable[[int], None]] = None,
    git_isolated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    bin_path = state.resolve_bin("claude")
    if not bin_path:
        raise SystemExit("`claude` CLI not found in PATH.")

    validate_permission_mode("claude", permission_mode)
    is_review = role == "reviewer"
    policy = policy_settings("claude", cwd, review=is_review, mode=permission_mode)
    permission_mode = policy["permission_mode"]
    if is_review:
        disallowed_tools = CLAUDE_READONLY_DISALLOWED_TOOLS

    effort = validate_effort(effort, "claude")
    cmd = [bin_path, "-p", "--disable-slash-commands", "--output-format", "stream-json",
           "--verbose", "--permission-prompts", "none"]
    if resume_session:
        cmd += ["--resume", resume_session]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if permission_mode:
        cmd += ["--permission-mode", permission_mode]
    if disallowed_tools:
        cmd.append(f"--disallowed-tools={','.join(disallowed_tools)}")
    if json_schema_path:
        schema_str = json.dumps(json.loads(json_schema_path.read_text(encoding="utf-8")))
        cmd += ["--json-schema", schema_str]

    run = process.run_subprocess_managed(
        cmd, input_text=prompt, cwd=cwd,
        env=state.make_child_env(role, task_id, git_isolated_root=git_isolated_root), timeout=timeout,
        stdout_path=stdout_path, stderr_path=stderr_path, progress_label=progress_label,
        on_heartbeat=on_heartbeat, on_start=on_start,
    )
    return _agent_result("claude", run, parse_claude_output(run.stdout_path), model)


def invoke_codex(
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    out_last_msg: Path,
    sandbox: str = "read-only",
    resume_session: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    output_schema_path: Optional[Path] = None,
    in_git: bool = True,
    timeout: int = 600,
    *,
    stdout_path: Path,
    stderr_path: Path,
    progress_label: str,
    on_heartbeat: Optional[Callable[[], None]] = None,
    on_start: Optional[Callable[[int], None]] = None,
    git_isolated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    bin_path = state.resolve_bin("codex")
    if not bin_path:
        raise SystemExit("`codex` CLI not found in PATH.")

    if sandbox not in ("read-only", "workspace-write"):
        raise SystemExit(f"Unsupported codex sandbox: {sandbox!r}")
    if role == "reviewer":
        sandbox = policy_settings("codex", cwd, review=True, mode=None)["sandbox"]
    effort = validate_effort(effort, "codex")
    cmd = [bin_path, "-s", sandbox, "-a", "never", "exec"]
    if resume_session:
        cmd.append("resume")
    if effort:
        cmd += ["-c", f'model_reasoning_effort="{effort}"']
    cmd += ["--json", "-o", str(out_last_msg)]
    if model:
        cmd += ["-m", model]
    if output_schema_path:
        cmd += ["--output-schema", str(output_schema_path)]
    if not in_git:
        cmd.append("--skip-git-repo-check")
    if resume_session:
        cmd.append(resume_session)
    cmd.append("-")

    out_last_msg.unlink(missing_ok=True)
    run = process.run_subprocess_managed(
        cmd, input_text=prompt, cwd=cwd,
        env=state.make_child_env(role, task_id, git_isolated_root=git_isolated_root), timeout=timeout,
        stdout_path=stdout_path, stderr_path=stderr_path, progress_label=progress_label,
        on_heartbeat=on_heartbeat, on_start=on_start,
    )
    return _agent_result("codex", run, parse_codex_jsonl(run.stdout_path, out_last_msg), model)


def invoke_agy(
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    mode: str = "auto",
    sandbox: bool = False,
    resume_session: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    json_schema_path: Optional[Path] = None,
    timeout: int = 900,
    *,
    stdout_path: Path,
    stderr_path: Path,
    progress_label: str,
    on_heartbeat: Optional[Callable[[], None]] = None,
    on_start: Optional[Callable[[int], None]] = None,
    git_isolated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    bin_path = state.resolve_bin("agy")
    if not bin_path:
        raise SystemExit("`agy` CLI not found in PATH.")

    validate_permission_mode("agy", mode)
    policy = policy_settings("agy", cwd, review=(role == "reviewer"), mode=mode)
    mode = policy["permission_mode"]
    sandbox = bool(policy["sandbox"]) or bool(sandbox)
    effort = validate_effort(effort, "agy")
    cmd = [bin_path, "--disable-slash-commands", "--input-format", "stream-json",
           "--output-format", "stream-json", "--mode", mode]
    if sandbox:
        cmd.append("--sandbox")
    if resume_session:
        cmd += ["--conversation", resume_session]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if json_schema_path:
        cmd += ["--json-schema", str(json_schema_path)]

    stdin_payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
    run = process.run_subprocess_managed(
        cmd, input_text=stdin_payload, cwd=cwd,
        env=state.make_child_env(role, task_id, git_isolated_root=git_isolated_root), timeout=timeout,
        stdout_path=stdout_path, stderr_path=stderr_path, progress_label=progress_label,
        on_heartbeat=on_heartbeat, on_start=on_start,
    )
    parsed = parse_agy_stream_json(run.stdout_path, expect_schema=bool(json_schema_path))
    return _agent_result("agy", run, parsed, model)


def invoke_pi(
    prompt: str,
    cwd: Path,
    role: str,
    task_id: str,
    resume_session: Optional[str] = None,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    timeout: int = 900,
    *,
    stdout_path: Path,
    stderr_path: Path,
    progress_label: str,
    on_heartbeat: Optional[Callable[[], None]] = None,
    on_start: Optional[Callable[[int], None]] = None,
    git_isolated_root: Optional[Path] = None,
) -> Dict[str, Any]:
    bin_path = state.resolve_bin("pi")
    if not bin_path:
        raise SystemExit("`pi` CLI not found in PATH.")
    effort = validate_effort(effort, "pi")
    session_dir = stdout_path.parent / f"pi-{role}"
    state.ensure_dir_private(session_dir)
    cmd = [bin_path, "--print", "--mode", "json", "--session-dir", str(session_dir)]
    if role == "reviewer":
        cmd += ["--no-approve", "--no-extensions", "--no-mcp", "--tools", PI_REVIEW_TOOLS]
    if resume_session:
        if not PI_SESSION_ID.fullmatch(resume_session):
            raise SystemExit("Invalid Pi session ID.")
        cmd += ["--session", resume_session]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--thinking", effort]

    run = process.run_subprocess_managed(
        cmd, input_text=prompt, cwd=cwd,
        env=state.make_child_env(role, task_id, git_isolated_root=git_isolated_root), timeout=timeout,
        stdout_path=stdout_path, stderr_path=stderr_path, progress_label=progress_label,
        on_heartbeat=on_heartbeat, on_start=on_start,
    )
    return _agent_result("pi", run, parse_pi_jsonl(run.stdout_path, resume_session), model)
