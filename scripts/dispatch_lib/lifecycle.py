from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import agents, progress, rounds, state as store, workspace, worktree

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


def cmd_doctor(args: argparse.Namespace) -> None:
    state_root = store.get_state_root()
    cwd = Path(args.cwd).resolve() if getattr(args, "cwd", None) else None
    if cwd is not None and not cwd.is_dir():
        raise SystemExit(f"Working directory does not exist: {cwd}")
    report: Dict[str, Any] = {
        "python": sys.version.split()[0],
        "state_root": str(state_root),
        "tools": {},
        "schemas": {},
        "configured_models": {tool: agents.detect_configured_model(tool) for tool in agents.AGENT_NAMES},
        "claude_default_permission_mode": agents.detect_claude_default_permission_mode(cwd=cwd),
        "cache_stats": _collect_cache_stats(state_root),
        "warnings": [],
    }
    for tool in (*agents.AGENT_NAMES, "magpie", "git"):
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

    _emit(report)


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
    store.check_recursion_guard(args.allow_nested)
    session_id = store.main_session_id(getattr(args, "session", None))
    source_cwd = Path(args.cwd).resolve()
    if not source_cwd.is_dir():
        raise SystemExit(f"Working directory does not exist: {source_cwd}")

    scopes = store.parse_scope_arg(args.scope)
    workspace.validate_scope_patterns(scopes)

    in_git_source = workspace.is_git_repo(source_cwd)
    repo_root = (workspace.git_root(source_cwd) or source_cwd) if in_git_source else source_cwd
    if not args.worktree and args.base_ref and args.base_ref != "HEAD":
        raise SystemExit("--base-ref requires --worktree.")
    base_ref = store.validate_git_ref(args.base_ref or "HEAD", "--base-ref") if args.worktree else "HEAD"
    if args.worktree:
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
    if any(cache == root or cache in root.parents or root in cache.parents for root in (source_cwd, repo_root)):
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
            if args.worktree
            else store.cwd_lock(lock_target, shared=True)
        )
        with lock_ctx:
            phase = "initial"
            created_files: list[Path] = []
            try:
                tdir.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise SystemExit(f"Task ID already exists: {task_id}. Use a different --task-id.") from exc
            try:
                if args.worktree:
                    base_commit = rev_pre.stdout.strip()
                    rel_sub = source_cwd.relative_to(repo_root)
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
                    work_cwd = (wt_path / rel_sub).resolve() if str(rel_sub) != "." else wt_resolved
                    if ((work_cwd != wt_resolved and wt_resolved not in work_cwd.parents)
                            or not work_cwd.is_dir() or workspace.git_root(work_cwd) != wt_resolved):
                        raise SystemExit(
                            f"Working subdirectory `{rel_sub}` missing or outside worktree `{wt_path}` at `{base_ref}`."
                        )

                spec_path = tdir / "spec.md"
                if os.path.lexists(spec_path):
                    raise SystemExit(f"Spec already exists: {spec_path}")
                created_files.append(spec_path)
                store.write_private_text(spec_path, spec_text)
                baseline = workspace.observe_workspace(work_cwd, backup_root=tdir, created_files=created_files)

                state = {
                    "state_version": store.STATE_VERSION,
                    "task_id": task_id,
                    "title": args.title,
                    "kind": args.kind,
                    "source_cwd": str(source_cwd),
                    "cwd": str(work_cwd),
                    "use_worktree": bool(args.worktree),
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
                state_path = tdir / "state.json"
                if os.path.lexists(state_path):
                    raise SystemExit(f"State already exists: {state_path}")
                created_files.append(state_path)
                store.save_state(state)
            except BaseException:
                _rollback_init(repo_root, tdir, phase, created_files)
                raise

    summary = {key: value for key, value in state.items() if key not in ("baseline", "rounds")}
    summary.update(task_dir=str(tdir), is_git=baseline["is_git"], base_head=baseline["head"],
                   pre_dirty_count=len(baseline["files"]) if baseline["is_git"] else 0,
                   coverage=baseline["coverage"], warnings=baseline["warnings"])
    if not baseline["is_git"]:
        summary.update(baseline_file_count=len(baseline["files"]), non_git_truncated=baseline["coverage"] != "full")
    _emit(summary)


def _emit(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _observe(state: dict) -> tuple[dict, dict]:
    current = workspace.observe_workspace(store.ensure_cwd_exists(state))
    return current, workspace.compare_snapshots(state["baseline"], current, state["scope"])


def cmd_diff(args: argparse.Namespace) -> None:
    state = store.load_state(args.task_id)
    with store._workspace_read_guards(state, Path(state["cwd"])):
        current, delta = _observe(state)
        if args.stat:
            _emit(delta)
        else:
            sys.stdout.write(workspace.render_diff(state["baseline"], current, delta, store.task_dir_for(args.task_id)))


def _audit_incomplete(state: dict) -> bool:
    return any(record["status"] in ("running", "interrupted")
               or (record.get("observation") or {}).get("audit_complete") is not True
               for record in state["rounds"])


def _violations(state: dict, delta: dict) -> dict:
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


def cmd_apply(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    with store.task_lock(args.task_id):
        state = store.load_state(args.task_id)
        wt = state.get("worktree")
        if not state.get("use_worktree") or not wt:
            raise SystemExit(
                f"Task {args.task_id} was not created with --worktree; edits are already in place."
            )
        if wt.get("applied") or wt["apply_state"] == "applied":
            raise SystemExit(
                f"Task {args.task_id} worktree changes have already been applied to {wt.get('repo_root')}."
            )

        wt_path = Path(wt["path"])
        repo_root = Path(wt["repo_root"])
        result = dict(task_id=args.task_id, target_repo=str(repo_root), worktree=str(wt_path))
        with store.cwd_lock(repo_root, shared=False, wait_sec=3.0):
            try:
                _deliver(state, args, result)
            except worktree.PatchRejected as error:
                result.update(applied=False, reason=error.reason, **error.details,
                              message="Inspect target repo and worktree manually before proceeding.")
                _emit(result)
                sys.exit(1)
            _emit(result)


def _deliver(state: dict, args: argparse.Namespace, result: dict) -> None:
    tree = state["worktree"]
    root, repo = Path(tree["path"]), Path(tree["repo_root"])
    if tree["apply_state"] in ("applying", "uncertain"):
        raise worktree.PatchRejected("apply_state_blocked", apply_state=tree["apply_state"])
    if tree["cleaned"] or root.is_symlink() or root != store.task_dir_for(state["task_id"]) / "worktree":
        raise SystemExit(f"Worktree cleaned or path unsafe: {root}")
    if any(record["status"] == "running" for record in state["rounds"]):
        raise worktree.PatchRejected("running_round_active")
    if _audit_incomplete(state):
        raise worktree.PatchRejected("audit_incomplete")
    current, delta = _observe(state)
    violations = _violations(state, delta)
    if violations["verify_unexpected_code_edits"] or violations["reviewer_unexpected_code_edits"]:
        raise worktree.PatchRejected("readonly_unexpected_edits", **violations)

    base = tree["base_commit"]
    patch = worktree.build_worktree_patch(root, base, store.task_dir_for(state["task_id"]))
    paths = set(patch.paths)
    source_status = workspace.parse_git_status_porcelain(repo)
    overlap = paths.intersection(source_status)
    if overlap:
        raise worktree.PatchRejected("dirty_overlap", dirty_overlap=sorted(overlap))
    unreported = paths.difference(delta["changed_files"])
    missing = set(delta["changed_files"]) - paths
    if patch.data and missing:
        # Staged and unstaged edits can cancel out relative to the base commit.
        omitted = workspace.net_changed_paths(root, base, missing)
        if omitted:
            raise worktree.PatchRejected("patch_missing_paths", missing_patch_paths=omitted)
    if patch.data:
        delta["changed_files"] = sorted(paths)
        delta["out_of_scope_files"] = sorted(paths.intersection(delta["out_of_scope_files"]) | unreported)
    violations = _violations(state, delta)
    warnings = []
    for category in ("out_of_scope_files", "worker_out_of_scope_files"):
        if violations[category]:
            if not args.allow_out_of_scope:
                raise worktree.PatchRejected(category, unreported_patch_paths=sorted(unreported), **violations)
            warnings.append(f"{category}: {', '.join(violations[category])}")
    source = workspace.get_git_head(repo)
    if source != base:
        warnings.append(f"source_head_drifted: target HEAD {source} differs from {base}")
    if source_status:
        warnings.append(f"source_dirty: {len(source_status)} other changed path(s) in target repo")
    evidence = workspace.evidence_summary(state, current)
    for role, entry in evidence.items():
        outcome = (entry or {}).get("outcome" if role == "verify" else "verdict")
        if outcome != "PASS":
            warnings.append(f"{role}: {outcome or 'not run'}")
    warnings.extend(rounds.evidence_warnings(*rounds.current_checks(state["rounds"]), live=evidence))
    _read_review(rounds._latest(state, "review"), store.task_dir_for(state["task_id"]), warnings)
    result.update(changed_files=delta["changed_files"], base_commit=base, source_head=source,
                  head_drifted=source != base, warnings=warnings, evidence_summary=evidence)
    if not patch.data:
        if delta["changed_files"]:
            raise worktree.PatchRejected("patch_empty_despite_changes")
        result.update(applied=False, reason="no_changes")
        return

    warnings.extend(patch.warnings)
    # Preserve the reviewed bytes when Git would rewrite whitespace. Honor strict rejection modes.
    config = workspace.run_git(repo, ["config", "--get", "apply.whitespace"])
    if config.returncode not in (0, 1):
        raise worktree.PatchRejected("whitespace_config_failed", stderr=config.stderr.strip())
    whitespace = ["--whitespace=warn"] if config.stdout.strip().lower() in ("fix", "strip") else []

    def apply(*options):
        return workspace.run_git(repo, ["apply", *whitespace, *options, "-"], input_bytes=patch.data)

    result["patch_stat"] = apply("--stat").stdout.strip()
    check = apply("--check")
    if check.returncode:
        raise worktree.PatchRejected("patch_check_failed", stderr=check.stderr.strip())
    digest = hashlib.sha256(patch.data).hexdigest()
    if args.dry_run:
        result.update(dry_run=True, check_passed=True, patch_sha256=digest)
        return
    tree.update(apply_state="applying", apply_patch_sha256=digest, apply_paths=patch.paths,
                apply_repo_root=str(repo))
    store.save_state(state)
    applied = apply()
    if applied.returncode:
        tree["apply_state"] = "uncertain"
        store.save_state(state)
        raise worktree.PatchRejected("patch_apply_failed", apply_state="uncertain", stderr=applied.stderr.strip())
    tree.update(apply_state="applied", applied=True, applied_at=store.utc_now(), applied_patch_sha256=digest,
                applied_worktree_head=current["head"], applied_tree_fingerprint=patch.tree,
                applied_changed_files=delta["changed_files"], applied_out_of_scope_files=delta["out_of_scope_files"],
                applied_pre_dirty_touched=delta.get("pre_dirty_touched", []), applied_head_changed=delta["head_changed"])
    store.save_state(state)
    result.update(applied=True, applied_patch_sha256=digest)


def cmd_cleanup(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    with store.task_lock(args.task_id):
        state = store.load_state(args.task_id)
        tdir = store.task_dir_for(state["task_id"])
        wt = state.get("worktree") or {}
        repo_str = wt.get("repo_root")
        if state.get("use_worktree") and repo_str and Path(repo_str).is_dir():
            with store.worktree_meta_lock(Path(repo_str), wait_sec=10.0):
                res = worktree.remove_worktree_resources(state, force=args.force)
        else:
            res = worktree.remove_worktree_resources(state, force=args.force)
        if os.path.lexists(tdir / "worktree") and not res.get("error"):
            res["error"] = f"Refusing to purge task with remaining worktree: {tdir}"
        if res.get("error") or (res.get("had_worktree") and not res.get("worktree_removed")):
            _emit({"task_id": args.task_id, **res, "artifacts_purged": False,
                   "message": "Worktree cleanup failed; task artifacts preserved."})
            sys.exit(1)
        purged = False
        if args.purge and tdir.exists():
            shutil.rmtree(tdir, ignore_errors=True)
            purged = not tdir.exists()
    _emit({"task_id": args.task_id, **res, "artifacts_purged": purged})
    if args.purge and not purged:
        sys.exit(1)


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


def _session_finished(task: dict) -> bool:
    finished = task.get("session_finished_round")
    return type(finished) is int and finished == len(task["rounds"])


def cmd_prune(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    state_root = store.get_state_root()
    older_than_days = int(args.older_than_days)
    if older_than_days < 0:
        raise SystemExit("--older-than-days must be non-negative")
    dry_run = bool(args.dry_run)

    pruned: List[Dict[str, Any]] = []
    skipped_active: List[str] = []
    skipped_sessions: List[str] = []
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
                    age_days = (now - updated_dt).total_seconds() / 86400.0
                    if age_days < older_than_days:
                        skipped_recent.append(tid)
                        continue

                    if _has_uncleaned_worktree(entry, st):
                        skipped_active.append(tid)
                        continue
                    if st.get("main_session_id") and not _session_finished(st):
                        skipped_sessions.append(tid)
                        continue

                    size_bytes, _, _ = _dir_size_bytes(entry)
                    if not dry_run:
                        shutil.rmtree(entry, ignore_errors=True)
                        if entry.exists():
                            failed.append({"task_id": tid, "error": "Failed to purge task directory"})
                            continue
                    freed_bytes += size_bytes
                    pruned.append({"task_id": tid, "age_days": round(age_days, 2), "bytes": size_bytes})
            except store.LockContentionError:
                skipped_locked.append(tid)

    _emit({
        "dry_run": dry_run, "older_than_days": older_than_days,
        "pruned": pruned, "pruned_count": len(pruned), "skipped_active_worktrees": skipped_active,
        "skipped_active_sessions": skipped_sessions,
        "skipped_recent": skipped_recent, "skipped_locked": skipped_locked,
        "failed": failed, "freed_bytes": freed_bytes,
    })
    if failed:
        sys.exit(1)


def _round_summary(state: dict) -> dict:
    summary = {}
    for label, roles in (("worker", ("work", "rework")), ("verify", ("verify",)), ("review", ("review",))):
        records = [record for record in state["rounds"] if record["role"] in roles]
        summary[f"{label}_rounds"] = len(records)
        summary[f"latest_{label}"] = records[-1] if records else None
    return summary


def cmd_session(args: argparse.Namespace) -> None:
    store.check_recursion_guard(args.allow_nested)
    session_id = store.main_session_id(args.session, required=True)
    with store.task_lock(args.task_id):
        task = store.load_state(args.task_id)
        if any(record["status"] == "running" for record in task["rounds"]):
            raise SystemExit("Task has an unfinished running round. Inspect it before changing sessions.")
        owner = task.get("main_session_id")
        if args.command == "attach":
            if owner != session_id or "session_finished_round" in task:
                task["main_session_id"] = session_id
                task.pop("session_finished_round", None)
                store.save_state(task)
        elif owner != session_id:
            raise SystemExit("Task does not belong to this main session.")
        elif not _session_finished(task):
            task["session_finished_round"] = len(task["rounds"])
            store.save_state(task)
    _emit({"task_id": args.task_id, "main_session_id": session_id, "finished": args.command == "finish"})


def query_session(args: argparse.Namespace) -> Optional[str]:
    if getattr(args, "all", False):
        return None
    current = getattr(args, "current_session", False)
    session = getattr(args, "session", None)
    if current or session is not None or getattr(args, "command", None) == "board":
        return store.main_session_id(session, required=current)
    return None


def saved_tasks(session_id: Optional[str] = None, *, include_finished: bool = False) -> Iterator[tuple[Path, dict, bool]]:
    root = store.get_state_root()
    for entry in root.iterdir() if root.is_dir() else ():
        path = entry / "state.json"
        if entry.name.startswith(".") or entry.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                continue
            version = state.get("state_version", 1)
            supported = type(version) is int and version == store.STATE_VERSION
            if session_id and (not supported or state.get("main_session_id") != session_id):
                continue
            if supported:
                store.validate_state(state, entry.name)
                if session_id and not include_finished and _session_finished(state):
                    continue
        except (OSError, ValueError, RecursionError):
            continue
        yield entry, state, supported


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
            summary = _round_summary(state)
            item.update({key: value for key, value in summary.items() if key.endswith("_rounds")})
            item.update(latest_verdict=(summary["latest_review"] or {}).get("outcome"),
                        latest_verify_status=(summary["latest_verify"] or {}).get("outcome"))
        items.append(item)
    _emit(sorted(items, key=lambda item: str(item["updated_at"]), reverse=True))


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
        current, delta = _observe(state)
        observed_at = store.utc_now()
    else:
        delta = {
            "changed_files": [], "out_of_scope_files": [],
            "coverage": recorded.get("coverage", "unknown"), "hash_skipped": recorded.get("hash_skipped"),
            "warnings": ["Workspace missing; live delta unavailable."] if refresh else recorded.get("warnings", []),
        }
        if applied:
            for key in ("changed_files", "out_of_scope_files", "pre_dirty_touched", "head_changed"):
                if f"applied_{key}" in tree:
                    delta[key] = tree[f"applied_{key}"]
            observed_at = tree.get("applied_at") or observed_at
    return {
        **{key: value for key, value in state.items() if key not in ("rounds", "baseline")},
        **_round_summary(state),
        **_violations(state, delta),
        "last_observed_at": observed_at,
        "workspace_missing": missing,
        "current_changed_files": delta["changed_files"] if current is not None or applied else None,
        "audit_incomplete": _audit_incomplete(state),
        "evidence_summary": workspace.evidence_summary(state, current, refresh=refresh),
        "coverage": delta.get("coverage", "unknown"),
        "hash_skipped": delta.get("hash_skipped", False),
        "pre_dirty_touched": delta.get("pre_dirty_touched", []),
        "head_changed": bool(delta.get("head_changed")),
        "warnings": list(delta.get("warnings", [])),
        "task_dir": str(store.task_dir_for(state["task_id"])),
    }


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
    _emit(info)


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
        if artifact.is_symlink() or task_dir.resolve() not in artifact.resolve().parents:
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


def cmd_report(args: argparse.Namespace) -> None:
    state = store.load_state(args.task_id)
    refresh = getattr(args, "refresh", False)
    info = _inspect(state, refresh)
    tree = state.get("worktree")
    lines = [
        f"# Task Report: {state['title']} (`{state['task_id']}`)", "",
        f"- **Kind**: `{state['kind']}`",
        f"- **Source Repo**: `{state['source_cwd']}`",
        f"- **Execution Workspace**: `{state['cwd']}`",
        f"- **Scope**: `{', '.join(state['scope']) or '(unrestricted)'}`",
        f"- **last_observed_at**: {info['last_observed_at']}",
        f"- **Coverage**: {info['coverage']}",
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
    for key, label in (
        ("current_changed_files", "Changed files" if refresh and not info["workspace_missing"] else "Last recorded files"),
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
    lines.extend(["", f"Artifacts directory: `{info['task_dir']}`"])
    print("\n".join(lines))
