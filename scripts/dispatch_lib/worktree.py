from __future__ import annotations

import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import time
from typing import Iterator, NamedTuple

from . import state as store, workspace


MAX_PATCH_BYTES = 10 * 1024 * 1024


class Patch(NamedTuple):
    data: bytes
    paths: list[str]
    tree: str
    warnings: tuple[str, ...] = ()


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
            # Git uses the index mtime to recheck same-size edits made during checkout.
            shutil.copy2(real_index, index)
        else:
            git(['read-tree', 'HEAD'], index)
        git(['add', '-A'], index)
        paths = list(filter(None, git([*names, '--cached', base, '--'], index).split('\0')))
        _check_sensitive(paths)
        tree = git(['write-tree'], index).strip()
        data = _read_patch(root, index, base)
        return Patch(data, paths, tree, tuple(_eol_warnings(root, index, paths)))


def _text_eol(root: Path) -> str:
    """Resolve the checkout default for text attributes without an explicit eol."""
    args = ['config', '--null', '--type=bool-or-str', '--get-regexp', r'^core\.(autocrlf|eol)$']
    try:
        config = workspace.run_git(root, args)
    except (OSError, SystemExit):
        return ''
    if config.returncode not in (0, 1):
        return ''
    settings = {}
    for item in filter(None, config.stdout.lower().split('\0')):
        key, _, value = item.partition('\n')
        settings[key] = value
    auto = settings.get('core.autocrlf')
    if auto in ('true', 'input'):
        return 'crlf' if auto == 'true' else 'lf'
    eol = settings.get('core.eol', 'native')
    if eol == 'native':
        return 'crlf' if os.linesep == '\r\n' else 'lf'
    return eol


def _eol_warnings(root: Path, index: Path, paths: list[str]) -> Iterator[str]:
    """Use the patch index so Git includes new files and skips deleted ones."""
    default_eol = None
    for offset in range(0, len(paths), 100):
        batch = paths[offset:offset + 100]
        args = ['ls-files', '--eol', '-z', '--', *batch]
        try:
            result = workspace.run_git(root, args, literal_pathspecs=True, index=index)
        except (OSError, SystemExit):
            result = None
        if result is None or result.returncode:
            yield 'eol_check_unavailable: git ls-files --eol failed'
            return
        for record in result.stdout.split('\0'):
            info, _, path = record.partition('\t')
            if path not in batch:
                continue
            fields = info.split()
            # text=auto can preserve existing CRLF blobs instead of normalizing them.
            if len(fields) < 3 or fields[0] != 'i/lf' or fields[2] not in ('attr/text', 'attr/text=auto'):
                continue
            actual = fields[1].removeprefix('w/')
            if actual not in ('lf', 'crlf', 'mixed'):
                continue
            expected = fields[-1].removeprefix('eol=')
            if expected not in ('lf', 'crlf'):
                if default_eol is None:
                    default_eol = _text_eol(root)
                    if not default_eol:
                        yield 'eol_check_unavailable: git config failed'
                expected = default_eol
            if expected and actual != expected:
                yield f'eol_conversion: {path} ({actual} in worktree, eol={expected})'


def ignored_cleanup_error(path: Path) -> str:
    # git worktree remove silently deletes ignored files even without --force.
    ignored = workspace.run_git(path, ['ls-files', '--others', '--ignored', '--exclude-standard',
                                       '--directory', '--no-empty-directory', '-z'])
    if ignored.returncode or ignored.stderr:
        return 'Refusing cleanup: cannot verify ignored files'
    if ignored.stdout:
        return 'Refusing cleanup: worktree contains ignored files'
    return ''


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
    return ignored_cleanup_error(path)


def remove_worktree_resources(state: dict, force: bool = False, persist: bool = True) -> dict:
    tree = state.get('worktree')
    if any(record['status'] == 'running' for record in state['rounds']):
        return dict(had_worktree=bool(tree), worktree_removed=False,
                    error='Refusing cleanup: task has an unfinished running round')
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
