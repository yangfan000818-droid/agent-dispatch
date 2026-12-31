"""Collect reviewed drafts from separate private directories without overwriting files."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import unicodedata

from . import acceptance, parsing, reporting, rounds, state, workspace


def _overlap(a: Path, b: Path) -> bool:
    # resolve() can leave spelling aliases on case-insensitive volumes.
    return (a.samefile(b) or any(a.samefile(p) for p in b.parents)
            or any(b.samefile(p) for p in a.parents))


def _directory(stack: ExitStack, path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, fd)
    return fd


def _drafts(task: dict, root_fd: int) -> list[dict]:
    task_id = task["task_id"]
    scope = task["scope"]
    if not scope or len(set(scope)) != len(scope):
        raise SystemExit(f"{task_id}: provide a distinct filename for each draft in --scope")
    for name in scope:
        if (not name or name.startswith(".") or any(c in name for c in "/\\*?[")
                or not name.isprintable() or state.is_sensitive_filename(name)):
            raise SystemExit(f"{task_id}: --scope must list non-sensitive, literal filenames only")
    # Plain snapshots intentionally ignore some entries. Check the whole directory too.
    if set(os.listdir(root_fd)) != set(scope):
        raise SystemExit(f"{task_id}: draft directory does not exactly match --scope")
    for name in scope:
        info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SystemExit(f"{task_id}: expected a regular file with a single link: {name}")

    current, delta = reporting.observe(task)
    if (delta["coverage"] != "full" or delta["hash_skipped"] or set(delta["added_files"]) != set(scope)
            or reporting.incomplete_audit_rounds(task) or any(reporting.violations(task, delta).values())):
        raise SystemExit(f"{task_id}: incomplete audit, scope violation or unexpected edits")
    verify, review = rounds.current_checks(task["rounds"])
    gaps = rounds.evidence_warnings(verify, {})
    if gaps:
        raise SystemExit(f"{task_id}: " + ", ".join(gaps))
    live = workspace.evidence_summary(task, current)
    for role, record in (("review", review), ("verify", verify)):
        if role == "verify" and live[role] is None:
            continue
        if (record.get("status") != "completed" or record.get("outcome") != "PASS"
                or live[role]["freshness"] != "fresh"):
            raise SystemExit(f"{task_id}: a fresh passing {role} is required")
    directory = state.task_dir_for(task_id)
    payload = reporting._read_review(review, directory, [])
    if not payload or not review.get("review_sha256"):
        raise SystemExit(f"{task_id}: missing or invalid review artifact")
    warnings = parsing.check_review_consistency(payload)
    if any(w.startswith(("verdict_inconsistency:", "review_evidence_missing:")) for w in warnings):
        raise SystemExit(f"{task_id}: incomplete or inconsistent review evidence")
    decision = acceptance.summary(task, directory, current=current, refresh=True)
    if decision["unresolved"] != [] or (decision["latest"] and (
            decision["decision"] != "accepted" or decision["freshness"] != "fresh")):
        raise SystemExit(f"{task_id}: check unresolved items or refresh the final decision")
    return [{"task_id": task_id, "name": name, "sha256": current["files"][name]["sha256"]}
            for name in sorted(scope)]


def _read_verified(directory: int, draft: dict, expected=None) -> bytes:
    name = draft["name"]
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (expected and not os.path.samestat(info, expected))):
            raise OSError(f"Unsafe or replaced draft: {name}")
        data = source.read(workspace.MAX_HASH_FILE_BYTES + 1)
    if hashlib.sha256(data).hexdigest() != draft["sha256"]:
        raise OSError(f"Draft changed while collecting: {name}")
    return data


def _remove_owned(parent: int, name: str, info: os.stat_result) -> None:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    # An unlinked file's inode can be reused immediately by a symlink.
    if not os.path.samestat(info, current) or stat.S_IFMT(info.st_mode) != stat.S_IFMT(current.st_mode):
        raise OSError(f"Preserved replaced staging entry: {name}")
    remove = os.rmdir if stat.S_ISDIR(info.st_mode) else os.unlink
    remove(name, dir_fd=parent)


def _stage(stack: ExitStack, src: int, staging: int, draft: dict) -> os.stat_result:
    # Copy by value so rework cannot mutate a delivered file.
    data = _read_verified(src, draft)
    name = draft["name"]
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=staging)
    with os.fdopen(out, "wb") as stream:
        info = os.fstat(out)
        stack.callback(_remove_owned, staging, name, info)
        stream.write(data)
    return info


def _check_destination(target: Path, info: os.stat_result) -> None:
    # A Git repository can appear in an ancestor without replacing the directory.
    try:
        state.require_non_git_directory(target, "Destination")
    except SystemExit as exc:
        raise OSError(str(exc)) from exc
    if not os.path.samestat(info, target.lstat()):
        raise OSError("Destination changed while collecting")


def _collect(args: argparse.Namespace, stack: ExitStack, delivered: list[str]) -> dict:
    session = state.main_session_id(args.session)
    target = Path(args.dest)
    if target.is_symlink() or not target.is_dir():
        raise SystemExit("--dest must be an existing non-symlink directory")
    target = target.resolve()
    cache = state.get_state_root().resolve()
    if _overlap(target, cache):
        raise SystemExit("Destination must not overlap the dispatch state directory")
    if len(set(args.task_ids)) != len(args.task_ids):
        raise SystemExit("Duplicate task ID")

    drafts = []
    sources = {}
    roots = [target, cache]
    for task_id in sorted(args.task_ids):
        stack.enter_context(state.task_lock(task_id, shared=True))
        task = state.load_state(task_id)
        state.require_task_owner(task, session)
        if (task["kind"] != "docs" or not task.get("git_isolated")
                or task["git_isolated"].get("initially_empty") is not True or task["baseline"]["files"]
                or task["baseline"]["is_git"]):
            raise SystemExit(f"{task_id}: expected --kind docs --git-isolated with an empty baseline")
        root = state.ensure_cwd_exists(task)
        if any(_overlap(root, path) for path in roots):
            raise SystemExit(f"{task_id}: draft, destination and state directories must be disjoint")
        roots.append(root)
        stack.enter_context(state.cwd_lock(root, shared=True))
        src = _directory(stack, root)
        info = os.fstat(src)
        identity = task["git_isolated"]
        if (info.st_dev, info.st_ino) != (identity["dev"], identity["ino"]):
            raise SystemExit(f"{task_id}: draft directory changed")
        sources[task_id] = src
        drafts.extend(_drafts(task, src))

    stack.enter_context(state.cwd_lock(target))
    conflict = state.workspace_conflict(target, session)
    if conflict:
        raise SystemExit(conflict)
    dest = _directory(stack, target)
    state.require_non_git_directory(target, "Destination")
    info = os.fstat(dest)
    names = set()
    for item in drafts:
        name = item["name"]
        key = unicodedata.normalize("NFC", name).casefold()
        if key in names:
            raise SystemExit(f"Duplicate draft filename: {name}")
        names.add(key)
        try:
            os.stat(name, dir_fd=dest, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise SystemExit(f"Destination already exists: {name}")

    manifest = {"dest": str(target), "dev": info.st_dev, "ino": info.st_ino, "files": drafts}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    if not args.dry_run:
        if args.expect != digest:
            raise SystemExit("Manifest differs from preview. Inspect a new --dry-run before collecting.")
        tmp = f".dispatch-{secrets.token_hex(16)}"
        os.mkdir(tmp, mode=0o700, dir_fd=dest)
        staging = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dest)
        stack.callback(os.close, staging)
        stack.callback(_remove_owned, dest, tmp, os.fstat(staging))
        staged = [_stage(stack, sources[d["task_id"]], staging, d) for d in drafts]
        for draft, identity in zip(drafts, staged):
            name = draft["name"]
            _check_destination(target, info)
            _read_verified(staging, draft, identity)
            # An exclusive link prevents a racing creator from being overwritten.
            os.link(name, name, src_dir_fd=staging, dst_dir_fd=dest, follow_symlinks=False)
            delivered.append(name)
        _check_destination(target, info)
    return dict(manifest, manifest_sha256=digest, dry_run=args.dry_run, delivered=delivered)


def cmd_collect(args: argparse.Namespace) -> None:
    state.check_recursion_guard(args.allow_nested)
    delivered: list[str] = []
    try:
        with ExitStack() as stack:
            result = _collect(args, stack, delivered)
    except (OSError, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
        reporting.emit({"error": "Interrupted" if interrupted else str(exc), "delivered": delivered})
        raise SystemExit(130 if interrupted else 1) from exc
    reporting.emit(result)
