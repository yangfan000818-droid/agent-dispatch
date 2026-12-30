from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from typing import Optional

from . import agents, diagnostics, parsing, process, progress, prompts, state, workspace


WORKER_ROLES = ("work", "rework")
PREVIEW_BYTES = 16_000
REVIEW_STREAM_CHARS = 2000
REVIEW_FAIL_STREAM_CHARS = 4000
SESSION_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")
ZERO_TESTS = re.compile(r"\b(?:ran 0 tests?|collected 0 items?|no tests (?:ran|found))\b", re.IGNORECASE)


def _latest(task: dict, *roles: str) -> Optional[dict]:
    return next((entry for entry in reversed(task["rounds"]) if entry["role"] in roles), None)


def current_checks(records: list[dict]) -> tuple[dict, dict]:
    """Only the latest check of each role since the last implementation round."""
    latest = {}
    for record in reversed(records):
        if record["role"] in WORKER_ROLES:
            break
        latest.setdefault(record["role"], record)
    return latest.get("verify", {}), latest.get("review", {})


def evidence_warnings(verify: dict, review: dict, *, live: Optional[dict] = None) -> list[str]:
    """Prioritize actionable evidence gaps, preferring live freshness over saved observations."""
    saved = [w for w in state.as_list(review.get("warnings")) if isinstance(w, str)]
    warnings = [w for w in saved if w.startswith("verdict_inconsistency:")]
    warnings.extend(w for w in saved if w.startswith("review_evidence_missing:"))
    warnings.extend(w for w in saved if w.startswith("verdict_advisory:") and "UNVERIFIED" in w)
    if live is not None:
        for role, entry in live.items():
            if entry and entry["freshness"] in ("stale", "unknown"):
                warnings.append(f"{role} R{entry['round']} freshness: {entry['freshness']}")
    elif review.get("round", 0) > verify.get("round", 0):
        warnings.extend(w for w in saved if re.fullmatch(r"verify R[0-9]+ freshness: (stale|unknown)", w))
    if verify.get("output_complete") is False:
        warnings.append(f"verify_output_incomplete: verify R{verify['round']} output_complete=false")
    warnings.extend(w for w in state.as_list(verify.get("warnings"))
                    if isinstance(w, str) and w.startswith("zero_tests:"))
    return list(dict.fromkeys(warnings))


def _policy(args: argparse.Namespace, agent: Optional[str], cwd: Path, previous: Optional[dict]) -> dict:
    review = args.command == "review"
    mode = getattr(args, "permission_mode", None)
    if args.command == "rework" and previous and previous["agent"] == agent and mode is None:
        mode = previous["policy"]["permission_mode"]
    if agent is None:
        return {"readonly": args.readonly, "permission_mode": None, "sandbox": None}
    return agents.effective_policy(agent, cwd, review=review, mode=mode, effort=args.effort)


def _resume_reason(previous: Optional[dict], record: dict) -> Optional[str]:
    if not previous:
        return "no previous round"
    for key in ("task_id", "cwd", "agent"):
        if previous.get(key) != record[key]:
            return f"{key} changed"
    if previous["status"] != "completed":
        return f"previous round {previous['status']}"
    sid = previous.get("session_id")
    pattern = {"opencode": agents.OPENCODE_SESSION_ID, "pi": agents.PI_SESSION_ID}.get(record["agent"], SESSION_ID)
    if not isinstance(sid, str) or not pattern.fullmatch(sid):
        return "invalid session_id"
    if record["role"] == "review":
        if previous.get("policy") != record["policy"]:
            return "readonly policy changed"
        if previous.get("schema_valid") is not True:
            return "previous review schema invalid"
        audit = previous.get("observation") or {}
        if not audit.get("audit_complete") or audit.get("unexpected_edits") != []:
            return "previous review has unexpected_edits or incomplete audit"
    return None


def saved_resume_reason(task: dict, previous: dict) -> Optional[str]:
    """Check the default continuation against saved metadata without CLI preflight."""
    review = previous["role"] == "review"
    agent = task["default_reviewer"] if review else previous.get("agent")
    if agent not in agents.AGENT_NAMES:
        return "unknown agent"
    target = {"task_id": task["task_id"], "cwd": task["cwd"], "agent": agent,
              "role": "review" if review else "rework"}
    if review:
        target["policy"] = agents.policy_settings(agent, Path(task["cwd"]), review=True, mode=None)
    return _resume_reason(previous, target)


def _diagnostics(entry: dict) -> dict:
    fields = ("round", "agent", "status", "outcome", "error_kind", "exit_code", "stderr_preview")
    evidence = {key: entry[key] for key in fields if key in entry}
    audit = entry["observation"]
    for key in ("audit_complete", "coverage", "out_of_scope_files", "unexpected_edits"):
        evidence[key] = audit.get(key)
    evidence["warnings"] = entry["warnings"][:10]
    return evidence


def _worker_evidence(task: dict) -> Optional[dict]:
    worker = _latest(task, *WORKER_ROLES)
    if not worker:
        return None
    evidence = _diagnostics(worker)
    if worker["status"] == "completed":
        evidence["self_report"] = worker.get("result_preview", "")
    else:
        evidence["diagnostic"] = worker.get("result_preview", "")[:500]
    return evidence


def _verify_evidence(task: dict, current: dict) -> Optional[dict]:
    verify = _latest(task, "verify")
    if not verify:
        return None
    evidence = _diagnostics(verify)
    evidence.update(workspace.evidence_summary(task, current)["verify"] or {})
    fields = ("cmd", "outcome", "exit_code", "timed_out", "interrupted", "duration_sec",
              "output_complete", "truncated")
    commands = []
    for item in verify["commands"]:
        command = {key: item[key] for key in fields}
        limit = REVIEW_FAIL_STREAM_CHARS if item.get("outcome") != "PASS" else REVIEW_STREAM_CHARS
        # output_preview falls back to stderr for commands such as unittest.
        stdout = item["output_preview"] if item.get("stdout_size", 1) else ""
        for stream, preview in (("stdout", stdout), ("stderr", item["stderr_preview"])):
            if preview:
                command[stream] = state.redact_secrets(preview)[-limit:]
                if len(preview) > limit:
                    command["truncated"] = True
        commands.append(command)
    evidence["commands"] = commands
    return evidence


def _verify_command(command: str, run: process.ProcessResult) -> dict:
    if run.interrupted or run.timed_out:
        outcome = "ERROR"
    else:
        outcome = "FAIL" if run.exit_code else "PASS"
    stdout = process.read_tail_preview(run.stdout_path, PREVIEW_BYTES)
    stderr = process.read_tail_preview(run.stderr_path, PREVIEW_BYTES)
    return {
        "cmd": state.redact_secrets(command), "exit_code": run.exit_code, "outcome": outcome,
        "timed_out": run.timed_out, "interrupted": run.interrupted, "duration_sec": run.duration_sec,
        "stdout_path": str(run.stdout_path), "stderr_path": str(run.stderr_path),
        "stdout_size": run.stdout_size, "stderr_size": run.stderr_size,
        "output_complete": run.output_complete,
        "output_preview": stdout or stderr, "stderr_preview": stderr,
        "truncated": not run.output_complete or max(run.stdout_size, run.stderr_size) > PREVIEW_BYTES,
    }


class RoundRunner:
    def __init__(self, task: dict, cwd: Path, args: argparse.Namespace):
        self.task = task
        self.cwd = cwd
        self.args = args
        self.role = args.command
        self.directory = state.task_dir_for(task["task_id"])
        self.number = len(task["rounds"]) + 1
        self.prefix = self.directory / f"{self.role}-r{self.number}"
        self.worker = _latest(task, *WORKER_ROLES)
        self.git_isolated_root = state.git_isolation_root(task)
        self.agent = self._agent()
        self.policy = _policy(args, self.agent, cwd, self.worker)
        self.record = self._record()
        self.warnings = self.record["warnings"]
        self.artifacts = self.record["artifacts"]
        self.session = None
        self.resume_model = None
        self.review = None
        self.instructions = ""
        self.child_pgid: Optional[int] = None
        self.child_seq: int = 0
        self.child_lstart: Optional[str] = None

    def _agent(self) -> Optional[str]:
        if self.role == "verify":
            return None
        if self.args.agent:
            return self.args.agent
        if self.role == "review":
            return self.task["default_reviewer"]
        if self.role == "rework" and self.worker:
            return self.worker["agent"]
        return self.task["default_worker"]

    def _record(self) -> dict:
        return {
            "task_id": self.task["task_id"], "cwd": str(self.cwd),
            "round": self.number, "role": self.role, "agent": self.agent,
            "status": "running", "outcome": None, "started_at": None, "finished_at": None,
            "duration_sec": None, "exit_code": None, "error_kind": None, "policy": self.policy,
            "session_id": None, "resumed_from_round": None, "models_used": [], "cost_usd": None,
            "usage": None, "permission_denials": [], "schema_valid": None, "head": None,
            "observation": {
                "pre_snapshot": None, "post_snapshot": None, "coverage": "unknown",
                "audit_complete": False, "touched_files": None, "out_of_scope_files": [],
                "unexpected_edits": [], "audit_reasons": [],
            },
            "commands": [], "artifacts": {}, "warnings": [],
        }

    def preflight(self) -> None:
        if any(entry["status"] == "running" for entry in self.task["rounds"]):
            raise SystemExit("Task has an unfinished running round; inspect the audit before continuing.")
        tree = self.task.get("worktree") or {}
        if tree.get("applied") or tree.get("cleaned"):
            raise SystemExit("Task worktree has already been applied or cleaned; start a new task.")
        args = self.args
        if self.role == "verify":
            if not args.cmd or not all(command.strip() for command in args.cmd):
                raise SystemExit("Each --cmd must be non-empty.")
            return
        self.spec = (self.directory / "spec.md").read_text(encoding="utf-8")
        if self.role == "review":
            self.schema = state.REVIEW_SCHEMA_PATH.read_text(encoding="utf-8")
            if args.resume:
                self._resume(_latest(self.task, "review"))
        elif self.role == "rework":
            self.instructions = state.read_text_arg(args.feedback, args.feedback_file, "feedback")
            if not args.fresh:
                self._resume(self.worker)
        elif args.extra is not None or args.extra_file is not None:
            self.instructions = state.read_text_arg(args.extra, args.extra_file, "extra")

    def _resume(self, previous: Optional[dict]) -> None:
        reason = _resume_reason(previous, self.record)
        if reason:
            self.warnings.append(f"{self.role}_resume_fallback: {reason}; starting fresh")
        else:
            self.session = previous["session_id"]
            self.record["resumed_from_round"] = previous["round"]
            if self.agent == "opencode" and previous.get("models_used"):
                self.resume_model = previous["models_used"][0]

    def _snapshot(self, stage: str) -> dict:
        snapshot = workspace.observe_workspace(self.cwd)
        if stage == "pre":
            workspace.activate_pending_task(self.task, snapshot)
        path = Path(f"{self.prefix}-{stage}.json")
        state.write_private_text(path, json.dumps(snapshot, ensure_ascii=False) + "\n")
        self.record["observation"][stage + "_snapshot"] = str(path)
        self.record["head"] = snapshot["head"]
        if not snapshot["is_git"]:
            files = json.dumps(snapshot["files"], sort_keys=True).encode()
            self.record["head"] = hashlib.sha256(files).hexdigest()
        return snapshot

    def _publish(self, stage: str, *, telemetry: Optional[tuple] = None) -> None:
        if stage in ("preparing", "capturing_snapshot", "finished"):
            self.child_pgid = None
            self.child_lstart = None
        elapsed, stdout, stderr, idle = telemetry or (None, None, None, None)
        progress.write(
            self.record,
            stage,
            self.heartbeat_sec,
            child_pgid=self.child_pgid,
            child_seq=self.child_seq or None,
            child_lstart=self.child_lstart,
            elapsed_sec=elapsed,
            stdout_bytes=stdout,
            stderr_bytes=stderr,
            idle_sec=idle,
        )

    def _next_child_seq(self) -> None:
        self.child_seq += 1
        self.record["child_seq"] = self.child_seq
        self.child_pgid = None
        self.child_lstart = None
        state.save_state(self.task)

    def _on_child_start(self, pgid: int) -> None:
        self.child_pgid = pgid
        self.child_lstart = process.pgid_lstart(pgid)
        self._publish("verifying" if self.role == "verify" else "agent_running")

    def run(self) -> dict:
        self.before = self._snapshot("pre")
        self.record["started_at"] = state.utc_now()
        self.task["rounds"].append(self.record)
        self._next_child_seq()
        started = time.monotonic()
        self.heartbeat_sec = process.heartbeat_interval()
        try:
            self._publish("preparing")
            if self.role == "verify":
                self._verify()
            else:
                self._execute_agent()
        except KeyboardInterrupt:
            self._failure("interrupted", "interrupted")
            self.record["exit_code"] = 130
        except (Exception, SystemExit) as exc:
            if self.record["status"] in ("running", "completed"):
                self._failure("execution")
            self.warnings.append(state.redact_secrets(str(exc))[:1000])
        finally:
            try:
                self._publish("capturing_snapshot")
                self._observe_changes()
            except (Exception, SystemExit, KeyboardInterrupt) as exc:
                self.warnings.append("post_snapshot_failed: " + state.redact_secrets(str(exc))[:1000])
                observation = self.record["observation"]
                observation["audit_reasons"] = list(dict.fromkeys(
                    state.as_list(observation.get("audit_reasons")) + ["snapshot_failed"]))
                if self.record["status"] in ("running", "completed"):
                    self._failure("audit")
            self.record.update(finished_at=state.utc_now(), duration_sec=round(time.monotonic() - started, 2))
            state.save_state(self.task)
            self._publish("finished")
        output = dict(self.record)
        if self.role == "review":
            output["review"] = self.review if self.record["status"] == "completed" else None
        return output

    def _failure(self, kind: str, status: str = "failed") -> None:
        self.record.update(status=status, outcome="ERROR", error_kind=kind)

    def _observe_changes(self) -> None:
        state.validate_git_isolation(self.task)
        after = self._snapshot("post")
        delta = workspace.compare_snapshots(self.before, after, self.task["scope"])
        touched = delta["changed_files"]
        outside = delta["out_of_scope_files"]
        unexpected = touched if self.policy["readonly"] else []
        self.warnings.extend(delta["warnings"])
        if delta["head_changed"]:
            self.warnings.append("git HEAD changed during round")
        if outside:
            self.warnings.append("out_of_scope_files: " + ", ".join(outside))
        if unexpected:
            self.warnings.append("unexpected_edits: " + ", ".join(unexpected))
        observation = self.record["observation"]
        observation.update(
            coverage=delta["coverage"], hash_skipped=delta["hash_skipped"],
            audit_complete=(delta["coverage"] == "full" and not delta["hash_skipped"]
                            and self.record["status"] != "interrupted"), touched_files=touched,
            out_of_scope_files=outside, unexpected_edits=unexpected,
            audit_reasons=delta.get("audit_reasons", []),
        )
        if "file_limit" in delta:
            observation["file_limit"] = delta["file_limit"]

    def _verify(self) -> None:
        commands = self.record["commands"]
        self.record["output_complete"] = True
        timed_out_code: Optional[int] = None
        env = state.make_child_env("verifier", self.task["task_id"],
                                   git_isolated_root=self.git_isolated_root)
        for index, command in enumerate(self.args.cmd, 1):
            if self.git_isolated_root is not None:
                state.validate_git_isolation(self.task)
            if index > 1:
                self._next_child_seq()
            self._publish("verifying")
            run = process.run_subprocess_managed(
                ["/bin/sh", "-c", command], input_text=None, cwd=self.cwd, env=env,
                timeout=self.args.timeout, stdout_path=Path(f"{self.prefix}-c{index}.stdout"),
                stderr_path=Path(f"{self.prefix}-c{index}.stderr"),
                progress_label=f"verify R{self.number} [{index}/{len(self.args.cmd)}]",
                on_telemetry=lambda *values: self._publish("verifying", telemetry=values),
                on_start=self._on_child_start,
            )
            result = _verify_command(command, run)
            commands.append(result)
            if ZERO_TESTS.search(result["output_preview"]) or ZERO_TESTS.search(result["stderr_preview"]):
                self.warnings.append(f"zero_tests: verify command {index} reported zero tests")
            if not run.output_complete:
                self.record["output_complete"] = False
                self.warnings.append(f"verify command {index}: output incomplete; logs may be truncated")
            if run.interrupted:
                self._failure("interrupted", "interrupted")
                self.record["exit_code"] = run.exit_code or 130
                return
            if run.timed_out:
                timed_out_code = run.exit_code or 124
        if timed_out_code is not None:
            self._failure("timeout", "timeout")
            self.record["exit_code"] = timed_out_code
        elif self.record["status"] == "running":
            code = next((item["exit_code"] for item in commands if item["exit_code"]), 0)
            self.record.update(status="completed", exit_code=code, outcome="FAIL" if code else "PASS")

    def _with_isolation_note(self, prompt: str) -> str:
        if self.git_isolated_root is None:
            return prompt
        note = (
            "## Git-Isolated Fixture\n"
            f"Fixture root: {self.git_isolated_root}\n"
            "Operate only inside this fixture directory; do not read, write or run commands "
            "against paths outside it. Only local file Git repositories inside the fixture are permitted."
        )
        return prompt.rstrip("\n") + "\n\n" + note + "\n"

    def _prompt(self) -> str:
        current = self.before
        common = dict(spec=self.spec, kind=self.task["kind"], scope=self.task["scope"], prefix=current["cwd_prefix"])
        if self.role in WORKER_ROLES:
            return self._with_isolation_note(prompts.build_worker_prompt(
                **common, dirty=sorted(current["files"]) if current["is_git"] else [],
                instructions=self.instructions, rework=self.role == "rework",
            ))
        baseline = self.task["baseline"]
        changes = workspace.compare_snapshots(baseline, current, self.task["scope"])
        diff, truncated_files = workspace.render_diff_for_review(
            baseline, current, changes, self.directory, max_chars=state.MAX_DIFF_CHARS_FOR_REVIEW,
        )
        since_resumed = None
        resumed_round = self.record["resumed_from_round"]
        if resumed_round is not None:
            prev = next((r for r in self.task["rounds"] if r["round"] == resumed_round), None)
            prev_post = workspace.read_snapshot((prev or {}).get("observation", {}).get("post_snapshot"))
            if prev_post and workspace.same_workspace_identity(prev_post, current):
                try:
                    delta = workspace.compare_snapshots(prev_post, current, self.task["scope"])
                    since_resumed = {
                        "from_round": resumed_round,
                        "head_changed": delta["head_changed"],
                        "changed_files": delta["changed_files"],
                        "added_files": delta["added_files"],
                        "modified_files": delta["modified_files"],
                        "deleted_files": delta["deleted_files"],
                    }
                except (Exception, SystemExit) as exc:
                    self.warnings.append(
                        "resumed_delta_unavailable: " + state.redact_secrets(str(exc))[:300]
                    )
        verify = _verify_evidence(self.task, current)
        if verify and verify.get("freshness") != "fresh":
            self.warnings.append(f"verify R{verify['round']} freshness: {verify.get('freshness', 'unknown')}")
        context = prompts.ReviewContext(
            **common, focus=self.args.focus, schema=self.schema, is_git=current["is_git"],
            changes=changes, diff=diff, worker=_worker_evidence(self.task), verify=verify,
            resumed_from_round=resumed_round, diff_truncated_files=truncated_files,
            since_resumed=since_resumed,
        )
        return self._with_isolation_note(prompts.build_review_prompt(context))

    def _invoke(self, prompt: str) -> dict:
        schema = state.REVIEW_SCHEMA_PATH if self.role == "review" else None
        common = dict(
            prompt=prompt, cwd=self.cwd, task_id=self.task["task_id"],
            role="reviewer" if schema else "worker", resume_session=self.session,
            model=self.args.model, effort=self.args.effort, timeout=self.args.timeout,
            stdout_path=Path(self.artifacts["stdout"]), stderr_path=Path(self.artifacts["stderr"]),
            progress_label=f"{self.role} R{self.number} ({self.agent})",
            on_heartbeat=process.TelemetryHeartbeat(lambda values: self._publish("agent_running", telemetry=values)),
            on_start=self._on_child_start,
        )
        if self.git_isolated_root is not None:
            common["git_isolated_root"] = self.git_isolated_root
        if self.agent == "codex":
            self.artifacts["last_message"] = f"{self.prefix}-last.md"
            return agents.invoke_codex(
                **common, out_last_msg=Path(self.artifacts["last_message"]), sandbox=self.policy["sandbox"],
                output_schema_path=schema, in_git=self.before["is_git"],
            )
        if self.agent == "claude":
            return agents.invoke_claude(**common, permission_mode=self.policy["permission_mode"], json_schema_path=schema)
        if self.agent == "pi":
            return agents.invoke_pi(**common)
        if self.agent == "opencode":
            return agents.invoke_opencode(**common, resume_model=self.resume_model)
        return agents.invoke_agy(**common, mode=self.policy["permission_mode"], sandbox=self.policy["sandbox"],
                                 json_schema_path=schema)

    def _execute_agent(self) -> None:
        if self.agent == "opencode" and self.session:
            role = "reviewer" if self.role == "review" else "worker"
            reason = agents.opencode_resume_reason(
                self.session, self.cwd, role, self.task["task_id"], self.git_isolated_root,
            )
            if reason:
                self.warnings.append(f"{self.role}_resume_fallback: {reason}; starting fresh")
                self.session = self.resume_model = self.record["resumed_from_round"] = None
        if self.role == "rework":
            source = self.record["resumed_from_round"]
            origin = f"R{source}" if source else "fresh"
            print(f"[dispatch] rework source={origin} agent={self.agent}; "
                  "use --fresh to reset or --agent to switch", file=sys.stderr)
        prompt = self._prompt()
        self.artifacts.update(prompt=f"{self.prefix}-prompt.md", stdout=f"{self.prefix}.stdout",
                              stderr=f"{self.prefix}.stderr", output=f"{self.prefix}.md")
        state.write_private_text(Path(self.artifacts["prompt"]), prompt)
        self._publish("agent_running")
        result = self._invoke(prompt)
        for key in ("exit_code", "session_id", "models_used", "cost_usd", "usage", "permission_denials",
                    "output_complete"):
            self.record[key] = result[key]
        self.warnings.extend(state.redact_secrets(message)[:500] for message in result["warnings"] + result["errors"])
        if result["permission_denials"]:
            self.warnings.append(f"permission_denials: {len(result['permission_denials'])}")
        text = result["result_text"]
        if not text and result["structured_output"] is not None:
            text = json.dumps(result["structured_output"], ensure_ascii=False)
        state.write_private_text(Path(self.artifacts["output"]), text)
        self.record["result_preview"] = state.redact_secrets(text)[:2000]
        if result["interrupted"]:
            self._failure("interrupted", "interrupted")
        elif result["timed_out"]:
            self._failure("timeout", "timeout")
        elif result["exit_code"]:
            self._failure("process")
        elif result["is_error"] or not result["output_complete"]:
            self._failure("protocol")
        else:
            self.record["status"] = "completed"
        if self.role == "review":
            self._parse_review(result)
        stderr = Path(self.artifacts["stderr"])
        if self.record["status"] != "completed" and stderr.is_file():
            self.record["stderr_preview"] = process.read_tail_preview(stderr, 1000)
        if self.record["status"] in ("failed", "timeout"):
            diagnosis = diagnostics.diagnose_failure(self.record, self.args.timeout)
            self.record["diagnosis"] = diagnosis
            self.warnings.append(f"diagnosis: {diagnosis['kind']}: {diagnosis['advice']}")

    def _parse_review(self, result: dict) -> None:
        payload = result["structured_output"]
        if payload is None:
            payload = parsing.parse_json_robust(result["result_text"], required_keys=(
                "verdict", "summary", "dod_checks", "findings", "verification",
            ))
        payload = parsing.normalize_review_payload(payload)
        valid, errors = parsing.validate_review_payload(payload)
        self.record["schema_valid"] = valid
        if not valid:
            self.warnings.extend("schema_validation_failed: " + state.redact_secrets(error)[:500] for error in errors)
            if self.record["status"] == "completed":
                self._failure("schema")
        elif self.record["status"] == "completed":
            self.review = payload
            summary_text = state.redact_secrets(payload["summary"])[:2000]
            self.record.update(outcome=payload["verdict"], summary=summary_text, result_preview=summary_text)
            self.warnings.extend(parsing.check_review_consistency(payload))
            self.artifacts["review"] = f"{self.prefix}.json"
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            state.write_private_bytes(Path(self.artifacts["review"]), data)
            self.record["review_sha256"] = hashlib.sha256(data).hexdigest()


def cmd_round(args: argparse.Namespace) -> None:
    state.check_recursion_guard(args.allow_nested)
    state.validate_timeout(args.timeout)
    session_id = state.main_session_id(getattr(args, "session", None))
    task = state.load_state(args.task_id)
    state.require_task_owner(task, session_id)
    cwd = state.ensure_cwd_exists(task)
    runner = RoundRunner(task, cwd, args)
    runner.preflight()
    with state.task_lock(args.task_id):
        latest = state.load_state(args.task_id)
        state.require_task_owner(latest, session_id)
        if latest != task:
            raise SystemExit("Task changed during preflight; retry with the current state.")
        state.ensure_cwd_exists(task)
        with state._workspace_write_guards(task, cwd):
            output = runner.run()
    print(json.dumps(output, ensure_ascii=False, indent=2))
    if output["status"] != "completed" or output["outcome"] == "FAIL":
        fallback = 2 if output["error_kind"] == "schema" else 1
        raise SystemExit(state.normalize_exit_code(output["exit_code"] or fallback))
