from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import math
from typing import Any, Dict, List, Optional

from . import lifecycle, reporting, rounds, state as store
from .acceptance import DECISIONS

ROLES = ("work", "rework", "verify", "review")
WORKER_ROLES = ("work", "rework")
AGENT_ROLES = ("work", "rework", "review")
AGENT_STATUSES = ("completed", "failed", "timeout", "interrupted", "running")
VERIFY_OUTCOMES = ("PASS", "FAIL", "ERROR")
REVIEW_OUTCOMES = ("PASS", "REQUEST_CHANGES", "BLOCKED", "ERROR")
ENDED_STATUSES = ("completed", "failed", "timeout", "interrupted")


def _rate(numerator: int, denominator: int) -> Optional[float]:
    return round(numerator / denominator, 4) if denominator > 0 else None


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
        self.decisions = dict.fromkeys(DECISIONS, 0)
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
        if role in AGENT_ROLES and record.get("status") in self.statuses:
            self.statuses[record["status"]] += 1
        duration = record.get("duration_sec")
        if (isinstance(duration, (int, float)) and not isinstance(duration, bool)
                and math.isfinite(duration) and duration >= 0):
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

    def to_dict(self) -> Dict[str, Any]:
        rounds = self.roles["work"] + self.roles["rework"] + self.roles["review"]
        ended = sum(self.statuses[name] for name in ENDED_STATUSES)
        return {
            "task_count": self.tasks, "executed_task_count": self.executed,
            "legacy_task_count": self.legacy, "round_count": sum(self.roles.values()),
            "rounds_by_role": dict(self.roles),
            "agent": {"rounds": rounds, **self.statuses,
                      "completion_rate": _rate(self.statuses["completed"], ended)},
            "verify": {**self.verify, "pass_rate": _rate(self.verify["PASS"], self.verify["rounds"])},
            "review": dict(self.review),
            "rework_rounds": self.rework_rounds, "rework_task_count": self.rework_tasks,
            "duration_sec": round(self.duration, 2), "duration_rounds": self.duration_rounds,
            "full_flow": {"task_count": self.full_flow, "dual_pass_count": self.dual_pass,
                          "dual_pass_rate": _rate(self.dual_pass, self.full_flow)},
            "finalization_decisions": dict(self.decisions),
        }

    def agent_dict(self) -> Dict[str, Any]:
        status = self.statuses
        ended = sum(status[name] for name in ENDED_STATUSES)
        return {
            "task_count": len(self.agent_tasks),
            "rounds": sum(self.roles[role] for role in AGENT_ROLES),
            "by_role": {role: self.roles[role] for role in AGENT_ROLES},
            **status,
            "completion_rate": _rate(status["completed"], ended),
            "duration_sec": round(self.duration, 2),
        }


def collect_stats(days: int = 7, session_id: Optional[str] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        raise ValueError("--days must be a positive integer")
    current = now if now is not None else datetime.now(timezone.utc)
    today = current.astimezone().date()
    try:
        start_date = today - timedelta(days=days - 1)
    except (OverflowError, ValueError):
        raise ValueError("--days is too large")

    overall = _Bucket()
    by_day: Dict[str, _Bucket] = {}
    by_agent: Dict[str, _Bucket] = {}
    unverified = []
    applied_uncleaned = set()

    for entry, task, supported in lifecycle.saved_tasks(None, include_finished=True):
        if not isinstance(task, dict):
            continue
        task_id = entry.name
        try:
            store.validate_task_id(task_id)
        except SystemExit:
            continue
        if session_id is not None and (not supported or task.get("main_session_id") != session_id):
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
                    and last.get("decision") in DECISIONS):
                decision = last["decision"]
        verify, review = rounds.current_checks(records) if supported else ({}, {})
        roles = {record["role"] for record in records}
        rework = "rework" in roles
        full_flow = any(role in WORKER_ROLES for role in roles) and "verify" in roles and "review" in roles
        dual_pass = full_flow and verify.get("outcome") == "PASS" and review.get("outcome") == "PASS"
        has_rounds = isinstance(raw_rounds, list) and bool(raw_rounds)

        buckets = (overall, by_day.setdefault(task_date.isoformat(), _Bucket()))
        for bucket in buckets:
            bucket.add_task(records, executed=has_rounds, legacy=not supported, rework=rework,
                            full_flow=full_flow, dual_pass=dual_pass, decision=decision)
        if supported:
            warnings = review.get("warnings")
            warnings = warnings if isinstance(warnings, list) else []
            unverified.extend(
                (task_id, review.get("round"), warning) for warning in warnings
                if isinstance(warning, str) and "unverified" in warning.lower()
            )
            for record in records:
                if record["role"] not in AGENT_ROLES:
                    continue
                agent = record.get("agent")
                agent = agent.strip() if isinstance(agent, str) and agent.strip() else "unknown"
                by_agent.setdefault(agent, _Bucket()).add_agent(task_id, record)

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
    }
    result.update(overall.to_dict())
    result["unverified_acceptance_warnings"] = {
        "task_count": len(task_ids),
        "warning_count": len(unverified),
        "task_ids": task_ids,
        "warnings": warning_lines,
    }
    result["by_day"] = {key: bucket.to_dict() for key, bucket in sorted(by_day.items())}
    result["by_agent"] = {name: bucket.agent_dict() for name, bucket in sorted(by_agent.items())}
    backlog = sorted(applied_uncleaned)
    result["applied_uncleaned_worktrees"] = {"count": len(backlog), "task_ids": backlog}
    return result


def cmd_stats(args: argparse.Namespace) -> None:
    try:
        result = collect_stats(getattr(args, "days", 7), session_id=lifecycle.query_session(args))
    except ValueError as exc:
        raise SystemExit(str(exc))
    reporting.emit(result)
