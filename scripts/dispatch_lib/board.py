from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Optional
import unicodedata

from . import lifecycle, progress, state, workspace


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
    verify = (evidence["verify"] or {}).get("outcome") or "-"
    review = (evidence["review"] or {}).get("verdict") or "-"
    fields.append(f"verify={verify} review={review}")
    tree = task.get("worktree") or {}
    if any(record["status"] == "running" for record in records):
        fields.append("monitor / inspect")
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
_AGENTS = {"claude": "Claude", "codex": "Codex", "agy": "AGY", "pi": "Pi"}
_RESULTS = {"PASS": "通过", "FAIL": "失败", "ERROR": "出错", "BLOCKED": "受阻", "REQUEST_CHANGES": "需修改"}
_GROUPS = ("active", "attention", "idle", "passed")
_COLORS = {"active": "1;36", "attention": "1;33", "idle": "0", "passed": "32"}


def _status(records: list[dict], verify: Optional[str], review: Optional[str], stale: bool) -> tuple[str, str]:
    if not records:
        return "idle", "待开始"
    latest = records[-1]
    if any(record["status"] == "running" for record in records[:-1]):
        return "attention", "轮次未结"
    if latest["status"] == "running":
        if stale:
            return "attention", "久无心跳"
        return "active", _ROLES[latest["role"]] + "中"
    errors = {"interrupted": "已中断", "timeout": "已超时", "failed": "执行失败"}
    if latest["status"] in errors:
        return "attention", errors[latest["status"]]
    if latest["role"] in ("work", "rework"):
        if latest["outcome"] in ("FAIL", "ERROR"):
            return "attention", "执行失败"
        return "idle", "已返工" if latest["role"] == "rework" else "已执行"
    if review == "BLOCKED":
        return "attention", "复核受阻"
    if review == "REQUEST_CHANGES":
        return "attention", "需修改"
    if verify in ("FAIL", "ERROR"):
        return "attention", "验证失败"
    if review == "ERROR":
        return "attention", "复核出错"
    if latest["outcome"] == "PASS":
        return "passed", _ROLES[latest["role"]] + "通过"
    return "idle", "已结束"


def _summary(task_id: str, task: dict, supported: bool, now: datetime) -> dict:
    project = Path(str(task.get("cwd") or task.get("source_cwd") or "")).name
    row = dict(title=task.get("title") or task_id, project=project,
               group="idle", status="旧版", step="-", verify="-", review="-", age="-")
    if not supported:
        return row
    records = task["rounds"]
    latest = records[-1] if records else {}
    last_work = next((record["round"] for record in reversed(records) if record["role"] in ("work", "rework")), 0)
    evidence = workspace.evidence_summary({"rounds": records[last_work:]}, None)
    verify = (evidence["verify"] or {}).get("outcome")
    review = (evidence["review"] or {}).get("verdict")
    row["verify"] = _RESULTS.get(verify, "-")
    row["review"] = _RESULTS.get(review, "-")
    if latest:
        agent = "本机" if latest["role"] == "verify" else _AGENTS.get(str(latest.get("agent")), "-")
        row["step"] = f"{agent} / {_ROLES[latest['role']]}"
    stale = False
    if latest.get("status") == "running":
        runtime = progress.read(task)
        if runtime:
            elapsed, stale = progress.heartbeat(runtime, now)
            row["age"] = _age(elapsed) if runtime["heartbeat_sec"] else "心跳关闭"
        else:
            row["age"] = "暂无进度"
    else:
        try:
            updated = datetime.strptime(task["updated_at"], progress.TIME_FORMAT).replace(tzinfo=timezone.utc)
            row["age"] = _age(max(0, int((now - updated).total_seconds())))
        except ValueError:
            pass
    row["group"], row["status"] = _status(records, verify, review, stale)
    return row


def _columns(width: int) -> list[tuple[str, str, int]]:
    if width < 16:
        return [("status", "状态", width)]
    extra = []
    if width >= 94:
        extra.append(("project", "项目", 16))
    if width >= 72:
        extra.append(("step", "最近执行", 15))
    if width >= 54:
        extra.extend([("verify", "验证", 4), ("review", "复核", 6)])
    if width >= 34:
        extra.append(("age", "最近更新", 10))
    title_width = min(68, width - 10 - sum(size + 2 for _, _, size in extra))
    return [("status", "状态", 8), ("title", "任务", title_width)] + extra


def _overview(rows: list[dict], width: int, height: Optional[int], color: bool, watch: bool, title: str) -> str:
    rows.sort(key=lambda row: _GROUPS.index(row["group"]))
    active = sum(row["group"] == "active" for row in rows)
    attention = sum(row["group"] == "attention" for row in rows)
    heading = f"运行中 {active}    需关注 {attention}    共 {len(rows)} 项"
    if width >= 50:
        heading = title + "    " + heading
    if watch and width >= 78:
        heading += "     每 2 秒刷新    Ctrl+C 退出"
    columns = _columns(width)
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


def _render(width: int, height: Optional[int] = None, *, details=False, color=False, watch=False,
            session_id=None, include_finished=False) -> str:
    now = datetime.now(timezone.utc)
    rows = []
    for entry, task, supported in lifecycle.saved_tasks(session_id, include_finished=include_finished):
        if supported:
            try:
                state.validate_task_id(entry.name)
            except SystemExit:
                continue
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


def cmd_board(args: argparse.Namespace) -> None:
    session_id = lifecycle.query_session(args)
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
