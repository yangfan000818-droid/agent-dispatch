from __future__ import annotations

import argparse
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Optional
import unicodedata

from . import acceptance, diagnostics, lifecycle, process, progress, reporting, rounds, state, workspace
from . import native, terminal as ghostty


def _unresolved_apply(task: dict) -> Optional[str]:
    phase = (task.get("worktree") or {}).get("apply_state")
    return phase if phase in ("applying", "uncertain") else None


def _attention(task: dict, verify: dict, review: dict, finalization: Optional[dict] = None,
               *, include_role: bool = False) -> tuple[str, str]:
    # A later successful round cannot clear an earlier delivery blocker.
    for record in task["rounds"]:
        audit = record["observation"]
        if audit.get("unexpected_edits"):
            return "只读改动", f"R{record['round']} {record['role']} unexpected_edits"
        # Worktree delivery requires a positive audit even for older records.
        complete = audit.get("audit_complete", not task["use_worktree"])
        if record["status"] == "interrupted" or complete is not True:
            return "审计不全", f"R{record['round']} {record['role']} audit_incomplete"

    warnings = rounds.evidence_warnings(verify, review)
    if finalization and acceptance.unverified_cleared(finalization):
        warnings = [
            warning for warning in warnings
            if not (warning.startswith("verdict_advisory:") and "UNVERIFIED" in warning)
        ]
    if not warnings:
        return "", ""

    def reference(record: dict) -> str:
        number = f"R{record['round']}"
        return f"{number} {record['role']}" if include_role else number

    warning = warnings[0]
    code = warning.partition(":")[0]
    if code == "verdict_inconsistency":
        return "复核矛盾", f"{reference(review)} {code}"
    if code == "zero_tests":
        return "零项测试", f"{reference(verify)} {code}"
    if code == "verify_output_incomplete":
        return "证据不足", f"{reference(verify)} output_complete=false"
    if warning.startswith("verify R"):
        return ("证据过期" if warning.endswith("stale") else "证据不足"), warning
    reason = "UNVERIFIED" if code == "verdict_advisory" else code
    return "证据不足", f"{reference(review)} {reason}"


def _finalization_summary(task_id: str, task: dict) -> Optional[dict]:
    records = task.get("finalizations")
    if not isinstance(records, list) or not any(isinstance(item, dict) for item in records):
        return None
    return acceptance.summary(task, state.task_dir_for(task_id), current=None, refresh=False)


def _clip(value: object, limit: int = 120) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _finalization_detail(summary: Optional[dict]) -> str:
    if not summary or summary["decision"] is None:
        return ""
    unresolved = summary["unresolved"]
    unresolved_label = "?" if unresolved is None else len(unresolved)
    decision = summary["decision"]
    stale = summary["freshness"] in ("stale", "unknown")
    headline = f"终审失效({decision})" if stale else f"终审={decision}"
    parts = [headline, f"补证={len(summary['evidence'])}"]
    if not stale:
        parts.append(f"已解决={len(summary['resolved'])}")
    parts.extend([f"未解决={unresolved_label}", f"freshness={summary['freshness']}"])
    if summary["evidence"]:
        parts.append("补证内容=" + " | ".join(_clip(item) for item in summary["evidence"]))
    return " ".join(parts)


def _finalization_short(summary: Optional[dict]) -> str:
    if not summary or summary["decision"] is None:
        return "-"
    count = len(summary["evidence"])
    if summary["freshness"] in ("stale", "unknown"):
        return f"失效 补证{count}"
    return f"{summary['decision']} 补证{count}"


def _details(task_id: str, task: dict, supported: bool, now: datetime) -> list[str]:
    fields = [task_id, task.get("title") or "(untitled)"]
    if not supported:
        return fields + [task.get("cwd") or task.get("source_cwd") or "-",
                         f"[legacy v{task.get('state_version', 1)} - unsupported]", "inspect manually"]

    records = task["rounds"]
    fields.append(task["cwd"])
    if records:
        latest = records[-1]
        fields.append(f"R{latest['round']} {latest['role']} {latest.get('agent') or '-'} {latest['status']}")
    else:
        fields.append("idle")
    fields.append("progress=" + progress.describe(progress.read(task), now))
    evidence = workspace.evidence_summary(task, None)
    cur_verify, cur_review = rounds.current_checks(records)
    verify_entry = evidence["verify"] or {}
    review_entry = evidence["review"] or {}
    verify = verify_entry.get("outcome") or "-"
    review = review_entry.get("verdict") or "-"
    verify_label = f"{verify} (prior R{verify_entry['round']})" if verify_entry and not cur_verify else verify
    review_label = f"{review} (prior R{review_entry['round']})" if review_entry and not cur_review else review
    fields.append(f"verify={verify_label} review={review_label}")
    finalization = _finalization_summary(task_id, task)
    detail = _finalization_detail(finalization)
    if detail:
        fields.append(detail)
    tree = task.get("worktree") or {}
    phase = _unresolved_apply(task)
    concern, reason = _attention(task, cur_verify, cur_review, finalization)
    if phase:
        fields.append(f"回灌待查 (apply_state={phase})")
    elif any(record["status"] == "running" for record in records):
        fields.append("monitor / inspect")
    elif concern:
        fields.append(f"{concern} ({reason})")
    elif tree.get("applied") or tree.get("cleaned"):
        fields.append("start new task")
    elif verify != "-" or review != "-":
        fields.append("check freshness")
    else:
        fields.append("resume")
    return fields


def _wrap(fields: list[str], width: int) -> str:
    lines = []
    line = ""
    used = 0
    for field in fields:
        text = "".join(char if char.isprintable() else " " for char in str(field))
        sizes = [2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text]
        if line and used + 3 + sum(sizes) <= width:
            line += " | "
            used += 3
        elif line:
            lines.append(line)
            line, used = "  ", 2
        for char, size in zip(text, sizes):
            if used + size > width:
                lines.append(line)
                line, used = "  ", 2
            line += char
            used += size
    lines.append(line)
    return "\n".join(lines)


def _fit(value: str, width: int) -> str:
    text = "".join(char if char.isprintable() else " " for char in str(value))
    used = 0
    for index, char in enumerate(text):
        if used <= width - 3:
            cutoff, prefix_width = index, used
        size = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + size > width:
            return text[:cutoff] + "..." + " " * (width - prefix_width - 3)
        used += size
    return text + " " * (width - used)


def _age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}秒前"
    if seconds < 3600:
        return f"{seconds // 60}分钟前"
    if seconds < 86400:
        return f"{seconds // 3600}小时前"
    return f"{seconds // 86400}天前"


_ROLES = {"work": "执行", "rework": "返工", "verify": "验证", "review": "复核"}
_AGENTS = {"claude": "Claude", "codex": "Codex", "agy": "AGY", "pi": "Pi", "opencode": "OpenCode"}
_RESULTS = {"PASS": "通过", "FAIL": "失败", "ERROR": "出错", "BLOCKED": "受阻", "REQUEST_CHANGES": "需修改"}
_GROUPS = ("active", "attention", "idle", "passed")
_COLORS = {"active": "1;36", "attention": "1;33", "idle": "0", "passed": "32"}


def _status(task: dict, verify: dict, review: dict, stale: bool,
            finalization: Optional[dict] = None, *, quiet: Optional[int] = None) -> tuple[str, str]:
    if _unresolved_apply(task):
        return "attention", "回灌待查"
    records = task["rounds"]
    if not records:
        if finalization and finalization["freshness"] == "not_checked":
            if finalization["decision"] == "blocked":
                return "attention", "终审受阻"
            if finalization["decision"] == "changes_requested":
                return "attention", "需修改"
        return "idle", "待开始"
    latest = records[-1]
    if any(record["status"] == "running" for record in records[:-1]):
        return "attention", "轮次未结"
    if latest["status"] == "running":
        if stale:
            return "attention", "久无心跳"
        if quiet is not None:
            return "attention", "较久无输出"
        return "active", _ROLES[latest["role"]] + "中"
    errors = {"interrupted": "已中断", "timeout": "已超时", "failed": "执行失败"}
    if latest["status"] in errors:
        return "attention", errors[latest["status"]]
    if latest["role"] in ("work", "rework") and latest["outcome"] in ("FAIL", "ERROR"):
        return "attention", "执行失败"
    if review.get("outcome") == "BLOCKED":
        return "attention", "复核受阻"
    if review.get("outcome") == "REQUEST_CHANGES":
        return "attention", "需修改"
    if verify.get("outcome") in ("FAIL", "ERROR"):
        return "attention", "验证失败"
    if review.get("outcome") == "ERROR":
        return "attention", "复核出错"
    concern, _ = _attention(task, verify, review, finalization)
    if concern:
        return "attention", concern
    if finalization and finalization["freshness"] == "not_checked":
        if finalization["decision"] == "blocked":
            return "attention", "终审受阻"
        if finalization["decision"] == "changes_requested":
            return "attention", "需修改"
    if latest["role"] in ("work", "rework"):
        return "idle", "已返工" if latest["role"] == "rework" else "已执行"
    if latest["outcome"] == "PASS":
        return "passed", _ROLES[latest["role"]] + "通过"
    return "idle", "已结束"


def _error_reason(record: dict, fallback: str) -> str:
    diagnosis = record.get("diagnosis")
    kind = diagnosis.get("kind") if isinstance(diagnosis, dict) else None
    for value in (kind, record.get("error_kind")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback


def _attention_reason(task: dict, verify: dict, review: dict, stale: bool, finalization: Optional[dict],
                      *, quiet: Optional[int] = None) -> str:
    # Keep the reason in the same priority order as the status badge.
    phase = _unresolved_apply(task)
    if phase:
        return f"apply_state={phase}"
    records = task["rounds"]
    if not records:
        if (finalization and finalization["freshness"] == "not_checked"
                and finalization["decision"] in ("blocked", "changes_requested")):
            return f"finalization_{finalization['decision']}"
        return ""
    latest = records[-1]
    if any(record["status"] == "running" for record in records[:-1]):
        return "stale_running_round"
    if latest["status"] == "running":
        if stale:
            return "heartbeat_stale"
        return f"idle_{quiet}s" if quiet is not None else ""
    if latest["status"] in ("interrupted", "timeout", "failed"):
        return _error_reason(latest, latest["status"])
    if latest["role"] in ("work", "rework") and latest["outcome"] in ("FAIL", "ERROR"):
        return _error_reason(latest, latest["outcome"])
    if review.get("outcome") == "BLOCKED":
        return "review_blocked"
    if review.get("outcome") == "REQUEST_CHANGES":
        return "review_changes_requested"
    if verify.get("outcome") in ("FAIL", "ERROR"):
        return f"verify_{verify['outcome'].lower()}"
    if review.get("outcome") == "ERROR":
        return _error_reason(review, "review_error")
    _, detail = _attention(task, verify, review, finalization, include_role=True)
    if detail:
        return detail
    if (finalization and finalization["freshness"] == "not_checked"
            and finalization["decision"] in ("blocked", "changes_requested")):
        return f"finalization_{finalization['decision']}"
    return ""


def _attention_round(task: dict, verify: dict, review: dict, stale: bool,
                     finalization: Optional[dict], *, quiet: Optional[int] = None) -> Optional[int]:
    if _unresolved_apply(task):
        return None
    records = task["rounds"]
    if not records:
        if (finalization and finalization["freshness"] == "not_checked"
                and finalization["decision"] in ("blocked", "changes_requested")):
            return finalization.get("round")
        return None
    latest = records[-1]
    if any(record["status"] == "running" for record in records[:-1]):
        return None
    if latest["status"] == "running":
        return latest.get("round") if (stale or quiet is not None) else None
    if latest["status"] in ("interrupted", "timeout", "failed"):
        return latest.get("round")
    if latest["role"] in ("work", "rework") and latest["outcome"] in ("FAIL", "ERROR"):
        return latest.get("round")
    if review.get("outcome") in ("BLOCKED", "REQUEST_CHANGES"):
        return review.get("round")
    if verify.get("outcome") in ("FAIL", "ERROR"):
        return verify.get("round")
    if review.get("outcome") == "ERROR":
        return review.get("round")
    _, detail = _attention(task, verify, review, finalization, include_role=True)
    if detail:
        return None
    if (finalization and finalization["freshness"] == "not_checked"
            and finalization["decision"] in ("blocked", "changes_requested")):
        return finalization.get("round")
    return None


def _round_issue(task: dict, record: dict, verify: dict, review: dict,
                 finalization: Optional[dict]) -> Optional[str]:
    if record["status"] == "running":
        return None
    audit = record.get("observation") or {}
    if audit.get("unexpected_edits"):
        return "unexpected_edits"
    if record["status"] == "interrupted":
        return "interrupted"
    complete = audit.get("audit_complete", not task["use_worktree"])
    if complete is not True:
        return "audit_incomplete"
    if record is not verify and record is not review:
        return None
    warnings = rounds.evidence_warnings(verify, review)
    if finalization and acceptance.unverified_cleared(finalization):
        warnings = [
            warning for warning in warnings
            if not (warning.startswith("verdict_advisory:") and "UNVERIFIED" in warning)
        ]
    if record is review:
        for warning in warnings:
            if warning.startswith("verdict_inconsistency:"):
                return "verdict_inconsistency"
            if warning.startswith("review_evidence_missing:"):
                return "evidence_missing"
            if warning.startswith("verdict_advisory:") and "UNVERIFIED" in warning:
                return "unverified"
            if warning.startswith("verify R"):
                return "verify_stale" if warning.endswith("stale") else "verify_unknown"
    if record is verify:
        for warning in warnings:
            if warning.startswith("zero_tests:"):
                return "zero_tests"
            if warning.startswith("verify_output_incomplete:"):
                return "output_incomplete"
    return None


def _round_duration_sec(record: dict, now: datetime, runtime: Optional[dict] = None) -> Optional[int]:
    if record["status"] == "running":
        raw_started = record.get("started_at")
        if isinstance(raw_started, str) and raw_started:
            try:
                started = progress._timestamp(raw_started)
                return max(0, int((now - started).total_seconds()))
            except ValueError:
                pass
        if runtime and progress._valid_seconds(runtime.get("elapsed_sec")):
            return int(round(runtime["elapsed_sec"]))
        return None
    val = record.get("duration_sec")
    if type(val) in (int, float) and math.isfinite(val) and val >= 0:
        return int(round(val))
    return None


def _saved_plan(task: dict) -> list[dict]:
    steps = task.get("session_finished_plan" if lifecycle.session_finished(task) else "plan")
    if isinstance(steps, list) and all(
        isinstance(step, dict) and isinstance(step.get("title"), str) and step["title"].strip()
        and step.get("status") in ("completed", "in_progress", "pending") for step in steps
    ):
        return steps
    return []


def _summary_with_meta(task_id: str, task: dict, supported: bool, now: datetime,
                       *, include_reason: bool = False) -> tuple[dict, dict]:
    project = Path(str(task.get("cwd") or task.get("source_cwd") or "")).name
    row = dict(title=task.get("title") or task_id, project=project,
               group="idle", status="旧版", step="-", verify="-", review="-", finalization="-", age="-")
    meta: dict = {"finalization": None, "runtime": None, "stale": False, "quiet": None,
                  "verify": {}, "review": {}}
    if not supported:
        return row, meta
    records = task["rounds"]
    latest = records[-1] if records else {}
    verify, review = rounds.current_checks(records)
    row["verify"] = _RESULTS.get(verify.get("outcome"), "-")
    row["review"] = _RESULTS.get(review.get("outcome"), "-")
    finalization = _finalization_summary(task_id, task)
    row["finalization"] = _finalization_short(finalization)
    if latest:
        agent = "本机" if latest["role"] == "verify" else _AGENTS.get(str(latest.get("agent")), "-")
        row["step"] = f"{agent} / {_ROLES[latest['role']]}"
    stale = False
    quiet = None
    runtime = None
    if latest.get("status") == "running":
        runtime = progress.read(task)
        if runtime:
            elapsed, stale = progress.heartbeat(runtime, now)
            if not stale:
                quiet = progress.quiet_stall(runtime)
            row["age"] = _age(elapsed) if runtime["heartbeat_sec"] else "心跳关闭"
        else:
            row["age"] = "暂无进度"
    else:
        try:
            updated = datetime.strptime(task["updated_at"], progress.TIME_FORMAT).replace(tzinfo=timezone.utc)
            row["age"] = _age(max(0, int((now - updated).total_seconds())))
        except ValueError:
            pass
    row["group"], row["status"] = _status(task, verify, review, stale, finalization, quiet=quiet)
    if include_reason and row["group"] == "attention":
        reason = _attention_reason(task, verify, review, stale, finalization, quiet=quiet)
        if reason:
            row["attention_reason"] = reason
    # Main-session work can continue between CLI rounds, including before the first one.
    steps = _saved_plan(task)
    if steps and row["group"] not in ("active", "attention"):
        statuses = {step["status"] for step in steps}
        if lifecycle.session_finished(task):
            if statuses == {"completed"}:
                row["group"], row["status"] = "passed", "已完成"
            else:
                row["group"], row["status"] = "idle", "已结束"
        elif "in_progress" in statuses:
            row["group"], row["status"] = "active", "进行中"
        elif "pending" in statuses:
            row["group"], row["status"] = "idle", "待继续" if "completed" in statuses else "待开始"
        elif not records:
            row["status"] = "步骤完成"
    meta.update(finalization=finalization, runtime=runtime, stale=stale, quiet=quiet,
                verify=verify, review=review)
    return row, meta


def _summary(task_id: str, task: dict, supported: bool, now: datetime, *, include_reason: bool = False) -> dict:
    row, _ = _summary_with_meta(task_id, task, supported, now, include_reason=include_reason)
    return row


def _columns(width: int, status_width: int = 8) -> list[tuple[str, str, int]]:
    if width < 16:
        return [("status", "状态", width)]
    extra = []
    if width >= 94:
        extra.append(("project", "项目", 16))
    if width >= 110:
        extra.append(("finalization", "终审", 14))
    if width >= 72:
        extra.append(("step", "最近执行", 15))
    if width >= 54:
        extra.extend([("verify", "验证", 4), ("review", "复核", 6)])
    if width >= 34:
        extra.append(("age", "最近更新", 10))
    title_width = min(68, width - status_width - 2 - sum(size + 2 for _, _, size in extra))
    return [("status", "状态", status_width), ("title", "任务", title_width)] + extra


def _overview(rows: list[dict], width: int, height: Optional[int], color: bool, watch: bool, title: str) -> str:
    rows.sort(key=lambda row: _GROUPS.index(row["group"]))
    active = sum(row["group"] == "active" for row in rows)
    attention = sum(row["group"] == "attention" for row in rows)
    heading = f"运行中 {active}    需关注 {attention}    共 {len(rows)} 项"
    if width >= 50:
        heading = title + "    " + heading
    if watch and width >= 78:
        heading += "     每 2 秒刷新    Ctrl+C 退出"
    columns = _columns(width, 10 if any(row["status"] == "较久无输出" for row in rows) else 8)
    lines = [_fit(heading, width).rstrip(), "  ".join(_fit(label, size) for _, label, size in columns).rstrip()]
    if color:
        lines[0] = f"\x1b[1m{lines[0]}\x1b[0m"
        lines[1] = f"\x1b[4m{lines[1]}\x1b[0m"
    footer = "结果来自已保存的记录，未检查最新文件    详情加 --details" if width >= 58 else "上次记录   详情加 --details"
    limit = max(1, height - 3) if height else len(rows)
    for row in rows[:limit]:
        cells = [_fit(row[key], size) for key, _, size in columns]
        if color:
            cells[0] = f"\x1b[{_COLORS[row['group']]}m{cells[0]}\x1b[0m"
        lines.append("  ".join(cells).rstrip())
    if limit < len(rows):
        footer = f"另有 {len(rows) - limit} 项，去掉 --watch 查看全部    " + footer
    lines.append(_fit(footer, width).rstrip())
    if height and height < 4:
        return "\n".join(lines[2:2 + height])
    return "\n".join(lines)


def _saved_entries(session_id: Optional[str], include_finished: bool):
    for entry, task, supported in lifecycle.saved_tasks(session_id, include_finished=include_finished):
        if supported:
            try:
                state.validate_task_id(entry.name)
            except SystemExit:
                continue
        yield entry, task, supported


def _render(width: int, height: Optional[int] = None, *, details=False, color=False, watch=False,
            session_id=None, include_finished=False) -> str:
    now = datetime.now(timezone.utc)
    rows = []
    for entry, task, supported in _saved_entries(session_id, include_finished):
        if details:
            row = _wrap(_details(entry.name, task, supported, now), width)
        else:
            row = _summary(entry.name, task, supported, now)
        rows.append((str(task.get("updated_at", "")), entry.name, row))
    title = "全部任务"
    if session_id:
        title = "会话记录" if include_finished else "会话编排"
    if not rows:
        return _wrap([title, "暂无任务"], width)
    rows = [row for _, _, row in sorted(rows, reverse=True)]
    if not details:
        return _overview(rows, width, height, color, watch, title)
    lines = _wrap([title, "freshness: not_checked"], width).splitlines()
    footer = _wrap(["Handoff: dispatch resume TASK_ID",
                    "If no round is active: dispatch status TASK_ID --refresh"], width).splitlines()
    for index, row in enumerate(rows):
        parts = row.splitlines()
        reserved = len(footer) + int(index + 1 < len(rows))
        if height and index and len(lines) + len(parts) + reserved > height:
            lines.append(f"+{len(rows) - index} more (dispatch board)"[:width])
            break
        lines.extend(parts)
    return "\n".join(lines + footer)


def _log_preview(folder: Path, record: dict) -> str:
    if record.get("role") != "verify":
        result = diagnostics.summarize_round_log(folder, record, tail=8, raw=False)
        if result["mode"] == "events" and result["lines"]:
            return "\n".join(result["lines"])[:1024]
        latest = Path(result["path"]) if result["path"] else None
    else:
        latest = diagnostics.latest_round_log(folder, record)
    if latest is not None:
        try:
            return process.read_tail_preview(latest, 1024)
        except OSError:
            pass
    return ""


def _has_delivery_blocker(task: dict, record: dict) -> bool:
    if record["status"] == "running":
        return False
    audit = record.get("observation") or {}
    if audit.get("unexpected_edits"):
        return True
    # Worktree delivery requires a positive audit even for older records.
    complete = audit.get("audit_complete", not task["use_worktree"])
    return record["status"] == "interrupted" or complete is not True


def _is_superseded(task: dict, records: list[dict], index: int) -> bool:
    record = records[index]
    if record["status"] == "running":
        return False
    if record["status"] == "completed" and record.get("outcome") in (None, "PASS"):
        return False
    if _has_delivery_blocker(task, record):
        return False
    later = records[index + 1:]
    if any(item["role"] in rounds.WORKER_ROLES for item in later):
        return True
    return record["role"] in ("verify", "review") and any(item["role"] == record["role"] for item in later)


def _rework_trigger(records: list[dict], end_index: int,
                    finalizations: list[dict]) -> tuple[Optional[int], Optional[str]]:
    prefix = records[:end_index]
    verify, review = rounds.current_checks(prefix)
    if review.get("outcome") == "REQUEST_CHANGES":
        return review.get("round"), "review_changes_requested"
    if review.get("outcome") == "BLOCKED":
        return review.get("round"), "review_blocked"
    if verify.get("outcome") == "FAIL":
        return verify.get("round"), "verify_fail"
    if verify.get("outcome") == "ERROR":
        return verify.get("round"), "verify_error"
    if end_index > 0:
        prev = prefix[-1]
        prev_round = prev.get("round")
        matching = [item for item in finalizations if item.get("round") == prev_round]
        if matching and matching[-1].get("decision") == "changes_requested":
            return prev_round, "finalization_changes_requested"
        if prev["role"] in rounds.WORKER_ROLES and (
            prev["status"] in ("failed", "timeout", "interrupted")
            or prev.get("outcome") in ("FAIL", "ERROR")
        ):
            return prev_round, "worker_failed"
    return None, None


def _rework_info(task_id: str, task: dict, row: dict, finished: bool,
                 finalization: Optional[dict] = None) -> Optional[dict]:
    records = task["rounds"]
    rework_indices = [i for i, r in enumerate(records) if r["role"] == "rework"]
    count = len(rework_indices)
    latest = records[-1] if records else None
    raw_finalizations = task.get("finalizations")
    finalizations = (
        [item for item in raw_finalizations if isinstance(item, dict)]
        if isinstance(raw_finalizations, list) else []
    )
    attention_reason = row.get("attention_reason") or ""

    rework_idx: Optional[int] = None
    trigger_round: Optional[int] = None
    trigger_reason: Optional[str] = None
    if finished:
        if count == 0:
            return None
        phase = "history"
        rework_idx = rework_indices[-1]
    elif latest and latest["role"] == "rework" and latest["status"] == "running":
        phase = "active"
        rework_idx = len(records) - 1
    elif latest and latest["role"] == "rework" and (
        latest["status"] in ("interrupted", "timeout", "failed")
        or latest.get("outcome") in ("FAIL", "ERROR")
    ):
        phase = "failed"
        rework_idx = len(records) - 1
    elif (row["group"] == "attention"
          and attention_reason in ("review_changes_requested", "verify_fail", "finalization_changes_requested")):
        phase = "requested"
        trigger_reason = attention_reason
        verify, review = rounds.current_checks(records)
        if attention_reason == "review_changes_requested":
            trigger_round = review.get("round")
        elif attention_reason == "verify_fail":
            trigger_round = verify.get("round")
        else:
            summary = finalization if finalization is not None else _finalization_summary(task_id, task)
            trigger_round = summary["round"] if summary else None
    elif latest and latest["role"] == "rework" and latest["status"] == "completed" and row["group"] != "attention":
        phase = "awaiting_check"
        rework_idx = len(records) - 1
    elif count > 0:
        phase = "history"
        rework_idx = rework_indices[-1]
    else:
        return None

    info: dict = {"count": count, "phase": phase}
    if rework_idx is not None:
        rec = records[rework_idx]
        trigger_round, trigger_reason = _rework_trigger(records, rework_idx, finalizations)
        agent = _AGENTS.get(str(rec.get("agent")))
        if agent:
            info["agent"] = agent
        if type(rec.get("round")) is int and rec["round"] > 0:
            info["round"] = rec["round"]
        resumed = rec.get("resumed_from_round")
        if type(resumed) is int and resumed > 0:
            info["resumed_from_round"] = resumed
    if type(trigger_round) is int and trigger_round > 0:
        info["trigger_round"] = trigger_round
    if trigger_reason is not None:
        info["trigger_reason"] = trigger_reason
    return info


def _plan(task: dict, row: dict, finished: bool, now: Optional[datetime] = None, *,
          runtime: Optional[dict] = None, finalization: Optional[dict] = None,
          is_stalled: bool = False) -> list[dict]:
    steps = _saved_plan(task)
    if steps:
        in_progress_count = sum(1 for step in steps if step["status"] == "in_progress")
        result = []
        for step in steps:
            status = step["status"]
            if finished and status != "completed":
                status = "stopped"
            elif row["group"] == "attention" and status == "in_progress" and in_progress_count == 1:
                status = "attention"
            result.append({"title": step["title"], "status": status})
        return result

    # Older tasks have only their recorded rounds. A check passing does not close the task.
    records = task["rounds"]
    verify, review = rounds.current_checks(records)
    raw_finalizations = task.get("finalizations")
    finalizations = (
        [item for item in raw_finalizations if isinstance(item, dict)]
        if isinstance(raw_finalizations, list) else []
    )
    latest = records[-1] if records else None
    current_time = now if now is not None else datetime.now(timezone.utc)
    result = []
    rework_seq = 0
    for index, record in enumerate(records):
        role = record["role"]
        agent = _AGENTS.get(str(record.get("agent")))
        title = _ROLES[role] + (f" · {agent}" if agent else "")
        issue = _round_issue(task, record, verify, review, finalization)
        superseded = False if issue is not None else _is_superseded(task, records, index)
        if record["status"] == "running":
            status = "in_progress" if row["group"] == "active" else "attention"
        elif issue is not None:
            status = "attention"
        elif record["status"] == "completed" and record.get("outcome") in (None, "PASS"):
            status = "completed"
        elif superseded:
            status = "stopped"
        else:
            status = "attention"
        item: dict = {"title": title, "status": status, "round": record["round"], "role": role}
        if record["status"] != "completed":
            item["round_status"] = record["status"]
        if role == "rework":
            rework_seq += 1
            item["rework_index"] = rework_seq
            trigger_round, trigger_reason = _rework_trigger(records, index, finalizations)
            if type(trigger_round) is int and trigger_round > 0:
                item["trigger_round"] = trigger_round
            if trigger_reason is not None:
                item["trigger_reason"] = trigger_reason
        resumed = record.get("resumed_from_round")
        if type(resumed) is int and resumed > 0:
            item["resumed_from_round"] = resumed
        if isinstance(record.get("outcome"), str) and record["outcome"]:
            item["outcome"] = record["outcome"]
        if superseded:
            item["superseded"] = True
        if issue is not None:
            item["issue"] = issue
        duration = _round_duration_sec(record, current_time, runtime if record is latest else None)
        if duration is not None:
            item["duration_sec"] = duration
        if record["status"] == "running" and record is latest:
            if runtime and isinstance(runtime.get("stage"), str):
                item["stage"] = runtime["stage"]
            if is_stalled:
                item["stalled"] = True
        if role == "verify" and isinstance(record.get("commands"), list):
            cmds = [cmd for cmd in record["commands"] if isinstance(cmd, dict)]
            if len(cmds) > 1 or any(cmd.get("outcome") != "PASS" for cmd in cmds):
                item["commands_total"] = len(cmds)
                item["commands_passed"] = sum(1 for cmd in cmds if cmd.get("outcome") == "PASS")
        result.append(item)
    return result


def json_board(session_id: Optional[str], include_finished: bool = False, log_id: Optional[str] = None) -> dict:
    now = datetime.now(timezone.utc)
    tasks = native.rows(session_id, include_finished)
    if session_id is None or include_finished:
        for row in tasks:
            row["finished"] = row["status"] in native.TERMINAL_STATUS_TEXT
    for entry, task, supported in _saved_entries(session_id, include_finished):
        row, meta = _summary_with_meta(entry.name, task, supported, now, include_reason=True)
        records = task.get("rounds")
        if supported and records and entry.name == log_id:
            row["log"] = _log_preview(entry, records[-1])
        if supported:
            is_finished = lifecycle.session_finished(task)
            finalization = meta["finalization"]
            runtime = meta["runtime"]
            is_stalled = bool(meta["stale"] or meta["quiet"] is not None)
            if lifecycle._has_uncleaned_worktree(entry, task):
                row["worktree_active"] = True
            if row["group"] == "attention":
                att_round = _attention_round(
                    task, meta["verify"], meta["review"], meta["stale"], finalization, quiet=meta["quiet"],
                )
                if type(att_round) is int:
                    row["attention_round"] = att_round
            latest = records[-1] if records else None
            if latest and latest.get("status") == "running":
                running_sec = _round_duration_sec(latest, now, runtime)
                if running_sec is not None:
                    row["running_sec"] = running_sec
                if runtime and isinstance(runtime.get("stage"), str):
                    row["running_stage"] = runtime["stage"]
            rework_info = _rework_info(entry.name, task, row, is_finished, finalization)
            if rework_info is not None:
                row["rework"] = rework_info
            if session_id and (include_finished or task.get("plan")):
                row["finished"] = is_finished
                row["plan"] = _plan(task, row, is_finished, now, runtime=runtime,
                                    finalization=finalization, is_stalled=is_stalled)
            elif session_id is None:
                row["finished"] = is_finished
        row.update(
            task_id=entry.name,
            title=str(row["title"]),
            main_session_id=task.get("main_session_id") if isinstance(task.get("main_session_id"), str) else None,
            source_cwd=str(task.get("source_cwd") or task.get("cwd") or ""),
            updated_at=str(task.get("updated_at") or ""),
            round=len(records) if isinstance(records, list) else 0,
        )
        tasks.append(row)
    tasks.sort(key=lambda row: (row["updated_at"], row["task_id"]), reverse=True)
    return {"session_id": session_id, "tasks": tasks}


def cmd_board(args: argparse.Namespace) -> None:
    if args.json and (args.watch or args.details):
        raise SystemExit("--json is mutually exclusive with --watch and --details")
    if args.log and not args.json:
        raise SystemExit("--log requires --json")
    if args.terminal:
        if not args.json:
            raise SystemExit("--terminal requires --json")
        session_id = ghostty.resolve(*args.terminal)
        if session_id is None:
            reporting.emit({"session_id": None, "tasks": []})
            return
    else:
        session_id = lifecycle.query_session(args)
    if args.json:
        snapshot = json_board(session_id, include_finished=args.include_finished, log_id=args.log)
        # A new conversation may take over the same foreground process mid-scan.
        if args.terminal and ghostty.resolve(*args.terminal) != session_id:
            snapshot = {"session_id": None, "tasks": []}
        reporting.emit(snapshot)
        return
    terminal = sys.stdout.isatty()
    interactive = terminal and os.getenv("TERM") != "dumb"
    redraw = args.watch and interactive
    color = interactive and not os.getenv("NO_COLOR")
    try:
        while True:
            size = shutil.get_terminal_size()
            width = max(4, size.columns) if terminal else (sys.maxsize if args.details else 120)
            frame = _render(width, max(1, size.lines - 1) if redraw else None,
                            details=args.details, color=color, watch=args.watch,
                            session_id=session_id, include_finished=args.include_finished)
            if redraw:
                frame = "\x1b[H" + frame.replace("\n", "\x1b[K\n") + "\x1b[J"
            print(frame, flush=True)
            if not args.watch:
                return
            time.sleep(2)
    except KeyboardInterrupt:
        return
