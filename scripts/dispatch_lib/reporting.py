from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Optional

from . import notes, progress, prompts, rounds, state as store, workspace


def emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def observe(state: dict) -> tuple[dict, dict]:
    current = workspace.observe_task(state, store.ensure_cwd_exists(state))
    return current, workspace.compare_snapshots(state["baseline"], current, state["scope"])


def incomplete_audit_rounds(state: dict) -> list[int]:
    return [
        record["round"]
        for record in state["rounds"]
        if record["status"] in ("running", "interrupted")
        or (record.get("observation") or {}).get("audit_complete") is not True
    ]


def _audit_incomplete(state: dict) -> bool:
    return bool(incomplete_audit_rounds(state))


def violations(state: dict, delta: dict) -> dict:
    worker, verify, review = set(), set(), set()
    for record in state["rounds"]:
        observation = record.get("observation") or {}
        if record["role"] in ("work", "rework"):
            worker.update(observation.get("out_of_scope_files", []))
        elif record["role"] == "verify" and (record.get("policy") or {}).get("readonly"):
            verify.update(observation.get("unexpected_edits", []))
        elif record["role"] == "review":
            review.update(observation.get("unexpected_edits", []))
    return {
        "out_of_scope_files": delta["out_of_scope_files"],
        "worker_out_of_scope_files": sorted(worker.intersection(delta["changed_files"])),
        "verify_unexpected_code_edits": sorted(verify),
        "reviewer_unexpected_code_edits": sorted(review),
    }


def _round_summary(state: dict) -> dict:
    summary = {}
    for label, roles in (("worker", ("work", "rework")), ("verify", ("verify",)), ("review", ("review",))):
        records = [record for record in state["rounds"] if record["role"] in roles]
        summary[f"{label}_rounds"] = len(records)
        summary[f"latest_{label}"] = records[-1] if records else None
    return summary


def _totals(state: dict) -> dict:
    def valid_metric(value: Any) -> bool:
        return type(value) in (int, float) and 0 <= value <= sys.float_info.max and math.isfinite(value)

    duration = 0.0
    duration_rounds = 0
    costs: list[float] = []
    agent_rounds = 0
    models: list[str] = []
    for record in state["rounds"]:
        if record.get("role") != "verify":
            agent_rounds += 1
        dur = record.get("duration_sec")
        if valid_metric(dur):
            duration += float(dur)
            duration_rounds += 1
        cost = record.get("cost_usd")
        if valid_metric(cost):
            costs.append(float(cost))
        for model in store.as_list(record.get("models_used")):
            if isinstance(model, str) and model and model not in models:
                models.append(model)
    return {
        "rounds": len(state["rounds"]),
        "duration_sec": round(duration, 2),
        "duration_rounds": duration_rounds,
        "cost_usd": round(sum(costs), 6) if costs else None,
        "cost_rounds": len(costs),
        "agent_rounds": agent_rounds,
        "models_used": models,
    }


def cmd_diff(args: argparse.Namespace) -> None:
    state = store.load_state(args.task_id)
    with store._workspace_read_guards(state, Path(state["cwd"])):
        current, delta = observe(state)
        if args.stat:
            emit(delta)
        else:
            sys.stdout.write(workspace.render_diff(state["baseline"], current, delta, store.task_dir_for(args.task_id)))


def _finalization_summary(state: dict, current: Optional[dict], refresh: bool) -> dict:
    from . import acceptance

    return acceptance.summary(state, store.task_dir_for(state["task_id"]), current=current, refresh=refresh)


def _inspect(state: dict, refresh: bool = False) -> dict:
    tree = state.get("worktree") or {}
    latest = next((record for record in reversed(state["rounds"])
                   if record["observation"].get("post_snapshot")), None)
    recorded = latest["observation"] if latest else state["baseline"]
    observed_at = (latest or {}).get("finished_at") or state["created_at"]
    missing = tree.get("cleaned") or (not Path(state["cwd"]).is_dir() if refresh else None)
    current = None
    applied = tree.get("apply_state") == "applied"
    if refresh and not missing:
        current, delta = observe(state)
        observed_at = store.utc_now()
    else:
        warnings = ["Workspace missing; live delta unavailable."]
        if not refresh:
            # Evidence warnings are selected and ordered separately by rounds.evidence_warnings.
            saved = state["baseline"].get("warnings", []) + store.as_list((latest or {}).get("warnings"))
            warnings = [w for w in saved if isinstance(w, str)
                        and not w.startswith(("verdict_inconsistency:", "review_evidence_missing:",
                                              "verdict_advisory:", "zero_tests:"))
                        and not re.match(r"verify R[0-9]+ freshness:", w)]
        delta = {
            "changed_files": [], "out_of_scope_files": [],
            "coverage": recorded.get("coverage", "unknown"), "hash_skipped": recorded.get("hash_skipped"),
            "warnings": warnings,
        }
        if applied:
            for key in ("changed_files", "out_of_scope_files", "pre_dirty_touched", "head_changed"):
                if f"applied_{key}" in tree:
                    delta[key] = tree[f"applied_{key}"]
            observed_at = tree.get("applied_at") or observed_at
    history, malformed = notes.history(state)
    info = {
        **{key: value for key, value in state.items() if key not in ("rounds", "baseline", "manual_notes", "manual_note")},
        **_round_summary(state),
        **violations(state, delta),
        "totals": _totals(state),
        "last_observed_at": observed_at,
        "workspace_missing": missing,
        "current_changed_files": delta["changed_files"] if current is not None or applied else None,
        "audit_incomplete": _audit_incomplete(state),
        "evidence_summary": workspace.evidence_summary(state, current, refresh=refresh),
        "finalization": _finalization_summary(state, current, refresh),
        "finalizations": state.get("finalizations", []),
        "coverage": delta.get("coverage", "unknown"),
        "hash_skipped": delta.get("hash_skipped", False),
        "pre_dirty_touched": delta.get("pre_dirty_touched", []),
        "head_changed": bool(delta.get("head_changed")),
        "warnings": list(delta.get("warnings", [])),
        "task_dir": str(store.task_dir_for(state["task_id"])),
    }
    if malformed:
        info["warnings"].append(notes.MALFORMED)
    if history:
        info["manual_notes"] = history
        info["manual_note"] = notes.summary(history, len(state["rounds"]))
    return info


def _handoff_lines(state: dict) -> list[str]:
    task_id = state["task_id"]
    records = state["rounds"]
    summary = _round_summary(state)
    worker = summary["latest_worker"]
    review = summary["latest_review"]
    lines = [
        f"{task_id} — {state['title']}", f"Source: {state['source_cwd']}", f"Workspace: {state['cwd']}",
        f"Task directory: {store.task_dir_for(task_id)}",
        f"Runtime progress: {progress.describe(state.get('progress'), datetime.now(timezone.utc))}",
        "Saved rounds (latest per role) — evidence freshness: not_checked",
    ]
    if not records:
        lines.append("No rounds yet.")
    latest = {entry["round"] for entry in (worker, review, summary["latest_verify"]) if entry}
    for record in records:
        if record["round"] in latest or record["status"] == "running":
            label = "Last" if record is records[-1] else "Saved"
            lines.append(f"{label}: R{record['round']} {record['role']} {record['status']} "
                         f"{record['outcome'] or '-'} agent={record.get('agent') or '-'} "
                         f"session={record.get('session_id') or '-'}")
    if review and review.get("summary"):
        lines.append(f"Review summary: {review['summary']}")
    for warning in state["baseline"]["warnings"]:
        lines.append(f"Baseline warning: {warning}")
    for record in records:
        for warning in record.get("warnings", []):
            lines.append(f"R{record['round']} warning: {warning}")
    if _audit_incomplete(state):
        lines.append("Warning: incomplete audit")

    tree = state.get("worktree") or {}
    if any(record["status"] == "running" for record in records):
        lines.append("Next: task blocked by saved running state. Inspect processes and workspace. "
                     "A free lock does not prove the child stopped. Leave blocked or start a new task "
                     "from current files only after confirming all writers stopped.")
    elif tree.get("applied") or tree.get("cleaned"):
        lines.append("Next: worktree already applied or cleaned. Start a new task for further changes.")
    else:
        for label, role, previous in (("Worker", "rework", worker), ("Reviewer", "review --resume", review)):
            if not previous:
                continue
            reason = rounds.saved_resume_reason(state, previous)
            eligibility = f"ineligible ({reason})" if reason else "eligible"
            lines.append(f"{label} R{previous['round']} {eligibility} for {role} session reuse")
        if records:
            lines.append(f"Next: confirm no round is active, then check freshness with dispatch status {task_id} --refresh")
        else:
            lines.append(f"Next: dispatch work {task_id}")
    return lines


def cmd_resume(args: argparse.Namespace) -> None:
    try:
        with store.task_lock(args.task_id, shared=True):
            state = store.load_state(args.task_id)
            runtime = progress.read(state)
    except store.LockContentionError:
        runtime = progress.read_raw(args.task_id)
        if runtime is not None:
            agent_part = f" {runtime['agent']}" if runtime.get("agent") else ""
            detail = progress.describe(runtime, datetime.now(timezone.utc))
            print(f"{args.task_id}: dispatch operation active (R{runtime['round']} {runtime['role']}{agent_part}, "
                  f"{detail}); retry dispatch resume {args.task_id}")
        else:
            print(f"{args.task_id}: dispatch operation active; retry dispatch resume {args.task_id}")
        return
    print("\n".join(_handoff_lines({**state, "progress": runtime})))


def cmd_status(args: argparse.Namespace) -> None:
    state = store.load_state(args.task_id)
    refresh = getattr(args, "refresh", False)
    info = _inspect(state, refresh)
    live = info["evidence_summary"] if refresh else None
    info["warnings"].extend(rounds.evidence_warnings(*rounds.current_checks(state["rounds"]), live=live))
    if refresh:
        _read_review(info["latest_review"], Path(info["task_dir"]), info["warnings"])
    info["warnings"] = list(dict.fromkeys(info["warnings"]))
    emit(info)


def _read_review(record: Optional[dict], task_dir: Path, warnings: list[str]) -> Optional[dict]:
    if not record or not record.get("schema_valid") or record["status"] != "completed":
        return None
    artifacts = record.get("artifacts")
    path = artifacts.get("review") if isinstance(artifacts, dict) else None
    label = f"review R{record['round']}"
    if not isinstance(path, str) or not path:
        warnings.append(f"review_artifact_missing: {label}")
        return None
    try:
        artifact = Path(path)
        if artifact.is_symlink() or not store.is_within_dir(artifact, task_dir):
            warnings.append(f"review_artifact_invalid: {label} unsafe path")
            return None
        if not artifact.is_file():
            warnings.append(f"review_artifact_missing: {label}")
            return None
        data = artifact.read_bytes()
        review = json.loads(data.decode("utf-8"))
    except FileNotFoundError:
        warnings.append(f"review_artifact_missing: {label}")
        return None
    except (ValueError, OSError, RuntimeError):
        warnings.append(f"review_artifact_invalid: {label}")
        return None
    if not isinstance(review, dict) or not isinstance(review.get("dod_checks"), list):
        warnings.append(f"review_artifact_invalid: {label}")
        return None
    # Older records lack a digest. Still reject contradictory verdicts.
    digest = record.get("review_sha256")
    if ((digest is not None and hashlib.sha256(data).hexdigest() != digest)
            or review.get("verdict", record["outcome"]) != record["outcome"]):
        warnings.append(f"review_artifact_changed: {label}")
        return None
    return review


def _review_lines(record: dict, task_dir: Path) -> list[str]:
    warnings = []
    review = _read_review(record, task_dir, warnings)
    if review is None:
        return [f"  - WARNING: {warning}" for warning in warnings]
    lines = [f"  - Summary: {review.get('summary', '')}"]
    for check in store.as_list(review.get("dod_checks")):
        if isinstance(check, dict):
            lines.append(f"  - DoD [{check.get('status')}] {check.get('criterion')} — {check.get('evidence')}")
    for finding in store.as_list(review.get("findings")):
        if isinstance(finding, dict):
            lines.append(f"  - [{finding.get('severity')}] `{finding.get('file')}:{finding.get('line')}` "
                         f"— {finding.get('issue')} (Suggestion: {finding.get('suggestion')})")
    return lines


def _unresolved_lines(unresolved: Optional[list[dict]]) -> list[str]:
    if unresolved is None:
        return ["- **Unresolved UNVERIFIED**: unavailable"]
    if not unresolved:
        return ["- **Unresolved UNVERIFIED**: none"]
    return ["- **Unresolved UNVERIFIED**:"] + [
        f"  - #{item['index']} {item['criterion']} — {item['evidence']}" for item in unresolved
    ]


def cmd_report(args: argparse.Namespace) -> None:
    state = store.load_state(args.task_id)
    refresh = getattr(args, "refresh", False)
    info = _inspect(state, refresh)
    live = info["evidence_summary"] if refresh else None
    extra = rounds.evidence_warnings(*rounds.current_checks(state["rounds"]), live=live)
    info["warnings"] = list(dict.fromkeys(info["warnings"] + extra))
    tree = state.get("worktree")
    totals = info["totals"]
    dur_label = f"duration={totals['duration_sec']}s"
    if totals["duration_rounds"] < totals["rounds"]:
        dur_label += f" ({totals['duration_rounds']}/{totals['rounds']} rounds)"
    totals_parts = [f"rounds={totals['rounds']}", dur_label]
    if totals["cost_usd"] is not None:
        cost_label = f"cost=${totals['cost_usd']}"
        if totals["cost_rounds"] < totals["agent_rounds"]:
            cost_label += f" ({totals['cost_rounds']}/{totals['agent_rounds']} agent rounds)"
        totals_parts.append(cost_label)
    if totals["models_used"]:
        totals_parts.append(f"models={', '.join(totals['models_used'])}")
    lines = [
        f"# Task Report: {state['title']} (`{state['task_id']}`)", "",
        f"- **Kind**: `{state['kind']}`",
        f"- **Source Repo**: `{state['source_cwd']}`",
        f"- **Execution Workspace**: `{state['cwd']}`",
        f"- **Scope**: `{', '.join(state['scope']) or '(unrestricted)'}`",
        f"- **last_observed_at**: {info['last_observed_at']}",
        f"- **Coverage**: {info['coverage']}",
        f"- **Totals**: {', '.join(totals_parts)}",
    ]
    if tree:
        lines.append(f"- **Worktree**: detached, apply_state={tree['apply_state']}, cleaned={tree['cleaned']}")
    if not refresh:
        lines.append("- Workspace not checked. Use `--refresh` for live changes and freshness.")
    if info["audit_incomplete"]:
        lines.append("- **WARNING**: audit_incomplete")
    lines.extend(f"- **WARNING**: {warning}" for warning in info["warnings"])
    for role, evidence in info["evidence_summary"].items():
        if evidence:
            outcome = evidence.get("outcome") or evidence.get("verdict") or "N/A"
            lines.append(f"- **Latest Status**: {role}=`{outcome}` (R{evidence['round']}, {evidence['freshness']})")
    finalization = info["finalization"]
    if finalization["decision"] is not None:
        lines.append(
            f"- **Finalization**: `{finalization['decision']}` "
            f"(R{finalization['round']}, freshness={finalization['freshness']})"
        )
        if finalization["evidence"]:
            lines.append("- **Supplemental Evidence**:")
            lines.extend(f"  - {item}" for item in finalization["evidence"])
        if finalization["resolved"] and finalization["freshness"] not in ("stale", "unknown"):
            lines.append("- **Resolved UNVERIFIED**: " +
                         ", ".join(f"#{item}" for item in finalization["resolved"]))
        lines.extend(_unresolved_lines(finalization["unresolved"]))
    elif finalization["unresolved"]:
        lines.extend(_unresolved_lines(finalization["unresolved"]))
    for key, label in (
        ("current_changed_files", "Changed files" if refresh and not info["workspace_missing"] else "Applied files"),
        ("pre_dirty_touched", "Pre-dirty files touched"),
        ("out_of_scope_files", "Out-of-scope WARNING"),
        ("worker_out_of_scope_files", "Worker out-of-scope WARNING"),
        ("verify_unexpected_code_edits", "Verify unexpected code edits WARNING"),
        ("reviewer_unexpected_code_edits", "Reviewer unexpected code edits WARNING"),
    ):
        if info[key]:
            lines.append(f"- **{label}**: " + ", ".join(f"`{path}`" for path in info[key]))
    for title, roles in (("Worker", ("work", "rework")), ("Verify", ("verify",)), ("Review", ("review",))):
        records = [record for record in state["rounds"] if record["role"] in roles]
        if not records:
            continue
        lines.extend(["", f"## {title} Rounds"])
        for record in records:
            lines.append(f"- R{record['round']} {record['role']} {record.get('agent') or ''}: "
                         f"{record['status']} {record.get('outcome') or ''}")
            for command in record.get("commands", []):
                lines.append(f"  - `{command.get('cmd')}`: exit={command.get('exit_code')}")
            if refresh and record["role"] == "review":
                lines.extend(_review_lines(record, Path(info["task_dir"])))
            lines.extend(f"  - WARNING: {warning}" for warning in record.get("warnings", []))
    if finalization["history"]:
        lines.extend(["", "## Finalization History"])
        for entry in finalization["history"]:
            resolved = entry.get("resolved") if isinstance(entry.get("resolved"), list) else []
            resolved_label = ", ".join(f"#{item}" for item in resolved) if resolved else "none"
            lines.append(
                f"- R{entry.get('round')} `{entry.get('decision')}` at={entry.get('created_at')} "
                f"freshness={entry.get('freshness')} resolved={resolved_label}"
            )
            evidence_items = entry.get("evidence") if isinstance(entry.get("evidence"), list) else []
            for item in evidence_items:
                lines.append(f"  - Evidence: {item}")
            if entry.get("observation_sha256"):
                lines.append(f"  - Fingerprint: `{entry['observation_sha256']}`")
    if "manual_note" in info:
        summary = info["manual_note"]
        lines.extend(["", "## 业务核验",
                      f"R{summary['anchor_round']} · {summary['currency']} · {summary['status']} "
                      f"({summary['active_count']} active / {summary['total_count']} total)"])
        for note in info["manual_notes"]:
            target = f" · supersedes {note['supersedes']}" if note["supersedes"] else ""
            lines.append(f"\n### {note['id']} · R{note['anchor_round']} · {note['subject']} · "
                         f"{note['source']} · {note['result']} · {note['currency']}{target}")
            lines.append(f"Observed {note['observed_at']} · recorded {note['created_at']}\n")
            details = [note["summary"], *(f"- {item}" for item in note["evidence"])]
            if note["refs"]:
                details.append("Refs: " + ", ".join(note["refs"]))
            lines.append(prompts.markdown_fence("\n".join(details)))
    lines.extend(["", f"Artifacts directory: `{info['task_dir']}`"])
    print("\n".join(lines))
