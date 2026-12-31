from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import time
from typing import Iterator, NamedTuple, Optional

from . import state as store, workspace


MAX_PATCH_BYTES = 10 * 1024 * 1024
_READONLY_GIT_FLAGS = ['-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']


class Patch(NamedTuple):
    data: bytes
    paths: list[str]
    tree: str
    warnings: tuple[str, ...] = ()
    index_tree: str = ''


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
    errors = bytearray()
    with subprocess.Popen(command, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                selector.register(process.stderr, selectors.EVENT_READ)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, 120)
                    for key, _ in selector.select(remaining):
                        stdout = key.fileobj is process.stdout
                        size = min(65536, MAX_PATCH_BYTES + 1 - len(data)) if stdout else 65536
                        chunk = os.read(key.fd, size)
                        if not chunk:
                            selector.unregister(key.fileobj)
                        elif stdout:
                            data.extend(chunk)
                            if len(data) > MAX_PATCH_BYTES:
                                raise PatchRejected('patch_too_large', limit_bytes=MAX_PATCH_BYTES)
                        else:
                            # Keep draining stderr even after the diagnostic buffer fills.
                            errors.extend(chunk[:4096 - len(errors)])
            if process.wait(timeout=max(0, deadline - time.monotonic())):
                detail = errors.decode('utf-8', 'replace').strip()
                raise SystemExit('git diff failed in temporary index' + (f': {detail}' if detail else ''))
        except subprocess.TimeoutExpired as exc:
            raise SystemExit('git diff timed out in temporary index') from exc
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(data)


def _git_path(root: Path, name: str) -> Path:
    result = workspace.run_git(root, [*_READONLY_GIT_FLAGS, 'rev-parse', '--git-path', name])
    if result.returncode:
        raise SystemExit(result.stderr.strip() or f'git rev-parse --git-path {name} failed in worktree')
    raw = Path(result.stdout.rstrip('\n'))
    return raw if raw.is_absolute() else (root / raw).resolve()


def observation_digest(snapshot: dict) -> Optional[str]:
    """Return a canonical SHA-256 over raw workspace observation entries, or None if incomplete."""
    if snapshot.get('coverage') != 'full' or snapshot.get('hash_skipped'):
        return None
    files = snapshot.get('files')
    if not isinstance(files, dict):
        return None
    canonical = {
        'head': snapshot.get('head'),
        'files': {
            rel: [
                entry.get('file_type'),
                entry.get('is_exec'),
                entry.get('exists'),
                entry.get('sha256'),
                entry.get('status'),
                entry.get('index'),
            ]
            for rel, entry in sorted(files.items())
        },
    }
    if 'subrepos' in snapshot:
        if not store.valid_subrepos(snapshot):
            return None
        children = {}
        for prefix, child in snapshot['subrepos'].items():
            digest = observation_digest(child)
            if digest is None:
                return None
            children[prefix] = [child['git_identity'], child['gitlinks'], digest]
        canonical['subrepos'] = children
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def readonly_tree_fingerprint(root: Path, temp_parent: Path, *, stage_all: bool) -> str:
    """Compute a worktree or index tree OID without writing to the repository object store or index."""
    def git(args, index=None, extra_env=None):
        result = workspace.run_git(root, [*_READONLY_GIT_FLAGS, *args], index=index, extra_env=extra_env)
        if result.returncode:
            raise SystemExit(result.stderr.strip() or f'git {args[0]} failed in worktree')
        return result.stdout

    real_index = _git_path(root, 'index')
    with tempfile.TemporaryDirectory(dir=temp_parent) as temporary:
        tmp = Path(temporary)
        tmp_objects = tmp / 'objects'
        tmp_objects.mkdir(mode=0o700)
        index = tmp / 'index'
        # Git refreshes mtimes even for objects found in an alternate store. Keep
        # writes isolated and let write-tree reference existing blobs by index ID.
        extra_env = {'GIT_OBJECT_DIRECTORY': str(tmp_objects)}
        if real_index.exists():
            shutil.copy2(real_index, index)
        else:
            git(['read-tree', 'HEAD'], index=index)
        if stage_all:
            git(['add', '-A'], index=index, extra_env=extra_env)
        return git(['write-tree', '--missing-ok'], index=index, extra_env=extra_env).strip()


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
    real_index = _git_path(root, 'index')
    index_tree = readonly_tree_fingerprint(root, tdir, stage_all=False)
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
        return Patch(data, paths, tree, tuple(_eol_warnings(root, index, paths)), index_tree)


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


def ignored_cleanup_details(path: Path) -> tuple[str, dict]:
    # git worktree remove silently deletes ignored files even without --force.
    ignored = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'ls-files', '--others', '--ignored',
                                       '--exclude-standard', '--directory', '--no-empty-directory', '-z'])
    if ignored.returncode or ignored.stderr:
        return 'Refusing cleanup: cannot verify ignored files', {}
    if ignored.stdout:
        items = [item for item in ignored.stdout.split('\0') if item]
        return 'Refusing cleanup: worktree contains ignored files', {
            'ignored_files': items[:20],
            'ignored_file_count': len(items),
        }
    return '', {}


def ignored_cleanup_error(path: Path) -> str:
    return ignored_cleanup_details(path)[0]


def _has_submodules_or_embedded_repos(path: Path, git_entries: dict[str, tuple[str, Optional[str]]]) -> str:
    stage = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'ls-files', '--stage', '-z'])
    if stage.returncode:
        return 'Refusing cleanup: cannot verify submodules'
    if any(rec.startswith('160000 ') for rec in stage.stdout.split('\0') if rec):
        return 'Refusing cleanup: worktree contains submodule(s)'
    for rel in git_entries:
        if rel.endswith('/'):
            return 'Refusing cleanup: worktree contains embedded git repository'
        try:
            entry_path = path / rel
            if entry_path.is_dir() and (entry_path / '.git').exists():
                return 'Refusing cleanup: worktree contains embedded git repository'
        except OSError:
            return 'Refusing cleanup: cannot verify embedded git repositories'
    return ''


def _has_hidden_index_flags(path: Path) -> bool:
    result = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'ls-files', '-v', '-z'])
    if result.returncode:
        return True
    for rec in result.stdout.split('\0'):
        if not rec:
            continue
        if len(rec) < 2 or rec[0] == 'S' or rec[0].islower():
            return True
    return False


def _has_clean_filters(path: Path, dirty_paths: list[str]) -> bool:
    listed = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'ls-files', '-z'])
    if listed.returncode:
        return True
    all_paths = sorted(set(filter(None, listed.stdout.split('\0'))) | set(dirty_paths))
    if not all_paths:
        return False
    payload = os.fsencode('\0'.join(all_paths) + '\0')
    checked = workspace.run_git(
        path,
        [*_READONLY_GIT_FLAGS, 'check-attr', '--stdin', '-z', 'filter'],
        input_bytes=payload,
    )
    if checked.returncode:
        return True
    tokens = checked.stdout.split('\0')
    if tokens and tokens[-1] == '':
        tokens.pop()
    if len(tokens) % 3 != 0:
        return True
    for idx in range(0, len(tokens), 3):
        val = tokens[idx + 2]
        if val not in ('unspecified', 'unset', ''):
            return True
    return False


def _divergent_staged_paths(git_entries: dict[str, tuple[str, Optional[str]]]) -> list[str]:
    divergent = []
    for rel, (xy, index_val) in git_entries.items():
        has_staged = index_val is not None or (len(xy) == 2 and xy[0] not in (' ', '?'))
        worktree_differs = xy == '??' or (len(xy) == 2 and xy[1] != ' ')
        if has_staged and worktree_differs:
            divergent.append(rel)
    return sorted(divergent)


def _cleanup_guard(path: Path, tree: dict, task_dir: Path) -> tuple[str, dict]:
    if tree['apply_state'] in ('applying', 'uncertain'):
        return 'Refusing cleanup: inspect uncertain delivery manually', {}
    head = workspace.get_git_head(path)
    if not head:
        return 'Refusing cleanup: worktree is dirty or HEAD is unavailable', {}
    unmerged = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'ls-files', '-u'])
    if unmerged.returncode or unmerged.stdout:
        return 'Refusing cleanup: worktree has unmerged index entries', {}
    ignored_err, ignored_details = ignored_cleanup_details(path)
    if ignored_err:
        return ignored_err, ignored_details
    git_entries = workspace._git_status(path)
    status = {p: xy for p, (xy, _) in git_entries.items()}
    if tree.get('applied') is not True:
        if status:
            return 'Refusing cleanup: worktree is dirty or HEAD is unavailable', {
                'dirty_files': sorted(status)[:20],
                'dirty_file_count': len(status),
            }
        if head != tree['base_commit']:
            return 'Refusing cleanup: undelivered detached commit', {
                'head': head,
                'base_commit': tree['base_commit'],
            }
        return '', {}
    if head != tree.get('applied_worktree_head'):
        return 'Refusing cleanup: detached worktree changed after delivery', {
            'head': head,
            'applied_worktree_head': tree.get('applied_worktree_head'),
        }
    if status:
        dirty = sorted(status)
        details = {'dirty_files': dirty[:20], 'dirty_file_count': len(dirty)}
        if any(store.is_sensitive_filename(p) for p in dirty):
            return 'Refusing cleanup: detached worktree contains sensitive file after delivery', details
        saved_index_tree = tree.get('applied_index_tree')
        saved_obs_digest = tree.get('applied_observation_sha256')
        if not saved_index_tree or not saved_obs_digest:
            return 'Refusing cleanup: missing saved delivery fingerprints for dirty worktree', details
        divergent = _divergent_staged_paths(git_entries)
        if divergent:
            return 'Refusing cleanup: worktree has staged changes diverging from working tree', {
                **details,
                'staged_divergent_files': divergent[:20],
            }
        sub_err = _has_submodules_or_embedded_repos(path, git_entries)
        if sub_err:
            return sub_err, details
        if _has_hidden_index_flags(path):
            return 'Refusing cleanup: worktree index has assume-unchanged or skip-worktree flags', details
        if _has_clean_filters(path, dirty):
            return 'Refusing cleanup: worktree contains Git-filtered files', details
        current_idx = readonly_tree_fingerprint(path, task_dir, stage_all=False)
        if current_idx != saved_index_tree:
            return 'Refusing cleanup: detached worktree index changed after delivery', details
        live_obs = workspace.observe_workspace(path)
        if observation_digest(live_obs) != saved_obs_digest:
            return 'Refusing cleanup: detached worktree changed after delivery', details
        current_tree = readonly_tree_fingerprint(path, task_dir, stage_all=True)
    else:
        current = workspace.run_git(path, [*_READONLY_GIT_FLAGS, 'rev-parse', '--verify', 'HEAD^{tree}'])
        if current.returncode:
            return 'Refusing cleanup: detached worktree changed after delivery', {}
        current_tree = current.stdout.strip()
    if current_tree != tree.get('applied_tree_fingerprint'):
        details = {'dirty_files': sorted(status)[:20], 'dirty_file_count': len(status)} if status else {}
        return 'Refusing cleanup: detached worktree changed after delivery', details
    details = {'verified_delivered_dirty': bool(status)}
    if status:
        dirty = sorted(status)
        details.update(dirty_files=dirty[:20], dirty_file_count=len(dirty))
    return '', details


def _worktree_registration(repo: Path, path: Path) -> tuple[Optional[bool], Optional[str], str]:
    """Read-only lookup of whether path is registered and locked in repo's worktree metadata."""
    listing = workspace.run_git(repo, ['worktree', 'list', '--porcelain', '-z'])
    if listing.returncode:
        return None, None, listing.stderr.strip() or 'Cannot list worktrees'
    target = store.canonical_path(path)
    for block in listing.stdout.split('\0\0'):
        records = [record for record in block.split('\0') if record]
        if not records or not records[0].startswith('worktree '):
            continue
        listed = records[0][len('worktree '):]
        try:
            if store.canonical_path(Path(listed)) != target:
                continue
        except (OSError, RuntimeError):
            continue
        for record in records[1:]:
            if record == 'locked':
                return True, '', ''
            if record.startswith('locked '):
                return True, record[len('locked '):], ''
        return True, None, ''
    return False, None, ''


def remove_worktree_resources(state: dict, force: bool = False, persist: bool = True,
                              dry_run: bool = False) -> dict:
    def finish(result: dict, status: str, status_reason: str = '', *,
               cleanable: bool = False, would_remove: bool = False) -> dict:
        if not dry_run:
            return result
        preview = dict(result)
        preview.update(
            dry_run=True,
            status=status,
            cleanable=cleanable,
            would_remove_worktree=would_remove,
            worktree_removed=False,
            reason=status_reason or preview.get('error', ''),
        )
        return preview

    tree = state.get('worktree')
    if any(record['status'] == 'running' for record in state['rounds']):
        result = dict(had_worktree=bool(tree), worktree_removed=False,
                      error='Refusing cleanup: task has an unfinished running round')
        return finish(result, 'refused', result['error'])
    if not tree:
        result = {'had_worktree': False, 'worktree_removed': False}
        return finish(result, 'not_worktree', 'Task was not created with --worktree', cleanable=True)
    repo, path = Path(tree['repo_root']), Path(tree['path'])
    task = store.task_dir_for(state['task_id'])
    result = dict(had_worktree=True, worktree_path=str(path), worktree_removed=False)
    if task.is_symlink() or path.is_symlink() or not store.is_same_child_path(path, task, 'worktree'):
        return finish(dict(result, error=f'Refusing unsafe worktree path: {path}'),
                      'refused', f'Refusing unsafe worktree path: {path}')
    exists = path.exists()
    if tree.get('cleaned'):
        if exists:
            error = f'Refusing to remove reused worktree path: {path}'
            return finish(dict(result, error=error), 'refused', error)
        return finish(dict(result, already_cleaned=True, worktree_removed=True), 'already_cleaned',
                      'Worktree is already cleaned; cleanup would be a no-op.', cleanable=True)
    if not repo.is_dir():
        error = f'Source repo {repo} no longer exists; inspect manually.'
        return finish(dict(result, error=error), 'refused', error)
    registered = exists
    guard_details: dict = {}
    if not exists:
        registered, _, listing_error = _worktree_registration(repo, path)
        if listing_error:
            return finish(dict(result, error=listing_error), 'refused', listing_error)
        if dry_run:
            if registered:
                error = 'Refusing cleanup: worktree path is missing but still registered'
                return finish(dict(result, error=error, registered=True), 'missing', error)
            return finish(dict(result, missing=True, registered=False), 'missing',
                          'Worktree path is missing and not registered; cleanup would only mark it cleaned.',
                          cleanable=True)
    else:
        if not force:
            error, guard_details = _cleanup_guard(path, tree, task)
            if error:
                return finish(dict(result, error=error, **guard_details), 'refused', error)
        if dry_run:
            registered, locked_reason, listing_error = _worktree_registration(repo, path)
            if listing_error:
                return finish(dict(result, error=listing_error, **guard_details),
                              'refused', listing_error)
            if not registered:
                error = f'Refusing cleanup: worktree path is not registered: {path}'
                return finish(dict(result, error=error, registered=False, **guard_details),
                              'unregistered', error)
            if locked_reason is not None:
                error = 'Refusing cleanup: worktree is locked'
                if locked_reason:
                    error += f' ({locked_reason})'
                return finish(dict(result, error=error, registered=True,
                                   locked_reason=locked_reason, **guard_details),
                              'locked', error)
    if registered:
        if dry_run:
            return finish(dict(result, **guard_details), 'cleanable',
                          'Worktree passes all cleanup safety checks.',
                          cleanable=True, would_remove=True)
        verified_dirty = bool(guard_details.get('verified_delivered_dirty'))
        if not force and verified_dirty:
            re_ign_err, re_ign_details = ignored_cleanup_details(path)
            if re_ign_err:
                return dict(result, error=re_ign_err, **re_ign_details)
            re_obs = workspace.observe_workspace(path)
            if observation_digest(re_obs) != tree.get('applied_observation_sha256'):
                return dict(result, error='Refusing cleanup: detached worktree changed after delivery')
        remove_force = force or verified_dirty
        args = ['worktree', 'remove'] + (['--force'] if remove_force else []) + [str(path)]
        removed = workspace.run_git(repo, args)
        if removed.returncode or os.path.lexists(path):
            return dict(result, error=f'git worktree remove failed: {removed.stderr.strip() or path}')
    tree['cleaned'] = True
    if persist:
        store.save_state(state)
    return dict(result, worktree_removed=True)
