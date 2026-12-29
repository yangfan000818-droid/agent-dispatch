from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

from . import acceptance, lifecycle, reporting, rounds, state as store

ROLES = ("work", "rework", "verify", "review")
WORKER_ROLES = ("work", "rework")
AGENT_ROLES = ("work", "rework", "review")
AGENT_STATUSES = ("completed", "failed", "timeout", "interrupted", "running")
VERIFY_OUTCOMES = ("PASS", "FAIL", "ERROR")
REVIEW_OUTCOMES = ("PASS", "REQUEST_CHANGES", "BLOCKED", "ERROR")
ENDED_STATUSES = ("completed", "failed", "timeout", "interrupted")


def _rate(numerator: int, denominator: int) -> Optional[float]:
    return round(numerator / denominator, 4) if denominator > 0 else None


def _valid_metric(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def _matches_cwd(task: dict, target: Path) -> bool:
    for key in ("source_cwd", "cwd"):
        raw = task.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            if store.canonical_path(Path(raw)) == target:
                return True
        except (OSError, RuntimeError, ValueError):
            continue
    return False


def _local_date(raw: Any) -> Optional[date]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    parsed = lifecycle._parse_iso_utc(text)
    if parsed is None:
        return None
    try:
        return parsed.astimezone().date()
    except (ValueError, OverflowError, OSError):
        return None


class _Bucket:
    def __init__(self) -> None:
        self.tasks = self.executed = self.legacy = 0
        self.roles = dict.fromkeys(ROLES, 0)
        self.statuses = dict.fromkeys(AGENT_STATUSES, 0)
        self.verify = dict.fromkeys(("rounds",) + VERIFY_OUTCOMES, 0)
        self.review = dict.fromkeys(("rounds",) + REVIEW_OUTCOMES, 0)
        self.decisions = dict.fromkeys(acceptance.DECISIONS, 0)
        self.cost = 0.0
        self.cost_rounds = 0
        self.models: set[str] = set()
        self.duration = 0.0
        self.duration_rounds = self.rework_rounds = self.rework_tasks = 0
        self.full_flow = self.dual_pass = 0
        self.agent_tasks = set()

    def _add_record(self, record: dict) -> None:
        role = record["role"]
        self.roles[role] += 1
        if role == "rework":
            self.rework_rounds += 1
        elif role == "verify":
            self.verify["rounds"] += 1
            if record.get("outcome") in VERIFY_OUTCOMES:
                self.verify[record["outcome"]] += 1
        elif role == "review":
            self.review["rounds"] += 1
            if record.get("outcome") in REVIEW_OUTCOMES:
                self.review[record["outcome"]] += 1
        if role in AGENT_ROLES:
            if record.get("status") in self.statuses:
                self.statuses[record["status"]] += 1
            cost = record.get("cost_usd")
            if _valid_metric(cost):
                self.cost += cost
                self.cost_rounds += 1
            self.models.update(model.strip() for model in store.as_list(record.get("models_used"))
                               if isinstance(model, str) and model.strip())
        duration = record.get("duration_sec")
        if _valid_metric(duration):
            self.duration += duration
            self.duration_rounds += 1

    def add_task(self, records: List[dict], *, executed: bool, legacy: bool, rework: bool,
                 full_flow: bool, dual_pass: bool, decision: Optional[str]) -> None:
        self.tasks += 1
        self.executed += int(executed)
        self.legacy += int(legacy)
        self.rework_tasks += int(rework)
        self.full_flow += int(full_flow)
        self.dual_pass += int(dual_pass)
        if decision:
            self.decisions[decision] += 1
        for record in records:
            self._add_record(record)

    def add_agent(self, task_id: str, record: dict) -> None:
        if record["role"] not in AGENT_ROLES:
            return
        self.agent_tasks.add(task_id)
        self._add_record(record)

    def _agent_health(self) -> Dict[str, Any]:
        ended = sum(self.statuses[name] for name in ENDED_STATUSES)
        return {
            "rounds": sum(self.roles[role] for role in AGENT_ROLES),
            **self.statuses,
            "completion_rate": _rate(self.statuses["completed"], ended),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_count": self.tasks, "executed_task_count": self.executed,
            "legacy_task_count": self.legacy, "round_count": sum(self.roles.values()),
            "rounds_by_role": dict(self.roles),
            "agent": self._agent_health(),
            "verify": {**self.verify, "pass_rate": _rate(self.verify["PASS"], self.verify["rounds"])},
            "review": dict(self.review),
            "rework_rounds": self.rework_rounds, "rework_task_count": self.rework_tasks,
            "duration_sec": round(self.duration, 2), "duration_rounds": self.duration_rounds,
            "full_flow": {"task_count": self.full_flow, "dual_pass_count": self.dual_pass,
                          "dual_pass_rate": _rate(self.dual_pass, self.full_flow)},
            "finalization_decisions": dict(self.decisions),
        }

    def agent_dict(self) -> Dict[str, Any]:
        return {
            "task_count": len(self.agent_tasks),
            **self._agent_health(),
            "by_role": {role: self.roles[role] for role in AGENT_ROLES},
            "duration_sec": round(self.duration, 2),
        }

    def cost_dict(self) -> Dict[str, Any]:
        return {
            "total_usd": round(self.cost, 4) if self.cost_rounds else None,
            "cost_rounds": self.cost_rounds,
            "models_used": sorted(self.models),
        }

    def role_dict(self) -> Dict[str, Any]:
        return {
            **self._agent_health(),
            "duration_sec": round(self.duration, 2), "duration_rounds": self.duration_rounds,
            "avg_duration_sec": round(self.duration / self.duration_rounds, 2) if self.duration_rounds else None,
            "cost_usd": round(self.cost, 4) if self.cost_rounds else None,
            "cost_rounds": self.cost_rounds, "models_used": sorted(self.models),
            **(self.review if self.review["rounds"] else {}),
        }


def collect_stats(days: int = 7, session_id: Optional[str] = None,
                  now: Optional[datetime] = None, cwd: Optional[Path] = None) -> Dict[str, Any]:
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("--days must be a positive integer")
    current = now if now is not None else datetime.now(timezone.utc)
    today = current.astimezone().date()
    try:
        start_date = today - timedelta(days=days - 1)
    except (OverflowError, ValueError):
        raise ValueError("--days is too large")

    target_cwd = store.canonical_path(cwd) if cwd is not None else None
    overall = _Bucket()
    by_day: Dict[str, _Bucket] = defaultdict(_Bucket)
    by_agent: Dict[str, _Bucket] = defaultdict(_Bucket)
    by_agent_role: Dict[str, Dict[str, _Bucket]] = defaultdict(lambda: defaultdict(_Bucket))
    diagnoses: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    unverified = []
    unresolved = set()
    applied_uncleaned = set()

    for entry, task, supported in lifecycle.saved_tasks(session_id, include_finished=True):
        if not isinstance(task, dict):
            continue
        task_id = entry.name
        try:
            store.validate_task_id(task_id)
        except SystemExit:
            continue

        if target_cwd is not None and not _matches_cwd(task, target_cwd):
            continue

        tree = task.get("worktree")
        if (isinstance(tree, dict)
                and (bool(tree.get("applied")) or tree.get("apply_state") == "applied")
                and tree.get("cleaned") is not True):
            applied_uncleaned.add(task_id)

        task_date = _local_date(task.get("created_at")) or _local_date(task.get("updated_at"))
        if task_date is None or task_date < start_date or task_date > today:
            continue

        raw_rounds = task.get("rounds")
        records = []
        if supported and isinstance(raw_rounds, list):
            records = [record for record in raw_rounds
                       if isinstance(record, dict) and record.get("role") in ROLES]
        round_total = len(records) if supported else (
            len(raw_rounds) if isinstance(raw_rounds, list) else None)
        decision = None
        items = task.get("finalizations")
        if round_total is not None and isinstance(items, list) and items:
            last = items[-1]
            entry_round = last.get("round") if isinstance(last, dict) else None
            if (type(entry_round) is int and entry_round == round_total
                    and last.get("decision") in acceptance.DECISIONS):
                decision = last["decision"]
        verify, review = rounds.current_checks(records) if supported else ({}, {})
        roles = {record["role"] for record in records}
        rework = "rework" in roles
        full_flow = any(role in WORKER_ROLES for role in roles) and "verify" in roles and "review" in roles
        dual_pass = full_flow and verify.get("outcome") == "PASS" and review.get("outcome") == "PASS"
        has_rounds = isinstance(raw_rounds, list) and bool(raw_rounds)

        for bucket in (overall, by_day[task_date.isoformat()]):
            bucket.add_task(records, executed=has_rounds, legacy=not supported, rework=rework,
                            full_flow=full_flow, dual_pass=dual_pass, decision=decision)
        warnings = [warning for warning in store.as_list(review.get("warnings"))
                    if isinstance(warning, str) and warning.startswith("verdict_advisory:") and "UNVERIFIED" in warning]
        if warnings:
            unverified.extend((task_id, review.get("round"), warning) for warning in warnings)
            summary = acceptance.summary(task, entry, current=None, refresh=False)
            if not acceptance.unverified_cleared(summary):
                unresolved.add(task_id)

        for record in records:
            if record["role"] not in AGENT_ROLES:
                continue
            agent = record.get("agent")
            agent = agent.strip() if isinstance(agent, str) and agent.strip() else "unknown"
            by_agent[agent].add_agent(task_id, record)
            role = "worker" if record["role"] in WORKER_ROLES else "review"
            by_agent_role[agent][role].add_agent(task_id, record)
            if record.get("status") != "completed":
                diagnosis = record.get("diagnosis")
                kind = diagnosis.get("kind") if isinstance(diagnosis, dict) else None
                error = record.get("error_kind")
                if isinstance(kind, str) and kind.strip():
                    diagnoses[kind.strip()] += 1
                if isinstance(error, str) and error.strip():
                    errors[error.strip()] += 1

    unverified.sort()
    task_ids = sorted({task_id for task_id, _, _ in unverified})
    warning_lines = []
    for task_id, rnd, warning in unverified:
        prefix = task_id if rnd is None else f"{task_id} R{rnd}"
        warning_lines.append(f"{prefix}: {warning}")
    result: Dict[str, Any] = {
        "days": days,
        "window": {"start": start_date.isoformat(), "end": today.isoformat()},
        "session_id": session_id,
        "cwd": str(target_cwd) if target_cwd is not None else None,
    }
    result.update(overall.to_dict())
    result["failures_by_diagnosis"] = dict(sorted(diagnoses.items()))
    result["failures_by_error_kind"] = dict(sorted(errors.items()))
    result["cost"] = overall.cost_dict()
    result["unresolved_unverified_warnings"] = {"task_count": len(unresolved), "task_ids": sorted(unresolved)}
    result["unverified_acceptance_warnings"] = {
        "task_count": len(task_ids),
        "warning_count": len(unverified),
        "task_ids": task_ids,
        "warnings": warning_lines,
    }
    result["by_day"] = {key: bucket.to_dict() for key, bucket in sorted(by_day.items())}
    result["by_agent"] = {name: bucket.agent_dict() for name, bucket in sorted(by_agent.items())}
    result["by_agent_role"] = {
        name: {role: buckets[role].role_dict() for role in ("worker", "review") if role in buckets}
        for name, buckets in sorted(by_agent_role.items())
    }
    backlog = sorted(applied_uncleaned)
    result["applied_uncleaned_worktrees"] = {"count": len(backlog), "task_ids": backlog}
    return result


def format_stats_text(result: Dict[str, Any]) -> str:
    def percent(value: Optional[float]) -> str:
        return f"{value:.1%}" if value is not None else "-"

    def usd(value: Optional[float]) -> str:
        return f"${value:.4f}" if value is not None else "-"

    def label(value: str) -> str:
        return "".join(char if char.isprintable() else " " for char in value)

    def top(counts: Dict[str, int]) -> str:
        items = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:3]
        return ", ".join(f"{label(kind)}={count}" for kind, count in items) or "-"

    window, agent, cost = result["window"], result["agent"], result["cost"]
    lines = [f"Window: {window['start']} .. {window['end']}"]
    for key in ("cwd", "session_id"):
        if result[key] is not None:
            lines.append(f"{key}: {label(result[key])}")
    lines.append(f"Tasks: {result['task_count']} | Rounds: {result['round_count']} | "
                 f"Agent completion: {percent(agent['completion_rate'])} | "
                 f"Dual pass: {percent(result['full_flow']['dual_pass_rate'])}")
    if result["by_agent_role"]:
        row = "{:<12} {:<6} {:>6} {:>9} {:>8} {:>10} {:>5}"
        lines.append(row.format("Agent", "Role", "Rounds", "Complete", "Avg(s)", "Cost", "PASS"))
        for name, roles in result["by_agent_role"].items():
            for role, data in roles.items():
                avg = data["avg_duration_sec"]
                lines.append(row.format(label(name), role, data["rounds"], percent(data["completion_rate"]),
                                        f"{avg:.2f}" if avg is not None else "-", usd(data["cost_usd"]),
                                        data.get("PASS", "-")))
    lines.extend([
        f"Top diagnoses: {top(result['failures_by_diagnosis'])}",
        f"Top error_kind: {top(result['failures_by_error_kind'])}",
        f"Cost: {usd(cost['total_usd'])} ({cost['cost_rounds']}/{agent['rounds']} agent rounds)",
        f"Unresolved UNVERIFIED: {result['unresolved_unverified_warnings']['task_count']} | "
        f"Applied worktrees awaiting cleanup (all dates): {result['applied_uncleaned_worktrees']['count']}",
    ])
    return "\n".join(lines)


def cmd_stats(args: argparse.Namespace) -> None:
    raw_cwd = getattr(args, "cwd", None)
    cwd = Path(raw_cwd) if raw_cwd is not None else None
    if cwd is not None and (not raw_cwd or not cwd.is_dir()):
        raise SystemExit(f"--cwd must be an existing directory: {raw_cwd}")
    try:
        result = collect_stats(getattr(args, "days", 7), session_id=lifecycle.query_session(args), cwd=cwd)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if getattr(args, "text", False):
        print(format_stats_text(result))
    else:
        reporting.emit(result)
