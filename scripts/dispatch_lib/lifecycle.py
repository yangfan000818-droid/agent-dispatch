from __future__ import annotations

import argparse
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import agents, native, notes, reporting, state as store, terminal, workspace, worktree
from .state import saved_tasks, session_finished
from .delivery import cmd_apply, cmd_cleanup, cmd_reconcile
from .reporting import cmd_diff, cmd_report, cmd_resume, cmd_status

_DOCTOR_SIZE_ENTRY_LIMIT = 10_000


def _has_uncleaned_worktree(task_dir: Path, state: Dict[str, Any]) -> bool:
    if os.path.lexists(task_dir / "worktree"):
        return True
    wt = state.get("worktree") or {}
    if not isinstance(wt, dict):
        return True
    return bool(state.get("use_worktree") or wt) and wt.get("cleaned") is not True


def _dir_size_bytes(path: Path, limit: Optional[int] = None) -> Tuple[int, int, bool]:
    total = 0
    scanned = 0
    pending = [path]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if limit is not None and scanned >= limit:
                        return total, scanned, True
                    scanned += 1
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, scanned, False


def _collect_cache_stats(state_root: Path) -> Dict[str, Any]:
    task_count = 0
    active_wt_count = 0
    total_bytes = 0
    remaining = _DOCTOR_SIZE_ENTRY_LIMIT
    truncated = False
    if state_root.is_dir():
        for entry in state_root.iterdir():
            if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                continue
            state_path = entry / "state.json"
            if state_path.is_symlink() or not state_path.is_file():
                continue
            task_count += 1
            if remaining:
                size, scanned, truncated = _dir_size_bytes(entry, remaining)
                remaining -= scanned
                total_bytes += size
            else:
                truncated = True
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
                if _has_uncleaned_worktree(entry, st):
                    active_wt_count += 1
            except Exception:
                pass
    return {
        "task_count": task_count,
        "active_worktree_count": active_wt_count,
        "total_size_mb": round(total_bytes / (1024 * 1024), 2),
        "size_truncated": truncated,
    }


def _contains_path(root: Path, path: Path) -> bool:
    # The cache may not exist yet. Walk up to existing ancestors so aliases
    # on case-insensitive volumes compare by device and inode, not spelling.
    key = store._directory_key(root)
    return any(store._directory_key(parent) == key for parent in (path, *path.parents))


def _paths_overlap(a: Path, b: Path) -> bool:
    return _contains_path(a, b) or _contains_path(b, a)


def cmd_doctor(args: argparse.Namespace) -> None:
    state_root = store.get_state_root()
    cwd = Path(args.cwd).resolve() if getattr(args, "cwd", None) else None
    if cwd is not None and not cwd.is_dir():
        raise SystemExit(f"Working directory does not exist: {cwd}")
    raw_session, session_source = store.detect_main_session()
    session_info: Dict[str, Any] = {"detected": False, "source": session_source, "session_id": None}
    session_warning: Optional[str] = None
    if raw_session is not None:
        try:
            validated = store.main_session_id(raw_session)
            session_info = {"detected": validated is not None, "source": session_source, "session_id": validated}
        except SystemExit as exc:
            session_info["error"] = str(exc)
            session_warning = f"invalid_main_session_id ({session_source}): {exc}"

    state_root_overlaps: Optional[bool] = None
    git_check_warning: Optional[str] = None
    if cwd is not None:
        cache = state_root.resolve()
        repo_root = cwd
        try:
            in_git = workspace.is_git_repo(cwd)
            if in_git:
                repo_root = workspace.git_root(cwd) or cwd
        except (OSError, SystemExit) as exc:
            git_check_warning = f"git_repo_check_unavailable: {exc}"
        state_root_overlaps = any(_paths_overlap(cache, root) for root in (cwd, repo_root))

    report: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "state_root": str(state_root),
        "state_root_is_default": not bool(os.environ.get("AGENT_DISPATCH_HOME", "").strip()),
        "state_root_overlaps_workspace": state_root_overlaps,
        "session": session_info,
        "tools": {},
        "schemas": {},
        "configured_models": {tool: agents.detect_configured_model(tool) for tool in agents.AGENT_NAMES},
        "claude_default_permission_mode": agents.detect_claude_default_permission_mode(cwd=cwd),
        "cache_stats": _collect_cache_stats(state_root),
        "warnings": [],
    }
    if git_check_warning:
        report["warnings"].append(git_check_warning)
    if session_warning:
        report["warnings"].append(session_warning)
    if state_root_overlaps:
        report["warnings"].append(
            f"state_root_overlaps_workspace: {state_root} overlaps {cwd}; set AGENT_DISPATCH_HOME outside the workspace"
        )
    for tool in (*agents.AGENT_NAMES, "git"):
        path = store.resolve_bin(tool)
        version = None
        if path:
            try:
                res = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
                lines = (res.stdout or res.stderr).strip().splitlines()
                version = lines[0] if lines else None
            except Exception as exc:
                version = f"error: {exc}"
        report["tools"][tool] = {"path": path, "version": version}

    name, spath = "review", store.REVIEW_SCHEMA_PATH
    exists = spath.is_file()
    valid = False
    err = None
    if exists:
        try:
            schema = json.loads(spath.read_text(encoding="utf-8"))
            valid = (isinstance(schema, dict) and schema.get("type") == "object"
                     and isinstance(schema.get("properties"), dict)
                     and isinstance(schema.get("required"), list))
            if not valid:
                err = "expected object schema with properties and required"
        except Exception as exc:
            err = str(exc)
    else:
        err = "missing"
    report["schemas"][name] = {"path": str(spath), "valid": valid, "error": err}
    if not valid:
        report["warnings"].append(f"schema_{name}_invalid: {err}")
    claude_perm = report["claude_default_permission_mode"]
    if claude_perm == "bypassPermissions":
        report["warnings"].append("High risk: bypassPermissions skips Claude permission checks; use only in trusted isolated environments.")
    if claude_perm in (None, "default", "manual", "plan", "acceptEdits"):
        report["warnings"].append(
            f"claude_default_permission_mode={claude_perm!r}; worker runs use `--permission-prompts none` "
            "(default/manual/plan fall back to `acceptEdits`), "
            "so `acceptEdits` auto-denies non-allowlisted Bash commands unless `--permission-mode auto`/`bypassPermissions` "
            "or `permissions.allow` is configured"
        )

    cstats = report["cache_stats"]
    if cstats["active_worktree_count"] > 0:
        report["warnings"].append(
            f"active_worktrees: {cstats['active_worktree_count']} uncleaned worktree(s); run `dispatch.py list --active-worktrees`"
        )
    if cstats["size_truncated"]:
        report["warnings"].append("cache_size_truncated: total_size_mb is a lower bound")
    if cstats["total_size_mb"] > 200:
        report["warnings"].append(
            f"cache_size_high: {cstats['total_size_mb']} MB; consider `dispatch.py prune`"
        )

    reporting.emit(report)


def _rollback_init(repo_root: Path, tdir: Path, phase: str, created_files: list[Path]) -> None:
    wt_path = tdir / "worktree"
    try:
        if phase == "adding":
            raise RuntimeError("git worktree add did not complete")
        if phase == "added":
            error = worktree.ignored_cleanup_error(wt_path)
            if error:
                raise RuntimeError(error)
            result = workspace.run_git(repo_root, ["worktree", "remove", str(wt_path)])
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "git worktree remove failed")
        for path in reversed(created_files):
            path.unlink(missing_ok=True)
            parent = path.parent
            while parent != tdir:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        tdir.rmdir()
    except BaseException as exc:
        with suppress(BaseException):
            print(f"Init rollback incomplete ({exc}); preserved {tdir}. Inspect manually: "
                  f"check git worktree list in {repo_root} and inspect {wt_path} before removing anything.",
                  file=sys.stderr)


def cmd_init(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    session_id = store.main_session_id(getattr(args, "session", None))
    use_worktree = bool(getattr(args, "worktree", False))
    git_isolated = bool(getattr(args, "git_isolated", False))
    if git_isolated and use_worktree:
        raise SystemExit("--git-isolated and --worktree are mutually exclusive.")
    cwd_arg = getattr(args, "cwd", None)
    if git_isolated and (cwd_arg is None or (isinstance(cwd_arg, str) and not cwd_arg.strip())):
        raise SystemExit("--git-isolated requires an explicit --cwd directory.")
    if cwd_arg is None or (isinstance(cwd_arg, str) and not cwd_arg.strip()):
        cwd_arg = os.getcwd()
    raw_cwd = Path(cwd_arg)
    git_isolated_info: Optional[Dict[str, Any]] = None
    if git_isolated:
        if not raw_cwd.is_dir():
            raise SystemExit(f"Working directory does not exist: {raw_cwd}")
        git_isolated_info = store.validate_git_isolated_root(raw_cwd)
        source_cwd = Path(git_isolated_info["root"])
    else:
        source_cwd = raw_cwd.resolve()
        if not source_cwd.is_dir():
            raise SystemExit(f"Working directory does not exist: {source_cwd}")

    scopes = store.parse_scope_arg(args.scope)
    workspace.validate_scope_patterns(scopes)

    in_git_source = False if git_isolated else workspace.is_git_repo(source_cwd)
    repo_root = (workspace.git_root(source_cwd) or source_cwd) if in_git_source else source_cwd
    base_ref_arg = getattr(args, "base_ref", "HEAD")
    if not use_worktree and base_ref_arg and base_ref_arg != "HEAD":
        raise SystemExit("--base-ref requires --worktree.")
    base_ref = store.validate_git_ref(base_ref_arg or "HEAD", "--base-ref") if use_worktree else "HEAD"
    if use_worktree:
        if not in_git_source:
            raise SystemExit(f"--worktree requires a git repository: {source_cwd}")
        rev_pre = workspace.run_git(repo_root, ["rev-parse", "--verify", base_ref + "^{commit}"])
        if rev_pre.returncode != 0:
            raise SystemExit(
                f"Cannot resolve base ref `{base_ref}` for --worktree: {rev_pre.stderr.strip()}"
            )

    spec_text = store.read_text_arg(args.spec, args.spec_file, "spec")
    if args.task_id is not None:
        task_id = store.validate_task_id(args.task_id.strip())
    else:
        task_id = store.generate_task_id(args.title)

    state_root = store.get_state_root()
    cache = state_root.resolve()
    if any(_paths_overlap(cache, root) for root in (source_cwd, repo_root)):
        raise SystemExit(f"State root must not overlap the workspace: {cache}")
    store.ensure_dir_private(state_root)
    tdir = store.task_dir_for(task_id)

    worktree_info: Optional[Dict[str, Any]] = None
    work_cwd = source_cwd

    with store.task_lock(task_id):
        if tdir.is_symlink():
            raise SystemExit(f"Refusing symlink state directory: {tdir}")
        if tdir.exists():
            raise SystemExit(f"Task ID already exists: {task_id}. Use a different --task-id.")

        lock_target = repo_root if in_git_source else source_cwd
        lock_ctx = (
            store.worktree_meta_lock(repo_root, wait_sec=10.0)
            if use_worktree
            else store.cwd_lock(lock_target)
        )
        with lock_ctx:
            conflict = None if use_worktree else store.workspace_conflict(lock_target, session_id)
            phase = "initial"
            created_files: list[Path] = []
            try:
                tdir.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise SystemExit(f"Task ID already exists: {task_id}. Use a different --task-id.") from exc
            try:
                if use_worktree:
                    base_commit = rev_pre.stdout.strip()
                    prefix = workspace.run_git(source_cwd, ["rev-parse", "--show-prefix"])
                    if prefix.returncode:
                        raise SystemExit(f"Cannot determine working subdirectory: {prefix.stderr.strip()}")
                    rel_sub = Path(prefix.stdout.removesuffix("\n"))
                    if rel_sub != Path("."):
                        sub_type = workspace.run_git(repo_root, ["cat-file", "-t", f"{base_commit}:{rel_sub}"])
                        if sub_type.returncode or sub_type.stdout.strip() != "tree":
                            raise SystemExit(f"Working subdirectory `{rel_sub}` missing or outside worktree at `{base_ref}`.")
                    wt_path = tdir / "worktree"
                    phase = "adding"
                    add_res = workspace.run_git(
                        repo_root,
                        ["worktree", "add", "--detach", str(wt_path), base_commit],
                    )
                    if add_res.returncode != 0:
                        raise SystemExit(
                            f"Failed to create git worktree at {wt_path}: {add_res.stderr.strip()}"
                        )
                    phase = "added"
                    worktree_info = {
                        "path": str(wt_path),
                        "base_ref": base_ref,
                        "base_commit": base_commit,
                        "repo_root": str(repo_root),
                        "applied": False,
                        "apply_state": "pending",
                        "cleaned": False,
                    }
                    wt_resolved = wt_path.resolve()
                    work_cwd = (wt_path / rel_sub).resolve()
                    inside = work_cwd.is_dir() and _contains_path(wt_resolved, work_cwd)
                    work_root = workspace.git_root(work_cwd) if inside else None
                    if work_root is None or store._directory_key(work_root) != store._directory_key(wt_resolved):
                        raise SystemExit(
                            f"Working subdirectory `{rel_sub}` missing or outside worktree `{wt_path}` at `{base_ref}`."
                        )

                spec_path = tdir / "spec.md"
                if os.path.lexists(spec_path):
                    raise SystemExit(f"Spec already exists: {spec_path}")
                created_files.append(spec_path)
                store.write_private_text(spec_path, spec_text)
                # The snapshot computes a lexical prefix against Git's spelling of the root.
                # Keep the stored cwd under the configured cache path for task ownership checks.
                snapshot_cwd = work_root / rel_sub if use_worktree else work_cwd
                baseline = workspace.observe_workspace(
                    snapshot_cwd, backup_root=tdir, created_files=created_files,
                    composite=False if git_isolated or use_worktree else None,
                )

                state = {
                    "state_version": store.COMPOSITE_VERSION if "subrepos" in baseline else store.STATE_VERSION,
                    "task_id": task_id,
                    "title": args.title,
                    "kind": args.kind,
                    "source_cwd": str(source_cwd),
                    "cwd": str(work_cwd),
                    "use_worktree": use_worktree,
                    "worktree": worktree_info,
                    "created_at": store.utc_now(),
                    "updated_at": store.utc_now(),
                    "default_worker": args.worker,
                    "default_reviewer": args.reviewer,
                    "scope": scopes,
                    "rounds": [],
                    "baseline": baseline,
                }
                if session_id:
                    state["main_session_id"] = session_id
                if conflict:
                    # Permit planning and board registration without granting write access.
                    state["workspace_pending"] = True
                if git_isolated_info is not None:
                    state["git_isolated"] = git_isolated_info
                state_path = tdir / "state.json"
                if os.path.lexists(state_path):
                    raise SystemExit(f"State already exists: {state_path}")
                created_files.append(state_path)
                store.save_state(state)
            except BaseException:
                _rollback_init(repo_root, tdir, phase, created_files)
                raise

    terminal.register(session_id)
    summary = {key: value for key, value in state.items() if key not in ("baseline", "rounds")}
    summary.update(task_dir=str(tdir), is_git=baseline["is_git"], base_head=baseline["head"],
                   pre_dirty_count=len(workspace.dirty_files(baseline)),
                   coverage=baseline["coverage"], warnings=baseline["warnings"])
    if conflict:
        summary["warnings"] = [*summary["warnings"], conflict]
    if not baseline["is_git"]:
        summary.update(baseline_file_count=len(baseline["files"]), non_git_truncated=baseline["coverage"] != "full")
    if "subrepos" in baseline:
        summary["subrepo_count"] = len(baseline["subrepos"])
    reporting.emit(summary)


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    val = (raw or "").strip()
    if not val:
        return None
    try:
        if val.endswith("Z"):
            val = val[:-1] + "+00:00"
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def cmd_prune(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    session_id = store.main_session_id(getattr(args, "session", None))
    state_root = store.get_state_root()
    older_than_days = int(args.older_than_days)
    if older_than_days < 0:
        raise SystemExit("--older-than-days must be non-negative")
    dry_run = bool(args.dry_run)
    all_sessions = bool(getattr(args, "all_sessions", False))
    include_unassigned = bool(getattr(args, "include_unassigned", False))
    if include_unassigned and not all_sessions:
        raise SystemExit("--include-unassigned requires --all-sessions")

    pruned: List[Dict[str, Any]] = []
    skipped_active: List[str] = []
    skipped_sessions: List[str] = []
    skipped_other: List[str] = []
    skipped_recent: List[str] = []
    skipped_locked: List[str] = []
    failed: List[Dict[str, Any]] = []
    freed_bytes = 0

    if state_root.is_dir():
        now = datetime.now(timezone.utc)
        for entry in sorted(state_root.iterdir(), key=lambda entry: entry.name):
            if not entry.is_dir() or entry.is_symlink() or entry.name.startswith("."):
                continue
            state_path = entry / "state.json"
            if not state_path.is_file():
                continue
            tid = entry.name
            try:
                store.validate_task_id(tid)
            except SystemExit:
                continue

            try:
                with store.task_lock(tid):
                    if entry.is_symlink() or state_path.is_symlink() or not state_path.is_file():
                        continue
                    try:
                        st = json.loads(state_path.read_text(encoding="utf-8"))
                        store.validate_state(st, tid)
                    except (OSError, ValueError, RecursionError):
                        continue
                    updated_dt = _parse_iso_utc(str(st.get("updated_at", "")))
                    if updated_dt is None or any(record["status"] == "running" for record in st["rounds"]):
                        continue
                    history, malformed = notes.history(st)
                    if malformed:
                        continue
                    for note in history:
                        updated_dt = max(updated_dt, _parse_iso_utc(note["created_at"]))
                    age_days = (now - updated_dt).total_seconds() / 86400.0
                    if age_days < older_than_days:
                        skipped_recent.append(tid)
                        continue

                    if _has_uncleaned_worktree(entry, st):
                        skipped_active.append(tid)
                        continue
                    requires_finish = bool(st.get("main_session_id")) or (all_sessions and not include_unassigned)
                    if requires_finish and not session_finished(st):
                        skipped_sessions.append(tid)
                        continue
                    if not all_sessions and st.get("main_session_id") != session_id:
                        skipped_other.append(tid)
                        continue

                    size_bytes, _, _ = _dir_size_bytes(entry)
                    if not dry_run:
                        shutil.rmtree(entry, ignore_errors=True)
                        if entry.exists():
                            failed.append({"task_id": tid, "error": "Failed to purge task directory"})
                            continue
                        store.unlink_task_lock(tid)
                    freed_bytes += size_bytes
                    pruned.append({"task_id": tid, "age_days": round(age_days, 2), "bytes": size_bytes})
            except store.LockContentionError:
                skipped_locked.append(tid)

    pruned_native_count = native.prune_records(older_than_days, session_id, all_sessions=all_sessions, dry_run=dry_run)
    reporting.emit({
        "dry_run": dry_run, "older_than_days": older_than_days,
        "pruned_native_count": pruned_native_count,
        "pruned": pruned, "pruned_count": len(pruned), "skipped_active_worktrees": skipped_active,
        "skipped_active_sessions": skipped_sessions,
        "skipped_other_sessions": skipped_other,
        "skipped_recent": skipped_recent, "skipped_locked": skipped_locked,
        "failed": failed, "freed_bytes": freed_bytes,
    })
    if failed:
        sys.exit(1)


def cmd_plan(args: argparse.Namespace) -> None:
    store.check_recursion_guard(args.allow_nested)
    session_id = store.main_session_id(args.session, required=True)
    steps = [
        {"title": title.strip(), "status": status}
        for status, titles in (("completed", args.done), ("in_progress", args.doing), ("pending", args.next))
        for title in titles
    ]
    if not steps or any(not step["title"] for step in steps):
        raise SystemExit("Supply non-empty steps with --done, --doing or --next.")
    with store.task_lock(args.task_id):
        task = store.load_state(args.task_id)
        store.require_task_owner(task, session_id)
        if session_finished(task):
            raise SystemExit("Cannot update the plan of a finished task.")
        if task.get("plan") != steps:
            task["plan"] = steps
            store.save_state(task)
    terminal.register(session_id)
    reporting.emit({"task_id": args.task_id, "main_session_id": session_id, "plan": steps})


def _has_stale_finish_blocker(task: dict) -> bool:
    if (task.get("worktree") or {}).get("apply_state") in ("applying", "uncertain"):
        return True
    return any((record.get("observation") or {}).get("unexpected_edits") for record in task["rounds"])


def _finish_task_locked(tid: str, task: dict, *, dry_run: bool) -> dict:
    already_finished = session_finished(task)
    worktree_active = _has_uncleaned_worktree(store.task_dir_for(tid), task)
    releases_workspace = (
        not already_finished and not task.get("use_worktree") and not task.get("workspace_pending")
    )
    workspace_path = str(store.workspace_lock_target(task, Path(task["cwd"]))) if releases_workspace else None
    if not already_finished and not dry_run:
        task["session_finished_round"] = len(task["rounds"])
        # Reopening a task must not revive a previous session's pending steps.
        task.pop("session_finished_plan", None)
        if "plan" in task:
            task["session_finished_plan"] = task.pop("plan")
        store.save_state(task, touch_updated_at=False)
    return {
        "task_id": tid,
        "already_finished": already_finished,
        "worktree_active": worktree_active,
        "releases_workspace": releases_workspace,
        "workspace": workspace_path,
    }


def _cmd_finish_stale(session_id: str, raw_days: Optional[int], dry_run: bool) -> None:
    older_than_days = 3 if raw_days is None else int(raw_days)
    if older_than_days < 0:
        raise SystemExit("--older-than-days must be non-negative")
    state_root = store.get_state_root()
    finished: List[Dict[str, Any]] = []
    skipped_running: List[str] = []
    skipped_active_worktrees: List[str] = []
    skipped_delivery_blockers: List[str] = []
    skipped_recent: List[str] = []
    skipped_locked: List[str] = []
    if state_root.is_dir():
        now = datetime.now(timezone.utc)
        for entry in sorted(state_root.iterdir(), key=lambda item: item.name):
            if not entry.is_dir() or entry.is_symlink() or entry.name.startswith("."):
                continue
            state_path = entry / "state.json"
            if not state_path.is_file():
                continue
            tid = entry.name
            try:
                store.validate_task_id(tid)
            except SystemExit:
                continue
            try:
                with store.task_lock(tid):
                    if entry.is_symlink() or state_path.is_symlink() or not state_path.is_file():
                        continue
                    try:
                        st = json.loads(state_path.read_text(encoding="utf-8"))
                        store.validate_state(st, tid)
                    except (OSError, ValueError, RecursionError):
                        continue
                    if st.get("main_session_id") != session_id or session_finished(st):
                        continue
                    if any(record["status"] == "running" for record in st["rounds"]):
                        skipped_running.append(tid)
                        continue
                    updated_dt = _parse_iso_utc(str(st.get("updated_at", "")))
                    if updated_dt is None:
                        skipped_recent.append(tid)
                        continue
                    age_days = (now - updated_dt).total_seconds() / 86400.0
                    if age_days < older_than_days:
                        skipped_recent.append(tid)
                        continue
                    if _has_uncleaned_worktree(entry, st):
                        skipped_active_worktrees.append(tid)
                        continue
                    if _has_stale_finish_blocker(st):
                        skipped_delivery_blockers.append(tid)
                        continue
                    info = _finish_task_locked(tid, st, dry_run=dry_run)
                    finished.append({
                        "task_id": tid,
                        "age_days": round(age_days, 2),
                        "releases_workspace": info["releases_workspace"],
                        "workspace": info["workspace"],
                    })
            except store.LockContentionError:
                skipped_locked.append(tid)
    reporting.emit({
        "main_session_id": session_id,
        "dry_run": dry_run,
        "older_than_days": older_than_days,
        "finished": finished,
        "finished_count": len(finished),
        "skipped_running": skipped_running,
        "skipped_active_worktrees": skipped_active_worktrees,
        "skipped_delivery_blockers": skipped_delivery_blockers,
        "skipped_recent": skipped_recent,
        "skipped_locked": skipped_locked,
    })


def cmd_session(args: argparse.Namespace) -> None:
    store.check_recursion_guard(args.allow_nested)
    session_id = store.main_session_id(args.session, required=True)
    if args.command == "attach":
        with store.task_lock(args.task_id):
            task = store.load_state(args.task_id)
            if any(record["status"] == "running" for record in task["rounds"]):
                raise SystemExit("Task has an unfinished running round. Inspect it before changing sessions.")
            owner = task.get("main_session_id")
            if owner != session_id or "session_finished_round" in task:
                task["main_session_id"] = session_id
                task.pop("session_finished_round", None)
                task.pop("session_finished_plan", None)
                if task.get("workspace_pending"):
                    store.save_state(task)
                else:
                    with store._workspace_write_guards(task, Path(task["cwd"])):
                        store.save_state(task)
        terminal.register(session_id)
        reporting.emit({"task_id": args.task_id, "main_session_id": session_id, "finished": False})
        return

    raw_ids = list(getattr(args, "task_ids", None) or [])
    stale = bool(getattr(args, "stale", False))
    raw_days = getattr(args, "older_than_days", None)
    dry_run = bool(getattr(args, "dry_run", False))
    if stale and raw_ids:
        raise SystemExit("Cannot combine task IDs with --stale.")
    if not stale and not raw_ids:
        raise SystemExit("Specify one or more task IDs or --stale.")
    if raw_days is not None and not stale:
        raise SystemExit("--older-than-days requires --stale.")
    if stale:
        _cmd_finish_stale(session_id, raw_days, dry_run)
        return

    task_ids = list(dict.fromkeys(raw_ids))
    if len(task_ids) == 1 and not dry_run:
        tid = task_ids[0]
        with store.task_lock(tid):
            task = store.load_state(tid)
            if any(record["status"] == "running" for record in task["rounds"]):
                raise SystemExit("Task has an unfinished running round. Inspect it before changing sessions.")
            store.require_task_owner(task, session_id)
            _finish_task_locked(tid, task, dry_run=False)
        reporting.emit({"task_id": tid, "main_session_id": session_id, "finished": True})
        return

    for tid in task_ids:
        store.validate_task_id(tid)
    finished: List[str] = []
    already_finished: List[str] = []
    released_workspaces: List[Dict[str, Any]] = []
    worktree_active: List[str] = []
    skipped_locked: List[str] = []
    failed: List[Dict[str, str]] = []
    for tid in task_ids:
        try:
            with store.task_lock(tid):
                task = store.load_state(tid)
                if any(record["status"] == "running" for record in task["rounds"]):
                    raise SystemExit("Task has an unfinished running round. Inspect it before changing sessions.")
                store.require_task_owner(task, session_id)
                info = _finish_task_locked(tid, task, dry_run=dry_run)
                if info["already_finished"]:
                    already_finished.append(tid)
                else:
                    finished.append(tid)
                    if info["releases_workspace"]:
                        released_workspaces.append({"task_id": tid, "workspace": info["workspace"]})
                if info["worktree_active"]:
                    worktree_active.append(tid)
        except store.LockContentionError:
            skipped_locked.append(tid)
        except SystemExit as exc:
            failed.append({"task_id": tid, "error": str(exc)})
    reporting.emit({
        "main_session_id": session_id,
        "dry_run": dry_run,
        "finished": finished,
        "finished_count": len(finished),
        "already_finished": already_finished,
        "released_workspaces": released_workspaces,
        "worktree_active": worktree_active,
        "skipped_locked": skipped_locked,
        "failed": failed,
    })
    if failed or skipped_locked:
        sys.exit(1)


def query_session(args: argparse.Namespace) -> Optional[str]:
    if getattr(args, "all", False):
        return None
    current = getattr(args, "current_session", False)
    session = getattr(args, "session", None)
    if current or session is not None or getattr(args, "command", None) == "board":
        return store.main_session_id(session, required=current)
    return None


def cmd_list(args: argparse.Namespace) -> None:
    items = []
    session_id = query_session(args)
    for entry, state, supported in saved_tasks(session_id, include_finished=getattr(args, "include_finished", False)):
        version = state.get("state_version", 1)
        tree = state.get("worktree")
        metadata = tree if isinstance(tree, dict) else {}
        active = bool(state.get("use_worktree") or tree) and metadata.get("cleaned") is not True
        if getattr(args, "active_worktrees", False) and not active:
            continue
        item = {
            "task_id": entry.name,
            "main_session_id": state.get("main_session_id"),
            "finished": session_finished(state) if supported else False,
            "state_version": version,
            "title": state.get("title", ""),
            "kind": state.get("kind", "general"),
            "cwd": state.get("source_cwd") or state.get("cwd", ""),
            "use_worktree": bool(state.get("use_worktree")),
            "worktree_active": active,
            "worktree_applied": bool(metadata.get("applied")),
            "apply_state": metadata.get("apply_state"),
            "worktree_path": tree.get("path") if isinstance(tree, dict) else tree,
            "updated_at": state.get("updated_at", ""),
        }
        if not supported:
            item.update(status=f"[legacy v{version} - unsupported]", task_dir=str(entry))
        else:
            summary = reporting._round_summary(state)
            item.update({key: value for key, value in summary.items() if key.endswith("_rounds")})
            item.update(latest_verdict=(summary["latest_review"] or {}).get("outcome"),
                        latest_verify_status=(summary["latest_verify"] or {}).get("outcome"))
        items.append(item)
    reporting.emit(sorted(items, key=lambda item: str(item["updated_at"]), reverse=True))
