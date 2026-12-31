from __future__ import annotations

import argparse
import os
import sys

from . import diagnostics, native, notes, state, terminal
from .acceptance import DECISIONS, cmd_finalize
from .agents import AGENT_NAMES
from .board import cmd_board
from .collection import cmd_collect
from .delivery import cmd_apply, cmd_cleanup, cmd_reconcile
from .lifecycle import (
    cmd_doctor,
    cmd_init,
    cmd_list,
    cmd_plan,
    cmd_prune,
    cmd_session,
)
from .reporting import (
    cmd_diff,
    cmd_report,
    cmd_resume,
    cmd_status,
)
from .rounds import cmd_round
from .stats import cmd_stats


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid positive integer: {value!r}")
    if number <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer: {value!r}")
    return number


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Multi-agent task dispatcher")
    p.add_argument("--allow-nested", action="store_true", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command", required=True)

    sp_doc = sub.add_parser("doctor", help="Check available agent CLIs and configured models")
    sp_doc.add_argument("--cwd", help="Project directory for Claude permission detection")
    sp_doc.set_defaults(func=cmd_doctor)

    sp_init = sub.add_parser("init", help="Initialize a task and snapshot working-tree baseline")
    sp_init.add_argument("--cwd", default=None, help="Target project working directory (default: current directory)")
    sp_init.add_argument("--title", required=True, help="Short task title")
    init_spec_grp = sp_init.add_mutually_exclusive_group()
    init_spec_grp.add_argument("--spec", help="Task spec text")
    init_spec_grp.add_argument("--spec-file", help="Path to task spec markdown file, or '-' for stdin")
    sp_init.add_argument("--scope", default=None, help="Comma-separated allowed file/dir globs or prefixes")
    sp_init.add_argument(
        "--kind",
        default="general",
        choices=list(state.TASK_KINDS),
        help="Task kind for tailored worker/reviewer rubrics (default: general)",
    )
    sp_init.add_argument("--task-id", help="Optional custom task ID")
    sp_init.add_argument("--worker", default="claude", choices=AGENT_NAMES)
    sp_init.add_argument("--reviewer", default="opencode", choices=AGENT_NAMES,
                         help="Reviewer for this task (default: %(default)s)")
    init_mode_grp = sp_init.add_mutually_exclusive_group()
    init_mode_grp.add_argument(
        "--worktree",
        action="store_true",
        help="Run this task in a detached Git worktree (default: off, in-place)",
    )
    init_mode_grp.add_argument(
        "--git-isolated",
        action="store_true",
        help="Run this task in Git-isolated mode; requires an explicit --cwd",
    )
    sp_init.add_argument("--base-ref", default="HEAD", help="Starting ref for the detached worktree (default: HEAD)")
    sp_init.set_defaults(func=cmd_init)

    sp_attach = sub.add_parser("attach", help="Move a task to this main session and mark it active")
    sp_attach.add_argument("task_id")
    sp_attach.set_defaults(func=cmd_session)
    sp_finish = sub.add_parser("finish", help="End orchestration in this session, keeping task history")
    sp_finish.add_argument("task_ids", nargs="*", metavar="TASK_ID",
                           help="One or more task IDs to finish")
    sp_finish.add_argument("--stale", action="store_true",
                           help="Finish stale open tasks in this session without running rounds or active worktrees")
    sp_finish.add_argument("--older-than-days", type=int, default=None,
                           help="With --stale, only finish tasks untouched for at least N days (default: 3)")
    sp_finish.add_argument("--dry-run", action="store_true",
                           help="Preview what would be finished without changing task state")
    sp_finish.set_defaults(func=cmd_session)
    sp_plan = sub.add_parser("plan", help="Replace the ordered steps of an active session task")
    sp_plan.add_argument("task_id")
    sp_plan.add_argument("--done", action="append", default=[], metavar="STEP", help="Completed step (repeatable)")
    sp_plan.add_argument("--doing", action="append", default=[], metavar="STEP", help="Current step (repeatable)")
    sp_plan.add_argument("--next", action="append", default=[], metavar="STEP", help="Upcoming step (repeatable)")
    sp_plan.set_defaults(func=cmd_plan)

    sp_work = sub.add_parser("work", help="Dispatch implementation to worker agent (default: claude)")
    sp_work.add_argument("task_id")
    sp_work.add_argument("--agent", choices=AGENT_NAMES, help="Override worker agent")
    sp_work.add_argument("--model", help="Optional model override (default: inherit agent CLI config)")
    effort_help = ("Optional reasoning effort (low|medium|high|xhigh|max, also none for agy and off|minimal for pi; "
                   "OpenCode uses the variant in provider/model#variant)")
    sp_work.add_argument("--effort", help=effort_help)
    sp_work.add_argument("--permission-mode", help="Optional permission mode (claude) or execution mode (agy) override")
    work_extra_grp = sp_work.add_mutually_exclusive_group()
    work_extra_grp.add_argument("--extra", help="Additional inline context")
    work_extra_grp.add_argument("--extra-file", help="Additional context file (or '-')")
    sp_work.add_argument("--timeout", type=_positive_int, default=900, help="Timeout in seconds (default: 900)")
    sp_work.set_defaults(func=cmd_round)

    sp_rework = sub.add_parser("rework", help="Send curated review feedback to worker (resumes session)")
    sp_rework.add_argument("task_id")
    rework_fb_grp = sp_rework.add_mutually_exclusive_group()
    rework_fb_grp.add_argument("--feedback", help="Inline fix instructions")
    rework_fb_grp.add_argument("--feedback-file", help="File with fix instructions (or '-')")
    sp_rework.add_argument("--agent", choices=AGENT_NAMES, help="Switch worker agent")
    sp_rework.add_argument("--model", help="Optional model override")
    sp_rework.add_argument("--effort", help=effort_help)
    sp_rework.add_argument("--permission-mode", help="Optional permission mode (claude) or execution mode (agy) override")
    sp_rework.add_argument("--fresh", action="store_true", help="Do not resume previous session")
    sp_rework.add_argument("--timeout", type=_positive_int, default=900, help="Timeout in seconds (default: 900)")
    sp_rework.set_defaults(func=cmd_round)


    sp_verify = sub.add_parser(
        "verify",
        help="Directly execute verification commands in the task workspace and record ground-truth exit codes",
    )
    sp_verify.add_argument("task_id")
    sp_verify.add_argument("--cmd", action="append", required=True, help="Shell verification command to execute (repeatable)")
    sp_verify.add_argument(
        "--readonly",
        action="store_true",
        help="Flag any workspace file changes during verification as unexpected_edits",
    )
    sp_verify.add_argument("--timeout", type=_positive_int, default=300, help="Per-command timeout in seconds (default: 300)")
    sp_verify.set_defaults(func=cmd_round)

    sp_rev = sub.add_parser("review", help="Dispatch read-only review (default for new tasks: opencode)")
    sp_rev.add_argument("task_id")
    sp_rev.add_argument("--agent", choices=AGENT_NAMES, help="Override reviewer agent")
    sp_rev.add_argument("--model", help="Optional model override (default: inherit agent CLI config)")
    sp_rev.add_argument("--effort", help=effort_help)
    sp_rev.add_argument("--resume", action="store_true", help="Resume the latest successful review session (faster re-review)")
    sp_rev.add_argument("--focus", default="", help="Extra review focus points from main agent")
    sp_rev.add_argument("--timeout", type=_positive_int, default=600, help="Timeout in seconds (default: 600)")
    sp_rev.set_defaults(func=cmd_round)

    sp_diff = sub.add_parser("diff", help="Show scoped diff of files changed in this task")
    sp_diff.add_argument("task_id")
    sp_diff.add_argument("--stat", action="store_true", help="Output JSON change summary instead of diff")
    sp_diff.set_defaults(func=cmd_diff)

    sp_resume = sub.add_parser(
        "resume", help="Show saved handoff without scanning the workspace or starting a round",
        description="Briefly share the task lock to read saved metadata. Concurrent exclusive commands "
                    "can fail immediately with LockContentionError, and prune can skip this task.",
    )
    sp_resume.add_argument("task_id")
    sp_resume.set_defaults(func=cmd_resume)

    sp_logs = sub.add_parser("logs", help="Show bounded readable activity log for a round")
    sp_logs.add_argument("task_id")
    sp_logs.add_argument("--round", type=_positive_int, default=None, help="Round number (default: latest)")
    sp_logs.add_argument("--tail", type=_positive_int, default=20, help="Number of trailing entries to show (default: 20)")
    sp_logs.add_argument("--raw", action="store_true", help="Show raw trailing lines instead of parsed events")
    sp_logs.set_defaults(func=diagnostics.cmd_logs)

    sp_status = sub.add_parser("status", help="Show task status JSON")
    sp_status.add_argument("task_id")
    sp_status.set_defaults(func=cmd_status)

    sp_report = sub.add_parser("report", help="Render final Markdown report for orchestrator review")
    sp_report.add_argument("task_id")
    sp_report.set_defaults(func=cmd_report)

    sp_note = sub.add_parser("note", help="Append an independent business observation to a task")
    sp_note.add_argument("task_id")
    sp_note.add_argument("--source", required=True, choices=notes.SOURCES)
    sp_note.add_argument("--result", required=True, choices=notes.RESULTS)
    sp_note.add_argument("--subject", help="Check identifier, e.g. h5.telemetry.response (inherited for corrections)")
    sp_note.add_argument("--round", type=int, help="Anchor round (default: latest, 0 before any round)")
    sp_note.add_argument("--observed-at", help="ISO 8601 time with timezone (default: recording time)")
    sp_note.add_argument("--summary", help="Single-line summary or retraction reason, stored verbatim")
    sp_note.add_argument("--evidence", action="append", help="Verbatim evidence (repeatable, optional for retractions)")
    sp_note.add_argument("--ref", action="append", dest="refs", help="Short key=value tag (repeatable)")
    sp_note.add_argument("--supersedes", help="ID of the active note to correct or retract")
    sp_note.add_argument("--idempotency-key", help="Reuse the same key to retry the same observation")
    sp_note.add_argument("--from-json", choices=["-"], help="Read subject, summary, evidence, refs, idempotency_key from stdin")
    sp_note.set_defaults(func=notes.cmd_note)

    for query in (sp_status, sp_report):
        query.add_argument("--refresh", action="store_true", help="Scan workspace changes and check evidence freshness")

    sp_apply = sub.add_parser(
        "apply",
        help="Apply changes from a --worktree task back to the source repo as an atomic patch",
    )
    sp_apply.add_argument("task_id")
    apply_mode = sp_apply.add_mutually_exclusive_group()
    apply_mode.add_argument("--dry-run", action="store_true", help="Check patch and preview target changes")
    apply_mode.add_argument("--expect", metavar="SHA256", help="Require the previewed patch and target snapshot")
    sp_apply.add_argument(
        "--allow-out-of-scope",
        action="store_true",
        help="Allow out-of-scope paths only; all other checks still apply",
    )
    sp_apply.add_argument(
        "--allow-incomplete-audit",
        action="store_true",
        help="Allow historical incomplete-audit rounds only when live workspace observation is complete",
    )
    sp_apply.add_argument(
        "--allow-readonly-edits",
        action="store_true",
        help="Allow historical readonly unexpected_edits after inspecting final diff",
    )
    sp_apply.set_defaults(func=cmd_apply)

    sp_collect = sub.add_parser("collect", help="Deliver new files from reviewed, isolated non-Git docs tasks")
    sp_collect.add_argument("task_ids", nargs="+", metavar="ID")
    sp_collect.add_argument("--dest", required=True, help="Existing non-Git destination directory")
    sp_collect.add_argument("--session", help="Override the main session ID")
    collect_mode = sp_collect.add_mutually_exclusive_group(required=True)
    collect_mode.add_argument("--dry-run", action="store_true", help="Preview the batch and its manifest SHA-256")
    collect_mode.add_argument("--expect", metavar="SHA256", help="Deliver only the exact previewed manifest")
    sp_collect.set_defaults(func=cmd_collect)

    sp_clean = sub.add_parser("cleanup", help="Remove a task's detached worktree")
    sp_clean.add_argument("task_id", nargs="?")
    sp_clean.add_argument("--applied", action="store_true", help="Preview or safely clean delivered worktrees")
    sp_clean.add_argument("--all-sessions", action="store_true",
                          help="Include delivered worktrees across main sessions (requires --applied)")
    sp_clean.add_argument("--dry-run", action="store_true", help="Report what would be cleaned without deleting anything")
    sp_clean.add_argument("--force", action="store_true",
                          help="Discard uncommitted edits and ignored files. Running rounds still block cleanup.")
    sp_clean.add_argument("--purge", action="store_true", help="Also delete task metadata under ~/.cache/agent-dispatch/<task-id> (or $AGENT_DISPATCH_HOME)")
    sp_clean.set_defaults(func=cmd_cleanup)

    sp_reconcile = sub.add_parser(
        "reconcile",
        help="Mark stuck running rounds interrupted after confirming the runner and child stopped",
    )
    sp_reconcile.add_argument("task_id")
    sp_reconcile.add_argument(
        "--terminate-child",
        action="store_true",
        help="Terminate the recorded child process group if it is still alive",
    )
    sp_reconcile.add_argument(
        "--confirm-stopped",
        action="store_true",
        help="Confirm no writer is still active when child status cannot be proved automatically",
    )
    sp_reconcile.set_defaults(func=cmd_reconcile)

    sp_prune = sub.add_parser("prune", help="Prune old cached tasks, preserving active sessions and worktrees")
    sp_prune.add_argument("--older-than-days", type=int, default=7, help="Only prune tasks older than N days (default: 7)")
    sp_prune.add_argument("--dry-run", action="store_true", help="Report what would be pruned without deleting")
    sp_prune.add_argument("--all-sessions", action="store_true", help="Prune finished tasks across main sessions")
    sp_prune.add_argument("--include-unassigned", action="store_true",
                          help="Also prune old unassigned tasks (requires --all-sessions)")
    sp_prune.set_defaults(func=cmd_prune)

    for command in (sp_init, sp_attach, sp_finish, sp_plan, sp_note, sp_work, sp_rework, sp_verify, sp_rev,
                    sp_apply, sp_clean, sp_reconcile, sp_prune):
        command.add_argument("--session", metavar="ID", help="Override the main session ID")

    sp_list = sub.add_parser("list", help="List tasks stored under ~/.cache/agent-dispatch (or $AGENT_DISPATCH_HOME)")
    sp_list.add_argument(
        "--active-worktrees",
        action="store_true",
        help="Only list tasks that still have an uncleaned worktree",
    )
    sp_list.set_defaults(func=cmd_list)

    native.add_parser(sub)
    bind = sub.add_parser("bind", help="Link a main session to a local Ghostty terminal")
    bind.add_argument("--session", metavar="ID", help="Override the main session ID")
    bind.add_argument("--terminal", nargs=2, metavar=("TTY", "PID"), help="Explicit foreground process")
    bind.set_defaults(func=terminal.cmd_bind)
    hook = sub.add_parser("panel-hook", help="Read a session or native subagent hook from stdin")
    hook.set_defaults(func=native.cmd_hook)

    sp_board = sub.add_parser("board", help="Show active tasks in this main session, or all tasks outside a session")
    sp_board.add_argument("--details", action="store_true", help="Show full task IDs, paths and saved results")
    sp_board.add_argument("--watch", action="store_true", help="Refresh every 2 seconds until Ctrl-C")
    sp_board.add_argument("--json", action="store_true",
                          help="Print one structured JSON snapshot (mutually exclusive with --watch and --details)")
    sp_board.add_argument("--log", metavar="TASK_ID", help="Include a short log preview for one visible JSON task")
    sp_board.set_defaults(func=cmd_board)

    sp_stats = sub.add_parser("stats", help="Show read-only aggregate statistics for recent tasks")
    sp_stats.add_argument("--days", type=_positive_int, default=7,
                          help="Number of local calendar days including today (default: 7)")
    sp_stats.add_argument("--cwd", metavar="DIR", help="Filter tasks by project directory")
    sp_stats.add_argument("--text", action="store_true", help="Print a compact text summary instead of JSON")
    stats_scope = sp_stats.add_mutually_exclusive_group()
    stats_scope.add_argument("--current-session", action="store_true", help="Require the current main session")
    stats_scope.add_argument("--session", metavar="ID", help="Filter by main session ID")
    sp_stats.set_defaults(func=cmd_stats)

    sp_finalize = sub.add_parser("finalize", help="Record the main session's final decision for a task")
    sp_finalize.add_argument("task_id")
    sp_finalize.add_argument("--decision", required=True, choices=DECISIONS,
                             help="Final decision for the current round")
    sp_finalize.add_argument("--evidence", action="append", required=True,
                             help="Evidence supporting the decision (repeatable)")
    sp_finalize.add_argument("--resolve", action="append", type=int, default=[],
                             help="1-based dod_checks UNVERIFIED index to resolve (repeatable, one per flag)")
    sp_finalize.add_argument("--session", metavar="ID", help="Override the main session ID")
    sp_finalize.set_defaults(func=cmd_finalize)

    for query in (sp_list, sp_board):
        scope = query.add_mutually_exclusive_group()
        scope.add_argument("--current-session", action="store_true", help="Require the current main session")
        scope.add_argument("--session", metavar="ID", help="Filter by main session ID")
        if query is sp_board:
            scope.add_argument("--all", action="store_true", help="Include all sessions and unassigned tasks")
            scope.add_argument("--terminal", nargs=2, metavar=("TTY", "PID"),
                               help="With --json, restrict to this bound Ghostty foreground process")
        query.add_argument("--include-finished", action="store_true", help="Include finished tasks in the session")

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
        sys.stdout.flush()
    except BrokenPipeError:
        # Avoid a second failed flush at interpreter shutdown (exit status 120).
        with open(os.devnull, "w") as devnull:
            os.dup2(devnull.fileno(), 1)
        raise SystemExit(141)
    except KeyboardInterrupt:
        raise SystemExit(130)
