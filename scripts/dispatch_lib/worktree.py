from __future__ import annotations

import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time
from typing import NamedTuple

from . import state as store, workspace


MAX_PATCH_BYTES = 10 * 1024 * 1024


class Patch(NamedTuple):
    data: bytes
    paths: list[str]
    tree: str


class PatchRejected(Exception):
    def __init__(self, reason: str, **details):
        super().__init__(reason)
        self.reason = reason
        self.details = details


def _check_sensitive(paths) -> None:
    sensitive = sorted(path for path in paths if store.is_sensitive_filename(path))
    if sensitive:
        raise PatchRejected('sensitive_files_in_patch', sensitive_files=sensitive)


def _read_patch(root: Path, index: Path, base: str) -> bytes:
    command = ['git', *workspace.DIFF_ARGS, '--cached', '--binary', base, '--']
    env = {**store.clean_git_env(), 'GIT_INDEX_FILE': str(index), 'LC_ALL': 'C'}
    deadline = time.monotonic() + 120
    data = bytearray()
    with subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE) as process:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired(command, 120)
                chunk = os.read(process.stdout.fileno(), min(65536, MAX_PATCH_BYTES + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_PATCH_BYTES:
                    raise PatchRejected('patch_too_large', limit_bytes=MAX_PATCH_BYTES)
            if process.wait(timeout=max(0, deadline - time.monotonic())):
                raise SystemExit('git diff failed in temporary index')
        except subprocess.TimeoutExpired as exc:
            raise SystemExit('git diff timed out in temporary index') from exc
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(data)


def build_worktree_patch(root: Path, base: str, tdir: Path) -> Patch:
    def git(args, index=None):
        result = workspace.run_git(root, args, index=index)
        if result.returncode:
            raise SystemExit(result.stderr.strip() or f'git {args[0]} failed in worktree')
        return result.stdout

    if git(['ls-files', '-u']):
        raise SystemExit('Cannot build patch with unmerged index entries')
    _check_sensitive(workspace.parse_git_status_porcelain(root))
    names = [*workspace.DIFF_ARGS, '--name-only', '-z']
    _check_sensitive(filter(None, git([*names, f'{base}..HEAD', '--']).split('\0')))
    real_index = root / git(['rev-parse', '--git-path', 'index']).rstrip('\n')
    with tempfile.TemporaryDirectory(dir=tdir) as temporary:
        index = Path(temporary) / 'index'
        if real_index.exists():
            shutil.copyfile(real_index, index)
        else:
            git(['read-tree', 'HEAD'], index)
        git(['add', '-A'], index)
        paths = list(filter(None, git([*names, '--cached', base, '--'], index).split('\0')))
        _check_sensitive(paths)
        tree = git(['write-tree'], index).strip()
        return Patch(_read_patch(root, index, base), paths, tree)


def _cleanup_guard(path: Path, tree: dict) -> str:
    head = workspace.get_git_head(path)
    if not head or workspace.parse_git_status_porcelain(path):
        return 'Refusing cleanup: worktree is dirty or HEAD is unavailable'
    if tree['apply_state'] in ('applying', 'uncertain'):
        return 'Refusing cleanup: inspect uncertain delivery manually'
    if tree.get('applied') is True:
        current = workspace.run_git(path, ['rev-parse', '--verify', 'HEAD^{tree}'])
        if (head != tree.get('applied_worktree_head') or current.returncode
                or current.stdout.strip() != tree.get('applied_tree_fingerprint')):
            return 'Refusing cleanup: detached worktree changed after delivery'
    elif head != tree['base_commit']:
        return 'Refusing cleanup: undelivered detached commit'
    return ''


def remove_worktree_resources(state: dict, force: bool = False, persist: bool = True) -> dict:
    tree = state.get('worktree')
    if not tree:
        return {'had_worktree': False, 'worktree_removed': False}
    repo, path = Path(tree['repo_root']), Path(tree['path'])
    task = store.task_dir_for(state['task_id'])
    result = dict(had_worktree=True, worktree_path=str(path), worktree_removed=False)
    if task.is_symlink() or path.is_symlink() or path != task / 'worktree':
        return dict(result, error=f'Refusing unsafe worktree path: {path}')
    exists = path.exists()
    if tree.get('cleaned'):
        if exists:
            return dict(result, error=f'Refusing to remove reused worktree path: {path}')
        return dict(result, already_cleaned=True, worktree_removed=True)
    if not repo.is_dir():
        return dict(result, error=f'Source repo {repo} no longer exists; inspect manually.')
    registered = exists
    if not exists:
        listing = workspace.run_git(repo, ['worktree', 'list', '--porcelain', '-z'])
        if listing.returncode:
            return dict(result, error=listing.stderr.strip() or 'Cannot list worktrees')
        registered = f'worktree {path.resolve()}' in listing.stdout.split('\0')
    elif not force:
        error = _cleanup_guard(path, tree)
        if error:
            return dict(result, error=error)
    if registered:
        args = ['worktree', 'remove'] + (['--force'] if force else []) + [str(path)]
        removed = workspace.run_git(repo, args)
        if removed.returncode or os.path.lexists(path):
            return dict(result, error=f'git worktree remove failed: {removed.stderr.strip() or path}')
    tree['cleaned'] = True
    if persist:
        store.save_state(state)
    return dict(result, worktree_removed=True)
