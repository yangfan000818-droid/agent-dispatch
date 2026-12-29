from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import time
from typing import Optional

from . import process, progress, reporting, rounds, state as store, workspace, worktree


def cmd_apply(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    dry_run = bool(getattr(args, "dry_run", False))
    session_id = store.main_session_id(getattr(args, "session", None))
    with store.task_lock(args.task_id):
        state = store.load_state(args.task_id)
        if not dry_run:
            store.require_task_owner(state, session_id)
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
        result = dict(task_id=args.task_id, main_session_id=state.get("main_session_id"),
                      target_repo=str(repo_root), worktree=str(wt_path))
        with store.cwd_lock(repo_root, shared=False, wait_sec=3.0):
            conflict = store.workspace_conflict(repo_root, state.get("main_session_id"))
            if conflict and not dry_run:
                raise SystemExit(conflict)
            if conflict:
                result["workspace_conflict"] = conflict
            try:
                _deliver(state, args, result)
            except worktree.PatchRejected as error:
                result.update(applied=False, reason=error.reason, **error.details,
                              message="Inspect target repo and worktree manually before proceeding.")
                reporting.emit(result)
                sys.exit(1)
            reporting.emit(result)


def _preview_digest(task_id: str, repo: Path, patch_digest: str, head: str, status: dict) -> Optional[str]:
    target = workspace.observe_workspace(repo)
    if not target["is_git"] or target["head"] != head or target["files"].keys() != status.keys():
        raise worktree.PatchRejected("target_changed_during_check")
    target_digest = worktree.observation_digest(target)
    if target_digest is None:
        return None
    preview = json.dumps([task_id, str(repo), patch_digest, target_digest]).encode("utf-8")
    return hashlib.sha256(preview).hexdigest()


def _deliver(state: dict, args: argparse.Namespace, result: dict) -> None:
    tree = state["worktree"]
    root, repo = Path(tree["path"]), Path(tree["repo_root"])
    if tree["apply_state"] in ("applying", "uncertain"):
        raise worktree.PatchRejected("apply_state_blocked", apply_state=tree["apply_state"])
    if (tree["cleaned"] or root.is_symlink()
            or not store.is_same_child_path(root, store.task_dir_for(state["task_id"]), "worktree")):
        raise SystemExit(f"Worktree cleaned or path unsafe: {root}")
    if any(record["status"] == "running" for record in state["rounds"]):
        raise worktree.PatchRejected("running_round_active")
    current, delta = reporting.observe(state)
    obs_digest = worktree.observation_digest(current)
    live_complete = delta["coverage"] == "full" and not delta["hash_skipped"] and obs_digest is not None
    allow_incomplete = bool(getattr(args, "allow_incomplete_audit", False))
    incomplete_rounds = reporting.incomplete_audit_rounds(state)
    override_warnings: list[str] = []
    applied_overrides: list[str] = []
    if incomplete_rounds or not live_complete:
        if not live_complete or not allow_incomplete:
            raise worktree.PatchRejected(
                "audit_incomplete",
                incomplete_audit_rounds=incomplete_rounds,
                live_observation_complete=live_complete,
            )
        override_warnings.append("override_incomplete_audit: " + ", ".join(f"R{n}" for n in incomplete_rounds))
        applied_overrides.append("incomplete_audit")
    violations = reporting.violations(state, delta)
    if violations["verify_unexpected_code_edits"] or violations["reviewer_unexpected_code_edits"]:
        if not getattr(args, "allow_readonly_edits", False):
            raise worktree.PatchRejected("readonly_unexpected_edits", **violations)
        edited = sorted(set(violations["verify_unexpected_code_edits"] + violations["reviewer_unexpected_code_edits"]))
        override_warnings.append("override_readonly_edits: " + ", ".join(edited))
        applied_overrides.append("readonly_edits")

    base = tree["base_commit"]
    patch = worktree.build_worktree_patch(root, base, store.task_dir_for(state["task_id"]))
    paths = set(patch.paths)
    source_status = workspace.parse_git_status_porcelain(repo)
    overlap = paths.intersection(source_status)
    if overlap:
        raise worktree.PatchRejected("dirty_overlap", dirty_overlap=sorted(overlap))
    unreported = paths.difference(delta["changed_files"])
    if unreported:
        if allow_incomplete:
            raise worktree.PatchRejected(
                "audit_incomplete",
                incomplete_audit_rounds=incomplete_rounds,
                live_observation_complete=False,
                unreported_patch_paths=sorted(unreported),
            )
        if args.allow_out_of_scope:
            raise worktree.PatchRejected(
                "unobserved_patch_paths",
                unreported_patch_paths=sorted(unreported),
                live_observation_complete=False,
            )
    if allow_incomplete:
        recheck = workspace.observe_workspace(root)
        if recheck["head"] != current["head"] or worktree.observation_digest(recheck) != obs_digest:
            raise worktree.PatchRejected(
                "audit_incomplete",
                incomplete_audit_rounds=incomplete_rounds,
                live_observation_complete=False,
            )
    missing = set(delta["changed_files"]) - paths
    if patch.data and missing:
        # Staged and unstaged edits can cancel out relative to the base commit.
        omitted = workspace.net_changed_paths(root, base, missing)
        if omitted:
            raise worktree.PatchRejected("patch_missing_paths", missing_patch_paths=omitted)
    if patch.data:
        delta["changed_files"] = sorted(paths)
        delta["out_of_scope_files"] = sorted(paths.intersection(delta["out_of_scope_files"]) | unreported)
    violations = reporting.violations(state, delta)
    warnings = list(override_warnings)
    overrode_scope = False
    for category in ("out_of_scope_files", "worker_out_of_scope_files"):
        if violations[category]:
            if not args.allow_out_of_scope:
                raise worktree.PatchRejected(category, unreported_patch_paths=sorted(unreported), **violations)
            warnings.append(f"{category}: {', '.join(violations[category])}")
            overrode_scope = True
    if overrode_scope:
        applied_overrides.append("out_of_scope")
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
    reporting._read_review(rounds._latest(state, "review"), store.task_dir_for(state["task_id"]), warnings)
    result.update(changed_files=delta["changed_files"], base_commit=base, source_head=source,
                  head_drifted=source != base, warnings=warnings, evidence_summary=evidence)
    if applied_overrides:
        result["applied_overrides"] = applied_overrides
    expected = getattr(args, "expect", None)
    if not patch.data:
        if delta["changed_files"]:
            raise worktree.PatchRejected("patch_empty_despite_changes")
        if expected is not None:
            raise worktree.PatchRejected("preview_mismatch")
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
    recheck = workspace.observe_workspace(root)
    if recheck["head"] != current["head"] or worktree.observation_digest(recheck) != obs_digest:
        raise worktree.PatchRejected("worktree_changed_during_apply", live_observation_complete=False)
    digest = hashlib.sha256(patch.data).hexdigest()
    if args.dry_run or expected is not None:
        preview = _preview_digest(state["task_id"], repo, digest, source, source_status)
        if expected is not None and expected != preview:
            raise worktree.PatchRejected("preview_mismatch")
        if preview is None:
            warnings.append("Incomplete target snapshot; cannot confirm a preview with --expect.")
        else:
            result["preview_sha256"] = preview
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
    if patch.index_tree:
        tree["applied_index_tree"] = patch.index_tree
    if obs_digest is not None:
        tree["applied_observation_sha256"] = obs_digest
    if applied_overrides:
        tree["applied_overrides"] = applied_overrides
    store.save_state(state)
    result.update(applied=True, applied_patch_sha256=digest)


def _cleanup_applied(session_id: Optional[str], *, all_sessions: bool, dry_run: bool) -> None:
    safe: list[dict] = []
    legacy: list[dict] = []
    manual: list[dict] = []
    skipped_active: list[str] = []
    skipped_locked: list[str] = []
    cleaned: list[dict] = []
    failed: list[dict] = []

    def eligible(tdir: Path, st: dict) -> bool:
        # saved_tasks(None) also returns tasks belonging to other sessions.
        if not all_sessions and st.get("main_session_id") != session_id:
            return False
        tree = st.get("worktree") or {}
        return (st.get("use_worktree") and tree.get("cleaned") is not True
                and (tree.get("applied") is True or tree.get("apply_state") == "applied")
                and os.path.lexists(tdir / "worktree"))

    def active(st: dict) -> bool:
        return not store.session_finished(st) or any(r["status"] == "running" for r in st["rounds"])

    def visit(tdir: Path, *, remove: bool) -> None:
        tid = tdir.name
        try:
            with store.task_lock(tid), ExitStack() as stack:
                st = store.load_state(tid)
                if not eligible(tdir, st):
                    return
                if active(st):
                    skipped_active.append(tid)
                    return
                tree = st["worktree"]
                repo = Path(tree["repo_root"])
                if repo.is_dir():
                    stack.enter_context(store.worktree_meta_lock(repo, wait_sec=0.0))
                item = dict(task_id=tid, main_session_id=st.get("main_session_id"), repo_root=str(repo))
                # Recheck registration and all safety guards under the removal locks too.
                res = worktree.remove_worktree_resources(st, force=False, dry_run=True)
                if res.get("cleanable") is not True:
                    reason = res.get("reason") or res.get("error") or "Cleanup refused"
                    item.update(reason=reason, dirty_files=res.get("dirty_files", []))
                    if "missing saved delivery fingerprints" in reason:
                        try:
                            fingerprint = worktree.readonly_tree_fingerprint(Path(tree["path"]), tdir, stage_all=True)
                            matches = fingerprint == tree.get("applied_tree_fingerprint")
                        except (Exception, SystemExit):
                            matches = None
                        item.update(tree_fingerprint_matches=matches, dirty_file_count=res.get("dirty_file_count", 0),
                                    suggested_cmd=f"dispatch cleanup {tid} --dry-run")
                        legacy.append(item)
                    else:
                        item["ignored_files"] = res.get("ignored_files", [])
                        manual.append(item)
                    return
                if not remove:
                    safe.append(item)
                    return
                res = worktree.remove_worktree_resources(st, force=False, dry_run=False)
                if res.get("error") or not res.get("worktree_removed") or os.path.lexists(tdir / "worktree"):
                    failed.append(dict(item, error=res.get("error") or "Worktree was not removed"))
                else:
                    cleaned.append(item)
        except store.LockContentionError:
            skipped_locked.append(tid)
        except (OSError, ValueError, RuntimeError, SystemExit) as exc:
            if dry_run:
                manual.append(dict(task_id=tid, reason=str(exc), dirty_files=[], ignored_files=[]))
            else:
                failed.append(dict(task_id=tid, error=str(exc)))

    for tdir, st, supported in store.saved_tasks(None if all_sessions else session_id, include_finished=True):
        if not supported or not eligible(tdir, st):
            continue
        if active(st):
            skipped_active.append(tdir.name)
            continue
        visit(tdir, remove=False)

    report = dict(mode="batch_applied", dry_run=dry_run, all_sessions=all_sessions,
                  skipped_active_sessions=skipped_active, skipped_locked=skipped_locked)
    if dry_run:
        report.update(safe_cleanable=safe, safe_cleanable_count=len(safe),
                      legacy_applied=legacy, legacy_applied_count=len(legacy),
                      needs_manual_review=manual, needs_manual_review_count=len(manual))
    else:
        for item in safe:
            visit(store.task_dir_for(item["task_id"]), remove=True)
        report.update(cleaned=cleaned, cleaned_count=len(cleaned),
                      skipped_legacy_applied=[item["task_id"] for item in legacy],
                      skipped_manual_review=[item["task_id"] for item in manual], failed=failed)
    reporting.emit(report)
    if failed:
        sys.exit(1)


def cmd_cleanup(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    dry_run = bool(getattr(args, "dry_run", False))
    force = bool(getattr(args, "force", False))
    purge = bool(getattr(args, "purge", False))
    applied = bool(getattr(args, "applied", False))
    all_sessions = bool(getattr(args, "all_sessions", False))
    if all_sessions and not applied:
        raise SystemExit("--all-sessions requires --applied")
    if (getattr(args, "task_id", None) is not None) == applied:
        raise SystemExit("cleanup requires exactly one of task_id or --applied")
    if applied and (force or purge):
        raise SystemExit("Refusing cleanup: --applied cannot be combined with --force or --purge")
    if dry_run and (force or purge):
        raise SystemExit("Refusing cleanup: --dry-run cannot be combined with --force or --purge")
    session_id = store.main_session_id(getattr(args, "session", None))
    if applied:
        _cleanup_applied(session_id, all_sessions=all_sessions, dry_run=dry_run)
        return
    try:
        with store.task_lock(args.task_id):
            state = store.load_state(args.task_id)
            if not dry_run:
                store.require_task_owner(state, session_id)
            tdir = store.task_dir_for(state["task_id"])
            wt = state.get("worktree") or {}
            repo_str = wt.get("repo_root")
            with ExitStack() as stack:
                if state.get("use_worktree") and repo_str and Path(repo_str).is_dir():
                    stack.enter_context(store.worktree_meta_lock(Path(repo_str), wait_sec=10.0))
                res = worktree.remove_worktree_resources(state, force=force, dry_run=dry_run)
            if dry_run:
                res["main_session_id"] = state.get("main_session_id")
            if os.path.lexists(tdir / "worktree") and not res.get("error"):
                if not (dry_run and res.get("status") == "cleanable"):
                    res["error"] = f"Refusing to purge task with remaining worktree: {tdir}"
                    if dry_run:
                        res.update(status="refused", cleanable=False, reason=res["error"])
            if (res.get("error")
                    or (not dry_run and res.get("had_worktree") and not res.get("worktree_removed"))):
                failure = {"task_id": args.task_id, **res, "artifacts_purged": False}
                if not dry_run:
                    failure["message"] = "Worktree cleanup failed; task artifacts preserved."
                reporting.emit(failure)
                sys.exit(1)
            purged = False
            if not dry_run and purge and tdir.exists():
                shutil.rmtree(tdir, ignore_errors=True)
                purged = not tdir.exists()
                if purged:
                    store.unlink_task_lock(args.task_id)
        reporting.emit({"task_id": args.task_id, **res, "artifacts_purged": purged})
        if not dry_run and purge and not purged:
            sys.exit(1)
    except store.LockContentionError as exc:
        if not dry_run:
            raise
        reporting.emit({
            "task_id": args.task_id,
            "dry_run": True,
            "status": "locked",
            "cleanable": False,
            "would_remove_worktree": False,
            "worktree_removed": False,
            "artifacts_purged": False,
            "reason": str(exc),
            "error": str(exc),
        })
        sys.exit(1)


def _pgid_status(pgid: int) -> str:
    try:
        os.killpg(pgid, 0)
        return "alive"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "permission_denied"


def _terminate_pgid(pgid: int, expected_lstart: str) -> tuple[bool, str]:
    if type(pgid) is not int or pgid <= 1 or pgid > process.MAX_PID or pgid == os.getpgrp() or pgid == os.getpid():
        return False, "child_group_invalid"
    if _pgid_status(pgid) == "gone":
        return True, ""
    if not expected_lstart or process.pgid_lstart(pgid) != expected_lstart:
        return False, "child_identity_mismatch"
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True, ""
    except PermissionError:
        return False, "child_group_permission_denied"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if _pgid_status(pgid) == "gone":
            return True, ""
        time.sleep(0.05)
    if process.pgid_lstart(pgid) != expected_lstart:
        return False, "child_identity_mismatch"
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True, ""
    except PermissionError:
        return False, "child_group_permission_denied"
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if _pgid_status(pgid) == "gone":
            return True, ""
        time.sleep(0.05)
    if _pgid_status(pgid) == "gone":
        return True, ""
    return False, "child_group_terminate_failed"


def cmd_reconcile(args: argparse.Namespace) -> None:
    store.check_recursion_guard(getattr(args, "allow_nested", False))
    terminate_child = bool(getattr(args, "terminate_child", False))
    confirm_stopped = bool(getattr(args, "confirm_stopped", False))
    session_id = store.main_session_id(getattr(args, "session", None))
    with store.task_lock(args.task_id):
        task = store.load_state(args.task_id)
        store.require_task_owner(task, session_id)
        running = [record for record in task["rounds"] if record["status"] == "running"]
        if not running:
            reporting.emit({"task_id": args.task_id, "reconciled": False, "reason": "no_running_round"})
            sys.exit(1)
        raw_runtime = progress.read_raw(task["task_id"])
        matched_record = None
        matched_runtime = None
        if raw_runtime is not None:
            for record in reversed(running):
                try:
                    if progress._valid(raw_runtime, record):
                        matched_record = record
                        matched_runtime = raw_runtime
                        break
                except (KeyError, TypeError, ValueError):
                    continue
        seq_matches = (
            len(running) == 1
            and matched_record is running[0]
            and type(matched_record.get("child_seq")) is int
            and matched_record["child_seq"] >= 1
            and matched_runtime is not None
            and matched_runtime.get("child_seq") == matched_record["child_seq"]
        )
        child_pgid = matched_runtime.get("child_pgid") if matched_runtime else None
        saved_lstart = matched_runtime.get("child_lstart") if matched_runtime else None
        terminated_pgid = None
        if child_pgid is not None:
            if (type(child_pgid) is not int or child_pgid <= 1 or child_pgid > process.MAX_PID
                    or child_pgid == os.getpgrp() or child_pgid == os.getpid()):
                reporting.emit({
                    "task_id": args.task_id,
                    "reconciled": False,
                    "reason": "child_group_invalid",
                    "child_pgid": child_pgid,
                })
                sys.exit(1)
            pgid_state = _pgid_status(child_pgid)
            if pgid_state == "permission_denied":
                reporting.emit({
                    "task_id": args.task_id,
                    "reconciled": False,
                    "reason": "child_group_permission_denied",
                    "child_pgid": child_pgid,
                })
                sys.exit(1)
            if pgid_state == "alive":
                if not terminate_child:
                    reporting.emit({
                        "task_id": args.task_id,
                        "reconciled": False,
                        "reason": "child_group_still_alive",
                        "child_pgid": child_pgid,
                        "runner_pid": matched_runtime.get("pid") if matched_runtime else None,
                        "message": "Inspect process group before passing --terminate-child.",
                    })
                    sys.exit(1)
                if not seq_matches:
                    reporting.emit({
                        "task_id": args.task_id,
                        "reconciled": False,
                        "reason": "child_seq_mismatch",
                        "child_pgid": child_pgid,
                    })
                    sys.exit(1)
                if not saved_lstart:
                    reporting.emit({
                        "task_id": args.task_id,
                        "reconciled": False,
                        "reason": "child_identity_mismatch",
                        "child_pgid": child_pgid,
                        "message": "No saved child start time; stop manually then re-run with --confirm-stopped.",
                    })
                    sys.exit(1)
                ok, err_reason = _terminate_pgid(child_pgid, saved_lstart)
                if not ok:
                    reporting.emit({
                        "task_id": args.task_id,
                        "reconciled": False,
                        "reason": err_reason,
                        "child_pgid": child_pgid,
                    })
                    sys.exit(1)
                terminated_pgid = child_pgid
        auto_verified = seq_matches and child_pgid is not None
        if not auto_verified and not confirm_stopped:
            reporting.emit({
                "task_id": args.task_id,
                "reconciled": False,
                "reason": "child_status_unknown",
                "running_rounds": [record["round"] for record in running],
                "message": "Cannot automatically prove all running children stopped; verify manually then re-run with --confirm-stopped.",
            })
            sys.exit(1)

        tdir = store.task_dir_for(task["task_id"])
        cwd_path = Path(task["cwd"])
        reconciled_rounds = []
        now = store.utc_now()
        with ExitStack() as stack:
            has_workspace = cwd_path.is_dir()
            if has_workspace:
                stack.enter_context(store._workspace_write_guards(task, cwd_path, recovery=True))
            for record in running:
                observation = record.setdefault("observation", {})
                warnings = record.setdefault("warnings", [])
                if has_workspace:
                    try:
                        checked_cwd = store.ensure_cwd_exists(task)
                        after = workspace.observe_workspace(checked_cwd)
                        post_path = tdir / f"{record['role']}-r{record['round']}-post.json"
                        store.write_private_text(post_path, json.dumps(after, ensure_ascii=False) + "\n")
                        observation["post_snapshot"] = str(post_path)
                        if after["is_git"]:
                            record["head"] = after["head"]
                        else:
                            files_bytes = json.dumps(after["files"], sort_keys=True).encode()
                            record["head"] = hashlib.sha256(files_bytes).hexdigest()
                        before = workspace.read_snapshot(observation.get("pre_snapshot"))
                        if before is not None:
                            delta = workspace.compare_snapshots(before, after, task["scope"])
                            touched = delta["changed_files"]
                            outside = delta["out_of_scope_files"]
                            readonly = bool((record.get("policy") or {}).get("readonly"))
                            unexpected = touched if readonly else []
                            warnings.extend(delta["warnings"])
                            if delta["head_changed"]:
                                warnings.append("git HEAD changed during round")
                            if outside:
                                warnings.append("out_of_scope_files: " + ", ".join(outside))
                            if unexpected:
                                warnings.append("unexpected_edits: " + ", ".join(unexpected))
                            observation.update(
                                coverage=delta["coverage"],
                                hash_skipped=delta["hash_skipped"],
                                touched_files=touched,
                                out_of_scope_files=outside,
                                unexpected_edits=unexpected,
                            )
                        else:
                            warnings.append("reconcile_post_snapshot_unavailable: pre_snapshot missing or invalid")
                    except (Exception, SystemExit) as exc:
                        warnings.append(
                            "reconcile_post_snapshot_unavailable: " + store.redact_secrets(str(exc))[:500]
                        )
                else:
                    warnings.append("reconcile_post_snapshot_unavailable: workspace directory missing")
                observation["audit_complete"] = False
                record["status"] = "interrupted"
                record["outcome"] = "ERROR"
                record["error_kind"] = "reconciled"
                record["finished_at"] = now
                warnings.append("reconciled_running_round: marked interrupted after confirming runner stopped")
                reconciled_rounds.append(record["round"])
        store.save_state(task)
        if task["rounds"]:
            progress.write(task["rounds"][-1], "finished", process.heartbeat_interval())
    reporting.emit({
        "task_id": args.task_id,
        "reconciled": True,
        "reconciled_rounds": reconciled_rounds,
        "terminated_child_pgid": terminated_pgid,
    })
