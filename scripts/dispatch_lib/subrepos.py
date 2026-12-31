"""Capture direct repositories and the submodules named by their indexes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import stat
from typing import Optional

from . import state, workspace


MAX_REPOS = 32
_GIT_FLAGS = ['-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']


class _CaptureError(Exception):
    """Safe, path-independent diagnostic for one repository."""


def _marker_line(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _CaptureError('invalid gitdir')
        data = stream.read(4097)
    text = os.fsdecode(data).rstrip('\r\n')
    if not text or len(data) > 4096 or any(c in text for c in '\r\n\0'):
        raise _CaptureError('invalid gitdir')
    return text


def _pointer_target(directory: Path, raw: str) -> Path:
    # Resolve '..' only after checking each component. A link followed by '..'
    # must not be normalized into an apparently safe modules directory.
    path = directory
    for part in Path(raw).parts:
        if part == '..':
            path = path.parent
            continue
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            raise _CaptureError('missing gitdir') from None
        if stat.S_ISLNK(mode):
            raise _CaptureError('symlink not allowed')
    return path


def _gitdir(worktree: Path, parent: Optional[Path]) -> Path:
    marker = worktree / '.git'
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        raise _CaptureError('missing .git marker') from None
    if stat.S_ISLNK(mode):
        raise _CaptureError('symlink not allowed')
    if stat.S_ISDIR(mode):
        target = marker
    elif stat.S_ISREG(mode):
        line = _marker_line(marker)
        if not line.startswith('gitdir: ') or not line[8:]:
            raise _CaptureError('invalid .git pointer')
        target = _pointer_target(worktree, line[8:])
    else:
        raise _CaptureError('invalid .git marker')
    if not target.is_dir() or not (target / 'HEAD').is_file() or (target / 'HEAD').is_symlink():
        raise _CaptureError('invalid gitdir')
    if target == marker or (parent is not None and parent / 'modules' in target.parents):
        # An ordinary checkout must not redirect its common object store.
        if os.path.lexists(target / 'commondir'):
            raise _CaptureError('unsafe .git pointer')
        common = target
    else:
        # A linked worktree has reciprocal pointers and lives in common/worktrees.
        if target.parent.name != 'worktrees':
            raise _CaptureError('unsafe .git pointer')
        try:
            common = _pointer_target(target, _marker_line(target / 'commondir'))
            back = _pointer_target(target, _marker_line(target / 'gitdir'))
        except (OSError, _CaptureError):
            raise _CaptureError('invalid gitdir') from None
        if common / 'worktrees' != target.parent or back != marker:
            raise _CaptureError('invalid gitdir')
    for name in ('objects', 'refs'):
        if (common / name).is_symlink() or not (common / name).is_dir():
            raise _CaptureError('invalid gitdir')
    return target


def _verify_git(worktree: Path, gitdir: Path) -> None:
    args = ['rev-parse', '--is-inside-work-tree', '--show-toplevel', '--absolute-git-dir']
    result = workspace.run_git(worktree, _GIT_FLAGS + args)
    lines = result.stdout.splitlines()
    if (result.returncode or len(lines) != 3 or lines[0] != 'true'
            or state.canonical_path(Path(lines[1])) != worktree
            or state.canonical_path(Path(lines[2])) != gitdir):
        raise _CaptureError('worktree or gitdir mismatch')


def _gitlinks(root: Path, prefix: str) -> tuple[dict[str, str], set[str], list[str]]:
    result = workspace.run_git(root, [*_GIT_FLAGS, 'ls-files', '--stage', '-z'])
    if result.returncode or (result.stdout and not result.stdout.endswith('\0')):
        raise _CaptureError('git discovery failed')
    links = {}
    unmerged = set()
    errors = []
    for record in result.stdout.split('\0'):
        if not record.startswith('160000 '):
            continue
        meta, _, path = record.partition('\t')
        if not re.fullmatch(r'160000 ([0-9a-f]{40}|[0-9a-f]{64}) [0-3]', meta):
            raise _CaptureError('invalid index output')
        if any(part.casefold() in ('', '.', '..', '.git') for part in path.split('/')):
            errors.append(f'{prefix}: invalid gitlink path')
        elif not meta.endswith(' 0'):
            unmerged.add(path)
            errors.append(f'{prefix}/{path}: unmerged gitlink')
        elif len(links) >= MAX_REPOS:
            errors.append(f'{prefix}: gitlink limit exceeded ({MAX_REPOS})')
            break
        else:
            links[path] = meta.split()[1]
    return links, unmerged, errors


def _read_repo(directory: Path, rel: str, gitdir: Path, parent: Optional[Path]) -> tuple[dict, list[str]]:
    identity = state._directory_key(directory)
    git_key = state._directory_key(gitdir)
    _verify_git(directory, gitdir)
    links, unmerged, issues = _gitlinks(directory, rel)
    snapshot = workspace.WorkspaceSnapshot(
        is_git=True, root=str(directory), cwd_prefix='', head=None, files={}, coverage='full',
        hash_skipped=False, warnings=[], git_identity=f'{identity}:{git_key}', gitlinks=links,
    )
    try:
        workspace._observe_git(snapshot, directory, gitlinks=links.keys() | unmerged)
    except SystemExit:
        raise _CaptureError('git status failed') from None
    if (identity != state._directory_key(directory) or git_key != state._directory_key(gitdir)
            or _gitdir(directory, parent) != gitdir):
        raise _CaptureError('repository changed during scan')
    return snapshot, issues


def _checkout(root: Path, rel: str, parent: Optional[Path], seen: set[str]) -> Path:
    directory = root / rel
    if workspace.has_symlink_parent(root, rel) or directory.is_symlink():
        raise _CaptureError('symlink not allowed')
    if not directory.exists():
        raise _CaptureError('missing worktree')
    if not directory.is_dir():
        raise _CaptureError('not a directory')
    gitdir = _gitdir(directory, parent)
    key = state._directory_key(gitdir)
    if key in seen:
        raise _CaptureError('cycle detected')
    seen.add(key)
    return gitdir


def _backup(snapshot: dict, root: Path, rel: str, created_files: Optional[list[Path]], remaining: int) -> int:
    if root.is_symlink() or workspace.has_symlink_parent(root, f'baseline_files/{rel}'):
        raise _CaptureError('backup failed')
    directory = root / 'baseline_files' / rel
    try:
        return workspace._backup_git(snapshot, directory, created_files if created_files is not None else [], remaining)
    except (OSError, SystemExit):
        raise _CaptureError('backup failed') from None


def capture(root: Path, candidates: list[str], backup_root: Optional[Path],
            created_files: Optional[list[Path]]) -> tuple[dict[str, dict], list[str]]:
    """Read independent checkouts concurrently, then back up dirty files in a stable order."""
    if not root.is_absolute():
        return {}, ['root must be absolute']
    if root.is_symlink() or not root.is_dir():
        return {}, ['root is not a directory']
    root = state.canonical_path(root)
    repos = {}
    errors = []
    seen_gitdirs = set()
    remaining = workspace.MAX_TOTAL_BACKUP_BYTES
    pending = []
    for name in sorted(set(candidates)):
        if name.casefold() in ('', '.', '..', '.git') or '/' in name or '\0' in name:
            errors.append('invalid candidate')
        else:
            pending.append((name, None))
    attempts = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        while pending and attempts < MAX_REPOS:
            batch = pending[:MAX_REPOS - attempts]
            attempts += len(batch)
            pending = pending[len(batch):]
            jobs = []
            for rel, parent in batch:
                try:
                    gitdir = _checkout(root, rel, parent, seen_gitdirs)
                    jobs.append((rel, gitdir, pool.submit(_read_repo, root / rel, rel, gitdir, parent)))
                except _CaptureError as exc:
                    errors.append(f'{rel}: {exc}')
                except (OSError, RuntimeError):
                    errors.append(f'{rel}: invalid gitdir')
            for rel, gitdir, job in jobs:
                try:
                    snapshot, issues = job.result()
                    errors.extend(issues)
                    if backup_root is not None:
                        remaining = _backup(snapshot, backup_root, rel, created_files, remaining)
                    repos[rel] = snapshot
                    pending.extend((f'{rel}/{link}', gitdir) for link in sorted(snapshot['gitlinks']))
                except _CaptureError as exc:
                    errors.append(f'{rel}: {exc}')
                except (OSError, RuntimeError, SystemExit):
                    errors.append(f'{rel}: git command failed')
    if pending:
        errors.append(f'repository limit exceeded ({MAX_REPOS})')
    return repos, list(dict.fromkeys(state.redact_secrets(error) for error in errors))
